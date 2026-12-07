"""Stdlib-only HTTP backend for the costume cutting planner.

Run:
    python -m costume_backend.server --db /tmp/demo.db --host 127.0.0.1 --port 8791
or:
    python server.py --db ...

The server prints ``READY <port>`` once listening (used by the example driver).
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from db import connect, init_db  # noqa: E402
import service as svc  # noqa: E402
import rework as rw  # noqa: E402
import tour as tour  # noqa: E402
import finance as fin  # noqa: E402

DB_PATH: str | None = None
DB_LOCK = threading.Lock()  # serialises connection creation only; writes use SQLite tx


def new_conn():
    conn = connect(DB_PATH)
    init_db(conn)
    return conn


class Handler(BaseHTTPRequestHandler):
    server_version = "CostumeCut/1.0"

    # ---- plumbing -------------------------------------------------------
    def log_message(self, fmt, *args):  # quieter logs
        if os.environ.get("COSTUME_HTTP_LOG"):
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send_json(self, status: int, body: dict | list) -> None:
        data = json.dumps(body, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length <= 0:
            return {}
        if length > 5 * 1024 * 1024:
            raise svc.ApiError(413, "payload_too_large", "请求体超过 5MB")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            raise svc.ApiError(400, "bad_json", f"JSON 解析失败: {e}")
        if not isinstance(data, dict):
            raise svc.ApiError(400, "bad_json", "请求体必须是 JSON 对象")
        return data

    def _conn(self):
        return new_conn()

    # ---- dispatch -------------------------------------------------------
    def do_GET(self):  # noqa: N802
        self._dispatch("GET")

    def do_POST(self):  # noqa: N802
        self._dispatch("POST")

    def do_PUT(self):  # noqa: N802
        self._dispatch("PUT")

    def _dispatch(self, method: str) -> None:
        parsed = urlparse(self.path)
        parts = [p for p in parsed.path.split("/") if p != ""]
        # parts[0] == "api"
        body = None
        conn = None
        try:
            if method in ("POST", "PUT"):
                body = self._read_json()
            conn = self._conn()
            result, status = self.route(method, parts, body or {}, conn)
            if status is None:
                status = 200
            self._send_json(status, result if result is not None else {"ok": True})
        except svc.ApiError as e:
            self._send_json(e.status, {"error": e.code, "message": e.message,
                                       "details": e.details})
        except Exception as e:  # pragma: no cover - safety net
            traceback.print_exc()
            self._send_json(500, {"error": "internal", "message": str(e)})
        finally:
            if conn is not None:
                conn.close()

    # ---- routes ---------------------------------------------------------
    def route(self, method: str, p: list[str], body: dict, conn):
        # /api/health
        if p == ["api", "health"] and method == "GET":
            return {"ok": True, "service": "costume-cutting-backend", "db": DB_PATH,
                    "stats": svc.db_stats(conn)}, 200

        # /api/stats
        if p == ["api", "stats"] and method == "GET":
            stats = svc.db_stats(conn)
            stats.update(svc.finance_stats(conn))
            return stats, 200

        # /api/events
        if p == ["api", "events"] and method == "GET":
            return {"events": svc.list_events(conn, int(self._query().get("limit", 100)))}, 200

        # rolls
        if p == ["api", "rolls"]:
            if method == "GET":
                return {"rolls": svc.list_rolls(conn)}, 200
            if method == "POST":
                return svc.register_roll(conn, body), 201
        if len(p) == 3 and p[0] == "api" and p[1] == "rolls":
            rid = int(p[2])
            if method == "GET":
                return svc.get_roll_detail(conn, rid), 200
        if len(p) == 4 and p[0] == "api" and p[1] == "rolls":
            rid = int(p[2]); action = p[3]
            if action == "grid" and method == "GET":
                return svc.roll_grid(conn, rid), 200
            if action == "defects" and method == "POST":
                return svc.report_defect(conn, rid, body), 201
            if action == "short-cuts" and method == "POST":
                return svc.record_short_cut(conn, rid, body), 201
            if action == "return" and method == "POST":
                return svc.return_roll(conn, rid, body), 200

        # pieces
        if p == ["api", "pieces"]:
            if method == "GET":
                return {"pieces": svc.list_pieces(conn)}, 200
            if method == "POST":
                return svc.register_piece(conn, body), 201
        if len(p) == 3 and p[0] == "api" and p[1] == "pieces" and method == "GET":
            return svc.get_piece(conn, int(p[2])), 200

        # orders
        if p == ["api", "orders"]:
            if method == "GET":
                return {"orders": svc.list_orders(conn)}, 200
            if method == "POST":
                order = svc.create_order(conn, body)
                if body.get("auto_plan"):
                    try:
                        planned = svc.plan_order(conn, order["order"]["id"])
                        order = svc.get_order_detail(conn, order["order"]["id"])
                        order["planning"] = planned
                    except svc.ApiError as e:
                        # Order exists but is short of fabric; surface 422 with detail.
                        return e.details, e.status
                return order, 201
        if len(p) == 3 and p[0] == "api" and p[1] == "orders" and method == "GET":
            return svc.get_order_detail(conn, int(p[2])), 200
        if len(p) == 4 and p[0] == "api" and p[1] == "orders":
            oid = int(p[2]); action = p[3]
            if action == "plan" and method == "POST":
                return svc.plan_order(conn, oid), 200
            if action == "placements" and method == "POST":
                return svc.assign_placements(conn, oid, body.get("assignments", [])), 201

        # items confirmation
        if len(p) == 4 and p[0] == "api" and p[1] == "items" and p[3] == "confirm" and method == "POST":
            return svc.confirm_item(conn, int(p[2]), str(body.get("cutter", ""))), 200

        # placement judgement
        if len(p) == 4 and p[0] == "api" and p[1] == "placements" and p[3] == "judge" and method == "POST":
            return svc.judge_placement(conn, int(p[2]), str(body.get("verdict", "")),
                                       str(body.get("note", ""))), 200

        # ============================================================
        # 换片返工 (sewn-costume rework)
        # ============================================================
        # 已裁实物台账
        if p == ["api", "rework", "cut-pieces"]:
            if method == "GET":
                return {"cut_pieces": rw.list_cut_pieces(conn)}, 200
            if method == "POST":
                return rw.register_cut_piece(conn, body), 201
        if p == ["api", "rework", "cut-pieces", "import-placement"] and method == "POST":
            return rw.import_cut_piece_from_placement(conn, body), 201
        if len(p) == 4 and p[0] == "api" and p[1] == "rework" and p[2] == "cut-pieces":
            code = p[3]
            if method == "GET":
                return rw.get_cut_piece(conn, code, with_logs=True), 200
        if len(p) == 5 and p[0] == "api" and p[1] == "rework" and p[2] == "cut-pieces":
            code, action = p[3], p[4]
            if action == "defects" and method == "POST":
                return rw.report_cut_piece_defect(conn, code, body), 201
            if action == "judge" and method == "POST":
                return rw.judge_cut_piece(
                    conn, code, str(body.get("verdict", "")),
                    str(body.get("note", "")), str(body.get("reporter", "裁剪端"))), 200

        # 已缝好戏服登记 / 查询
        if p == ["api", "rework", "costumes"]:
            if method == "GET":
                return {"costumes": rw.list_costumes(conn)}, 200
            if method == "POST":
                return rw.register_costume(conn, body), 201
        if len(p) == 4 and p[0] == "api" and p[1] == "rework" and p[2] == "costumes" and method == "GET":
            return rw.get_costume_detail(conn, p[3]), 200

        # 返工单
        if p == ["api", "rework", "orders"]:
            if method == "GET":
                return {"orders": rw.list_orders(conn)}, 200
            if method == "POST":
                if body.get("round_id") is not None:
                    return rw.reissue_order(conn, int(body["round_id"]), body), 201
                return rw.create_rework_order(conn, body), 201
        if len(p) == 4 and p[0] == "api" and p[1] == "rework" and p[2] == "orders" and method == "GET":
            return rw.get_order_detail(conn, int(p[3])), 200
        # 逐步回报：/api/rework/orders/{id}/actions/{seq}/complete 或 .../steps/...
        if (len(p) == 7 and p[0] == "api" and p[1] == "rework" and p[2] == "orders"
                and p[4] in ("actions", "steps") and p[6] == "complete" and method == "POST"):
            return rw.complete_rework_action(conn, int(p[3]), int(p[5]), body), 200

        # 返工轮次 / 换单
        if len(p) == 4 and p[0] == "api" and p[1] == "rework" and p[2] == "rounds" and method == "GET":
            return rw.get_round_detail(conn, int(p[3])), 200
        if (len(p) == 5 and p[0] == "api" and p[1] == "rework" and p[2] == "rounds"
                and p[4] == "reissue" and method == "POST"):
            return rw.reissue_order(conn, int(p[3]), body), 201

        # ============================================================
        # 巡演演出用服预约 (tour costume reservation / transport)
        # ============================================================
        # 业务时钟 / 总览
        if p == ["api", "tour", "clock"] and method == "GET":
            return tour.get_clock(conn), 200
        if p == ["api", "tour", "clock", "advance"] and method == "POST":
            return tour.advance_clock(conn, body), 200
        if p == ["api", "tour", "overview"] and method == "GET":
            return tour.overview(conn), 200

        # 场馆
        if p == ["api", "tour", "venues"]:
            if method == "GET":
                return {"venues": tour.list_venues(conn)}, 200
            if method == "POST":
                return tour.register_venue(conn, body), 201
        if len(p) == 4 and p[0] == "api" and p[1] == "tour" and p[2] == "venues" \
                and method == "GET":
            return tour.get_venue_detail(conn, p[3]), 200

        # 戏服登记 / 查询 / 质量与装配变化
        if p == ["api", "tour", "costumes"]:
            if method == "GET":
                return {"costumes": tour.list_costumes(conn)}, 200
            if method == "POST":
                return tour.register_costume(conn, body), 201
        if len(p) == 4 and p[0] == "api" and p[1] == "tour" and p[2] == "costumes" \
                and method == "GET":
            return tour.get_costume_detail(conn, p[3]), 200
        if len(p) == 5 and p[0] == "api" and p[1] == "tour" and p[2] == "items" \
                and p[4] == "judge" and method == "POST":
            return tour.judge_item(conn, p[3], body), 200
        if (len(p) == 7 and p[0] == "api" and p[1] == "tour" and p[2] == "costumes"
                and p[4] == "seams" and p[6] == "state" and method == "POST"):
            return tour.set_seam_state(conn, p[3], p[5], body), 200

        # 车次
        if p == ["api", "tour", "trucks"]:
            if method == "GET":
                return {"trucks": tour.list_trucks(conn)}, 200
            if method == "POST":
                return tour.register_truck(conn, body), 201
        if len(p) == 4 and p[0] == "api" and p[1] == "tour" and p[2] == "trucks" \
                and method == "GET":
            return tour.get_truck_detail(conn, p[3]), 200
        if len(p) == 5 and p[0] == "api" and p[1] == "tour" and p[2] == "trucks":
            tid = int(p[3])
            if p[4] == "reschedule" and method == "POST":
                return tour.reschedule_truck(conn, tid, body), 200
            if p[4] == "load" and method == "POST":
                return tour.load_truck(conn, tid, body), 200
            if p[4] == "arrive" and method == "POST":
                return tour.arrive_truck(conn, tid, body), 200

        # 预约
        if p == ["api", "tour", "reservations"]:
            if method == "GET":
                return {"reservations": tour.list_reservations(conn)}, 200
            if method == "POST":
                return tour.create_reservation(conn, body), 201
        if len(p) == 4 and p[0] == "api" and p[1] == "tour" and p[2] == "reservations" \
                and method == "GET":
            return tour.get_reservation_detail(conn, int(p[3])), 200
        if len(p) == 5 and p[0] == "api" and p[1] == "tour" and p[2] == "reservations":
            rid = int(p[3])
            if p[4] == "cancel" and method == "POST":
                return tour.cancel_reservation(conn, rid, body), 200
            if p[4] == "checkout" and method == "POST":
                return tour.checkout_reservation(conn, rid, body), 200
            if p[4] == "replan" and method == "POST":
                return tour.replan_reservation(conn, rid), 200

        # ============================================================
        # 承运运费分摊 / 账单签发 / 收款与原路退款 (finance / billing)
        # ============================================================
        if p == ["api", "finance", "overview"] and method == "GET":
            return fin.finance_overview(conn), 200

        # 主办方结算账号
        if p == ["api", "finance", "accounts"]:
            if method == "GET":
                return fin.list_accounts(conn), 200
            if method == "POST":
                return fin.register_account(conn, body), 201
        if len(p) == 4 and p[0] == "api" and p[1] == "finance" and p[2] == "accounts" \
                and method == "GET":
            return fin.get_account_detail(conn, p[3]), 200

        # 预约的主办方结算账号登记/更正
        if (len(p) == 5 and p[0] == "api" and p[1] == "tour" and p[2] == "reservations"
                and p[4] == "settlement-account"):
            rid = int(p[3])
            if method == "GET":
                return fin.get_reservation_account(conn, rid), 200
            if method in ("POST", "PUT"):
                return fin.set_reservation_account(conn, rid, body), 200

        # 车次总运费录入/更正 + 查询
        if (len(p) == 5 and p[0] == "api" and p[1] == "tour" and p[2] == "trucks"
                and p[4] == "freight"):
            tid = int(p[3])
            if method == "GET":
                return fin.get_freight_detail(conn, tid), 200
            if method in ("POST", "PUT"):
                return fin.set_freight(conn, tid, body), 200

        # 试算 / 签发 / 账单
        if p == ["api", "finance", "bills"] and method == "GET":
            return fin.list_bills(conn, self._query().get("account_code")), 200
        if (len(p) == 6 and p[0] == "api" and p[1] == "finance" and p[2] == "accounts"
                and p[4] == "bills" and p[5] == "trial" and method == "GET"):
            return fin.trial_account(conn, p[3]), 200
        if (len(p) == 6 and p[0] == "api" and p[1] == "finance" and p[2] == "accounts"
                and p[4] == "bills" and p[5] == "issue" and method == "POST"):
            return fin.issue_bill(conn, p[3], body), 201
        if len(p) == 4 and p[0] == "api" and p[1] == "finance" and p[2] == "bills" \
                and method == "GET":
            return fin.get_bill(conn, p[3]), 200

        # 收款 / 退款
        if p == ["api", "finance", "receipts"]:
            if method == "GET":
                return fin.list_receipts(conn, self._query().get("account_code")), 200
            if method == "POST":
                return fin.register_receipt(conn, body), 201
        if (len(p) == 4 and p[0] == "api" and p[1] == "finance" and p[2] == "receipts"
                and method == "GET"):
            return fin.get_receipt(conn, p[3]), 200
        if p == ["api", "finance", "refunds"]:
            if method == "GET":
                return fin.list_refunds(conn, self._query().get("account_code")), 200
            if method == "POST":
                return fin.register_refund(conn, body), 201

        raise svc.ApiError(404, "not_found", f"无此路由: {method} {self.path}")

    def _query(self) -> dict[str, str]:
        from urllib.parse import parse_qs
        q = parse_qs(urlparse(self.path).query)
        return {k: v[0] for k, v in q.items()}


def serve(db_path: str, host: str, port: int) -> None:
    global DB_PATH
    DB_PATH = db_path
    conn = new_conn()
    init_db(conn)
    conn.close()
    httpd = ThreadingHTTPServer((host, port), Handler)
    actual = httpd.server_address[1]
    print(f"READY {actual}", flush=True)
    print(f"costume-cutting backend on http://{host}:{actual}  db={db_path}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


def main() -> None:
    ap = argparse.ArgumentParser(description="Costume fabric cutting HTTP backend")
    ap.add_argument("--db", default=None, help="SQLite path (env COSTUME_DB)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8791)
    args = ap.parse_args()
    db_path = args.db or os.environ.get("COSTUME_DB") or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "costume.db")
    serve(db_path, args.host, args.port)


if __name__ == "__main__":
    main()
