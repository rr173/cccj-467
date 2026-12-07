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

-- ============================================================
-- 巡演演出用服预约 (tour costume reservation / transport)
-- 所有业务时间都是整数“业务分钟”，由 tr_clock 单行维护；现场操作
-- （装车/实到/领用）一律使用当前业务分钟，不接受客户端时间。
-- ============================================================

-- 巡演场馆
CREATE TABLE IF NOT EXISTS tr_venues (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    code        TEXT NOT NULL UNIQUE,   -- 场馆编号，如 V1
    name        TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL
);

-- 参演戏服：以“现有的整件戏服编号”(code) 登记，home_venue 为初始在馆位置
CREATE TABLE IF NOT EXISTS tr_costumes (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    code          TEXT NOT NULL UNIQUE, -- 整件戏服编号
    name          TEXT NOT NULL DEFAULT '',
    home_venue    TEXT NOT NULL,        -- 初始在馆场馆 code
    note          TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL
);

-- 戏服部位装配：每个部位必须挂一件实物编号；quality 是按实际装配/质量的判定
-- quality: ok(可用且合格) | damaged(质量损坏/不可穿)
CREATE TABLE IF NOT EXISTS tr_costume_parts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    costume_code  TEXT NOT NULL,
    part_code     TEXT NOT NULL,
    name          TEXT NOT NULL DEFAULT '',
    item_code     TEXT NOT NULL,        -- 部位实物编号（每件实物只属于一套戏服）
    quality       TEXT NOT NULL DEFAULT 'ok',
    note          TEXT NOT NULL DEFAULT '',
    updated_at    TEXT NOT NULL,
    UNIQUE(costume_code, part_code)
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_tr_part_item ON tr_costume_parts(item_code);
CREATE INDEX IF NOT EXISTS idx_tr_part_costume ON tr_costume_parts(costume_code);

-- 原有接缝及纹样配套核对结果；anchors_json:
-- [{"seq":1,"sig_a":[rx,ry,px,py],"sig_b":[...],"matched":true}]
CREATE TABLE IF NOT EXISTS tr_costume_seams (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    costume_code  TEXT NOT NULL,
    seam_code     TEXT NOT NULL,
    name          TEXT NOT NULL DEFAULT '',
    part_a        TEXT NOT NULL DEFAULT '',
    part_b        TEXT NOT NULL DEFAULT '',
    closed        INTEGER NOT NULL DEFAULT 1,  -- 原有接缝是否均合好
    pattern_ok    INTEGER NOT NULL DEFAULT 1,  -- 全部锚点四元组是否配套
    anchors_json  TEXT NOT NULL DEFAULT '[]',
    updated_at    TEXT NOT NULL,
    UNIQUE(costume_code, seam_code)
);
CREATE INDEX IF NOT EXISTS idx_tr_seam_costume ON tr_costume_seams(costume_code);

-- 质量/装配变化台账（后来的变化只改当前判定，不抹掉已领用/已运输事实）
CREATE TABLE IF NOT EXISTS tr_quality_log (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    costume_code  TEXT NOT NULL,
    target_type   TEXT NOT NULL,        -- part | seam
    target_code   TEXT NOT NULL,        -- 实物编号 或 接缝代码
    kind          TEXT NOT NULL,        -- item_judged | seam_state | costume_note
    verdict       TEXT NOT NULL DEFAULT '',
    note          TEXT NOT NULL DEFAULT '',
    reporter      TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tr_qlog_costume ON tr_quality_log(costume_code);

-- 业务时钟（单行 id=1）
CREATE TABLE IF NOT EXISTS tr_clock (
    id             INTEGER PRIMARY KEY CHECK (id = 1),
    current_minute INTEGER NOT NULL DEFAULT 0,
    updated_at     TEXT NOT NULL DEFAULT ''
);
INSERT OR IGNORE INTO tr_clock(id, current_minute, updated_at) VALUES (1, 0, '');

-- 场馆间单程车辆：一行 = 一段单程运输；capacity 为可装“件数”（每件戏服占一件）
-- status: scheduled(已登记未发车) | dispatched(已在发车分钟登记装车,清单固定)
--         | arrived(已登记实到)
CREATE TABLE IF NOT EXISTS tr_trucks (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    code             TEXT NOT NULL UNIQUE,
    origin_venue     TEXT NOT NULL,
    dest_venue       TEXT NOT NULL,
    depart_at        INTEGER NOT NULL,  -- 计划发车分钟
    eta_at           INTEGER NOT NULL,  -- 预计到货分钟（绝对业务分钟）
    capacity         INTEGER NOT NULL CHECK (capacity > 0),
    status           TEXT NOT NULL DEFAULT 'scheduled',
    actual_depart_at INTEGER,
    actual_arrive_at INTEGER,
    late             INTEGER NOT NULL DEFAULT 0,
    note             TEXT NOT NULL DEFAULT '',
    load_report_id   TEXT NOT NULL DEFAULT '',   -- 装车回报幂等号
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_tr_truck_load_report
    ON tr_trucks(load_report_id) WHERE load_report_id <> '';
CREATE INDEX IF NOT EXISTS idx_tr_truck_route ON tr_trucks(origin_venue, dest_venue);
CREATE INDEX IF NOT EXISTS idx_tr_truck_status ON tr_trucks(status);

-- 实际装车清单：一车只发一次；(truck_id, costume_code) 唯一，
-- 同一戏服被多场预约共用同一段运输时也只占一行/一件容量。
CREATE TABLE IF NOT EXISTS tr_truck_loads (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    truck_id       INTEGER NOT NULL REFERENCES tr_trucks(id),
    costume_code   TEXT NOT NULL,
    reservation_id INTEGER,             -- 该件在“本次安排”中对应的主要预约
    loaded_at      INTEGER NOT NULL,    -- 实际登记装车的业务分钟
    reporter       TEXT NOT NULL DEFAULT '',
    note           TEXT NOT NULL DEFAULT '',
    UNIQUE(truck_id, costume_code)
);
CREATE INDEX IF NOT EXISTS idx_tr_load_truck ON tr_truck_loads(truck_id);
CREATE INDEX IF NOT EXISTS idx_tr_load_costume ON tr_truck_loads(costume_code);

-- 演出用服预约
-- status: active(已受理,承诺已锁定或暂时缺口) | checked_out(场馆已领用)
--         | missed(超过开始分钟未领用) | cancelled(未领用前取消)
-- plan_status: feasible(当前存在连续行程安排) | gap(暂时无解,显示缺口)
-- itinerary_json 为“同一事实下的同一安排”权威数据：
--   [{"truck_id":1,"code":"T1","from":"V1","to":"V2",
--     "depart_at":100,"eta_at":180,"leg_status":"scheduled|dispatched|arrived"}]
CREATE TABLE IF NOT EXISTS tr_reservations (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    code             TEXT NOT NULL UNIQUE,
    venue_code       TEXT NOT NULL,
    start_minute     INTEGER NOT NULL,  -- 用服区间 [start, end)
    end_minute       INTEGER NOT NULL,
    acceptable_json  TEXT NOT NULL,     -- 可接受的整件戏服编号列表
    promised_costume TEXT,               -- 成功时锁定；之后不可换
    status           TEXT NOT NULL DEFAULT 'active',
    plan_status      TEXT NOT NULL DEFAULT 'gap',
    itinerary_json   TEXT NOT NULL DEFAULT '[]',
    blockers_json    TEXT NOT NULL DEFAULT '[]',
    created_at       TEXT NOT NULL,
    cancelled_at     TEXT,
    cancel_reason    TEXT NOT NULL DEFAULT '',
    checked_out_at   INTEGER,
    checkout_reporter TEXT NOT NULL DEFAULT '',
    checkout_note    TEXT NOT NULL DEFAULT '',
    checkout_report_id TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_tr_res_venue ON tr_reservations(venue_code);
CREATE INDEX IF NOT EXISTS idx_tr_res_status ON tr_reservations(status);
CREATE INDEX IF NOT EXISTS idx_tr_res_promised ON tr_reservations(promised_costume);

-- ============================================================
-- 承运运费分摊 / 账单签发 / 收款与原路退款 (carrier freight billing)
-- 金额一律是非负整数“分”；所有写操作在 BEGIN IMMEDIATE 内串行，
-- 重启后同一库可继续核对/办理；旧账单与其当时分摊依据原样保留。
-- ============================================================

-- 主办方对外结算账号（剧团自担账号固定 code='TROUPE'，不对外收款）
CREATE TABLE IF NOT EXISTS fin_accounts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    code         TEXT NOT NULL UNIQUE,      -- 对外结算账号编号
    name         TEXT NOT NULL DEFAULT '',
    kind         TEXT NOT NULL DEFAULT 'organizer', -- organizer | troupe
    note         TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);

-- 演出预约 -> 主办方结算账号的登记/更正台账（历史全部保留；当前以最新一行为准）
CREATE TABLE IF NOT EXISTS fin_reservation_accounts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    reservation_id  INTEGER NOT NULL REFERENCES tr_reservations(id),
    reservation_code TEXT NOT NULL,
    account_id      INTEGER NOT NULL REFERENCES fin_accounts(id),
    account_code    TEXT NOT NULL,
    reporter        TEXT NOT NULL DEFAULT '',
    note            TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fin_ra_res ON fin_reservation_accounts(reservation_id, id);
CREATE INDEX IF NOT EXISTS idx_fin_ra_account ON fin_reservation_accounts(account_id);

-- 车次总运费（非负整数分），可更正；仅实到车次可录。更正历史全保留，
-- 当前值以最新一行为准；每行记录当时的运费并触发新的试算/差额账单。
CREATE TABLE IF NOT EXISTS fin_freights (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    truck_id    INTEGER NOT NULL REFERENCES tr_trucks(id),
    truck_code  TEXT NOT NULL,
    amount      INTEGER NOT NULL CHECK (amount >= 0),
    reporter    TEXT NOT NULL DEFAULT '',
    note        TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fin_freight_truck ON fin_freights(truck_id, id);

-- 账单（按账号独立签发；剧团自担单独出账）
-- status: issued(已签，永久保留)；basis_fingerprint 为本次试算依据的内容指纹，
-- 相同签发重送返回原账单，不重复入账。
CREATE TABLE IF NOT EXISTS fin_bills (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    code              TEXT NOT NULL UNIQUE,
    account_id        INTEGER NOT NULL REFERENCES fin_accounts(id),
    account_code      TEXT NOT NULL,
    kind              TEXT NOT NULL DEFAULT 'organizer', -- organizer | troupe
    basis_fingerprint TEXT NOT NULL,
    total_current_cents  INTEGER NOT NULL,  -- 本次试算该账号全部车次目前应计合计
    total_previous_cents INTEGER NOT NULL,  -- 该账号此前累计签发合计
    delta_cents          INTEGER NOT NULL,  -- 本次差额（可负）
    basis_json        TEXT NOT NULL,        -- 签发时的完整试算快照（原样可查）
    reporter          TEXT NOT NULL DEFAULT '',
    note              TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fin_bill_account ON fin_bills(account_id, id);

-- 账单逐车次行：目前应计 / 此前累计签发 / 本次差额
CREATE TABLE IF NOT EXISTS fin_bill_lines (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    bill_id         INTEGER NOT NULL REFERENCES fin_bills(id) ON DELETE CASCADE,
    truck_id        INTEGER NOT NULL REFERENCES tr_trucks(id),
    truck_code      TEXT NOT NULL,
    current_cents   INTEGER NOT NULL,       -- 本次试算该车次归属该账号的应计
    previous_cents  INTEGER NOT NULL,       -- 该账号该车次此前累计签发
    delta_cents     INTEGER NOT NULL,       -- 差额（可负）
    UNIQUE(bill_id, truck_id)
);
CREATE INDEX IF NOT EXISTS idx_fin_billline_truck ON fin_bill_lines(truck_id);
CREATE INDEX IF NOT EXISTS idx_fin_billline_account_truck
    ON fin_bill_lines(bill_id, truck_id);

-- 对外账号实际收款凭据（财务回单号全局唯一；完全相同重送返回原回执，
-- 同号变更内容拒绝）。只允许 organizer 账号，按 (账号, 车次) 登记。
CREATE TABLE IF NOT EXISTS fin_receipts (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_no     TEXT NOT NULL UNIQUE,    -- 财务回单号
    account_id     INTEGER NOT NULL REFERENCES fin_accounts(id),
    account_code   TEXT NOT NULL,
    truck_id       INTEGER NOT NULL REFERENCES tr_trucks(id),
    truck_code     TEXT NOT NULL,
    amount_cents   INTEGER NOT NULL CHECK (amount_cents > 0),
    reporter       TEXT NOT NULL DEFAULT '',
    note           TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fin_receipt_account_truck
    ON fin_receipts(account_id, truck_id, id);

-- 原路退款台账：每笔实退指定原收款凭据，不能超过该笔当前可退额。
-- refund_no 同为财务回单号，全局唯一；重送同号须内容完全一致。
CREATE TABLE IF NOT EXISTS fin_refunds (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    refund_no      TEXT NOT NULL UNIQUE,
    receipt_id     INTEGER NOT NULL REFERENCES fin_receipts(id),
    receipt_no     TEXT NOT NULL,
    account_id     INTEGER NOT NULL REFERENCES fin_accounts(id),
    account_code   TEXT NOT NULL,
    truck_id       INTEGER NOT NULL REFERENCES tr_trucks(id),
    truck_code     TEXT NOT NULL,
    amount_cents   INTEGER NOT NULL CHECK (amount_cents > 0),
    reporter       TEXT NOT NULL DEFAULT '',
    note           TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fin_refund_receipt ON fin_refunds(receipt_id, id);
CREATE INDEX IF NOT EXISTS idx_fin_refund_account_truck
    ON fin_refunds(account_id, truck_id, id);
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
