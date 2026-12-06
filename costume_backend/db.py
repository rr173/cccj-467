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

-- ============================================================
-- 换片返工：已缝成戏服的部位/接缝/通路登记 + 返工单与逐步施工
-- ============================================================

-- 实物裁片台账：一律按裁剪时生成的实物编号(code)识别，与裁片项的当前落点解耦。
-- status: cut(已实裁可用) | defect_pending(已裁但疵点待裁剪端判定) | scrapped(已判废)
CREATE TABLE IF NOT EXISTS rw_cut_pieces (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    code                TEXT NOT NULL UNIQUE,   -- 实物编号（裁剪吊牌号）
    piece_code          TEXT NOT NULL,          -- 对应裁片模板 pieces.code
    status              TEXT NOT NULL DEFAULT 'cut',
    anchor_sigs_json    TEXT NOT NULL DEFAULT '{}', -- "SEAM#seq" -> [rx,ry,px,py] 实裁纹样签名
    source_placement_id INTEGER,
    source_roll_code    TEXT NOT NULL DEFAULT '',
    note                TEXT NOT NULL DEFAULT '',
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS rw_cut_piece_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    piece_code  TEXT NOT NULL,
    kind        TEXT NOT NULL,               -- registered|defect_reported|judged_usable|judged_unusable
    verdict     TEXT NOT NULL DEFAULT '',
    note        TEXT NOT NULL DEFAULT '',
    reporter    TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rw_cp_log_piece ON rw_cut_piece_log(piece_code);

-- 一件实际已缝好的戏服
CREATE TABLE IF NOT EXISTS rw_costumes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    code        TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'registered', -- registered | reworking | reworked
    note        TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL
);

-- 戏服部位：code 为戏服内部位代码；installed_code 为当前实装实物编号
CREATE TABLE IF NOT EXISTS rw_parts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    costume_id      INTEGER NOT NULL REFERENCES rw_costumes(id) ON DELETE CASCADE,
    code            TEXT NOT NULL,
    name            TEXT NOT NULL DEFAULT '',
    piece_code      TEXT NOT NULL,            -- 该部位的裁片模板 pieces.code
    installed_code  TEXT,                      -- 当前实装的 rw_cut_pieces.code
    created_at      TEXT NOT NULL,
    UNIQUE(costume_id, code)
);
-- 同一实物任何时刻只能装在一个部位（“实物不能同时装在两个部位”的最终兜底）
CREATE UNIQUE INDEX IF NOT EXISTS ux_rw_part_installed
    ON rw_parts(installed_code) WHERE installed_code IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_rw_part_costume ON rw_parts(costume_id);

-- 已缝合的接缝（每条连接两个部位）；state: sewn(已缝) | open(已拆)
CREATE TABLE IF NOT EXISTS rw_seams (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    costume_id  INTEGER NOT NULL REFERENCES rw_costumes(id) ON DELETE CASCADE,
    code        TEXT NOT NULL,
    name        TEXT NOT NULL DEFAULT '',
    part_a      TEXT NOT NULL,                -- rw_parts.code
    part_b      TEXT NOT NULL,
    removable   INTEGER NOT NULL DEFAULT 1,   -- 本次是否允许拆开（0=本次标为不可拆）
    state       TEXT NOT NULL DEFAULT 'sewn',
    created_at  TEXT NOT NULL,
    UNIQUE(costume_id, code)
);
CREATE INDEX IF NOT EXISTS idx_rw_seam_costume ON rw_seams(costume_id);

-- 接缝两侧按穿着顺序配对的纹样锚点（seq 即穿着对接顺序）
CREATE TABLE IF NOT EXISTS rw_anchor_pairs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    seam_id         INTEGER NOT NULL REFERENCES rw_seams(id) ON DELETE CASCADE,
    seq             INTEGER NOT NULL,
    a_anchor_seam   TEXT NOT NULL,
    a_anchor_seq    INTEGER NOT NULL,
    b_anchor_seam   TEXT NOT NULL,
    b_anchor_seq    INTEGER NOT NULL,
    UNIQUE(seam_id, seq)
);

-- 施工通路：一条（内）缝可登记多条可替代通路；每条通路要求全部打开的外缝
CREATE TABLE IF NOT EXISTS rw_pathways (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    seam_id     INTEGER NOT NULL REFERENCES rw_seams(id) ON DELETE CASCADE,
    path_index  INTEGER NOT NULL,
    label       TEXT NOT NULL DEFAULT '',
    UNIQUE(seam_id, path_index)
);

CREATE TABLE IF NOT EXISTS rw_pathway_requires (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    pathway_id      INTEGER NOT NULL REFERENCES rw_pathways(id) ON DELETE CASCADE,
    required_seam   TEXT NOT NULL,            -- 必须全部处于 open 的缝代码
    UNIQUE(pathway_id, required_seam)
);

-- 返工轮次：一次换片事件，可包含多张换单（换单不改变指定换件部位集合）
CREATE TABLE IF NOT EXISTS rw_rounds (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    costume_id   INTEGER NOT NULL REFERENCES rw_costumes(id) ON DELETE CASCADE,
    code         TEXT NOT NULL UNIQUE,
    status       TEXT NOT NULL DEFAULT 'active',  -- active | completed
    created_at   TEXT NOT NULL,
    completed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_rw_round_costume ON rw_rounds(costume_id);

-- 本轮指定换件部位 + 开工时该部位的原件编号（本轮已取下的原件不得再用作替换片）
CREATE TABLE IF NOT EXISTS rw_round_targets (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id      INTEGER NOT NULL REFERENCES rw_rounds(id) ON DELETE CASCADE,
    part_code     TEXT NOT NULL,
    original_code TEXT NOT NULL,
    UNIQUE(round_id, part_code)
);

-- 返工单（工单）。status: effective(当前生效) | superseded(被换单取代) | completed(全部完工)
CREATE TABLE IF NOT EXISTS rw_orders (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    code             TEXT NOT NULL UNIQUE,
    round_id         INTEGER NOT NULL REFERENCES rw_rounds(id) ON DELETE CASCADE,
    costume_id       INTEGER NOT NULL REFERENCES rw_costumes(id) ON DELETE CASCADE,
    seq_in_round     INTEGER NOT NULL DEFAULT 1,
    status           TEXT NOT NULL DEFAULT 'effective',
    request_json     TEXT NOT NULL DEFAULT '{}',  -- 缝纫师指定的部位与备选片清单
    plan_summary_json TEXT NOT NULL DEFAULT '{}', -- 求解结果/选片/最少拆缝诊断
    created_at       TEXT NOT NULL,
    published_at     TEXT NOT NULL DEFAULT '',
    completed_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_rw_order_round ON rw_orders(round_id);
CREATE INDEX IF NOT EXISTS idx_rw_order_costume ON rw_orders(costume_id);

-- 工单动作（严格有序；逐步回报，每步成功后才能办下一步）
-- kind: unpick_seam(拆缝) | remove_piece(取片) | install_piece(装片) | resew_seam(复缝)
CREATE TABLE IF NOT EXISTS rw_actions (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id       INTEGER NOT NULL REFERENCES rw_orders(id) ON DELETE CASCADE,
    seq            INTEGER NOT NULL,
    kind           TEXT NOT NULL,
    target         TEXT NOT NULL,             -- 缝代码或部位代码
    instance_code  TEXT NOT NULL DEFAULT '',  -- 取/装涉及的实物编号
    detail_json    TEXT NOT NULL DEFAULT '{}',
    status         TEXT NOT NULL DEFAULT 'pending',  -- pending | done
    report_id      TEXT NOT NULL DEFAULT '',  -- 客户端幂等回报号
    reporter       TEXT NOT NULL DEFAULT '',
    note           TEXT NOT NULL DEFAULT '',
    result_json    TEXT NOT NULL DEFAULT '{}',
    created_at     TEXT NOT NULL,
    completed_at    TEXT,
    UNIQUE(order_id, seq)
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_rw_action_report
    ON rw_actions(report_id) WHERE report_id <> '';
CREATE INDEX IF NOT EXISTS idx_rw_action_order ON rw_actions(order_id, seq);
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
