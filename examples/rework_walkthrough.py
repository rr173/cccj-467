#!/usr/bin/env python3
"""本地端到端例子：已缝戏服的「换片返工」HTTP 全流程。

剧情（全部通过真实 HTTP 调用，每次运行使用全新临时数据库 + 临时端口）：
  1. 登记 4 个部位的裁片模板（外身 OUTER / 里衬 LINING / 袖口 CUFF / 下摆 HEM），
     以及裁剪台账里的实物编号（含已装原件 LIN-ORIG、两块可用备选 LIN-B/LIN-C、
     一块疵点待判定 LIN-D、一块纹样不符 LIN-BAD）。
  2. 登记一件「已经缝成」的戏服 CW-FENGPAO：4 部位、4 条缝、每条缝按穿着顺序
     配对的纹样锚点；里缝 LIN-SIDE 给两条可替代通路（从袖口 CUFF-L 进 / 从下摆
     HEM 进），LIN-HEM 只给「从下摆 HEM 进」。登记时后端核对部位、模板、实物、
     两侧实裁纹样；通路成环直接 400。
  3. 缝纫师指定 LINING 必须换，备选 [LIN-B, LIN-C, LIN-D]。返工单求解：
     最少拆缝 = 3（先拆外缝 HEM，再拆两条里缝），选 LIN-B；拆缝序列
     HEM -> LIN-HEM -> LIN-SIDE，复缝顺序相反（里缝先、外缝 HEM 最后）。
     对照：走袖口通路要拆 4 条，故下摆通路最优。
  4. 逐步回报：跳步被 409 拒绝；重复成功回报返回原结果（幂等）。
  5. 装完 LIN-B 后补报该实物疵点（待裁剪端判定）-> 下一步复缝被
     409 rework_continuation_blocked 拒绝，工单 blockers 说明阻碍；
     已完成的 5 步实绩全部保留。
  6. 换单 RW-002（部位不变，新备选 LIN-C）：从实际状态重排 —— 三条缝已开，
     0 次新拆缝；动作只剩 取下占着部位的 LIN-B -> 装 LIN-C -> 复缝 3 条。
     旧单 RW-001 变 superseded，其未办动作再回报被 409 拒绝。
  7. 4 线程并发回报同一个装片步骤：恰好 1 次执行、3 次原结果重放。
  8. 重启后端（同一数据库文件、新端口）后继续办完剩余复缝 -> 返工完成：
     所有指定部位换件、原实物其余不取下、所有接缝恢复且锚点全匹配。

运行：
    python3 examples/rework_walkthrough.py
可选：COSTUME_RW_KEEPDB=1 保留临时目录。
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import walkthrough as wt  # noqa: E402  (复用 ApiClient / start_server / check / section)

CHECKS: list[tuple[bool, str]] = []


def check(cond: bool, msg: str) -> None:
    CHECKS.append((bool(cond), msg))
    print(("  ✅ " if cond else "  ❌ ") + msg)


def j(obj) -> str:
    import json
    return json.dumps(obj, ensure_ascii=False, indent=2)


# ----------------------------------------------------------------- 戏服数据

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
LIN_KEYS = ["LIN-SIDE#1", "LIN-SIDE#2", "LIN-SIDE#3", "LIN-HEM#1"]
OUTER_KEYS = ["CUFF-L#1", "CUFF-L#2", "HEM#1", "HEM#2"] + LIN_KEYS
CUFF_KEYS = ["CUFF-L#1", "CUFF-L#2"]
HEM_KEYS = ["HEM#1", "HEM#2", "LIN-HEM#1"]


def anchors_payload(keys: list[str]) -> list[dict]:
    out = []
    for k in keys:
        seam, seq_s = k.split("#")
        seq = int(seq_s)
        x, y = COORDS[seam][seq]
        out.append({"id": k, "x": x, "y": y, "seam": seam, "seq": seq})
    return out


def sigs_for(keys: list[str]) -> dict:
    return {k: SIG[k] for k in keys}


def seam_pair(seam: str, seq: int) -> dict:
    return {"seq": seq,
            "a": {"seam": seam, "seq": seq}, "b": {"seam": seam, "seq": seq}}


COSTUME_BODY = {
    "code": "CW-FENGPAO",
    "name": "《凤袍》已缝成戏服·里衬待换",
    "note": "需换左/整体里衬；外缝 HEM/CUFF-L 是进入里缝的施工通路",
    "parts": [
        {"code": "OUTER", "name": "外层衣身", "piece_code": "RW-OUTER", "instance_code": "RW-OUT-1"},
        {"code": "LINING", "name": "里衬", "piece_code": "RW-LINING", "instance_code": "RW-LIN-ORIG"},
        {"code": "CUFF", "name": "左袖口克夫", "piece_code": "RW-CUFF", "instance_code": "RW-CUFF-1"},
        {"code": "HEM", "name": "下摆贴边", "piece_code": "RW-HEM", "instance_code": "RW-HEM-1"},
    ],
    "seams": [
        {"code": "CUFF-L", "name": "左袖口缝(外缝)", "a": "CUFF", "b": "OUTER",
         "anchors": [seam_pair("CUFF-L", 1), seam_pair("CUFF-L", 2)]},
        {"code": "HEM", "name": "下摆缝(外缝)", "a": "HEM", "b": "OUTER",
         "anchors": [seam_pair("HEM", 1), seam_pair("HEM", 2)]},
        {"code": "LIN-SIDE", "name": "里侧缝(内缝)", "a": "LINING", "b": "OUTER",
         "anchors": [seam_pair("LIN-SIDE", i) for i in (1, 2, 3)]},
        {"code": "LIN-HEM", "name": "里摆缝(内缝)", "a": "LINING", "b": "HEM",
         "anchors": [seam_pair("LIN-HEM", 1)]},
    ],
    "pathways": [
        {"seam": "LIN-SIDE",
         "routes": [["CUFF-L"], ["HEM"]],
         "labels": ["从左袖口进入：先拆 CUFF-L", "从下摆进入：先拆 HEM"]},
        {"seam": "LIN-HEM", "routes": [["HEM"]], "labels": ["从下摆进入：先拆 HEM"]},
    ],
}


def print_state_card(api: wt.ApiClient, oid: int, title: str) -> dict:
    st, od = api.call("GET", f"/api/rework/orders/{oid}")
    assert st == 200
    print(f"\n  —— {title}：工单 {od['order']['code']} ({od['order']['status']}) "
          f"进度 {od['progress']['done']}/{od['progress']['total']} ——")
    print("  当前实装:")
    for i in od["state"]["installations"]:
        print(f"    · {i['part_code']:<7} {i['part_name'] or '':<10} "
              f"模板={i['piece_code']:<10} 实物={i['instance_code'] or '（空）'} 状态={i['cut_status']}")
    print(f"  已拆接缝: {od['state']['open_seams'] or '（无）'}")
    print("  剩余动作:")
    for a in od["remaining_actions"]:
        print(f"    · 第{a['seq']}步 {a['kind']} -> {a['target']}"
              + (f" [{a['instance_code']}]" if a["instance_code"] else ""))
    if od["blockers"]:
        print("  阻塞原因:")
        for b in od["blockers"]:
            print(f"    ⚠ [{b.get('code')}] {b.get('message', '')}")
    return od


# ----------------------------------------------------------------- main

def run() -> int:
    keep = os.environ.get("COSTUME_RW_KEEPDB") == "1"
    tmp = Path(tempfile.mkdtemp(prefix="costume_rw_walk_"))
    db_path = tmp / "rework.db"
    proc = None
    try:
        proc, api, log_path = wt.start_server(db_path)

        wt.section("步骤 0  健康检查")
        st, health = api.call("GET", "/api/health")
        check(st == 200 and health["ok"], "HTTP 后端与 SQLite 就绪（含换片返工表）")

        # --------------------------------------------- 1. templates + physicals
        wt.section("步骤 1  登记裁片模板与「裁剪时生成的实物编号」台账")
        templates = [
            ("RW-OUTER", "外层衣身", OUTER_KEYS),
            ("RW-CUFF", "左袖口克夫", CUFF_KEYS),
            ("RW-HEM", "下摆贴边", HEM_KEYS),
            ("RW-LINING", "里衬", LIN_KEYS),
        ]
        for code, name, keys in templates:
            st, p = api.call("POST", "/api/pieces", {
                "code": code, "name": name,
                "cells": [[x, y] for x in range(5) for y in range(6)],
                "orientations": [0], "anchors": anchors_payload(keys)})
            check(st == 201 and p["code"] == code, f"裁片模板 {code} 已登记（{len(keys)} 个接缝锚点）")

        physicals = [
            ("RW-OUT-1", "RW-OUTER", OUTER_KEYS),
            ("RW-CUFF-1", "RW-CUFF", CUFF_KEYS),
            ("RW-HEM-1", "RW-HEM", HEM_KEYS),
            ("RW-LIN-ORIG", "RW-LINING", LIN_KEYS),   # 实际装在 LINING 的本轮原件
            ("RW-LIN-B", "RW-LINING", LIN_KEYS),      # 备选 1：纹样配套
            ("RW-LIN-C", "RW-LINING", LIN_KEYS),      # 备选 2：纹样配套（换单备用）
        ]
        for code, tpl, keys in physicals:
            st, cp = api.call("POST", "/api/rework/cut-pieces",
                              {"code": code, "piece_code": tpl, "anchor_sigs": sigs_for(keys),
                               "note": "裁剪车间实物吊牌"})
            check(st == 201 and cp["status"] == "cut", f"已裁实物 {code}（模板 {tpl}）入台账，实裁纹样已固定")
        # LIN-D：已裁但疵点待裁剪端判定；LIN-BAD：纹样不配套
        st, d = api.call("POST", "/api/rework/cut-pieces",
                         {"code": "RW-LIN-D", "piece_code": "RW-LINING",
                          "anchor_sigs": sigs_for(LIN_KEYS)})
        check(st == 201, "备选 RW-LIN-D 已登记")
        st, _ = api.call("POST", f"/api/rework/cut-pieces/RW-LIN-D/defects",
                         {"note": "验布发现一处纬疵，待裁剪端判定", "reporter": "仓库·赵库管"})
        check(st == 201 and _["status"] == "defect_pending", "RW-LIN-D 补报疵点 -> defect_pending（不能当新装片）")
        st, bad = api.call("POST", "/api/rework/cut-pieces", {
            "code": "RW-LIN-BAD", "piece_code": "RW-LINING",
            "anchor_sigs": {k: [8, 8, 9, 9] for k in LIN_KEYS}})
        check(st == 201, "纹样不配套的 RW-LIN-BAD 也在台账（求解时应被淘汰）")
        st, lst = api.call("GET", "/api/rework/cut-pieces")
        check(len(lst["cut_pieces"]) == 8, f"实物台账共 8 块（实际 {len(lst['cut_pieces'])}）")

        # --------------------------------------------- 2. cycle negative + costume
        wt.section("步骤 2  登记已缝好戏服：部位/实物/接缝锚点/施工通路（含成环拒绝）")
        cycle_body = json_loads(COSTUME_BODY)
        cycle_body["code"] = "CW-CYCLE-BAD"
        cycle_body["pathways"] = [
            {"seam": "LIN-SIDE", "routes": [["LIN-HEM"]]},
            {"seam": "LIN-HEM", "routes": [["LIN-SIDE"]]}]
        st, cyc = api.call("POST", "/api/rework/costumes", cycle_body, expect_error=True)
        check(st == 400 and cyc.get("error") == "pathway_cycle",
              f"通路依赖成环被拒绝（HTTP {st} {cyc.get('error')}）：{cyc.get('details', {}).get('cycle')}")

        st, cw = api.call("POST", "/api/rework/costumes", COSTUME_BODY)
        check(st == 201 and cw["costume"]["code"] == "CW-FENGPAO", "戏服 CW-FENGPAO 登记成功")
        mism = [p for s in cw["seams"] for p in s["anchor_pairs"] if not p["matched"]]
        check(not mism, "登记核对：4 条缝全部配对锚点的实裁纹样逐一匹配（部位/模板/实物一致）")
        by_code = {s["code"]: s for s in cw["seams"]}
        check(by_code["LIN-SIDE"]["accessible_now"] is False
              and by_code["LIN-SIDE"]["direct_operable"] is False,
              "里缝 LIN-SIDE 不能直接拆：两条通路的外缝均未打开")
        check(by_code["HEM"]["direct_operable"] is True and by_code["CUFF-L"]["direct_operable"] is True,
              "外缝 HEM / CUFF-L 无通路要求，可直接操作")
        print("  通路视图示例 LIN-SIDE：")
        print("  " + j(by_code["LIN-SIDE"]["pathways"]).replace("\n", "\n  "))

        # --------------------------------------------- 3. negative orders
        wt.section("步骤 3  下单前的阻碍核对：仍在装原件 / 纹样不配套 都不发布半张单")
        st, e1 = api.call("POST", "/api/rework/orders", {
            "costume_code": "CW-FENGPAO", "code": "RW-BAD-INSTALLED",
            "targets": [{"part": "LINING", "candidates": ["RW-LIN-ORIG"]}]}, expect_error=True)
        codes1 = [b.get("code") for b in e1.get("details", {}).get("blockers", [])]
        check(st == 422 and e1.get("error") == "no_rework_plan"
              and {"still_installed_at_target", "round_original_reuse"} & set(codes1),
              f"把仍在装的本轮原件当替换片 -> 422 阻碍 {codes1}")
        st, e2 = api.call("POST", "/api/rework/orders", {
            "costume_code": "CW-FENGPAO", "code": "RW-BAD-PATTERN",
            "targets": [{"part": "LINING", "candidates": ["RW-LIN-BAD"]}]}, expect_error=True)
        codes2 = [b.get("code") for b in e2.get("details", {}).get("blockers", [])]
        check(st == 422 and "pattern_mismatch" in codes2,
              "纹样不配套候选 -> 422 pattern_mismatch，逐锚点给出期望/实际签名")
        st, olist = api.call("GET", "/api/rework/orders")
        check(all(o["code"] not in ("RW-BAD-INSTALLED", "RW-BAD-PATTERN") for o in olist["orders"]),
              "两次无解均未发布返工单（orders 列表无半成品）")

        # --------------------------------------------- 4. publish RW-001
        wt.section("步骤 4  发布返工单 RW-001：最少拆缝方案（先拆外缝 HEM 才能换里片）")
        st, o1 = api.call("POST", "/api/rework/orders", {
            "costume_code": "CW-FENGPAO", "code": "RW-001",
            "targets": [{"part": "LINING",
                          "candidates": ["RW-LIN-B", "RW-LIN-C", "RW-LIN-D"]}]})
        check(st == 201 and o1["order"]["status"] == "effective", "RW-001 发布并生效")
        plan = o1["order"]["plan"]
        print("  选片与最少拆缝方案：")
        print("  " + j({k: plan[k] for k in ("unpick_count", "unpick_seams", "resew_seams", "assignment")}
                     ).replace("\n", "\n  "))
        check(plan["unpick_count"] == 3 and plan["unpick_seams"] == ["HEM", "LIN-HEM", "LIN-SIDE"],
              "拆缝动作最少=3，顺序 HEM(外缝) -> LIN-HEM -> LIN-SIDE（选下摆通路；袖口通路需 4 拆）")
        check(plan["assignment"] == {"LINING": "RW-LIN-B"},
              "联立核对后选定 RW-LIN-B（RW-LIN-D 因疵点待判定被淘汰，RW-LIN-C 为备选）")
        kinds = [(a["seq"], a["kind"], a["target"], a["instance_code"]) for a in o1["actions"]]
        check([k[1] for k in kinds] == ["unpick_seam", "unpick_seam", "unpick_seam",
                                        "remove_piece", "install_piece",
                                        "resew_seam", "resew_seam", "resew_seam"],
              "动作序列=3 拆缝 + 取原件 + 装 B + 3 复缝（共 8 步）")
        check(kinds[-1][2] == "HEM", "最外层外缝 HEM 最后复缝（里缝先复，保持通路）")
        rw1_id = o1["order"]["id"]
        round_id = o1["order"]["round_id"]

        # --------------------------------------------- 5. step enforcement + replay
        wt.section("步骤 5  逐步回报：跳步拒绝、成功重送幂等")
        st, bad_step = api.call("POST", f"/api/rework/orders/{rw1_id}/actions/2/complete",
                                {"reporter": "周师傅"}, expect_error=True)
        check(st == 409 and bad_step.get("error") == "step_out_of_order"
              and bad_step.get("details", {}).get("next_seq") == 1,
              "未完成第 1 步就回报第 2 步 -> 409 step_out_of_order(next_seq=1)")
        reports = {}
        for seq in range(1, 6):
            st, r = api.call("POST", f"/api/rework/orders/{rw1_id}/actions/{seq}/complete",
                             {"reporter": "周师傅", "report_id": f"rw1-report-{seq}",
                              "note": f"第{seq}步施工完成"})
            check(st == 200 and r["replayed"] is False, f"RW-001 第 {seq} 步（{r['report']['kind']}->{r['report']['target']}）成功")
            reports[seq] = r
        st, replay = api.call("POST", f"/api/rework/orders/{rw1_id}/actions/1/complete",
                              {"reporter": "周师傅", "report_id": "rw1-report-1"})
        check(st == 200 and replay["replayed"] is True
              and replay["report"]["result"] == reports[1]["report"]["result"],
              "第 1 步成功回报重送 -> 返回原结果、不再执行（幂等）")
        od = print_state_card(api, rw1_id, "RW-001 已完成 3 拆缝+取原件+装 B 后")
        check(od["state"]["open_seams"] == ["HEM", "LIN-HEM", "LIN-SIDE"],
              "查询区分当前实装：LINING 已装 RW-LIN-B；三条缝已拆")
        check(any(i["part_code"] == "LINING" and i["instance_code"] == "RW-LIN-B"
                  for i in od["state"]["installations"]),
              "新片 RW-LIN-B 已实际装上（列入工单不等于装上，逐步回报后才入账）")

        # --------------------------------------------- 6. problem mid-construction
        wt.section("步骤 6  施工中补报 RW-LIN-B 疵点：下一步被拒，实绩保留、阻塞可查")
        st, df = api.call("POST", "/api/rework/cut-pieces/RW-LIN-B/defects",
                          {"note": "装片后对光发现连片纬疵，提请裁剪端判定", "reporter": "周师傅"})
        check(st == 201 and df["status"] == "defect_pending", "在装替换片 RW-LIN-B 补报问题 -> defect_pending")
        st, blocked = api.call("POST", f"/api/rework/orders/{rw1_id}/actions/6/complete",
                               {"reporter": "周师傅"}, expect_error=True)
        check(st == 409 and blocked.get("error") == "rework_continuation_blocked",
              "继续复缝会恢复不合格戏服 -> 下一步 409 拒绝（动作不执行）")
        bcodes = [b.get("code") for b in blocked.get("details", {}).get("blockers", [])]
        check("installed_piece_unavailable" in bcodes, f"阻塞原因明确：{bcodes}")
        od = print_state_card(api, rw1_id, "RW-001 受阻（第 6 步待办）")
        check(od["progress"] == {"total": 8, "done": 5, "pending": 3},
              "已完成的 5 步实绩保留（done=5），第 6 步仍为 pending")
        check(od["remaining_actions"][0]["seq"] == 6 and od["blockers"],
              "查询给出剩余动作（第6步起）与阻塞原因")

        # --------------------------------------------- 7. reissue RW-002
        wt.section("步骤 7  换单 RW-002：部位不变、改用 RW-LIN-C，从实际状态重排")
        st, o2 = api.call("POST", f"/api/rework/rounds/{round_id}/reissue", {
            "code": "RW-002",
            "targets": [{"part": "LINING", "candidates": ["RW-LIN-C"]}],
            "note": "B 待判废，改用已配套的 C；已拆缝与已完成动作沿用"})
        check(st == 201 and o2["order"]["status"] == "effective"
              and o2["order"]["seq_in_round"] == 2, "换单 RW-002 生效（轮次内第 2 张单）")
        plan2 = o2["order"]["plan"]
        kinds2 = [(a["seq"], a["kind"], a["target"], a["instance_code"]) for a in o2["actions"]]
        print("  RW-002 动作序列：")
        for k in kinds2:
            print("    ", k)
        check(plan2["unpick_count"] == 0 and plan2["unpick_seams"] == [],
              "从当前实际状态起 0 次新拆缝（三条缝已开，实绩不凭空回退）")
        check([k[1] for k in kinds2] == ["remove_piece", "install_piece",
                                         "resew_seam", "resew_seam", "resew_seam"],
              "新单动作=取下仍占部位的不可用 B -> 装 C -> 复缝 3 条")
        check(kinds2[0][3] == "RW-LIN-B" and kinds2[1][3] == "RW-LIN-C",
              "不可用的 B 仍占着 LINING 实体部位，直到新单第 1 步实际取下")
        rw2_id = o2["order"]["id"]
        st, old_od = api.call("GET", f"/api/rework/orders/{rw1_id}")
        check(old_od["order"]["status"] == "superseded"
              and old_od["progress"]["done"] == 5 and old_od["progress"]["pending"] == 3,
              "旧单 RW-001 标记 superseded：5 步实绩保留，3 步未办动作失效")
        st, old_rep = api.call("POST", f"/api/rework/orders/{rw1_id}/actions/6/complete",
                               {"reporter": "周师傅"}, expect_error=True)
        check(st == 409 and old_rep.get("error") == "order_not_effective",
              "向已被取代的旧单回报未办动作 -> 409 order_not_effective")
        # 换单不能改部位集合
        st, changed = api.call("POST", f"/api/rework/rounds/{round_id}/reissue", {
            "targets": [{"part": "CUFF", "candidates": ["RW-CUFF-1"]}]}, expect_error=True)
        check(st == 400 and changed.get("error") == "reissue_targets_changed",
              "换单必须保持本轮指定换件部位不变（改部位需新开轮次）")

        # --------------------------------------------- 8. execute RW-002 + concurrency
        wt.section("步骤 8  办理 RW-002：取 B；4 线程并发回报同一装片步，结果一致")
        st, r21 = api.call("POST", f"/api/rework/orders/{rw2_id}/actions/1/complete",
                           {"reporter": "周师傅", "report_id": "rw2-report-1"})
        check(st == 200 and not r21["replayed"], "RW-002 第 1 步：实际取下 RW-LIN-B")

        barrier = threading.Barrier(4)
        conc_results: list[tuple[int, dict]] = []
        conc_lock = threading.Lock()

        def concurrent_install(i: int) -> None:
            barrier.wait()
            code, payload = api.call(
                "POST", f"/api/rework/orders/{rw2_id}/actions/2/complete",
                {"reporter": "周师傅", "report_id": f"conc-install-{i}"}, expect_error=True)
            with conc_lock:
                conc_results.append((code, payload))

        threads = [threading.Thread(target=concurrent_install, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        ok200 = [r for r in conc_results if r[0] == 200]
        real = [p for _, p in ok200 if not p.get("replayed")]
        replay = [p for _, p in ok200 if p.get("replayed")]
        check(len(conc_results) == 4 and len(ok200) == 4, "4 个并发回报均得到一致的 200 响应")
        check(len(real) == 1 and len(replay) == 3,
              f"同一装片步并发：恰好 1 次执行、3 次重放（实际执行 {len(real)}）")
        if real:
            original_result = real[0]["report"]["result"]
            check(all(p["report"]["result"] == original_result for _, p in ok200),
                  "所有并发回报返回同一原始结果（实物不会同时装两个部位）")
        st, od2 = api.call("GET", f"/api/rework/orders/{rw2_id}")
        lining = next(i for i in od2["state"]["installations"] if i["part_code"] == "LINING")
        check(lining["instance_code"] == "RW-LIN-C", "并发办理后 LINING 唯一实装 = RW-LIN-C")

        # --------------------------------------------- 9. restart persistence
        wt.section("步骤 9  重启后端（同一数据库、新端口）后继续办理剩余复缝")
        wt.stop_server(proc)
        proc = None
        proc2, api2, log_path2 = wt.start_server(db_path)
        proc = proc2
        api = api2
        st, od2r = api.call("GET", f"/api/rework/orders/{rw2_id}")
        check(st == 200 and od2r["order"]["status"] == "effective"
              and od2r["progress"] == {"total": 5, "done": 2, "pending": 3},
              "重启后工单与实绩可查：RW-002 已办 2 步、剩余 3 步")
        st, cw2 = api.call("GET", "/api/rework/costumes/CW-FENGPAO")
        check(cw2["open_seams"] == ["HEM", "LIN-HEM", "LIN-SIDE"],
              "重启后已拆接缝状态仍在（三条缝 open）")

        for seq in (3, 4, 5):
            st, r = api.call("POST", f"/api/rework/orders/{rw2_id}/actions/{seq}/complete",
                             {"reporter": "周师傅", "report_id": f"rw2-after-restart-{seq}"})
            check(st == 200 and not r["replayed"]
                  and r["report"]["kind"] == "resew_seam",
                  f"重启后第 {seq} 步复缝 {r['report']['target']} 成功")
        st, final_replay = api.call("POST", f"/api/rework/orders/{rw2_id}/actions/5/complete",
                                    {"report_id": "rw2-after-restart-5"})
        check(st == 200 and final_replay["replayed"] is True, "完工步重送仍幂等返回原结果")

        # --------------------------------------------- 10. final queries
        wt.section("步骤 10  完工查询：当前实装 / 已拆接缝 / 剩余动作 / 阻塞 / 完成判定")
        od = print_state_card(api, rw2_id, "RW-002 最终")
        check(od["completed"] is True and od["progress"] == {"total": 5, "done": 5, "pending": 0},
              "RW-002 全部动作实际完成")
        check(od["blockers"] == [], "无阻塞")
        st, cwfinal = api.call("GET", "/api/rework/costumes/CW-FENGPAO")
        check(cwfinal["costume"]["status"] == "reworked", "戏服状态 reworked（返工完成）")
        check(cwfinal["open_seams"] == [], "原有接缝全部恢复（无 open 缝）")
        inst = {i["part_code"]: i["instance_code"] for i in cwfinal["current_installation"]}
        check(inst == {"OUTER": "RW-OUT-1", "LINING": "RW-LIN-C",
                        "CUFF": "RW-CUFF-1", "HEM": "RW-HEM-1"},
              "最终实装：指定部位 LINING 换成 RW-LIN-C；其余部位原实物全部未取下")
        check(all(p["matched"] for s in cwfinal["seams"] for p in s["anchor_pairs"]),
              "全部接缝（含复缝）两侧对应锚点实裁纹样匹配")
        st, rounds = api.call("GET", f"/api/rework/rounds/{round_id}")
        check(rounds["status"] == "completed" and len(rounds["orders"]) == 2,
              "返工轮次 completed，轮次下保留 RW-001(superseded) 与 RW-002(completed) 两张单")
        st, ev = api.call("GET", "/api/events?limit=60")
        kinds = [e["kind"] for e in ev["events"]]
        for needed in ("rw_costume_registered", "rw_order_published", "rw_order_reissued",
                       "rw_cut_piece_defect", "rw_step_blocked", "rw_install_piece_done",
                       "rw_resew_seam_done", "rw_order_completed"):
            check(needed in kinds, f"审计事件已记录: {needed}")

        print("\n  本地 HTTP 用法速查（curl）：")
        print("""  # 登记实物 -> 登记戏服 -> 下单 -> 逐步回报 -> 换单
  curl -s -X POST $B/api/rework/cut-pieces -d '{"code":"RW-LIN-C","piece_code":"RW-LINING",
        "anchor_sigs":{"LIN-SIDE#1":[8,8,3,1],...}}' -H 'Content-Type: application/json'
  curl -s -X POST $B/api/rework/costumes -d @costume.json -H 'Content-Type: application/json'
  curl -s -X POST $B/api/rework/orders -d '{"costume_code":"CW-FENGPAO","targets":[{"part":"LINING",
        "candidates":["RW-LIN-B","RW-LIN-C"]}]}' -H 'Content-Type: application/json'
  curl -s -X POST $B/api/rework/orders/{id}/actions/1/complete -d '{"reporter":"周师傅"}' \
        -H 'Content-Type: application/json'
  curl -s -X POST $B/api/rework/rounds/{rid}/reissue -d '{"targets":[{"part":"LINING",
        "candidates":["RW-LIN-C"]}]}' -H 'Content-Type: application/json'
  curl -s http://$B/api/rework/orders/{id}      # 当前实装/已拆缝/剩余动作/阻塞""")

        if keep:
            print(f"\n  保留临时目录: {tmp}（日志 {log_path} / {log_path2}）")
        else:
            print(f"\n  临时数据库目录(可删): {tmp}")
    finally:
        if proc is not None:
            wt.stop_server(proc)

    failed = [m for ok, m in CHECKS if not ok]
    print("\n" + "#" * 78)
    print(f"# 换片返工例子完成：{len(CHECKS) - len(failed)}/{len(CHECKS)} 项断言通过")
    if failed:
        print("# 失败项：")
        for m in failed:
            print("  - " + m)
        print("#" * 78)
        return 1
    print("# 先拆外缝才能换内片 → 施工补报问题保留实绩 → 换备选片 → 重启续办 全流程走通 ✅")
    print("#" * 78)
    return 0


def json_loads(body: dict) -> dict:
    import json
    return json.loads(json.dumps(body, ensure_ascii=False))


if __name__ == "__main__":
    sys.exit(run())
