"""SQLite persistence for the costume-studio cutting backend.

Design invariants
-----------------
* ``occupancy`` has PRIMARY KEY (roll_id, x, y): one grid cell can be claimed
  by at most one active placement.  Confirmed (actually cut) cells stay in
  the table forever -- cut regions never become available again.
* A placement that is invalidated by a later defect / short-cut / roll return
  is deleted from ``occupancy`` (it was never cut) and its order item goes back
  to ``unplaced``.
* A confirmed piece that is judged unusable keeps its placement row and its
  occupancy rows (the cloth is already cut), but the item becomes ``unplaced``
  so a replacement cut can be planned.
"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS rolls (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    code            TEXT NOT NULL UNIQUE,
    name            TEXT NOT NULL DEFAULT '',
    width           INTEGER NOT NULL CHECK (width > 0),   -- x columns (横向/纬向)
    length          INTEGER NOT NULL CHECK (length > 0),  -- y rows    (纵向)
    warp_axis       TEXT NOT NULL DEFAULT 'y',            -- 经向沿哪个网格轴: 'y'=纵向(默认) | 'x'=横向
    repeat_x        INTEGER NOT NULL CHECK (repeat_x > 0), -- 横重复周期(格)
    repeat_y        INTEGER NOT NULL CHECK (repeat_y > 0), -- 纵重复周期(格)
    phase_x         INTEGER NOT NULL DEFAULT 0,           -- 起始相位(横)
    phase_y         INTEGER NOT NULL DEFAULT 0,           -- 起始相位(纵)
    region_json     TEXT NOT NULL DEFAULT '[[0,0,0,0]]',  -- 可用矩形 [x0,y0,x1,y1)
    status          TEXT NOT NULL DEFAULT 'active',        -- active | returned
    note            TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL,
    returned_at     TEXT
);

CREATE TABLE IF NOT EXISTS pieces (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    code            TEXT NOT NULL UNIQUE,
    name            TEXT NOT NULL DEFAULT '',
    cells_json      TEXT NOT NULL,          -- [[x,y], ...] 整数占用格(局部坐标)
    orientations_json TEXT NOT NULL,        -- 允许朝向(角度, 0/90/180/270)
    side            TEXT NOT NULL DEFAULT 'none',  -- none | left | right
    pair_group      TEXT NOT NULL DEFAULT '',
    anchors_json    TEXT NOT NULL DEFAULT '[]',
    grain_axis      TEXT NOT NULL DEFAULT 'y',      -- 经向对应 roll 的 y 轴
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    code            TEXT NOT NULL UNIQUE,
    costume_name    TEXT NOT NULL DEFAULT '',
    status          TEXT NOT NULL DEFAULT 'open',  -- open | issued | completed
    note            TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS order_items (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id            INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    instance_code       TEXT NOT NULL UNIQUE,
    piece_id            INTEGER NOT NULL REFERENCES pieces(id),
    side                TEXT NOT NULL DEFAULT 'none',
    status              TEXT NOT NULL DEFAULT 'unplaced', -- unplaced|planned|confirmed
    current_placement_id INTEGER,
    created_at          TEXT NOT NULL,
    confirmed_at        TEXT,
    cutter              TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_items_order ON order_items(order_id);
CREATE INDEX IF NOT EXISTS idx_items_status ON order_items(status);

CREATE TABLE IF NOT EXISTS placements (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id        INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    item_id         INTEGER NOT NULL REFERENCES order_items(id) ON DELETE CASCADE,
    piece_id        INTEGER NOT NULL REFERENCES pieces(id),
    roll_id         INTEGER NOT NULL REFERENCES rolls(id),
    orientation     INTEGER NOT NULL,
    mirror          INTEGER NOT NULL DEFAULT 0,
    ox              INTEGER NOT NULL,
    oy              INTEGER NOT NULL,
    cells_json      TEXT NOT NULL,          -- 落点后的 roll 网格格点
    anchor_sigs_json TEXT NOT NULL DEFAULT '{}', -- "seam#seq" -> [px,py,rx,ry]
    status          TEXT NOT NULL,          -- planned|confirmed|invalid|rejected
    judgement       TEXT NOT NULL DEFAULT '', -- '' | usable | unusable
    flag            TEXT NOT NULL DEFAULT '', -- e.g. defect_overlap
    invalid_reason  TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL,
    confirmed_at    TEXT,
    cutter          TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_placements_item ON placements(item_id);
CREATE INDEX IF NOT EXISTS idx_placements_order ON placements(order_id);
CREATE INDEX IF NOT EXISTS idx_placements_roll_status ON placements(roll_id, status);

-- At most one live (planned/confirmed) placement per order item.
CREATE UNIQUE INDEX IF NOT EXISTS ux_item_live_placement
    ON placements(item_id) WHERE status IN ('planned','confirmed');

CREATE TABLE IF NOT EXISTS occupancy (
    roll_id         INTEGER NOT NULL REFERENCES rolls(id),
    x               INTEGER NOT NULL,
    y               INTEGER NOT NULL,
    placement_id    INTEGER NOT NULL REFERENCES placements(id) ON DELETE CASCADE,
    item_id         INTEGER NOT NULL REFERENCES order_items(id) ON DELETE CASCADE,
    PRIMARY KEY (roll_id, x, y)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_occupancy_placement ON occupancy(placement_id);

CREATE TABLE IF NOT EXISTS defects (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    roll_id         INTEGER NOT NULL REFERENCES rolls(id),
    cells_json      TEXT NOT NULL,
    note            TEXT NOT NULL DEFAULT '',
    reporter        TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_defects_roll ON defects(roll_id);

CREATE TABLE IF NOT EXISTS short_cuts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    roll_id         INTEGER NOT NULL REFERENCES rolls(id),
    y_from          INTEGER NOT NULL,       -- y >= y_from 的尾部记为短裁不可用
    note            TEXT NOT NULL DEFAULT '',
    reporter        TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL
);

-- Unified blocked-cell ledger: defects and short-cuts both remove cells.
CREATE TABLE IF NOT EXISTS blocked_cells (
    roll_id     INTEGER NOT NULL REFERENCES rolls(id),
    x           INTEGER NOT NULL,
    y           INTEGER NOT NULL,
    kind        TEXT NOT NULL,              -- defect | short_cut
    ref_id      INTEGER NOT NULL,
    PRIMARY KEY (roll_id, x, y, kind, ref_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_blocked_roll ON blocked_cells(roll_id);

CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    kind        TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}'
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def default_db_path() -> str:
    return os.environ.get(
        "COSTUME_DB",
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "data", "costume.db"),
    )


def connect(db_path: str | None = None) -> sqlite3.Connection:
    path = db_path or default_db_path()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path, timeout=20.0, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=20000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)


@contextmanager
def immediate(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Serialize writers with BEGIN IMMEDIATE.

    Every mutating workflow runs inside this so that claim-vs-defect races and
    concurrent order placement cannot both succeed on the same cell.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def loads(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, (list, dict)):
        return value
    return json.loads(value)


def dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
