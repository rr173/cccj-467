#!/usr/bin/env python3
"""本地端到端例子：巡演剧组「演出用服预约 + 场馆间运输」HTTP 全流程。

剧情（全部通过真实 HTTP，每次运行使用全新临时数据库 + 临时端口，可复跑）：
   Act 1 两场共用运输：CW-KING 从 V1 出发，T-101(V1→V2,100→180) 供
         TOUR-A1 在 V2 [200,260) 演出；T-102(V2→V3,260→300) 在第一场结束
         整分钟发车，供 TOUR-A2 在 V3 [300,360)（到货恰逢开始）。两件预约共用
         同一戏服的一条连续行程，T-101 上同一戏服只占 1 件容量（待装清单聚合
         两个预约）。边界：开始前领用被拒、ETA 前实到被拒、重复装车幂等/
         一车一次、200 领用、260 装下一站、300 到货即领用。
  Act 2 取消中途演出 + 重启续办：CW-PRINCE 的 MID(V2) 与 FIN(V3) 共用
         T-201/T-202；时钟 380 取消未领用的 MID，系统重排保住 FIN 的整条链
         （U2 待装仍只服务 FIN）；400 装车 U1 后重启服务器（同一库、新端口），
         已发生的在途交接仍在，继续实到/装车/末场领用。
  Act 3 上站晚到，下一站不能凭旧计划领用：CW-QUEEN 的 L1 预计 760 到 V2 却
         未登记实到；780 上站 Q-UP 领用被拒（实物未到场 + 车逾期）；840 连接
         车 L2 装车核对失败（戏服仍在途、不在起运馆）；900 下站 Q-DOWN 开始，
         场馆领用再次被拒，预约查询显示缺口与两段阻碍（L1 逾期未到、L2 过发车
         窗口关闭）。随后登记 L1 实到(晚点) +  replacement L3 与新预约
         Q-RECOVER，事实恢复后经 L3 在 1000 成功领用。
  Act 4 真实 HTTP 并发：6 个预约抢容量 1 的同一车次恰好 1 成功 5 个 422；
         两个线程并发装同一车同一戏服恰好 1 次执行 + 1 次 409，清单一行。

运行：
    python3 examples/tour_walkthrough.py
可选：COSTUME_TOUR_KEEPDB=1 保留临时目录与 server.log。
一键：bash run_tour_demo.sh
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import walkthrough as wt  # noqa: E402  (ApiClient / start_server / stop_server)

CHECKS: list[tuple[bool, str]] = []


def check(cond: bool, msg: str) -> None:
    CHECKS.append((bool(cond), msg))
    print(("  ✅ " if cond else "  ❌ ") + msg)


def section(title: str) -> None:
    print("\n" + "=" * 80)
    print("▌ " + title)
    print("=" * 80)


def j(obj) -> str:
    import json
    return json.dumps(obj, ensure_ascii=False, indent=2)


def costume_body(code: str, home: str = "V1", *, mismatched: bool = False) -> dict:
    sig = [8, 8, 0, 0] if not mismatched else [8, 8, 1, 0]
    return {
        "code": code, "name": f"巡演戏服 {code}", "home_venue": home,
        "parts": [
            {"code": "BODY", "name": "衣身", "item_code": f"{code}-BODY"},
            {"code": "CROWN", "name": "冠冕", "item_code": f"{code}-CROWN"},
        ],
        "seams": [
            {"code": "S1", "name": "衣身-冠主缝", "part_a": "BODY", "part_b": "CROWN",
             "anchors": [{"seq": 1, "sig_a": [8, 8, 0, 0], "sig_b": sig}]},
        ],
    }


def print_reservation_card(api: wt.ApiClient, rid: int, title: str) -> dict:
    st, d = api.call("GET", f"/api/tour/reservations/{rid}")
    assert st == 200, d
    v = d["view"]
    print(f"\n  —— {title}：预约 {d['code']} @ {d['venue_code']} "
          f"[{d['start_minute']},{d['end_minute']}) 承诺={d['promised_costume']} "
          f"状态={d['status']}/{v['effective_status']} 健康={v['plan_health']} ——")
    print("  安排行程:")
    for l in v["itinerary_live"]:
        print(f"    · {l['code']} {l['origin']}→{l['dest']} "
              f"发车 {l['depart_at']} 预计到 {l['eta_at']} "
              f"[{l['leg_state']}{' 晚点' if l.get('late') else ''}]")
    if not v["itinerary_live"]:
        print("    · （无在途接驳腿：戏服已在预约场馆等待或行程已完成）")
    print(f"  实际位置: {j(v['location'])}")
    if v["blockers"]:
        print("  阻碍:")
        for b in v["blockers"]:
            print(f"    ⚠ [{b.get('code')}] {b.get('message', '')}")
    return d


def run() -> int:
    keep = os.environ.get("COSTUME_TOUR_KEEPDB") == "1"
    tmp = Path(tempfile.mkdtemp(prefix="costume_tour_walk_"))
    db_path = tmp / "tour.db"
    proc, api, log_path = wt.start_server(db_path)
    log_path2 = None
    try:
        st, health = api.call("GET", "/api/health")
        check(st == 200 and health["ok"], "HTTP 后端就绪（在现有后端上挂载 /api/tour/*）")

        section("步骤 1  登记巡演场馆与合格整件戏服（按实际装配/质量/纹样核对）")
        for code, name in [("V1", "驻地仓库馆"), ("V2", "星河剧院"), ("V3", "滨海大剧院")]:
            st, v = api.call("POST", "/api/tour/venues", {"code": code, "name": name})
            check(st == 201 and v["code"] == code, f"场馆 {code} {name} 已登记（初始在馆位置字典）")
        st, cw = api.call("POST", "/api/tour/costumes", costume_body("CW-KING"))
        check(st == 201 and cw["qualified"] is True,
              "CW-KING 登记：2 部位均有实物、主缝合好、锚点签名四元组全配套 -> qualified")
        st, bad = api.call("POST", "/api/tour/costumes", costume_body("CW-BAD", mismatched=True))
        check(st == 201 and bad["qualified"] is False
              and any(r["code"] == "pattern_not_matched" for r in bad["qualification_reasons"]),
              "纹样不配套的 CW-BAD 如实登记但 qualified=false（不能纳入安排）")
        st, clock = api.call("GET", "/api/tour/clock")
        check(clock["current_minute"] == 0, "业务时钟初始为整数分钟 0（现场操作一律用当前分钟）")

        # ============================================================ Act 1
        section("Act 1  两场共用一次调拨：CW-KING 连跑 V2 / V3（半开区间边界）")
        st, t1 = api.call("POST", "/api/tour/trucks", {
            "code": "T-101", "origin": "V1", "dest": "V2",
            "depart_at": 100, "eta_at": 180, "capacity": 1, "note": "国王戏服头程"})
        check(st == 201 and t1["id"], "单程车 T-101 V1→V2 发车100/预计到180/容量1")
        st, t2 = api.call("POST", "/api/tour/trucks", {
            "code": "T-102", "origin": "V2", "dest": "V3",
            "depart_at": 260, "eta_at": 300, "capacity": 1, "note": "接第一场结束时刻"})
        check(st == 201 and t2["id"], "单程车 T-102 V2→V3 发车260(=A1结束)/预计到300(=A2开始)")

        st, a1 = api.call("POST", "/api/tour/reservations", {
            "code": "TOUR-A1", "venue_code": "V2", "start_minute": 200, "end_minute": 260,
            "acceptable": ["CW-KING"]})
        check(st == 201 and a1["promised_costume"] == "CW-KING"
              and [l["code"] for l in a1["itinerary"]] == ["T-101"],
              "TOUR-A1 受理并锁定承诺戏服 CW-KING，安排 T-101 头程")
        a1_id = a1["id"]
        st, a2 = api.call("POST", "/api/tour/reservations", {
            "code": "TOUR-A2", "venue_code": "V3", "start_minute": 300, "end_minute": 360,
            "acceptable": ["CW-KING"]})
        check(st == 201 and a2["promised_costume"] == "CW-KING"
              and [l["code"] for l in a2["itinerary"]] == ["T-101", "T-102"],
              "TOUR-A2 锁定同一件 CW-KING，连续行程复用 T-101 并在 260 接 T-102")
        a2_id = a2["id"]

        st, t1d = api.call("GET", f"/api/tour/trucks/{t1['id']}")
        slot = t1d["pending_loads"][0] if t1d["pending_loads"] else {}
        check(t1d["pending_costume_count"] == 1 and slot.get("costume_code") == "CW-KING"
              and set(slot.get("reservation_codes", [])) == {"TOUR-A1", "TOUR-A2"}
              and t1d["capacity"] == 1,
              "车次查询：T-101 待装清单只有 CW-KING 一件，但聚合两场预约——共用运输车上只占一件")
        st, a2d = api.call("GET", f"/api/tour/reservations/{a2_id}")
        check(a2d["view"]["plan_health"] == "feasible"
              and a2d["view"]["remaining_legs"] == ["T-101", "T-102"],
              "预约查询显示承诺戏服、可行安排与剩余接驳")

        st, e = api.call("POST", f"/api/tour/reservations/{a1_id}/checkout",
                         {"reporter": "星河剧院"}, expect_error=True)
        check(st == 409 and e["error"] == "show_not_started",
              "时钟 0 时提前领用 A1 -> 409 show_not_started（只在预约开始分钟领用）")

        api.call("POST", "/api/tour/clock/advance", {"minutes": 100})  # -> 100
        st, load1 = api.call("POST", f"/api/tour/trucks/{t1['id']}/load", {
            "costumes": ["CW-KING"], "report_id": "A-LOAD-T1", "reporter": "库管·赵"})
        check(st == 200 and load1["truck"]["status"] == "dispatched"
              and [a["costume_code"] for a in load1["truck"]["actual_loads"]] == ["CW-KING"],
              "100 分（计划发车分钟）登记 T-101 实际装车 CW-KING，一车发出、清单固定")
        st, rep = api.call("POST", f"/api/tour/trucks/{t1['id']}/load", {
            "costumes": ["CW-KING"], "report_id": "A-LOAD-T1"})
        check(st == 200 and rep.get("replayed") is True, "同一装车回报重送 -> 幂等返回原结果")
        st, dup = api.call("POST", f"/api/tour/trucks/{t1['id']}/load", {
            "costumes": ["CW-KING"], "report_id": "A-LOAD-T1-DUP"}, expect_error=True)
        check(st == 409 and dup["error"] == "truck_already_dispatched",
              "一车只发一次：不同回报再装 -> 409 truck_already_dispatched（不能补装/改清单）")

        api.call("POST", "/api/tour/clock/advance", {"minutes": 70})  # -> 170
        st, early = api.call("POST", f"/api/tour/trucks/{t1['id']}/arrive", {}, expect_error=True)
        check(st == 409 and early["error"] == "arrival_before_eta",
              "170 < 预计到货 180：提前登记实到 -> 409 arrival_before_eta")
        api.call("POST", "/api/tour/clock/advance", {"minutes": 10})  # -> 180
        st, arr1 = api.call("POST", f"/api/tour/trucks/{t1['id']}/arrive", {})
        check(st == 200 and arr1["truck"]["status"] == "arrived" and arr1["late"] is False
              and arr1["truck"]["actual_arrive_at"] == 180,
              "180（=预计到货分钟）登记 T-101 实到 V2，准时")

        api.call("POST", "/api/tour/clock/advance", {"minutes": 20})  # -> 200 = A1 开始
        st, co1 = api.call("POST", f"/api/tour/reservations/{a1_id}/checkout",
                           {"reporter": "星河剧院·场务"})
        check(st == 200 and co1["reservation"]["status"] == "checked_out"
              and co1["checked_out_at"] == 200,
              "200 分 A1 开始且 T-101 已实到：场馆领用 CW-KING 成功，记账占用到 260")
        card1 = print_reservation_card(api, a1_id, "A1 已领用")
        check(card1["view"]["usage_state"] == "in_use"
              and card1["view"]["location"]["venue"] == "V2",
              "A1 记账后占用中：实物位置 V2（演出区间 [200,260)）")

        api.call("POST", "/api/tour/clock/advance", {"minutes": 60})  # -> 260 = A1 结束/T2 发车
        st, load2 = api.call("POST", f"/api/tour/trucks/{t2['id']}/load",
                             {"costumes": ["CW-KING"], "reporter": "库管·赵"})
        check(st == 200 and load2["truck"]["actual_depart_at"] == 260,
              "260（A1 半开区间结束整点 = T-102 发车整点）：CW-KING 可装往下站，边界连续")
        api.call("POST", "/api/tour/clock/advance", {"minutes": 40})  # -> 300 = T2 eta = A2 开始
        st, arr2 = api.call("POST", f"/api/tour/trucks/{t2['id']}/arrive", {})
        check(st == 200 and arr2["truck"]["actual_arrive_at"] == 300,
              "300 登记 T-102 实到 V3（到货恰逢 A2 开始）")
        st, co2 = api.call("POST", f"/api/tour/reservations/{a2_id}/checkout",
                           {"reporter": "滨海大剧院·场务"})
        check(st == 200 and co2["reservation"]["status"] == "checked_out",
              "300 分 A2 凭确实到场的 CW-KING 领用成功（不是凭旧计划）")
        card2 = print_reservation_card(api, a2_id, "A2 已领用")
        check(card2["view"]["usage_state"] == "in_use"
              and card2["view"]["location"]["venue"] == "V3"
              and card2["view"]["blockers"] == [],
              "A2 查询：承诺 CW-KING、已领用、位置 V3、无阻碍；两场共用运输全程走通")

        # ============================================================ Act 2
        section("Act 2  取消中途演出：共享运输段保住/替换；重启后从在途交接续办")
        st, cw2p = api.call("POST", "/api/tour/costumes", costume_body("CW-PRINCE"))
        check(st == 201 and cw2p["qualified"], "CW-PRINCE 登记合格（第二套戏服）")
        st, u1 = api.call("POST", "/api/tour/trucks", {
            "code": "T-201", "origin": "V1", "dest": "V2",
            "depart_at": 400, "eta_at": 470, "capacity": 1})
        st, u2 = api.call("POST", "/api/tour/trucks", {
            "code": "T-202", "origin": "V2", "dest": "V3",
            "depart_at": 550, "eta_at": 610, "capacity": 1})
        check(st == 201, "Act2 车次 T-201 / T-202 登记（时钟当前 300，均为未来车）")
        st, mid = api.call("POST", "/api/tour/reservations", {
            "code": "TOUR-MID", "venue_code": "V2", "start_minute": 490, "end_minute": 550,
            "acceptable": ["CW-PRINCE"]})
        check(st == 201 and [l["code"] for l in mid["itinerary"]] == ["T-201"],
              "中途场 TOUR-MID @V2[490,550) 锁定 CW-PRINCE -> T-201")
        mid_id = mid["id"]
        st, fin = api.call("POST", "/api/tour/reservations", {
            "code": "TOUR-FIN", "venue_code": "V3", "start_minute": 610, "end_minute": 670,
            "acceptable": ["CW-PRINCE"]})
        check(st == 201 and [l["code"] for l in fin["itinerary"]] == ["T-201", "T-202"],
              "末场 TOUR-FIN @V3[610,670) 的连续行程复用 T-201 并接 T-202（550=中场结束）")
        fin_id = fin["id"]
        st, u1d = api.call("GET", f"/api/tour/trucks/{u1['id']}")
        check(set(u1d["pending_loads"][0]["reservation_codes"]) == {"TOUR-MID", "TOUR-FIN"},
              "T-201 待装清单一件 CW-PRINCE 同时服务 MID/FIN（多场共用一次调拨只占一件）")

        api.call("POST", "/api/tour/clock/advance", {"minutes": 80})  # 300 -> 380
        st, canc = api.call("POST", f"/api/tour/reservations/{mid_id}/cancel",
                            {"reason": "主演突发故障，中途演出取消", "reporter": "舞监"})
        check(st == 200 and canc["reservation"]["status"] == "cancelled",
              "380 分（未领用）取消 TOUR-MID 成功；未领用预约可取消")
        st, canc2 = api.call("POST", f"/api/tour/reservations/{mid_id}/cancel", {})
        check(st == 200 and canc2.get("replayed") is True, "重复取消幂等返回")
        st, find = api.call("GET", f"/api/tour/reservations/{fin_id}")
        check([l["code"] for l in find["itinerary"]] == ["T-201", "T-202"]
              and find["promised_costume"] == "CW-PRINCE",
              "取消中场后：FIN 的承诺戏服不变、整条运输链仍在（联动重排保住依赖段）")
        st, u2d = api.call("GET", f"/api/tour/trucks/{u2['id']}")
        check([s["reservation_codes"] for s in u2d["pending_loads"]] == [["TOUR-FIN"]],
              "T-202 待装清单已只保留 TOUR-FIN（其他场不再依赖的运输不占待发运力）")

        api.call("POST", "/api/tour/clock/advance", {"minutes": 20})  # -> 400
        st, lu1 = api.call("POST", f"/api/tour/trucks/{u1['id']}/load",
                           {"costumes": ["CW-PRINCE"], "report_id": "B-LOAD-U1"})
        check(st == 200 and lu1["truck"]["status"] == "dispatched",
              "400 分 T-201 装车 CW-PRINCE（此时 MID 已取消，清单来自 FIN 的安排）")

        section("Act 2b  重启后端（同一 SQLite、新端口）：已发生的在途交接可继续")
        wt.stop_server(proc)
        proc = None
        proc, api, log_path2 = wt.start_server(db_path)
        st, clk = api.call("GET", "/api/tour/clock")
        check(st == 200 and clk["current_minute"] == 400, "重启后业务时钟仍为 400")
        st, u1r = api.call("GET", f"/api/tour/trucks/{u1['id']}")
        check(u1r["status"] == "dispatched"
              and [a["costume_code"] for a in u1r["actual_loads"]] == ["CW-PRINCE"]
              and u1r["actual_depart_at"] == 400,
              "重启后 T-201 已发车清单与装车事实仍在（从已发生交接继续）")
        st, finr = api.call("GET", f"/api/tour/reservations/{fin_id}")
        check(finr["status"] == "active" and finr["promised_costume"] == "CW-PRINCE"
              and [l["code"] for l in finr["view"]["itinerary_live"]] == ["T-201", "T-202"],
              "重启后 FIN 预约/承诺/行程可查，T-201 显示在途、T-202 待发")

        api.call("POST", "/api/tour/clock/advance", {"minutes": 70})  # -> 470
        st, au1 = api.call("POST", f"/api/tour/trucks/{u1['id']}/arrive", {})
        check(st == 200 and au1["truck"]["status"] == "arrived", "重启后续办：470 登记 T-201 实到 V2")
        api.call("POST", "/api/tour/clock/advance", {"minutes": 80})  # -> 550
        st, lu2 = api.call("POST", f"/api/tour/trucks/{u2['id']}/load",
                           {"costumes": ["CW-PRINCE"], "report_id": "B-LOAD-U2"})
        check(st == 200 and lu2["truck"]["actual_depart_at"] == 550, "550 分 T-202 在 V2 装车（FIN 链不断）")
        api.call("POST", "/api/tour/clock/advance", {"minutes": 60})  # -> 610
        api.call("POST", f"/api/tour/trucks/{u2['id']}/arrive", {})
        st, cofin = api.call("POST", f"/api/tour/reservations/{fin_id}/checkout",
                             {"reporter": "滨海大剧院·场务"})
        check(st == 200 and cofin["reservation"]["status"] == "checked_out",
              "610 分 FIN 领用成功：取消中途演出没有拖垮末场，共享运输被保住并执行到底")

        # ============================================================ Act 3
        section("Act 3  上站晚到：下一站不能凭旧计划领用；缺口可随事实恢复")
        st, cwq = api.call("POST", "/api/tour/costumes", costume_body("CW-QUEEN"))
        check(st == 201 and cwq["qualified"], "CW-QUEEN 登记合格")
        st, l1 = api.call("POST", "/api/tour/trucks", {
            "code": "T-301", "origin": "V1", "dest": "V2",
            "depart_at": 700, "eta_at": 760, "capacity": 1})
        st, l2 = api.call("POST", "/api/tour/trucks", {
            "code": "T-302", "origin": "V2", "dest": "V3",
            "depart_at": 840, "eta_at": 900, "capacity": 1})
        check(st == 201, "Act3 车次 T-301(700→760) / T-302(840→900) 登记")
        st, qup = api.call("POST", "/api/tour/reservations", {
            "code": "TOUR-UP", "venue_code": "V2", "start_minute": 780, "end_minute": 840,
            "acceptable": ["CW-QUEEN"]})
        qup_id = qup["id"]
        st, qdown = api.call("POST", "/api/tour/reservations", {
            "code": "TOUR-DOWN", "venue_code": "V3", "start_minute": 900, "end_minute": 960,
            "acceptable": ["CW-QUEEN"]})
        qdown_id = qdown["id"]
        check([l["code"] for l in qdown["itinerary"]] == ["T-301", "T-302"],
              "旧计划：DOWN 的行程是 T-301 到 V2 后 840 接 T-302、900 到 V3")

        api.call("POST", "/api/tour/clock/advance", {"minutes": 90})  # 610 -> 700
        st, ld1 = api.call("POST", f"/api/tour/trucks/{l1['id']}/load",
                           {"costumes": ["CW-QUEEN"], "report_id": "C-LOAD-L1"})
        check(st == 200, "700 分 T-301 装车 CW-QUEEN 发出")
        api.call("POST", "/api/tour/clock/advance", {"minutes": 60})  # -> 760（ETA，不实到）
        api.call("POST", "/api/tour/clock/advance", {"minutes": 20})  # -> 780 = UP 开始
        st, cup = api.call("POST", f"/api/tour/reservations/{qup_id}/checkout",
                           {"reporter": "星河剧院"}, expect_error=True)
        up_codes = {b.get("code") for b in cup.get("details", {}).get("view", {}).get("blockers", [])}
        check(st == 409 and cup["error"] == "costume_not_available_for_checkout"
              and {"costume_not_present", "truck_overdue_unarrived"} <= up_codes,
              f"780 上站领用被拒：T-301 已过预计 760 仍未实到，实物不在 V2（阻碍 {sorted(up_codes)}）")

        api.call("POST", "/api/tour/clock/advance", {"minutes": 60})  # -> 840（UP 结束/L2 发车）
        st, qup_get = api.call("GET", f"/api/tour/reservations/{qup_id}")
        check(qup_get["status"] == "missed", "840 过了 UP 开始分钟仍未领用 -> 记为错过")
        st, l2pend = api.call("GET", f"/api/tour/trucks/{l2['id']}")
        check(l2pend["window_state"] == "due_load"
              and [s["costume_code"] for s in l2pend["pending_loads"]] == ["CW-QUEEN"]
              and l2pend["pending_loads"][0]["reservation_codes"] == ["TOUR-DOWN"],
              "840 车次查询：T-302 正处发车分钟、待装清单仍列 CW-QUEEN（与现场核对同一安排）")
        st, loadl2 = api.call("POST", f"/api/tour/trucks/{l2['id']}/load",
                              {"costumes": ["CW-QUEEN"]}, expect_error=True)
        check(st == 409 and loadl2["error"] == "costume_not_at_origin"
              and loadl2["details"]["location"]["kind"] == "transit",
              "840 装 T-302 被拒：CW-QUEEN 仍在逾期未到的 T-301 上在途，确实不在起运馆 V2")
        card_down_840 = print_reservation_card(api, qdown_id, "DOWN 在 840 的缺口视图")
        check(card_down_840["view"]["plan_health"] == "gap"
              and card_down_840["view"]["remaining_legs"] == ["T-301", "T-302"],
              "DOWN 查询已显示缺口：剩余接驳两段与逾期阻碍（尚未到其开始分钟）")

        api.call("POST", "/api/tour/clock/advance", {"minutes": 60})  # -> 900 = DOWN 开始
        st, cdown = api.call("POST", f"/api/tour/reservations/{qdown_id}/checkout",
                             {"reporter": "滨海大剧院"}, expect_error=True)
        dv = cdown.get("details", {}).get("view", {})
        down_codes = {b.get("code") for b in dv.get("blockers", [])}
        check(st == 409 and cdown["error"] == "costume_not_available_for_checkout"
              and dv.get("plan_health") == "gap" and dv.get("ready_to_checkout") is False
              and {"costume_not_present", "leg_departure_closed"} <= down_codes,
              f"900 下站开始：不能凭旧计划 [T-301,T-302] 领用（阻碍 {sorted(down_codes)}）")
        print("  关键拒绝响应摘要：" + j({"error": cdown["error"], "blockers": dv["blockers"]})
              .replace("\n", "\n  "))

        section("Act 3b  事实恢复：补登 T-301 晚到 + 替补车 T-303 + 新预约成功兑现")
        st, arr_l1 = api.call("POST", f"/api/tour/trucks/{l1['id']}/arrive", {})
        check(st == 200 and arr_l1["late"] is True
              and arr_l1["truck"]["actual_arrive_at"] == 900
              and arr_l1["truck"]["status"] == "arrived",
              "900 补登 T-301 实到 V2：晚点 140 分钟（760→900），晚到事实入账")
        st, l3 = api.call("POST", "/api/tour/trucks", {
            "code": "T-303", "origin": "V2", "dest": "V3",
            "depart_at": 920, "eta_at": 990, "capacity": 1, "note": "晚到后的替补接驳"})
        check(st == 201, "登记替补车 T-303 V2→V3 920→990（未发车运力只用于可兑现场次）")
        st, qrec = api.call("POST", "/api/tour/reservations", {
            "code": "TOUR-RECOVER", "venue_code": "V3", "start_minute": 1000, "end_minute": 1060,
            "acceptable": ["CW-QUEEN"]})
        check(st == 201 and qrec["promised_costume"] == "CW-QUEEN"
              and [l["code"] for l in qrec["itinerary"]] == ["T-303"],
              "新预约 TOUR-RECOVER 在事实恢复后锁定 CW-QUEEN，安排 T-303（旧 DOWN 不再占用）")
        qrec_id = qrec["id"]
        api.call("POST", "/api/tour/clock/advance", {"minutes": 20})  # -> 920（DOWN 记错过）
        st, qd2 = api.call("GET", f"/api/tour/reservations/{qdown_id}")
        check(qd2["status"] == "missed", "旧 DOWN 超过开始分钟未领用 -> missed（缺口终态留痕）")
        st, ld3 = api.call("POST", f"/api/tour/trucks/{l3['id']}/load",
                           {"costumes": ["CW-QUEEN"], "report_id": "C-LOAD-L3"})
        check(st == 200, "920 T-303 在 V2 装车 CW-QUEEN（此时戏服确在 V2、合格、未被领用）")
        api.call("POST", "/api/tour/clock/advance", {"minutes": 70})  # -> 990
        api.call("POST", f"/api/tour/trucks/{l3['id']}/arrive", {})
        api.call("POST", "/api/tour/clock/advance", {"minutes": 10})  # -> 1000
        st, crec = api.call("POST", f"/api/tour/reservations/{qrec_id}/checkout", {})
        check(st == 200 and crec["reservation"]["status"] == "checked_out",
              "1000 恢复场 TOUR-RECOVER 凭 T-303 实到在 V3 领用成功：缺口随事实恢复")
        st, l2final = api.call("GET", f"/api/tour/trucks/{l2['id']}")
        check(l2final["status"] == "scheduled" and l2final["window_state"] == "departure_closed"
              and l2final["actual_costume_count"] == 0,
              "旧车 T-302 未发且过发车窗口：实际清单为空、状态 departure_closed（旧计划未被强制执行）")

        # ============================================================ Act 4
        section("Act 4  真实 HTTP 并发：6 预约抢 1 车容量 + 2 线程并发装车")
        for i in range(6):
            st, cc = api.call("POST", "/api/tour/costumes", costume_body(f"CC{i}"))
            check(st == 201 and cc["qualified"], f"并发戏服 CC{i} 登记合格")
        st, conc_truck = api.call("POST", "/api/tour/trucks", {
            "code": "T-CONC", "origin": "V1", "dest": "V2",
            "depart_at": 1100, "eta_at": 1180, "capacity": 1})
        check(st == 201, "并发场景车次 T-CONC 容量 1（时钟 1000，未来车）")
        barrier = threading.Barrier(6)
        conc_res: list[tuple[int, str]] = []
        lock = threading.Lock()

        def concurrent_reserve(i: int) -> None:
            barrier.wait()
            code, payload = api.call(
                "POST", "/api/tour/reservations", {
                    "code": f"CONC-R{i}", "venue_code": "V2",
                    "start_minute": 1200, "end_minute": 1260,
                    "acceptable": [f"CC{i}"]}, expect_error=True)
            with lock:
                conc_res.append((code, payload.get("code") or payload.get("error", "")))

        threads = [threading.Thread(target=concurrent_reserve, args=(i,)) for i in range(6)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=30)
        wins = [r for r in conc_res if r[0] == 201]
        losses = [r for r in conc_res if r[0] == 422 and r[1] == "no_tour_arrangement"]
        check(len(conc_res) == 6 and len(wins) == 1 and len(losses) == 5,
              f"6 个并发预约抢容量 1：恰好 1 个 201 成功锁定、5 个 422 no_tour_arrangement "
              f"（成功 {[w[1] for w in wins]}）")
        st, ct = api.call("GET", "/api/tour/trucks/T-CONC")
        winner_costume = ct["pending_loads"][0]["costume_code"] if ct["pending_loads"] else None
        check(ct["pending_costume_count"] == 1 and winner_costume in {f"CC{i}" for i in range(6)},
              f"车次待装清单唯一戏服 = 胜出预约的 {winner_costume}（受理顺序串行化的一致结果）")
        st, rlist = api.call("GET", "/api/tour/reservations")
        conc_codes = [r["code"] for r in rlist["reservations"] if r["code"].startswith("CONC-R")]
        check(len(conc_codes) == 1, f"并发失败的 5 个预约未落库（仅 {conc_codes}）")

        api.call("POST", "/api/tour/clock/advance", {"minutes": 100})  # -> 1100
        b2 = threading.Barrier(2)
        load_out: list[tuple[int, str]] = []

        def concurrent_load(report: str) -> None:
            b2.wait()
            code, payload = api.call(
                "POST", f"/api/tour/trucks/{conc_truck['id']}/load",
                {"costumes": [winner_costume], "report_id": report}, expect_error=True)
            load_out.append((code, payload.get("error", "")))

        t1 = threading.Thread(target=concurrent_load, args=("CONC-L-A",))
        t2 = threading.Thread(target=concurrent_load, args=("CONC-L-B",))
        t1.start(); t2.start(); t1.join(30); t2.join(30)
        load_ok = [r for r in load_out if r[0] == 200]
        load_busy = [r for r in load_out if r[0] == 409 and r[1] == "truck_already_dispatched"]
        check(len(load_out) == 2 and len(load_ok) == 1 and len(load_busy) == 1,
              "两个线程并发装车同一车：恰好 1 次执行、另 1 次 409 truck_already_dispatched")
        st, ct2 = api.call("GET", "/api/tour/trucks/T-CONC")
        check(ct2["status"] == "dispatched" and ct2["actual_costume_count"] == 1
              and [a["costume_code"] for a in ct2["actual_loads"]] == [winner_costume],
              "并发后一车只发一次、实际清单恰好一件（SQLite IMMEDIATE 串行 + 唯一清单兜底）")

        # ============================================================ audit + board
        section("步骤 5  审计事件与总览：所有关键交接可在 /api/events 追溯")
        st, ev = api.call("GET", "/api/events?limit=300")
        kinds = {e["kind"] for e in ev["events"]}
        for needed in ("tour_clock_advanced", "tour_venue_registered", "tour_costume_registered",
                       "tour_truck_registered", "tour_reservation_created",
                       "tour_truck_loaded", "tour_truck_arrived",
                       "tour_reservation_cancelled", "tour_costume_checked_out",
                       "tour_reservation_missed", "tour_plan_replanned"):
            check(needed in kinds, f"审计事件已记录: {needed}")
        st, board = api.call("GET", "/api/tour/overview")
        check(st == 200 and board["current_minute"] == 1100,
              f"总览板可读：clock={board['current_minute']} counts={j(board['counts'])}")
        print("\n  总览计数：" + j(board["counts"]))

        print("\n  本地 HTTP 用法速查（B=http://127.0.0.1:8791）：")
        print("""  # 场馆 -> 戏服(部位实物/接缝锚点) -> 车次(发车/预计到/容量)
  curl -s -X POST $B/api/tour/venues -d '{"code":"V2","name":"星河剧院"}' -H 'Content-Type: application/json'
  curl -s -X POST $B/api/tour/costumes -d @costume.json -H 'Content-Type: application/json'
  curl -s -X POST $B/api/tour/trucks -d '{"code":"T1","origin":"V1","dest":"V2",
        "depart_at":100,"eta_at":180,"capacity":1}' -H 'Content-Type: application/json'
  # 舞监预约（成功即锁定一件承诺戏服，返回权威 itinerary）
  curl -s -X POST $B/api/tour/reservations -d '{"code":"R1","venue_code":"V2",
        "start_minute":200,"end_minute":260,"acceptable":["CW-KING"]}' -H 'Content-Type: application/json'
  # 调度员推进整数业务分钟；库管在发车分钟装车、在预计到货后登记实到
  curl -s -X POST $B/api/tour/clock/advance -d '{"minutes":100}' -H 'Content-Type: application/json'
  curl -s -X POST $B/api/tour/trucks/1/load -d '{"costumes":["CW-KING"]}' -H 'Content-Type: application/json'
  curl -s -X POST $B/api/tour/trucks/1/arrive -d '{}' -H 'Content-Type: application/json'
  # 场馆只在开始分钟领用；查询承诺/兑现状态/剩余接驳/阻碍；车次查实际或待装清单
  curl -s -X POST $B/api/tour/reservations/1/checkout -d '{"reporter":"V2"}' -H 'Content-Type: application/json'
  curl -s $B/api/tour/reservations/1 | python3 -m json.tool
  curl -s $B/api/tour/trucks/1 | python3 -m json.tool
  curl -s -X POST $B/api/tour/reservations/1/cancel -d '{"reason":"取消"}' -H 'Content-Type: application/json'""")

        if keep:
            print(f"\n  保留临时目录: {tmp}（日志 {log_path} / {log_path2}）")
        else:
            print(f"\n  临时数据库目录(可删): {tmp}")
    finally:
        if proc is not None:
            wt.stop_server(proc)

    failed = [m for ok, m in CHECKS if not ok]
    print("\n" + "#" * 80)
    print(f"# 巡演用服例子完成：{len(CHECKS) - len(failed)}/{len(CHECKS)} 项断言通过")
    if failed:
        print("# 失败项：")
        for m in failed:
            print("  - " + m)
        print("#" * 80)
        return 1
    print("# 两场共用运输 → 取消中途演出+重启续办 → 晚到断链拒绝领用+恢复 → HTTP 并发 全流程走通 ✅")
    print("#" * 80)
    return 0


if __name__ == "__main__":
    sys.exit(run())
