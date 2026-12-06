#!/usr/bin/env python3
"""本地端到端例子：戏服工作室布卷排料后端 (Python + SQLite + HTTP)。

剧情（全部通过真实 HTTP 调用完成，每次运行使用全新临时数据库）：
  1. 登记两卷同纹样、不同起始相位的布卷 R1(相位0,0) / R2(相位4,0)，
     以及两卷已被旧裁单 O0/O2 实际裁下的 10x10 大裁片（多戏服共用卷、
     剪过的区域永久占用）。
  2. 版师提交左右前片 FL/FR（异形格、允许 0/180°、CF 拼缝各 3 个有序锚点）。
  3. 下单 O1 并调用自动排料：求解器给出跨卷落点 —— FL 在 R1、FR 在 R2，
     三个对应锚点的纹样相位全部一致（不是只对一个角）。
  4. 裁剪师按片确认 FR（R2 上的片被实际裁下，其纹样相位从此固定）。
  5. 仓库在 R1 上补记一处疵点，恰好覆盖 FL 尚未确认的落点 -> 该落点自动作废、
     格子释放、FL 回到待排；已裁的 FR 不受影响。
  6. 查单：返回实际裁片(FR)、可继续计划(空)、缺料约束（必须与 FR 的三个锚点
     相位同时一致；现有两卷均无可行落点）。再次续裁返回 422 缺料诊断。
  7. 补登新布卷 R3（周期 8x8，起始相位 2,2）-> 续裁成功，FL 落在 R3 且
     三个锚点相位与已裁 FR 完全一致 -> 按片确认 -> 裁单完成。

运行：
    python3 examples/walkthrough.py
可选：COSTUME_WALK_KEEPDB=1 保留临时数据库目录以便检查。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent / "costume_backend"

# ----------------------------------------------------------------- HTTP client

class ApiClient:
    def __init__(self, base: str):
        self.base = base.rstrip("/")

    def call(self, method: str, path: str, body=None, *, expect_error: bool = False):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={"Content-Type": "application/json; charset=utf-8"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8")
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = {"raw": raw}
            if expect_error:
                return e.code, payload
            raise RuntimeError(f"{method} {path} -> HTTP {e.code}: {json.dumps(payload, ensure_ascii=False)}")


# ----------------------------------------------------------------- tiny reporter

CHECKS: list[tuple[bool, str]] = []


def check(cond: bool, msg: str) -> None:
    CHECKS.append((bool(cond), msg))
    print(("  ✅ " if cond else "  ❌ ") + msg)


def section(title: str) -> None:
    print("\n" + "=" * 78)
    print("▌ " + title)
    print("=" * 78)


def j(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)


def start_server(db_path: Path) -> tuple[subprocess.Popen, ApiClient, Path]:
    log_path = db_path.parent / "server.log"
    log_f = open(log_path, "wb")
    proc = subprocess.Popen(
        [sys.executable, str(BACKEND_DIR / "server.py"),
         "--db", str(db_path), "--host", "127.0.0.1", "--port", "0"],
        stdout=subprocess.PIPE, stderr=log_f, cwd=str(BACKEND_DIR))
    port = None
    deadline = time.time() + 30
    while time.time() < deadline:
        line = proc.stdout.readline()  # type: ignore[union-attr]
        if not line:
            if proc.poll() is not None:
                raise RuntimeError(f"服务器提前退出，见 {log_path}")
            time.sleep(0.05)
            continue
        text = line.decode("utf-8", "replace").strip()
        if text.startswith("READY"):
            port = int(text.split()[1])
            break
    if port is None:
        proc.kill()
        raise RuntimeError(f"未能读取 READY 端口，见 {log_path}")
    api = ApiClient(f"http://127.0.0.1:{port}")
    for _ in range(100):
        try:
            status, health = api.call("GET", "/api/health")
            if status == 200 and health.get("ok"):
                break
        except Exception:
            time.sleep(0.1)
    else:
        raise RuntimeError("健康检查失败")
    print(f"  后端已启动: {api.base}  (db={db_path})")
    return proc, api, log_path


def stop_server(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


# ----------------------------------------------------------------- scenario data

BLOCK_CELLS = [[x, y] for y in range(10) for x in range(10)]

FL_CELLS = [[1, 0], [2, 0], [0, 1], [1, 1], [2, 1], [0, 2], [1, 2]]
FR_CELLS = [[1, 0], [0, 0], [0, 1], [1, 1], [2, 1], [2, 2], [1, 2]]
# CF 拼缝：3 个锚点按穿着时的接缝顺序编号 1..3（同一 seam 代码 + seq 对应）
FL_ANCHORS = [{"id": "fl-cf-1", "x": 2, "y": 0, "seam": "CF", "seq": 1},
              {"id": "fl-cf-2", "x": 2, "y": 1, "seam": "CF", "seq": 2},
              {"id": "fl-cf-3", "x": 2, "y": 2, "seam": "CF", "seq": 3}]
FR_ANCHORS = [{"id": "fr-cf-1", "x": 0, "y": 0, "seam": "CF", "seq": 1},
              {"id": "fr-cf-2", "x": 0, "y": 1, "seam": "CF", "seq": 2},
              {"id": "fr-cf-3", "x": 0, "y": 2, "seam": "CF", "seq": 3}]


def order_detail(api: ApiClient, oid: int) -> dict:
    status, data = api.call("GET", f"/api/orders/{oid}")
    assert status == 200
    return data


def print_order_report(api: ApiClient, oid: int, title: str) -> dict:
    d = order_detail(api, oid)
    print(f"\n  —— 查单 #{oid}《{d['order']['costume_name']}》状态={d['order']['status']} "
          f"汇总={d['summary']} ——")
    print("  实际裁下的片 (cut_pieces):")
    if not d["cut_pieces"]:
        print("    （暂无）")
    for c in d["cut_pieces"]:
        print(f"    · {c['instance_code']} [{c['piece_code']}] 卷 {c['roll_code']} "
              f"{c['orientation']}° 偏移{tuple(c['offset'])} 裁剪人={c['cutter']} "
              f"判定={c['judgement'] or '—'} 标记={c['flag'] or '—'}")
    print("  仍有效的计划落点 (active_plan):")
    if not d["active_plan"]:
        print("    （暂无 —— 存在待排片）")
    for p in d["active_plan"]:
        print(f"    · {p['instance_code']} [{p['piece_code']}] 卷 {p['roll_code']} "
              f"{p['orientation']}° 偏移{tuple(p['offset'])}")
    print("  拼缝相位审计 (seam_checks):")
    for s in d["seam_checks"]:
        sigs = {m["instance_code"]: m["sig"] for m in s["members"]}
        print(f"    · {s['anchor_key']}: matched={s['phase_matched']}  {sigs}")
    if d["shortages"]:
        print("  需要补布 / 待解决约束 (shortages):")
        for sh in d["shortages"]:
            print(f"    · 裁片 {sh['piece_code']} ({sh['piece_name']}) 原因={sh['need_fabric']['reason']}")
            print(f"      几何可行候选={sh['space_feasible_candidates']}  "
                  f"同时满足全部锚点相位的候选={sh['phase_feasible_candidates']}")
            for lk in sh["seam_locks"]:
                print(f"      锁 {lk['anchor_key']}: 必须与已裁 "
                      f"{lk['mate_item_id']}@卷{lk['mate_roll_code']} 的相位 "
                      f"{lk['required_sig']} 一致")
            print(f"      补布建议: {sh['need_fabric']['hint']}")
    return d


# ----------------------------------------------------------------- main scenario

def run() -> int:
    keep = os.environ.get("COSTUME_WALK_KEEPDB") == "1"
    tmp = Path(tempfile.mkdtemp(prefix="costume_walk_"))
    db_path = tmp / "walkthrough.db"
    proc = None
    failures_before = len(CHECKS)
    try:
        proc, api, log_path = start_server(db_path)

        section("步骤 0  健康检查")
        st, health = api.call("GET", "/api/health")
        print("  ", j(health["stats"]))
        check(st == 200 and health["ok"], "HTTP 后端与 SQLite 就绪")

        # ------------------------------------------------------------ 1. rolls
        section("步骤 1  登记布卷：整数网格 + 疵点位 + 经向 + 纹样周期/起始相位")
        st, r1 = api.call("POST", "/api/rolls", {
            "code": "R1-A", "name": "主纹卷·起始相位(0,0)",
            "width": 10, "length": 14, "warp_axis": "y",
            "repeat_x": 8, "repeat_y": 8,
            "phase_x": 0, "phase_y": 0})
        check(st == 201 and r1["id"] and r1["warp_axis"] == "y",
              "R1-A 登记成功 (10x14, 经向沿 y, 周期8x8, 相位0,0)")
        st, r2 = api.call("POST", "/api/rolls", {
            "code": "R2-B", "name": "同纹副卷·起始相位(4,0)",
            "width": 10, "length": 14, "repeat_x": 8, "repeat_y": 8,
            "phase_x": 4, "phase_y": 0})
        check(st == 201 and r2["id"], "R2-B 登记成功 (10x14, 周期8x8, 相位4,0) —— 第二种相位")
        st, r3_placeholder = api.call("GET", "/api/rolls")
        check(len(r3_placeholder["rolls"]) == 2, "布卷列表可查")

        # ------------------------------------------------------------ 2. pieces
        section("步骤 2  版师提交裁片：占用格 / 允许朝向 / 左右件 / 有序拼缝锚点")
        st, blk = api.call("POST", "/api/pieces", {
            "code": "BLOCK10", "name": "旧戏服大身方块", "cells": BLOCK_CELLS,
            "orientations": [0], "side": "none"})
        check(st == 201, "共用旧裁片 BLOCK10 (10x10=100 格) 已登记")
        st, fl = api.call("POST", "/api/pieces", {
            "code": "FL", "name": "新戏服左前片(异形)", "cells": FL_CELLS,
            "orientations": [0, 180], "side": "left", "pair_group": "CF-PAIR",
            "anchors": FL_ANCHORS})
        check(st == 201 and len(fl["anchors"]) == 3, "左前片 FL 已登记 (7 格, 允许0/180°, 3 个 CF 锚点)")
        st, fr = api.call("POST", "/api/pieces", {
            "code": "FR", "name": "新戏服右前片(异形)", "cells": FR_CELLS,
            "orientations": [0, 180], "side": "right", "pair_group": "CF-PAIR",
            "anchors": FR_ANCHORS})
        check(st == 201 and fr["side"] == "right", "右前片 FR 已登记（与 FL 左右配对）")

        # ------------------------------------------- 3. prior shared orders cut
        section("步骤 3  多件戏服共用卷：两张旧裁单 O0/O2 已发、已按片确认")
        st, o0 = api.call("POST", "/api/orders", {
            "code": "O0-OLD-A", "costume_name": "旧戏服·甲",
            "items": [{"piece_code": "BLOCK10"}]})
        o0id = o0["order"]["id"]
        check(st == 201 and o0["order"]["status"] == "open", "旧单 O0-OLD-A 已创建")
        st, a0 = api.call("POST", f"/api/orders/{o0id}/placements", {"assignments": [{
            "item_id": o0["items"][0]["id"], "roll_id": r1["id"],
            "orientation": 0, "ox": 0, "oy": 0}]})
        check(st == 201, "O0 的 BLOCK10 落点 R1-A(0,0) 校验通过")
        st, c0 = api.call("POST", f"/api/items/{o0['items'][0]['id']}/confirm",
                           {"cutter": "王裁剪"})
        check(st == 200 and c0["order_status"] == "completed", "O0 裁剪确认 -> R1 左上 10x10 区域永久裁下占用")

        st, o2 = api.call("POST", "/api/orders", {
            "code": "O2-OLD-B", "costume_name": "旧戏服·乙",
            "items": [{"piece_code": "BLOCK10"}]})
        o2id = o2["order"]["id"]
        st, a2 = api.call("POST", f"/api/orders/{o2id}/placements", {"assignments": [{
            "item_id": o2["items"][0]["id"], "roll_id": r2["id"],
            "orientation": 0, "ox": 0, "oy": 0}]})
        check(st == 201, "O2 的 BLOCK10 落点 R2-B(0,0) 校验通过（另一卷同样被旧单占用）")
        st, c2 = api.call("POST", f"/api/items/{o2['items'][0]['id']}/confirm",
                           {"cutter": "李裁剪"})
        check(st == 200 and c2["order_status"] == "completed", "O2 裁剪确认 -> R2 左上 10x10 区域永久裁下占用")

        st, g1 = api.call("GET", f"/api/rolls/{r1['id']}/grid")
        print("  R1-A 当前网格 (A=O0 已裁片, .=可排):")
        for line in g1["ascii"].splitlines():
            print("    |" + line)

        # ------------------------------------------------------------ 4. order O1
        section("步骤 4  下单 O1《云锦》并自动排料：跨两卷、三锚点全同相")
        st, o1 = api.call("POST", "/api/orders", {
            "code": "O1-NEW", "costume_name": "新戏服·云锦左右前片",
            "note": "CF 缝按 seq 1->3 同序对接",
            "items": [{"piece_code": "FL", "qty": 1}, {"piece_code": "FR", "qty": 1}]})
        o1id = o1["order"]["id"]
        check(st == 201, f"裁单 O1-NEW 已创建 (id={o1id})，尚未给落点时状态={o1['order']['status']}")

        st, plan = api.call("POST", f"/api/orders/{o1id}/plan", {})
        check(st == 200 and plan["ok"], "自动排料成功，给出各片落点")
        for p in plan["placements"]:
            print(f"    落点 {p['instance_code']} [{p['roll_code']}] "
                  f"朝向{p['orientation']}° 偏移({p['ox']},{p['oy']}) 格数={len(p['cells'])}")
            print(f"      锚点相位签名 {p['anchor_sigs']}")
        d = order_detail(api, o1id)
        fl_item = next(i for i in d["items"] if i["piece_code"] == "FL")
        fr_item = next(i for i in d["items"] if i["piece_code"] == "FR")
        check(fl_item["current_placement"]["roll_id"] == r1["id"], "FL 排在 R1-A（相位 0,0）")
        check(fr_item["current_placement"]["roll_id"] == r2["id"], "FR 排在 R2-B（相位 4,0）—— 跨两种相位")
        all_matched = all(s["phase_matched"] for s in d["seam_checks"]) and len(d["seam_checks"]) == 3
        check(all_matched, "CF 的 3 个对应锚点相位逐一一致（多锚点约束，非只对一角）")
        sigs_cf1 = {tuple(m["sig"]) for s in d["seam_checks"] if s["anchor_key"] == "CF#1"
                    for m in s["members"]}
        check(sigs_cf1 == {(8, 8, 2, 2)}, f"CF#1 共同相位签名={sigs_cf1}")
        check(d["order"]["status"] == "issued", "全部片有落点 -> 裁单状态 issued（已发裁单）")

        # ----------------------------------------------- 5. cutter confirms FR
        section("步骤 5  裁剪师按片确认：先裁 R2-B 上的 FR（实际裁下，纹样固定）")
        st, cf = api.call("POST", f"/api/items/{fr_item['id']}/confirm", {"cutter": "张裁剪"})
        check(st == 200 and not cf.get("already_confirmed"), "FR 按片确认成功")
        st, cf2 = api.call("POST", f"/api/items/{fr_item['id']}/confirm", {"cutter": "张裁剪"})
        check(st == 200 and cf2.get("already_confirmed") is True, "重复确认幂等，不会重复计裁")
        d = print_order_report(api, o1id, "确认 FR 后")
        check(d["summary"]["confirmed"] == 1 and d["summary"]["planned"] == 1,
              "查单：1 片实际裁下(FR)，1 片仍为计划(FL)")

        # ----------------------------------------------- 6. late defect
        section("步骤 6  仓库补记一处后报疵点（落在 R1-A 的 FL 未裁落点上）")
        fl_cells = fl_item["current_placement"]["cells"]
        st, defect = api.call("POST", f"/api/rolls/{r1['id']}/defects", {
            "cells": fl_cells,
            "note": "验布时发现连片纬疵一处，位置与 FL 计划落点重合",
            "reporter": "仓库·赵库管"})
        check(st == 201 and defect["defect_id"], f"疵点 #{defect['defect_id']} 已补记（{len(fl_cells)} 格）")
        check(len(defect["invalidated"]) == 1, "与疵点相交的 FL 计划落点被自动作废")
        check(defect["invalidated"][0]["item_id"] == fl_item["id"], "作废的正是 FL 落点")
        check(defect["affected_confirmed"] == [], "已裁的 FR 不在 R1，不受影响（剪过区域不回滚）")

        d = print_order_report(api, o1id, "疵点补记后查单")
        fl_now = next(i for i in d["items"] if i["piece_code"] == "FL")
        check(fl_now["status"] == "unplaced" and fl_now["current_placement"] is None,
              "FL 回到待排；其旧落点记录保留为 invalid")
        check(len(fl_now["history"]) >= 1 and fl_now["history"][0]["status"] == "invalid",
              "旧落点以 invalid 历史保留（旧裁单只继续使用仍成立的落点）")
        check(d["cut_pieces"][0]["piece_code"] == "FR", "实际裁片 FR 仍可继续配套使用")
        st, g1 = api.call("GET", f"/api/rolls/{r1['id']}/grid")
        print("  R1-A 网格 (A=O0已裁, #=后报疵点/FL旧位, .=可排):")
        for line in g1["ascii"].splitlines():
            print("    |" + line)

        # ----------------------------------------------- 7. shortage / replan fail
        section("步骤 7  缺料：用现有两卷重新排布 FL -> 被相位+容量约束拒绝 (HTTP 422)")
        st, fail = api.call("POST", f"/api/orders/{o1id}/plan", {}, expect_error=True)
        check(st == 422 and fail.get("error") == "no_feasible_plan",
              "续裁求解返回 422 no_feasible_plan（不能硬排）")
        fail_shortages = fail.get("details", {}).get("shortages", fail.get("shortages", []))
        sh = fail_shortages[0]
        print("  缺料诊断：")
        print("   ", j({k: sh[k] for k in
                        ("piece_code", "space_feasible_candidates",
                         "phase_feasible_candidates", "seam_locks", "need_fabric")}, ))
        check(sh["phase_feasible_candidates"] == 0,
              "没有任何现有落点能同时满足与已裁 FR 的 3 个锚点相位")
        check(any(rr["roll_code"] == "R1-A" for rr in sh["rolls_checked"])
              and any(rr["roll_code"] == "R2-B" for rr in sh["rolls_checked"]),
              "诊断逐卷给出了位置/占用统计，可据此补布")
        d = print_order_report(api, o1id, "缺料状态查单")
        check(len(d["shortages"]) == 1 and d["shortages"][0]["need_fabric"]["required_repeat"] == [[8, 8]],
              "查单明确给出需要补布的纹样周期约束 8x8")

        # ----------------------------------------------- 8. add roll + continue
        section("步骤 8  续裁：补登新布卷 R3-C（周期 8x8，第三种起始相位 2,2）并重排")
        st, r3 = api.call("POST", "/api/rolls", {
            "code": "R3-C", "name": "补布卷·起始相位(2,2)",
            "width": 12, "length": 14, "repeat_x": 8, "repeat_y": 8,
            "phase_x": 2, "phase_y": 2,
            "note": "为 O1-NEW 的 FL 补布"})
        check(st == 201, "补布 R3-C 登记成功（第三种相位 2,2）")
        st, plan2 = api.call("POST", f"/api/orders/{o1id}/plan", {})
        check(st == 200 and plan2["ok"] and len(plan2["placements"]) == 1,
              "续裁成功：FL 在 R3-C 获得新落点")
        new_fl = plan2["placements"][0]
        print(f"    FL 新落点: {new_fl['roll_code']} {new_fl['orientation']}° "
              f"偏移({new_fl['ox']},{new_fl['oy']})")
        print(f"      锚点相位 {new_fl['anchor_sigs']}")
        check(new_fl["roll_code"] == "R3-C", "FL 落在补布卷 R3-C")
        target = {f"CF#{i}": [8, 8, 2, i + 1] for i in (1, 2, 3)}
        check(new_fl["anchor_sigs"] == target,
              f"FL 新锚点相位与已裁 FR 完全一致 {target}（跨 R2(4,0) 与 R3(2,2) 两相位卷）")

        d = order_detail(api, o1id)
        fl_new_item = next(i for i in d["items"] if i["piece_code"] == "FL")
        st, cf3 = api.call("POST", f"/api/items/{fl_new_item['id']}/confirm",
                           {"cutter": "张裁剪"})
        check(st == 200 and cf3["order_status"] == "completed", "FL 按片确认 -> 整张裁单 completed")

        section("步骤 9  最终查单：实际裁片齐备、相位配套、无缺料")
        d = print_order_report(api, o1id, "O1-NEW 最终")
        check(d["order"]["status"] == "completed", "裁单状态 completed")
        check(d["summary"] == {"total": 2, "confirmed": 2, "planned": 0, "unplaced": 0},
              "两片均已实际裁下")
        check(all(s["phase_matched"] for s in d["seam_checks"]), "最终拼缝审计：3 个锚点全部同相")
        codes = sorted(c["roll_code"] for c in d["cut_pieces"])
        check(codes == ["R2-B", "R3-C"], f"实际裁片来自 {codes}（FR 用原卷、FL 用补布卷，旧 R1 疵点区未复用）")

        st, ev = api.call("GET", "/api/events?limit=30")
        kinds = [e["kind"] for e in ev["events"]]
        print("  审计事件流(近30条):", kinds)
        for needed in ("roll_registered", "piece_registered", "order_created",
                       "placements_assigned", "piece_confirmed", "defect_reported",
                       "order_planned", "plan_failed"):
            check(needed in kinds, f"审计事件已记录: {needed}")

        if keep:
            print(f"\n  保留临时目录: {tmp}")
        else:
            print(f"\n  临时数据库目录(可删): {tmp}")
        print(f"  服务器日志: {log_path}")
    finally:
        if proc is not None:
            stop_server(proc)

    failed = [m for ok, m in CHECKS if not ok]
    print("\n" + "#" * 78)
    print(f"# 例子完成：{len(CHECKS) - len(failed)}/{len(CHECKS)} 项断言通过")
    if failed:
        print("# 失败项：")
        for m in failed:
            print("  - " + m)
        print("#" * 78)
        return 1
    print("# 下单 -> 按片确认 -> 后报疵点 -> 缺料诊断 -> 补布续裁 全流程走通 ✅")
    print("#" * 78)
    return 0


if __name__ == "__main__":
    sys.exit(run())
