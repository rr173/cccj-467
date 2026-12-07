"""Tour arrangement planner: continuous itinerary construction + priority solver.

The tour domain treats every business minute as an integer clock value kept in
``tr_clock``.  An arrangement is a *continuous chain of one-way truck legs* for
one locked costume, built from the costume's **actual custody facts**
(home venue -> actually loaded truck -> arrived destination -> venue) and the
registered scheduled trucks.

Hard rules implemented here
----------------------------
* A route starts at the costume's real current location.  If the costume is
  already on a dispatched (in-transit) truck, that truck is the forced prefix
  ("必须从实际保管位置及已在途的车次接出一条连续行程").
* Consecutive legs connect venue == venue and ``next.depart >= prev.eta``
  (equality allowed: a show ending at minute ``e`` may load a truck departing
  at ``e`` because usage intervals are half-open ``[start, end)``).
* The last leg arrives no later than the reservation start (equality allowed:
  "到货恰逢开始时可领用").
* A truck leg interval must not overlap any performance interval of the same
  costume that is still a live commitment / actual checkout ("不能在演出占用
  期间搭车").  Missed/cancelled shows no longer occupy the costume.
* Truck capacity counts **distinct costumes** per truck; several reservations
  of the same costume sharing one leg occupy exactly one unit.
* Reservations are prioritised by acceptance order (row id).  The global
  solver maximises the lexicographic feasibility vector: an earlier reservation
  whose achievable outcome is equal is never sacrificed for a later one
  ("按受理顺序优先兑现……对前序预约的可兑现结果相同的方案，再比较下一场能否
  兑现。仍并列时任选").  The chosen assignment is persisted and is the single
  arrangement used by both the pending-load query and field verification.
"""
from __future__ import annotations

from typing import Any

from db import loads

MAX_LEGS = 6
DFS_NODE_BUDGET = 500_000


# ---------------------------------------------------------------- context

def current_minute(conn) -> int:
    row = conn.execute("SELECT current_minute FROM tr_clock WHERE id = 1").fetchone()
    return int(row["current_minute"]) if row else 0


def effective_status(res: dict[str, Any], now: int) -> str:
    """Lifecycle status derived from the persisted row and the current clock."""
    st = res.get("status") or "active"
    if st == "active" and now > int(res["start_minute"]):
        return "missed"  # 超过开始分钟仍未领用 -> 错过（由时钟推进/领用事务落账）
    return st


def costume_qualification(conn, code: str) -> dict[str, Any] | None:
    """Check the actual assembly + quality judgment of one whole costume."""
    c = conn.execute("SELECT code FROM tr_costumes WHERE code=?", (code,)).fetchone()
    if c is None:
        return None
    reasons: list[dict[str, Any]] = []
    parts = conn.execute(
        "SELECT * FROM tr_costume_parts WHERE costume_code=? ORDER BY id", (code,)).fetchall()
    if not parts:
        reasons.append({"code": "no_parts_registered",
                        "message": f"戏服 {code} 未登记任何部位/实物装配"})
    for p in parts:
        if p["quality"] != "ok":
            reasons.append({
                "code": "part_not_usable",
                "message": f"部位 {p['part_code']} 的实物 {p['item_code']} 质量判定为 {p['quality']}，不可穿",
                "part_code": p["part_code"], "item_code": p["item_code"],
                "quality": p["quality"]})
    seams = conn.execute(
        "SELECT * FROM tr_costume_seams WHERE costume_code=? ORDER BY id", (code,)).fetchall()
    if not seams:
        reasons.append({"code": "no_seams_registered",
                        "message": f"戏服 {code} 未登记原有接缝"})
    for s in seams:
        anchors = loads(s["anchors_json"], [])
        if not s["closed"]:
            reasons.append({"code": "seam_open",
                            "message": f"原有接缝 {s['seam_code']} 尚未合好",
                            "seam_code": s["seam_code"]})
        if not s["pattern_ok"]:
            bad = [a for a in anchors if not a.get("matched")]
            reasons.append({
                "code": "pattern_not_matched",
                "message": f"接缝 {s['seam_code']} 纹样锚点不配套: "
                           + ", ".join(f"#{a.get('seq')}" for a in bad),
                "seam_code": s["seam_code"],
                "mismatched_seqs": [a.get("seq") for a in bad]})
    return {"costume_code": code, "qualified": not reasons, "reasons": reasons,
            "parts": [dict(p) for p in parts], "seams": [dict(s) for s in seams]}


def load_context(conn, now: int) -> dict[str, Any]:
    venues = {r["code"]: dict(r) for r in conn.execute("SELECT * FROM tr_venues")}
    costumes = {r["code"]: dict(r) for r in conn.execute("SELECT * FROM tr_costumes")}

    trucks: dict[int, dict[str, Any]] = {}
    for r in conn.execute("SELECT * FROM tr_trucks ORDER BY id"):
        t = dict(r)
        t["load_codes"] = [x["costume_code"] for x in conn.execute(
            "SELECT costume_code FROM tr_truck_loads WHERE truck_id=? ORDER BY id", (r["id"],))]
        trucks[t["id"]] = t

    all_loads: list[dict[str, Any]] = [dict(r) for r in conn.execute(
        "SELECT * FROM tr_truck_loads ORDER BY id")]
    loads_by_costume: dict[str, list[dict[str, Any]]] = {}
    for ld in all_loads:
        loads_by_costume.setdefault(ld["costume_code"], []).append(ld)

    reservations: list[dict[str, Any]] = []
    for r in conn.execute("SELECT * FROM tr_reservations ORDER BY id"):
        d = dict(r)
        d["acceptable"] = loads(d.pop("acceptable_json"), [])
        d["itinerary"] = loads(d.pop("itinerary_json"), [])
        d["plan_blockers"] = loads(d.pop("blockers_json"), [])
        d["effective_status"] = effective_status(d, now)
        reservations.append(d)

    intervals: dict[str, list[tuple[Any, int, int]]] = {}
    for r in reservations:
        c = r.get("promised_costume")
        if not c:
            continue
        # Occupancy only exists after the venue actually checks the costume out
        # (记账后占用到结束), or for a strictly-future committed show whose
        # promise still stands.  A never-checked reservation at/past its start
        # minute is due/missed and must not block later transport planning.
        if r["status"] == "checked_out":
            intervals.setdefault(c, []).append((r["id"], int(r["start_minute"]),
                                                int(r["end_minute"])))
        elif r["effective_status"] == "active" and int(r["start_minute"]) > now:
            intervals.setdefault(c, []).append((r["id"], int(r["start_minute"]),
                                                int(r["end_minute"])))

    qual: dict[str, dict[str, Any]] = {}
    for code in costumes:
        q = costume_qualification(conn, code)
        if q is not None:
            qual[code] = q

    return {"now": now, "venues": venues, "costumes": costumes, "trucks": trucks,
            "loads_by_costume": loads_by_costume, "reservations": reservations,
            "intervals": intervals, "qual": qual}


# ---------------------------------------------------------------- location

def location_from_ctx(ctx: dict[str, Any], code: str, now: int) -> dict[str, Any]:
    """Actual custodial location of a costume from handoff facts only."""
    for ld in reversed(ctx["loads_by_costume"].get(code, [])):
        t = ctx["trucks"].get(ld["truck_id"])
        if t is None:
            continue
        if t["status"] == "dispatched":
            return {"kind": "transit", "truck_id": t["id"], "truck_code": t["code"],
                    "dest_venue": t["dest_venue"], "origin_venue": t["origin_venue"],
                    "depart_at": t["depart_at"], "eta_at": t["eta_at"],
                    "overdue": now > int(t["eta_at"])}
        if t["status"] == "arrived":
            return {"kind": "venue", "venue": t["dest_venue"], "via_truck": t["code"],
                    "arrived_at": t["actual_arrive_at"], "late": bool(t["late"])}
    for r in ctx["reservations"]:
        if r.get("promised_costume") == code and r["status"] == "checked_out":
            if int(r["start_minute"]) <= now < int(r["end_minute"]):
                return {"kind": "venue", "venue": r["venue_code"],
                        "reservation_id": r["id"], "in_use_until": r["end_minute"]}
    c = ctx["costumes"].get(code)
    return {"kind": "venue", "venue": c["home_venue"] if c else None, "home": True}


# ---------------------------------------------------------------- routes

def leg_snapshot(t: dict[str, Any]) -> dict[str, Any]:
    return {"truck_id": t["id"], "code": t["code"], "origin": t["origin_venue"],
            "dest": t["dest_venue"], "depart_at": int(t["depart_at"]),
            "eta_at": int(t["eta_at"]), "capacity": int(t["capacity"]),
            "status": t["status"], "actual_depart_at": t["actual_depart_at"],
            "actual_arrive_at": t["actual_arrive_at"], "late": bool(t["late"])}


def _overlaps_show(depart: int, eta: int, intervals: list[tuple[Any, int, int]]) -> Any:
    """Half-open interval overlap [depart, eta) vs [s, e)."""
    for sid, s, e in intervals:
        if depart < e and s < eta:
            return sid
    return None


def enumerate_routes(ctx: dict[str, Any], res: dict[str, Any], costume: str,
                     now: int) -> list[dict[str, Any]]:
    """All deterministic continuous routes for one fixed costume/reservation.

    A route is ``{"legs": [truck_id, ...]}`` ordered in time.  Geometry and
    same-costume show-occupancy are hard filters; truck capacity is resolved by
    the joint solver because several reservations share trucks.
    """
    trucks = ctx["trucks"]
    target = res["venue_code"]
    start_at = int(res["start_minute"])
    intervals = ctx["intervals"].get(costume, [])
    loc = location_from_ctx(ctx, costume, now)
    routes: list[dict[str, Any]] = []
    seen_keys: set[tuple[int, ...]] = set()

    def add_route(legs: list[int]) -> None:
        key = tuple(legs)
        if key in seen_keys:
            return
        seen_keys.add(key)
        routes.append({"legs": list(legs), "key": key})

    def extend(legs: list[int], cur_venue: str | None, cur_time: int,
               depth: int) -> None:
        if depth > MAX_LEGS:
            return
        # Record the route as soon as it reaches the target in time.
        if cur_venue == target:
            last_eta = 0 if not legs else int(trucks[legs[-1]]["eta_at"])
            if last_eta <= start_at:
                add_route(legs)
        # Extend with a next one-way truck.
        candidates = []
        for t in trucks.values():
            if t["id"] in legs:
                continue
            if t["status"] != "scheduled":
                continue  # dispatched/arrived trips are facts, not re-routable legs
            if int(t["depart_at"]) < now:
                continue  # departure window already closed
            if cur_venue is not None and t["origin_venue"] != cur_venue:
                continue
            if int(t["depart_at"]) < cur_time:
                continue  # cannot connect before the previous leg's ETA
            conflict = _overlaps_show(int(t["depart_at"]), int(t["eta_at"]), intervals)
            if conflict is not None:
                continue  # would ride during a show occupancy of this costume
            candidates.append(t)
        candidates.sort(key=lambda t: (int(t["depart_at"]), int(t["eta_at"]), t["id"]))
        for t in candidates:
            extend(legs + [t["id"]], t["dest_venue"], int(t["eta_at"]), depth + 1)

    if loc["kind"] == "transit":
        t0 = trucks.get(loc["truck_id"])
        # The in-transit truck is the forced fixed prefix (its manifest is fixed).
        if t0 is not None and costume in t0["load_codes"] and t0["status"] == "dispatched":
            extend([t0["id"]], t0["dest_venue"], int(t0["eta_at"]), 1)
        else:
            # Location says transit but the truck row is gone/inconsistent:
            # fall back to its destination venue as best knowledge.
            extend([], loc.get("dest_venue"), now, 0)
    else:
        extend([], loc["venue"], now, 0)

    # Canonical deterministic order: fewer legs, earlier arrival, id tuple.
    routes.sort(key=lambda r: (len(r["legs"]),
                               int(trucks[r["legs"][-1]]["eta_at"]) if r["legs"] else -1,
                               r["key"]))
    return routes


def diagnose_gap(ctx: dict[str, Any], res: dict[str, Any], costume: str,
                 now: int) -> list[dict[str, Any]]:
    """Human/structured blockers explaining why no route was found."""
    out: list[dict[str, Any]] = []
    q = ctx["qual"].get(costume)
    if q is not None and not q["qualified"]:
        out.extend(q["reasons"])
    loc = location_from_ctx(ctx, costume, now)
    out.append({"code": "no_continuous_itinerary",
                "message": f"戏服 {costume} 无法从当前保管位置连续接驳到 {res['venue_code']} "
                           f"并在 {res['start_minute']} 前到货",
                "location": loc, "target_venue": res["venue_code"],
                "start_minute": res["start_minute"]})
    # Concrete local causes.
    if loc["kind"] == "transit":
        out.append({"code": "costume_in_transit",
                    "message": f"戏服正在车次 {loc['truck_code']} 上在途，实到未登记",
                    "truck_code": loc["truck_code"], "eta_at": loc["eta_at"],
                    "overdue": loc.get("overdue", False)})
    origin = loc.get("venue") if loc["kind"] == "venue" else loc.get("dest_venue")
    if origin is not None:
        n_out = sum(1 for t in ctx["trucks"].values()
                    if t["status"] == "scheduled" and t["origin_venue"] == origin
                    and int(t["depart_at"]) >= now)
        if n_out == 0:
            out.append({"code": "no_outbound_truck",
                        "message": f"起运馆 {origin} 没有尚未发车的可装车次",
                        "origin_venue": origin})
    return out


# ---------------------------------------------------------------- solver

def _option_index(option: dict[str, Any] | None) -> tuple:
    if option is None:
        return (1, 0, ())
    route = option.get("route")
    if route is None:
        return (1, 0, ())
    return (0, len(route["legs"]), route["key"])


def solve_arrangement(ctx: dict[str, Any], *, new_res: dict[str, Any] | None = None,
                      new_costume_domain: list[str] | None = None) -> dict[str, Any]:
    """Lexicographic priority CSP over all active reservations.

    Returns ``{"keys": [...], "assignment": {key: option|None},
    "feasible": {key: bool}, "best_vector": tuple}``.  Keys are
    ``("r", reservation_id)`` in acceptance order followed by ``("new",)``.
    """
    now = ctx["now"]
    keys: list[tuple] = []
    domains: dict[tuple, list[dict[str, Any] | None]] = {}
    key_res: dict[tuple, dict[str, Any]] = {}

    active = [r for r in ctx["reservations"] if r["effective_status"] == "active"
              and r.get("promised_costume")]
    for r in active:
        k = ("r", r["id"])
        keys.append(k)
        key_res[k] = r
        costume = r["promised_costume"]
        routes = enumerate_routes(ctx, r, costume, now)
        opts = [{"costume": costume, "route": rt} for rt in routes]
        opts.append(None)  # explicit gap fallback so a complete assignment always exists
        domains[k] = opts

    new_key = None
    if new_res is not None:
        new_key = ("new",)
        keys.append(new_key)
        key_res[new_key] = new_res
        opts: list[dict[str, Any] | None] = []
        for code in (new_costume_domain or []):
            q = ctx["qual"].get(code)
            if q is None or not q["qualified"]:
                continue  # 不合格戏服不能纳入安排
            for rt in enumerate_routes(ctx, new_res, code, now):
                opts.append({"costume": code, "route": rt})
        opts.append(None)
        domains[new_key] = opts

    trucks = ctx["trucks"]
    # Fixed capacity already consumed by actual manifests of dispatched trucks.
    cap_sets: dict[int, set[str]] = {tid: set(t["load_codes"]) for tid, t in trucks.items()}

    best: dict[str, Any] | None = None
    best_vec: tuple[int, ...] | None = None
    best_idx: tuple[tuple, ...] | None = None
    assign: dict[tuple, dict[str, Any] | None] = {}
    nodes = 0
    budget_exceeded = False

    def occupancy_ok() -> bool:
        for k, opt in assign.items():
            if not opt or not opt.get("route"):
                continue
            c = opt["costume"]
            intervals = list(ctx["intervals"].get(c, []))
            if new_key is not None and assign.get(new_key) and assign[new_key]["costume"] == c:
                intervals.append(("__new__", int(new_res["start_minute"]),
                                  int(new_res["end_minute"])))  # type: ignore[union-attr]
            for tid in opt["route"]["legs"]:
                t = trucks[tid]
                if _overlaps_show(int(t["depart_at"]), int(t["eta_at"]), intervals) is not None:
                    return False
        return True

    def dfs(i: int) -> None:
        nonlocal best, best_vec, best_idx, nodes, budget_exceeded
        if budget_exceeded:
            return
        nodes += 1
        if nodes > DFS_NODE_BUDGET:
            budget_exceeded = True
            return
        if i == len(keys):
            if not occupancy_ok():
                return
            vec = tuple(1 if (assign[k] and assign[k].get("route")) else 0 for k in keys)
            idx = tuple(domains[k].index(assign[k]) if assign[k] is not None
                        else len(domains[k]) - 1 for k in keys)
            if (best_vec is None or vec > best_vec
                    or (vec == best_vec and (best_idx is None or idx < best_idx))):
                best_vec = vec
                best_idx = idx
                best = {"assignment": dict(assign)}
            return
        k = keys[i]
        for opt in domains[k]:
            added: list[int] = []
            ok = True
            if opt is not None and opt.get("route") is not None:
                c = opt["costume"]
                for tid in opt["route"]["legs"]:
                    s = cap_sets.setdefault(tid, set())
                    if c not in s:
                        t = trucks[tid]
                        if len(s) >= int(t["capacity"]):
                            ok = False
                            break
                        s.add(c)
                        added.append(tid)
            if not ok:
                continue
            assign[k] = opt
            dfs(i + 1)
            assign.pop(k, None)
            for tid in added:
                cap_sets[tid].discard(opt["costume"])  # type: ignore[union-attr]

    dfs(0)

    if best is None:
        # Budget exhaustion / no leaf: deterministic priority greedy fallback.
        assignment: dict[tuple, dict[str, Any] | None] = {}
        cap2 = {tid: set(t["load_codes"]) for tid, t in trucks.items()}
        for k in keys:
            chosen = None
            for opt in domains[k]:
                if opt is None or not opt.get("route"):
                    if chosen is None:
                        chosen = None
                    continue
                fits = True
                for tid in opt["route"]["legs"]:
                    s = cap2.setdefault(tid, set())
                    if opt["costume"] not in s and len(s) >= int(trucks[tid]["capacity"]):
                        fits = False
                        break
                if fits:
                    for tid in opt["route"]["legs"]:
                        cap2.setdefault(tid, set()).add(opt["costume"])
                    chosen = opt
                    break
            assignment[k] = chosen
        best = {"assignment": assignment}
        best_vec = tuple(1 if (assignment[k] and assignment[k].get("route")) else 0 for k in keys)

    feasible = {k: bool(best["assignment"].get(k) and best["assignment"][k].get("route"))
                for k in keys}
    return {"keys": keys, "assignment": best["assignment"], "feasible": feasible,
            "best_vector": best_vec or (), "budget_exceeded": budget_exceeded,
            "nodes": nodes}


def build_plan_records(ctx: dict[str, Any], solution: dict[str, Any],
                       keys: list[tuple] | None = None) -> dict[int, dict[str, Any]]:
    """Convert a solver assignment into per-reservation persisted records."""
    records: dict[int, dict[str, Any]] = {}
    for k, opt in solution["assignment"].items():
        if k[0] != "r":
            continue
        rid = k[1]
        r = next(x for x in ctx["reservations"] if x["id"] == rid)
        if opt is None or opt.get("route") is None:
            records[rid] = {"promised": r["promised_costume"], "itinerary": [],
                            "feasible": False,
                            "blockers": diagnose_gap(ctx, r, r["promised_costume"], ctx["now"])}
        else:
            legs = [leg_snapshot(ctx["trucks"][tid]) for tid in opt["route"]["legs"]]
            records[rid] = {"promised": opt["costume"], "itinerary": legs,
                            "feasible": True, "blockers": []}
    return records
