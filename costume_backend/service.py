"""Business operations for the costume cutting backend.

All mutating workflows run inside ``BEGIN IMMEDIATE`` transactions so that
concurrent order claims and warehouse defect entries are serialised at the
SQLite level.  The ``occupancy`` primary key is the last line of defence
against using one grid cell twice.
"""
from __future__ import annotations

import sqlite3
import uuid
from collections import defaultdict
from typing import Any

import layout as L
from db import (
    connect, dump, immediate, init_db, loads, now_iso, row_to_dict,
)


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details: Any = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}


# ---------------------------------------------------------------- helpers

def event(conn, kind: str, payload: dict[str, Any]) -> None:
    conn.execute("INSERT INTO events(ts, kind, payload_json) VALUES (?,?,?)",
                 (now_iso(), kind, dump(payload)))


def get_order_or_404(conn, order_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    if row is None:
        raise ApiError(404, "order_not_found", f"裁单 {order_id} 不存在")
    return dict(row)


def get_roll_or_404(conn, roll_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM rolls WHERE id=?", (roll_id,)).fetchone()
    if row is None:
        raise ApiError(404, "roll_not_found", f"布卷 {roll_id} 不存在")
    return roll_ser(row)


def roll_ser(row) -> dict[str, Any]:
    d = dict(row)
    d["region_rects"] = loads(d.pop("region_json", "[[0,0,0,0]]"), [[0, 0, 0, 0]])
    return d


def piece_ser(row) -> dict[str, Any]:
    d = dict(row)
    d["cells"] = loads(d.pop("cells_json"), [])
    d["orientations"] = loads(d.pop("orientations_json"), [0])
    d["anchors"] = loads(d.pop("anchors_json"), [])
    return d


def placement_ser(row) -> dict[str, Any]:
    d = dict(row)
    d["cells"] = loads(d.pop("cells_json"), [])
    d["anchor_sigs"] = loads(d.pop("anchor_sigs_json"), {})
    return d


def _piece_by_id(conn, piece_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM pieces WHERE id=?", (piece_id,)).fetchone()
    if row is None:
        raise ApiError(404, "piece_not_found", f"裁片模板 {piece_id} 不存在")
    return piece_ser(row)


def _validate_cells(cells: Any, width: int | None = None, length: int | None = None,
                    *, allow_empty: bool = False) -> list[tuple[int, int]]:
    if not isinstance(cells, list) or (not cells and not allow_empty):
        raise ApiError(400, "bad_cells", "cells 必须是非空的 [x,y] 列表")
    out: list[tuple[int, int]] = []
    seen = set()
    for c in cells:
        if not isinstance(c, (list, tuple)) or len(c) != 2:
            raise ApiError(400, "bad_cells", f"非法格点: {c!r}")
        try:
            x, y = int(c[0]), int(c[1])
        except (TypeError, ValueError):
            raise ApiError(400, "bad_cells", f"格点坐标必须是整数: {c!r}")
        if width is not None and not (0 <= x < width):
            raise ApiError(400, "cell_out_of_range", f"x={x} 超出布卷宽度 {width}")
        if length is not None and not (0 <= y < length):
            raise ApiError(400, "cell_out_of_range", f"y={y} 超出布卷长度 {length}")
        if (x, y) not in seen:
            seen.add((x, y))
            out.append((x, y))
    return out


def _rect_to_cells(rect: Any, width: int, length: int) -> list[tuple[int, int]]:
    if not isinstance(rect, (list, tuple)) or len(rect) != 4:
        raise ApiError(400, "bad_rect", "rect 必须是 [x0,y0,x1,y1] 半开矩形")
    x0, y0, x1, y1 = (int(v) for v in rect)
    if not (0 <= x0 < x1 <= width and 0 <= y0 < y1 <= length):
        raise ApiError(400, "bad_rect",
                       f"矩形 {rect} 越界或为空 (布卷 {width}x{length})")
    return [(x, y) for y in range(y0, y1) for x in range(x0, x1)]


def _recompute_order_status(conn, order_id: int) -> str:
    rows = conn.execute("SELECT status FROM order_items WHERE order_id=?",
                        (order_id,)).fetchall()
    if not rows:
        status = "open"
    elif all(r["status"] == "confirmed" for r in rows):
        status = "completed"
    elif all(r["status"] in ("planned", "confirmed") for r in rows):
        status = "issued"
    else:
        status = "open"
    conn.execute("UPDATE orders SET status=? WHERE id=?", (status, order_id))
    return status


def _load_contexts(conn, only_active: bool = True) -> list[L.RollContext]:
    sql = "SELECT * FROM rolls"
    if only_active:
        sql += " WHERE status='active'"
    rolls = [roll_ser(r) for r in conn.execute(sql + " ORDER BY id").fetchall()]
    blocked: dict[int, set[tuple[int, int]]] = defaultdict(set)
    for r in conn.execute("SELECT roll_id, x, y FROM blocked_cells"):
        blocked[int(r["roll_id"])].add((int(r["x"]), int(r["y"])))
    occupied: dict[int, set[tuple[int, int]]] = defaultdict(set)
    for r in conn.execute("SELECT roll_id, x, y FROM occupancy"):
        occupied[int(r["roll_id"])].add((int(r["x"]), int(r["y"])))
    return [L.build_roll_context(roll, blocked.get(roll["id"], set()),
                                 occupied.get(roll["id"], set()))
            for roll in rolls]


def _groups_for_order(conn, order_id: int) -> tuple[list[dict[str, Any]], dict[int, dict[str, Any]], dict[str, list]]:
    items = [dict(r) for r in conn.execute(
        "SELECT * FROM order_items WHERE order_id=? ORDER BY id", (order_id,)).fetchall()]
    pieces: dict[int, dict[str, Any]] = {}
    for it in items:
        pieces[int(it["piece_id"])] = _piece_by_id(conn, int(it["piece_id"]))
    groups = L.build_seam_groups(items, pieces)
    return items, pieces, groups


# ---------------------------------------------------------------- rolls

def register_roll(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    code = str(payload.get("code") or "").strip()
    if not code:
        raise ApiError(400, "bad_roll", "布卷编号 code 必填")
    warp_axis = str(payload.get("warp_axis", "y")).lower()
    if warp_axis not in ("x", "y"):
        raise ApiError(400, "bad_warp_axis", "warp_axis 只能是 'x' 或 'y'")
    try:
        width = int(payload["width"]); length = int(payload["length"])
        rx = int(payload.get("repeat_x", 1)); ry = int(payload.get("repeat_y", 1))
        px = int(payload.get("phase_x", 0)); py = int(payload.get("phase_y", 0))
    except (KeyError, TypeError, ValueError):
        raise ApiError(400, "bad_roll", "width/length/repeat 必须是整数")
    if width <= 0 or length <= 0 or rx <= 0 or ry <= 0:
        raise ApiError(400, "bad_roll", "网格尺寸与周期必须为正整数")
    region = payload.get("region_rects")
    if region is None:
        region = [[0, 0, width, length]]
    norm_region = []
    for r in region:
        x0, y0, x1, y1 = (int(v) for v in r)
        if not (0 <= x0 < x1 <= width and 0 <= y0 < y1 <= length):
            raise ApiError(400, "bad_region", f"可用区域矩形越界: {r}")
        norm_region.append([x0, y0, x1, y1])
    with immediate(conn):
        try:
            cur = conn.execute(
                """INSERT INTO rolls(code,name,width,length,warp_axis,repeat_x,repeat_y,
                                     phase_x,phase_y,region_json,note,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (code, str(payload.get("name", "")), width, length, warp_axis,
                 rx, ry, px % rx, py % ry, dump(norm_region),
                 str(payload.get("note", "")), now_iso()))
        except Exception as e:  # UNIQUE code
            if "UNIQUE" in str(e):
                raise ApiError(409, "roll_exists", f"布卷编号 {code} 已存在")
            raise
        rid = cur.lastrowid
        event(conn, "roll_registered", {"roll_id": rid, "code": code,
                                        "width": width, "length": length,
                                        "warp_axis": warp_axis,
                                        "repeat": [rx, ry], "phase": [px % rx, py % ry]})
    return get_roll_detail(conn, rid)


def list_rolls(conn) -> list[dict[str, Any]]:
    out = []
    for r in conn.execute("SELECT * FROM rolls ORDER BY id"):
        d = roll_ser(r)
        d["blocked_cells"] = conn.execute(
            "SELECT COUNT(*) c FROM blocked_cells WHERE roll_id=?", (d["id"],)).fetchone()["c"]
        d["occupied_cells"] = conn.execute(
            "SELECT COUNT(*) c FROM occupancy WHERE roll_id=?", (d["id"],)).fetchone()["c"]
        d["confirmed_cuts"] = conn.execute(
            "SELECT COUNT(*) c FROM placements WHERE roll_id=? AND status='confirmed'",
            (d["id"],)).fetchone()["c"]
        d["active_placements"] = conn.execute(
            "SELECT COUNT(*) c FROM placements WHERE roll_id=? AND status IN ('planned','confirmed')",
            (d["id"],)).fetchone()["c"]
        out.append(d)
    return out


def get_roll_detail(conn, roll_id: int) -> dict[str, Any]:
    d = get_roll_or_404(conn, roll_id)
    d["defects"] = [dict(r) for r in conn.execute(
        "SELECT id, cells_json, note, reporter, created_at FROM defects WHERE roll_id=? ORDER BY id",
        (roll_id,))]
    for df in d["defects"]:
        df["cells"] = loads(df.pop("cells_json"), [])
    d["short_cuts"] = [dict(r) for r in conn.execute(
        "SELECT id, y_from, note, reporter, created_at FROM short_cuts WHERE roll_id=? ORDER BY id",
        (roll_id,))]
    return d


def roll_grid(conn, roll_id: int) -> dict[str, Any]:
    roll = get_roll_or_404(conn, roll_id)
    blocked_kind: dict[tuple[int, int], str] = {}
    for r in conn.execute("SELECT x,y,kind FROM blocked_cells WHERE roll_id=?", (roll_id,)):
        blocked_kind[(int(r["x"]), int(r["y"]))] = r["kind"]
    occ: dict[tuple[int, int], dict[str, Any]] = {}
    for r in conn.execute(
        """SELECT o.x, o.y, o.placement_id, o.item_id, p.status AS pstatus,
                  oi.instance_code, pc.code AS piece_code
           FROM occupancy o
           JOIN placements p ON p.id=o.placement_id
           JOIN order_items oi ON oi.id=o.item_id
           JOIN pieces pc ON pc.id=p.piece_id
           WHERE o.roll_id=?""", (roll_id,)):
        occ[(int(r["x"]), int(r["y"]))] = dict(r)
    cells = []
    for y in range(int(roll["length"])):
        for x in range(int(roll["width"])):
            key = (x, y)
            if key in occ:
                o = occ[key]
                cells.append({"x": x, "y": y, "state": "occupied",
                              "placement_id": o["placement_id"], "item_id": o["item_id"],
                              "instance_code": o["instance_code"], "piece_code": o["piece_code"],
                              "placement_status": o["pstatus"]})
            elif key in blocked_kind:
                cells.append({"x": x, "y": y, "state": "blocked",
                              "kind": blocked_kind[key]})
            elif not _cell_in_region(roll, x, y):
                cells.append({"x": x, "y": y, "state": "outside_region"})
            else:
                cells.append({"x": x, "y": y, "state": "available"})
    ascii_rows = []
    pids = sorted({o["placement_id"] for o in occ.values()})
    char_for = {pid: chr(ord("A") + i) if i < 26 else "?" for i, pid in enumerate(pids)}
    for y in range(int(roll["length"])):
        line = []
        for x in range(int(roll["width"])):
            key = (x, y)
            if key in occ:
                line.append(char_for[occ[key]["placement_id"]])
            elif key in blocked_kind:
                line.append("#" if blocked_kind[key] == "defect" else "=")
            elif not _cell_in_region(roll, x, y):
                line.append(" ")
            else:
                line.append(".")
        ascii_rows.append("".join(line).rstrip())
    legend = {".".join(["."]): "可排格", "#": "疵点", "=": "短裁移除",
              "A-Z": "占用格(字母=落点)", " ": "可用区域外"}
    return {"roll": roll, "cells": cells, "ascii": "\n".join(ascii_rows),
            "placement_legend": {char_for[pid]: pid for pid in pids}, "legend": legend}


def _cell_in_region(roll: dict[str, Any], x: int, y: int) -> bool:
    return any(x0 <= x < x1 and y0 <= y < y1 for x0, y0, x1, y1 in roll["region_rects"])


# ---------------------------------------------------------------- pieces

def register_piece(conn, payload: dict[str, Any]) -> dict[str, Any]:
    code = str(payload.get("code") or "").strip()
    if not code:
        raise ApiError(400, "bad_piece", "裁片编号 code 必填")
    cells = L.normalize_cells(_validate_cells(payload.get("cells")))
    orientations = payload.get("orientations", [0])
    try:
        orientations = sorted({int(d) % 360 for d in orientations})
    except (TypeError, ValueError):
        raise ApiError(400, "bad_orientation", "朝向必须是角度整数")
    if any(d not in L.DEGREES for d in orientations):
        raise ApiError(400, "bad_orientation", f"允许朝向只能是 {L.DEGREES}")
    anchors = payload.get("anchors") or []
    norm_anchors = []
    for a in anchors:
        if not isinstance(a, dict) or not a.get("seam") or "seq" not in a:
            raise ApiError(400, "bad_anchor", "锚点必须包含 seam 与 seq")
        try:
            ax, ay, seq = int(a["x"]), int(a["y"]), int(a["seq"])
        except (KeyError, TypeError, ValueError):
            raise ApiError(400, "bad_anchor", f"非法锚点: {a!r}")
        norm_anchors.append({"id": str(a.get("id") or f"{a['seam']}-{seq}"),
                             "x": ax, "y": ay, "seam": str(a["seam"]), "seq": seq})
    side = str(payload.get("side", "none"))
    if side not in ("none", "left", "right"):
        raise ApiError(400, "bad_side", "side 只能是 none/left/right")
    with immediate(conn):
        try:
            cur = conn.execute(
                """INSERT INTO pieces(code,name,cells_json,orientations_json,side,
                                      pair_group,anchors_json,grain_axis,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (code, str(payload.get("name", "")), dump([list(c) for c in cells]),
                 dump(orientations), side, str(payload.get("pair_group", "")),
                 dump(norm_anchors), str(payload.get("grain_axis", "y")), now_iso()))
        except Exception as e:
            if "UNIQUE" in str(e):
                raise ApiError(409, "piece_exists", f"裁片编号 {code} 已存在")
            raise
        pid = cur.lastrowid
        event(conn, "piece_registered", {"piece_id": pid, "code": code,
                                          "cells": len(cells), "anchors": len(norm_anchors)})
    return get_piece(conn, pid)


def get_piece(conn, piece_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM pieces WHERE id=?", (piece_id,)).fetchone()
    if row is None:
        raise ApiError(404, "piece_not_found", f"裁片模板 {piece_id} 不存在")
    return piece_ser(row)


def list_pieces(conn) -> list[dict[str, Any]]:
    return [piece_ser(r) for r in conn.execute("SELECT * FROM pieces ORDER BY id")]


# ---------------------------------------------------------------- orders

def create_order(conn, payload: dict[str, Any]) -> dict[str, Any]:
    code = str(payload.get("code") or f"O-{uuid.uuid4().hex[:8].upper()}").strip()
    items_spec = payload.get("items")
    if not isinstance(items_spec, list) or not items_spec:
        raise ApiError(400, "bad_order", "订单 items 不能为空")
    with immediate(conn):
        exists = conn.execute("SELECT 1 FROM orders WHERE code=?", (code,)).fetchone()
        if exists:
            raise ApiError(409, "order_exists", f"裁单编号 {code} 已存在")
        cur = conn.execute(
            "INSERT INTO orders(code,costume_name,status,note,created_at) VALUES (?,?, 'open', ?,?)",
            (code, str(payload.get("costume_name", "")), str(payload.get("note", "")), now_iso()))
        order_id = cur.lastrowid
        seq = 0
        for spec in items_spec:
            if not isinstance(spec, dict):
                raise ApiError(400, "bad_order", f"非法 item: {spec!r}")
            piece = None
            if spec.get("piece_id") is not None:
                prow = conn.execute("SELECT * FROM pieces WHERE id=?", (int(spec["piece_id"]),)).fetchone()
                if prow is None:
                    raise ApiError(404, "piece_not_found", f"裁片模板 {spec['piece_id']} 不存在")
                piece = piece_ser(prow)
            elif spec.get("piece_code"):
                prow = conn.execute("SELECT * FROM pieces WHERE code=?", (str(spec["piece_code"]),)).fetchone()
                if prow is None:
                    raise ApiError(404, "piece_not_found", f"裁片编号 {spec['piece_code']} 不存在")
                piece = piece_ser(prow)
            else:
                raise ApiError(400, "bad_order", "每个 item 需要 piece_id 或 piece_code")
            qty = int(spec.get("qty", 1))
            if not 1 <= qty <= 100:
                raise ApiError(400, "bad_order", "qty 必须在 1..100")
            side = str(spec.get("side") or piece["side"])
            for _ in range(qty):
                seq += 1
                instance_code = f"{code}-{seq:02d}"
                conn.execute(
                    """INSERT INTO order_items(order_id,instance_code,piece_id,side,status,created_at)
                       VALUES (?,?,?,?, 'unplaced',?)""",
                    (order_id, instance_code, piece["id"], side, now_iso()))
        event(conn, "order_created", {"order_id": order_id, "code": code,
                                      "item_instances": seq,
                                      "auto_plan": bool(payload.get("auto_plan"))})
    return get_order_detail(conn, order_id)


def list_orders(conn) -> list[dict[str, Any]]:
    out = []
    for r in conn.execute("SELECT * FROM orders ORDER BY id DESC"):
        d = dict(r)
        counts = conn.execute(
            """SELECT status, COUNT(*) c FROM order_items WHERE order_id=? GROUP BY status""",
            (r["id"],)).fetchall()
        d["item_counts"] = {c["status"]: c["c"] for c in counts}
        out.append(d)
    return out


def _active_placement_for_item(conn, item: dict[str, Any]) -> dict[str, Any] | None:
    pid = item["current_placement_id"]
    if not pid:
        return None
    row = conn.execute(
        """SELECT p.*, r.code AS roll_code, r.width AS roll_width, r.length AS roll_length,
                  r.repeat_x AS roll_repeat_x, r.repeat_y AS roll_repeat_y,
                  r.phase_x AS roll_phase_x, r.phase_y AS roll_phase_y
           FROM placements p JOIN rolls r ON r.id=p.roll_id WHERE p.id=?""", (pid,)).fetchone()
    return placement_ser(row) if row else None


def _seam_audit(items: list[dict[str, Any]], pieces: dict[int, dict[str, Any]],
                placements_by_item: dict[int, dict[str, Any]]) -> list[dict[str, Any]]:
    groups = L.build_seam_groups(
        [{"id": it["id"], "piece_id": it["piece_id"]} for it in items], pieces)
    audit = []
    for key, members in sorted(groups.items()):
        signatures = []
        for m in members:
            p = placements_by_item.get(m["item_id"])
            sig = (p or {}).get("anchor_sigs", {}).get(key)
            signatures.append({"item_id": m["item_id"], "seam": m["seam"], "seq": m["seq"],
                               "instance_code": next((it["instance_code"] for it in items
                                                      if it["id"] == m["item_id"]), None),
                               "sig": sig})
        present = [s["sig"] for s in signatures if s["sig"] is not None]
        matched = len(present) == len(signatures) and len(set(map(tuple, present))) == 1
        audit.append({"anchor_key": key, "seam": members[0]["seam"], "seq": members[0]["seq"],
                      "members": signatures, "phase_matched": matched,
                      "all_placed": len(present) == len(signatures)})
    return audit


def get_order_detail(conn, order_id: int) -> dict[str, Any]:
    order = get_order_or_404(conn, order_id)
    item_rows = [dict(r) for r in conn.execute(
        """SELECT oi.*, p.code AS piece_code, p.name AS piece_name, p.side AS piece_side,
                  p.cells_json, p.orientations_json, p.anchors_json
           FROM order_items oi JOIN pieces p ON p.id=oi.piece_id
           WHERE oi.order_id=? ORDER BY oi.id""", (order_id,)).fetchall()]
    items = []
    placements_by_item: dict[int, dict[str, Any]] = {}
    pieces: dict[int, dict[str, Any]] = {}
    for it in item_rows:
        # Build piece dict from the joined JSON columns.
        piece_dict = {
            "id": it["piece_id"], "code": it["piece_code"], "name": it["piece_name"],
            "cells": loads(it["cells_json"], []),
            "orientations": loads(it["orientations_json"], [0]),
            "anchors": loads(it["anchors_json"], []),
            "side": it["piece_side"],
        }
        pieces[int(it["piece_id"])] = piece_dict
        pl = _active_placement_for_item(conn, it)
        if pl:
            placements_by_item[int(it["id"])] = pl
        history = [placement_ser(r) for r in conn.execute(
            """SELECT p.*, r.code AS roll_code FROM placements p JOIN rolls r ON r.id=p.roll_id
               WHERE p.item_id=? ORDER BY p.id""", (it["id"],)).fetchall()]
        items.append({
            "id": it["id"], "instance_code": it["instance_code"],
            "piece_id": it["piece_id"], "piece_code": it["piece_code"],
            "piece_name": it["piece_name"], "side": it["side"],
            "status": it["status"], "created_at": it["created_at"],
            "confirmed_at": it["confirmed_at"], "cutter": it["cutter"],
            "current_placement": pl, "history": history,
        })
    cut_pieces = [
        {"placement_id": p["id"], "item_id": it["id"], "instance_code": it["instance_code"],
         "piece_code": it["piece_code"], "roll_id": p["roll_id"], "roll_code": p["roll_code"],
         "orientation": p["orientation"], "offset": [p["ox"], p["oy"]],
         "cells": p["cells"], "anchor_sigs": p["anchor_sigs"],
         "confirmed_at": p["confirmed_at"], "cutter": p["cutter"],
         "judgement": p["judgement"], "flag": p["flag"], "status": p["status"]}
        for it in items for p in [it["current_placement"]]
        if p and p["status"] == "confirmed"
    ]
    active_plan = [
        {"placement_id": p["id"], "item_id": it["id"], "instance_code": it["instance_code"],
         "piece_code": it["piece_code"], "roll_id": p["roll_id"], "roll_code": p["roll_code"],
         "orientation": p["orientation"], "offset": [p["ox"], p["oy"]],
         "cells": p["cells"], "anchor_sigs": p["anchor_sigs"], "status": p["status"]}
        for it in items for p in [it["current_placement"]]
        if p and p["status"] == "planned"
    ]
    seam_checks = _seam_audit(item_rows, pieces, placements_by_item)

    # Shortage diagnostics for every item still waiting for a placement.
    shortages = []
    unplaced = [it for it in items if it["status"] == "unplaced"]
    if unplaced:
        contexts = _load_contexts(conn)
        groups = L.build_seam_groups(item_rows, pieces)
        fixed = {}
        for it in item_rows:
            p = placements_by_item.get(int(it["id"]))
            if p and it["status"] in ("planned", "confirmed"):
                fixed[int(it["id"])] = L.candidate_from_placement(int(it["id"]), p)
        for it in unplaced:
            shortages.append(L.diagnose_item(
                {"id": it["id"], "piece_id": it["piece_id"]},
                pieces[int(it["piece_id"])], contexts, groups, fixed))

    counts = {"total": len(items),
              "confirmed": sum(1 for it in items if it["status"] == "confirmed"),
              "planned": sum(1 for it in items if it["status"] == "planned"),
              "unplaced": len(unplaced)}
    return {
        "order": order, "items": items, "cut_pieces": cut_pieces,
        "active_plan": active_plan, "seam_checks": seam_checks,
        "shortages": shortages, "summary": counts,
        "can_continue": counts["unplaced"] == 0,
    }


# ---------------------------------------------------------------- planning

def _persist_candidates(conn, order_id: int, items_by_id: dict[int, dict],
                        assignments: dict[int, L.Candidate]) -> list[dict[str, Any]]:
    saved = []
    for item_id, cand in sorted(assignments.items()):
        item = items_by_id[item_id]
        cur = conn.execute(
            """INSERT INTO placements(order_id,item_id,piece_id,roll_id,orientation,mirror,
                                      ox,oy,cells_json,anchor_sigs_json,status,created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?, 'planned',?)""",
            (order_id, item_id, cand.piece_id, cand.roll_id, cand.orientation,
             1 if cand.mirror else 0, cand.ox, cand.oy,
             dump([list(c) for c in cand.cells]), dump(cand.sig_json()), now_iso()))
        pid = cur.lastrowid
        conn.executemany(
            "INSERT INTO occupancy(roll_id,x,y,placement_id,item_id) VALUES (?,?,?,?,?)",
            [(cand.roll_id, x, y, pid, item_id) for x, y in cand.cells])
        conn.execute("UPDATE order_items SET status='planned', current_placement_id=? WHERE id=?",
                     (pid, item_id))
        saved.append({"placement_id": pid, "item_id": item_id,
                      "instance_code": item["instance_code"], **cand.placement_dict()})
    return saved


def plan_order(conn, order_id: int) -> dict[str, Any]:
    """Auto-layout every unplaced item of an order, jointly phase-checked."""
    plan_error: ApiError | None = None
    with immediate(conn):
        order = get_order_or_404(conn, order_id)
        item_rows = [dict(r) for r in conn.execute(
            "SELECT * FROM order_items WHERE order_id=? ORDER BY id", (order_id,)).fetchall()]
        if not item_rows:
            raise ApiError(400, "empty_order", "裁单没有裁片")
        pieces = {int(r["id"]): piece_ser(r) for r in conn.execute("SELECT * FROM pieces")}
        groups = L.build_seam_groups(item_rows, pieces)

        fixed: dict[int, L.Candidate] = {}
        unplaced_rows: list[dict[str, Any]] = []
        items_by_id: dict[int, dict[str, Any]] = {}
        for it in item_rows:
            items_by_id[int(it["id"])] = it
            if it["status"] == "unplaced":
                unplaced_rows.append(it)
            elif it["current_placement_id"]:
                row = conn.execute(
                    """SELECT p.*, r.code AS roll_code FROM placements p
                       JOIN rolls r ON r.id=p.roll_id WHERE p.id=?""",
                    (it["current_placement_id"],)).fetchone()
                if row and row["status"] in ("planned", "confirmed"):
                    p = placement_ser(row)
                    fixed[int(it["id"])] = L.candidate_from_placement(int(it["id"]), p)
        if not unplaced_rows:
            return {"ok": True, "order_id": order_id, "placements": [],
                    "message": "所有裁片已有落点", "shortages": []}

        contexts = _load_contexts(conn)
        domains: dict[int, list[L.Candidate]] = {}
        for it in unplaced_rows:
            piece = pieces[int(it["piece_id"])]
            domains[int(it["id"])] = L.candidates_for_item(it, piece, contexts)

        result = L.solve_order(unplaced_rows, domains, groups, fixed)
        if result is None:
            shortages = []
            for it in unplaced_rows:
                shortages.append(L.diagnose_item(
                    it, pieces[int(it["piece_id"])], contexts, groups, fixed))
            # Audit the failed planning inside the tx so the event commits;
            # raise the API error only after the transaction closes.
            event(conn, "plan_failed", {"order_id": order_id,
                                        "unplaced": [it["id"] for it in unplaced_rows],
                                        "shortages": shortages})
            plan_error = ApiError(422, "no_feasible_plan",
                                  "现有布卷无法同时满足几何排布与全部拼缝相位约束",
                                  {"order_id": order_id, "shortages": shortages})
        else:
            saved = _persist_candidates(conn, order_id, items_by_id, result.assignments)
            status = _recompute_order_status(conn, order_id)
            event(conn, "order_planned", {"order_id": order_id, "status": status,
                                          "placements": [s["placement_id"] for s in saved],
                                          "nodes": result.search_nodes})
    if plan_error is not None:
        raise plan_error
    return {"ok": True, "order_id": order_id, "status": status,
            "placements": saved, "shortages": []}


def assign_placements(conn, order_id: int, assignments: list[dict[str, Any]]) -> dict[str, Any]:
    """Explicit 落点 submission; fully validated against cells and phases."""
    if not isinstance(assignments, list) or not assignments:
        raise ApiError(400, "bad_assignments", "assignments 不能为空")
    with immediate(conn):
        get_order_or_404(conn, order_id)
        item_rows = {int(r["id"]): dict(r) for r in conn.execute(
            "SELECT * FROM order_items WHERE order_id=?", (order_id,)).fetchall()}
        pieces = {int(r["id"]): piece_ser(r) for r in conn.execute("SELECT * FROM pieces")}
        roll_cache: dict[int, dict[str, Any]] = {}

        # Existing live placements of this order -> anchor sig map by item.
        existing_sigs: dict[int, dict[str, tuple]] = {}
        for r in conn.execute(
                """SELECT p.* FROM placements p JOIN order_items oi ON oi.id=p.item_id
                   WHERE oi.order_id=? AND p.status IN ('planned','confirmed')""",
                (order_id,)):
            p = placement_ser(r)
            existing_sigs[int(p["item_id"])] = {k: L.sig_from_list(v)
                                               for k, v in p["anchor_sigs"].items()}

        new_candidates: dict[int, L.Candidate] = {}
        batch_cells: set[tuple[int, int, int]] = set()
        for a in assignments:
            try:
                item_id = int(a["item_id"]); roll_id = int(a["roll_id"])
                deg = int(a.get("orientation", 0)); ox = int(a.get("ox", a.get("offset", [0, 0])[0]))
                oy = int(a.get("oy", a.get("offset", [0, 0])[1]))
            except (KeyError, TypeError, ValueError, IndexError):
                raise ApiError(400, "bad_assignment", f"非法落点: {a!r}")
            if item_id not in item_rows:
                raise ApiError(404, "item_not_in_order", f"裁片项 {item_id} 不属于裁单 {order_id}")
            item = item_rows[item_id]
            if item["status"] != "unplaced":
                raise ApiError(409, "item_not_unplaced",
                                f"{item['instance_code']} 当前状态 {item['status']}，不能重复落点")
            if roll_id not in roll_cache:
                rr = conn.execute("SELECT * FROM rolls WHERE id=?", (roll_id,)).fetchone()
                if rr is None:
                    raise ApiError(404, "roll_not_found", f"布卷 {roll_id} 不存在")
                roll_cache[roll_id] = roll_ser(rr)
            roll = roll_cache[roll_id]
            if roll["status"] != "active":
                raise ApiError(409, "roll_returned", f"布卷 {roll['code']} 已退回，不可排料")
            piece = pieces[int(item["piece_id"])]
            if deg not in piece["orientations"]:
                raise ApiError(409, "orientation_not_allowed",
                                f"{piece['code']} 不允许朝向 {deg}°，允许 {piece['orientations']}")
            mirror = bool(a.get("mirror", False))
            cells = L.normalize_cells(piece["cells"])
            w0, h0 = L.piece_bounds(cells)
            tc = L.transform_cells(cells, deg, mirror)
            tw, th = L.piece_bounds(tc)
            W, H = int(roll["width"]), int(roll["length"])
            if ox < 0 or oy < 0 or ox + tw > W or oy + th > H:
                raise ApiError(409, "does_not_fit_bounds",
                                f"{piece['code']} 朝向{deg} 占地 {tw}x{th}，偏移 ({ox},{oy}) 超出 {roll['code']} {W}x{H}")
            placed = [(ox + x, oy + y) for x, y in tc]
            # Region / blocked / occupancy checks.
            blocked = {(int(r["x"]), int(r["y"])) for r in conn.execute(
                "SELECT x,y FROM blocked_cells WHERE roll_id=?", (roll_id,))}
            occ = {(int(r["x"]), int(r["y"])) for r in conn.execute(
                "SELECT x,y FROM occupancy WHERE roll_id=?", (roll_id,))}
            for cx, cy in placed:
                if not _cell_in_region(roll, cx, cy):
                    raise ApiError(409, "outside_available_region",
                                   f"格 ({cx},{cy}) 不在 {roll['code']} 登记可用区域内")
                if (cx, cy) in blocked:
                    raise ApiError(409, "cell_blocked",
                                   f"格 ({cx},{cy}) 在 {roll['code']} 上是疵点/短裁移除区")
                if (cx, cy) in occ:
                    raise ApiError(409, "cell_occupied",
                                   f"格 ({cx},{cy}) 已被其他落点占用（并发冲突或重复排料）")
                if (roll_id, cx, cy) in batch_cells:
                    raise ApiError(409, "batch_overlap",
                                   f"本批落点在布卷 {roll['code']} 格 ({cx},{cy}) 重叠")
            sigs = {}
            anchor_roll = {}
            for an in piece["anchors"]:
                key = L.sig_key(an["seam"], int(an["seq"]))
                ax, ay = L.transform_xy(int(an["x"]), int(an["y"]), w0, h0, deg, mirror)
                rx_, ry_ = ox + ax, oy + ay
                sigs[key] = L.phase_sig(roll, rx_, ry_)
                anchor_roll[key] = (rx_, ry_)
            cand = L.Candidate(item_id=item_id, piece_id=piece["id"], roll_id=roll_id,
                               roll_code=roll["code"], orientation=deg, mirror=mirror,
                               ox=ox, oy=oy, cells=sorted(placed), sigs=sigs,
                               anchor_points=anchor_roll)
            # Phase check against existing placements of the same order.
            groups = L.build_seam_groups(
                [{"id": iid, "piece_id": it["piece_id"]} for iid, it in item_rows.items()],
                pieces)
            for key, others in L.links_for_item(item_id, groups):
                for m in others:
                    mate_sigs = existing_sigs.get(m["item_id"])
                    if mate_sigs and key in mate_sigs:
                        if sigs.get(key) != mate_sigs[key]:
                            raise ApiError(409, "phase_mismatch",
                                           f"拼缝锚点 {key} 与已落点 {item_rows[m['item_id']]['instance_code']} "
                                           f"相位不一致: 本片 {sigs.get(key)} vs 配套 {mate_sigs[key]}")
            new_candidates[item_id] = cand
            batch_cells.update((roll_id, x, y) for x, y in placed)

        # Cross-check phase among the batch itself.
        for item_id, cand in new_candidates.items():
            groups = L.build_seam_groups(
                [{"id": iid, "piece_id": it["piece_id"]} for iid, it in item_rows.items()],
                pieces)
            for key, others in L.links_for_item(item_id, groups):
                for m in others:
                    mc = new_candidates.get(m["item_id"])
                    if mc and cand.sigs.get(key) != mc.sigs.get(key):
                        raise ApiError(409, "phase_mismatch",
                                       f"同批落点拼缝锚点 {key} 相位不一致")

        items_by_id = item_rows
        saved = _persist_candidates(conn, order_id, items_by_id, new_candidates)
        status = _recompute_order_status(conn, order_id)
        event(conn, "placements_assigned",
              {"order_id": order_id, "placements": [s["placement_id"] for s in saved]})
    return {"ok": True, "order_id": order_id, "status": status, "placements": saved}


# ---------------------------------------------------------------- cutter confirm

def confirm_item(conn, item_id: int, cutter: str = "") -> dict[str, Any]:
    with immediate(conn):
        it = conn.execute("SELECT * FROM order_items WHERE id=?", (item_id,)).fetchone()
        if it is None:
            raise ApiError(404, "item_not_found", f"裁片项 {item_id} 不存在")
        it = dict(it)
        if it["status"] == "confirmed":
            return {"ok": True, "already_confirmed": True, "item_id": item_id,
                    "instance_code": it["instance_code"]}
        if it["status"] != "planned" or not it["current_placement_id"]:
            raise ApiError(409, "item_not_planned",
                           f"{it['instance_code']} 尚未落点，不能确认裁剪")
        p = conn.execute("SELECT * FROM placements WHERE id=?",
                         (it["current_placement_id"],)).fetchone()
        if p is None or p["status"] != "planned":
            raise ApiError(409, "placement_not_active", "当前落点已失效，需重新排布")
        ts = now_iso()
        cutter = cutter or "裁剪师"
        conn.execute("UPDATE order_items SET status='confirmed', confirmed_at=?, cutter=? WHERE id=?",
                     (ts, cutter, item_id))
        conn.execute("UPDATE placements SET status='confirmed', confirmed_at=?, cutter=? WHERE id=?",
                     (ts, cutter, p["id"]))
        status = _recompute_order_status(conn, it["order_id"])
        event(conn, "piece_confirmed",
              {"item_id": item_id, "instance_code": it["instance_code"],
               "placement_id": p["id"], "roll_id": p["roll_id"], "cutter": cutter})
    return {"ok": True, "already_confirmed": False, "item_id": item_id,
            "instance_code": it["instance_code"], "placement_id": p["id"],
            "order_status": status, "confirmed_at": ts}


def judge_placement(conn, placement_id: int, verdict: str, note: str = "") -> dict[str, Any]:
    if verdict not in ("usable", "unusable"):
        raise ApiError(400, "bad_verdict", "verdict 只能是 usable / unusable")
    with immediate(conn):
        p = conn.execute("SELECT * FROM placements WHERE id=?", (placement_id,)).fetchone()
        if p is None:
            raise ApiError(404, "placement_not_found", f"落点 {placement_id} 不存在")
        p = dict(p)
        if p["status"] != "confirmed":
            raise ApiError(409, "only_cut_piece_judgeable",
                           "只有实际裁下(confirmed)的片才能判定配套性")
        if verdict == "unusable":
            conn.execute("UPDATE placements SET status='rejected', judgement='unusable' WHERE id=?",
                         (placement_id,))
            conn.execute("UPDATE order_items SET status='unplaced', current_placement_id=NULL WHERE id=?",
                         (p["item_id"],))
            _recompute_order_status(conn, p["order_id"])
            event(conn, "piece_judged_unusable",
                  {"placement_id": placement_id, "item_id": p["item_id"], "note": note})
            return {"ok": True, "verdict": "unusable", "placement_id": placement_id,
                    "item_id": p["item_id"], "needs_replacement": True,
                    "message": "已裁片保留在案且占用格不释放；该裁片项回到待排，可重新续裁"}
        conn.execute("UPDATE placements SET judgement='usable', flag='' WHERE id=?",
                     (placement_id,))
        event(conn, "piece_judged_usable", {"placement_id": placement_id, "note": note})
        return {"ok": True, "verdict": "usable", "placement_id": placement_id,
                "needs_replacement": False}


# ---------------------------------------------------------------- warehouse events

def _invalidate_placements_on_cells(conn, roll: dict[str, Any], hit_cells: set[tuple[int, int]],
                                    reason: str) -> dict[str, list]:
    """Invalidate planned placements intersecting newly blocked cells.

    Confirmed cuts are never moved or freed; they are flagged for judgement.
    """
    invalidated: list[dict[str, Any]] = []
    affected_confirmed: list[dict[str, Any]] = []
    rows = conn.execute(
        "SELECT * FROM placements WHERE roll_id=? AND status IN ('planned','confirmed')",
        (roll["id"],)).fetchall()
    affected_orders = set()
    for r in rows:
        p = placement_ser(r)
        pcells = {(int(x), int(y)) for x, y in p["cells"]}
        overlap = sorted(pcells & hit_cells)
        if not overlap:
            continue
        if p["status"] == "planned":
            conn.execute(
                "UPDATE placements SET status='invalid', invalid_reason=? WHERE id=?",
                (reason, p["id"]))
            conn.execute("DELETE FROM occupancy WHERE placement_id=?", (p["id"],))
            conn.execute(
                "UPDATE order_items SET status='unplaced', current_placement_id=NULL WHERE id=?",
                (p["item_id"],))
            affected_orders.add(p["order_id"])
            invalidated.append({"placement_id": p["id"], "item_id": p["item_id"],
                                "order_id": p["order_id"], "overlap_cells": overlap})
        else:
            conn.execute("UPDATE placements SET flag='defect_overlap' WHERE id=?", (p["id"],))
            affected_confirmed.append({"placement_id": p["id"], "item_id": p["item_id"],
                                       "order_id": p["order_id"], "overlap_cells": overlap,
                                       "message": "已裁片与补记疵点相交，需按片判定是否仍可配套"})
            affected_orders.add(p["order_id"])
    for oid in affected_orders:
        _recompute_order_status(conn, oid)
    return {"invalidated": invalidated, "affected_confirmed": affected_confirmed}


def report_defect(conn, roll_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    roll = get_roll_or_404(conn, roll_id)
    if roll["status"] != "active":
        raise ApiError(409, "roll_not_active", f"布卷 {roll['code']} 已退回，不能补记疵点")
    if payload.get("rect") is not None:
        cells = _rect_to_cells(payload["rect"], int(roll["width"]), int(roll["length"]))
    else:
        cells = _validate_cells(payload.get("cells"), int(roll["width"]), int(roll["length"]))
    note = str(payload.get("note", "")); reporter = str(payload.get("reporter", "仓库"))
    with immediate(conn):
        cur = conn.execute(
            "INSERT INTO defects(roll_id,cells_json,note,reporter,created_at) VALUES (?,?,?,?,?)",
            (roll_id, dump([list(c) for c in cells]), note, reporter, now_iso()))
        defect_id = cur.lastrowid
        conn.executemany(
            "INSERT OR IGNORE INTO blocked_cells(roll_id,x,y,kind,ref_id) VALUES (?,?,?, 'defect',?)",
            [(roll_id, x, y, defect_id) for x, y in cells])
        result = _invalidate_placements_on_cells(
            conn, roll, set(cells), f"defect:{defect_id}")
        event(conn, "defect_reported",
              {"roll_id": roll_id, "defect_id": defect_id, "cells": len(cells),
               "note": note, **{k: len(v) for k, v in result.items()}})
    return {"ok": True, "defect_id": defect_id, "roll_code": roll["code"],
            "cells": [list(c) for c in cells], **result}


def record_short_cut(conn, roll_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    roll = get_roll_or_404(conn, roll_id)
    if roll["status"] != "active":
        raise ApiError(409, "roll_not_active", f"布卷 {roll['code']} 已退回，不能登记短裁")
    W, H = int(roll["width"]), int(roll["length"])
    if payload.get("rect") is not None:
        cells = _rect_to_cells(payload["rect"], W, H)
        y_from = min(y for _, y in cells)
    elif payload.get("y_from") is not None:
        y_from = int(payload["y_from"])
        if not 0 <= y_from <= H:
            raise ApiError(400, "bad_short_cut", f"y_from 需在 0..{H}")
        cells = [(x, y) for y in range(y_from, H) for x in range(W)]
    else:
        cells = _validate_cells(payload.get("cells"), W, H)
        y_from = min(y for _, y in cells)
    note = str(payload.get("note", "")); reporter = str(payload.get("reporter", "仓库"))
    with immediate(conn):
        cur = conn.execute(
            "INSERT INTO short_cuts(roll_id,y_from,note,reporter,created_at) VALUES (?,?,?,?,?)",
            (roll_id, y_from, note, reporter, now_iso()))
        sc_id = cur.lastrowid
        conn.executemany(
            "INSERT OR IGNORE INTO blocked_cells(roll_id,x,y,kind,ref_id) VALUES (?,?,?, 'short_cut',?)",
            [(roll_id, x, y, sc_id) for x, y in cells])
        result = _invalidate_placements_on_cells(
            conn, roll, set(cells), f"short_cut:{sc_id}")
        event(conn, "short_cut_recorded",
              {"roll_id": roll_id, "short_cut_id": sc_id, "y_from": y_from,
               "cells": len(cells), **{k: len(v) for k, v in result.items()}})
    return {"ok": True, "short_cut_id": sc_id, "roll_code": roll["code"],
            "y_from": y_from, "cells": [list(c) for c in cells][:50],
            "cell_count": len(cells), **result}


def return_roll(conn, roll_id: int, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = payload or {}
    with immediate(conn):
        roll = get_roll_or_404(conn, roll_id)
        if roll["status"] == "returned":
            raise ApiError(409, "roll_already_returned", f"布卷 {roll['code']} 已退回")
        cut = conn.execute(
            "SELECT p.id, p.item_id, oi.instance_code FROM placements p "
            "JOIN order_items oi ON oi.id=p.item_id "
            "WHERE p.roll_id=? AND p.status='confirmed'", (roll_id,)).fetchall()
        if cut:
            raise ApiError(409, "roll_has_cut_pieces",
                           f"布卷 {roll['code']} 已有 {len(cut)} 片实际裁下，不能按未剪卷退回；"
                           "已裁片只能判定配套或继续使用",
                           {"cut_placements": [dict(r) for r in cut]})
        conn.execute("UPDATE rolls SET status='returned', returned_at=? WHERE id=?",
                     (now_iso(), roll_id))
        invalidated = []
        rows = conn.execute(
            "SELECT * FROM placements WHERE roll_id=? AND status='planned'", (roll_id,)).fetchall()
        affected_orders = set()
        for r in rows:
            p = placement_ser(r)
            conn.execute("UPDATE placements SET status='invalid', invalid_reason='roll_returned' WHERE id=?",
                         (p["id"],))
            conn.execute("DELETE FROM occupancy WHERE placement_id=?", (p["id"],))
            conn.execute("UPDATE order_items SET status='unplaced', current_placement_id=NULL WHERE id=?",
                         (p["item_id"],))
            affected_orders.add(p["order_id"])
            invalidated.append({"placement_id": p["id"], "item_id": p["item_id"],
                                "order_id": p["order_id"]})
        for oid in affected_orders:
            _recompute_order_status(conn, oid)
        event(conn, "roll_returned", {"roll_id": roll_id, "code": roll["code"],
                                      "invalidated": len(invalidated),
                                      "note": str(payload.get("note", ""))})
    return {"ok": True, "roll_id": roll_id, "roll_code": roll["code"],
            "status": "returned", "invalidated_plans": invalidated}


# ---------------------------------------------------------------- events / stats

def list_events(conn, limit: int = 100) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["payload"] = loads(d.pop("payload_json"), {})
        out.append(d)
    return out


def db_stats(conn) -> dict[str, Any]:
    return {
        "rolls": conn.execute("SELECT COUNT(*) c FROM rolls").fetchone()["c"],
        "pieces": conn.execute("SELECT COUNT(*) c FROM pieces").fetchone()["c"],
        "orders": conn.execute("SELECT COUNT(*) c FROM orders").fetchone()["c"],
        "placements_active": conn.execute(
            "SELECT COUNT(*) c FROM placements WHERE status IN ('planned','confirmed')").fetchone()["c"],
        "occupancy_cells": conn.execute("SELECT COUNT(*) c FROM occupancy").fetchone()["c"],
        "blocked_cells": conn.execute("SELECT COUNT(*) c FROM blocked_cells").fetchone()["c"],
        "events": conn.execute("SELECT COUNT(*) c FROM events").fetchone()["c"],
    }


def _table_count(conn, name: str) -> int:
    try:
        return conn.execute(f"SELECT COUNT(*) c FROM {name}").fetchone()["c"]
    except sqlite3.Error:
        return 0


def finance_stats(conn) -> dict[str, Any]:
    return {
        "fin_accounts": _table_count(conn, "fin_accounts"),
        "fin_freights": _table_count(conn, "fin_freights"),
        "fin_bills": _table_count(conn, "fin_bills"),
        "fin_receipts": _table_count(conn, "fin_receipts"),
        "fin_refunds": _table_count(conn, "fin_refunds"),
    }
