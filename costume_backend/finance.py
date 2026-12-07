"""承运运费分摊 / 账单签发 / 收款与原路退款 (carrier freight billing) workflows.

Mounted on top of the tour reservation/transport HTTP backend.  Everything here
is stdlib + SQLite; every mutating workflow runs in ``BEGIN IMMEDIATE`` and the
finance tables use the ``fin_`` prefix (``init_db`` creates them with
IF NOT EXISTS, so an existing database upgrades in place and a restart can keep
reconciling / processing from committed facts).

Domain rules implemented here
-----------------------------
* 仅已登记实到的车次（``tr_trucks.status='arrived'``）能录运费；总运费为
  非负整数“分”，可更正（更正只追加 ``fin_freights`` 行，当前以最新行为准）。
* 按实际装车清单（``tr_truck_loads``）把车次总运费平分到每件戏服；空车的
  全部费用由剧团自担。每件的份额再平分给：该车实到之后、该件下次实际发运
  之前，在到货场馆实际领用（``tr_reservations.status='checked_out'``）这件
  戏服的各场演出。计入实到分钟的领用；不计下一次发运分钟及之后的领用；
  还没有下次发运时，后续在该馆的实领可以改变分摊。
* 无合格场次、或场次尚未登记主办方结算账号时，相应费用由剧团自担。
* 两次平分各自按戏服编号、预约编号的字典序依次补余分（largest-remainder，
  保证分摊总额与运费严格相等）。
* 预约的承诺或变动本身不产生费用归属——只有实际领用事实参与分摊。
* 财务按主办方账号独立试算并签发账单；剧团自担（内置账号 TROUPE）也单独
  出账。逐车次列出目前应计、该账号此前累计签发、本次差额（可负）。后来的
  实际领用/主办方更正/承运金额更正都通过差额出下一张账单；已签账单及其
  当时分摊依据原样保留可查。相同签发重送返回原账单，不重复入账；试算所据
  金额或分摊事实变化后须重新试算（内容指纹变化）。
* 对外账号的实际收款按车次登记，可部分支付；新增收款不得超过当时还应收。
  若超收需要退款，按该车次各笔收款的登记顺序，优先保留最早仍未退的款，
  把超收额退回原收款凭据，允许分次实退；每笔实退指定原凭据且不超过其当前
  可退额。不同车次/账号的收退不能互相顶替。未签发试算、待退余额都不算
  资金实绩。财务回单号全局唯一：完全相同重送返回原回执，同号变更内容拒绝。
"""
from __future__ import annotations

import hashlib
import sqlite3
from typing import Any

import service as svc
from db import dump, loads, now_iso

ApiError = svc.ApiError

# 剧团自担的内置结算账号；不对外收款。
TROUPE_CODE = "TROUPE"
TROUPE_NAME = "剧团自担"


# ============================================================ small helpers

def _int_cents(value: Any, field: str, *, allow_zero: bool = True) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ApiError(400, "bad_amount", f"{field} 必须是整数分，收到 {value!r}")
    if value < 0 or (not allow_zero and value == 0):
        raise ApiError(400, "bad_amount",
                       f"{field} 必须是{'正' if not allow_zero else '非负'}整数分，收到 {value}")
    return value


def _truck_key(key: Any) -> int:
    if isinstance(key, int) or (isinstance(key, str) and str(key).isdigit()):
        return int(key)
    raise ApiError(400, "bad_truck_ref", f"车次标识必须是整数 id，收到 {key!r}")


def _get_truck(conn, key: Any) -> sqlite3.Row:
    tid = _truck_key(key)
    row = conn.execute("SELECT * FROM tr_trucks WHERE id=?", (tid,)).fetchone()
    if row is None:
        raise ApiError(404, "truck_not_found", f"车次 {key!r} 不存在")
    return row


def _ensure_troupe(conn) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM fin_accounts WHERE code=?", (TROUPE_CODE,)).fetchone()
    if row is not None:
        return row
    ts = now_iso()
    cur = conn.execute(
        "INSERT INTO fin_accounts(code,name,kind,note,created_at,updated_at) "
        "VALUES (?,?, 'troupe', ?, ?, ?)",
        (TROUPE_CODE, TROUPE_NAME, "无合格场次或未登记主办方的费用由剧团自担", ts, ts))
    return conn.execute("SELECT * FROM fin_accounts WHERE id=?", (cur.lastrowid,)).fetchone()


def _get_account_by_code(conn, code: str) -> sqlite3.Row | None:
    row = conn.execute("SELECT * FROM fin_accounts WHERE code=?", (str(code),)).fetchone()
    if row is None and code == TROUPE_CODE:
        return _ensure_troupe(conn)
    return row


def _require_account(conn, code: str) -> sqlite3.Row:
    row = _get_account_by_code(conn, code)
    if row is None:
        raise ApiError(404, "account_not_found", f"主办方结算账号 {code!r} 未登记")
    return row


def _reservation_current_account(conn, reservation_id: int) -> sqlite3.Row | None:
    """Latest registered organizer account for a reservation (None = 剧团自担)."""
    row = conn.execute(
        "SELECT account_id FROM fin_reservation_accounts WHERE reservation_id=? "
        "ORDER BY id DESC LIMIT 1", (reservation_id,)).fetchone()
    if row is None:
        return None
    return conn.execute("SELECT * FROM fin_accounts WHERE id=?",
                        (row["account_id"],)).fetchone()


def _current_freight(conn, truck_id: int) -> int | None:
    row = conn.execute(
        "SELECT amount FROM fin_freights WHERE truck_id=? ORDER BY id DESC LIMIT 1",
        (truck_id,)).fetchone()
    return None if row is None else int(row["amount"])


def split_even(total: int, keys: list[str]) -> dict[str, int]:
    """把 total 平分给 keys（已按字典序排序），依次补余分，保证和等于 total。

    空 keys 时返回空字典（调用方负责把余额归入剧团自担）。
    """
    if not keys:
        return {}
    n = len(keys)
    base = total // n
    rem = total - base * n
    out: dict[str, int] = {}
    for i, k in enumerate(keys):
        out[k] = base + (1 if i < rem else 0)
    return out


# ============================================================ allocation engine

def _next_shipment_minute(conn, costume_code: str, after_loaded_id: int) -> int | None:
    """该件在给定装车记录之后的下一次“实际发运”分钟（以实际装车事实为准）。

    取同一戏服 id 更大的最早一条 ``tr_truck_loads``（登记即实际装车，车已
    dispatched/arrived）。还没有下次发运时返回 None，后续在该馆的实领都参与。
    """
    row = conn.execute(
        """SELECT l.loaded_at FROM tr_truck_loads l
           WHERE l.costume_code=? AND l.id > ?
           ORDER BY l.id ASC LIMIT 1""",
        (costume_code, after_loaded_id)).fetchone()
    return None if row is None else int(row["loaded_at"])


def compute_allocation(conn) -> dict[str, Any]:
    """根据当前事实重算全部已录运费车次的分摊（确定性、纯读）。

    返回::

        {"trucks": {truck_id: truck_trace}, "order": [truck_id, ...]}

    其中每个 truck_trace 含实际装车、实到、每件戏服份额、每场演出再平分及
    最终按账号（含 TROUPE）的归属，合计严格等于该车当前总运费。
    """
    traces: dict[int, dict[str, Any]] = {}
    order: list[int] = []
    freight_rows = conn.execute(
        "SELECT truck_id, amount FROM fin_freights f1 "
        "WHERE id=(SELECT MAX(id) FROM fin_freights f2 WHERE f2.truck_id=f1.truck_id) "
        "ORDER BY truck_id").fetchall()
    for fr in freight_rows:
        tid = int(fr["truck_id"])
        total = int(fr["amount"])
        truck = conn.execute("SELECT * FROM tr_trucks WHERE id=?", (tid,)).fetchone()
        loads = conn.execute(
            "SELECT * FROM tr_truck_loads WHERE truck_id=? ORDER BY id", (tid,)).fetchall()
        arrived_at = int(truck["actual_arrive_at"]) if truck["actual_arrive_at"] is not None else None

        costume_codes = sorted({ld["costume_code"] for ld in loads})
        per_costume = split_even(total, costume_codes)

        by_account: dict[str, int] = {TROUPE_CODE: 0}
        referenced_accounts: set[str] = {TROUPE_CODE}
        costumes_trace: list[dict[str, Any]] = []
        for code in costume_codes:
            share = per_costume[code]
            load_row = next(ld for ld in loads if ld["costume_code"] == code)
            next_ship = _next_shipment_minute(conn, code, int(load_row["id"]))
            # 该车实到分钟 <= 实领分钟 < 下次发运分钟；在到货场馆、实际领用、
            # 承诺戏服就是这件。仅实际领用（checked_out）产生费用归属。
            sql = (
                "SELECT * FROM tr_reservations "
                "WHERE promised_costume=? AND venue_code=? AND status='checked_out' "
                "AND checked_out_at IS NOT NULL AND checked_out_at >= ? ")
            params: list[Any] = [code, truck["dest_venue"], arrived_at]
            if next_ship is not None:
                sql += "AND checked_out_at < ? "
                params.append(next_ship)
            sql += "ORDER BY code"
            shows = conn.execute(sql, params).fetchall()
            show_keys = sorted({r["code"] for r in shows})
            per_show = split_even(share, show_keys)

            shows_trace: list[dict[str, Any]] = []
            for rcode in show_keys:
                amount = per_show[rcode]
                res = next(r for r in shows if r["code"] == rcode)
                acct = _reservation_current_account(conn, int(res["id"]))
                acct_code = acct["code"] if acct is not None else TROUPE_CODE
                referenced_accounts.add(acct_code)
                by_account.setdefault(acct_code, 0)
                by_account[acct_code] += amount
                shows_trace.append({
                    "reservation_id": int(res["id"]), "reservation_code": rcode,
                    "venue_code": res["venue_code"],
                    "checked_out_at": int(res["checked_out_at"]),
                    "amount_cents": amount,
                    "account_code": acct_code,
                    "account_registered": acct is not None,
                })
            if not show_keys:
                # 无合格场次：整件份额由剧团自担。
                by_account[TROUPE_CODE] += share
            costumes_trace.append({
                "costume_code": code,
                "loaded_at": int(load_row["loaded_at"]),
                "share_cents": share,
                "next_shipment_at": next_ship,
                "window": {"arrived_at": arrived_at,
                           "next_shipment_at": next_ship,
                           "rule": "arrived_at <= checked_out_at < next_shipment_at"
                                    if next_ship is not None
                                    else "arrived_at <= checked_out_at (no next shipment yet)"},
                "shows": shows_trace,
                "unallocated_to_troupe_cents": share if not show_keys else 0,
            })

        # 空车：剧团自担全部运费。
        if not costume_codes:
            by_account[TROUPE_CODE] += total
        # 保留本车曾涉及（含更正后归零）的全部账号，使归属表稳定、可逐账号对账。
        for acct_code in referenced_accounts:
            by_account.setdefault(acct_code, 0)

        routed = sum(by_account.values())
        if routed != total:  # defensive: largest-remainder must always balance
            raise ApiError(500, "allocation_mismatch",
                           f"车次 {truck['code']} 分摊合计 {routed} != 运费 {total}")

        traces[tid] = {
            "truck_id": tid, "truck_code": truck["code"],
            "origin_venue": truck["origin_venue"], "dest_venue": truck["dest_venue"],
            "status": truck["status"],
            "actual_depart_at": truck["actual_depart_at"],
            "actual_arrive_at": truck["actual_arrive_at"],
            "freight_cents": total,
            "empty": not costume_codes,
            "actual_loads": [
                {"costume_code": ld["costume_code"], "loaded_at": int(ld["loaded_at"])}
                for ld in loads],
            "costumes": costumes_trace,
            "by_account": dict(sorted(by_account.items())),
        }
        order.append(tid)
    return {"trucks": traces, "order": order}


def _basis_for_account(alloc: dict[str, Any], account_code: str) -> list[dict[str, Any]]:
    """该账号试算所据的金额与分摊事实（canonical，用于内容指纹）。

    剧团账号的依据覆盖全部车次（其归属依赖所有事实）；主办方账号只取归属到
    本账号的车次，但每车保留完整的戏服/场次/账号路由，以便账号更正等事实
    变化能被指纹捕获。
    """
    basis: list[dict[str, Any]] = []
    for tid in alloc["order"]:
        t = alloc["trucks"][tid]
        if account_code != TROUPE_CODE and account_code not in t["by_account"]:
            continue
        basis.append({
            "truck_id": t["truck_id"], "truck_code": t["truck_code"],
            "freight_cents": t["freight_cents"],
            "actual_loads": t["actual_loads"],
            "actual_arrive_at": t["actual_arrive_at"],
            "costumes": [
                {"costume_code": c["costume_code"], "share_cents": c["share_cents"],
                 "next_shipment_at": c["next_shipment_at"],
                 "shows": [
                     {"reservation_code": s["reservation_code"],
                      "checked_out_at": s["checked_out_at"],
                      "amount_cents": s["amount_cents"],
                      "account_code": s["account_code"]}
                     for s in c["shows"]],
                 "unallocated_to_troupe_cents": c["unallocated_to_troupe_cents"]}
                for c in t["costumes"]],
            "empty": t["empty"],
            "by_account": t["by_account"],
        })
    return basis


def _fingerprint(basis: list[dict[str, Any]]) -> str:
    blob = dump(basis)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# ============================================================ accounts

def register_account(conn, payload: dict[str, Any]) -> dict[str, Any]:
    code = str(payload.get("code") or "").strip()
    if not code:
        raise ApiError(400, "bad_account", "主办方结算账号 code 必填")
    if code == TROUPE_CODE:
        raise ApiError(409, "troupe_account_reserved",
                       f"账号 {TROUPE_CODE} 为剧团自担内置账号，不能登记为主办方账号")
    name = str(payload.get("name") or code)
    note = str(payload.get("note") or "")
    ts = now_iso()
    with svc.immediate(conn):
        row = conn.execute("SELECT * FROM fin_accounts WHERE code=?", (code,)).fetchone()
        if row is not None:
            conn.execute("UPDATE fin_accounts SET name=?, note=?, updated_at=? WHERE id=?",
                         (name, note, ts, row["id"]))
            svc.event(conn, "finance_account_updated", {"code": code, "name": name})
        else:
            conn.execute(
                "INSERT INTO fin_accounts(code,name,kind,note,created_at,updated_at) "
                "VALUES (?,?, 'organizer', ?, ?, ?)", (code, name, note, ts, ts))
            svc.event(conn, "finance_account_registered", {"code": code, "name": name})
    return get_account_detail(conn, code)


def list_accounts(conn) -> dict[str, Any]:
    with svc.immediate(conn):
        _ensure_troupe(conn)
    accounts = [_account_summary(conn, r)
                for r in conn.execute("SELECT * FROM fin_accounts ORDER BY id")]
    return {"accounts": accounts}


def _billed_by_account_truck(conn) -> dict[tuple[int, int], int]:
    out: dict[tuple[int, int], int] = {}
    for r in conn.execute(
            "SELECT b.account_id, l.truck_id, l.delta_cents FROM fin_bill_lines l "
            "JOIN fin_bills b ON b.id=l.bill_id"):
        key = (int(r["account_id"]), int(r["truck_id"]))
        out[key] = out.get(key, 0) + int(r["delta_cents"])
    return out


def _funds_by_account_truck(conn) -> tuple[dict[tuple[int, int], int],
                                           dict[tuple[int, int], int]]:
    receipts: dict[tuple[int, int], int] = {}
    refunds: dict[tuple[int, int], int] = {}
    for r in conn.execute(
            "SELECT account_id, truck_id, SUM(amount_cents) s FROM fin_receipts "
            "GROUP BY account_id, truck_id"):
        receipts[(int(r["account_id"]), int(r["truck_id"]))] = int(r["s"])
    for r in conn.execute(
            "SELECT account_id, truck_id, SUM(amount_cents) s FROM fin_refunds "
            "GROUP BY account_id, truck_id"):
        refunds[(int(r["account_id"]), int(r["truck_id"]))] = int(r["s"])
    return receipts, refunds


def _account_summary(conn, row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    billed_map = _billed_by_account_truck(conn)
    receipts_map, refunds_map = _funds_by_account_truck(conn)
    billed = sum(v for (aid, _), v in billed_map.items() if aid == int(row["id"]))
    received = sum(v for (aid, _), v in receipts_map.items() if aid == int(row["id"]))
    refunded = sum(v for (aid, _), v in refunds_map.items() if aid == int(row["id"]))
    d["billed_cents"] = billed
    d["received_cents"] = received
    d["refunded_cents"] = refunded
    d["net_received_cents"] = received - refunded
    d["outstanding_cents"] = billed - (received - refunded)
    return d


def get_account_detail(conn, code: str) -> dict[str, Any]:
    row = _require_account(conn, code)
    out = _account_summary(conn, row)
    out["bills"] = [_bill_summary(conn, b) for b in conn.execute(
        "SELECT * FROM fin_bills WHERE account_id=? ORDER BY id", (row["id"],))]
    out["receipts"] = [dict(r) for r in conn.execute(
        "SELECT * FROM fin_receipts WHERE account_id=? ORDER BY id", (row["id"],))]
    out["refunds"] = [dict(r) for r in conn.execute(
        "SELECT * FROM fin_refunds WHERE account_id=? ORDER BY id", (row["id"],))]
    return out


def set_reservation_account(conn, reservation_id: int, payload: dict[str, Any]) -> dict[str, Any]:
    account_code = str(payload.get("account_code") or payload.get("account") or "").strip()
    if not account_code:
        raise ApiError(400, "bad_account", "必须提供 account_code（主办方结算账号编号）")
    reporter = str(payload.get("reporter") or "财务")
    note = str(payload.get("note") or "")
    with svc.immediate(conn):
        res = conn.execute("SELECT * FROM tr_reservations WHERE id=?",
                           (int(reservation_id),)).fetchone()
        if res is None:
            raise ApiError(404, "reservation_not_found", f"预约 {reservation_id} 不存在")
        acct = _require_account(conn, account_code)
        if acct["kind"] != "organizer":
            raise ApiError(400, "account_not_external",
                           f"{TROUPE_CODE} 是剧团自担账号，不能登记为主办方结算账号；"
                           f"不登记即表示该预约费用由剧团自担")
        ts = now_iso()
        conn.execute(
            "INSERT INTO fin_reservation_accounts(reservation_id,reservation_code,"
            "account_id,account_code,reporter,note,created_at) VALUES (?,?,?,?,?,?,?)",
            (int(reservation_id), res["code"], int(acct["id"]), account_code,
             reporter, note, ts))
        svc.event(conn, "finance_reservation_account_set",
                  {"reservation_id": int(reservation_id), "reservation_code": res["code"],
                   "account_code": account_code, "correction": note})
    return get_reservation_account(conn, reservation_id)


def get_reservation_account(conn, reservation_id: int) -> dict[str, Any]:
    res = conn.execute("SELECT * FROM tr_reservations WHERE id=?",
                       (int(reservation_id),)).fetchone()
    if res is None:
        raise ApiError(404, "reservation_not_found", f"预约 {reservation_id} 不存在")
    history = [dict(r) for r in conn.execute(
        "SELECT * FROM fin_reservation_accounts WHERE reservation_id=? ORDER BY id",
        (int(reservation_id),))]
    current = history[-1] if history else None
    return {"reservation_id": int(reservation_id), "reservation_code": res["code"],
            "account_code": current["account_code"] if current else TROUPE_CODE,
            "registered": current is not None,
            "current": current, "history": history}


# ============================================================ freight

def set_freight(conn, truck_key: Any, payload: dict[str, Any]) -> dict[str, Any]:
    amount = _int_cents(payload.get("amount_cents", payload.get("amount")),
                        "amount_cents", allow_zero=True)
    reporter = str(payload.get("reporter") or "财务")
    note = str(payload.get("note") or "")
    with svc.immediate(conn):
        truck = _get_truck(conn, truck_key)
        if truck["status"] != "arrived":
            raise ApiError(409, "truck_not_arrived",
                           f"仅已登记实到的车次能录运费；车次 {truck['code']} 当前状态 "
                           f"{truck['status']}",
                           {"truck_code": truck["code"], "status": truck["status"]})
        prev = _current_freight(conn, int(truck["id"]))
        ts = now_iso()
        cur = conn.execute(
            "INSERT INTO fin_freights(truck_id,truck_code,amount,reporter,note,created_at) "
            "VALUES (?,?,?,?,?,?)",
            (int(truck["id"]), truck["code"], amount, reporter, note, ts))
        svc.event(conn, "finance_freight_recorded" if prev is None else "finance_freight_corrected",
                  {"freight_id": cur.lastrowid, "truck_id": int(truck["id"]),
                   "truck_code": truck["code"], "amount_cents": amount,
                   "previous_cents": prev})
    return get_freight_detail(conn, int(truck["id"]))


def get_freight_detail(conn, truck_key: Any) -> dict[str, Any]:
    truck = _get_truck(conn, truck_key)
    history = [dict(r) for r in conn.execute(
        "SELECT * FROM fin_freights WHERE truck_id=? ORDER BY id", (int(truck["id"]),))]
    current = history[-1] if history else None
    return {"truck_id": int(truck["id"]), "truck_code": truck["code"],
            "status": truck["status"],
            "arrived": truck["status"] == "arrived",
            "current_amount_cents": None if current is None else int(current["amount"]),
            "history": history}


# ============================================================ trial / billing

def _last_bill(conn, account_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM fin_bills WHERE account_id=? ORDER BY id DESC LIMIT 1",
        (account_id,)).fetchone()


def trial_account(conn, account_code: str) -> dict[str, Any]:
    """按账号独立试算（只读）：逐车次目前应计、此前累计签发、差额与资金实绩。

    纯读函数，不自行开事务：在写事务内调用时参与同一事务，保证签发依据与
    落库使用的是同一快照。
    """
    account_code = str(account_code).strip()
    if account_code == TROUPE_CODE:
        acct = _ensure_troupe(conn)
    else:
        acct = _require_account(conn, account_code)
    alloc = compute_allocation(conn)
    basis = _basis_for_account(alloc, acct["code"])
    fingerprint = _fingerprint(basis)
    billed_map = _billed_by_account_truck(conn)
    receipts_map, refunds_map = _funds_by_account_truck(conn)
    last = _last_bill(conn, int(acct["id"]))

    lines: list[dict[str, Any]] = []
    total_current = 0
    total_previous = 0
    for tid in alloc["order"]:
        t = alloc["trucks"][tid]
        current = int(t["by_account"].get(acct["code"], 0))
        previous = int(billed_map.get((int(acct["id"]), tid), 0))
        total_current += current
        total_previous += previous
        receipts = int(receipts_map.get((int(acct["id"]), tid), 0))
        refunds = int(refunds_map.get((int(acct["id"]), tid), 0))
        lines.append({
            "truck_id": tid, "truck_code": t["truck_code"],
            "freight_cents": t["freight_cents"],
            "current_cents": current,
            "previous_billed_cents": previous,
            "delta_cents": current - previous,
            "received_cents": receipts,
            "refunded_cents": refunds,
            "net_received_cents": receipts - refunds,
            "outstanding_cents": previous - (receipts - refunds),
            "trace": t,
        })

    received = sum(l["received_cents"] for l in lines)
    refunded = sum(l["refunded_cents"] for l in lines)
    delta_total = total_current - total_previous
    stale = last is None or last["basis_fingerprint"] != fingerprint
    return {
        "account": _account_summary(conn, acct),
        "basis_fingerprint": fingerprint,
        "stale": stale,
        "last_bill_id": None if last is None else int(last["id"]),
        "last_bill_fingerprint": None if last is None else last["basis_fingerprint"],
        "total_current_cents": total_current,
        "total_previous_billed_cents": total_previous,
        "delta_cents": delta_total,
        "received_cents": received,
        "refunded_cents": refunded,
        "net_received_cents": received - refunded,
        "outstanding_cents": total_previous - (received - refunded),
        "lines": lines,
        "basis": basis,
    }


def issue_bill(conn, account_code: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = payload or {}
    account_code = str(account_code).strip()
    reporter = str(payload.get("reporter") or "财务")
    note = str(payload.get("note") or "")
    expected_fp = str(payload.get("basis_fingerprint") or "").strip()
    with svc.immediate(conn):
        if account_code == TROUPE_CODE:
            acct = _ensure_troupe(conn)
        else:
            acct = _require_account(conn, account_code)
        trial = trial_account(conn, acct["code"])
        fp = trial["basis_fingerprint"]
        if expected_fp and expected_fp != fp:
            raise ApiError(409, "trial_basis_changed",
                           "试算所据的金额或分摊事实已变化，请重新试算后再签发",
                           {"submitted_fingerprint": expected_fp,
                            "current_fingerprint": fp})
        last = _last_bill(conn, int(acct["id"]))
        if last is not None and last["basis_fingerprint"] == fp:
            # 相同签发重送：返回原账单，不重复入账。
            return {"ok": True, "replayed": True, "bill": _bill_detail(conn, int(last["id"]))}
        if not trial["lines"]:
            raise ApiError(422, "no_freight_to_bill",
                           "尚无已录运费的车次，没有可签发的账单；请先为实到车次录入总运费")
        ts = now_iso()
        seq = int(conn.execute("SELECT COALESCE(MAX(id),0)+1 AS s FROM fin_bills").fetchone()["s"])
        code = f"BILL-{acct['code']}-{seq:04d}"
        cur = conn.execute(
            "INSERT INTO fin_bills(code,account_id,account_code,kind,basis_fingerprint,"
            "total_current_cents,total_previous_cents,delta_cents,basis_json,reporter,"
            "note,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (code, int(acct["id"]), acct["code"], acct["kind"], fp,
             trial["total_current_cents"], trial["total_previous_billed_cents"],
             trial["delta_cents"], dump(trial), reporter, note, ts))
        bill_id = int(cur.lastrowid)
        for line in trial["lines"]:
            conn.execute(
                "INSERT INTO fin_bill_lines(bill_id,truck_id,truck_code,current_cents,"
                "previous_cents,delta_cents) VALUES (?,?,?,?,?,?)",
                (bill_id, line["truck_id"], line["truck_code"], line["current_cents"],
                 line["previous_billed_cents"], line["delta_cents"]))
        svc.event(conn, "finance_bill_issued",
                  {"bill_id": bill_id, "code": code, "account_code": acct["code"],
                   "delta_cents": trial["delta_cents"],
                   "total_current_cents": trial["total_current_cents"],
                   "fingerprint": fp})
    return {"ok": True, "replayed": False, "bill": _bill_detail(conn, bill_id)}


def _bill_summary(conn, row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d.pop("basis_json", None)
    d["lines"] = [dict(l) for l in conn.execute(
        "SELECT truck_id,truck_code,current_cents,previous_cents,delta_cents "
        "FROM fin_bill_lines WHERE bill_id=? ORDER BY truck_id", (row["id"],))]
    return d


def _bill_detail(conn, bill_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM fin_bills WHERE id=?", (bill_id,)).fetchone()
    if row is None:
        raise ApiError(404, "bill_not_found", f"账单 {bill_id} 不存在")
    d = dict(row)
    d["basis_snapshot"] = loads(d.pop("basis_json"), {})
    d["lines"] = [dict(l) for l in conn.execute(
        "SELECT * FROM fin_bill_lines WHERE bill_id=? ORDER BY truck_id", (bill_id,))]
    return d


def get_bill(conn, bill_key: Any) -> dict[str, Any]:
    if isinstance(bill_key, str) and not str(bill_key).isdigit():
        row = conn.execute("SELECT * FROM fin_bills WHERE code=?", (str(bill_key),)).fetchone()
        if row is None:
            raise ApiError(404, "bill_not_found", f"账单 {bill_key!r} 不存在")
        bill_id = int(row["id"])
    else:
        bill_id = int(bill_key)
    return _bill_detail(conn, bill_id)


def list_bills(conn, account_code: str | None = None) -> dict[str, Any]:
    if account_code:
        acct = _require_account(conn, account_code)
        rows = conn.execute("SELECT * FROM fin_bills WHERE account_id=? ORDER BY id",
                            (acct["id"],)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM fin_bills ORDER BY id").fetchall()
    return {"bills": [_bill_summary(conn, r) for r in rows]}


# ============================================================ receipts / refunds

def _account_truck_position(conn, account_id: int, truck_id: int) -> dict[str, int]:
    billed = conn.execute(
        "SELECT COALESCE(SUM(l.delta_cents),0) s FROM fin_bill_lines l "
        "JOIN fin_bills b ON b.id=l.bill_id WHERE b.account_id=? AND l.truck_id=?",
        (account_id, truck_id)).fetchone()["s"]
    received = conn.execute(
        "SELECT COALESCE(SUM(amount_cents),0) s FROM fin_receipts "
        "WHERE account_id=? AND truck_id=?", (account_id, truck_id)).fetchone()["s"]
    refunded = conn.execute(
        "SELECT COALESCE(SUM(amount_cents),0) s FROM fin_refunds "
        "WHERE account_id=? AND truck_id=?", (account_id, truck_id)).fetchone()["s"]
    billed, received, refunded = int(billed), int(received), int(refunded)
    net = received - refunded
    return {"billed_cents": billed, "received_cents": received,
            "refunded_cents": refunded, "net_received_cents": net,
            "outstanding_cents": billed - net}


def register_receipt(conn, payload: dict[str, Any]) -> dict[str, Any]:
    receipt_no = str(payload.get("receipt_no") or "").strip()
    if not receipt_no:
        raise ApiError(400, "bad_receipt_no", "财务回单号 receipt_no 必填")
    account_code = str(payload.get("account_code") or "").strip()
    amount = _int_cents(payload.get("amount_cents", payload.get("amount")),
                        "amount_cents", allow_zero=False)
    reporter = str(payload.get("reporter") or "财务")
    note = str(payload.get("note") or "")
    with svc.immediate(conn):
        acct = _require_account(conn, account_code)
        if acct["kind"] != "organizer":
            raise ApiError(400, "account_not_external",
                           f"{TROUPE_CODE} 剧团自担账号不登记对外收款")
        truck = _get_truck(conn, payload.get("truck_id", payload.get("truck")))
        tid = int(truck["id"])

        existing = conn.execute("SELECT * FROM fin_receipts WHERE receipt_no=?",
                                (receipt_no,)).fetchone()
        if existing is not None:
            same = (int(existing["account_id"]) == int(acct["id"])
                    and int(existing["truck_id"]) == tid
                    and int(existing["amount_cents"]) == amount)
            if not same:
                raise ApiError(409, "receipt_no_conflict",
                               "财务回单号已存在但内容不同；同号变更内容必须拒绝",
                               {"existing_receipt_no": receipt_no,
                                "existing": {"account_code": existing["account_code"],
                                             "truck_id": existing["truck_id"],
                                             "amount_cents": existing["amount_cents"]}})
            return {"ok": True, "replayed": True,
                    "receipt": _receipt_detail(conn, int(existing["id"]))}

        pos = _account_truck_position(conn, int(acct["id"]), tid)
        receivable = pos["outstanding_cents"]
        if receivable <= 0:
            raise ApiError(409, "nothing_receivable",
                           f"账号 {acct['code']} 车次 {truck['code']} 当前没有还应收"
                           f"（还应收={receivable} 分）；如属超收请走原路退款",
                           {"position": pos})
        if amount > receivable:
            raise ApiError(409, "receipt_exceeds_receivable",
                           f"新增收款 {amount} 分超过当时还应收 {receivable} 分",
                           {"amount_cents": amount, "receivable_cents": receivable,
                            "position": pos})
        ts = now_iso()
        cur = conn.execute(
            "INSERT INTO fin_receipts(receipt_no,account_id,account_code,truck_id,"
            "truck_code,amount_cents,reporter,note,created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (receipt_no, int(acct["id"]), acct["code"], tid, truck["code"],
             amount, reporter, note, ts))
        rid = int(cur.lastrowid)
        svc.event(conn, "finance_receipt_registered",
                  {"receipt_id": rid, "receipt_no": receipt_no,
                   "account_code": acct["code"], "truck_code": truck["code"],
                   "amount_cents": amount})
    return {"ok": True, "replayed": False, "receipt": _receipt_detail(conn, rid)}


def _receipt_detail(conn, receipt_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM fin_receipts WHERE id=?",
                       (receipt_id,)).fetchone()
    if row is None:
        raise ApiError(404, "receipt_not_found", f"收款凭据 {receipt_id} 不存在")
    d = dict(row)
    refunded = conn.execute(
        "SELECT COALESCE(SUM(amount_cents),0) s FROM fin_refunds WHERE receipt_id=?",
        (receipt_id,)).fetchone()["s"]
    d["refunded_cents"] = int(refunded)
    d["refundable_cents"] = int(row["amount_cents"]) - int(refunded)
    d["refunds"] = [dict(r) for r in conn.execute(
        "SELECT * FROM fin_refunds WHERE receipt_id=? ORDER BY id", (receipt_id,))]
    return d


def get_receipt(conn, receipt_no: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM fin_receipts WHERE receipt_no=?",
                       (str(receipt_no),)).fetchone()
    if row is None:
        raise ApiError(404, "receipt_not_found", f"财务回单号 {receipt_no!r} 不存在")
    return _receipt_detail(conn, int(row["id"]))


def register_refund(conn, payload: dict[str, Any]) -> dict[str, Any]:
    refund_no = str(payload.get("refund_no") or payload.get("receipt_no") or "").strip()
    if not refund_no:
        raise ApiError(400, "bad_refund_no", "退款财务回单号 refund_no 必填")
    origin_no = str(payload.get("origin_receipt_no") or payload.get("receipt_no") or "").strip()
    # 注意：当客户端只用 receipt_no 表示原凭据、用 refund_no 表示退款单号时，
    # 上面的默认值会让两者相等；显式以 origin_receipt_no 为准。
    if payload.get("origin_receipt_no"):
        origin_no = str(payload["origin_receipt_no"]).strip()
    if not origin_no:
        raise ApiError(400, "bad_origin_receipt", "每笔实退必须指定原收款凭据 origin_receipt_no")
    amount = _int_cents(payload.get("amount_cents", payload.get("amount")),
                        "amount_cents", allow_zero=False)
    reporter = str(payload.get("reporter") or "财务")
    note = str(payload.get("note") or "")
    with svc.immediate(conn):
        origin = conn.execute("SELECT * FROM fin_receipts WHERE receipt_no=?",
                              (origin_no,)).fetchone()
        if origin is None:
            raise ApiError(404, "receipt_not_found",
                           f"原收款凭据 {origin_no!r} 不存在，不能办理原路退款")
        account_id = int(origin["account_id"])
        tid = int(origin["truck_id"])
        acct = conn.execute("SELECT * FROM fin_accounts WHERE id=?",
                            (account_id,)).fetchone()
        truck = conn.execute("SELECT * FROM tr_trucks WHERE id=?", (tid,)).fetchone()

        existing = conn.execute("SELECT * FROM fin_refunds WHERE refund_no=?",
                                (refund_no,)).fetchone()
        if existing is not None:
            same = (int(existing["receipt_id"]) == int(origin["id"])
                    and int(existing["amount_cents"]) == amount)
            if not same:
                raise ApiError(409, "refund_no_conflict",
                               "退款回单号已存在但内容不同；同号变更内容必须拒绝",
                               {"existing_refund_no": refund_no,
                                "existing": {"origin_receipt_no": existing["receipt_no"],
                                             "amount_cents": existing["amount_cents"]}})
            return {"ok": True, "replayed": True,
                    "refund": dict(existing),
                    "receipt": _receipt_detail(conn, int(origin["id"]))}

        # 该笔当前可退额。
        already = conn.execute(
            "SELECT COALESCE(SUM(amount_cents),0) s FROM fin_refunds WHERE receipt_id=?",
            (origin["id"],)).fetchone()["s"]
        refundable = int(origin["amount_cents"]) - int(already)
        if amount > refundable:
            raise ApiError(409, "refund_exceeds_receipt_balance",
                           f"本次退款 {amount} 分超过原凭据 {origin_no} 当前可退额 "
                           f"{refundable} 分",
                           {"amount_cents": amount, "refundable_cents": refundable})

        # 还应退（超收额）：已签 - 净收。只能退超收，不能把正常收款退空。
        pos = _account_truck_position(conn, account_id, tid)
        refund_due = -pos["outstanding_cents"]
        if refund_due <= 0:
            raise ApiError(409, "no_refund_due",
                           f"账号 {acct['code']} 车次 {truck['code']} 当前没有超收待退"
                           f"（还应收={pos['outstanding_cents']} 分）",
                           {"position": pos})
        if amount > refund_due:
            raise ApiError(409, "refund_exceeds_due",
                           f"本次退款 {amount} 分超过当前应退超收额 {refund_due} 分",
                           {"amount_cents": amount, "refund_due_cents": refund_due,
                            "position": pos})

        # FIFO：优先保留最早仍未退的款 —— 若存在登记更早、仍有可退余额的凭据，
        # 则不能先退当前这笔。
        earlier = conn.execute(
            "SELECT r.id, r.receipt_no, r.amount_cents, "
            "COALESCE((SELECT SUM(rf.amount_cents) FROM fin_refunds rf "
            "          WHERE rf.receipt_id=r.id),0) AS refunded "
            "FROM fin_receipts r WHERE r.account_id=? AND r.truck_id=? AND r.id < ? "
            "ORDER BY r.id", (account_id, tid, origin["id"])).fetchall()
        blockers = [{"receipt_no": e["receipt_no"],
                     "refundable_cents": int(e["amount_cents"]) - int(e["refunded"])}
                    for e in earlier
                    if int(e["amount_cents"]) - int(e["refunded"]) > 0]
        if blockers:
            raise ApiError(409, "refund_fifo_violation",
                           "须按收款登记顺序优先保留最早仍未退的款；以下更早凭据仍有可退额，"
                           "应先退它们",
                           {"origin_receipt_no": origin_no, "earlier_open": blockers})

        ts = now_iso()
        cur = conn.execute(
            "INSERT INTO fin_refunds(refund_no,receipt_id,receipt_no,account_id,"
            "account_code,truck_id,truck_code,amount_cents,reporter,note,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (refund_no, int(origin["id"]), origin_no, account_id, acct["code"],
             tid, truck["code"], amount, reporter, note, ts))
        rf_id = int(cur.lastrowid)
        svc.event(conn, "finance_refund_registered",
                  {"refund_id": rf_id, "refund_no": refund_no,
                   "origin_receipt_no": origin_no, "account_code": acct["code"],
                   "truck_code": truck["code"], "amount_cents": amount})
    return {"ok": True, "replayed": False,
            "refund": dict(conn.execute("SELECT * FROM fin_refunds WHERE id=?",
                                        (rf_id,)).fetchone()),
            "receipt": _receipt_detail(conn, int(origin["id"]))}


def list_receipts(conn, account_code: str | None = None) -> dict[str, Any]:
    if account_code:
        acct = _require_account(conn, account_code)
        rows = conn.execute(
            "SELECT * FROM fin_receipts WHERE account_id=? ORDER BY id",
            (acct["id"],)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM fin_receipts ORDER BY id").fetchall()
    return {"receipts": [_receipt_detail(conn, int(r["id"])) for r in rows]}


def list_refunds(conn, account_code: str | None = None) -> dict[str, Any]:
    if account_code:
        acct = _require_account(conn, account_code)
        rows = conn.execute(
            "SELECT * FROM fin_refunds WHERE account_id=? ORDER BY id",
            (acct["id"],)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM fin_refunds ORDER BY id").fetchall()
    return {"refunds": [dict(r) for r in rows]}


# ============================================================ board

def finance_overview(conn) -> dict[str, Any]:
    with svc.immediate(conn):
        _ensure_troupe(conn)
    alloc = compute_allocation(conn)
    accounts = [_account_summary(conn, r)
                for r in conn.execute("SELECT * FROM fin_accounts ORDER BY id")]
    return {
        "accounts": accounts,
        "freight_trucks": [get_freight_detail(conn, tid) for tid in alloc["order"]],
        "allocation": {"order": alloc["order"],
                       "trucks": {str(k): v for k, v in alloc["trucks"].items()}},
        "counts": {
            "accounts": conn.execute("SELECT COUNT(*) c FROM fin_accounts").fetchone()["c"],
            "freight_records": conn.execute(
                "SELECT COUNT(*) c FROM fin_freights").fetchone()["c"],
            "bills": conn.execute("SELECT COUNT(*) c FROM fin_bills").fetchone()["c"],
            "receipts": conn.execute("SELECT COUNT(*) c FROM fin_receipts").fetchone()["c"],
            "refunds": conn.execute("SELECT COUNT(*) c FROM fin_refunds").fetchone()["c"],
        },
    }
