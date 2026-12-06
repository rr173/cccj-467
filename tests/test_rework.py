#!/usr/bin/env python3
"""Rule tests for the 换片返工 (sewn-costume rework) subsystem.

Run:
    python3 tests/test_rework.py
or:
    cd /workspace && python3 -m unittest tests.test_rework -v

Covers: registration cross-checks (part/template/physical/pattern), pathway
cycle & locked-seam validation, minimal-unpick optimisation, joint candidate
CSP (same physical twice / cross-piece pattern), atomic no-plan, step ordering
and idempotent replay, mid-construction defect + 换单 preserving progress,
restart persistence, concurrent duplicate reports, and the invariant that
rework never releases cutting occupancy cells.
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
import service as svc  # noqa: E402
import rework as rw  # noqa: E402

# Common matching signature table for the demo 4-part garment.
SIG = {
    "CUFF-L#1": [8, 8, 0, 5], "CUFF-L#2": [8, 8, 1, 5],
    "HEM#1": [8, 8, 0, 0], "HEM#2": [8, 8, 1, 0],
    "LIN-SIDE#1": [8, 8, 3, 1], "LIN-SIDE#2": [8, 8, 3, 2],
    "LIN-SIDE#3": [8, 8, 3, 3], "LIN-HEM#1": [8, 8, 1, 4],
}
COORDS = {
    "CUFF-L": {1: (0, 5), 2: (1, 5)},
    "HEM": {1: (0, 0), 2: (1, 0)},
    "LIN-SIDE": {1: (4, 1), 2: (4, 2), 3: (4, 3)},
    "LIN-HEM": {1: (2, 4)},
}


def anchors_for(keys: list[str]) -> list[dict]:
    out = []
    for k in keys:
        seam, seq_s = k.split("#")
        seq = int(seq_s)
        x, y = COORDS[seam][seq]
        out.append({"id": k, "x": x, "y": y, "seam": seam, "seq": seq})
    return out


LIN_KEYS = ["LIN-SIDE#1", "LIN-SIDE#2", "LIN-SIDE#3", "LIN-HEM#1"]
OUTER_KEYS = ["CUFF-L#1", "CUFF-L#2", "HEM#1", "HEM#2"] + LIN_KEYS
CUFF_KEYS = ["CUFF-L#1", "CUFF-L#2"]
HEM_KEYS = ["HEM#1", "HEM#2", "LIN-HEM#1"]


class ReworkTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="costume_rw_test_")
        self.db_path = os.path.join(self.tmp, "rw.db")
        self.conn = dbmod.connect(self.db_path)
        dbmod.init_db(self.conn)
        self._build_templates()
        self._build_demo_cut_pieces()

    def tearDown(self) -> None:
        self.conn.close()

    # -- builders ---------------------------------------------------------
    def _build_templates(self) -> None:
        for code, keys in [("RW-OUTER", OUTER_KEYS), ("RW-CUFF", CUFF_KEYS),
                           ("RW-HEM", HEM_KEYS), ("RW-LINING", LIN_KEYS)]:
            svc.register_piece(self.conn, {
                "code": code, "name": code,
                "cells": [[x, y] for x in range(5) for y in range(6)],
                "orientations": [0], "anchors": anchors_for(keys)})

    def cut_piece(self, code: str, template: str, keys: list[str] | None = None,
                  sigs: dict | None = None) -> dict:
        if sigs is None:
            keys = keys or self._keys_for(template)
            sigs = {k: SIG[k] for k in keys}
        return rw.register_cut_piece(self.conn, {
            "code": code, "piece_code": template, "anchor_sigs": sigs})

    @staticmethod
    def _keys_for(template: str) -> list[str]:
        return {"RW-OUTER": OUTER_KEYS, "RW-CUFF": CUFF_KEYS,
                "RW-HEM": HEM_KEYS, "RW-LINING": LIN_KEYS}[template]

    def _build_demo_cut_pieces(self) -> None:
        self.cut_piece("OUT-1", "RW-OUTER", OUTER_KEYS)
        self.cut_piece("CUFF-1", "RW-CUFF", CUFF_KEYS)
        self.cut_piece("HEM-1", "RW-HEM", HEM_KEYS)
        self.cut_piece("LIN-ORIG", "RW-LINING", LIN_KEYS)
        self.cut_piece("LIN-B", "RW-LINING", LIN_KEYS)
        self.cut_piece("LIN-C", "RW-LINING", LIN_KEYS)
        self.cut_piece("LIN-D", "RW-LINING", LIN_KEYS)
        rw.report_cut_piece_defect(self.conn, "LIN-D", {"note": "疵点待判定"})
        bad = {k: [8, 8, 9, 9] for k in LIN_KEYS}
        rw.register_cut_piece(self.conn,
                              {"code": "LIN-BAD", "piece_code": "RW-LINING", "anchor_sigs": bad})

    def costume_payload(self, *, code: str = "CW-DEMO", lin_side_removable: bool = True,
                        pathways: list | None = None) -> dict:
        pw = pathways if pathways is not None else [
            {"seam": "LIN-SIDE", "routes": [["CUFF-L"], ["HEM"]]},
            {"seam": "LIN-HEM", "routes": [["HEM"]]}]
        return {
            "code": code, "name": "凤袍返工测试戏服",
            "parts": [
                {"code": "OUTER", "name": "外层衣身", "piece_code": "RW-OUTER",
                 "instance_code": "OUT-1"},
                {"code": "LINING", "name": "里衬", "piece_code": "RW-LINING",
                 "instance_code": "LIN-ORIG"},
                {"code": "CUFF", "name": "左袖口", "piece_code": "RW-CUFF",
                 "instance_code": "CUFF-1"},
                {"code": "HEM", "name": "下摆贴边", "piece_code": "RW-HEM",
                 "instance_code": "HEM-1"}],
            "seams": [
                {"code": "CUFF-L", "name": "左袖口缝", "a": "CUFF", "b": "OUTER",
                 "anchors": [{"seq": i, "a": {"seam": "CUFF-L", "seq": i},
                              "b": {"seam": "CUFF-L", "seq": i}} for i in (1, 2)]},
                {"code": "HEM", "name": "下摆缝", "a": "HEM", "b": "OUTER",
                 "anchors": [{"seq": i, "a": {"seam": "HEM", "seq": i},
                              "b": {"seam": "HEM", "seq": i}} for i in (1, 2)]},
                {"code": "LIN-SIDE", "name": "里侧缝", "a": "LINING", "b": "OUTER",
                 "removable": lin_side_removable,
                 "anchors": [{"seq": i, "a": {"seam": "LIN-SIDE", "seq": i},
                              "b": {"seam": "LIN-SIDE", "seq": i}} for i in (1, 2, 3)]},
                {"code": "LIN-HEM", "name": "里摆缝", "a": "LINING", "b": "HEM",
                 "anchors": [{"seq": 1, "a": {"seam": "LIN-HEM", "seq": 1},
                              "b": {"seam": "LIN-HEM", "seq": 1}}]}],
            "pathways": pw}

    def register_demo(self, **kw) -> dict:
        return rw.register_costume(self.conn, self.costume_payload(**kw))

    def create_demo_order(self, code="RW-001", candidates=("LIN-B", "LIN-C", "LIN-D"),
                          costume="CW-DEMO") -> dict:
        return rw.create_rework_order(self.conn, {
            "costume_code": costume, "code": code,
            "targets": [{"part": "LINING", "candidates": list(candidates)}]})

    def complete_all(self, detail: dict, conn=None) -> dict:
        conn = conn or self.conn
        oid = detail["order"]["id"]
        for a in detail["actions"]:
            if a["status"] == "pending":
                detail = rw.complete_rework_action(
                    conn, oid, a["seq"], {"reporter": "测试缝纫师", "report_id": f"auto-{oid}-{a['seq']}"})
                detail = detail["order_detail"]
        return rw.get_order_detail(conn, oid)

    def assertApiError(self, exp_status, exp_code, fn, *args, **kwargs):
        try:
            fn(*args, **kwargs)
        except svc.ApiError as e:
            self.assertEqual(e.status, exp_status, f"status {e.status} != {exp_status}: {e.message}")
            self.assertEqual(e.code, exp_code, f"code {e.code} != {exp_code}: {e.message}")
            return e
        self.fail(f"expected ApiError {exp_status}/{exp_code}")


class RegistrationTests(ReworkTestBase):
    def test_happy_registration_and_live_anchor_match(self):
        d = self.register_demo()
        self.assertEqual(d["costume"]["status"], "registered")
        self.assertEqual(len(d["parts"]), 4)
        self.assertEqual(len(d["seams"]), 4)
        for s in d["seams"]:
            for p in s["anchor_pairs"]:
                self.assertTrue(p["matched"], f"{s['code']}#{p['seq']} 应匹配")
        # Pathway live views: outer seams directly operable; inner not yet accessible.
        by_code = {s["code"]: s for s in d["seams"]}
        self.assertTrue(by_code["HEM"]["direct_operable"])
        self.assertTrue(by_code["CUFF-L"]["direct_operable"])
        self.assertFalse(by_code["LIN-SIDE"]["accessible_now"])
        self.assertEqual([r["path_index"] for r in by_code["LIN-SIDE"]["pathways"]], [0, 1])

    def test_unknown_instance_and_template_mismatch_rejected(self):
        payload = self.costume_payload()
        payload["parts"][1]["instance_code"] = "GHOST-999"
        self.assertApiError(404, "cut_piece_not_registered",
                            rw.register_costume, self.conn, payload)
        payload = self.costume_payload()
        payload["parts"][1]["instance_code"] = "OUT-1"  # RW-OUTER installed at LINING(RW-LINING)
        self.assertApiError(422, "part_piece_mismatch",
                            rw.register_costume, self.conn, payload)

    def test_registered_pattern_mismatch_rejected(self):
        # Replace the installed lining original sigs with a wrong-phase cut piece.
        rw.register_cut_piece(self.conn, {
            "code": "LIN-WRONG", "piece_code": "RW-LINING",
            "anchor_sigs": {k: [8, 8, 7, 7] for k in LIN_KEYS}})
        payload = self.costume_payload()
        payload["parts"][1]["instance_code"] = "LIN-WRONG"
        e = self.assertApiError(422, "registered_pattern_mismatch",
                                rw.register_costume, self.conn, payload)
        self.assertTrue(any(m["seam"] == "LIN-SIDE" for m in e.details["mismatches"]))
        # Nothing was published.
        self.assertEqual(self.conn.execute("SELECT COUNT(*) c FROM rw_costumes").fetchone()["c"], 0)

    def test_pathway_cycle_rejected(self):
        payload = self.costume_payload(pathways=[
            {"seam": "LIN-SIDE", "routes": [["LIN-HEM"]]},
            {"seam": "LIN-HEM", "routes": [["LIN-SIDE"]]}])
        self.assertApiError(400, "pathway_cycle",
                            rw.register_costume, self.conn, payload)

    def test_pathway_requiring_locked_seam_rejected(self):
        # HEM marked non-removable but a pathway requires opening HEM.
        payload = self.costume_payload(lin_side_removable=True)
        for s in payload["seams"]:
            if s["code"] == "HEM":
                s["removable"] = False
        self.assertApiError(400, "pathway_requires_locked_seam",
                            rw.register_costume, self.conn, payload)

    def test_pathway_on_locked_seam_rejected(self):
        payload = self.costume_payload(lin_side_removable=False)
        # default pathways include LIN-SIDE itself
        self.assertApiError(400, "pathway_on_locked_seam",
                            rw.register_costume, self.conn, payload)


class PlanningTests(ReworkTestBase):
    def test_minimal_unpick_plan_chooses_hem_route(self):
        self.register_demo()
        o = self.create_demo_order()
        plan = o["order"]["plan"]
        self.assertEqual(plan["unpick_count"], 3)
        # HEM route (shared by both inner seams) beats the CUFF-L route (4 unpicks).
        self.assertEqual(plan["unpick_seams"], ["HEM", "LIN-HEM", "LIN-SIDE"])
        kinds = [(a["kind"], a["target"]) for a in o["actions"]]
        self.assertEqual(kinds[:3], [("unpick_seam", "HEM"),
                                    ("unpick_seam", "LIN-HEM"),
                                    ("unpick_seam", "LIN-SIDE")])
        # remove original -> install B -> inner resews first, outer HEM last
        self.assertEqual(kinds[3], ("remove_piece", "LINING"))
        self.assertEqual(o["actions"][3]["instance_code"], "LIN-ORIG")
        self.assertEqual(kinds[4], ("install_piece", "LINING"))
        self.assertEqual(o["actions"][4]["instance_code"], "LIN-B")
        self.assertEqual(kinds[5:], [("resew_seam", "LIN-HEM"),
                                     ("resew_seam", "LIN-SIDE"),
                                     ("resew_seam", "HEM")])

    def test_failed_plan_publishes_nothing(self):
        self.register_demo()
        e = self.assertApiError(422, "no_rework_plan", self.create_demo_order,
                                code="RW-BAD", candidates=["LIN-BAD"])
        codes = [b["code"] for b in e.details["blockers"]]
        self.assertIn("pattern_mismatch", codes)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) c FROM rw_orders").fetchone()["c"], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) c FROM rw_rounds").fetchone()["c"], 0)
        # The code RW-BAD is not consumed: a later good order can use it.
        good = self.create_demo_order(code="RW-BAD")
        self.assertEqual(good["order"]["code"], "RW-BAD")

    def test_eligibility_rules(self):
        self.register_demo()
        # unknown + scrapped + defect-pending + installed-original all blocked
        rw.judge_cut_piece(self.conn, "LIN-C", "unusable", "判废测试")
        e = self.assertApiError(422, "no_rework_plan", self.create_demo_order,
                                code="RW-ELIG",
                                candidates=["NOPE", "LIN-D", "LIN-C", "LIN-ORIG"])
        codes = {b["code"] for b in e.details["blockers"]}
        self.assertIn("unknown_cut_piece", codes)
        self.assertIn("defect_pending_judgement", codes)
        self.assertIn("judged_scrapped", codes)
        self.assertIn("still_installed_at_target", codes)
        self.assertIn("round_original_reuse", codes)

    def test_candidate_installed_in_another_costume_is_blocked(self):
        self.register_demo()
        # Second sewn costume that already has LIN-C installed (same template).
        c2 = {
            "code": "CW-OTHER", "name": "另一件戏服",
            "parts": [
                {"code": "QL", "name": "里左", "piece_code": "RW-LINING", "instance_code": "LIN-C"},
                {"code": "QR", "name": "里右", "piece_code": "RW-LINING", "instance_code": "LIN-B"}],
            "seams": [{"code": "QS", "a": "QL", "b": "QR",
                       "anchors": [{"seq": i, "a": {"seam": "LIN-SIDE", "seq": i},
                                    "b": {"seam": "LIN-SIDE", "seq": i}} for i in (1, 2, 3)]
                       + [{"seq": 4, "a": {"seam": "LIN-HEM", "seq": 1},
                           "b": {"seam": "LIN-HEM", "seq": 1}}]}],
            "pathways": []}
        rw.register_costume(self.conn, c2)
        e = self.assertApiError(422, "no_rework_plan", self.create_demo_order,
                                code="RW-ELSE", candidates=["LIN-C"])
        self.assertTrue(any(b.get("code") == "still_installed_elsewhere"
                            for b in e.details["blockers"]))

    def test_locked_target_seam_makes_plan_infeasible(self):
        self.register_demo(lin_side_removable=False, pathways=[])
        e = self.assertApiError(422, "no_rework_plan", self.create_demo_order,
                                code="RW-LOCK", candidates=["LIN-B"])
        self.assertTrue(any(b["code"] == "locked_seam_cannot_open"
                             for b in e.details["blockers"]))


class TwoTargetJointTests(ReworkTestBase):
    """Two target parts sharing one template + a center seam: joint CSP."""

    def setUp(self) -> None:
        super().setUp()
        svc.register_piece(self.conn, {"code": "TA", "name": "外身甲",
            "cells": [[0, 0], [1, 0]], "orientations": [0],
            "anchors": [{"seam": "S1", "seq": 1, "x": 0, "y": 0},
                        {"seam": "S2", "seq": 1, "x": 1, "y": 0}]})
        svc.register_piece(self.conn, {"code": "TP", "name": "共用里片",
            "cells": [[0, 0], [1, 0]], "orientations": [0],
            "anchors": [{"seam": "S1", "seq": 1, "x": 0, "y": 0},
                        {"seam": "S2", "seq": 1, "x": 1, "y": 0},
                        {"seam": "MID", "seq": 1, "x": 0, "y": 1}]})
        def cp(code, sigs):
            return rw.register_cut_piece(self.conn,
                                         {"code": code, "piece_code": "TP", "anchor_sigs": sigs})
        rw.register_cut_piece(self.conn, {"code": "A-1", "piece_code": "TA",
            "anchor_sigs": {"S1#1": [8, 8, 0, 0], "S2#1": [8, 8, 1, 0]}})
        cp("P1-ORIG", {"S1#1": [8, 8, 0, 0], "MID#1": [8, 8, 5, 5]})
        cp("P2-ORIG", {"S2#1": [8, 8, 1, 0], "MID#1": [8, 8, 5, 5]})
        common = {"S1#1": [8, 8, 0, 0], "S2#1": [8, 8, 1, 0], "MID#1": [8, 8, 5, 5]}
        cp("N-A", dict(common)); cp("N-B", dict(common))
        cp("N-BADM", {"S1#1": [8, 8, 0, 0], "S2#1": [8, 8, 1, 0], "MID#1": [8, 8, 6, 6]})
        rw.register_costume(self.conn, {
            "code": "CW2T", "name": "双里片戏服",
            "parts": [
                {"code": "A", "name": "外身", "piece_code": "TA", "instance_code": "A-1"},
                {"code": "P1", "name": "里左", "piece_code": "TP", "instance_code": "P1-ORIG"},
                {"code": "P2", "name": "里右", "piece_code": "TP", "instance_code": "P2-ORIG"}],
            "seams": [
                {"code": "S1", "a": "A", "b": "P1",
                 "anchors": [{"seq": 1, "a": {"seam": "S1", "seq": 1},
                              "b": {"seam": "S1", "seq": 1}}]},
                {"code": "S2", "a": "A", "b": "P2",
                 "anchors": [{"seq": 1, "a": {"seam": "S2", "seq": 1},
                              "b": {"seam": "S2", "seq": 1}}]},
                {"code": "MID", "a": "P1", "b": "P2",
                 "anchors": [{"seq": 1, "a": {"seam": "MID", "seq": 1},
                              "b": {"seam": "MID", "seq": 1}}]}],
            "pathways": []})

    def _order(self, targets, code="RW-2T"):
        return rw.create_rework_order(self.conn,
                                      {"costume_code": "CW2T", "code": code, "targets": targets})

    def test_same_physical_cannot_be_chosen_twice(self):
        e = self.assertApiError(422, "no_rework_plan", self._order,
                                [{"part": "P1", "candidates": ["N-A"]},
                                 {"part": "P2", "candidates": ["N-A"]}])
        self.assertTrue(any(b.get("code") == "same_physical_candidate_for_multiple_parts"
                            for b in e.details["blockers"]))

    def test_joint_selection_and_full_completion(self):
        o = self._order([{"part": "P1", "candidates": ["N-A", "N-BADM"]},
                         {"part": "P2", "candidates": ["N-B", "N-BADM"]}])
        self.assertEqual(o["order"]["plan"]["assignment"], {"P1": "N-A", "P2": "N-B"})
        final = self.complete_all(o)
        self.assertTrue(final["completed"])
        inst = {i["part_code"]: i["instance_code"] for i in final["state"]["installations"]}
        self.assertEqual(inst["P1"], "N-A")
        self.assertEqual(inst["P2"], "N-B")
        cd = rw.get_costume_detail(self.conn, "CW2T")
        self.assertTrue(all(p["matched"] for s in cd["seams"] for p in s["anchor_pairs"]))
        self.assertEqual(cd["costume"]["status"], "reworked")

    def test_cross_replacement_pattern_conflict_blocks(self):
        e = self.assertApiError(422, "no_rework_plan", self._order,
                                [{"part": "P1", "candidates": ["N-BADM"]},
                                 {"part": "P2", "candidates": ["N-A"]}],
                                code="RW-2T-BAD")
        self.assertTrue(any(b.get("code") == "pattern_mismatch"
                            and b.get("seam") == "MID" for b in e.details["blockers"]))


class ExecutionTests(ReworkTestBase):
    def test_full_happy_path_completes_and_restores_all_seams(self):
        self.register_demo()
        o = self.create_demo_order()
        final = self.complete_all(o)
        self.assertTrue(final["completed"])
        self.assertEqual(final["progress"], {"total": 8, "done": 8, "pending": 0})
        self.assertEqual(final["blockers"], [])
        cd = rw.get_costume_detail(self.conn, "CW-DEMO")
        self.assertEqual(cd["costume"]["status"], "reworked")
        self.assertEqual(cd["open_seams"], [])
        inst = {i["part_code"]: i["instance_code"] for i in cd["current_installation"]}
        self.assertEqual(inst, {"OUTER": "OUT-1", "LINING": "LIN-B",
                                "CUFF": "CUFF-1", "HEM": "HEM-1"})
        # Every original seam is sewn again and every pair matches.
        self.assertTrue(all(s["state"] == "sewn" for s in cd["seams"]))
        self.assertTrue(all(p["matched"] for s in cd["seams"] for p in s["anchor_pairs"]))
        # Round + order completed.
        self.assertEqual(self.conn.execute(
            "SELECT status FROM rw_rounds").fetchone()["status"], "completed")
        self.assertEqual(self.conn.execute(
            "SELECT status FROM rw_orders").fetchone()["status"], "completed")

    def test_step_order_enforcement_and_idempotent_replay(self):
        self.register_demo()
        o = self.create_demo_order()
        oid = o["order"]["id"]
        self.assertApiError(409, "step_out_of_order",
                            rw.complete_rework_action, self.conn, oid, 2, {})
        r1 = rw.complete_rework_action(self.conn, oid, 1,
                                       {"reporter": "周", "report_id": "rep-1"})
        self.assertFalse(r1["replayed"])
        self.assertEqual(r1["report"]["result"]["opened"], "HEM")
        # Re-send the successful report with the same report id -> original result.
        r1b = rw.complete_rework_action(self.conn, oid, 1, {"report_id": "rep-1"})
        self.assertTrue(r1b["replayed"])
        self.assertEqual(r1b["report"]["result"], r1["report"]["result"])
        # Re-send without report id also replays, does not execute again.
        r1c = rw.complete_rework_action(self.conn, oid, 1, {})
        self.assertTrue(r1c["replayed"])
        done_at = self.conn.execute(
            "SELECT completed_at FROM rw_actions WHERE order_id=? AND seq=1", (oid,)).fetchone()["completed_at"]
        self.assertIsNotNone(done_at)
        # Duplicate report_id on a different action is rejected.
        rw.complete_rework_action(self.conn, oid, 2, {"report_id": "rep-2"})
        self.assertApiError(409, "duplicate_report_id",
                             rw.complete_rework_action, self.conn, oid, 3,
                             {"report_id": "rep-2"})

    def test_mid_construction_defect_then_reissue_switches_piece_and_keeps_progress(self):
        self.register_demo()
        o = self.create_demo_order()
        oid, rid = o["order"]["id"], o["order"]["round_id"]
        # Execute steps 1..5: three unpicks, original out, B installed.
        for seq in range(1, 6):
            rw.complete_rework_action(self.conn, oid, seq, {"report_id": f"a-{seq}"})
        od = rw.get_order_detail(self.conn, oid)
        self.assertEqual(od["state"]["open_seams"], ["HEM", "LIN-HEM", "LIN-SIDE"])
        lining = next(i for i in od["state"]["installations"] if i["part_code"] == "LINING")
        self.assertEqual(lining["instance_code"], "LIN-B")
        # Problem reported on the installed replacement B.
        rw.report_cut_piece_defect(self.conn, "LIN-B", {"note": "装后补报纬疵"})
        # Next step (resew LIN-HEM) is rejected by the continuation preflight.
        e = self.assertApiError(409, "rework_continuation_blocked",
                                rw.complete_rework_action, self.conn, oid, 6, {})
        self.assertTrue(any(b["code"] == "installed_piece_unavailable"
                            and b.get("instance") == "LIN-B" for b in e.details["blockers"]))
        od = rw.get_order_detail(self.conn, oid)
        self.assertEqual(od["remaining_actions"][0]["seq"], 6)
        self.assertTrue(od["blockers"])
        # Re-issue with a new alternative C; same designated part.
        o2 = rw.reissue_order(self.conn, rid, {"code": "RW-002",
                                               "targets": [{"part": "LINING", "candidates": ["LIN-C"]}]})
        self.assertEqual(o2["order"]["status"], "effective")
        self.assertEqual(o2["order"]["seq_in_round"], 2)
        kinds = [(a["kind"], a["target"], a["instance_code"]) for a in o2["actions"]]
        # No new unpicks: seams are already open from the preserved progress.
        self.assertEqual([k for k in kinds if k[0] == "unpick_seam"], [])
        self.assertEqual(kinds[0], ("remove_piece", "LINING", "LIN-B"))
        self.assertEqual(kinds[1], ("install_piece", "LINING", "LIN-C"))
        self.assertEqual([k[1] for k in kinds[2:]], ["LIN-HEM", "LIN-SIDE", "HEM"])
        # Old order superseded, its 5 done actions preserved, pending actions invalid.
        old = rw.get_order_detail(self.conn, oid)
        self.assertEqual(old["order"]["status"], "superseded")
        self.assertEqual(old["progress"], {"total": 8, "done": 5, "pending": 3})
        self.assertApiError(409, "order_not_effective",
                            rw.complete_rework_action, self.conn, oid, 6, {})
        # The removed round original cannot be selected in the new order either.
        e2 = self.assertApiError(400, "reissue_targets_changed", rw.reissue_order,
                                 self.conn, rid, {"targets": [{"part": "OUTER",
                                                               "candidates": ["OUT-1"]}]})
        self.assertIn("round_parts", e2.details)
        # Finish the new order.
        final = self.complete_all(o2)
        self.assertTrue(final["completed"])
        cd = rw.get_costume_detail(self.conn, "CW-DEMO")
        inst = {i["part_code"]: i["instance_code"] for i in cd["current_installation"]}
        self.assertEqual(inst["LINING"], "LIN-C")
        self.assertEqual(cd["costume"]["status"], "reworked")
        # B is still recorded as defect_pending (not silently erased).
        self.assertEqual(rw.get_cut_piece(self.conn, "LIN-B")["status"], "defect_pending")

    def test_reissue_rejects_changed_target_set(self):
        self.register_demo()
        o = self.create_demo_order()
        rid = o["order"]["round_id"]
        self.assertApiError(400, "reissue_targets_changed", rw.reissue_order, self.conn, rid,
                            {"targets": [{"part": "CUFF", "candidates": ["CUFF-1"]}]})

    def test_restart_persistence_continues_handling(self):
        self.register_demo()
        o = self.create_demo_order()
        oid = o["order"]["id"]
        rw.complete_rework_action(self.conn, oid, 1, {"report_id": "p1"})
        rw.complete_rework_action(self.conn, oid, 2, {"report_id": "p2"})
        self.conn.close()
        # Simulate process restart: fresh connection to the same database file.
        conn2 = dbmod.connect(self.db_path)
        dbmod.init_db(conn2)
        try:
            od = rw.get_order_detail(conn2, oid)
            self.assertEqual(od["progress"]["done"], 2)
            self.assertEqual(od["remaining_actions"][0]["seq"], 3)
            self.assertEqual(rw.get_costume_detail(conn2, "CW-DEMO")["open_seams"],
                             ["HEM", "LIN-HEM"])  # seq1 拆 HEM、seq2 拆 LIN-HEM 已落库
            final = self.complete_all(od, conn=conn2)
            self.assertTrue(final["completed"])
            cd = rw.get_costume_detail(conn2, "CW-DEMO")
            self.assertEqual(cd["costume"]["status"], "reworked")
        finally:
            conn2.close()

    def test_concurrent_duplicate_reports_have_one_effect(self):
        self.register_demo()
        o = self.create_demo_order()
        oid = o["order"]["id"]
        rw.complete_rework_action(self.conn, oid, 1, {"report_id": "pre-1"})
        barrier = threading.Barrier(4)
        results: list[dict] = []
        errors: list[str] = []
        lock = threading.Lock()

        def report(i: int) -> None:
            tconn = dbmod.connect(self.db_path)
            try:
                dbmod.init_db(tconn)
                barrier.wait()
                try:
                    r = rw.complete_rework_action(tconn, oid, 2, {"report_id": f"conc-{i}"})
                    with lock:
                        results.append(r)
                except Exception as e:  # noqa: BLE001
                    with lock:
                        errors.append(f"{type(e).__name__}: {e}")
            finally:
                tconn.close()

        threads = [threading.Thread(target=report, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertFalse(errors, f"并发回报出现错误: {errors}")
        self.assertEqual(len(results), 4)
        real = [r for r in results if not r["replayed"]]
        replays = [r for r in results if r["replayed"]]
        self.assertEqual(len(real), 1, f"恰好一个执行，实际 {len(real)}")
        self.assertEqual(len(replays), 3)
        original = real[0]["report"]["result"]
        self.assertTrue(all(r["report"]["result"] == original for r in results))
        state = rw.get_costume_detail(self.conn, "CW-DEMO")
        seam2 = next(s for s in state["seams"] if s["code"] == "LIN-HEM")
        self.assertEqual(seam2["state"], "open")

    def test_rework_never_releases_cutting_occupancy(self):
        # Cutting-side setup: a confirmed cut piece holds grid cells.
        roll = svc.register_roll(self.conn, {"code": "R-OCC", "width": 8, "length": 8,
                                              "repeat_x": 4, "repeat_y": 4})
        svc.register_piece(self.conn, {"code": "DOM", "cells": [[0, 0], [1, 0]],
                                        "orientations": [0]})
        order = svc.create_order(self.conn, {"code": "O-OCC", "items": [{"piece_code": "DOM"}]})
        iid = order["items"][0]["id"]
        svc.assign_placements(self.conn, order["order"]["id"],
                              [{"item_id": iid, "roll_id": roll["id"],
                                "orientation": 0, "ox": 0, "oy": 0}])
        svc.confirm_item(self.conn, iid, "裁剪师")
        occ_before = self.conn.execute("SELECT COUNT(*) c FROM occupancy").fetchone()["c"]
        self.assertEqual(occ_before, 2)
        # Full rework flow (plus a blocked step) must not touch occupancy.
        self.register_demo()
        o = self.create_demo_order()
        for seq in range(1, 6):
            rw.complete_rework_action(self.conn, o["order"]["id"], seq, {})
        rw.report_cut_piece_defect(self.conn, "LIN-B", {"note": "问题"})
        try:
            rw.complete_rework_action(self.conn, o["order"]["id"], 6, {})
        except svc.ApiError:
            pass
        o2 = rw.reissue_order(self.conn, o["order"]["round_id"],
                               {"targets": [{"part": "LINING", "candidates": ["LIN-C"]}]})
        self.complete_all(o2)
        occ_after = self.conn.execute("SELECT COUNT(*) c FROM occupancy").fetchone()["c"]
        self.assertEqual(occ_after, occ_before,
                         "取片/返工失败/换单都不得释放已裁耗用的布卷格")


class ImportPlacementTests(unittest.TestCase):
    """The rework physical ledger can snapshot a real confirmed cutting placement."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="costume_rw_import_")
        self.conn = dbmod.connect(os.path.join(self.tmp, "i.db"))
        dbmod.init_db(self.conn)

    def tearDown(self) -> None:
        self.conn.close()

    def test_import_confirmed_placement_snapshots_sigs(self):
        roll = svc.register_roll(self.conn, {"code": "R-IMP", "width": 12, "length": 12,
                                                "repeat_x": 8, "repeat_y": 8,
                                                "phase_x": 2, "phase_y": 2})
        svc.register_piece(self.conn, {"code": "IMP", "cells": [[0, 0], [1, 0], [0, 1]],
                                        "orientations": [0],
                                        "anchors": [{"seam": "S", "seq": 1, "x": 0, "y": 0},
                                                    {"seam": "S", "seq": 2, "x": 1, "y": 0}]})
        o = svc.create_order(self.conn, {"code": "O-IMP", "items": [{"piece_code": "IMP"}]})
        iid = o["items"][0]["id"]
        svc.assign_placements(self.conn, o["order"]["id"],
                              [{"item_id": iid, "roll_id": roll["id"],
                                "orientation": 0, "ox": 3, "oy": 4}])
        svc.confirm_item(self.conn, iid, "张裁剪")
        # Import by the cutting item's generated instance code -> confirmed record only.
        cp = rw.import_cut_piece_from_placement(self.conn,
                                                 {"code": "PHYS-IMP-01",
                                                  "instance_code": o["items"][0]["instance_code"]})
        self.assertEqual(cp["piece_code"], "IMP")
        self.assertEqual(cp["source_roll_code"], "R-IMP")
        self.assertEqual(cp["status"], "cut")
        # Anchor sigs were snapshotted from the confirmed placement at (3,4)
        # on roll phase (2,2), repeat 8: S#1 at (3,4) -> (8,8,5,6);
        # S#2 at (4,4) -> (8,8,6,6).
        self.assertEqual(cp["anchor_sigs"]["S#1"], [8, 8, 5, 6])
        self.assertEqual(cp["anchor_sigs"]["S#2"], [8, 8, 6, 6])
        # A planned-only / unknown instance cannot be imported.
        o2 = svc.create_order(self.conn, {"code": "O-IMP2", "items": [{"piece_code": "IMP"}]})
        self.assertRaises(svc.ApiError, rw.import_cut_piece_from_placement, self.conn,
                          {"code": "PHYS-NOPE",
                           "instance_code": o2["items"][0]["instance_code"]})


if __name__ == "__main__":
    unittest.main(verbosity=2)
