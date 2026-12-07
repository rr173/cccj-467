#!/usr/bin/env python3
"""Rule tests for the 承运运费分摊/账单/收款/原路退款 (finance billing) subsystem.

Run:
    python3 tests/test_finance.py
or:
    cd /workspace && python3 -m unittest tests.test_finance -v

These are in-process service-layer tests (real SQLite, no HTTP) covering:
  * only arrived trucks accept freight; non-negative integer cents; corrections;
  * two-stage even split with lexicographic largest-remainder; empty truck to troupe;
  * arrival-inclusive / next-shipment-exclusive half-open usage window;
  * unregistered organizer / no qualifying show -> troupe bears the cost;
  * per-account independent trial/issue, delta bills, replay, stale fingerprint;
  * receipts capped by outstanding, idempotency / same-number conflict;
  * FIFO refunds to original receipts, partial refunds, due-balance caps;
  * account correction and freight correction moving cost via delta bills;
  * cross-truck / cross-account isolation; restart persistence; concurrency.
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "costume_backend"))

import db as dbmod  # noqa: E402
import finance as fin  # noqa: E402
import service as svc  # noqa: E402
import tour as tr  # noqa: E402


def sig(seq=1):
    return {"seq": seq, "sig_a": [8, 8, 0, 0], "sig_b": [8, 8, 0, 0]}


class FinanceTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="costume_fin_test_")
        self.db_path = os.path.join(self.tmp, "finance.db")
        self.conn = dbmod.connect(self.db_path)
        dbmod.init_db(self.conn)
        for code, name in [("V1", "一号馆"), ("V2", "二号馆"), ("V3", "三号馆")]:
            tr.register_venue(self.conn, {"code": code, "name": name})

    def tearDown(self) -> None:
        self.conn.close()

    # -- builders ---------------------------------------------------------
    def costume(self, code, home="V1"):
        return tr.register_costume(self.conn, {
            "code": code, "name": code, "home_venue": home,
            "parts": [{"code": "BODY", "name": "衣身", "item_code": f"{code}-BODY"},
                      {"code": "CROWN", "name": "冠", "item_code": f"{code}-CROWN"}],
            "seams": [{"code": "S1", "part_a": "BODY", "part_b": "CROWN",
                       "closed": True, "anchors": [sig()]}]})

    def truck(self, code, origin="V1", dest="V2", depart=10, eta=20, capacity=2):
        return tr.register_truck(self.conn, {
            "code": code, "origin": origin, "dest": dest,
            "depart_at": depart, "eta_at": eta, "capacity": capacity})

    def reserve(self, code, venue, start, end, acceptable):
        return tr.create_reservation(self.conn, {
            "code": code, "venue_code": venue, "start_minute": start,
            "end_minute": end, "acceptable": list(acceptable)})

    def advance(self, minutes):
        return tr.advance_clock(self.conn, {"minutes": minutes})

    def account(self, code, name=None):
        return fin.register_account(self.conn, {"code": code, "name": name or code})

    def expect_error(self, status, code, fn, *args, **kwargs):
        try:
            fn(*args, **kwargs)
        except svc.ApiError as e:
            self.assertEqual(status, e.status, msg=str(e))
            self.assertEqual(code, e.code, msg=f"{e.code} != {code}: {e.message}")
            return e
        self.fail(f"expected ApiError {status}/{code}")

    def _now(self):
        import tour_plan as TP
        return TP.current_minute(self.conn)

    def ship_one_costume(self, tcode="T1", costume="CW1", *, freight=None,
                         reserve_code="SH1", start=30, end=35):
        """Register+drive a V1->V2 truck carrying one costume through one checkout.

        The reservation is created first so the planner puts the costume on the
        truck (loading requires an arrangement). Returns (truck_id, reservation_id).
        """
        self.costume(costume)
        t = self.truck(tcode, capacity=1)
        r = self.reserve(reserve_code, "V2", start, end, [costume])
        self.advance(t["depart_at"] - self._now())
        tr.load_truck(self.conn, t["id"], {"costumes": [costume]})
        self.advance(t["eta_at"] - t["depart_at"])
        tr.arrive_truck(self.conn, t["id"], {})
        self.advance(start - t["eta_at"])
        tr.checkout_reservation(self.conn, r["id"], {})
        if freight is not None:
            fin.set_freight(self.conn, t["id"], {"amount_cents": freight})
        return t["id"], r["id"]

    def drive_truck_with_checkouts(self, tcode="T1", costumes=("CW1",),
                                   checkouts=()):
        """Register/drive one truck V1->V2 and check out the given reservations.

        ``checkouts`` is a list of (reservation_id, at_minute). Clock is advanced
        to each checkout minute. Returns the truck row id.
        """
        t = self.truck(tcode, capacity=max(2, len(costumes)))
        tid = t["id"]
        self.advance(t["depart_at"])  # -> depart
        tr.load_truck(self.conn, tid, {"costumes": list(costumes)})
        self.advance(t["eta_at"] - t["depart_at"])  # -> eta
        tr.arrive_truck(self.conn, tid, {})
        now = t["eta_at"]
        for rid, at in sorted(checkouts, key=lambda x: x[1]):
            if at > now:
                self.advance(at - now)
                now = at
            tr.checkout_reservation(self.conn, rid, {})
        return tid


class TestSplitAndFreight(FinanceTestBase):
    def test_split_even_remainder_lexicographic(self):
        self.assertEqual(fin.split_even(10, ["a", "b", "c"]),
                         {"a": 4, "b": 3, "c": 3})
        self.assertEqual(fin.split_even(7, ["a", "b"]), {"a": 4, "b": 3})
        self.assertEqual(fin.split_even(0, ["a", "b"]), {"a": 0, "b": 0})
        self.assertEqual(fin.split_even(5, []), {})
        # total is always preserved
        for total, n in [(100, 3), (1, 7), (99, 4), (1000, 13)]:
            keys = [f"k{i:02d}" for i in range(n)]
            self.assertEqual(sum(fin.split_even(total, keys).values()), total)

    def test_only_arrived_truck_accepts_freight(self):
        self.costume("CW1")
        t = self.truck("T1")
        r = self.reserve("SH1", "V2", 30, 35, ["CW1"])
        self.expect_error(409, "truck_not_arrived",
                          fin.set_freight, self.conn, t["id"], {"amount_cents": 100})
        self.advance(10)
        tr.load_truck(self.conn, t["id"], {"costumes": ["CW1"]})
        # dispatched but not arrived yet
        self.expect_error(409, "truck_not_arrived",
                          fin.set_freight, self.conn, t["id"], {"amount_cents": 100})
        self.advance(10)
        tr.arrive_truck(self.conn, t["id"], {})
        d = fin.set_freight(self.conn, t["id"], {"amount_cents": 100})
        self.assertEqual(d["current_amount_cents"], 100)

    def test_freight_must_be_non_negative_integer(self):
        tid, _ = self.ship_one_costume(freight=None)
        self.expect_error(400, "bad_amount",
                          fin.set_freight, self.conn, tid, {"amount_cents": -1})
        for bad in ("100", 1.5, True, None):
            self.expect_error(400, "bad_amount",
                              fin.set_freight, self.conn, tid, {"amount_cents": bad})
        # zero is allowed
        d = fin.set_freight(self.conn, tid, {"amount_cents": 0})
        self.assertEqual(d["current_amount_cents"], 0)

    def test_freight_correction_keeps_history(self):
        tid, _ = self.ship_one_costume(freight=None)
        fin.set_freight(self.conn, tid, {"amount_cents": 100})
        fin.set_freight(self.conn, tid, {"amount_cents": 120})
        d = fin.get_freight_detail(self.conn, tid)
        self.assertEqual([h["amount"] for h in d["history"]], [100, 120])
        self.assertEqual(d["current_amount_cents"], 120)

    def test_empty_truck_goes_entirely_to_troupe(self):
        # An empty (dispatched with no manifest) truck needs no arrangement.
        t = self.truck("T1")
        self.advance(10); tr.load_truck(self.conn, t["id"], {"costumes": []})
        self.advance(10); tr.arrive_truck(self.conn, t["id"], {})
        fin.set_freight(self.conn, t["id"], {"amount_cents": 70})
        alloc = fin.compute_allocation(self.conn)
        self.assertEqual(alloc["trucks"][t["id"]]["by_account"], {"TROUPE": 70})


class TestAllocation(FinanceTestBase):
    def _two_costume_one_truck(self, freight):
        self.costume("CW-A"); self.costume("CW-B")
        t = self.truck("T1", capacity=2)
        ra = self.reserve("R-A1", "V2", 30, 40, ["CW-A"])
        rb = self.reserve("R-B1", "V2", 30, 40, ["CW-B"])
        self.advance(10)
        tr.load_truck(self.conn, t["id"], {"costumes": ["CW-A", "CW-B"]})
        self.advance(10); tr.arrive_truck(self.conn, t["id"], {})
        self.advance(10)
        tr.checkout_reservation(self.conn, ra["id"], {})
        tr.checkout_reservation(self.conn, rb["id"], {})
        fin.set_freight(self.conn, t["id"], {"amount_cents": freight})
        return t, ra, rb

    def test_two_stage_split_to_different_organizers(self):
        t, ra, rb = self._two_costume_one_truck(100)
        self.account("ORG-X"); self.account("ORG-Y")
        fin.set_reservation_account(self.conn, ra["id"], {"account_code": "ORG-X"})
        fin.set_reservation_account(self.conn, rb["id"], {"account_code": "ORG-Y"})
        alloc = fin.compute_allocation(self.conn)["trucks"][t["id"]]
        self.assertEqual(alloc["by_account"], {"ORG-X": 50, "ORG-Y": 50, "TROUPE": 0})

    def test_unregistered_show_goes_to_troupe(self):
        t, ra, rb = self._two_costume_one_truck(100)
        self.account("ORG-X")
        fin.set_reservation_account(self.conn, ra["id"], {"account_code": "ORG-X"})
        # rb has no organizer
        alloc = fin.compute_allocation(self.conn)["trucks"][t["id"]]
        self.assertEqual(alloc["by_account"], {"ORG-X": 50, "TROUPE": 50})

    def test_remainder_distributed_in_lexicographic_order(self):
        # one costume, three shows, odd share -> earliest lexicographic show gets +1
        self.costume("CW1")
        t = self.truck("T1", capacity=1)
        r1 = self.reserve("SH-01", "V2", 30, 33, ["CW1"])
        r2 = self.reserve("SH-02", "V2", 40, 43, ["CW1"])
        r3 = self.reserve("SH-03", "V2", 50, 53, ["CW1"])
        self.advance(10); tr.load_truck(self.conn, t["id"], {"costumes": ["CW1"]})
        self.advance(10); tr.arrive_truck(self.conn, t["id"], {})
        for rid, at in ((r1["id"], 30), (r2["id"], 40), (r3["id"], 50)):
            self.advance(max(0, at - self._now()))
            tr.checkout_reservation(self.conn, rid, {})
        fin.set_freight(self.conn, t["id"], {"amount_cents": 100})
        c = fin.compute_allocation(self.conn)["trucks"][t["id"]]["costumes"][0]
        amts = {s["reservation_code"]: s["amount_cents"] for s in c["shows"]}
        self.assertEqual(amts, {"SH-01": 34, "SH-02": 33, "SH-03": 33})

    def _now(self):
        import tour_plan as TP
        return TP.current_minute(self.conn)

    def test_arrival_minute_inclusive_next_shipment_exclusive(self):
        self.costume("CW1")
        t1 = self.truck("T1", depart=10, eta=20, capacity=1)
        r = self.reserve("SH20", "V2", 20, 25, ["CW1"])  # starts at arrival minute
        self.advance(10); tr.load_truck(self.conn, t1["id"], {"costumes": ["CW1"]})
        self.advance(10); tr.arrive_truck(self.conn, t1["id"], {})  # t20
        tr.checkout_reservation(self.conn, r["id"], {})  # checkout at arrival minute
        fin.set_freight(self.conn, t1["id"], {"amount_cents": 100})
        shows = fin.compute_allocation(self.conn)["trucks"][t1["id"]]["costumes"][0]["shows"]
        self.assertEqual([s["reservation_code"] for s in shows], ["SH20"])

        # next shipment at minute 40; a checkout at minute 40 is excluded
        t2 = self.truck("T2", origin="V2", dest="V3", depart=40, eta=50, capacity=1)
        r2 = self.reserve("SH60", "V3", 60, 65, ["CW1"])
        self.advance(20)  # -> 40
        tr.load_truck(self.conn, t2["id"], {"costumes": ["CW1"]})  # next shipment at 40
        self.advance(10); tr.arrive_truck(self.conn, t2["id"], {})
        self.advance(10)  # -> 60
        tr.checkout_reservation(self.conn, r2["id"], {})
        c1 = fin.compute_allocation(self.conn)["trucks"][t1["id"]]["costumes"][0]
        self.assertEqual(c1["next_shipment_at"], 40)
        self.assertEqual([s["reservation_code"] for s in c1["shows"]], ["SH20"])

    def test_later_checkout_before_next_shipment_changes_allocation(self):
        self.costume("CW1")
        t = self.truck("T1", capacity=1)
        r1 = self.reserve("SH1", "V2", 30, 35, ["CW1"])
        self.advance(10); tr.load_truck(self.conn, t["id"], {"costumes": ["CW1"]})
        self.advance(10); tr.arrive_truck(self.conn, t["id"], {})
        self.advance(10); tr.checkout_reservation(self.conn, r1["id"], {})
        fin.set_freight(self.conn, t["id"], {"amount_cents": 101})
        self.account("ORG")
        fin.set_reservation_account(self.conn, r1["id"], {"account_code": "ORG"})
        self.assertEqual(
            fin.compute_allocation(self.conn)["trucks"][t["id"]]["by_account"]["ORG"], 101)
        # a second show at V2 before any next shipment
        r2 = self.reserve("SH2", "V2", 50, 55, ["CW1"])
        self.advance(20)  # -> 50
        tr.checkout_reservation(self.conn, r2["id"], {})  # no organizer -> troupe
        by = fin.compute_allocation(self.conn)["trucks"][t["id"]]["by_account"]
        self.assertEqual(by, {"ORG": 51, "TROUPE": 50})


class TestBilling(FinanceTestBase):
    def _billed_setup(self, freight=100):
        self.costume("CW-A"); self.costume("CW-B")
        t = self.truck("T1", capacity=2)
        ra = self.reserve("R-A1", "V2", 30, 40, ["CW-A"])
        rb = self.reserve("R-B1", "V2", 30, 40, ["CW-B"])
        self.advance(10); tr.load_truck(self.conn, t["id"], {"costumes": ["CW-A", "CW-B"]})
        self.advance(10); tr.arrive_truck(self.conn, t["id"], {})
        self.advance(10)
        tr.checkout_reservation(self.conn, ra["id"], {})
        tr.checkout_reservation(self.conn, rb["id"], {})
        fin.set_freight(self.conn, t["id"], {"amount_cents": freight})
        self.account("ORG-X"); self.account("ORG-Y")
        fin.set_reservation_account(self.conn, ra["id"], {"account_code": "ORG-X"})
        fin.set_reservation_account(self.conn, rb["id"], {"account_code": "ORG-Y"})
        return t, ra, rb

    def test_independent_trial_and_issue_per_account(self):
        t, _, _ = self._billed_setup()
        tx = fin.trial_account(self.conn, "ORG-X")
        ty = fin.trial_account(self.conn, "ORG-Y")
        self.assertEqual(tx["total_current_cents"], 50)
        self.assertEqual(ty["total_current_cents"], 50)
        bx = fin.issue_bill(self.conn, "ORG-X", {})
        self.assertEqual(bx["bill"]["lines"][0]["current_cents"], 50)
        # issuing X does not create a bill for Y
        self.assertEqual(len(fin.list_bills(self.conn, "ORG-Y")["bills"]), 0)

    def test_issue_replay_returns_same_bill(self):
        self._billed_setup()
        b1 = fin.issue_bill(self.conn, "ORG-X", {})
        b2 = fin.issue_bill(self.conn, "ORG-X", {})
        self.assertTrue(b2["replayed"])
        self.assertEqual(b1["bill"]["id"], b2["bill"]["id"])
        self.assertEqual(len(fin.list_bills(self.conn, "ORG-X")["bills"]), 1)

    def test_stale_fingerprint_rejected(self):
        self._billed_setup()
        self.expect_error(409, "trial_basis_changed",
                          fin.issue_bill, self.conn, "ORG-X",
                          {"basis_fingerprint": "0" * 64})

    def test_delta_bill_after_freight_correction(self):
        t, _, _ = self._billed_setup(100)
        b1 = fin.issue_bill(self.conn, "ORG-X", {})
        self.assertEqual(b1["bill"]["delta_cents"], 50)
        fin.set_freight(self.conn, t["id"], {"amount_cents": 120})
        trial = fin.trial_account(self.conn, "ORG-X")
        self.assertTrue(trial["stale"])
        self.assertEqual(trial["delta_cents"], 10)  # 60 - 50
        b2 = fin.issue_bill(self.conn, "ORG-X", {})
        self.assertEqual(b2["bill"]["delta_cents"], 10)
        # old bill basis snapshot is preserved
        old = fin.get_bill(self.conn, b1["bill"]["id"])
        self.assertEqual(old["basis_snapshot"]["total_current_cents"], 50)

    def test_negative_delta_red_ink_bill(self):
        t, _, _ = self._billed_setup(100)
        fin.issue_bill(self.conn, "ORG-X", {})  # 50
        fin.set_freight(self.conn, t["id"], {"amount_cents": 20})  # -> 10
        b2 = fin.issue_bill(self.conn, "ORG-X", {})
        self.assertEqual(b2["bill"]["delta_cents"], -40)
        self.assertEqual(b2["bill"]["total_current_cents"], 10)

    def test_account_correction_moves_cost_via_delta(self):
        t, ra, rb = self._billed_setup(100)
        # ORG-X bills its 50 first
        fin.issue_bill(self.conn, "ORG-X", {})
        # move ra from ORG-X to ORG-Y
        fin.set_reservation_account(self.conn, ra["id"], {"account_code": "ORG-Y"})
        by = fin.compute_allocation(self.conn)["trucks"][t["id"]]["by_account"]
        nonzero = {k: v for k, v in by.items() if v}
        self.assertEqual(nonzero, {"ORG-Y": 100})
        self.assertEqual(by["TROUPE"], 0)
        bx = fin.issue_bill(self.conn, "ORG-X", {})
        by_bill = fin.issue_bill(self.conn, "ORG-Y", {})
        self.assertEqual(bx["bill"]["delta_cents"], -50)
        self.assertEqual(by_bill["bill"]["delta_cents"], 100)

    def test_troupe_gets_its_own_bill_and_no_external_receipts(self):
        self.costume("CW1")
        t = self.truck("T1", capacity=1)
        r = self.reserve("SH1", "V2", 30, 35, ["CW1"])
        self.advance(10); tr.load_truck(self.conn, t["id"], {"costumes": ["CW1"]})
        self.advance(10); tr.arrive_truck(self.conn, t["id"], {})
        self.advance(10); tr.checkout_reservation(self.conn, r["id"], {})
        fin.set_freight(self.conn, t["id"], {"amount_cents": 80})  # no organizer
        trial = fin.trial_account(self.conn, "TROUPE")
        self.assertEqual(trial["total_current_cents"], 80)
        b = fin.issue_bill(self.conn, "TROUPE", {})
        self.assertEqual(b["bill"]["kind"], "troupe")
        self.expect_error(400, "account_not_external",
                          fin.register_receipt, self.conn,
                          {"receipt_no": "X", "account_code": "TROUPE",
                           "truck_id": t["id"], "amount_cents": 1})

    def test_issue_with_no_freight_rejected(self):
        self.account("ORG-X")
        self.expect_error(422, "no_freight_to_bill",
                          fin.issue_bill, self.conn, "ORG-X", {})


class TestReceiptsAndRefunds(FinanceTestBase):
    def _one_account_billed(self, freight=100):
        self.costume("CW1")
        t = self.truck("T1", capacity=1)
        r = self.reserve("SH1", "V2", 30, 35, ["CW1"])
        self.advance(10); tr.load_truck(self.conn, t["id"], {"costumes": ["CW1"]})
        self.advance(10); tr.arrive_truck(self.conn, t["id"], {})
        self.advance(10); tr.checkout_reservation(self.conn, r["id"], {})
        fin.set_freight(self.conn, t["id"], {"amount_cents": freight})
        self.account("ORG")
        fin.set_reservation_account(self.conn, r["id"], {"account_code": "ORG"})
        fin.issue_bill(self.conn, "ORG", {})
        return t

    def test_receipt_capped_by_outstanding_and_partial(self):
        t = self._one_account_billed(100)
        fin.register_receipt(self.conn, {"receipt_no": "R1", "account_code": "ORG",
                                         "truck_id": t["id"], "amount_cents": 40})
        self.expect_error(409, "receipt_exceeds_receivable",
                          fin.register_receipt, self.conn,
                          {"receipt_no": "R2", "account_code": "ORG",
                           "truck_id": t["id"], "amount_cents": 61})
        fin.register_receipt(self.conn, {"receipt_no": "R2", "account_code": "ORG",
                                         "truck_id": t["id"], "amount_cents": 60})
        self.expect_error(409, "nothing_receivable",
                          fin.register_receipt, self.conn,
                          {"receipt_no": "R3", "account_code": "ORG",
                           "truck_id": t["id"], "amount_cents": 1})

    def test_receipt_idempotent_and_same_number_conflict(self):
        t = self._one_account_billed(100)
        body = {"receipt_no": "R1", "account_code": "ORG",
                "truck_id": t["id"], "amount_cents": 10}
        r1 = fin.register_receipt(self.conn, body)
        self.assertFalse(r1["replayed"])
        r2 = fin.register_receipt(self.conn, dict(body))
        self.assertTrue(r2["replayed"])
        self.expect_error(409, "receipt_no_conflict",
                          fin.register_receipt, self.conn,
                          {"receipt_no": "R1", "account_code": "ORG",
                           "truck_id": t["id"], "amount_cents": 11})

    def test_refund_requires_due_and_fifo_and_partial(self):
        t = self._one_account_billed(100)
        fin.register_receipt(self.conn, {"receipt_no": "R1", "account_code": "ORG",
                                         "truck_id": t["id"], "amount_cents": 30})
        fin.register_receipt(self.conn, {"receipt_no": "R2", "account_code": "ORG",
                                         "truck_id": t["id"], "amount_cents": 70})
        # no overpayment yet -> nothing refundable
        self.expect_error(409, "no_refund_due",
                          fin.register_refund, self.conn,
                          {"refund_no": "F0", "origin_receipt_no": "R1", "amount_cents": 1})
        # reduce freight to 20 -> billed 20, paid 100 -> due 80
        fin.set_freight(self.conn, t["id"], {"amount_cents": 20})
        fin.issue_bill(self.conn, "ORG", {})
        # FIFO: cannot touch R2 while R1 has open balance
        e = self.expect_error(409, "refund_fifo_violation",
                              fin.register_refund, self.conn,
                              {"refund_no": "FBAD", "origin_receipt_no": "R2", "amount_cents": 10})
        self.assertEqual(e.details["earlier_open"][0]["receipt_no"], "R1")
        # partial refund on R1
        fin.register_refund(self.conn, {"refund_no": "F1", "origin_receipt_no": "R1",
                                        "amount_cents": 20})
        d = fin.get_receipt(self.conn, "R1")
        self.assertEqual(d["refundable_cents"], 10)
        # cannot exceed per-receipt refundable
        self.expect_error(409, "refund_exceeds_receipt_balance",
                          fin.register_refund, self.conn,
                          {"refund_no": "F2", "origin_receipt_no": "R1", "amount_cents": 11})
        fin.register_refund(self.conn, {"refund_no": "F2", "origin_receipt_no": "R1",
                                        "amount_cents": 10})  # R1 fully refunded (30)
        # now R2 is earliest open; refund remaining due 50
        fin.register_refund(self.conn, {"refund_no": "F3", "origin_receipt_no": "R2",
                                        "amount_cents": 50})
        pos = fin._account_truck_position(
            self.conn, self.conn.execute(
                "SELECT id FROM fin_accounts WHERE code='ORG'").fetchone()["id"], t["id"])
        self.assertEqual(pos["outstanding_cents"], 0)
        self.assertEqual(pos["refunded_cents"], 80)
        # no due left
        self.expect_error(409, "no_refund_due",
                          fin.register_refund, self.conn,
                          {"refund_no": "F4", "origin_receipt_no": "R2", "amount_cents": 1})

    def test_refund_idempotent_and_number_conflict(self):
        t = self._one_account_billed(100)
        fin.register_receipt(self.conn, {"receipt_no": "R1", "account_code": "ORG",
                                         "truck_id": t["id"], "amount_cents": 100})
        fin.set_freight(self.conn, t["id"], {"amount_cents": 50})
        fin.issue_bill(self.conn, "ORG", {})
        body = {"refund_no": "F1", "origin_receipt_no": "R1", "amount_cents": 50}
        r1 = fin.register_refund(self.conn, body)
        self.assertFalse(r1["replayed"])
        r2 = fin.register_refund(self.conn, dict(body))
        self.assertTrue(r2["replayed"])
        self.expect_error(409, "refund_no_conflict",
                          fin.register_refund, self.conn,
                          {"refund_no": "F1", "origin_receipt_no": "R1", "amount_cents": 49})

    def test_cross_truck_isolation(self):
        # two trucks, one account; receipts/refunds cannot be applied across trucks
        self.costume("CW1")
        t1 = self.truck("T1", capacity=1)
        r1 = self.reserve("S1", "V2", 30, 35, ["CW1"])
        self.advance(10); tr.load_truck(self.conn, t1["id"], {"costumes": ["CW1"]})
        self.advance(10); tr.arrive_truck(self.conn, t1["id"], {})
        self.advance(10); tr.checkout_reservation(self.conn, r1["id"], {})
        fin.set_freight(self.conn, t1["id"], {"amount_cents": 100})
        self.account("ORG")
        fin.set_reservation_account(self.conn, r1["id"], {"account_code": "ORG"})
        fin.issue_bill(self.conn, "ORG", {})
        # an un-billed second truck: nothing receivable there.
        # Register a reservation first so the planner arranges CW1 onto T2.
        t2 = self.truck("T2", origin="V2", dest="V3", depart=200, eta=210, capacity=1)
        r2 = self.reserve("S2", "V3", 220, 230, ["CW1"])
        self.advance(200 - self._now())
        tr.load_truck(self.conn, t2["id"], {"costumes": ["CW1"]})
        self.advance(10); tr.arrive_truck(self.conn, t2["id"], {})
        self.expect_error(409, "nothing_receivable",
                          fin.register_receipt, self.conn,
                          {"receipt_no": "RX", "account_code": "ORG",
                           "truck_id": t2["id"], "amount_cents": 1})
        # and a receipt on T1 cannot be refunded against T2 (refund inherits receipt's truck)
        fin.register_receipt(self.conn, {"receipt_no": "R1", "account_code": "ORG",
                                         "truck_id": t1["id"], "amount_cents": 100})
        fin.set_freight(self.conn, t1["id"], {"amount_cents": 80})
        fin.issue_bill(self.conn, "ORG", {})
        rf = fin.register_refund(self.conn, {"refund_no": "F1", "origin_receipt_no": "R1",
                                             "amount_cents": 20})
        self.assertEqual(rf["refund"]["truck_id"], t1["id"])

    def _now(self):
        import tour_plan as TP
        return TP.current_minute(self.conn)


class TestPersistenceAndConcurrency(FinanceTestBase):
    def test_restart_preserves_ledger(self):
        self.costume("CW1")
        t = self.truck("T1", capacity=1)
        r = self.reserve("SH1", "V2", 30, 35, ["CW1"])
        self.advance(10); tr.load_truck(self.conn, t["id"], {"costumes": ["CW1"]})
        self.advance(10); tr.arrive_truck(self.conn, t["id"], {})
        self.advance(10); tr.checkout_reservation(self.conn, r["id"], {})
        fin.set_freight(self.conn, t["id"], {"amount_cents": 100})
        self.account("ORG")
        fin.set_reservation_account(self.conn, r["id"], {"account_code": "ORG"})
        bill = fin.issue_bill(self.conn, "ORG", {})
        fin.register_receipt(self.conn, {"receipt_no": "R1", "account_code": "ORG",
                                         "truck_id": t["id"], "amount_cents": 60})
        self.conn.close()
        # reopen the same database file (simulated restart)
        self.conn = dbmod.connect(self.db_path)
        dbmod.init_db(self.conn)
        d = fin.get_bill(self.conn, bill["bill"]["id"])
        self.assertEqual(d["total_current_cents"], 100)
        rc = fin.get_receipt(self.conn, "R1")
        self.assertEqual(rc["amount_cents"], 60)
        self.assertEqual(fin.trial_account(self.conn, "ORG")["outstanding_cents"], 40)

    def test_concurrent_receipts_serialize_to_outstanding_cap(self):
        self.costume("CW1")
        t = self.truck("T1", capacity=1)
        r = self.reserve("SH1", "V2", 30, 35, ["CW1"])
        self.advance(10); tr.load_truck(self.conn, t["id"], {"costumes": ["CW1"]})
        self.advance(10); tr.arrive_truck(self.conn, t["id"], {})
        self.advance(10); tr.checkout_reservation(self.conn, r["id"], {})
        fin.set_freight(self.conn, t["id"], {"amount_cents": 100})
        self.account("ORG")
        fin.set_reservation_account(self.conn, r["id"], {"account_code": "ORG"})
        fin.issue_bill(self.conn, "ORG", {})  # outstanding = 100

        outcomes = []

        def pay(no):
            c = dbmod.connect(self.db_path)
            try:
                fin.register_receipt(c, {"receipt_no": no, "account_code": "ORG",
                                         "truck_id": t["id"], "amount_cents": 30})
                outcomes.append(("ok", no))
            except svc.ApiError as e:
                outcomes.append((e.code, no))
            finally:
                c.close()

        threads = [threading.Thread(target=pay, args=(f"RC-{i}",)) for i in range(6)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        ok = [o for o in outcomes if o[0] == "ok"]
        blocked = [o for o in outcomes if o[0] != "ok"]
        # 100 / 30 -> three fit (90), the rest are rejected
        self.assertEqual(len(ok), 3)
        self.assertTrue(all(o[0] in ("receipt_exceeds_receivable", "nothing_receivable")
                            for o in blocked))
        total = self.conn.execute(
            "SELECT COALESCE(SUM(amount_cents),0) s FROM fin_receipts").fetchone()["s"]
        self.assertEqual(total, 90)

    def test_concurrent_issue_single_bill(self):
        self.costume("CW1")
        t = self.truck("T1", capacity=1)
        r = self.reserve("SH1", "V2", 30, 35, ["CW1"])
        self.advance(10); tr.load_truck(self.conn, t["id"], {"costumes": ["CW1"]})
        self.advance(10); tr.arrive_truck(self.conn, t["id"], {})
        self.advance(10); tr.checkout_reservation(self.conn, r["id"], {})
        fin.set_freight(self.conn, t["id"], {"amount_cents": 100})
        self.account("ORG")
        fin.set_reservation_account(self.conn, r["id"], {"account_code": "ORG"})
        ids = []

        def issue():
            c = dbmod.connect(self.db_path)
            try:
                b = fin.issue_bill(c, "ORG", {})
                ids.append(b["bill"]["id"])
            finally:
                c.close()

        threads = [threading.Thread(target=issue) for _ in range(5)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        self.assertEqual(set(ids), {ids[0]})
        self.assertEqual(len(ids), 5)  # one real bill, four replays


if __name__ == "__main__":
    unittest.main(verbosity=2)
