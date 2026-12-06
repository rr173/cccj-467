#!/usr/bin/env python3
"""Backend rule tests (in-process SQLite + service layer, no HTTP needed).

Run:
    python3 tests/test_backend.py
or:
    cd /workspace && python3 -m unittest tests.test_backend -v
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "costume_backend"))

import db as dbmod  # noqa: E402
import service as svc  # noqa: E402


class BackendTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="costume_test_")
        self.conn = dbmod.connect(os.path.join(self.tmp, "test.db"))
        dbmod.init_db(self.conn)

    def tearDown(self) -> None:
        self.conn.close()

    # -- helpers ----------------------------------------------------------
    def roll(self, code="R", w=16, h=16, rx=8, ry=8, px=0, py=0, region=None):
        return svc.register_roll(self.conn, {
            "code": code, "width": w, "length": h, "repeat_x": rx, "repeat_y": ry,
            "phase_x": px, "phase_y": py,
            **({"region_rects": region} if region else {})})

    def piece(self, code="P", cells=None, orientations=(0,), anchors=None, side="none"):
        return svc.register_piece(self.conn, {
            "code": code, "cells": cells or [[0, 0], [1, 0]],
            "orientations": list(orientations), "anchors": anchors or [], "side": side})

    def order_with(self, piece_code, code=None):
        o = svc.create_order(self.conn, {
            "code": code or f"O-{piece_code}", "items": [{"piece_code": piece_code}]})
        return o["order"]["id"], o["items"][0]["id"]

    def assign(self, oid, iid, rid, ox=0, oy=0, deg=0):
        return svc.assign_placements(self.conn, oid, [{
            "item_id": iid, "roll_id": rid, "orientation": deg, "ox": ox, "oy": oy}])

    def assertApiError(self, status, code, fn, *args, **kwargs):
        try:
            fn(*args, **kwargs)
        except svc.ApiError as e:
            self.assertEqual(e.status, status, f"status {e.status} != {status}: {e.message}")
            self.assertEqual(e.code, code, f"code {e.code} != {code}: {e.message}")
            return e
        self.fail(f"expected ApiError {status}/{code}")

    # -- tests ------------------------------------------------------------
    def test_phase_requires_all_anchors_not_just_one_corner(self):
        r = self.roll("R1", w=16, h=16)
        # Order contains BOTH seam mates.  PA anchors run horizontally:
        #   S#1 at local (0,0), S#2 at local (1,0)  -> phase delta (+1, 0)
        # PB anchors run vertically:
        #   S#1 at local (0,0), S#2 at local (0,1)  -> phase delta (0, +1)
        svc.register_piece(self.conn, {
            "code": "PA", "cells": [[0, 0], [1, 0]], "orientations": [0],
            "anchors": [{"seam": "S", "seq": 1, "x": 0, "y": 0},
                        {"seam": "S", "seq": 2, "x": 1, "y": 0}]})
        svc.register_piece(self.conn, {
            "code": "PB", "cells": [[0, 0], [1, 0]], "orientations": [0],
            "anchors": [{"seam": "S", "seq": 1, "x": 0, "y": 0},
                        {"seam": "S", "seq": 2, "x": 0, "y": 1}]})
        o = svc.create_order(self.conn, {"code": "O-SEAM", "items": [
            {"piece_code": "PA"}, {"piece_code": "PB"}]})
        oid = o["order"]["id"]
        pa_id = next(i["id"] for i in o["items"] if i["piece_code"] == "PA")
        pb_id = next(i["id"] for i in o["items"] if i["piece_code"] == "PB")
        # PA at (2,2): S#1 sig=(2,2), S#2 sig=(3,2).
        self.assign(oid, pa_id, r["id"], ox=2, oy=2)
        # PB at (10,10): S#1 sig=(2,2) -- matches PA's S#1 (one corner!) --
        # but S#2 sig=(2,3) != PA's (3,2).  Must be rejected for all anchors.
        self.assertApiError(409, "phase_mismatch",
                            self.assign, oid, pb_id, r["id"], 10, 10)
        # PB remains unplaced; a geometry with matching anchor deltas is accepted.
        svc.register_piece(self.conn, {
            "code": "PBOK", "cells": [[0, 0], [1, 0]], "orientations": [0],
            "anchors": [{"seam": "S", "seq": 1, "x": 0, "y": 0},
                        {"seam": "S", "seq": 2, "x": 1, "y": 0}]})
        o2 = svc.create_order(self.conn, {"code": "O-SEAM2", "items": [
            {"piece_code": "PA"}, {"piece_code": "PBOK"}]})
        o2id = o2["order"]["id"]
        r2 = self.roll("R2")
        pa2_id = next(i["id"] for i in o2["items"] if i["piece_code"] == "PA")
        pbok_id = next(i["id"] for i in o2["items"] if i["piece_code"] == "PBOK")
        self.assign(o2id, pa2_id, r2["id"], ox=2, oy=2)
        # Same phase residues every 8 cells: PBOK at (2,10) matches both anchors
        # ((2,10)%8=(2,2), (3,10)%8=(3,2)), and its cells at y=10 don't overlap PA.
        res = self.assign(o2id, pbok_id, r2["id"], ox=2, oy=10)
        self.assertEqual(res["status"], "issued")

    def test_orientation_whitelist(self):
        r = self.roll("R")
        p = self.piece("P0", orientations=(0,))
        oid, iid = self.order_with("P0")
        self.assertApiError(409, "orientation_not_allowed",
                            self.assign, oid, iid, r["id"], 0, 0, 90)
        self.assign(oid, iid, r["id"], 0, 0, 0)

    def test_available_region_rects(self):
        r = self.roll("RR", w=10, h=10, region=[[2, 2, 6, 6]])
        p = self.piece("P1", cells=[[0, 0]])
        oid, iid = self.order_with("P1")
        self.assertApiError(409, "outside_available_region",
                            self.assign, oid, iid, r["id"], 0, 0)
        self.assign(oid, iid, r["id"], ox=2, oy=2)  # inside [2,6)x[2,6)

    def test_short_cut_invalidates_planned_placement_and_frees_cells(self):
        r = self.roll("RS", w=10, h=14)
        p = self.piece("PS", cells=[[0, 0], [1, 0], [0, 1]])
        oid, iid = self.order_with("PS")
        self.assign(oid, iid, r["id"], ox=0, oy=10)
        grid_before = svc.roll_grid(self.conn, r["id"])
        self.assertEqual(sum(1 for c in grid_before["cells"] if c["state"] == "occupied"), 3)
        res = svc.record_short_cut(self.conn, r["id"],
                                   {"y_from": 10, "note": "尾部短裁4格?"})
        self.assertEqual(len(res["invalidated"]), 1)
        self.assertEqual(res["invalidated"][0]["item_id"], iid)
        d = svc.get_order_detail(self.conn, oid)
        item = next(i for i in d["items"] if i["id"] == iid)
        self.assertEqual(item["status"], "unplaced")
        self.assertIsNone(item["current_placement"])
        grid_after = svc.roll_grid(self.conn, r["id"])
        self.assertEqual(sum(1 for c in grid_after["cells"] if c["state"] == "occupied"), 0)
        self.assertTrue(any(c["state"] == "blocked" and c["kind"] == "short_cut"
                            for c in grid_after["cells"]))

    def test_return_roll_blocked_when_it_has_cut_pieces(self):
        r = self.roll("RT")
        p = self.piece("PT")
        oid, iid = self.order_with("PT")
        self.assign(oid, iid, r["id"])
        svc.confirm_item(self.conn, iid, "裁剪师")
        self.assertApiError(409, "roll_has_cut_pieces",
                            svc.return_roll, self.conn, r["id"], {})
        # Roll is still active and its cut cells remain occupied.
        self.assertEqual(svc.get_roll_detail(self.conn, r["id"])["status"], "active")

    def test_return_uncut_roll_invalidates_plans_and_excludes_it(self):
        r2 = self.roll("RT2")
        self.piece("PT")
        oid2, iid2 = self.order_with("PT", code="O-RT2")
        self.assign(oid2, iid2, r2["id"])
        res = svc.return_roll(self.conn, r2["id"], {"note": "未剪退回"})
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["invalidated_plans"]), 1)
        d = svc.get_order_detail(self.conn, oid2)
        self.assertEqual(d["summary"]["unplaced"], 1)
        self.assertApiError(409, "roll_already_returned",
                            svc.return_roll, self.conn, r2["id"], {})
        # The returned roll is the only roll and is now excluded -> no plan.
        self.assertApiError(422, "no_feasible_plan", svc.plan_order, self.conn, oid2)
        grid = svc.roll_grid(self.conn, r2["id"])
        self.assertEqual(sum(1 for c in grid["cells"] if c["state"] == "occupied"), 0)

    def test_judge_cut_piece_unusable_keeps_cells_and_allows_replacement(self):
        r = self.roll("RJ", w=12, h=12)
        p = self.piece("PJ")
        oid, iid = self.order_with("PJ")
        a = self.assign(oid, iid, r["id"], 0, 0)
        pid = a["placements"][0]["placement_id"]
        # cannot judge a not-yet-cut piece
        self.assertApiError(409, "only_cut_piece_judgeable",
                            svc.judge_placement, self.conn, pid, "unusable")
        svc.confirm_item(self.conn, iid, "张")
        j = svc.judge_placement(self.conn, pid, "unusable", "裁片有疵无法配套")
        self.assertTrue(j["needs_replacement"])
        # Cut cells stay occupied forever.
        occ = self.conn.execute("SELECT COUNT(*) c FROM occupancy WHERE roll_id=?",
                               (r["id"],)).fetchone()["c"]
        self.assertEqual(occ, 2)
        d = svc.get_order_detail(self.conn, oid)
        item = next(i for i in d["items"] if i["id"] == iid)
        self.assertEqual(item["status"], "unplaced")
        self.assertEqual(item["history"][0]["status"], "rejected")
        # Re-plan picks a new slot (old (0,0)/(1,0) still occupied -> (2,0)).
        plan = svc.plan_order(self.conn, oid)
        newp = plan["placements"][0]
        self.assertEqual((newp["ox"], newp["oy"]), (2, 0))
        svc.confirm_item(self.conn, iid, "张")
        d = svc.get_order_detail(self.conn, oid)
        self.assertEqual(d["order"]["status"], "completed")
        occ = self.conn.execute("SELECT COUNT(*) c FROM occupancy WHERE roll_id=?",
                               (r["id"],)).fetchone()["c"]
        self.assertEqual(occ, 4)  # old cut + replacement cut, never recycled

    def test_defect_on_confirmed_piece_flags_and_judgement(self):
        r = self.roll("RD")
        p = self.piece("PD", cells=[[0, 0], [1, 0], [0, 1]])
        oid, iid = self.order_with("PD")
        self.assign(oid, iid, r["id"], 0, 0)
        svc.confirm_item(self.conn, iid, "王")
        rep = svc.report_defect(self.conn, r["id"],
                                {"cells": [[0, 0], [1, 0]], "note": "后报疵点"})
        self.assertEqual(len(rep["affected_confirmed"]), 1)
        self.assertEqual(rep["invalidated"], [])
        d = svc.get_order_detail(self.conn, oid)
        cut = d["cut_pieces"][0]
        self.assertEqual(cut["flag"], "defect_overlap")
        # Explicitly judge the cut piece usable -> clears flag, order stays completed.
        j = svc.judge_placement(self.conn, cut["placement_id"], "usable", "疵点在缝份外可用")
        self.assertTrue(j["ok"])
        d = svc.get_order_detail(self.conn, oid)
        self.assertEqual(d["cut_pieces"][0]["judgement"], "usable")
        self.assertEqual(d["cut_pieces"][0]["flag"], "")
        self.assertEqual(d["order"]["status"], "completed")

    def test_auto_plan_joint_phase_across_rolls(self):
        r1 = self.roll("R1", w=10, h=14, px=0, py=0)
        r2 = self.roll("R2", w=10, h=14, px=4, py=0)
        fl = self.piece("FL", cells=[[1, 0], [2, 0], [0, 1], [1, 1], [2, 1], [0, 2], [1, 2]],
                        orientations=(0, 180), side="left",
                        anchors=[{"seam": "CF", "seq": i, "x": 2, "y": i - 1} for i in (1, 2, 3)])
        fr = self.piece("FR", cells=[[1, 0], [0, 0], [0, 1], [1, 1], [2, 1], [2, 2], [1, 2]],
                        orientations=(0, 180), side="right",
                        anchors=[{"seam": "CF", "seq": i, "x": 0, "y": i - 1} for i in (1, 2, 3)])
        # Squeeze top-left with confirmed blocks like the walkthrough fixture.
        blk = self.piece("BLK", cells=[[x, y] for y in range(10) for x in range(10)])
        o0, i0 = self.order_with("BLK", "O0")
        self.assign(o0, i0, r1["id"], 0, 0)
        svc.confirm_item(self.conn, i0)
        o2, i2 = self.order_with("BLK", "O2")
        self.assign(o2, i2, r2["id"], 0, 0)
        svc.confirm_item(self.conn, i2)

        o1 = svc.create_order(self.conn, {"code": "O1", "items": [
            {"piece_code": "FL"}, {"piece_code": "FR"}]})
        oid = o1["order"]["id"]
        fl_id = next(i["id"] for i in o1["items"] if i["piece_code"] == "FL")
        fr_id = next(i["id"] for i in o1["items"] if i["piece_code"] == "FR")
        plan = svc.plan_order(self.conn, oid)
        pl_by_item = {p["item_id"]: p for p in plan["placements"]}
        flp, frp = pl_by_item[fl_id], pl_by_item[fr_id]
        self.assertEqual(flp["roll_code"], "R1")
        self.assertEqual(frp["roll_code"], "R2")
        for key in ("CF#1", "CF#2", "CF#3"):
            self.assertEqual(flp["anchor_sigs"][key], frp["anchor_sigs"][key])
        d = svc.get_order_detail(self.conn, oid)
        self.assertTrue(all(s["phase_matched"] for s in d["seam_checks"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
