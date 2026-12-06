"""换片返工 (piece-replacement rework) for an already-sewn costume.

Domain model
------------
A registered ``rw_costumes`` is a garment that has already been sewn from real
cut physical pieces (``rw_cut_pieces`` keyed by the physical number generated
at cutting time, never inferred from an order item's current landing).

* ``rw_parts``   : 部位 (body part) -> the cutting template (``pieces.code``)
                   and the physical piece currently installed there.
* ``rw_seams``   : 接缝 connecting exactly two parts; ``state`` is ``sewn|open``
                   and ``removable=0`` marks a seam that must not be opened
                   in this rework round.
* ``rw_anchor_pairs`` : the pattern anchors on the two sides of a seam, paired
                   in wearing order (``seq``); re-sewing requires the actual
                   cut signatures of both physical pieces to be equal at every
                   pair.
* ``rw_pathways`` : alternative construction routes into an (inner) seam; each
                   route is a conjunction of outer seams that must ALL be open.
                   The union of dependency edges ``seam -> required seam`` must
                   be acyclic.

A rework order (``rw_orders`` + ordered ``rw_actions``) is published atomically
only when a complete minimal-unpick plan exists:

1. choose, for every designated part, one eligible candidate physical piece that
   jointly matches all seam anchors with the other replacements and the retained
   pieces (same physical code never chosen twice);
2. choose pathway routes so the number of *new* unpick actions from the current
   state is minimal (ties resolved deterministically, any optimum acceptable);
3. emit an ordered script: unpick seams (access order) -> take out occupants ->
   install replacements -> re-sew (inner seams first, outer access seams last).

Execution is stepwise: only the first pending action of the effective order may
be reported; every transition re-checks the live rules and a projection
preflight rejects the next step when a chosen replacement has become unavailable
or the garment can no longer be restored to a matching state.  Re-issuing an
order (换单) keeps the same designated parts, supersedes the old order, and
re-plans from the *actual* state -- performed actions are never undone and the
old order's pending actions become invalid.

All writes run in ``BEGIN IMMEDIATE`` transactions; the partial unique index on
``rw_parts.installed_code`` is the final guard that one physical piece cannot be
installed at two parts.  Rework never touches the cutting ``occupancy`` ledger:
cut fabric grid cells stay consumed even if a piece is removed or rework fails.
"""
from __future__ import annotations

import sqlite3
import uuid
from typing import Any

import layout as L
from db import dump, loads, now_iso
import service as svc

ApiError = svc.ApiError

CP_STATUSES = ("cut", "defect_pending", "scrapped")
ORDER_STATUSES = ("effective", "superseded", "completed")
ACTION_KINDS = ("unpick_seam", "remove_piece", "install_piece", "resew_seam")


# ============================================================ serialization

def _cp_ser(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["anchor_sigs"] = loads(d.pop("anchor_sigs_json", "{}"), {})
    d["updated_at"] = d.get("updated_at") or d["created_at"]
    return d


def _action_ser(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["detail"] = loads(d.pop("detail_json", "{}"), {})
    d["result"] = loads(d.pop("result_json", "{}"), {})
    return d


def _order_ser(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["request"] = loads(d.pop("request_json", "{}"), {})
    d["plan"] = loads(d.pop("plan_summary_json", "{}"), {})
    return d


# ============================================================ cut pieces

def _get_cp_row(conn, code: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM rw_cut_pieces WHERE code=?", (code,)).fetchone()


def get_cut_piece(conn, code: str, *, with_logs: bool = False) -> dict[str, Any]:
    row = _get_cp_row(conn, str(code))
    if row is None:
        raise ApiError(404, "cut_piece_not_registered",
                       f"实物编号 {code} 不在已裁实物台账中（须按裁剪时生成的实物编号登记）")
    cp = _cp_ser(row)
    if with_logs:
        cp["logs"] = [dict(r) for r in conn.execute(
            "SELECT id,kind,verdict,note,reporter,created_at FROM rw_cut_piece_log "
            "WHERE piece_code=? ORDER BY id", (code,)).fetchall()]
    loc = conn.execute(
        """SELECT c.code AS costume_code, c.name AS costume_name, p.code AS part_code, p.name AS part_name
           FROM rw_parts p JOIN rw_costumes c ON c.id=p.costume_id
           WHERE p.installed_code=?""", (code,)).fetchone()
    cp["installed_at"] = dict(loc) if loc else None
    return cp


def list_cut_pieces(conn) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT cp.*, c.code AS installed_costume_code, p.code AS installed_part_code
           FROM rw_cut_pieces cp
           LEFT JOIN rw_parts p ON p.installed_code=cp.code
           LEFT JOIN rw_costumes c ON c.id=p.costume_id
           ORDER BY cp.id""").fetchall()
    out = []
    for r in rows:
        cp = _cp_ser(r)
        cp["installed_at"] = (
            {"costume_code": r["installed_costume_code"], "part_code": r["installed_part_code"]}
            if r["installed_part_code"] else None)
        out.append(cp)
    return out


def _normalize_sigs(raw: Any) -> dict[str, list[int]]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ApiError(400, "bad_anchor_sigs", "anchor_sigs 必须是 {\"SEAM#seq\": [rx,ry,px,py]} 对象")
    out: dict[str, list[int]] = {}
    for key, sig in raw.items():
        if not isinstance(sig, (list, tuple)) or len(sig) != 4:
            raise ApiError(400, "bad_anchor_sig", f"锚点签名 {key} 必须是四元组 [周期x,周期y,相位x,相位y]")
        try:
            vals = [int(v) for v in sig]
        except (TypeError, ValueError):
            raise ApiError(400, "bad_anchor_sig", f"锚点签名 {key} 含非整数: {sig!r}")
        if any(v <= 0 for v in vals[:2]) or any(v < 0 for v in vals[2:]):
            raise ApiError(400, "bad_anchor_sig", f"锚点签名 {key} 周期必须为正、相位非负")
        out[str(key)] = vals
    return out


def _add_cut_piece(conn, *, code: str, piece_code: str, sigs: dict[str, list[int]],
                   source_placement_id: int | None, source_roll_code: str,
                   note: str, status: str = "cut") -> dict[str, Any]:
    if not piece_code:
        raise ApiError(400, "bad_cut_piece", "piece_code（裁片模板编号）必填")
    if conn.execute("SELECT 1 FROM pieces WHERE code=?", (piece_code,)).fetchone() is None:
        raise ApiError(404, "piece_template_not_found", f"裁片模板 {piece_code} 不存在，请先登记裁片模板")
    ts = now_iso()
    try:
        cur = conn.execute(
            """INSERT INTO rw_cut_pieces(code,piece_code,status,anchor_sigs_json,
                                        source_placement_id,source_roll_code,note,
                                        created_at,updated_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (code, piece_code, status, dump(sigs), source_placement_id, source_roll_code,
             note, ts, ts))
    except sqlite3.IntegrityError as e:
        if "UNIQUE" in str(e):
            raise ApiError(409, "cut_piece_exists", f"实物编号 {code} 已登记")
        raise
    conn.execute(
        "INSERT INTO rw_cut_piece_log(piece_code,kind,note,reporter,created_at) VALUES (?,?,?,?,?)",
        (code, "registered", note, "裁剪台账", ts))
    svc.event(conn, "rw_cut_piece_registered",
              {"code": code, "piece_code": piece_code, "anchor_keys": sorted(sigs),
               "source_placement_id": source_placement_id})
    return get_cut_piece(conn, code)


def register_cut_piece(conn, payload: dict[str, Any]) -> dict[str, Any]:
    code = str(payload.get("code") or "").strip()
    if not code:
        raise ApiError(400, "bad_cut_piece", "实物编号 code 必填（裁剪时生成的实物编号）")
    sigs = _normalize_sigs(payload.get("anchor_sigs"))
    note = str(payload.get("note", ""))
    with svc.immediate(conn):
        cp = _add_cut_piece(
            conn, code=code, piece_code=str(payload.get("piece_code") or "").strip(),
            sigs=sigs, source_placement_id=None,
            source_roll_code=str(payload.get("source_roll_code", "")), note=note)
    return cp


def import_cut_piece_from_placement(conn, payload: dict[str, Any]) -> dict[str, Any]:
    """Snapshot an actually-confirmed cutting placement as a physical piece.

    The physical tag ``code`` is the studio's cutting number; the anchor
    signatures are copied from the confirmed placement record -- never read
    through an order item's current_placement pointer.
    """
    code = str(payload.get("code") or payload.get("instance_code") or "").strip()
    if not code:
        raise ApiError(400, "bad_cut_piece", "需要 code（实物编号）或 instance_code")
    with svc.immediate(conn):
        placement = None
        pid = payload.get("placement_id")
        if pid is not None:
            placement = conn.execute(
                """SELECT p.*, r.code AS roll_code FROM placements p
                   JOIN rolls r ON r.id=p.roll_id WHERE p.id=?""", (int(pid),)).fetchone()
            if placement is None:
                raise ApiError(404, "placement_not_found", f"落点 {pid} 不存在")
        else:
            inst = str(payload.get("instance_code") or "").strip()
            if not inst:
                raise ApiError(400, "bad_cut_piece", "placement_id 与 instance_code 至少给一个")
            placement = conn.execute(
                """SELECT p.*, r.code AS roll_code FROM placements p
                   JOIN order_items oi ON oi.id=p.item_id
                   JOIN rolls r ON r.id=p.roll_id
                   WHERE oi.instance_code=? AND p.status='confirmed'
                   ORDER BY p.id DESC LIMIT 1""", (inst,)).fetchone()
            if placement is None:
                raise ApiError(409, "no_confirmed_placement",
                               f"裁片项实物编号 {inst} 没有已实际裁下(confirmed)的落点记录")
        if placement["status"] != "confirmed":
            raise ApiError(409, "placement_not_cut",
                           f"落点 {placement['id']} 状态为 {placement['status']}，尚未实际裁下")
        piece = conn.execute("SELECT code FROM pieces WHERE id=?",
                             (placement["piece_id"],)).fetchone()
        sigs = loads(placement["anchor_sigs_json"], {})
        # A confirmed cut piece still carrying a defect overlap that the cutting
        # side has not adjudicated enters the rework ledger as defect_pending.
        initial_status = "cut"
        log_note = str(payload.get("note", f"导入自已裁落点 #{placement['id']}"))
        if placement["flag"] == "defect_overlap" and placement["judgement"] != "usable":
            initial_status = "defect_pending"
            log_note += "；落点带 defect_overlap 且未经裁剪端判定"
        cp = _add_cut_piece(
            conn, code=code, piece_code=piece["code"], sigs=sigs,
            source_placement_id=placement["id"], source_roll_code=placement["roll_code"],
            note=log_note, status=initial_status)
        if initial_status == "defect_pending":
            conn.execute(
                "INSERT INTO rw_cut_piece_log(piece_code,kind,note,reporter,created_at) "
                "VALUES (?,?,?,?,?)",
                (code, "defect_reported", "来自裁单落点的疵点标记，待裁剪端判定", "裁剪后端", now_iso()))
    return get_cut_piece(conn, code, with_logs=True)


def report_cut_piece_defect(conn, code: str, payload: dict[str, Any]) -> dict[str, Any]:
    note = str(payload.get("note", ""))
    reporter = str(payload.get("reporter", "仓库"))
    with svc.immediate(conn):
        cp = get_cut_piece(conn, code)
        if cp["status"] == "scrapped":
            raise ApiError(409, "cut_piece_scrapped", f"实物 {code} 已判废，不能再补记疵点")
        ts = now_iso()
        conn.execute("UPDATE rw_cut_pieces SET status='defect_pending', updated_at=? WHERE code=?",
                     (ts, code))
        conn.execute(
            "INSERT INTO rw_cut_piece_log(piece_code,kind,note,reporter,created_at) VALUES (?,?,?,?,?)",
            (code, "defect_reported", note, reporter, ts))
        svc.event(conn, "rw_cut_piece_defect",
                  {"code": code, "note": note, "reporter": reporter, "status": "defect_pending"})
    return get_cut_piece(conn, code, with_logs=True)


def judge_cut_piece(conn, code: str, verdict: str, note: str = "", reporter: str = "裁剪端") -> dict[str, Any]:
    if verdict not in ("usable", "unusable"):
        raise ApiError(400, "bad_verdict", "verdict 只能是 usable / unusable")
    with svc.immediate(conn):
        cp = get_cut_piece(conn, code)
        if cp["status"] != "defect_pending" and verdict == "unusable":
            # 允许直接把一块已裁片判废（不要求先补疵点）
            pass
        new_status = "cut" if verdict == "usable" else "scrapped"
        ts = now_iso()
        conn.execute("UPDATE rw_cut_pieces SET status=?, updated_at=? WHERE code=?",
                     (new_status, ts, code))
        conn.execute(
            "INSERT INTO rw_cut_piece_log(piece_code,kind,verdict,note,reporter,created_at) "
            "VALUES (?,?,?,?,?,?)",
            (code, "judged_usable" if verdict == "usable" else "judged_unusable",
             verdict, note, reporter, ts))
        svc.event(conn, "rw_cut_piece_judged",
                  {"code": code, "verdict": verdict, "new_status": new_status, "note": note})
    return get_cut_piece(conn, code, with_logs=True)


# ============================================================ costume graph

def _find_costume_row(conn, key: Any) -> sqlite3.Row | None:
    if isinstance(key, int) or (isinstance(key, str) and key.strip().isdigit()):
        row = conn.execute("SELECT * FROM rw_costumes WHERE id=?", (int(key),)).fetchone()
        if row:
            return row
    return conn.execute("SELECT * FROM rw_costumes WHERE code=?", (str(key),)).fetchone()


def get_costume_or_404(conn, key: Any) -> dict[str, Any]:
    row = _find_costume_row(conn, key)
    if row is None:
        raise ApiError(404, "costume_not_found", f"戏服 {key} 未登记")
    return dict(row)


def _anchor_index(piece: dict[str, Any]) -> dict[tuple[str, int], dict[str, Any]]:
    return {(a["seam"], int(a["seq"])): a for a in piece.get("anchors", [])}


def _has_cycle(edges: set[tuple[str, str]]) -> list[str] | None:
    """Return a cycle node path if the dependency graph ``seam -> required`` cycles."""
    adj: dict[str, list[str]] = {}
    nodes = set()
    for a, b in edges:
        adj.setdefault(a, []).append(b)
        nodes.add(a); nodes.add(b)
    color: dict[str, int] = {n: 0 for n in nodes}  # 0 white 1 gray 2 black
    stack: list[str] = []

    def dfs(n: str) -> list[str] | None:
        color[n] = 1
        stack.append(n)
        for m in sorted(adj.get(n, [])):
            if color.get(m, 0) == 1:
                i = stack.index(m)
                return stack[i:] + [m]
            if color.get(m, 0) == 0:
                cyc = dfs(m)
                if cyc:
                    return cyc
        stack.pop()
        color[n] = 2
        return None

    for n in sorted(nodes):
        if color[n] == 0:
            cyc = dfs(n)
            if cyc:
                return cyc
    return None


def register_costume(conn, payload: dict[str, Any]) -> dict[str, Any]:
    """Register an actually-sewn costume: templates, installed physical numbers,
    sewn seams with ordered anchor pairs and alternative access pathways."""
    code = str(payload.get("code") or "").strip()
    if not code:
        raise ApiError(400, "bad_costume", "戏服编号 code 必填")
    name = str(payload.get("name", ""))
    note = str(payload.get("note", ""))

    piece_templates = {r["code"]: svc.piece_ser(r)
                       for r in conn.execute("SELECT * FROM pieces ORDER BY id")}
    cut_pieces = {cp["code"]: cp for cp in (
        _cp_ser(r) for r in conn.execute("SELECT * FROM rw_cut_pieces ORDER BY id"))}

    parts_in = payload.get("parts")
    if not isinstance(parts_in, list) or not parts_in:
        raise ApiError(400, "bad_costume_parts", "parts 必须是非空列表")
    seams_in = payload.get("seams")
    if not isinstance(seams_in, list) or not seams_in:
        raise ApiError(400, "bad_costume_seams", "seams 必须是非空列表（已缝合的接缝）")

    with svc.immediate(conn):
        if conn.execute("SELECT 1 FROM rw_costumes WHERE code=?", (code,)).fetchone():
            raise ApiError(409, "costume_exists", f"戏服编号 {code} 已登记")

        # ---- parts: 核对部位 / 裁片模板 / 实物编号 / 实物状态 / 全局装着位置
        parts_norm: dict[str, dict[str, Any]] = {}
        for pp in parts_in:
            if not isinstance(pp, dict):
                raise ApiError(400, "bad_costume_parts", f"非法部位: {pp!r}")
            pcode = str(pp.get("code") or "").strip()
            if not pcode:
                raise ApiError(400, "bad_part", "部位 code 必填")
            if pcode in parts_norm:
                raise ApiError(400, "duplicate_part", f"部位代码重复: {pcode}")
            tpl_code = str(pp.get("piece_code") or "").strip()
            if tpl_code not in piece_templates:
                raise ApiError(404, "piece_template_not_found",
                               f"部位 {pcode} 的裁片模板 {tpl_code!r} 未登记")
            inst_code = str(pp.get("instance_code") or "").strip()
            if not inst_code:
                raise ApiError(400, "bad_part_instance", f"部位 {pcode} 需要实际装在该处的已裁片编号 instance_code")
            cp = cut_pieces.get(inst_code)
            if cp is None:
                raise ApiError(404, "cut_piece_not_registered",
                               f"部位 {pcode} 装的实物 {inst_code} 不在已裁实物台账；"
                               "请先按裁剪实物编号登记 POST /api/rework/cut-pieces")
            if cp["piece_code"] != tpl_code:
                raise ApiError(422, "part_piece_mismatch",
                               f"部位 {pcode} 模板是 {tpl_code}，但实物 {inst_code} 的裁片模板是 "
                               f"{cp['piece_code']}（部位/实物不对应）",
                               {"part": pcode, "part_template": tpl_code,
                                "instance": inst_code, "instance_template": cp["piece_code"]})
            if cp["status"] != "cut":
                raise ApiError(409, "installed_piece_unavailable",
                               f"部位 {pcode} 所装实物 {inst_code} 状态为 {cp['status']}，"
                               "不能作为已缝好戏服的在装片登记",
                               {"part": pcode, "instance": inst_code, "status": cp["status"]})
            loc = conn.execute(
                """SELECT c.code AS costume_code, p.code AS part_code
                   FROM rw_parts p JOIN rw_costumes c ON c.id=p.costume_id
                   WHERE p.installed_code=?""", (inst_code,)).fetchone()
            if loc is not None:
                raise ApiError(409, "piece_already_installed",
                               f"实物 {inst_code} 已装在戏服 {loc['costume_code']} 的部位 {loc['part_code']}，"
                               "同一实物不能装在两个部位",
                               {"instance": inst_code,
                                "installed_costume": loc["costume_code"],
                                "installed_part": loc["part_code"]})
            parts_norm[pcode] = {"code": pcode, "name": str(pp.get("name", "")),
                                 "piece_code": tpl_code, "instance_code": inst_code}

        # ---- seams + anchor pairs: 核对两侧模板锚点与实裁纹样
        seams_norm: dict[str, dict[str, Any]] = {}
        pair_rows: list[dict[str, Any]] = []
        pattern_mismatches: list[dict[str, Any]] = []
        for sm in seams_in:
            if not isinstance(sm, dict):
                raise ApiError(400, "bad_costume_seams", f"非法接缝: {sm!r}")
            scode = str(sm.get("code") or "").strip()
            if not scode:
                raise ApiError(400, "bad_seam", "接缝 code 必填")
            if scode in seams_norm:
                raise ApiError(400, "duplicate_seam", f"接缝代码重复: {scode}")
            pa, pb = str(sm.get("a") or "").strip(), str(sm.get("b") or "").strip()
            if pa not in parts_norm or pb not in parts_norm:
                raise ApiError(400, "seam_part_unknown",
                               f"接缝 {scode} 两端部位必须都在 parts 中: {pa!r}/{pb!r}")
            if pa == pb:
                raise ApiError(400, "seam_self_loop", f"接缝 {scode} 不能连接同一部位")
            removable = bool(sm.get("removable", True))
            anchors = sm.get("anchors")
            if not isinstance(anchors, list) or not anchors:
                raise ApiError(400, "bad_seam_anchors",
                               f"接缝 {scode} 必须列出两侧按穿着顺序配对的纹样锚点 anchors")
            seen_seq: set[int] = set()
            norm_pairs: list[dict[str, Any]] = []
            for an in anchors:
                if not isinstance(an, dict) or "seq" not in an:
                    raise ApiError(400, "bad_anchor_pair", f"接缝 {scode} 锚点对非法: {an!r}")
                try:
                    seq = int(an["seq"])
                except (TypeError, ValueError):
                    raise ApiError(400, "bad_anchor_pair", f"锚点顺序 seq 必须是整数: {an!r}")
                if seq in seen_seq:
                    raise ApiError(400, "duplicate_anchor_seq", f"接缝 {scode} 的锚点顺序 {seq} 重复")
                seen_seq.add(seq)
                sa = an.get("a") or {}
                sb = an.get("b") or {}
                try:
                    a_seam = str(sa.get("seam") or scode)
                    a_seq = int(sa["seq"])
                    b_seam = str(sb.get("seam") or scode)
                    b_seq = int(sb["seq"])
                except (KeyError, TypeError, ValueError):
                    raise ApiError(400, "bad_anchor_ref",
                                   f"接缝 {scode} seq={seq} 的两侧锚点需含 seam/seq: {an!r}")
                tpl_a = piece_templates[parts_norm[pa]["piece_code"]]
                tpl_b = piece_templates[parts_norm[pb]["piece_code"]]
                if (a_seam, a_seq) not in _anchor_index(tpl_a):
                    raise ApiError(422, "template_anchor_not_found",
                                   f"接缝 {scode} seq={seq} A 侧部位 {pa} 模板 "
                                   f"{tpl_a['code']} 没有锚点 ({a_seam}#{a_seq})")
                if (b_seam, b_seq) not in _anchor_index(tpl_b):
                    raise ApiError(422, "template_anchor_not_found",
                                   f"接缝 {scode} seq={seq} B 侧部位 {pb} 模板 "
                                   f"{tpl_b['code']} 没有锚点 ({b_seam}#{b_seq})")
                inst_a = parts_norm[pa]["instance_code"]
                inst_b = parts_norm[pb]["instance_code"]
                sig_a = cut_pieces[inst_a]["anchor_sigs"].get(L.sig_key(a_seam, a_seq))
                sig_b = cut_pieces[inst_b]["anchor_sigs"].get(L.sig_key(b_seam, b_seq))
                if sig_a is None or sig_b is None:
                    raise ApiError(422, "registered_anchor_sig_missing",
                                   f"接缝 {scode} seq={seq} 实物缺少实裁纹样签名 "
                                   f"(A={inst_a}:{L.sig_key(a_seam, a_seq)}, "
                                   f"B={inst_b}:{L.sig_key(b_seam, b_seq)})",
                                   {"seam": scode, "seq": seq, "sig_a": sig_a, "sig_b": sig_b})
                matched = list(sig_a) == list(sig_b)
                if not matched:
                    pattern_mismatches.append({
                        "seam": scode, "seq": seq,
                        "a": {"part": pa, "instance": inst_a, "anchor": L.sig_key(a_seam, a_seq),
                              "sig": sig_a},
                        "b": {"part": pb, "instance": inst_b, "anchor": L.sig_key(b_seam, b_seq),
                              "sig": sig_b}})
                norm_pairs.append({"seq": seq, "a_seam": a_seam, "a_seq": a_seq,
                                   "b_seam": b_seam, "b_seq": b_seq, "matched": matched})
            if pattern_mismatches and any(m["seam"] == scode for m in pattern_mismatches):
                # 登记即核对：已缝好的戏服两侧纹样本应匹配；不接受矛盾登记
                raise ApiError(422, "registered_pattern_mismatch",
                               f"接缝 {scode} 存在 {sum(1 for m in pattern_mismatches if m['seam']==scode)} "
                               "对锚点的实裁纹样不匹配，不能登记为已缝好的戏服",
                               {"mismatches": [m for m in pattern_mismatches if m["seam"] == scode]})
            seams_norm[scode] = {"code": scode, "name": str(sm.get("name", "")),
                                 "part_a": pa, "part_b": pb, "removable": removable,
                                 "pairs": norm_pairs}

        # ---- pathways: 收集（顶层 pathways 或缝内嵌 pathways）+ 环/不可拆校验
        pw_specs: list[dict[str, Any]] = []
        for pw in payload.get("pathways") or []:
            if isinstance(pw, dict):
                pw_specs.append(pw)
        for scode, sm in zip(seams_norm.keys(), seams_in):
            for pw in (sm.get("pathways") or [] if isinstance(sm, dict) else []):
                if isinstance(pw, dict):
                    pw_specs.append({"seam": scode, **pw})
        edges: set[tuple[str, str]] = set()
        pathways_norm: dict[str, list[dict[str, Any]]] = {}
        for pw in pw_specs:
            scode = str(pw.get("seam") or "").strip()
            if scode not in seams_norm:
                raise ApiError(400, "pathway_unknown_seam",
                               f"通路所属缝 {scode!r} 不存在")
            routes = pw.get("routes")
            if not isinstance(routes, list) or not routes:
                raise ApiError(400, "bad_pathway",
                               f"缝 {scode} 的通路必须给出 routes（每条是需要全部打开的外缝列表）")
            if not seams_norm[scode]["removable"]:
                raise ApiError(400, "pathway_on_locked_seam",
                               f"缝 {scode} 本次标记为不可拆，不能为其登记施工通路")
            per_seam: list[dict[str, Any]] = []
            for ri, route in enumerate(routes):
                if not isinstance(route, (list, tuple)) or not route:
                    raise ApiError(400, "bad_pathway_route",
                                   f"缝 {scode} 通路 #{ri} 必须是非空外缝列表")
                reqs: list[str] = []
                for r in route:
                    rs = str(r).strip()
                    if not rs:
                        raise ApiError(400, "bad_pathway_route", f"缝 {scode} 通路 #{ri} 含空缝代码")
                    if rs not in seams_norm:
                        raise ApiError(400, "pathway_unknown_required_seam",
                                       f"缝 {scode} 通路 #{ri} 要求打开的缝 {rs!r} 未登记")
                    if not seams_norm[rs]["removable"]:
                        raise ApiError(400, "pathway_requires_locked_seam",
                                       f"缝 {scode} 通路 #{ri} 要求打开本次不可拆的缝 {rs}，该通路永远无法成立",
                                       {"seam": scode, "route_index": ri, "required": rs})
                    if rs not in reqs:
                        reqs.append(rs)
                    edges.add((scode, rs))
                label = str(pw.get("labels", [])[ri] if isinstance(pw.get("labels"), list)
                            and ri < len(pw["labels"]) else pw.get("label", ""))
                per_seam.append({"path_index": ri, "label": label, "requires": reqs})
            # 同缝通路序号去重（按出现顺序重排）
            pathways_norm[scode] = per_seam

        cycle = _has_cycle(edges)
        if cycle:
            raise ApiError(400, "pathway_cycle",
                           f"施工通路依赖不能成环: {' -> '.join(cycle)}", {"cycle": cycle})

        # ---- 落库
        cur = conn.execute(
            "INSERT INTO rw_costumes(code,name,status,note,created_at) VALUES (?,?, 'registered',?,?)",
            (code, name, note, now_iso()))
        cid = cur.lastrowid
        part_id_by_code: dict[str, int] = {}
        for pcode, p in parts_norm.items():
            try:
                pc = conn.execute(
                    """INSERT INTO rw_parts(costume_id,code,name,piece_code,installed_code,created_at)
                       VALUES (?,?,?,?,?,?)""",
                    (cid, pcode, p["name"], p["piece_code"], p["instance_code"], now_iso()))
            except sqlite3.IntegrityError as e:
                raise ApiError(409, "piece_already_installed",
                               f"实物 {p['instance_code']} 并发安装冲突（同一实物不能装两个部位）: {e}")
            part_id_by_code[pcode] = pc.lastrowid
        seam_id_by_code: dict[str, int] = {}
        for scode, s in seams_norm.items():
            sc = conn.execute(
                """INSERT INTO rw_seams(costume_id,code,name,part_a,part_b,removable,state,created_at)
                   VALUES (?,?,?,?,?,?, 'sewn',?)""",
                (cid, scode, s["name"], s["part_a"], s["part_b"],
                 1 if s["removable"] else 0, now_iso()))
            sid = sc.lastrowid
            seam_id_by_code[scode] = sid
            for pr in s["pairs"]:
                conn.execute(
                    """INSERT INTO rw_anchor_pairs(seam_id,seq,a_anchor_seam,a_anchor_seq,
                                                   b_anchor_seam,b_anchor_seq)
                       VALUES (?,?,?,?,?,?)""",
                    (sid, pr["seq"], pr["a_seam"], pr["a_seq"], pr["b_seam"], pr["b_seq"]))
        for scode, routes in pathways_norm.items():
            for rt in routes:
                pwc = conn.execute(
                    "INSERT INTO rw_pathways(seam_id,path_index,label) VALUES (?,?,?)",
                    (seam_id_by_code[scode], rt["path_index"], rt["label"]))
                pwid = pwc.lastrowid
                conn.executemany(
                    "INSERT INTO rw_pathway_requires(pathway_id,required_seam) VALUES (?,?)",
                    [(pwid, r) for r in rt["requires"]])
        svc.event(conn, "rw_costume_registered",
                  {"costume_id": cid, "code": code, "parts": len(parts_norm),
                   "seams": len(seams_norm), "pathway_seams": len(pathways_norm),
                   "anchor_pairs": sum(len(s["pairs"]) for s in seams_norm.values())})
    return get_costume_detail(conn, cid)


# ============================================================ bundle / state

def _load_bundle(conn, costume_id: int) -> dict[str, Any]:
    costume = dict(conn.execute("SELECT * FROM rw_costumes WHERE id=?", (costume_id,)).fetchone())
    parts = {r["code"]: dict(r) for r in conn.execute(
        "SELECT * FROM rw_parts WHERE costume_id=? ORDER BY id", (costume_id,)).fetchall()}
    seams: dict[str, dict[str, Any]] = {}
    for r in conn.execute("SELECT * FROM rw_seams WHERE costume_id=? ORDER BY id", (costume_id,)):
        s = dict(r)
        s["removable"] = bool(s["removable"])
        s["pairs"] = [dict(p) for p in conn.execute(
            "SELECT * FROM rw_anchor_pairs WHERE seam_id=? ORDER BY seq", (s["id"],)).fetchall()]
        routes = []
        for pw in conn.execute("SELECT * FROM rw_pathways WHERE seam_id=? ORDER BY path_index",
                               (s["id"],)).fetchall():
            reqs = [r["required_seam"] for r in conn.execute(
                "SELECT required_seam FROM rw_pathway_requires WHERE pathway_id=? ORDER BY id",
                (pw["id"],)).fetchall()]
            routes.append({"path_index": pw["path_index"], "label": pw["label"], "requires": reqs})
        s["pathways"] = routes
        seams[s["code"]] = s
    cut_pieces = {cp["code"]: cp for cp in
                  (_cp_ser(r) for r in conn.execute("SELECT * FROM rw_cut_pieces"))}
    return {"costume": costume, "parts": parts, "seams": seams, "cut_pieces": cut_pieces}


def _sig_of(bundle: dict[str, Any], part_code: str, anchor_seam: str, anchor_seq: int,
            assignment: dict[str, str] | None = None) -> tuple[list[int] | None, str | None, str | None]:
    """Return (sig, error_code, instance_code) for the final/actual piece at a part."""
    part = bundle["parts"].get(part_code)
    if part is None:
        return None, "part_unknown", None
    inst = (assignment or {}).get(part_code) or part.get("installed_code")
    if not inst:
        return None, "part_empty", None
    cp = bundle["cut_pieces"].get(inst)
    if cp is None:
        return None, "cut_piece_unknown", inst
    sig = cp["anchor_sigs"].get(L.sig_key(anchor_seam, int(anchor_seq)))
    if sig is None:
        return None, "anchor_sig_missing", inst
    return list(sig), None, inst


def _state_blockers(bundle: dict[str, Any], inst: dict[str, str | None],
                     seam_states: dict[str, str]) -> list[dict[str, Any]]:
    """Validate a projected/final state: every part has an available piece, no
    physical code twice, every seam sewn and every anchor pair pattern-matched."""
    blockers: list[dict[str, Any]] = []
    seen_code: dict[str, str] = {}
    for pcode, part in bundle["parts"].items():
        code = inst.get(pcode)
        if not code:
            blockers.append({"code": "part_empty", "part": pcode,
                             "message": f"部位 {part['name'] or pcode} 没有实物"})
            continue
        cp = bundle["cut_pieces"].get(code)
        if cp is None:
            blockers.append({"code": "cut_piece_unknown", "part": pcode, "instance": code,
                             "message": f"部位 {pcode} 的实物 {code} 不在台账"})
            continue
        if cp["status"] != "cut":
            blockers.append({"code": "installed_piece_unavailable", "part": pcode,
                             "part_name": part["name"], "instance": code, "status": cp["status"],
                             "message": f"部位 {pcode} 在装实物 {code} 状态为 {cp['status']}，"
                                        "不是可用的已裁片"})
        if code in seen_code:
            blockers.append({"code": "piece_double_install", "instance": code,
                             "parts": [seen_code[code], pcode],
                             "message": f"实物 {code} 同时装在部位 {seen_code[code]} 与 {pcode}"})
        else:
            seen_code[code] = pcode
    for scode, s in bundle["seams"].items():
        if seam_states.get(scode) != "sewn":
            blockers.append({"code": "seam_still_open", "seam": scode,
                             "message": f"接缝 {s['name'] or scode} 仍处于拆开状态"})
    for scode, s in bundle["seams"].items():
        for pr in s["pairs"]:
            sa, ea, ia = _sig_of(bundle, s["part_a"], pr["a_anchor_seam"], pr["a_anchor_seq"], inst)
            sb, eb, ib = _sig_of(bundle, s["part_b"], pr["b_anchor_seam"], pr["b_anchor_seq"], inst)
            if ea or eb:
                blockers.append({"code": "anchor_uncheckable", "seam": scode, "seq": pr["seq"],
                                 "error": ea or eb,
                                 "a": {"part": s["part_a"], "instance": ia},
                                 "b": {"part": s["part_b"], "instance": ib},
                                 "message": f"接缝 {scode}#{pr['seq']} 无法取得两侧实裁纹样"})
                continue
            if sa != sb:
                blockers.append({
                    "code": "pattern_mismatch", "seam": scode, "seq": pr["seq"],
                    "a": {"part": s["part_a"], "instance": ia,
                          "anchor": L.sig_key(pr["a_anchor_seam"], pr["a_anchor_seq"]), "sig": sa},
                    "b": {"part": s["part_b"], "instance": ib,
                          "anchor": L.sig_key(pr["b_anchor_seam"], pr["b_anchor_seq"]), "sig": sb},
                    "message": f"接缝 {scode} 第 {pr['seq']} 对锚点纹样不匹配: "
                               f"{ia}={sa} vs {ib}={sb}"})
    return blockers


def _projected_blockers(bundle: dict[str, Any], action_rows: list[sqlite3.Row | dict]) -> list[dict[str, Any]]:
    """Project the state after applying every still-pending action of an order
    onto the live state, then run the full final-state validation."""
    inst = {p["code"]: p["installed_code"] for p in bundle["parts"].values()}
    states = {s["code"]: s["state"] for s in bundle["seams"].values()}
    for a in action_rows:
        status = a["status"] if isinstance(a, dict) else a["status"]
        if status == "done":
            continue
        kind = a["kind"]
        target = a["target"]
        if kind == "unpick_seam":
            states[target] = "open"
        elif kind == "resew_seam":
            states[target] = "sewn"
        elif kind == "remove_piece":
            inst[target] = None
        elif kind == "install_piece":
            inst[target] = a["instance_code"]
    return _state_blockers(bundle, inst, states)


def seam_accessibility(seam: dict[str, Any], seam_states: dict[str, str]) -> dict[str, Any]:
    """Live accessibility of a seam for an unpick/resew operation."""
    if not seam["pathways"]:
        return {"direct": True, "accessible": True, "satisfied_route": None,
                "routes": [{"path_index": rt["path_index"], "requires": rt["requires"],
                            "all_open": True} for rt in []]}
    route_views = []
    satisfied = None
    for rt in seam["pathways"]:
        all_open = all(seam_states.get(r) == "open" for r in rt["requires"])
        route_views.append({"path_index": rt["path_index"], "label": rt.get("label", ""),
                            "requires": rt["requires"],
                            "required_states": {r: seam_states.get(r, "missing") for r in rt["requires"]},
                            "all_open": all_open})
        if all_open and satisfied is None:
            satisfied = rt["path_index"]
    return {"direct": False, "accessible": satisfied is not None,
            "satisfied_route": satisfied, "routes": route_views}


def get_costume_detail(conn, key: Any) -> dict[str, Any]:
    costume_row = get_costume_or_404(conn, key)
    bundle = _load_bundle(conn, costume_row["id"])
    seam_states = {c: s["state"] for c, s in bundle["seams"].items()}
    parts_out = []
    for pcode, p in bundle["parts"].items():
        cp = bundle["cut_pieces"].get(p["installed_code"]) if p["installed_code"] else None
        tpl = conn.execute("SELECT code,name FROM pieces WHERE code=?",
                           (p["piece_code"],)).fetchone()
        parts_out.append({
            "code": p["code"], "name": p["name"], "piece_code": p["piece_code"],
            "piece_name": tpl["name"] if tpl else "",
            "installed_code": p["installed_code"],
            "installed_piece": ({"code": cp["code"], "status": cp["status"],
                                  "anchor_sigs": cp["anchor_sigs"]} if cp else None),
        })
    seams_out = []
    for scode, s in bundle["seams"].items():
        pairs_out = []
        for pr in s["pairs"]:
            sa, ea, ia = _sig_of(bundle, s["part_a"], pr["a_anchor_seam"], pr["a_anchor_seq"])
            sb, eb, ib = _sig_of(bundle, s["part_b"], pr["b_anchor_seam"], pr["b_anchor_seq"])
            pairs_out.append({
                "seq": pr["seq"],
                "a": {"part": s["part_a"], "anchor": L.sig_key(pr["a_anchor_seam"], pr["a_anchor_seq"]),
                      "instance": ia, "sig": sa, "error": ea},
                "b": {"part": s["part_b"], "anchor": L.sig_key(pr["b_anchor_seam"], pr["b_anchor_seq"]),
                      "instance": ib, "sig": sb, "error": eb},
                "matched": sa is not None and sa == sb})
        acc = seam_accessibility(s, seam_states)
        seams_out.append({"code": scode, "name": s["name"], "part_a": s["part_a"],
                          "part_b": s["part_b"], "removable": s["removable"], "state": s["state"],
                          "anchor_pairs": pairs_out, "pathways": acc["routes"],
                          "direct_operable": acc["direct"], "accessible_now": acc["accessible"],
                          "satisfied_route": acc["satisfied_route"]})
    eff = conn.execute(
        "SELECT id,code,status,seq_in_round FROM rw_orders WHERE costume_id=? AND status='effective' "
        "ORDER BY id DESC LIMIT 1", (costume_row["id"],)).fetchone()
    rounds = [dict(r) for r in conn.execute(
        "SELECT id,code,status,created_at,completed_at FROM rw_rounds WHERE costume_id=? ORDER BY id",
        (costume_row["id"],)).fetchall()]
    open_seams = sorted(c for c, st in seam_states.items() if st == "open")
    work_state = None
    if eff is not None:
        od = get_order_detail(conn, eff["id"])
        work_state = {
            "order_id": eff["id"], "order_code": eff["code"],
            "order_status": eff["status"],
            "current_installation": od["state"]["installations"],
            "open_seams": od["state"]["open_seams"],
            "remaining_actions": od["remaining_actions"],
            "blockers": od["blockers"], "progress": od["progress"],
            "completed": od["completed"]}
    return {
        "costume": costume_row,
        "parts": parts_out,
        "seams": seams_out,
        "current_installation": [
            {"part_code": p["code"], "part_name": p["name"], "piece_code": p["piece_code"],
             "instance_code": p["installed_code"]}
            for p in bundle["parts"].values()],
        "open_seams": open_seams,
        "rounds": rounds,
        "effective_order": dict(eff) if eff else None,
        "work_state": work_state,
    }


def list_costumes(conn) -> list[dict[str, Any]]:
    out = []
    for r in conn.execute("SELECT * FROM rw_costumes ORDER BY id").fetchall():
        d = dict(r)
        d["part_count"] = conn.execute("SELECT COUNT(*) c FROM rw_parts WHERE costume_id=?",
                                      (r["id"],)).fetchone()["c"]
        d["seam_count"] = conn.execute("SELECT COUNT(*) c FROM rw_seams WHERE costume_id=?",
                                      (r["id"],)).fetchone()["c"]
        d["open_seam_count"] = conn.execute(
            "SELECT COUNT(*) c FROM rw_seams WHERE costume_id=? AND state='open'",
            (r["id"],)).fetchone()["c"]
        eff = conn.execute(
            "SELECT id,code,status FROM rw_orders WHERE costume_id=? AND status='effective' "
            "ORDER BY id DESC LIMIT 1", (r["id"],)).fetchone()
        d["effective_order"] = dict(eff) if eff else None
        out.append(d)
    return out


# ============================================================ planning

def _parse_targets(payload: dict[str, Any], bundle: dict[str, Any]) -> list[dict[str, Any]]:
    targets = payload.get("targets")
    if not isinstance(targets, list) or not targets:
        raise ApiError(400, "bad_targets", "targets 必须是非空列表：指定必须换片的部位与备选已裁片编号")
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for t in targets:
        if not isinstance(t, dict):
            raise ApiError(400, "bad_targets", f"非法 target: {t!r}")
        part = str(t.get("part") or t.get("part_code") or "").strip()
        if not part:
            raise ApiError(400, "bad_target_part", "每个 target 需要 part（部位代码）")
        if part not in bundle["parts"]:
            raise ApiError(404, "target_part_unknown",
                           f"指定换片部位 {part} 不在戏服 {bundle['costume']['code']} 登记部位中")
        if part in seen:
            raise ApiError(400, "duplicate_target_part", f"换件部位重复: {part}")
        seen.add(part)
        cands = t.get("candidates") or t.get("candidate_codes") or []
        if not isinstance(cands, list) or not cands:
            raise ApiError(400, "bad_candidates",
                           f"部位 {part} 必须给出供选择的已裁片编号 candidates（非空列表）")
        codes: list[str] = []
        for c in cands:
            cs = str(c).strip()
            if not cs:
                raise ApiError(400, "bad_candidates", f"部位 {part} 的备选片编号含空值")
            if cs not in codes:
                codes.append(cs)
        out.append({"part": part, "candidates": codes})
    return out


def _global_install_map(conn) -> dict[str, dict[str, str]]:
    m: dict[str, dict[str, str]] = {}
    for r in conn.execute(
            """SELECT p.installed_code AS code, c.code AS costume_code, p.code AS part_code
               FROM rw_parts p JOIN rw_costumes c ON c.id=p.costume_id
               WHERE p.installed_code IS NOT NULL"""):
        m[r["code"]] = {"costume_code": r["costume_code"], "part_code": r["part_code"]}
    return m


def _optimize_unpicks(bundle: dict[str, Any], target_parts: list[str]
                      ) -> tuple[list[str], dict[str, int | None], int, list[dict[str, Any]]]:
    """Enumerate pathway route choices; return (unpick order, route choice per
    seam, unpick count, blockers).  Minimises the number of currently-sewn
    seams that must be opened (one unpick action each) from the live state."""
    seams = bundle["seams"]
    seam_states = {c: s["state"] for c, s in seams.items()}
    seeds: set[str] = set()
    for p in target_parts:
        for scode, s in seams.items():
            if s["part_a"] == p or s["part_b"] == p:
                seeds.add(scode)

    locked_hits = sorted(sc for sc in seeds
                         if seam_states.get(sc) == "sewn" and not seams[sc]["removable"])
    if locked_hits:
        blockers = [{"code": "locked_seam_cannot_open", "seam": sc,
                     "message": f"换片部位涉及的接缝 {seams[sc]['name'] or sc} 本次标为不可拆，"
                                "且没有其它通路可绕过（该缝本身必须打开）"}
                    for sc in locked_hits]
        return [], {}, 0, blockers

    best: dict[str, Any] | None = None
    nodes = 0

    def dfs(closure: frozenset[str], frontier: tuple[str, ...], choices: dict[str, int]) -> None:
        nonlocal best, nodes
        nodes += 1
        if nodes > 200000:
            raise ApiError(422, "rework_graph_too_complex",
                           "通路组合过多，无法在限定内求最少拆缝方案")
        if not frontier:
            up = sorted(s for s in closure if seam_states.get(s) == "sewn")
            key = (len(up), up, tuple(sorted(choices.items())))
            if best is None or key < best["key"]:
                best = {"key": key, "up": up, "choices": dict(choices), "closure": set(closure)}
            return
        s, rest = frontier[0], frontier[1:]
        if s in closure:
            dfs(closure, rest, choices)
            return
        seam = seams[s]
        closure2 = closure | {s}
        if seam_states.get(s) == "open":
            # Already open in reality: no unpick action and no access expansion.
            dfs(closure2, rest, choices)
            return
        if not seam["removable"]:
            return  # this branch requires opening a locked seam
        routes = seam["pathways"]
        if not routes:
            dfs(closure2, rest, choices)
            return
        for rt in routes:
            reqs = rt["requires"]
            nf = rest + tuple(r for r in reqs if r not in closure2)
            ch2 = dict(choices)
            ch2[s] = rt["path_index"]
            dfs(closure2, nf, ch2)

    dfs(frozenset(), tuple(sorted(seeds)), {})
    if best is None:
        # A required closure hit a locked prerequisite through every route.
        blockers = [{"code": "pathway_blocked_by_locked_seam",
                      "message": "存在必须打开但本次不可拆的通路外缝，所有通路均不可行"}]
        return [], {}, 0, blockers

    up: list[str] = best["up"]
    choices: dict[str, int] = best["choices"]
    # Deterministic unpick ordering: chosen-route prerequisites first (topo of the
    # chosen dependency edges restricted to seams that still need unpicking).
    up_set = set(up)
    deps: dict[str, set[str]] = {s: set() for s in up}
    for s in up:
        ri = choices.get(s)
        if ri is None:
            continue
        rt = next(r for r in seams[s]["pathways"] if r["path_index"] == ri)
        for req in rt["requires"]:
            if req in up_set:
                deps[s].add(req)  # req must be unpicked before s
    order: list[str] = []
    remaining = set(up)
    while remaining:
        ready = sorted(s for s in remaining if deps[s] <= set(order))
        if not ready:  # pragma: no cover - registration guarantees acyclic union graph
            return [], {}, 0, [{"code": "pathway_cycle_runtime", "message": "通路顺序出现环"}]
        nxt = ready[0]
        order.append(nxt)
        remaining.discard(nxt)
    route_choice: dict[str, int | None] = {s: choices.get(s) for s in seams}
    return order, route_choice, len(up), []


def _order_resews(bundle: dict[str, Any], resew_set: set[str]) -> list[str]:
    """Inner/dependent seams first, outer access seams last (dependency depth)."""
    seams = bundle["seams"]
    deps: dict[str, set[str]] = {s: set() for s in resew_set}
    for s in resew_set:
        for rt in seams[s]["pathways"]:
            for req in rt["requires"]:
                if req in resew_set:
                    deps[s].add(req)

    def depth(s: str, stack: set[str]) -> int:
        if not deps[s]:
            return 0
        return 1 + max(depth(r, stack | {s}) for r in deps[s])

    return sorted(resew_set, key=lambda s: (-depth(s, set()), s))


def _plan_assignment(conn, bundle: dict[str, Any], targets: list[dict[str, Any]],
                     round_originals: set[str]
                     ) -> tuple[dict[str, str] | None, list[dict[str, Any]], list[dict[str, Any]]]:
    """Joint CSP: pick one eligible candidate per target, matching every anchor
    pair against retained pieces and each other; no physical code twice.

    Returns ``(assignment_or_None, candidate_evaluation, blockers)``.
    """
    global_install = _global_install_map(conn)
    target_parts = [t["part"] for t in targets]
    target_set = set(target_parts)
    eval_report: list[dict[str, Any]] = []
    domains: dict[str, list[str]] = {}

    for t in targets:
        p = t["part"]
        tpl = bundle["parts"][p]["piece_code"]
        eligible: list[str] = []
        rejected: list[dict[str, Any]] = []
        for code in t["candidates"]:
            reasons: list[dict[str, str]] = []
            cp = bundle["cut_pieces"].get(code)
            if cp is None:
                reasons.append({"code": "unknown_cut_piece",
                                "message": "实物编号不在已裁实物台账（可能尚未实裁或编号有误）"})
            else:
                if cp["piece_code"] != tpl:
                    reasons.append({"code": "template_mismatch",
                                    "message": f"实物模板 {cp['piece_code']} 与部位模板 {tpl} 不符"})
                if cp["status"] == "scrapped":
                    reasons.append({"code": "judged_scrapped", "message": "该实物已判废"})
                elif cp["status"] == "defect_pending":
                    reasons.append({"code": "defect_pending_judgement",
                                    "message": "该实物有疵点尚待裁剪端判定，不能作为新装片"})
                loc = global_install.get(code)
                if loc is not None and not (
                        loc["costume_code"] == bundle["costume"]["code"]
                        and loc["part_code"] == p):
                    reasons.append({"code": "still_installed_elsewhere",
                                    "message": f"该实物仍装在戏服 {loc['costume_code']} 部位 {loc['part_code']}"})
                elif loc is not None and loc["part_code"] == p:
                    reasons.append({"code": "still_installed_at_target",
                                    "message": "该实物当前仍装在指定换件部位上（须先取下且本轮原件不可复用）"})
                if code in round_originals:
                    reasons.append({"code": "round_original_reuse",
                                    "message": "该实物是本轮开工时该部位的原件，已取下后不得再用作本轮替换片"})
            if reasons:
                rejected.append({"code": code, "reasons": reasons})
            else:
                eligible.append(code)
        domains[p] = eligible
        eval_report.append({"part": p, "piece_template": tpl,
                             "requested_candidates": t["candidates"],
                             "eligible_candidates": eligible, "rejected": rejected})

    # Anchor-pair constraints.
    constraints: list[dict[str, Any]] = []
    for scode, s in bundle["seams"].items():
        for pr in s["pairs"]:
            constraints.append({"seam": scode, "seq": pr["seq"],
                                "pa": s["part_a"], "ka": (pr["a_anchor_seam"], pr["a_anchor_seq"]),
                                "pb": s["part_b"], "kb": (pr["b_anchor_seam"], pr["b_anchor_seq"])})

    def final_code(part: str, chosen: dict[str, str]) -> str | None:
        if part in chosen:
            return chosen[part]
        return bundle["parts"][part]["installed_code"]

    def sig_for_code(code: str | None, anchor_seam: str, anchor_seq: int):
        if not code:
            return None, "part_empty"
        cp = bundle["cut_pieces"].get(code)
        if cp is None:
            return None, "cut_piece_unknown"
        sig = cp["anchor_sigs"].get(L.sig_key(anchor_seam, anchor_seq))
        return (list(sig) if sig is not None else None), (None if sig is not None else "anchor_sig_missing")

    def constraint_ok(c: dict[str, Any], chosen: dict[str, str],
                     just_part: str | None = None) -> tuple[bool, dict[str, Any] | None]:
        if just_part is not None and c["pa"] != just_part and c["pb"] != just_part:
            return True, None
        ca = final_code(c["pa"], chosen)
        cb = final_code(c["pb"], chosen)
        sa, ea = sig_for_code(ca, *c["ka"])
        sb, eb = sig_for_code(cb, *c["kb"])
        if ea or eb:
            return False, {"seam": c["seam"], "seq": c["seq"], "error": ea or eb,
                           "a_instance": ca, "b_instance": cb}
        if sa != sb:
            return False, {"seam": c["seam"], "seq": c["seq"],
                           "a": {"part": c["pa"], "instance": ca,
                                 "anchor": L.sig_key(*c["ka"]), "sig": sa},
                           "b": {"part": c["pb"], "instance": cb,
                                 "anchor": L.sig_key(*c["kb"]), "sig": sb}}
        return True, None

    assignment: dict[str, str] = {}
    used: set[str] = set()
    conflict_log: list[dict[str, Any]] = []

    def bt(i: int) -> bool:
        if i == len(target_parts):
            return True
        p = target_parts[i]
        for code in domains[p]:
            if code in used:
                conflict_log.append({"part": p, "candidate": code,
                                     "reason": "same_physical_selected_twice"})
                continue
            trial = dict(assignment)
            trial[p] = code
            bad = None
            ok = True
            for c in constraints:
                if c["pa"] != p and c["pb"] != p:
                    continue
                other = c["pb"] if c["pa"] == p else c["pa"]
                # 另一端是尚未选定的目标部位：其替换片未定，留给该部位选片时联查，
                # 不能拿它即将被取下的原件当最终状态。
                if other in target_set and other not in trial:
                    continue
                good, detail = constraint_ok(c, trial, just_part=p)
                if not good:
                    ok = False
                    bad = detail
                    break
            if not ok:
                conflict_log.append({"part": p, "candidate": code,
                                     "reason": "pattern_conflict", "detail": bad})
                continue
            assignment[p] = code
            used.add(code)
            if bt(i + 1):
                return True
            used.discard(code)
            del assignment[p]
        return False

    solved = bt(0)
    if solved:
        # Full cross-check (defensive; incremental checks already cover).
        for c in constraints:
            good, detail = constraint_ok(c, assignment)
            if not good:  # pragma: no cover
                return None, eval_report, [{"code": "joint_pattern_infeasible",
                                             "message": "联立即刻复核失败", "detail": detail}]
        return dict(assignment), eval_report, []

    # ---- diagnostics: why no joint selection
    blockers: list[dict[str, Any]] = []
    for rep in eval_report:
        for rj in rep["rejected"]:
            for reason in rj["reasons"]:
                blockers.append({"code": reason["code"], "part": rep["part"],
                                  "candidate": rj["code"], "message": reason["message"]})
    # Pattern mismatches against fixed retained pieces, per eligible candidate.
    for t in targets:
        p = t["part"]
        for code in domains[p]:
            for c in constraints:
                if c["pa"] != p and c["pb"] != p:
                    continue
                other = c["pb"] if c["pa"] == p else c["pa"]
                if other in target_set:
                    continue  # target-target conflict reported via joint scan below
                side_key = c["ka"] if c["pa"] == p else c["kb"]
                other_key = c["kb"] if c["pa"] == p else c["ka"]
                sa, ea = sig_for_code(code, *side_key)
                fixed_code = bundle["parts"][other]["installed_code"]
                sb, eb = sig_for_code(fixed_code, *other_key)
                if ea or eb or sa != sb:
                    blockers.append({
                        "code": "pattern_mismatch", "part": p, "candidate": code,
                        "seam": c["seam"], "seq": c["seq"],
                        "required_sig": sb, "actual_sig": sa,
                        "mate_part": other, "mate_instance": fixed_code,
                        "anchor": L.sig_key(*side_key),
                        "message": f"候选 {code} 在 {c['seam']}#{c['seq']} 的纹样 {sa} 与保留片 "
                                   f"{fixed_code}({other}) 的 {sb} 不匹配"})
    # Exhaustive-ish joint scan for target-target conflicts / duplicate domains.
    shared = set.intersection(*[set(domains[p]) for p in target_parts]) if target_parts else set()
    if shared and len(target_parts) > 1:
        blockers.append({"code": "same_physical_candidate_for_multiple_parts",
                         "candidates": sorted(shared),
                         "message": f"多个指定部位的备选清单包含同一实物 {sorted(shared)}，"
                                    "同一实物不能选两次；请为各部位提供不同已裁片"})
    # 把回溯中记录的替换片之间（及与已选片）纹样冲突转成显式阻碍。
    seen_conf: set[tuple] = set()
    for cl in conflict_log:
        if cl["reason"] != "pattern_conflict" or not cl.get("detail"):
            continue
        d = cl["detail"]
        key = (d.get("seam"), d.get("seq"), cl.get("part"), cl.get("candidate"),
               str(d.get("a")), str(d.get("b")))
        if key in seen_conf:
            continue
        seen_conf.add(key)
        blockers.append({
            "code": "pattern_mismatch", "part": cl["part"], "candidate": cl["candidate"],
            "seam": d.get("seam"), "seq": d.get("seq"), "a": d.get("a"), "b": d.get("b"),
            "message": f"候选 {cl['candidate']} 在接缝 {d.get('seam')}#{d.get('seq')} "
                       "与配套片的实裁纹样不一致，无法联立合格"})
    if any(rep["eligible_candidates"] for rep in eval_report) and not any(
            b["code"] in ("pattern_mismatch", "same_physical_candidate_for_multiple_parts")
            for b in blockers):
        blockers.append({"code": "joint_pattern_infeasible",
                         "message": "各部位虽有合格备选，但无法在全部接缝锚点上联立配套",
                         "conflicts": conflict_log[-20:]})
    return None, eval_report, blockers


def build_plan(conn, costume_id: int, req_targets: list[dict[str, Any]],
               round_originals: set[str]) -> dict[str, Any]:
    """Full minimal-unpick plan. Raises ApiError(422) with blockers when impossible."""
    bundle = _load_bundle(conn, costume_id)
    target_parts = [t["part"] for t in req_targets]

    unpick_order, route_choice_all, unpick_count, closure_blockers = _optimize_unpicks(
        bundle, target_parts)
    if closure_blockers:
        raise ApiError(422, "no_rework_plan",
                       "施工通路/不可拆缝使换片无法以现有实物完成",
                       {"costume_id": costume_id, "blockers": closure_blockers})

    assignment, evaluation, blockers = _plan_assignment(conn, bundle, req_targets, round_originals)
    if assignment is None:
        raise ApiError(422, "no_rework_plan",
                       "无法用所列已裁片联立出合格换片方案（不发布半张返工单）",
                       {"costume_id": costume_id, "targets": req_targets,
                        "candidate_evaluation": evaluation,
                        "blockers": blockers})

    open_now = {c for c, s in bundle["seams"].items() if s["state"] == "open"}
    resew_set = open_now | set(unpick_order)
    resew_order = _order_resews(bundle, resew_set)

    actions: list[dict[str, Any]] = []
    for scode in unpick_order:
        ri = route_choice_all.get(scode)
        route = next((r for r in bundle["seams"][scode]["pathways"]
                      if r["path_index"] == ri), None) if ri is not None else None
        actions.append({"kind": "unpick_seam", "target": scode, "instance_code": "",
                        "detail": {"route_index": ri,
                                   "route_label": route["label"] if route else "直接操作（无通路要求）",
                                   "requires": route["requires"] if route else []}})
    for p in target_parts:
        cur = bundle["parts"][p]["installed_code"]
        if cur:
            actions.append({"kind": "remove_piece", "target": p, "instance_code": cur,
                            "detail": {"expected_instance": cur,
                                        "piece_code": bundle["parts"][p]["piece_code"]}})
    for p in target_parts:
        code = assignment[p]
        req = next(t for t in req_targets if t["part"] == p)
        actions.append({"kind": "install_piece", "target": p, "instance_code": code,
                        "detail": {"piece_code": bundle["parts"][p]["piece_code"],
                                   "requested_candidates": req["candidates"],
                                   "selected": code}})
    for scode in resew_order:
        s = bundle["seams"][scode]
        actions.append({"kind": "resew_seam", "target": scode, "instance_code": "",
                        "detail": {"anchors": [{"seq": pr["seq"],
                                                 "a": f"{s['part_a']}:{L.sig_key(pr['a_anchor_seam'], pr['a_anchor_seq'])}",
                                                 "b": f"{s['part_b']}:{L.sig_key(pr['b_anchor_seam'], pr['b_anchor_seq'])}"}
                                                for pr in s["pairs"]]}})

    summary = {
        "objective": "从当前实际状态起拆缝动作次数最少（并列方案确定性任选）",
        "unpick_count": unpick_count,
        "unpick_seams": unpick_order,
        "route_choices": {s: ({"path_index": route_choice_all.get(s),
                               "requires": (next((r["requires"] for r in bundle["seams"][s]["pathways"]
                                                  if r["path_index"] == route_choice_all.get(s)), [])
                                            if route_choice_all.get(s) is not None else [])})
                          for s in unpick_order},
        "resew_seams": resew_order,
        "assignment": assignment,
        "action_kinds": [a["kind"] for a in actions],
        "candidate_evaluation": evaluation,
    }
    return {"bundle": bundle, "actions": actions, "summary": summary,
            "assignment": assignment, "unpick_count": unpick_count}


# ============================================================ orders

def _new_order_code(conn, prefix: str) -> str:
    for _ in range(10):
        code = f"{prefix}-{uuid.uuid4().hex[:8].upper()}"
        if not conn.execute("SELECT 1 FROM rw_orders WHERE code=?", (code,)).fetchone():
            return code
    raise ApiError(500, "code_generation_failed", "返工单号生成失败")


def _insert_order_with_actions(conn, *, round_id: int, costume_id: int, code: str,
                               seq_in_round: int, request: dict[str, Any],
                               plan: dict[str, Any]) -> int:
    cur = conn.execute(
        """INSERT INTO rw_orders(code,round_id,costume_id,seq_in_round,status,
                                 request_json,plan_summary_json,created_at,published_at)
           VALUES (?,?,?,?, 'effective',?,?,?,?)""",
        (code, round_id, costume_id, seq_in_round, dump(request), dump(plan["summary"]),
         now_iso(), now_iso()))
    oid = cur.lastrowid
    for seq, a in enumerate(plan["actions"], start=1):
        conn.execute(
            """INSERT INTO rw_actions(order_id,seq,kind,target,instance_code,detail_json,created_at)
               VALUES (?,?,?,?,?,?,?)""",
            (oid, seq, a["kind"], a["target"], a.get("instance_code", ""),
             dump(a.get("detail", {})), now_iso()))
    return oid


def create_rework_order(conn, payload: dict[str, Any]) -> dict[str, Any]:
    """First rework order for a costume: opens a new round and publishes the
    minimal plan atomically (no order on infeasibility)."""
    costume_key = payload.get("costume_id") or payload.get("costume_code") or payload.get("costume")
    if costume_key is None:
        raise ApiError(400, "bad_request", "需要 costume_id 或 costume_code")
    code = str(payload.get("code") or "").strip()
    with svc.immediate(conn):
        costume = get_costume_or_404(conn, costume_key)
        existing_round = conn.execute(
            "SELECT * FROM rw_rounds WHERE costume_id=? AND status='active' ORDER BY id DESC LIMIT 1",
            (costume["id"],)).fetchone()
        if existing_round is not None:
            eff = conn.execute(
                "SELECT id,code FROM rw_orders WHERE round_id=? AND status='effective'",
                (existing_round["id"],)).fetchone()
            raise ApiError(409, "active_rework_exists",
                           f"戏服 {costume['code']} 已有进行中的返工轮次 {existing_round['code']}"
                           + (f"（生效工单 {eff['code']}）" if eff else "")
                           + "；如需换备选片请调用换单接口 POST /api/rework/rounds/{round_id}/reissue",
                           {"round_id": existing_round["id"],
                            "effective_order_id": eff["id"] if eff else None})
        bundle = _load_bundle(conn, costume["id"])
        targets = _parse_targets(payload, bundle)
        # 首轮原件 = 指定部位当前实装
        originals = {t["part"]: bundle["parts"][t["part"]]["installed_code"] for t in targets}
        if any(not c for c in originals.values()):
            raise ApiError(409, "target_part_empty",
                           "指定换件部位当前没有在装实物，无法登记本轮原件")
        plan = build_plan(conn, costume["id"], targets, set(originals.values()))
        if code and conn.execute("SELECT 1 FROM rw_orders WHERE code=?", (code,)).fetchone():
            raise ApiError(409, "rework_order_exists", f"返工单号 {code} 已存在")
        round_code = f"RW-R{costume['id']}-{uuid.uuid4().hex[:6].upper()}"
        rc = conn.execute(
            "INSERT INTO rw_rounds(costume_id,code,status,created_at) VALUES (?,?, 'active',?)",
            (costume["id"], round_code, now_iso()))
        rid = rc.lastrowid
        for p, orig in originals.items():
            conn.execute(
                "INSERT INTO rw_round_targets(round_id,part_code,original_code) VALUES (?,?,?)",
                (rid, p, orig))
        ocode = code or _new_order_code(conn, f"RW-{costume['code']}")
        oid = _insert_order_with_actions(
            conn, round_id=rid, costume_id=costume["id"], code=ocode, seq_in_round=1,
            request={"targets": targets}, plan=plan)
        conn.execute("UPDATE rw_costumes SET status='reworking' WHERE id=?", (costume["id"],))
        svc.event(conn, "rw_order_published",
                  {"order_id": oid, "code": ocode, "round_id": rid, "costume_code": costume["code"],
                   "targets": [t["part"] for t in targets],
                   "assignment": plan["summary"]["assignment"],
                   "unpick_count": plan["unpick_count"],
                   "action_count": len(plan["actions"])})
    return get_order_detail(conn, oid)


def reissue_order(conn, round_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    """换单：same designated parts, new candidate lists; re-plan from the live
    state.  The current effective order is superseded; its done actions remain
    as 实绩 and its pending actions stop being valid."""
    code = str(payload.get("code") or "").strip()
    with svc.immediate(conn):
        rrow = conn.execute("SELECT * FROM rw_rounds WHERE id=?", (int(round_id),)).fetchone()
        if rrow is None:
            raise ApiError(404, "round_not_found", f"返工轮次 {round_id} 不存在")
        rnd = dict(rrow)
        if rnd["status"] != "active":
            raise ApiError(409, "round_completed", f"返工轮次 {rnd['code']} 已完成，不能换单")
        old = conn.execute(
            "SELECT * FROM rw_orders WHERE round_id=? AND status='effective' ORDER BY id DESC LIMIT 1",
            (round_id,)).fetchone()
        if old is None:
            raise ApiError(409, "no_effective_order", "该轮次没有生效工单（可能已全部完工）")
        old = dict(old)
        old_targets = [dict(r) for r in conn.execute(
            "SELECT part_code,original_code FROM rw_round_targets WHERE round_id=? ORDER BY id",
            (round_id,)).fetchall()]
        old_part_set = {t["part_code"] for t in old_targets}
        originals = {t["part_code"]: t["original_code"] for t in old_targets}

        bundle = _load_bundle(conn, rnd["costume_id"])
        new_targets = _parse_targets(payload, bundle)
        new_part_set = {t["part"] for t in new_targets}
        if new_part_set != old_part_set:
            raise ApiError(400, "reissue_targets_changed",
                           "换单只能保持本轮指定换件部位不变；如需更换部位请新开返工轮次",
                           {"round_parts": sorted(old_part_set),
                            "requested_parts": sorted(new_part_set)})
        # 以轮次登记的原件为准做“本轮原件不可复用”核对
        plan = build_plan(conn, rnd["costume_id"], new_targets, set(originals.values()))

        if code and conn.execute("SELECT 1 FROM rw_orders WHERE code=?", (code,)).fetchone():
            raise ApiError(409, "rework_order_exists", f"返工单号 {code} 已存在")
        done_count = conn.execute(
            "SELECT COUNT(*) c FROM rw_actions WHERE order_id=? AND status='done'",
            (old["id"],)).fetchone()["c"]
        total_count = conn.execute(
            "SELECT COUNT(*) c FROM rw_actions WHERE order_id=?", (old["id"],)).fetchone()["c"]
        conn.execute("UPDATE rw_orders SET status='superseded' WHERE id=?", (old["id"],))
        ocode = code or _new_order_code(conn, f"RW-R{round_id}")
        oid = _insert_order_with_actions(
            conn, round_id=round_id, costume_id=rnd["costume_id"], code=ocode,
            seq_in_round=old["seq_in_round"] + 1, request={"targets": new_targets,
                                                            "reissued_from": old["code"]},
            plan=plan)
        svc.event(conn, "rw_order_reissued",
                  {"new_order_id": oid, "new_code": ocode, "old_order_id": old["id"],
                   "old_code": old["code"], "round_id": round_id,
                   "old_done_actions": done_count, "old_total_actions": total_count,
                   "new_unpick_count": plan["unpick_count"],
                   "new_action_count": len(plan["actions"]),
                   "assignment": plan["summary"]["assignment"]})
    return get_order_detail(conn, oid)


def list_orders(conn) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT o.*, c.code AS costume_code, c.name AS costume_name, r.code AS round_code
           FROM rw_orders o
           JOIN rw_costumes c ON c.id=o.costume_id
           JOIN rw_rounds r ON r.id=o.round_id
           ORDER BY o.id DESC""").fetchall()
    out = []
    for r in rows:
        d = _order_ser(r)
        d["done_actions"] = conn.execute(
            "SELECT COUNT(*) c FROM rw_actions WHERE order_id=? AND status='done'", (r["id"],)
        ).fetchone()["c"]
        d["total_actions"] = conn.execute(
            "SELECT COUNT(*) c FROM rw_actions WHERE order_id=?", (r["id"],)
        ).fetchone()["c"]
        out.append(d)
    return out


def get_round_detail(conn, round_id: int) -> dict[str, Any]:
    rrow = conn.execute(
        """SELECT r.*, c.code AS costume_code, c.name AS costume_name
           FROM rw_rounds r JOIN rw_costumes c ON c.id=r.costume_id WHERE r.id=?""",
        (round_id,)).fetchone()
    if rrow is None:
        raise ApiError(404, "round_not_found", f"返工轮次 {round_id} 不存在")
    rnd = dict(rrow)
    rnd["targets"] = [dict(t) for t in conn.execute(
        "SELECT part_code,original_code FROM rw_round_targets WHERE round_id=? ORDER BY id",
        (round_id,)).fetchall()]
    rnd["orders"] = list_orders(conn)
    rnd["orders"] = [o for o in rnd["orders"] if o["round_id"] == round_id]
    return rnd


def get_order_detail(conn, order_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM rw_orders WHERE id=?", (order_id,)).fetchone()
    if row is None:
        raise ApiError(404, "rework_order_not_found", f"返工单 {order_id} 不存在")
    order = _order_ser(row)
    rrow = conn.execute("SELECT * FROM rw_rounds WHERE id=?", (order["round_id"],)).fetchone()
    order["round"] = dict(rrow) if rrow else None
    order["costume_code"] = conn.execute(
        "SELECT code FROM rw_costumes WHERE id=?", (order["costume_id"],)).fetchone()["code"]
    targets = [dict(t) for t in conn.execute(
        "SELECT part_code,original_code FROM rw_round_targets WHERE round_id=? ORDER BY id",
        (order["round_id"],)).fetchall()]
    actions = [_action_ser(r) for r in conn.execute(
        "SELECT * FROM rw_actions WHERE order_id=? ORDER BY seq", (order_id,)).fetchall()]
    bundle = _load_bundle(conn, order["costume_id"])
    installations = [{"part_code": p["code"], "part_name": p["name"],
                      "piece_code": p["piece_code"], "instance_code": p["installed_code"],
                      "cut_status": (bundle["cut_pieces"].get(p["installed_code"], {}).get("status")
                                     if p["installed_code"] else None)}
                     for p in bundle["parts"].values()]
    seam_states = {c: s["state"] for c, s in bundle["seams"].items()}
    blockers: list[dict[str, Any]] = []
    if order["status"] == "effective":
        blockers = _projected_blockers(bundle, actions)
    pending = [a for a in actions if a["status"] == "pending"]
    return {
        "order": order,
        "round_targets": targets,
        "actions": actions,
        "state": {
            "installations": installations,
            "seams": [{"code": s["code"], "name": s["name"], "state": s["state"],
                       "removable": s["removable"]} for s in bundle["seams"].values()],
            "open_seams": sorted(c for c, st in seam_states.items() if st == "open"),
        },
        "remaining_actions": [{"seq": a["seq"], "kind": a["kind"], "target": a["target"],
                               "instance_code": a["instance_code"]} for a in pending],
        "blockers": blockers,
        "progress": {"total": len(actions), "done": len(actions) - len(pending),
                     "pending": len(pending)},
        "completed": order["status"] == "completed",
    }


# ============================================================ step execution

def _incident_seams_open(conn, costume_id: int, part_code: str) -> list[str]:
    rows = conn.execute(
        "SELECT code,state FROM rw_seams WHERE costume_id=? AND (part_a=? OR part_b=?)",
        (costume_id, part_code, part_code)).fetchall()
    return [r["code"] for r in rows if r["state"] != "open"]


def _apply_action(conn, order: dict[str, Any], action: dict[str, Any],
                  reporter: str, note: str) -> dict[str, Any]:
    """Perform the single state transition for one action with live guards.

    Raises ApiError (transaction rolls back) on any rule violation.
    """
    cid = order["costume_id"]
    bundle = _load_bundle(conn, cid)
    seam_states = {c: s["state"] for c, s in bundle["seams"].items()}
    kind, target = action["kind"], action["target"]
    detail = action.get("detail") or {}
    result: dict[str, Any] = {"kind": kind, "target": target}

    if kind == "unpick_seam":
        seam = bundle["seams"].get(target)
        if seam is None:
            raise ApiError(404, "seam_not_found", f"接缝 {target} 不存在")
        if not seam["removable"]:
            raise ApiError(409, "seam_locked",
                           f"接缝 {seam['name'] or target} 本次标为不可拆，不能打开",
                           {"seam": target})
        if seam["state"] != "sewn":
            raise ApiError(409, "seam_not_sewn",
                           f"接缝 {target} 当前状态 {seam['state']}，无需/不能再拆",
                           {"seam": target, "state": seam["state"]})
        # 通路核对：工单选定的通路必须此刻已全部打开其外缝前提；
        # 同时接受任意一条当前已满足的通路（规则：任一通路打开即可）。
        acc = seam_accessibility(seam, seam_states)
        ri = detail.get("route_index")
        if seam["pathways"]:
            planned = next((rt for rt in seam["pathways"]
                            if rt["path_index"] == ri), None)
            if planned is not None and not all(seam_states.get(r) == "open" for r in planned["requires"]):
                raise ApiError(409, "pathway_not_open",
                               f"拆 {target} 的计划通路前提尚未全部打开: "
                               f"{planned['requires']}（当前 { {r: seam_states.get(r) for r in planned['requires']} }）",
                               {"seam": target, "route_index": ri, "requires": planned["requires"]})
            if not acc["accessible"]:
                raise ApiError(409, "pathway_not_open",
                               f"接缝 {target} 是内缝，登记的施工通路均未满足（需任一通路的外缝全部打开）",
                               {"seam": target, "routes": acc["routes"]})
        conn.execute("UPDATE rw_seams SET state='open' WHERE id=?", (seam["id"],))
        result.update({"opened": target, "via_route": acc["satisfied_route"],
                       "route_label": (next((rt["label"] for rt in seam["pathways"]
                                             if rt["path_index"] == acc["satisfied_route"]),
                                            "直接") if acc["satisfied_route"] is not None else "直接操作")})

    elif kind == "remove_piece":
        part = bundle["parts"].get(target)
        if part is None:
            raise ApiError(404, "part_not_found", f"部位 {target} 不存在")
        expected = action.get("instance_code") or detail.get("expected_instance")
        current = part["installed_code"]
        if not current:
            raise ApiError(409, "part_already_empty",
                           f"部位 {target} 已经没有在装实物（取片可能已完成）")
        if expected and current != expected:
            raise ApiError(409, "part_occupant_changed",
                           f"部位 {target} 当前装的是 {current}，工单要求取下 {expected}；"
                           "请按实际状态换单后再施工",
                           {"part": target, "current": current, "expected": expected})
        still_sewn = _incident_seams_open(conn, cid, target)
        if still_sewn:
            raise ApiError(409, "seams_not_open_for_part",
                           f"取下 {target} 前，涉及该部位的缝必须全部打开；仍缝合: {still_sewn}",
                           {"part": target, "still_sewn": still_sewn})
        conn.execute("UPDATE rw_parts SET installed_code=NULL WHERE id=?", (part["id"],))
        result.update({"removed": current, "part": target,
                       "note": "实物已取下登记为离身；本轮原件不可再用作本轮替换片；"
                               "已裁耗用布卷格不释放"})

    elif kind == "install_piece":
        part = bundle["parts"].get(target)
        if part is None:
            raise ApiError(404, "part_not_found", f"部位 {target} 不存在")
        code = action["instance_code"]
        cp = bundle["cut_pieces"].get(code)
        if cp is None:
            raise ApiError(409, "replacement_unavailable",
                           f"新装片 {code} 不在已裁实物台账（尚未实裁或编号无效）",
                           {"instance": code})
        if cp["status"] != "cut":
            raise ApiError(409, "replacement_unavailable",
                           f"新装片 {code} 当前状态 {cp['status']}，不能装片",
                           {"instance": code, "status": cp["status"]})
        if cp["piece_code"] != part["piece_code"]:
            raise ApiError(409, "install_template_mismatch",
                           f"实物 {code} 模板 {cp['piece_code']} 与部位 {target} 模板 "
                           f"{part['piece_code']} 不符",
                           {"part": target, "instance": code,
                            "part_template": part["piece_code"],
                            "instance_template": cp["piece_code"]})
        if part["installed_code"] is not None:
            raise ApiError(409, "part_not_empty",
                           f"部位 {target} 仍装着 {part['installed_code']}；不可用的片也仍占着实体部位，"
                           "须先实际取下（办理对应取片动作）",
                           {"part": target, "current": part["installed_code"]})
        clash = conn.execute(
            "SELECT c.code AS costume_code, p.code AS part_code FROM rw_parts p "
            "JOIN rw_costumes c ON c.id=p.costume_id WHERE p.installed_code=? AND p.id<>?",
            (code, part["id"])).fetchone()
        if clash is not None:
            raise ApiError(409, "piece_already_installed",
                           f"实物 {code} 已装在戏服 {clash['costume_code']} 的部位 {clash['part_code']}",
                           {"instance": code, "location": dict(clash)})
        still_sewn = _incident_seams_open(conn, cid, target)
        if still_sewn:
            raise ApiError(409, "seams_not_open_for_part",
                           f"装上 {target} 前，涉及该部位的缝必须全部打开；仍缝合: {still_sewn}",
                           {"part": target, "still_sewn": still_sewn})
        # 及早核对：与当前已有实物的相邻锚点必须匹配（其余目标部位可能尚空，
        # 最终投影预检与复缝动作会做全量核对）。
        partial_mismatch = []
        for scode, s in bundle["seams"].items():
            if s["part_a"] != target and s["part_b"] != target:
                continue
            other = s["part_b"] if s["part_a"] == target else s["part_a"]
            other_code = bundle["parts"][other]["installed_code"]
            if not other_code:
                continue
            for pr in s["pairs"]:
                if s["part_a"] == target:
                    my_key = (pr["a_anchor_seam"], pr["a_anchor_seq"])
                    ot_key = (pr["b_anchor_seam"], pr["b_anchor_seq"])
                else:
                    my_key = (pr["b_anchor_seam"], pr["b_anchor_seq"])
                    ot_key = (pr["a_anchor_seam"], pr["a_anchor_seq"])
                my_sig = cp["anchor_sigs"].get(L.sig_key(*my_key))
                ot_cp = bundle["cut_pieces"].get(other_code)
                ot_sig = (ot_cp["anchor_sigs"].get(L.sig_key(*ot_key)) if ot_cp else None)
                if my_sig is None or ot_sig is None or list(my_sig) != list(ot_sig):
                    partial_mismatch.append({"seam": scode, "seq": pr["seq"],
                                             "my_sig": my_sig, "mate_sig": ot_sig,
                                             "mate_instance": other_code})
        if partial_mismatch:
            raise ApiError(409, "install_pattern_mismatch",
                           f"新装片 {code} 与在装相邻片的实裁纹样锚点不匹配",
                           {"part": target, "instance": code, "mismatches": partial_mismatch})
        try:
            conn.execute("UPDATE rw_parts SET installed_code=? WHERE id=?", (code, part["id"]))
        except sqlite3.IntegrityError as e:
            raise ApiError(409, "piece_already_installed",
                           f"并发装片冲突：实物 {code} 已被其他办理装入某部位 ({e})")
        result.update({"installed": code, "part": target})

    elif kind == "resew_seam":
        seam = bundle["seams"].get(target)
        if seam is None:
            raise ApiError(404, "seam_not_found", f"接缝 {target} 不存在")
        if seam["state"] != "open":
            raise ApiError(409, "seam_not_open",
                           f"接缝 {target} 当前状态 {seam['state']}，只有已拆开的缝才能复缝",
                           {"seam": target, "state": seam["state"]})
        pa = bundle["parts"][seam["part_a"]]
        pb = bundle["parts"][seam["part_b"]]
        if not pa["installed_code"] or not pb["installed_code"]:
            raise ApiError(409, "resew_endpoint_missing_piece",
                           "复缝时两端部位都须已有实物",
                           {"seam": target,
                            "a": {"part": pa["code"], "instance": pa["installed_code"]},
                            "b": {"part": pb["code"], "instance": pb["installed_code"]}})
        # 复缝同样要求任一施工通路此刻可进入（顺序保证外缝最后复缝）。
        acc = seam_accessibility(seam, seam_states)
        if seam["pathways"] and not acc["accessible"]:
            raise ApiError(409, "pathway_not_open_for_resew",
                           f"复缝 {target} 时其施工通路均不满足（需任一通路外缝仍处于打开状态）",
                           {"seam": target, "routes": acc["routes"]})
        checked = []
        for pr in seam["pairs"]:
            sa, ea, ia = _sig_of(bundle, seam["part_a"], pr["a_anchor_seam"], pr["a_anchor_seq"])
            sb, eb, ib = _sig_of(bundle, seam["part_b"], pr["b_anchor_seam"], pr["b_anchor_seq"])
            if ea or eb:
                raise ApiError(409, "resew_anchor_uncheckable",
                               f"复缝 {target}#{pr['seq']} 无法核对纹样: {ea or eb}",
                               {"seam": target, "seq": pr["seq"]})
            if sa != sb:
                raise ApiError(409, "resew_pattern_mismatch",
                               f"复缝 {target} 第 {pr['seq']} 对锚点实裁纹样不匹配，不能缝合",
                               {"seam": target, "seq": pr["seq"],
                                "a": {"instance": ia, "sig": sa},
                                "b": {"instance": ib, "sig": sb}})
            checked.append({"seq": pr["seq"], "matched": True, "sig": sa})
        conn.execute("UPDATE rw_seams SET state='sewn' WHERE id=?", (seam["id"],))
        result.update({"resewn": target, "anchors_checked": checked,
                       "anchors_matched": len(checked)})
    else:  # pragma: no cover
        raise ApiError(400, "bad_action_kind", f"未知动作类型 {kind}")

    result["reporter"] = reporter
    if note:
        result["note"] = note
    return result


def complete_rework_action(conn, order_id: int, seq: int, payload: dict[str, Any]) -> dict[str, Any]:
    """Report completion of the next action.  Successful re-report of a done
    action returns the original result and never executes again."""
    try:
        seq = int(seq)
    except (TypeError, ValueError):
        raise ApiError(400, "bad_seq", "动作序号 seq 必须是整数")
    report_id = str(payload.get("report_id") or "").strip()
    reporter = str(payload.get("reporter") or "缝纫师")
    note = str(payload.get("note") or "")

    replay: dict[str, Any] | None = None
    is_replay = False
    completed_now = False
    blocked_error: ApiError | None = None
    with svc.immediate(conn):
        orow = conn.execute("SELECT * FROM rw_orders WHERE id=?", (order_id,)).fetchone()
        if orow is None:
            raise ApiError(404, "rework_order_not_found", f"返工单 {order_id} 不存在")
        order = dict(orow)
        arow = conn.execute("SELECT * FROM rw_actions WHERE order_id=? AND seq=?",
                            (order_id, seq)).fetchone()
        if arow is None:
            raise ApiError(404, "action_not_found", f"返工单 {order_id} 没有第 {seq} 步动作")
        action = _action_ser(arow)

        if action["status"] == "done":
            # 成功回报重送：返回原结果，不再执行。
            is_replay = True
            replay = {"seq": seq, "kind": action["kind"], "target": action["target"],
                      "report_id": action["report_id"], "completed_at": action["completed_at"],
                      "result": action["result"]}
        else:
            if order["status"] != "effective":
                eff = conn.execute(
                    "SELECT id,code FROM rw_orders WHERE round_id=? AND status='effective'",
                    (order["round_id"],)).fetchone()
                raise ApiError(409, "order_not_effective",
                               f"工单 {order['code']} 当前状态 {order['status']}，其未办动作已失效；"
                               + (f"当前生效工单为 {eff['code']} (id={eff['id']})" if eff else ""),
                               {"order_status": order["status"],
                                "effective_order_id": eff["id"] if eff else None})
            next_seq = conn.execute(
                "SELECT MIN(seq) AS m FROM rw_actions WHERE order_id=? AND status='pending'",
                (order_id,)).fetchone()["m"]
            if next_seq != seq:
                raise ApiError(409, "step_out_of_order",
                               f"每步成功后才能办下一步：当前应回报第 {next_seq} 步，"
                               f"不能直接回报第 {seq} 步",
                               {"next_seq": next_seq, "requested_seq": seq})
            if report_id:
                dup = conn.execute(
                    "SELECT id FROM rw_actions WHERE report_id=? AND id<>?",
                    (report_id, action["id"])).fetchone()
                if dup is not None:
                    raise ApiError(409, "duplicate_report_id",
                                   f"回报号 {report_id} 已用于其他动作")
            bundle = _load_bundle(conn, order["costume_id"])
            all_rows = [_action_ser(r) for r in conn.execute(
                "SELECT * FROM rw_actions WHERE order_id=? ORDER BY seq", (order_id,)).fetchall()]
            blockers = _projected_blockers(bundle, all_rows)
            if blockers:
                # 审计事件先随事务提交；错误在事务外抛出（否则事件会随回滚丢失）。
                svc.event(conn, "rw_step_blocked",
                          {"order_id": order_id, "seq": seq, "kind": action["kind"],
                           "blockers": blockers})
                blocked_error = ApiError(409, "rework_continuation_blocked",
                                         "按当前实际状态继续执行已不能恢复合格戏服：请补报问题并换单",
                                         {"order_id": order_id, "seq": seq, "blockers": blockers})
            else:
                result = _apply_action(conn, order, action, reporter, note)
                ts = now_iso()
                try:
                    conn.execute(
                        """UPDATE rw_actions SET status='done', report_id=?, reporter=?, note=?,
                                                  result_json=?, completed_at=? WHERE id=?""",
                        (report_id, reporter, note, dump(result), ts, action["id"]))
                except sqlite3.IntegrityError as e:
                    raise ApiError(409, "duplicate_report_id", f"回报号冲突: {e}")
                svc.event(conn, f"rw_{action['kind']}_done",
                          {"order_id": order_id, "seq": seq, "target": action["target"],
                           "instance": action["instance_code"], "reporter": reporter})
                remaining = conn.execute(
                    "SELECT COUNT(*) c FROM rw_actions WHERE order_id=? AND status='pending'",
                    (order_id,)).fetchone()["c"]
                if remaining == 0:
                    final_bundle = _load_bundle(conn, order["costume_id"])
                    live_inst = {p["code"]: p["installed_code"] for p in final_bundle["parts"].values()}
                    live_states = {c: s["state"] for c, s in final_bundle["seams"].items()}
                    final_blockers = _state_blockers(final_bundle, live_inst, live_states)
                    if final_blockers:
                        raise ApiError(409, "rework_final_invalid",
                                       "全部动作结束但最终核对未通过（本步回滚）",
                                       {"blockers": final_blockers})
                    conn.execute("UPDATE rw_orders SET status='completed', completed_at=? WHERE id=?",
                                 (ts, order_id))
                    conn.execute("UPDATE rw_rounds SET status='completed', completed_at=? WHERE id=?",
                                 (ts, order["round_id"]))
                    conn.execute("UPDATE rw_costumes SET status='reworked' WHERE id=?",
                                 (order["costume_id"],))
                    svc.event(conn, "rw_order_completed",
                              {"order_id": order_id, "code": order["code"],
                               "round_id": order["round_id"], "costume_id": order["costume_id"]})
                    completed_now = True
                replay = {"seq": seq, "kind": action["kind"], "target": action["target"],
                          "report_id": report_id, "completed_at": ts, "result": result}

    if blocked_error is not None:
        raise blocked_error
    detail = get_order_detail(conn, order_id)
    return {"ok": True, "replayed": is_replay, "report": replay,
            "completed_now": completed_now, "order_detail": detail}
