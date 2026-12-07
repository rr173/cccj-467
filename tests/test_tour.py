#!/usr/bin/env python3
"""Rule tests for the 巡演演出用服预约 (tour reservation/transport) subsystem.

Run:
    python3 tests/test_tour.py
or:
    cd /workspace && python3 -m unittest tests.test_tour -v

Covers:
  * costume registration qualification (parts/quality, closed seams, pattern);
  * two shows sharing one transfer chain / one capacity unit with half-open
    interval boundaries (arrival == start, show end == loading departure);
  * strict checkout minute, missed marking, late upstream cascade where the
    downstream stop refuses to check out on the stale old plan, then recovery
    via actual arrival + replacement truck + later reservation;
  * lexicographic acceptance-order priority and capacity preservation when a
    new reservation cannot be placed without breaking an earlier one;
  * cancellation of a mid show keeps/replaces the shared downstream segment;
  * quality change keeps the promised costume but blocks checkout until restored;
    checked-out/transported facts are never erased;
  * load window / arrangement membership / one-shot dispatch / arrival-eta rules;
  * restart persistence; concurrent reservation creation (exactly one wins the
    scarce truck) and concurrent load (one manifest row, one dispatch).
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
import tour as tr  # noqa: E402
import service as svc  # noqa: E402


def sig(seq=1, a=(8, 8, 0, 0), b=None):
    return {"seq": seq, "sig_a": list(a), "sig_b": list(b or a)}


class TourTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="costume_tour_test_")
        self.db_path = os.path.join(self.tmp, "tour.db")
        self.conn = dbmod.connect(self.db_path)
        dbmod.init_db(self.conn)
        for code, name in [("V1", "一号馆"), ("V2", "二号馆"), ("V3", "三号馆")]:
            tr.register_venue(self.conn, {"code": code, "name": name})

    def tearDown(self) -> None:
        self.conn.close()

    # -- builders ---------------------------------------------------------
    def costume(self, code="CW1", home="V1", *, qualified=True, mismatch=False,
                damaged_item=None, open_seam=None):
        parts = [{"code": "BODY", "name": "衣身", "item_code": f"{code}-BODY"},
                 {"code": "CROWN", "name": "冠", "item_code": f"{code}-CROWN"}]
        if damaged_item:
            for p in parts:
                if p["item_code"] == damaged_item:
                    p["quality"] = "damaged"
        seam_anchors = [sig(1, a=(8, 8, 0, 0),
                            b=(8, 8, 1, 0) if mismatch else (8, 8, 0, 0))]
        seams = [{"code": "S1", "name": "主缝", "part_a": "BODY", "part_b": "CROWN",
                  "closed": open_seam is None or open_seam != "S1",
                  "anchors": seam_anchors}]
        body = {"code": code, "name": code, "home_venue": home,
                "parts": parts, "seams": seams}
        detail = tr.register_costume(self.conn, body)
        self.assertEqual(qualified, detail["qualified"],
                         msg=f"costume {code} qualification: {detail['qualification_reasons']}")
        return detail

    def truck(self, code, origin, dest, depart, eta, capacity=1):
        return tr.register_truck(self.conn, {
            "code": code, "origin": origin, "dest": dest,
            "depart_at": depart, "eta_at": eta, "capacity": capacity})

    def reserve(self, code, venue, start, end, acceptable=("CW1",)):
        return tr.create_reservation(self.conn, {
            "code": code, "venue_code": venue, "start_minute": start,
            "end_minute": end, "acceptable": list(acceptable)})

    def advance(self, minutes):
        return tr.advance_clock(self.conn, {"minutes": minutes})

    def expect_api_error(self, status, code, fn, *args, **kwargs):
        try:
            fn(*args, **kwargs)
        except svc.ApiError as e:
            self.assertEqual(status, e.status, msg=str(e))
            self.assertEqual(code, e.code, msg=f"{e.code} != {code}: {e.message}")
            return e
        self.fail(f"expected ApiError {status}/{code}")

    def detail(self, rid):
        return tr.get_reservation_detail(self.conn, rid)


class TestRegistration(TourTestBase):
    def test_good_costume_qualified_and_detail(self):
        d = self.costume()
        self.assertTrue(d["qualified"])
        self.assertEqual(d["current_location"]["venue"], "V1")
        self.assertEqual(len(d["parts"]), 2)
        self.assertTrue(d["seams"][0]["pattern_ok"])

    def test_pattern_mismatch_blocks_arrangement(self):
        d = self.costume("CW-BAD", mismatch=True, qualified=False)
        codes = {r["code"] for r in d["qualification_reasons"]}
        self.assertIn("pattern_not_matched", codes)
        self.expect_api_error(422, "no_tour_arrangement",
                              self.reserve, "RB", "V2", 200, 260, ["CW-BAD"])

    def test_damaged_part_and_open_seam_unqualified(self):
        self.costume("CW-DMG", damaged_item="CW-DMG-BODY", qualified=False)
        self.expect_api_error(422, "no_tour_arrangement",
                              self.reserve, "RD", "V2", 200, 260, ["CW-DMG"])
        self.costume("CW-OPEN", open_seam="S1", qualified=False)
        self.expect_api_error(422, "no_tour_arrangement",
                              self.reserve, "RO", "V2", 200, 260, ["CW-OPEN"])

    def test_duplicate_item_and_unknown_venue_rejected(self):
        self.costume("CW-A")
        # Same physical item number on another costume -> unique index / 409.
        body = {"code": "CW-B", "home_venue": "V1",
                "parts": [{"code": "BODY", "item_code": "CW-A-BODY"}],
                "seams": []}
        self.expect_api_error(409, "costume_assembly_conflict",
                              tr.register_costume, self.conn, body)
        self.expect_api_error(404, "venue_not_found",
                              tr.register_costume, self.conn,
                              {"code": "CW-C", "home_venue": "VX",
                               "parts": [{"code": "P", "item_code": "C-P"}], "seams": []})

    def test_duplicate_venue_truck_code(self):
        tr.register_venue(self.conn, {"code": "V9"})
        self.expect_api_error(409, "venue_exists", tr.register_venue, self.conn,
                              {"code": "V9"})
        self.costume()
        self.truck("T", "V1", "V2", 10, 20)
        self.expect_api_error(409, "truck_exists", self.truck, "T", "V1", "V2", 30, 40)
        self.expect_api_error(400, "truck_same_venue", self.truck, "TS", "V1", "V1", 10, 20)


class TestSharedChainAndBoundaries(TourTestBase):
    def _build_chain(self):
        self.costume()
        t1 = self.truck("T1", "V1", "V2", 100, 180, capacity=1)
        t2 = self.truck("T2", "V2", "V3", 260, 300, capacity=1)
        r1 = self.reserve("R1-V2", "V2", 200, 260)
        r2 = self.reserve("R2-V3", "V3", 300, 360)
        return t1, t2, r1, r2

    def test_two_shows_share_transport_one_capacity_unit(self):
        t1, t2, r1, r2 = self._build_chain()
        self.assertEqual(r1["promised_costume"], "CW1")
        self.assertEqual([l["code"] for l in r1["itinerary"]], ["T1"])
        # The later show's continuous route reuses T1 then connects T2 at 260
        # exactly when the first show's half-open interval ends.
        self.assertEqual([l["code"] for l in r2["itinerary"]], ["T1", "T2"])
        p1 = tr.get_truck_detail(self.conn, t1["id"])
        self.assertEqual(p1["pending_costume_count"], 1)  # same costume once
        slot = p1["pending_loads"][0]
        self.assertEqual(slot["costume_code"], "CW1")
        self.assertEqual(set(slot["reservation_ids"]), {r1["id"], r2["id"]})
        p2 = tr.get_truck_detail(self.conn, t2["id"])
        self.assertEqual([x["costume_code"] for x in p2["pending_loads"]], ["CW1"])

    def test_full_happy_path_with_half_open_boundaries(self):
        t1, t2, r1, r2 = self._build_chain()
        # Before departure the load window is closed.
        self.expect_api_error(409, "load_window_not_open",
                              tr.load_truck, self.conn, t1["id"], {"costumes": ["CW1"]})
        self.advance(100)  # clock == 100 == T1 depart
        loaded = tr.load_truck(self.conn, t1["id"],
                               {"costumes": ["CW1"], "report_id": "L1-1", "reporter": "库管甲"})
        self.assertEqual(loaded["truck"]["status"], "dispatched")
        # One truck sends once: a different report is rejected; same report replays.
        self.expect_api_error(409, "truck_already_dispatched",
                              tr.load_truck, self.conn, t1["id"],
                              {"costumes": ["CW1"], "report_id": "L1-2"})
        replay = tr.load_truck(self.conn, t1["id"],
                               {"costumes": ["CW1"], "report_id": "L1-1"})
        self.assertTrue(replay["replayed"])
        # Arrival before ETA rejected; at ETA accepted (on time).
        self.advance(70)  # 170
        self.expect_api_error(409, "arrival_before_eta",
                              tr.arrive_truck, self.conn, t1["id"], {})
        self.advance(10)  # 180 == eta
        arr = tr.arrive_truck(self.conn, t1["id"], {})
        self.assertFalse(arr["late"])
        # Checkout before start rejected.
        self.advance(10)  # 190
        self.expect_api_error(409, "show_not_started",
                              tr.checkout_reservation, self.conn, r1["id"], {})
        self.advance(10)  # 200 == R1 start, T1 arrived at V2
        co = tr.checkout_reservation(self.conn, r1["id"], {"reporter": "V2 舞监"})
        self.assertTrue(co["ok"])
        self.assertEqual(self.detail(r1["id"])["status"], "checked_out")
        # Idempotent replay.
        again = tr.checkout_reservation(self.conn, r1["id"], {})
        self.assertTrue(again["replayed"])
        # At 260 (R1 end, half-open) T2 may be loaded at its depart minute.
        self.advance(60)  # 260
        self.assertEqual(tr.get_clock(self.conn)["current_minute"], 260)
        l2 = tr.load_truck(self.conn, t2["id"], {"costumes": ["CW1"]})
        self.assertEqual(l2["truck"]["actual_depart_at"], 260)
        # Clock past T2 depart without... we load exactly at 260; now advance to 300.
        self.advance(40)  # 300 == T2 eta == R2 start
        tr.arrive_truck(self.conn, t2["id"], {})
        co2 = tr.checkout_reservation(self.conn, r2["id"], {})
        self.assertEqual(co2["reservation"]["status"], "checked_out")
        d2 = self.detail(r2["id"])
        self.assertEqual(d2["view"]["usage_state"], "in_use")  # [300,360)
        # Facts persisted in load ledger.
        rows = self.conn.execute("SELECT truck_id, costume_code, loaded_at FROM tr_truck_loads "
                                 "ORDER BY id").fetchall()
        self.assertEqual([(r["truck_id"], r["costume_code"], r["loaded_at"]) for r in rows],
                         [(t1["id"], "CW1", 100), (t2["id"], "CW1", 260)])

    def test_late_load_window_cannot_add_after_departure(self):
        self.costume()
        t = self.truck("T", "V1", "V2", 100, 180)
        self.reserve("R", "V2", 200, 260)
        self.advance(101)
        self.expect_api_error(409, "load_window_closed",
                              tr.load_truck, self.conn, t["id"], {"costumes": ["CW1"]})

    def test_checkout_after_start_is_missed(self):
        # Costume initially at V2 == venue: direct (zero-leg) arrangement.
        self.costume(home="V2")
        r = self.reserve("RM", "V2", 10, 20)
        self.assertEqual(r["itinerary"], [])
        self.advance(11)
        self.expect_api_error(409, "reservation_missed",
                              tr.checkout_reservation, self.conn, r["id"], {})
        self.assertEqual(self.detail(r["id"])["status"], "missed")

    def test_direct_venue_checkout_at_start(self):
        self.costume(home="V2")
        r = self.reserve("RD", "V2", 10, 20)
        self.advance(10)
        co = tr.checkout_reservation(self.conn, r["id"], {})
        self.assertEqual(co["reservation"]["status"], "checked_out")


class TestLateUpstreamCascade(TourTestBase):
    def test_downstream_refuses_stale_plan_then_recovers(self):
        self.costume("CW-Q")
        l1 = self.truck("L1", "V1", "V2", 700, 760, 1)
        l2 = self.truck("L2", "V2", "V3", 840, 900, 1)
        q1 = self.reserve("Q-UP", "V2", 780, 840, ["CW-Q"])
        q2 = self.reserve("Q-DOWN", "V3", 900, 960, ["CW-Q"])
        self.assertEqual([l["code"] for l in self.detail(q2["id"])["itinerary"]],
                         ["L1", "L2"])

        self.advance(700)
        tr.load_truck(self.conn, l1["id"], {"costumes": ["CW-Q"]})
        self.advance(60)  # 760 = eta; do NOT register arrival -> overdue
        self.advance(20)  # 780 = Q-UP start
        err = self.expect_api_error(
            409, "costume_not_available_for_checkout",
            tr.checkout_reservation, self.conn, q1["id"], {})
        codes = {b["code"] for b in err.details["view"]["blockers"]}
        self.assertIn("costume_not_present", codes)
        self.assertIn("truck_overdue_unarrived", codes)

        self.advance(60)  # 840 = Q-UP end / L2 depart; Q-UP becomes missed
        self.assertEqual(self.detail(q1["id"])["status"], "missed")
        # Costume still on overdue L1 -> cannot be loaded at L2's origin.
        self.expect_api_error(409, "costume_not_at_origin",
                              tr.load_truck, self.conn, l2["id"], {"costumes": ["CW-Q"]})

        self.advance(60)  # 900 = Q-DOWN start / L2 eta; L2 departure window closed
        err2 = self.expect_api_error(
            409, "costume_not_available_for_checkout",
            tr.checkout_reservation, self.conn, q2["id"], {})
        view = err2.details["view"]
        self.assertEqual(view["plan_health"], "gap")
        bcodes = {b["code"] for b in view["blockers"]}
        self.assertIn("costume_not_present", bcodes)
        self.assertIn("leg_departure_closed", bcodes)
        # The venue must not be able to check out against the old plan.
        self.assertFalse(view["ready_to_checkout"])

        # Fact recovery: register the actual late arrival of L1 (at 900).
        arr = tr.arrive_truck(self.conn, l1["id"], {})
        self.assertTrue(arr["late"])
        self.assertEqual(arr["truck"]["actual_arrive_at"], 900)
        # Replacement transport for a later show.
        l3 = self.truck("L3", "V2", "V3", 920, 990, 1)
        q3 = self.reserve("Q-RECOVER", "V3", 1000, 1060, ["CW-Q"])
        self.assertEqual([l["code"] for l in q3["itinerary"]], ["L3"])
        self.assertEqual(q3["promised_costume"], "CW-Q")

        self.advance(20)  # 920
        tr.load_truck(self.conn, l3["id"], {"costumes": ["CW-Q"]})
        self.advance(70)  # 990
        tr.arrive_truck(self.conn, l3["id"], {})
        self.advance(10)  # 1000
        co = tr.checkout_reservation(self.conn, q3["id"], {})
        self.assertEqual(co["reservation"]["status"], "checked_out")
        # Q-DOWN passed its start while gapped -> missed; the recovered later show runs.
        self.assertEqual(self.detail(q2["id"])["status"], "missed")


class TestPriorityCapacityAndCancel(TourTestBase):
    def test_new_reservation_preserves_earlier_commitment(self):
        self.costume("CA")
        self.costume("CB")
        t = self.truck("T", "V1", "V2", 100, 180, capacity=1)
        ra = self.reserve("RA", "V2", 200, 260, ["CA"])
        # Second costume cannot share the capacity-1 truck -> 422, nothing created.
        self.expect_api_error(422, "no_tour_arrangement",
                              self.reserve, "RB", "V2", 200, 260, ["CB"])
        self.assertEqual(len(tr.list_reservations(self.conn)), 1)
        self.assertEqual(self.detail(ra["id"])["promised_costume"], "CA")
        self.assertEqual([x["costume_code"] for x in tr.get_truck_detail(self.conn, t["id"])
                          ["pending_loads"]], ["CA"])
        # Raise capacity via reschedule of the un-departed truck -> joint re-plan.
        tr.reschedule_truck(self.conn, t["id"], {"capacity": 2})
        rb = self.reserve("RB", "V2", 200, 260, ["CB"])
        pending = {x["costume_code"] for x in
                   tr.get_truck_detail(self.conn, t["id"])["pending_loads"]}
        self.assertEqual(pending, {"CA", "CB"})
        self.assertEqual(self.detail(ra["id"])["promised_costume"], "CA")  # promise fixed
        self.assertEqual(self.detail(rb["id"])["promised_costume"], "CB")

    def test_cancel_mid_show_preserves_shared_downstream_segment(self):
        self.costume("CW-P")
        u1 = self.truck("U1", "V1", "V2", 400, 470, 1)
        u2 = self.truck("U2", "V2", "V3", 550, 610, 1)
        mid = self.reserve("MID-V2", "V2", 490, 550, ["CW-P"])
        fin = self.reserve("FIN-V3", "V3", 610, 670, ["CW-P"])
        self.assertEqual(set(tr.get_truck_detail(self.conn, u1["id"])
                            ["pending_loads"][0]["reservation_ids"]), {mid["id"], fin["id"]})
        self.advance(380)
        cancelled = tr.cancel_reservation(self.conn, mid["id"], {"reason": "中途停演"})
        self.assertTrue(cancelled["ok"])
        self.assertEqual(self.detail(mid["id"])["status"], "cancelled")
        # Idempotent cancel.
        again = tr.cancel_reservation(self.conn, mid["id"], {})
        self.assertTrue(again["replayed"])
        # The final show still holds the continuous chain; U2 segment is kept for it.
        fd = self.detail(fin["id"])
        self.assertEqual([l["code"] for l in fd["itinerary"]], ["U1", "U2"])
        u2p = tr.get_truck_detail(self.conn, u2["id"])
        self.assertEqual([x["reservation_ids"] for x in u2p["pending_loads"]], [[fin["id"]]])
        # Execute the preserved chain to the final show.
        self.advance(20)  # 400
        tr.load_truck(self.conn, u1["id"], {"costumes": ["CW-P"]})
        self.advance(70)  # 470
        tr.arrive_truck(self.conn, u1["id"], {})
        self.advance(80)  # 550
        tr.load_truck(self.conn, u2["id"], {"costumes": ["CW-P"]})
        self.advance(60)  # 610
        tr.arrive_truck(self.conn, u2["id"], {})
        co = tr.checkout_reservation(self.conn, fin["id"], {})
        self.assertEqual(co["reservation"]["status"], "checked_out")
        # A checked-out reservation cannot be cancelled.
        self.expect_api_error(409, "reservation_checked_out",
                              tr.cancel_reservation, self.conn, fin["id"], {})

    def test_cancel_unknown_and_cancel_cancelled_paths(self):
        self.costume()
        self.truck("T", "V1", "V2", 100, 180)
        r = self.reserve("R", "V2", 200, 260)
        self.expect_api_error(404, "reservation_not_found",
                              tr.cancel_reservation, self.conn, 9999, {})
        tr.cancel_reservation(self.conn, r["id"], {})
        self.expect_api_error(409, "reservation_cancelled",
                              tr.checkout_reservation, self.conn, r["id"], {})


class TestQualityAndFacts(TourTestBase):
    def test_quality_change_blocks_then_recovers_without_promise_swap(self):
        self.costume("CW-Q")
        t = self.truck("T", "V1", "V2", 10, 20, 1)
        r = self.reserve("R", "V2", 30, 40, ["CW-Q"])
        self.advance(10)
        tr.load_truck(self.conn, t["id"], {"costumes": ["CW-Q"]})
        self.advance(10)  # 20
        tr.arrive_truck(self.conn, t["id"], {})
        self.advance(10)  # 30 == start
        # Damage reported just before checkout: promise stays CW-Q, checkout refused.
        j = tr.judge_item(self.conn, "CW-Q-BODY", {"verdict": "unusable", "note": "对光疵"})
        self.assertEqual(j["quality"], "damaged")
        d = self.detail(r["id"])
        self.assertEqual(d["promised_costume"], "CW-Q")  # no silent swap
        self.assertEqual(d["view"]["plan_health"], "gap")
        self.expect_api_error(409, "costume_not_available_for_checkout",
                              tr.checkout_reservation, self.conn, r["id"], {})
        # Quality restored (actual re-judgement) -> same minute checkout succeeds.
        tr.judge_item(self.conn, "CW-Q-BODY", {"verdict": "usable"})
        co = tr.checkout_reservation(self.conn, r["id"], {"reporter": "场馆"})
        self.assertEqual(co["reservation"]["status"], "checked_out")
        # Later damage must not erase the checked-out / transported facts.
        tr.judge_item(self.conn, "CW-Q-BODY", {"verdict": "unusable"})
        d2 = self.detail(r["id"])
        self.assertEqual(d2["status"], "checked_out")
        self.assertEqual(d2["view"]["effective_status"], "checked_out")
        td = tr.get_truck_detail(self.conn, t["id"])
        self.assertEqual([a["costume_code"] for a in td["actual_loads"]], ["CW-Q"])
        self.assertEqual(td["status"], "arrived")

    def test_load_rejects_costume_not_in_arrangement(self):
        self.costume("CW1")
        self.costume("CW2")
        t = self.truck("T", "V1", "V2", 100, 180, capacity=2)
        self.reserve("R1", "V2", 200, 260, ["CW1"])
        self.advance(100)
        self.expect_api_error(409, "costume_not_in_arrangement",
                              tr.load_truck, self.conn, t["id"], {"costumes": ["CW2"]})
        # Arranged costume loads fine; fewer loaded than pending is allowed.
        ok = tr.load_truck(self.conn, t["id"], {"costumes": ["CW1"]})
        self.assertEqual(ok["truck"]["actual_costume_count"], 1)


class TestRestartAndConcurrency(TourTestBase):
    def test_restart_continues_from_committed_handoffs(self):
        self.costume()
        t = self.truck("T", "V1", "V2", 100, 180, 1)
        r = self.reserve("R", "V2", 200, 260)
        self.advance(100)
        tr.load_truck(self.conn, t["id"], {"costumes": ["CW1"]})
        db_path = self.db_path
        self.conn.close()
        conn2 = dbmod.connect(db_path)
        dbmod.init_db(conn2)
        try:
            self.assertEqual(tr.get_clock(conn2)["current_minute"], 100)
            td = tr.get_truck_detail(conn2, t["id"])
            self.assertEqual(td["status"], "dispatched")
            self.assertEqual([a["costume_code"] for a in td["actual_loads"]], ["CW1"])
            rd = tr.get_reservation_detail(conn2, r["id"])
            self.assertEqual(rd["promised_costume"], "CW1")
            # Continue the handoff after restart.
            tr.advance_clock(conn2, {"minutes": 80})  # 180
            tr.arrive_truck(conn2, t["id"], {})
            tr.advance_clock(conn2, {"minutes": 20})  # 200
            co = tr.checkout_reservation(conn2, r["id"], {})
            self.assertEqual(co["reservation"]["status"], "checked_out")
        finally:
            conn2.close()
        # Prevent tearDown closing the already-closed connection twice.
        self.conn = dbmod.connect(db_path)

    def test_concurrent_reservation_creation_one_wins_scarce_truck(self):
        for i in range(6):
            self.costume(f"CW{i}")
        t = self.truck("T", "V1", "V2", 100, 180, capacity=1)
        results: list[tuple[str, object]] = []
        barrier = threading.Barrier(6)

        def worker(i: int) -> None:
            c = dbmod.connect(self.db_path)
            try:
                barrier.wait()
                try:
                    d = tr.create_reservation(c, {
                        "code": f"RC{i}", "venue_code": "V2",
                        "start_minute": 200, "end_minute": 260,
                        "acceptable": [f"CW{i}"]})
                    results.append(("ok", d["id"]))
                except svc.ApiError as e:
                    results.append((e.code, None))
            finally:
                c.close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=30)
        wins = [x for x in results if x[0] == "ok"]
        self.assertEqual(len(wins), 1, msg=f"results={results}")
        self.assertEqual(sum(1 for x in results if x[0] == "no_tour_arrangement"), 5)
        reservations = tr.list_reservations(self.conn)
        self.assertEqual(len(reservations), 1)
        pending = tr.get_truck_detail(self.conn, t["id"])["pending_loads"]
        self.assertEqual(len(pending), 1)

    def test_concurrent_load_on_one_truck_one_manifest(self):
        self.costume()
        t = self.truck("T", "V1", "V2", 100, 180, capacity=1)
        r = self.reserve("R", "V2", 200, 260)
        self.advance(100)
        outcomes: list[str] = []
        barrier = threading.Barrier(2)

        def worker(report: str) -> None:
            c = dbmod.connect(self.db_path)
            try:
                barrier.wait()
                try:
                    tr.load_truck(c, t["id"], {"costumes": ["CW1"], "report_id": report})
                    outcomes.append("ok")
                except svc.ApiError as e:
                    outcomes.append(e.code)
            finally:
                c.close()

        th1 = threading.Thread(target=worker, args=("RPT-A",))
        th2 = threading.Thread(target=worker, args=("RPT-B",))
        th1.start(); th2.start(); th1.join(30); th2.join(30)
        self.assertEqual(sorted(outcomes), ["ok", "truck_already_dispatched"])
        loads = self.conn.execute("SELECT COUNT(*) c FROM tr_truck_loads WHERE truck_id=?",
                                  (t["id"],)).fetchone()["c"]
        self.assertEqual(loads, 1)
        self.assertEqual(tr.get_truck_detail(self.conn, t["id"])["status"], "dispatched")


if __name__ == "__main__":
    unittest.main(verbosity=2)
