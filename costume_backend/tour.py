"""巡演演出用服预约 (tour costume reservation) business workflows.

Added on top of the cutting/rework HTTP backend.  Everything here is stdlib +
SQLite; every mutating workflow runs in ``BEGIN IMMEDIATE`` and the tour tables
use the ``tr_`` prefix (``init_db`` creates them with IF NOT EXISTS, so an
existing database upgrades in place and restarts continue from committed
handoffs).

The module is intentionally split:

* :mod:`tour_plan` -- clock/context, actual-custody location, route
  enumeration and the lexicographic priority solver.
* this module -- validation, transactional use cases, serializers and the
  query views consumed by the HTTP routes / examples / tests.

Time semantics (integer business minutes, single global clock ``tr_clock``):

* intervals are half-open ``[start, end)``; arrival exactly at ``start`` may
  check out; a show ending at ``e`` may load a truck departing at ``e``.
* field operations (load / arrive / checkout) always use the current clock
  minute -- clients never supply operation time.
* checkout is only accepted at the reservation's start minute; later means
  missed (persisted by clock advance and lazily by the checkout path).
"""
from __future__ import annotations

import sqlite3
import uuid
from typing import Any

import service as svc
import tour_plan as TP
from db import dump, loads, now_iso

ApiError = svc.ApiError


# ============================================================ small helpers

def _int_minute(value: Any, field: str, *, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ApiError(400, "bad_minute", f"{field} 必须是整数业务分钟，收到 {value!r}")
    if minimum is not None and value < minimum:
        raise ApiError(400, "bad_minute", f"{field}={value} 不能小于 {minimum}")
    return value


def _get_venue(conn, code: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM tr_venues WHERE code=?", (str(code),)).fetchone()
    if row is None:
        raise ApiError(404, "venue_not_found", f"场馆 {code!r} 未登记")
    return row


def _get_costume_row(conn, code: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM tr_costumes WHERE code=?", (str(code),)).fetchone()
    if row is None:
        raise ApiError(404, "costume_not_registered", f"整件戏服编号 {code!r} 未登记")
    return row


def _get_truck_row(conn, key: Any) -> sqlite3.Row:
    if isinstance(key, int) or (isinstance(key, str) and key.isdigit()):
        row = conn.execute("SELECT * FROM tr_trucks WHERE id=?", (int(key),)).fetchone()
    else:
        row = conn.execute("SELECT * FROM tr_trucks WHERE code=?", (str(key),)).fetchone()
    if row is None:
        raise ApiError(404, "truck_not_found", f"车次 {key!r} 不存在")
    return row


def _get_reservation_row(conn, rid: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM tr_reservations WHERE id=?", (int(rid),)).fetchone()
    if row is None:
        raise ApiError(404, "reservation_not_found", f"预约 {rid} 不存在")
    return row


def _parse_anchors(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ApiError(400, "bad_anchors", "接缝 anchors 必须是列表")
    out: list[dict[str, Any]] = []
    for a in raw:
        if not isinstance(a, dict):
            raise ApiError(400, "bad_anchor", f"非法锚点: {a!r}")
        seq = a.get("seq", a.get("sequence"))
        if isinstance(seq, bool) or not isinstance(seq, int):
            raise ApiError(400, "bad_anchor", f"锚点 seq 必须是整数: {a!r}")

        def sig(*keys: str) -> list[int]:
            for k in keys:
                if k in a and a[k] is not None:
                    v = a[k]
                    if not isinstance(v, (list, tuple)) or len(v) != 4:
                        raise ApiError(400, "bad_anchor_sig",
                                       f"锚点 #{seq} 的纹样签名必须是四元组 [rx,ry,px,py]")
                    try:
                        vals = [int(x) for x in v]
                    except (TypeError, ValueError):
                        raise ApiError(400, "bad_anchor_sig",
                                       f"锚点 #{seq} 签名含非整数: {v!r}")
                    if any(x <= 0 for x in vals[:2]) or any(x < 0 for x in vals[2:]):
                        raise ApiError(400, "bad_anchor_sig",
                                       f"锚点 #{seq} 周期须为正、相位非负: {vals}")
                    return vals
            raise ApiError(400, "bad_anchor_sig",
                           f"锚点 #{seq} 缺少两侧签名 sig_a/sig_b（或 a/b）")

        sa = sig("sig_a", "a")
        sb = sig("sig_b", "b")
        out.append({"seq": seq, "sig_a": sa, "sig_b": sb, "matched": sa == sb})
    return out


# ============================================================ clock

def get_clock(conn) -> dict[str, Any]:
    return {"current_minute": TP.current_minute(conn)}


def _mark_missed(conn, now: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, code, venue_code, start_minute FROM tr_reservations "
        "WHERE status='active' AND start_minute < ? ORDER BY id", (now,)).fetchall()
    for r in rows:
        conn.execute("UPDATE tr_reservations SET status='missed' WHERE id=?", (r["id"],))
        svc.event(conn, "tour_reservation_missed",
                  {"reservation_id": r["id"], "code": r["code"],
                   "venue": r["venue_code"], "start_minute": r["start_minute"],
                   "clock_minute": now})
    return [dict(r) for r in rows]


def advance_clock(conn, payload: dict[str, Any]) -> dict[str, Any]:
    """Advance the integer business clock forward.

    Time progression only moves the clock and records missed shows; it does not
    rewrite the committed arrangement.  Leg liveness (due / in-transit overdue /
    departure closed) is derived by the query and field-check views from the
    same persisted itinerary plus handoff facts, and a new arrangement is
    solved on *fact* changes (reservation/cancel/quality/reschedule/arrive/
    truck registration).
    """
    minutes = _int_minute(payload.get("minutes"), "minutes", minimum=1)
    with svc.immediate(conn):
        now = TP.current_minute(conn)
        new = now + minutes
        conn.execute("UPDATE tr_clock SET current_minute=?, updated_at=? WHERE id=1",
                     (new, now_iso()))
        missed = _mark_missed(conn, new)
        svc.event(conn, "tour_clock_advanced",
                 {"from_minute": now, "to_minute": new, "minutes": minutes,
                  "missed": [m["id"] for m in missed]})
    return {"ok": True, "current_minute": new, "advanced": minutes,
            "missed": missed}


# ============================================================ venues

def register_venue(conn, payload: dict[str, Any]) -> dict[str, Any]:
    code = str(payload.get("code") or "").strip()
    if not code:
        raise ApiError(400, "bad_venue", "场馆 code 必填")
    name = str(payload.get("name") or code)
    ts = now_iso()
    with svc.immediate(conn):
        try:
            conn.execute("INSERT INTO tr_venues(code,name,created_at) VALUES (?,?,?)",
                         (code, name, ts))
        except sqlite3.IntegrityError:
            raise ApiError(409, "venue_exists", f"场馆 {code} 已登记")
        svc.event(conn, "tour_venue_registered", {"code": code, "name": name})
    return get_venue_detail(conn, code)


def _venue_summary(conn, row: sqlite3.Row, ctx: dict[str, Any] | None = None) -> dict[str, Any]:
    d = dict(row)
    home = [c["code"] for c in conn.execute(
        "SELECT code FROM tr_costumes WHERE home_venue=? ORDER BY code", (row["code"],))]
    d["home_costumes"] = home
    if ctx is not None:
        present = []
        for code in ctx["costumes"]:
            loc = TP.location_from_ctx(ctx, code, ctx["now"])
            if loc["kind"] == "venue" and loc["venue"] == row["code"]:
                present.append(code)
        d["present_costumes"] = sorted(present)
    return d


def list_venues(conn) -> list[dict[str, Any]]:
    now = TP.current_minute(conn)
    ctx = TP.load_context(conn, now)
    return [_venue_summary(conn, r, ctx)
            for r in conn.execute("SELECT * FROM tr_venues ORDER BY id")]


def get_venue_detail(conn, code: str) -> dict[str, Any]:
    row = _get_venue(conn, code)
    now = TP.current_minute(conn)
    ctx = TP.load_context(conn, now)
    out = _venue_summary(conn, row, ctx)
    out["outbound_trucks"] = [_truck_summary(conn, t, ctx) for t in ctx["trucks"].values()
                              if t["origin_venue"] == code]
    out["inbound_trucks"] = [_truck_summary(conn, t, ctx) for t in ctx["trucks"].values()
                             if t["dest_venue"] == code]
    out["upcoming_reservations"] = [_reservation_summary(r, now) for r in ctx["reservations"]
                                    if r["venue_code"] == code and r["effective_status"] == "active"]
    return out


# ============================================================ costumes

def register_costume(conn, payload: dict[str, Any]) -> dict[str, Any]:
    code = str(payload.get("code") or "").strip()
    if not code:
        raise ApiError(400, "bad_costume", "整件戏服编号 code 必填（沿用现有整件戏服编号）")
    home = str(payload.get("home_venue") or payload.get("home") or "").strip()
    if not home:
        raise ApiError(400, "bad_costume", "home_venue（初始在馆位置）必填")
    parts = payload.get("parts") or []
    if not isinstance(parts, list) or not parts:
        raise ApiError(400, "bad_costume_parts", "parts 必须是非空列表：每个部位登记实物编号")
    seams = payload.get("seams") or []
    if not isinstance(seams, list):
        raise ApiError(400, "bad_costume_seams", "seams 必须是列表")

    norm_parts: list[dict[str, str]] = []
    seen_items: set[str] = set()
    for p in parts:
        if not isinstance(p, dict):
            raise ApiError(400, "bad_costume_parts", f"部位定义非法: {p!r}")
        pc = str(p.get("code") or p.get("part_code") or "").strip()
        item = str(p.get("item_code") or p.get("item") or "").strip()
        if not pc:
            raise ApiError(400, "bad_costume_part", "部位 code 必填")
        if not item:
            raise ApiError(400, "bad_costume_part", f"部位 {pc} 必须登记实物编号 item_code")
        if item in seen_items:
            raise ApiError(400, "duplicate_item", f"实物 {item} 被多个部位登记")
        seen_items.add(item)
        quality = str(p.get("quality") or "ok").strip()
        if quality not in ("ok", "damaged"):
            raise ApiError(400, "bad_quality", f"部位质量只支持 ok|damaged，收到 {quality}")
        norm_parts.append({"part_code": pc, "name": str(p.get("name") or pc),
                           "item_code": item, "quality": quality,
                           "note": str(p.get("note") or "")})

    norm_seams: list[dict[str, Any]] = []
    seam_codes: set[str] = set()
    for s in seams:
        if not isinstance(s, dict):
            raise ApiError(400, "bad_costume_seam", f"接缝定义非法: {s!r}")
        sc = str(s.get("code") or s.get("seam_code") or "").strip()
        if not sc:
            raise ApiError(400, "bad_costume_seam", "接缝 code 必填")
        if sc in seam_codes:
            raise ApiError(400, "duplicate_seam", f"接缝 {sc} 重复登记")
        seam_codes.add(sc)
        anchors = _parse_anchors(s.get("anchors"))
        pattern_ok = all(a["matched"] for a in anchors) if anchors else True
        closed = bool(s.get("closed", True))
        norm_seams.append({"seam_code": sc, "name": str(s.get("name") or sc),
                           "part_a": str(s.get("part_a") or ""),
                           "part_b": str(s.get("part_b") or ""),
                           "closed": closed, "pattern_ok": pattern_ok,
                           "anchors": anchors})

    ts = now_iso()
    with svc.immediate(conn):
        _get_venue(conn, home)
        if conn.execute("SELECT 1 FROM tr_costumes WHERE code=?", (code,)).fetchone():
            raise ApiError(409, "costume_exists", f"整件戏服编号 {code} 已登记")
        try:
            conn.execute(
                "INSERT INTO tr_costumes(code,name,home_venue,note,created_at) VALUES (?,?,?,?,?)",
                (code, str(payload.get("name") or code), home,
                 str(payload.get("note") or ""), ts))
            for p in norm_parts:
                conn.execute(
                    "INSERT INTO tr_costume_parts(costume_code,part_code,name,item_code,"
                    "quality,note,updated_at) VALUES (?,?,?,?,?,?,?)",
                    (code, p["part_code"], p["name"], p["item_code"], p["quality"],
                     p["note"], ts))
            for s in norm_seams:
                conn.execute(
                    "INSERT INTO tr_costume_seams(costume_code,seam_code,name,part_a,part_b,"
                    "closed,pattern_ok,anchors_json,updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (code, s["seam_code"], s["name"], s["part_a"], s["part_b"],
                     1 if s["closed"] else 0, 1 if s["pattern_ok"] else 0,
                     dump(s["anchors"]), ts))
        except sqlite3.IntegrityError as e:
            raise ApiError(409, "costume_assembly_conflict",
                           f"装配登记冲突（实物可能已属于其它戏服）: {e}")
        conn.execute(
            "INSERT INTO tr_quality_log(costume_code,target_type,target_code,kind,verdict,"
            "note,reporter,created_at) VALUES (?,?,?,?,?,?,?,?)",
            (code, "costume", code, "registered", "registered",
             "登记实际装配与质量核对", str(payload.get("reporter") or "舞监/库管"), ts))
        svc.event(conn, "tour_costume_registered",
                   {"code": code, "home_venue": home, "parts": len(norm_parts),
                    "seams": len(norm_seams)})
    return get_costume_detail(conn, code)


def _costume_ser(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    return d


def get_costume_detail(conn, code: str) -> dict[str, Any]:
    row = _get_costume_row(conn, code)
    now = TP.current_minute(conn)
    ctx = TP.load_context(conn, now)
    q = TP.costume_qualification(conn, code) or {"qualified": False, "reasons": []}
    parts = [dict(p) for p in conn.execute(
        "SELECT * FROM tr_costume_parts WHERE costume_code=? ORDER BY id", (code,))]
    seams = []
    for s in conn.execute("SELECT * FROM tr_costume_seams WHERE costume_code=? ORDER BY id",
                          (code,)):
        sd = dict(s)
        sd["anchors"] = loads(sd.pop("anchors_json", "[]"), [])
        seams.append(sd)
    logs = [dict(r) for r in conn.execute(
        "SELECT id,target_type,target_code,kind,verdict,note,reporter,created_at "
        "FROM tr_quality_log WHERE costume_code=? ORDER BY id", (code,))]
    loc = TP.location_from_ctx(ctx, code, now)
    refs = [_reservation_summary(r, now) for r in ctx["reservations"]
            if r.get("promised_costume") == code]
    out = _costume_ser(row)
    out["qualified"] = q["qualified"]
    out["qualification_reasons"] = q["reasons"]
    out["parts"] = parts
    out["seams"] = seams
    out["quality_log"] = logs
    out["current_location"] = loc
    out["reservations"] = refs
    return out


def list_costumes(conn) -> list[dict[str, Any]]:
    now = TP.current_minute(conn)
    ctx = TP.load_context(conn, now)
    out = []
    for row in conn.execute("SELECT * FROM tr_costumes ORDER BY id"):
        code = row["code"]
        q = ctx["qual"].get(code) or {"qualified": False, "reasons": []}
        loc = TP.location_from_ctx(ctx, code, now)
        n_active = sum(1 for r in ctx["reservations"]
                       if r.get("promised_costume") == code
                       and r["effective_status"] == "active")
        d = dict(row)
        d["qualified"] = q["qualified"]
        d["qualification_reasons"] = q["reasons"]
        d["current_location"] = loc
        d["active_reservations"] = n_active
        out.append(d)
    return out


def judge_item(conn, item_code: str, payload: dict[str, Any]) -> dict[str, Any]:
    verdict = str(payload.get("verdict") or payload.get("quality") or "").strip().lower()
    mapping = {"usable": "ok", "good": "ok", "ok": "ok", "可用": "ok", "合格": "ok",
               "unusable": "damaged", "damaged": "damaged", "bad": "damaged",
               "损坏": "damaged", "不可用": "damaged"}
    if verdict not in mapping:
        raise ApiError(400, "bad_verdict",
                       "判定 verdict 必须是 usable|unusable（或 ok|damaged）")
    quality = mapping[verdict]
    note = str(payload.get("note") or "")
    reporter = str(payload.get("reporter") or "库管")
    ts = now_iso()
    with svc.immediate(conn):
        part = conn.execute("SELECT * FROM tr_costume_parts WHERE item_code=?",
                            (str(item_code),)).fetchone()
        if part is None:
            raise ApiError(404, "item_not_found", f"部位实物编号 {item_code!r} 未登记")
        conn.execute("UPDATE tr_costume_parts SET quality=?, note=?, updated_at=? WHERE id=?",
                     (quality, note or part["note"], ts, part["id"]))
        conn.execute(
            "INSERT INTO tr_quality_log(costume_code,target_type,target_code,kind,verdict,"
            "note,reporter,created_at) VALUES (?,?,?,?,?,?,?,?)",
            (part["costume_code"], "part", item_code, "item_judged", quality, note,
             reporter, ts))
        svc.event(conn, "tour_item_judged",
                  {"item_code": item_code, "costume": part["costume_code"],
                   "quality": quality, "reporter": reporter})
        replan = replan_all(conn, reason="item_quality_change")
    return {"ok": True, "item_code": item_code, "quality": quality,
            "costume": get_costume_detail(conn, part["costume_code"]), "replan": replan}


def set_seam_state(conn, code: str, seam_code: str, payload: dict[str, Any]) -> dict[str, Any]:
    if "closed" not in payload:
        raise ApiError(400, "bad_seam_state", "必须提供 closed: true|false")
    closed = bool(payload["closed"])
    note = str(payload.get("note") or "")
    reporter = str(payload.get("reporter") or "库管")
    ts = now_iso()
    with svc.immediate(conn):
        _get_costume_row(conn, code)
        seam = conn.execute("SELECT * FROM tr_costume_seams WHERE costume_code=? AND seam_code=?",
                            (code, seam_code)).fetchone()
        if seam is None:
            raise ApiError(404, "seam_not_found", f"戏服 {code} 没有接缝 {seam_code}")
        conn.execute("UPDATE tr_costume_seams SET closed=?, updated_at=? WHERE id=?",
                     (1 if closed else 0, ts, seam["id"]))
        conn.execute(
            "INSERT INTO tr_quality_log(costume_code,target_type,target_code,kind,verdict,"
            "note,reporter,created_at) VALUES (?,?,?,?,?,?,?,?)",
            (code, "seam", seam_code, "seam_state", "closed" if closed else "open",
             note, reporter, ts))
        svc.event(conn, "tour_seam_state",
                  {"costume": code, "seam": seam_code, "closed": closed})
        replan = replan_all(conn, reason="seam_assembly_change")
    return {"ok": True, "costume_code": code, "seam_code": seam_code, "closed": closed,
            "costume": get_costume_detail(conn, code), "replan": replan}


# ============================================================ trucks

def _pending_loads_for_truck(ctx: dict[str, Any], truck_id: int) -> dict[str, dict[str, Any]]:
    """Arrangement-derived pending manifest for one truck (single source)."""
    pending: dict[str, dict[str, Any]] = {}
    for r in ctx["reservations"]:
        if r["status"] == "cancelled" or not r.get("promised_costume"):
            continue
        for leg in r["itinerary"]:
            if leg.get("truck_id") != truck_id:
                continue
            c = r["promised_costume"]
            slot = pending.setdefault(c, {"costume_code": c, "reservation_ids": [],
                                          "reservation_codes": []})
            if r["id"] not in slot["reservation_ids"]:
                slot["reservation_ids"].append(r["id"])
                slot["reservation_codes"].append(r["code"])
    return pending


def _truck_window_state(t: sqlite3.Row | dict[str, Any], now: int) -> str:
    status = t["status"]
    if status == "arrived":
        return "arrived"
    if status == "dispatched":
        return "in_transit_overdue" if now > int(t["eta_at"]) else "in_transit"
    if now > int(t["depart_at"]):
        return "departure_closed"
    if now == int(t["depart_at"]):
        return "due_load"
    return "before_departure"


def _truck_summary(conn, t: sqlite3.Row | dict[str, Any],
                   ctx: dict[str, Any] | None = None) -> dict[str, Any]:
    if isinstance(t, sqlite3.Row):
        t = dict(t)
    now = TP.current_minute(conn) if ctx is None else ctx["now"]
    d = dict(t)
    d.pop("load_report_id", None)
    actual = [dict(r) for r in conn.execute(
        """SELECT l.costume_code, l.loaded_at, l.reporter, l.note, l.reservation_id,
                  c.name AS costume_name
           FROM tr_truck_loads l LEFT JOIN tr_costumes c ON c.code=l.costume_code
           WHERE l.truck_id=? ORDER BY l.id""", (t["id"],))]
    d["actual_loads"] = actual
    d["actual_costume_count"] = len({a["costume_code"] for a in actual})
    if ctx is None:
        ctx = TP.load_context(conn, now)
    pending_map = _pending_loads_for_truck(ctx, t["id"])
    d["pending_loads"] = sorted(pending_map.values(), key=lambda x: x["costume_code"])
    d["pending_costume_count"] = len(pending_map)
    d["window_state"] = _truck_window_state(t, now)
    d["capacity_free_planned"] = max(0, int(t["capacity"]) - d["pending_costume_count"])
    d["capacity_free_actual"] = max(0, int(t["capacity"]) - d["actual_costume_count"])
    return d


def list_trucks(conn) -> list[dict[str, Any]]:
    now = TP.current_minute(conn)
    ctx = TP.load_context(conn, now)
    return [_truck_summary(conn, t, ctx) for t in conn.execute(
        "SELECT * FROM tr_trucks ORDER BY id")]


def get_truck_detail(conn, key: Any) -> dict[str, Any]:
    t = _get_truck_row(conn, key)
    return _truck_summary(conn, t)


def register_truck(conn, payload: dict[str, Any]) -> dict[str, Any]:
    code = str(payload.get("code") or "").strip()
    if not code:
        raise ApiError(400, "bad_truck", "车次 code 必填")
    origin = str(payload.get("origin") or payload.get("origin_venue") or "").strip()
    dest = str(payload.get("dest") or payload.get("dest_venue") or "").strip()
    if not origin or not dest:
        raise ApiError(400, "bad_truck", "origin/dest 场馆编号必填")
    depart = _int_minute(payload.get("depart_at", payload.get("depart")), "depart_at", minimum=0)
    eta = _int_minute(payload.get("eta_at", payload.get("eta")), "eta_at", minimum=0)
    if eta <= depart:
        raise ApiError(400, "bad_truck_time",
                       f"预计到货分钟 eta_at={eta} 必须晚于发车分钟 depart_at={depart}")
    capacity = payload.get("capacity", payload.get("capacity_count"))
    if isinstance(capacity, bool) or not isinstance(capacity, int) or capacity <= 0:
        raise ApiError(400, "bad_capacity", "capacity 必须是正整数（可装件数，每件戏服占一件）")
    now = TP.current_minute(conn)
    if depart < now:
        raise ApiError(400, "truck_depart_in_past",
                       f"发车分钟 {depart} 已早于当前业务分钟 {now}；请向前推进时钟或改发车时间")
    ts = now_iso()
    with svc.immediate(conn):
        _get_venue(conn, origin)
        _get_venue(conn, dest)
        if origin == dest:
            raise ApiError(400, "truck_same_venue", "单程车的起运馆与目的馆不能相同")
        if conn.execute("SELECT 1 FROM tr_trucks WHERE code=?", (code,)).fetchone():
            raise ApiError(409, "truck_exists", f"车次 {code} 已登记")
        cur = conn.execute(
            "INSERT INTO tr_trucks(code,origin_venue,dest_venue,depart_at,eta_at,capacity,"
            "status,note,created_at,updated_at) VALUES (?,?,?,?,?,?, 'scheduled',?,?,?)",
            (code, origin, dest, depart, eta, capacity, str(payload.get("note") or ""), ts, ts))
        tid = cur.lastrowid
        svc.event(conn, "tour_truck_registered",
                  {"truck_id": tid, "code": code, "origin": origin, "dest": dest,
                   "depart_at": depart, "eta_at": eta, "capacity": capacity})
        replan = replan_all(conn, reason="truck_registered")
    return get_truck_detail(conn, tid) | {"replan": replan}


def reschedule_truck(conn, tid: int, payload: dict[str, Any]) -> dict[str, Any]:
    with svc.immediate(conn):
        t = _get_truck_row(conn, tid)
        if t["status"] != "scheduled":
            raise ApiError(409, "truck_already_dispatched",
                           f"车次 {t['code']} 已发车/到货，清单与去向固定，不能改预计接驳")
        now = TP.current_minute(conn)
        depart = t["depart_at"]
        eta = t["eta_at"]
        capacity = t["capacity"]
        if "depart_at" in payload or "depart" in payload:
            depart = _int_minute(payload.get("depart_at", payload.get("depart")),
                                 "depart_at", minimum=0)
        if "eta_at" in payload or "eta" in payload:
            eta = _int_minute(payload.get("eta_at", payload.get("eta")), "eta_at", minimum=0)
        if "capacity" in payload:
            cap = payload["capacity"]
            if isinstance(cap, bool) or not isinstance(cap, int) or cap <= 0:
                raise ApiError(400, "bad_capacity", "capacity 必须是正整数")
            capacity = cap
        if eta <= depart:
            raise ApiError(400, "bad_truck_time", "改排后 eta_at 必须晚于 depart_at")
        if depart < now:
            raise ApiError(409, "truck_departure_passed",
                           f"发车分钟 {depart} 已过当前分钟 {now}，不能改到过去")
        conn.execute("UPDATE tr_trucks SET depart_at=?, eta_at=?, capacity=?, updated_at=? "
                     "WHERE id=?", (depart, eta, capacity, now_iso(), tid))
        svc.event(conn, "tour_truck_rescheduled",
                  {"truck_id": tid, "code": t["code"], "depart_at": depart,
                   "eta_at": eta, "capacity": capacity})
        replan = replan_all(conn, reason="truck_rescheduled")
    return get_truck_detail(conn, tid) | {"replan": replan}


def load_truck(conn, tid: int, payload: dict[str, Any]) -> dict[str, Any]:
    report_id = str(payload.get("report_id") or "").strip()
    with svc.immediate(conn):
        now = TP.current_minute(conn)
        t = _get_truck_row(conn, tid)
        if t["status"] == "dispatched":
            if report_id and t["load_report_id"] and report_id == t["load_report_id"]:
                return {"ok": True, "replayed": True, "truck": _truck_summary(conn, t)}
            raise ApiError(409, "truck_already_dispatched",
                           f"车次 {t['code']} 只发一次，发车清单已固定，不能再装车或补装")
        if t["status"] == "arrived":
            raise ApiError(409, "truck_already_arrived",
                           f"车次 {t['code']} 已登记实到，不能再装车")
        if now < int(t["depart_at"]):
            raise ApiError(409, "load_window_not_open",
                           f"当前业务分钟 {now} 早于计划发车分钟 {t['depart_at']}；"
                           f"请把时钟推进到发车分钟再登记装车")
        if now > int(t["depart_at"]):
            raise ApiError(409, "load_window_closed",
                           f"当前业务分钟 {now} 已过发车分钟 {t['depart_at']}；"
                           f"过了发车分钟不能补装，该车次只能按空车/已发清单处理")

        raw_codes = payload.get("costumes", payload.get("items", []))
        if raw_codes is None:
            raw_codes = []
        if not isinstance(raw_codes, list) or not all(isinstance(c, str) for c in raw_codes):
            raise ApiError(400, "bad_load_list", "costumes 必须是戏服编号字符串列表（可少装）")
        codes: list[str] = []
        for c in raw_codes:
            if c not in codes:
                codes.append(c)

        ctx = TP.load_context(conn, now)
        pending_map = _pending_loads_for_truck(ctx, tid)
        existing = {r["costume_code"] for r in conn.execute(
            "SELECT costume_code FROM tr_truck_loads WHERE truck_id=?", (tid,)).fetchall()}

        for code in codes:
            if code not in ctx["costumes"]:
                raise ApiError(404, "costume_not_registered", f"戏服编号 {code!r} 未登记")
            if code not in pending_map:
                raise ApiError(409, "costume_not_in_arrangement",
                               f"戏服 {code} 不在车次 {t['code']} 的当前安排待装清单中；"
                               f"现场装车只能装本次安排内的实物",
                               {"truck_code": t["code"],
                                "pending": sorted(pending_map.keys())})
            q = ctx["qual"].get(code)
            if q is None or not q["qualified"]:
                raise ApiError(409, "costume_not_qualified",
                               f"戏服 {code} 当前存在质量/装配阻碍，不能装车",
                               {"reasons": q["reasons"] if q else []})
            loc = TP.location_from_ctx(ctx, code, now)
            if loc["kind"] != "venue" or loc["venue"] != t["origin_venue"]:
                raise ApiError(409, "costume_not_at_origin",
                               f"装车核对失败：戏服 {code} 当前不在起运馆 {t['origin_venue']}",
                               {"costume": code, "location": loc,
                                "origin_venue": t["origin_venue"]})
            busy = conn.execute(
                """SELECT r.id FROM tr_reservations r
                   WHERE r.promised_costume=? AND r.status='checked_out'
                     AND r.start_minute <= ? AND ? < r.end_minute LIMIT 1""",
                (code, now, now)).fetchone()
            if busy is not None:
                raise ApiError(409, "costume_checked_out",
                               f"戏服 {code} 正在预约 {busy['id']} 的演出占用期间，不能装车")

        total_after = len(existing) + len([c for c in codes if c not in existing])
        if total_after > int(t["capacity"]):
            raise ApiError(409, "truck_capacity_exceeded",
                           f"车次 {t['code']} 容量 {t['capacity']} 件，装车后将达 {total_after} 件",
                           {"capacity": t["capacity"], "existing": sorted(existing),
                            "requested": codes})

        reporter = str(payload.get("reporter") or "库管")
        note = str(payload.get("note") or "")
        for code in codes:
            rid = pending_map[code]["reservation_ids"][0] if pending_map.get(code) else None
            conn.execute(
                "INSERT INTO tr_truck_loads(truck_id,costume_code,reservation_id,"
                "loaded_at,reporter,note) VALUES (?,?,?,?,?,?)",
                (tid, code, rid, now, reporter, note))
        conn.execute(
            "UPDATE tr_trucks SET status='dispatched', actual_depart_at=?, "
            "load_report_id=?, updated_at=? WHERE id=?",
            (now, report_id, now_iso(), tid))
        svc.event(conn, "tour_truck_loaded",
                  {"truck_id": tid, "code": t["code"], "loaded_at": now,
                   "costumes": codes, "reporter": reporter,
                   "empty": not codes})
    return {"ok": True, "replayed": False,
            "truck": get_truck_detail(conn, tid)}


def arrive_truck(conn, tid: int, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = payload or {}
    with svc.immediate(conn):
        now = TP.current_minute(conn)
        t = _get_truck_row(conn, tid)
        if t["status"] == "arrived":
            return {"ok": True, "replayed": True, "truck": _truck_summary(conn, t)}
        if t["status"] == "scheduled":
            raise ApiError(409, "truck_not_dispatched",
                           f"车次 {t['code']} 尚未在发车分钟登记装车，不能登记实到")
        if now < int(t["eta_at"]):
            raise ApiError(409, "arrival_before_eta",
                           f"当前业务分钟 {now} 早于预计到货分钟 {t['eta_at']}；"
                           f"整车只能在预计到货分钟或之后登记实到",
                           {"current_minute": now, "eta_at": t["eta_at"]})
        late = 1 if now > int(t["eta_at"]) else 0
        conn.execute(
            "UPDATE tr_trucks SET status='arrived', actual_arrive_at=?, late=?, updated_at=? "
            "WHERE id=?", (now, late, now_iso(), tid))
        svc.event(conn, "tour_truck_arrived",
                  {"truck_id": tid, "code": t["code"], "arrived_at": now,
                   "eta_at": t["eta_at"], "late": bool(late),
                   "costumes": [r["costume_code"] for r in conn.execute(
                       "SELECT costume_code FROM tr_truck_loads WHERE truck_id=? ORDER BY id",
                       (tid,))]})
        replan = replan_all(conn, reason="truck_arrived")
    return {"ok": True, "replayed": False, "late": bool(late),
            "truck": get_truck_detail(conn, tid), "replan": replan}


# ============================================================ reservations

def _reservation_summary(r: dict[str, Any] | sqlite3.Row, now: int) -> dict[str, Any]:
    if isinstance(r, sqlite3.Row):
        d = dict(r)
        d["acceptable"] = loads(d.pop("acceptable_json", "[]"), [])
        d["itinerary"] = loads(d.pop("itinerary_json", "[]"), [])
        d["plan_blockers"] = loads(d.pop("blockers_json", "[]"), [])
    else:
        d = dict(r)
    d["effective_status"] = TP.effective_status(d, now)
    d["leg_codes"] = [l.get("code") for l in d.get("itinerary", [])]
    return d


def list_reservations(conn) -> list[dict[str, Any]]:
    now = TP.current_minute(conn)
    return [_reservation_summary(r, now) for r in conn.execute(
        "SELECT * FROM tr_reservations ORDER BY id")]


def _live_view(conn, r: dict[str, Any], now: int, ctx: dict[str, Any]) -> dict[str, Any]:
    """Current-facts view layered on top of the persisted authoritative plan."""
    blockers: list[dict[str, Any]] = []
    eff = TP.effective_status(r, now)
    promised = r.get("promised_costume")
    q = ctx["qual"].get(promised) if promised else None
    if promised and (q is None or not q["qualified"]):
        blockers.extend(q["reasons"] if q else [
            {"code": "costume_not_registered", "message": f"承诺戏服 {promised} 未登记"}])

    enriched_legs: list[dict[str, Any]] = []
    for leg in r.get("itinerary", []):
        live = dict(leg)
        t = ctx["trucks"].get(leg.get("truck_id"))
        if t is not None:
            live["status"] = t["status"]
            live["actual_arrive_at"] = t["actual_arrive_at"]
            live["actual_depart_at"] = t["actual_depart_at"]
            live["late"] = bool(t["late"])
        if live.get("status") == "arrived":
            state = "arrived"
        elif live.get("status") == "dispatched":
            state = "in_transit_overdue" if now > int(live["eta_at"]) else "in_transit"
            if state == "in_transit_overdue":
                blockers.append({
                    "code": "truck_overdue_unarrived",
                    "message": f"车次 {live['code']} 已过预计到货 {live['eta_at']} 仍未登记实到，"
                               f"实到前不能为后续场次作保证",
                    "truck_code": live["code"], "eta_at": live["eta_at"]})
        else:
            if now > int(live["depart_at"]):
                state = "departure_closed"
                blockers.append({
                    "code": "leg_departure_closed",
                    "message": f"安排车次 {live['code']} 发车分钟 {live['depart_at']} 已过且未装车发车，"
                               f"该段运输已失效",
                    "truck_code": live["code"], "depart_at": live["depart_at"]})
            elif now == int(live["depart_at"]):
                state = "due_load"
            else:
                state = "scheduled"
        live["leg_state"] = state
        enriched_legs.append(live)

    loc = TP.location_from_ctx(ctx, promised, now) if promised else None
    if eff == "missed" and r["status"] == "active":
        blockers.append({"code": "reservation_missed",
                         "message": f"已超过预约开始分钟 {r['start_minute']} 仍未领用，记为错过",
                         "start_minute": r["start_minute"]})
    if eff == "active" and now > int(r["start_minute"]):
        # Persisted status lag (should normally have been marked by clock advance).
        blockers.append({"code": "reservation_missed",
                         "message": f"已超过开始分钟 {r['start_minute']}，记为错过"})

    ready = False
    if eff == "active" and now == int(r["start_minute"]):
        if q is not None and q["qualified"] and loc is not None \
                and loc["kind"] == "venue" and loc["venue"] == r["venue_code"]:
            ready = True
        else:
            if loc is not None and not (loc["kind"] == "venue"
                                        and loc["venue"] == r["venue_code"]):
                blockers.append({
                    "code": "costume_not_present",
                    "message": f"领用核对失败：承诺戏服 {promised} 实物当前不在场馆 "
                               f"{r['venue_code']}（实际位置：{_loc_text(loc)}）",
                    "location": loc, "required_venue": r["venue_code"]})
            elif loc is not None and loc["kind"] == "venue" \
                    and loc["venue"] != r["venue_code"]:
                blockers.append({
                    "code": "costume_not_at_venue",
                    "message": f"戏服在 {loc['venue']}，不在预约场馆 {r['venue_code']}",
                    "location": loc, "required_venue": r["venue_code"]})

    if eff == "checked_out":
        usage = "in_use" if now < int(r["end_minute"]) else "finished"
    elif eff == "cancelled":
        usage = "cancelled"
    elif eff == "missed":
        usage = "missed"
    else:
        usage = "scheduled"

    remaining = [l["code"] for l in enriched_legs if l["leg_state"] != "arrived"]
    health = "feasible"
    if eff == "cancelled":
        health = "cancelled"
    elif eff == "checked_out":
        health = "checked_out"
    elif eff == "missed":
        health = "missed"
    elif blockers or r.get("plan_status") == "gap":
        health = "gap"
        if r.get("plan_status") == "gap":
            blockers.extend(r.get("plan_blockers", []))
    return {"effective_status": eff, "usage_state": usage, "location": loc,
            "itinerary_live": enriched_legs, "remaining_legs": remaining,
            "blockers": blockers, "ready_to_checkout": ready,
            "plan_health": health,
            "can_checkout": ready}


def _loc_text(loc: dict[str, Any]) -> str:
    if loc["kind"] == "transit":
        return f"在途车次 {loc.get('truck_code')}（前往 {loc.get('dest_venue')}）"
    return f"场馆 {loc.get('venue')}" + ("（初始在馆）" if loc.get("home") else "")


def get_reservation_detail(conn, rid: int) -> dict[str, Any]:
    row = _get_reservation_row(conn, rid)
    now = TP.current_minute(conn)
    ctx = TP.load_context(conn, now)
    r = next(x for x in ctx["reservations"] if x["id"] == rid)
    view = _live_view(conn, r, now, ctx)
    out = _reservation_summary(row, now)
    out["view"] = view
    out["promised_costume_detail"] = (
        get_costume_detail(conn, r["promised_costume"]) if r.get("promised_costume") else None)
    return out


def create_reservation(conn, payload: dict[str, Any]) -> dict[str, Any]:
    venue_code = str(payload.get("venue_code") or payload.get("venue") or "").strip()
    start = _int_minute(payload.get("start_minute", payload.get("start")),
                        "start_minute", minimum=0)
    end = _int_minute(payload.get("end_minute", payload.get("end")), "end_minute", minimum=0)
    if end <= start:
        raise ApiError(400, "bad_interval", f"用服区间必须满足 start < end，收到 [{start},{end})")
    acceptable = payload.get("acceptable", payload.get("acceptable_costumes",
                                                        payload.get("costumes", [])))
    if not isinstance(acceptable, list) or not acceptable or \
            not all(isinstance(c, str) and c.strip() for c in acceptable):
        raise ApiError(400, "bad_acceptable",
                       "acceptable 必须是非空的可接受戏服编号列表（成功时锁定其中一件）")
    acceptable = list(dict.fromkeys(c.strip() for c in acceptable))
    code = str(payload.get("code") or "").strip()

    with svc.immediate(conn):
        now = TP.current_minute(conn)
        if start < now:
            raise ApiError(400, "interval_in_past",
                           f"用服开始分钟 {start} 已过去（当前业务分钟 {now}）；"
                           f"只能预约尚未过去的区间")
        _get_venue(conn, venue_code)
        for c in acceptable:
            if conn.execute("SELECT 1 FROM tr_costumes WHERE code=?", (c,)).fetchone() is None:
                raise ApiError(404, "costume_not_registered",
                               f"可接受戏服编号 {c!r} 未登记")
        if code and conn.execute("SELECT 1 FROM tr_reservations WHERE code=?", (code,)).fetchone():
            raise ApiError(409, "reservation_code_exists", f"预约编号 {code} 已存在")

        ctx = TP.load_context(conn, now)
        virtual = {"id": -1, "code": code or "<new>", "venue_code": venue_code,
                   "start_minute": start, "end_minute": end, "acceptable": acceptable}
        solution = TP.solve_arrangement(ctx, new_res=virtual, new_costume_domain=acceptable)
        new_key = ("new",)
        new_opt = solution["assignment"].get(new_key)
        if not (new_opt and new_opt.get("route")):
            # Structured gap diagnosis for every candidate costume.
            candidates = []
            for c in acceptable:
                q = ctx["qual"].get(c)
                item = {"costume_code": c, "qualified": bool(q and q["qualified"])}
                if q is not None and not q["qualified"]:
                    item["blockers"] = q["reasons"]
                else:
                    vr = dict(virtual)
                    item["routes_found"] = len(TP.enumerate_routes(ctx, vr, c, now))
                    item["blockers"] = TP.diagnose_gap(ctx, vr, c, now)
                candidates.append(item)
            raise ApiError(422, "no_tour_arrangement",
                           "无法在保住当前已能兑现预约的前提下为该预约接出连续行程"
                           "（新预约未创建；既有承诺与安排不变）",
                           {"current_minute": now, "venue": venue_code,
                            "interval": [start, end], "candidates": candidates,
                            "solver_vector": list(solution["best_vector"])})

        chosen = new_opt["costume"]
        new_legs = [TP.leg_snapshot(ctx["trucks"][tid])
                    for tid in new_opt["route"]["legs"]]

        # Persist re-routed itineraries of all earlier active reservations
        # (their promised costumes are never touched).
        records = TP.build_plan_records(ctx, solution)
        ts = now_iso()
        if not code:
            code = f"R-{uuid.uuid4().hex[:8].upper()}"
        cur = conn.execute(
            """INSERT INTO tr_reservations(code,venue_code,start_minute,end_minute,
                   acceptable_json,promised_costume,status,plan_status,itinerary_json,
                   blockers_json,created_at)
               VALUES (?,?,?,?,?,?,'active','feasible',?,?,?)""",
            (code, venue_code, start, end, dump(acceptable), chosen,
             dump(new_legs), "[]", ts))
        new_id = cur.lastrowid
        updated_existing = []
        for rid, rec in records.items():
            conn.execute(
                "UPDATE tr_reservations SET itinerary_json=?, plan_status=?, blockers_json=? "
                "WHERE id=?",
                (dump(rec["itinerary"]),
                 "feasible" if rec["feasible"] else "gap", dump(rec["blockers"]), rid))
            updated_existing.append(rid)
        svc.event(conn, "tour_reservation_created",
                  {"reservation_id": new_id, "code": code, "venue": venue_code,
                   "interval": [start, end], "acceptable": acceptable,
                   "promised_costume": chosen, "legs": [l["code"] for l in new_legs],
                   "rerouted_reservation_ids": updated_existing})
        svc.event(conn, "tour_arrangement_committed",
                  {"new_reservation_id": new_id, "all_plan_ids": sorted(records) + [new_id]})
    return get_reservation_detail(conn, new_id)


def cancel_reservation(conn, rid: int, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = payload or {}
    with svc.immediate(conn):
        r = _get_reservation_row(conn, rid)
        if r["status"] == "cancelled":
            return {"ok": True, "replayed": True,
                    "reservation": get_reservation_detail(conn, rid)}
        if r["status"] == "checked_out":
            raise ApiError(409, "reservation_checked_out",
                           f"预约 {r['code']} 已由场馆领用记账，不能取消（已发生的领用事实保留）")
        reason = str(payload.get("reason") or "")
        conn.execute("UPDATE tr_reservations SET status='cancelled', cancelled_at=?, "
                     "cancel_reason=? WHERE id=?", (now_iso(), reason, rid))
        svc.event(conn, "tour_reservation_cancelled",
                  {"reservation_id": rid, "code": r["code"], "reason": reason,
                   "promised_costume": r["promised_costume"]})
        replan = replan_all(conn, reason="reservation_cancelled")
    return {"ok": True, "reservation": get_reservation_detail(conn, rid), "replan": replan}


def checkout_reservation(conn, rid: int, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = payload or {}
    report_id = str(payload.get("report_id") or "").strip()
    err: ApiError | None = None
    with svc.immediate(conn):
        now = TP.current_minute(conn)
        r = _get_reservation_row(conn, rid)
        if r["status"] == "checked_out":
            return {"ok": True, "replayed": True,
                    "reservation": get_reservation_detail(conn, rid)}
        if r["status"] == "cancelled":
            raise ApiError(409, "reservation_cancelled", f"预约 {r['code']} 已取消，不能领用")

        if r["status"] == "missed" or now > int(r["start_minute"]):
            if r["status"] == "active":
                conn.execute("UPDATE tr_reservations SET status='missed' WHERE id=?", (rid,))
                svc.event(conn, "tour_reservation_missed",
                          {"reservation_id": rid, "code": r["code"], "clock_minute": now,
                           "reason": "checkout_after_start"})
            err = ApiError(409, "reservation_missed",
                           f"当前业务分钟 {now} 已超过开始分钟 {r['start_minute']}，"
                           f"该预约记为错过，不能再领用",
                           {"current_minute": now, "start_minute": r["start_minute"]})
        elif now < int(r["start_minute"]):
            err = ApiError(409, "show_not_started",
                           f"预约开始分钟为 {r['start_minute']}，当前 {now}，尚未到领用时刻",
                           {"current_minute": now, "start_minute": r["start_minute"]})
        else:
            # now == start_minute: the single legal checkout minute.
            ctx = TP.load_context(conn, now)
            rr = next(x for x in ctx["reservations"] if x["id"] == rid)
            view = _live_view(conn, rr, now, ctx)
            if not view["ready_to_checkout"]:
                err = ApiError(409, "costume_not_available_for_checkout",
                               "场馆领用核对未通过：实物未确实到场或戏服当前不可穿",
                               {"current_minute": now, "view": view})
            else:
                reporter = str(payload.get("reporter") or r["checkout_reporter"] or "场馆")
                note = str(payload.get("note") or "")
                conn.execute(
                    "UPDATE tr_reservations SET status='checked_out', checked_out_at=?, "
                    "checkout_reporter=?, checkout_note=?, checkout_report_id=? WHERE id=?",
                    (now, reporter, note, report_id, rid))
                svc.event(conn, "tour_costume_checked_out",
                          {"reservation_id": rid, "code": r["code"],
                           "venue": r["venue_code"], "costume": r["promised_costume"],
                           "checked_out_at": now, "reporter": reporter})
    if err is not None:
        raise err
    return {"ok": True, "checked_out_at": now,
            "reservation": get_reservation_detail(conn, rid)}


def replan_reservation(conn, rid: int) -> dict[str, Any]:
    with svc.immediate(conn):
        _get_reservation_row(conn, rid)
        replan = replan_all(conn, reason="manual_replan")
    return {"ok": True, "replan": replan, "reservation": get_reservation_detail(conn, rid)}


def replan_all(conn, *, reason: str) -> dict[str, Any]:
    """Re-solve the global arrangement for every live reservation and persist.

    Promised costumes are fixed; only not-yet-executed legs may be re-routed.
    This is called inside an already-open ``BEGIN IMMEDIATE`` transaction by
    the use cases above (and never opens its own transaction).
    """
    now = TP.current_minute(conn)
    ctx = TP.load_context(conn, now)
    solution = TP.solve_arrangement(ctx)
    records = TP.build_plan_records(ctx, solution)
    changed: list[int] = []
    plans = []
    for rid, rec in records.items():
        r = next(x for x in ctx["reservations"] if x["id"] == rid)
        new_status = "feasible" if rec["feasible"] else "gap"
        if r["itinerary"] != rec["itinerary"] or r["plan_status"] != new_status:
            changed.append(rid)
        conn.execute(
            "UPDATE tr_reservations SET itinerary_json=?, plan_status=?, blockers_json=? "
            "WHERE id=?",
            (dump(rec["itinerary"]), new_status, dump(rec["blockers"]), rid))
        plans.append({"reservation_id": rid, "code": r["code"],
                      "venue": r["venue_code"], "interval": [r["start_minute"], r["end_minute"]],
                      "promised_costume": rec["promised"], "plan_status": new_status,
                      "legs": [l["code"] for l in rec["itinerary"]],
                      "blockers": rec["blockers"]})
    svc.event(conn, "tour_plan_replanned",
              {"reason": reason, "current_minute": now, "changed": changed,
               "feasible": [p["reservation_id"] for p in plans if p["plan_status"] == "feasible"],
               "gap": [p["reservation_id"] for p in plans if p["plan_status"] == "gap"]})
    return {"current_minute": now, "reason": reason, "changed_reservation_ids": changed,
            "plans": plans}


# ============================================================ board

def overview(conn) -> dict[str, Any]:
    now = TP.current_minute(conn)
    ctx = TP.load_context(conn, now)
    return {
        "current_minute": now,
        "venues": list_venues(conn),
        "costumes": list_costumes(conn),
        "trucks": list_trucks(conn),
        "reservations": list_reservations(conn),
        "counts": {
            "venues": len(ctx["venues"]),
            "costumes": len(ctx["costumes"]),
            "qualified_costumes": sum(1 for q in ctx["qual"].values() if q["qualified"]),
            "trucks": len(ctx["trucks"]),
            "active_reservations": sum(1 for r in ctx["reservations"]
                                       if r["effective_status"] == "active"),
            "checked_out": sum(1 for r in ctx["reservations"]
                               if r["status"] == "checked_out"),
            "missed": sum(1 for r in ctx["reservations"] if r["status"] == "missed"),
            "cancelled": sum(1 for r in ctx["reservations"] if r["status"] == "cancelled"),
        },
    }
