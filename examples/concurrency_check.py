#!/usr/bin/env python3
"""并发安全检查（真实 HTTP + 线程）。

验证两条硬性不变量：
  1. 不同裁单的裁剪师同时认领同一格时，SQLite occupancy 主键 + BEGIN IMMEDIATE
     串行化保证只有一个落点成功，其余收到 409，绝不超用同一格。
  2. 疵点补记与落点认领并发时，无论谁先提交，最终同一格不会被既标记疵点又
     被活跃落点占用；被疵点击中的未裁落点会被自动作废并释放。

运行: python3 examples/concurrency_check.py
"""
from __future__ import annotations

import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import walkthrough as wt  # noqa: E402  (复用 start_server / ApiClient)

FAILURES: list[str] = []


def check(cond: bool, msg: str) -> None:
    print(("  ✅ " if cond else "  ❌ ") + msg)
    if not cond:
        FAILURES.append(msg)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="costume_conc_"))
    db_path = tmp / "conc.db"
    proc, api, log_path = wt.start_server(db_path)
    try:
        # ------------------------------------------------------------ test 1
        print("\n" + "=" * 78)
        print("▌ 并发测试 1：6 张裁单同时认领同一布卷的同一组格子")
        print("=" * 78)
        st, roll = api.call("POST", "/api/rolls", {
            "code": "C-CONC", "width": 8, "length": 8,
            "repeat_x": 4, "repeat_y": 4, "phase_x": 0, "phase_y": 0})
        assert st == 201
        st, piece = api.call("POST", "/api/pieces", {
            "code": "DOMINO", "name": "两格条", "cells": [[0, 0], [1, 0]],
            "orientations": [0, 90, 180, 270]})
        assert st == 201

        n_orders = 6
        order_ids: list[int] = []
        item_ids: list[int] = []
        for i in range(n_orders):
            st, o = api.call("POST", "/api/orders", {
                "code": f"CONC-{i:02d}", "costume_name": f"并发单{i}",
                "items": [{"piece_code": "DOMINO"}]})
            assert st == 201, o
            order_ids.append(o["order"]["id"])
            item_ids.append(o["items"][0]["id"])

        barrier = threading.Barrier(n_orders)
        results: list[tuple[int, dict]] = []
        results_lock = threading.Lock()

        def claim(idx: int) -> None:
            barrier.wait()
            code, payload = api.call(
                "POST", f"/api/orders/{order_ids[idx]}/placements",
                {"assignments": [{"item_id": item_ids[idx], "roll_id": roll["id"],
                                  "orientation": 0, "ox": 0, "oy": 0}]},
                expect_error=True)
            with results_lock:
                results.append((code, payload))

        threads = [threading.Thread(target=claim, args=(i,)) for i in range(n_orders)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        ok = [r for r in results if r[0] == 201]
        conflicts = [r for r in results if r[0] == 409]
        server_errors = [r for r in results if r[0] >= 500]
        print(f"  结果: 成功 {len(ok)}  409冲突 {len(conflicts)}  5xx {len(server_errors)}")
        for code, payload in results:
            print(f"    HTTP {code} {payload.get('error', '')} {payload.get('message', '')}")
        check(len(ok) == 1, f"恰好 1 个并发认领成功（实际 {len(ok)}）")
        check(len(conflicts) == n_orders - 1, f"其余 {n_orders - 1} 个收到 409（实际 {len(conflicts)}）")
        check(not server_errors, "没有任何请求触发 500（主键冲突被业务层处理）")

        st, grid = api.call("GET", f"/api/rolls/{roll['id']}/grid")
        occupied = [c for c in grid["cells"] if c["state"] == "occupied"]
        check(len(occupied) == 2, f"网格中恰好 2 格被占用（实际 {len(occupied)}），无超用")
        check({(c["x"], c["y"]) for c in occupied} == {(0, 0), (1, 0)},
              "被占用的正是争议格 (0,0)/(1,0)")
        pids = {c["placement_id"] for c in occupied}
        check(len(pids) == 1, f"两格同属一个落点 {pids}")

        # ------------------------------------------------------------ test 2
        print("\n" + "=" * 78)
        print("▌ 并发测试 2：疵点补记 vs 落点认领（12 轮，每轮全新卷/单）")
        print("=" * 78)
        outcomes = {"placement_then_defect_invalidated": 0,
                    "defect_then_placement_blocked": 0, "other": 0}
        invariant_violations: list[str] = []
        rounds = 12
        for rnd in range(rounds):
            st, rr = api.call("POST", "/api/rolls", {
                "code": f"RACE-{rnd:02d}", "width": 6, "length": 6,
                "repeat_x": 3, "repeat_y": 3, "phase_x": 0, "phase_y": 0})
            assert st == 201
            st, oo = api.call("POST", "/api/orders", {
                "code": f"RACE-O-{rnd:02d}", "items": [{"piece_code": "DOMINO"}]})
            assert st == 201
            oid, iid, rid = oo["order"]["id"], oo["items"][0]["id"], rr["id"]
            bar = threading.Barrier(2)
            out: dict[str, tuple[int, dict]] = {}

            def do_defect() -> None:
                bar.wait()
                out["defect"] = api.call("POST", f"/api/rolls/{rid}/defects", {
                    "cells": [[0, 0], [1, 0]], "note": f"race {rnd}"}, expect_error=True)

            def do_place() -> None:
                bar.wait()
                out["place"] = api.call(
                    "POST", f"/api/orders/{oid}/placements",
                    {"assignments": [{"item_id": iid, "roll_id": rid,
                                      "orientation": 0, "ox": 0, "oy": 0}]},
                    expect_error=True)

            t1 = threading.Thread(target=do_defect)
            t2 = threading.Thread(target=do_place)
            t1.start(); t2.start(); t1.join(); t2.join()

            dc, dp = out["defect"]; pc, pp = out["place"]
            st, grid = api.call("GET", f"/api/rolls/{rid}/grid")
            race_cells = [(c["x"], c["y"]) for c in grid["cells"]
                          if (c["x"], c["y"]) in {(0, 0), (1, 0)}]
            states = {(c["x"], c["y"]): c["state"] for c in grid["cells"]
                      if (c["x"], c["y"]) in {(0, 0), (1, 0)}}
            occ = [c for c in grid["cells"] if c["state"] == "occupied"]
            blocked = [c for c in grid["cells"] if c["state"] == "blocked"]
            # Invariant: contested cells are never simultaneously occupied+active.
            if occ:
                invariant_violations.append(f"round {rnd}: occupancy exists after race: {occ}")
            if not all(states.get(k) == "blocked" for k in ((0, 0), (1, 0))):
                invariant_violations.append(f"round {rnd}: contested states={states}")
            if dc != 201:
                invariant_violations.append(f"round {rnd}: defect failed {dc} {dp}")
            if pc == 201:
                # Placement won the race; the defect workflow must have invalidated it.
                outcomes["placement_then_defect_invalidated"] += 1
                detail = wt.order_detail(api, oid) if hasattr(wt, "order_detail") else None
                st2, od = api.call("GET", f"/api/orders/{oid}")
                item = next(i for i in od["items"] if i["id"] == iid)
                if item["status"] != "unplaced":
                    invariant_violations.append(
                        f"round {rnd}: winning placement not invalidated, item={item['status']}")
                if len(occ) != 0:
                    invariant_violations.append(f"round {rnd}: invalidated placement cells still in occupancy")
            elif pc == 409 and pp.get("error") == "cell_blocked":
                outcomes["defect_then_placement_blocked"] += 1
            else:
                outcomes["other"] += 1
                invariant_violations.append(f"round {rnd}: unexpected placement result {pc} {pp}")
        print(f"  轮次分布: {outcomes}")
        check(not invariant_violations,
              f"12 轮疵点/认领并发均满足不变量（违规 {len(invariant_violations)} 条）")
        for v in invariant_violations[:10]:
            print("    ⚠", v)
        check(outcomes["placement_then_defect_invalidated"]
              + outcomes["defect_then_placement_blocked"] == rounds,
              "每轮都落在两种合法串行顺序之一")

        # ------------------------------------------------------------ stats
        st, stats = api.call("GET", "/api/stats")
        print("\n  最终库统计:", stats)
    finally:
        wt.stop_server(proc)

    print("\n" + "#" * 78)
    if FAILURES:
        print(f"# 并发检查失败 {len(FAILURES)} 项:")
        for m in FAILURES:
            print("  - " + m)
        print("#" * 78)
        return 1
    print("# 并发安全检查全部通过：同一格不会被超用，疵点竞态被正确串行化 ✅")
    print("#" * 78)
    return 0


if __name__ == "__main__":
    sys.exit(main())
