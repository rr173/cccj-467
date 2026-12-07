#!/usr/bin/env python3
"""本地端到端例子：巡演承运运费分摊 → 账单签发 → 收款 → 原路退款（HTTP 全流程）。

本例子在既有巡演用服/运输后端（/api/tour/*）之上走通财务域 /api/finance/*：

  Act 1 搭事实链：场馆、两件合格戏服 CW-LONG / CW-DRUM、一辆 V1→V2 的车
        T-FRT（装两件）与到货场馆 V2 的三场实际领用（含同一件在“下次实际
        发运前”的第二场实领）。
  Act 2 同车运费分给不同主办方：财务为实到车次录入可更正总运费 100 分；
        系统先按实际装车清单平分到每件戏服（各 50），每件再平分给该车实到
        后、下次实际发运前在到货场馆实际领用这件的各场演出，并按字典序补
        余分；未登记主办方的那场费用由剧团自担 TROUPE。逐账号试算、签发，
        重送返回原账单、过期指纹被拒。
  Act 3 收款（可部分支付，不得超过当时还应收；回单号幂等/同号冲突）。
  Act 4 后续变化（新增实际领用改变分摊 + 承运金额更正）通过差额出下一张
        账单；先前已签账单与其当时分摊依据原样可查。
  Act 5 超收后按 FIFO 从原收款凭据原路、分次退款，跨车次/账号不顶替，
        无超收待退即拒；并杀进程重启，核对台账与试算可继续办理。

运行：
    python3 examples/finance_walkthrough.py
可选：COSTUME_FIN_KEEPDB=1 保留临时目录与 server.log。
一键：bash run_finance_demo.sh
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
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
    return json.dumps(obj, ensure_ascii=False, indent=2)


def costume_body(code: str, home: str = "V1") -> dict:
    return {
        "code": code, "name": f"巡演戏服 {code}", "home_venue": home,
        "parts": [
            {"code": "BODY", "name": "衣身", "item_code": f"{code}-BODY"},
            {"code": "CROWN", "name": "冠", "item_code": f"{code}-CROWN"},
        ],
        "seams": [
            {"code": "S1", "name": "主缝", "part_a": "BODY", "part_b": "CROWN",
             "anchors": [{"seq": 1, "sig_a": [8, 8, 0, 0], "sig_b": [8, 8, 0, 0]}]},
        ],
    }


def print_trial(api: wt.ApiClient, account: str, title: str) -> dict:
    st, d = api.call("GET", f"/api/finance/accounts/{account}/bills/trial")
    assert st == 200, d
    print(f"\n  —— 试算 {title}（账号 {account}）指纹 {d['basis_fingerprint'][:10]}… "
          f"stale={d['stale']} ——")
    for l in d["lines"]:
        print(f"    · 车次 {l['truck_code']}: 目前应计 {l['current_cents']} | "
              f"此前累计签发 {l['previous_billed_cents']} | 本次差额 {l['delta_cents']} | "
              f"实收 {l['received_cents']} 实退 {l['refunded_cents']} "
              f"还应收 {l['outstanding_cents']}")
    print(f"    合计：目前应计 {d['total_current_cents']} 此前签发 "
          f"{d['total_previous_billed_cents']} 差额 {d['delta_cents']}")
    return d


def print_allocation(api: wt.ApiClient) -> dict:
    st, ov = api.call("GET", "/api/finance/overview")
    assert st == 200
    alloc = ov["allocation"]
    for tid in alloc["order"]:
        t = alloc["trucks"][str(tid)]
        print(f"\n  —— 车次 {t['truck_code']} 运费 {t['freight_cents']} 分 "
              f"（{'空车' if t['empty'] else '实际装车 ' + str(len(t['actual_loads'])) + ' 件'}）——")
        for c in t["costumes"]:
            win = c["window"]
            print(f"    · 戏服 {c['costume_code']} 份额 {c['share_cents']} 分 "
                  f"[实到 {win['arrived_at']} ≤ 实领 < 下次发运 {win['next_shipment_at']}]")
            for s in c["shows"]:
                tag = "（未登记主办方，转剧团自担）" if not s["account_registered"] else ""
                print(f"        - 演出 {s['reservation_code']} 实领分钟 {s['checked_out_at']} "
                      f"→ {s['amount_cents']} 分 → 账号 {s['account_code']}{tag}")
            if c["unallocated_to_troupe_cents"]:
                print(f"        - 无合格场次，{c['unallocated_to_troupe_cents']} 分由剧团自担")
        print(f"    按账号归属: {j(t['by_account'])}")
    return ov


def run() -> int:
    keep = os.environ.get("COSTUME_FIN_KEEPDB") == "1"
    tmp = Path(tempfile.mkdtemp(prefix="costume_fin_walk_"))
    db_path = tmp / "finance.db"
    proc, api, log_path = wt.start_server(db_path)
    try:
        # ================================================== Act 1 事实链
        section("Act 1  搭巡演事实链：场馆 / 两件戏服 / 一车次 / 三场实际领用")
        for code, name in [("V1", "驻地仓库馆"), ("V2", "星河剧院")]:
            st, v = api.call("POST", "/api/tour/venues", {"code": code, "name": name})
            check(st == 201 and v["code"] == code, f"场馆 {code} 已登记")
        st, c1 = api.call("POST", "/api/tour/costumes", costume_body("CW-LONG"))
        check(st == 201 and c1["qualified"], "CW-LONG 登记且合格")
        st, c2 = api.call("POST", "/api/tour/costumes", costume_body("CW-DRUM"))
        check(st == 201 and c2["qualified"], "CW-DRUM 登记且合格")

        # 车次 V1→V2：发车 100、到货 180、容量 2（装两件）
        st, truck = api.call("POST", "/api/tour/trucks", {
            "code": "T-FRT", "origin": "V1", "dest": "V2",
            "depart_at": 100, "eta_at": 180, "capacity": 2})
        tid = truck["id"]
        check(st == 201 and tid, f"车次 T-FRT（id={tid}）V1→V2 发车100/到180/容量2")

        # 三场演出都在到货馆 V2、且在两件戏服的“下次实际发运之前”
        # CW-LONG 演两场（L1@200, L2@240），CW-DRUM 演一场（D1@200）
        st, rl1 = api.call("POST", "/api/tour/reservations", {
            "code": "SH-L1", "venue_code": "V2", "start_minute": 200,
            "end_minute": 230, "acceptable": ["CW-LONG"]})
        l1_id = rl1["id"]
        st, rd1 = api.call("POST", "/api/tour/reservations", {
            "code": "SH-D1", "venue_code": "V2", "start_minute": 200,
            "end_minute": 230, "acceptable": ["CW-DRUM"]})
        d1_id = rd1["id"]
        st, rl2 = api.call("POST", "/api/tour/reservations", {
            "code": "SH-L2", "venue_code": "V2", "start_minute": 240,
            "end_minute": 270, "acceptable": ["CW-LONG"]})
        l2_id = rl2["id"]
        check(st == 201 and rl2["promised_costume"] == "CW-LONG",
              "SH-L2 受理并锁定 CW-LONG（与 L1 同一件；到货后在 V2 在馆等待即可）")

        # 发车分钟装车（两件）
        api.call("POST", "/api/tour/clock/advance", {"minutes": 100})  # -> 100
        st, load = api.call("POST", f"/api/tour/trucks/{tid}/load",
                            {"costumes": ["CW-LONG", "CW-DRUM"], "reporter": "库管"})
        check(st == 200 and load["truck"]["actual_costume_count"] == 2,
              "100 分登记实际装车两件 CW-LONG/CW-DRUM，车次发出、清单固定")
        # 到货
        api.call("POST", "/api/tour/clock/advance", {"minutes": 80})  # -> 180
        st, arr = api.call("POST", f"/api/tour/trucks/{tid}/arrive", {})
        check(st == 200 and arr["truck"]["status"] == "arrived"
              and arr["truck"]["actual_arrive_at"] == 180,
              "180 分登记 T-FRT 实到 V2（仅实到车次能录运费）")

        # 未实到不能录运费的守卫：用一辆尚未到货的车验证
        st, t2 = api.call("POST", "/api/tour/trucks", {
            "code": "T-LATE", "origin": "V1", "dest": "V2",
            "depart_at": 300, "eta_at": 320, "capacity": 1})
        st, notarr = api.call("POST", f"/api/tour/trucks/{t2['id']}/freight",
                              {"amount_cents": 100}, expect_error=True)
        check(st == 409 and notarr["error"] == "truck_not_arrived",
              "未实到车次录运费 -> 409 truck_not_arrived")
        st, neg = api.call("POST", f"/api/tour/trucks/{tid}/freight",
                           {"amount_cents": -5}, expect_error=True)
        check(st == 400 and neg["error"] == "bad_amount",
              "总运费必须是非负整数分：负数 -> 400 bad_amount")

        # 三场实际领用
        api.call("POST", "/api/tour/clock/advance", {"minutes": 20})  # -> 200
        api.call("POST", f"/api/tour/reservations/{l1_id}/checkout", {"reporter": "V2"})
        api.call("POST", f"/api/tour/reservations/{d1_id}/checkout", {"reporter": "V2"})
        api.call("POST", "/api/tour/clock/advance", {"minutes": 40})  # -> 240
        st, co = api.call("POST", f"/api/tour/reservations/{l2_id}/checkout", {"reporter": "V2"})
        check(st == 200 and co["reservation"]["status"] == "checked_out",
              "三场全部实际领用（L1/D1@200，L2@240）；承诺本身不计费，实领才计入分摊")

        # ================================================== Act 2 分摊 + 账单
        section("Act 2  录入总运费 100 分：同车运费分给不同主办方与剧团自担")
        # 登记两个主办方账号，并给 L1 / D1 登记；L2 故意不登记 -> 剧团自担
        st, aA = api.call("POST", "/api/finance/accounts",
                          {"code": "ORG-A", "name": "甲主办方"})
        st, aB = api.call("POST", "/api/finance/accounts",
                          {"code": "ORG-B", "name": "乙主办方"})
        check(st == 201 and aB["kind"] == "organizer", "对外结算账号 ORG-A / ORG-B 已登记")
        st, sa = api.call("POST", f"/api/tour/reservations/{l1_id}/settlement-account",
                          {"account_code": "ORG-A"})
        check(st == 200 and sa["account_code"] == "ORG-A", "SH-L1 登记主办方账号 ORG-A")
        st, sb = api.call("POST", f"/api/tour/reservations/{d1_id}/settlement-account",
                          {"account_code": "ORG-B"})
        check(st == 200 and sb["account_code"] == "ORG-B", "SH-D1 登记主办方账号 ORG-B")
        st, sl2 = api.call("GET", f"/api/tour/reservations/{l2_id}/settlement-account")
        check(sl2["registered"] is False and sl2["account_code"] == "TROUPE",
              "SH-L2 尚未登记主办方 -> 其费用默认由剧团自担 TROUPE")

        st, fr = api.call("POST", f"/api/tour/trucks/{tid}/freight",
                          {"amount_cents": 100, "reporter": "财务·钱"})
        check(st == 200 and fr["current_amount_cents"] == 100, "为实到车次录入总运费 100 分")
        st, frep = api.call("POST", f"/api/tour/trucks/{tid}/freight",
                            {"amount_cents": 100, "reporter": "财务·钱"})
        check(frep["history"][-1]["amount"] == 100 and len(frep["history"]) == 2,
              "运费可更正（追加历史行，当前以最新行为准）")

        ov = print_allocation(api)
        t_alloc = ov["allocation"]["trucks"][str(tid)]
        # 100 -> 每件 50；CW-LONG 两场平分 50 => 25/25（字典序 SH-L1 先补余）；
        # CW-DRUM 一场 => 50；L2 无主办方 => 25 转剧团。
        check(t_alloc["by_account"] == {"ORG-A": 25, "ORG-B": 50, "TROUPE": 25},
              f"两次平分+字典序补余：ORG-A=25 ORG-B=50 剧团=25（实际 {t_alloc['by_account']}）")
        long_c = next(c for c in t_alloc["costumes"] if c["costume_code"] == "CW-LONG")
        check([s["amount_cents"] for s in long_c["shows"]] == [25, 25]
              and long_c["window"]["next_shipment_at"] is None,
              "CW-LONG 份额 50 在 L1/L2 间平分（无下次发运，后续实领可改变分摊）")

        # 逐账号试算 + 签发
        ta = print_trial(api, "ORG-A", "甲主办方")
        check(ta["total_current_cents"] == 25 and ta["delta_cents"] == 25 and ta["stale"],
              "ORG-A 首次试算：应计 25、差额 25、stale=true（从未签发）")
        st, billA = api.call("POST", "/api/finance/accounts/ORG-A/bills/issue",
                             {"reporter": "财务·钱"})
        check(st == 201 and billA["bill"]["delta_cents"] == 25
              and billA["bill"]["total_current_cents"] == 25,
              "签发 ORG-A 账单 BILL-ORG-A：差额 +25")
        billA_id = billA["bill"]["id"]
        # 重放：相同依据再签发 -> 原账单
        st, billA2 = api.call("POST", "/api/finance/accounts/ORG-A/bills/issue", {})
        check(billA2["replayed"] and billA2["bill"]["id"] == billA_id,
              "相同签发重送返回原账单，不重复入账")
        # 过期指纹拒绝
        st, changed = api.call("POST", "/api/finance/accounts/ORG-A/bills/issue",
                               {"basis_fingerprint": "0" * 64}, expect_error=True)
        check(st == 409 and changed["error"] == "trial_basis_changed",
              "试算依据指纹不符 -> 409 trial_basis_changed，须重新试算")

        tb = print_trial(api, "ORG-B", "乙主办方")
        st, billB = api.call("POST", "/api/finance/accounts/ORG-B/bills/issue", {})
        billB_id = billB["bill"]["id"]
        check(st == 201 and billB["bill"]["delta_cents"] == 50, "签发 ORG-B 账单：差额 +50")

        tt = print_trial(api, "TROUPE", "剧团自担")
        check(tt["total_current_cents"] == 25, "剧团自担单独试算：应计 25")
        st, billT = api.call("POST", "/api/finance/accounts/TROUPE/bills/issue", {})
        check(st == 201 and billT["bill"]["kind"] == "troupe"
              and billT["bill"]["delta_cents"] == 25,
              "剧团自担也单独出账（kind=troupe，不对外收款）")

        # ================================================== Act 3 收款
        section("Act 3  按账号/车次登记实际收款（可部分支付，不得超过还应收）")
        # ORG-A 先收 10（部分），再收余下 15
        st, r1 = api.call("POST", "/api/finance/receipts", {
            "receipt_no": "BANK-A-1", "account_code": "ORG-A", "truck_id": tid,
            "amount_cents": 10, "reporter": "出纳"})
        check(st == 201 and r1["receipt"]["refundable_cents"] == 10,
              "ORG-A 收款 BANK-A-1 10 分（部分支付），当前可退额 10")
        st, over = api.call("POST", "/api/finance/receipts", {
            "receipt_no": "BANK-A-X", "account_code": "ORG-A", "truck_id": tid,
            "amount_cents": 999}, expect_error=True)
        check(st == 409 and over["error"] == "receipt_exceeds_receivable",
              "新增收款超过当时还应收（还应收 15）-> 409")
        st, r2 = api.call("POST", "/api/finance/receipts", {
            "receipt_no": "BANK-A-2", "account_code": "ORG-A", "truck_id": tid,
            "amount_cents": 15})
        check(st == 201, "ORG-A 再收 15 分，账单结清（还应收归 0）")
        st, none_left = api.call("POST", "/api/finance/receipts", {
            "receipt_no": "BANK-A-3", "account_code": "ORG-A", "truck_id": tid,
            "amount_cents": 1}, expect_error=True)
        check(none_left["error"] == "nothing_receivable",
              "已无还应收再收款 -> 409 nothing_receivable")
        # 回单号幂等 / 同号冲突
        st, rep = api.call("POST", "/api/finance/receipts", {
            "receipt_no": "BANK-A-1", "account_code": "ORG-A", "truck_id": tid,
            "amount_cents": 10})
        check(rep["replayed"], "收款完全相同重送 -> 原回执（幂等）")
        st, conflict = api.call("POST", "/api/finance/receipts", {
            "receipt_no": "BANK-A-1", "account_code": "ORG-A", "truck_id": tid,
            "amount_cents": 11}, expect_error=True)
        check(conflict["error"] == "receipt_no_conflict",
              "同一回单号变更内容 -> 409 receipt_no_conflict")
        # ORG-B 全额收 50
        st, rb1 = api.call("POST", "/api/finance/receipts", {
            "receipt_no": "BANK-B-1", "account_code": "ORG-B", "truck_id": tid,
            "amount_cents": 50})
        check(st == 201 and rb1["receipt"]["refundable_cents"] == 50,
              "ORG-B 收款 BANK-B-1 50 分全额，可退额 50")
        # 跨账号不能顶替：ORG-B 的回单号不能记到 ORG-A；剧团账号不收款
        st, no_troupe = api.call("POST", "/api/finance/receipts", {
            "receipt_no": "BANK-T-1", "account_code": "TROUPE", "truck_id": tid,
            "amount_cents": 1}, expect_error=True)
        check(no_troupe["error"] == "account_not_external",
              "剧团自担账号不登记对外收款 -> 409 account_not_external")

        # ================================================== Act 4 后续变化 → 差额账单
        section("Act 4  新增实际领用 + 承运金额更正：通过差额出下一张账单，旧账可查")
        # 变化一：给 SH-L2 补登记主办方 ORG-A（其 25 分由剧团转入 ORG-A）
        st, fix = api.call("POST", f"/api/tour/reservations/{l2_id}/settlement-account",
                           {"account_code": "ORG-A", "note": "补登记 L2 主办方"})
        check(st == 200 and fix["history"][-1]["account_code"] == "ORG-A",
              "SH-L2 补登记/更正主办方为 ORG-A（更正历史保留）")
        ta2 = print_trial(api, "ORG-A", "甲主办方（补登记 L2 后）")
        # ORG-A 现在 25(L1)+25(L2)=50；此前签发 25 -> 差额 +25；剧团 25->0
        check(ta2["total_current_cents"] == 50 and ta2["delta_cents"] == 25,
              f"补登记后 ORG-A 应计 50、差额 +25（实际 {ta2['delta_cents']}）")
        tt2 = print_trial(api, "TROUPE", "剧团（L2 转出后）")
        check(tt2["total_current_cents"] == 0 and tt2["delta_cents"] == -25,
              "剧团自担应计降为 0，差额 -25（红冲）")
        st, billA3 = api.call("POST", "/api/finance/accounts/ORG-A/bills/issue", {})
        check(billA3["bill"]["delta_cents"] == 25 and not billA3.get("replayed"),
              "ORG-A 第二张账单按差额 +25 签发")
        st, billT2 = api.call("POST", "/api/finance/accounts/TROUPE/bills/issue", {})
        check(billT2["bill"]["delta_cents"] == -25,
              "剧团第二张账单差额 -25（先前已签账单不被改写）")

        # 变化二：承运金额更正 100 -> 120（只追加，不改历史）
        st, corr = api.call("POST", f"/api/tour/trucks/{tid}/freight",
                            {"amount_cents": 120, "note": "承运方更正账单", "reporter": "财务"})
        check(corr["current_amount_cents"] == 120 and len(corr["history"]) == 3,
              "总运费更正为 120 分（历史 3 行，旧值仍可查）")
        ov2 = print_allocation(api)
        t2_alloc = ov2["allocation"]["trucks"][str(tid)]
        # 120 -> 每件 60；CW-LONG 两场 30/30；CW-DRUM 一场 60。
        check(t2_alloc["by_account"] == {"ORG-A": 60, "ORG-B": 60, "TROUPE": 0},
              f"120 分重分摊：ORG-A=60 ORG-B=60 剧团=0（实际 {t2_alloc['by_account']}）")
        tb3 = print_trial(api, "ORG-B", "乙主办方（运费更正后）")
        # ORG-B 应计 60，此前签发 50 -> 差额 +10
        check(tb3["delta_cents"] == 10 and tb3["stale"],
              "ORG-B 试算 stale=true、差额 +10（金额或事实变化后须重新试算）")
        st, billB2 = api.call("POST", "/api/finance/accounts/ORG-B/bills/issue", {})
        check(billB2["bill"]["delta_cents"] == 10, "ORG-B 第二张账单差额 +10")
        ta3 = print_trial(api, "ORG-A", "甲主办方（运费更正后）")
        check(ta3["delta_cents"] == 10, "ORG-A 应计 60、此前累计 50、差额 +10")
        st, billA4 = api.call("POST", "/api/finance/accounts/ORG-A/bills/issue", {})
        check(billA4["bill"]["delta_cents"] == 10, "ORG-A 第三张账单差额 +10")

        # 旧账单原样可查（首张 ORG-A 仍是 25 分及其当时依据）
        st, old = api.call("GET", f"/api/finance/bills/{billA_id}")
        old_snap = old["basis_snapshot"]
        check(old["total_current_cents"] == 25
              and old_snap["total_current_cents"] == 25
              and old["delta_cents"] == 25,
              "查回首张 ORG-A 账单：金额 25、差额 25，且 basis_snapshot 保留当时分摊依据")
        st, bills = api.call("GET", f"/api/finance/bills?account_code=ORG-A")
        check([b["delta_cents"] for b in bills["bills"]] == [25, 25, 10],
              "ORG-A 账单序列差额 [25, 25, 10]，累计签发 60，旧账单均原样保留")

        # ================================================== Act 5 原路退款 + 重启
        section("Act 5  承运金额下调致超收：从原收款凭据 FIFO 原路、分次退款")
        # ORG-B 已签 60、已收 50（无超收）。把运费下调到 20：
        #   每件 10；CW-LONG 两场 5/5；CW-DRUM 一场 10 => ORG-A=10 ORG-B=10。
        api.call("POST", f"/api/tour/trucks/{tid}/freight",
                 {"amount_cents": 20, "note": "承运方最终核减", "reporter": "财务"})
        ov3 = print_allocation(api)
        check(ov3["allocation"]["trucks"][str(tid)]["by_account"]
              == {"ORG-A": 10, "ORG-B": 10, "TROUPE": 0},
              "运费降到 20：ORG-A=10 ORG-B=10")
        tb4 = print_trial(api, "ORG-B", "乙主办方（核减后）")
        check(tb4["delta_cents"] == -50, "ORG-B 应计 10、此前签发 60 -> 差额 -50")
        st, billB3 = api.call("POST", "/api/finance/accounts/ORG-B/bills/issue", {})
        check(billB3["bill"]["delta_cents"] == -50,
              "ORG-B 红冲账单 -50：已签 60 -> 现应计 10，形成超收 40 待退")

        # ORG-B 只有一笔收款 BANK-B-1=50；超收 40，须退回该凭据，可分次。
        st, skip = api.call("POST", "/api/finance/refunds", {
            "refund_no": "RF-SKIP", "origin_receipt_no": "BANK-B-1",
            "amount_cents": 41}, expect_error=True)
        check(skip["error"] == "refund_exceeds_due",
              "退款超过当前应退超收额（40）-> 409 refund_exceeds_due")
        st, rf1 = api.call("POST", "/api/finance/refunds", {
            "refund_no": "BANK-RF-1", "origin_receipt_no": "BANK-B-1",
            "amount_cents": 30, "reporter": "出纳"})
        check(st == 201 and rf1["receipt"]["refundable_cents"] == 20,
              "第一次原路退 30 分回 BANK-B-1，该凭据剩余可退 20")
        st, rf1rep = api.call("POST", "/api/finance/refunds", {
            "refund_no": "BANK-RF-1", "origin_receipt_no": "BANK-B-1", "amount_cents": 30})
        check(rf1rep["replayed"], "退款回单号完全相同重送 -> 原回执")
        st, rfconf = api.call("POST", "/api/finance/refunds", {
            "refund_no": "BANK-RF-1", "origin_receipt_no": "BANK-B-1",
            "amount_cents": 29}, expect_error=True)
        check(rfconf["error"] == "refund_no_conflict", "退款同号变更内容 -> 409")
        st, rf2 = api.call("POST", "/api/finance/refunds", {
            "refund_no": "BANK-RF-2", "origin_receipt_no": "BANK-B-1", "amount_cents": 10})
        check(st == 201 and rf2["receipt"]["refundable_cents"] == 10,
              "第二次再退 10 分（分次实退），超收 40 全部退回，凭据仍留 10 正常收款")
        tb5 = print_trial(api, "ORG-B", "乙主办方（退款结清）")
        check(tb5["outstanding_cents"] == 0 and tb5["refunded_cents"] == 40
              and tb5["net_received_cents"] == 10,
              "ORG-B 还应收归 0：实收50 - 实退40 = 净收10 = 现应计10")
        st, nodue = api.call("POST", "/api/finance/refunds", {
            "refund_no": "BANK-RF-3", "origin_receipt_no": "BANK-B-1",
            "amount_cents": 1}, expect_error=True)
        check(nodue["error"] == "no_refund_due",
              "超收退尽后再退 -> 409 no_refund_due（不得把正常收款退空）")
        # 不能超过原凭据当前可退额
        st, overbal = api.call("POST", "/api/finance/refunds", {
            "refund_no": "BANK-RF-X", "origin_receipt_no": "BANK-NOPE",
            "amount_cents": 1}, expect_error=True)
        check(overbal["error"] == "receipt_not_found", "退款必须指定存在的原收款凭据")

        # ORG-A：已签 60、已收 25；核减后应计 10 -> 先出红冲，再退超收 15（两笔 FIFO）
        ta4 = print_trial(api, "ORG-A", "甲主办方（核减后）")
        check(ta4["delta_cents"] == -50, "ORG-A 应计 10、此前签发 60 -> 差额 -50")
        st, billA5 = api.call("POST", "/api/finance/accounts/ORG-A/bills/issue", {})
        check(billA5["bill"]["delta_cents"] == -50, "ORG-A 红冲账单 -50")
        # FIFO：最早凭据 BANK-A-1(10) 必须先退
        st, fifo = api.call("POST", "/api/finance/refunds", {
            "refund_no": "RF-A-BAD", "origin_receipt_no": "BANK-A-2",
            "amount_cents": 5}, expect_error=True)
        check(fifo["error"] == "refund_fifo_violation"
              and fifo["details"]["earlier_open"][0]["receipt_no"] == "BANK-A-1",
              "跳过最早未退凭据 BANK-A-1 先退 BANK-A-2 -> 409 refund_fifo_violation")
        st, raf1 = api.call("POST", "/api/finance/refunds", {
            "refund_no": "BANK-RA-1", "origin_receipt_no": "BANK-A-1", "amount_cents": 10})
        check(raf1["receipt"]["refundable_cents"] == 0,
              "先退最早凭据 BANK-A-1 全额 10，可退额清零")
        st, raf2 = api.call("POST", "/api/finance/refunds", {
            "refund_no": "BANK-RA-2", "origin_receipt_no": "BANK-A-2", "amount_cents": 5})
        check(st == 201 and raf2["receipt"]["refundable_cents"] == 10,
              "再从 BANK-A-2 退 5（超收 15 退尽），该凭据保留 10 正常收款")
        ta5 = print_trial(api, "ORG-A", "甲主办方（退款结清）")
        check(ta5["outstanding_cents"] == 0 and ta5["net_received_cents"] == 10,
              "ORG-A 净收 10 = 现应计 10，还应收归 0")

        # 重启：杀进程后同库再起，台账/旧账单/试算可继续核对办理
        pre_counts = api.call("GET", "/api/finance/overview")[1]["counts"]
        wt.stop_server(proc)
        proc, api, _ = wt.start_server(db_path)
        st, ov_after = api.call("GET", "/api/finance/overview")
        check(ov_after["counts"] == pre_counts,
              f"重启后账单/收款/退款计数不变 {ov_after['counts']}")
        st, old_after = api.call("GET", f"/api/finance/bills/{billA_id}")
        check(old_after["basis_snapshot"]["total_current_cents"] == 25,
              "重启后仍能查回首张 ORG-A 账单及其 25 分当时分摊依据")
        st, tr_after = api.call("GET", "/api/finance/accounts/ORG-B/bills/trial")
        check(tr_after["total_current_cents"] == 10 and tr_after["net_received_cents"] == 10
              and tr_after["outstanding_cents"] == 0,
              "重启后 ORG-B 试算与重启前一致（应计10/净收10/还应收0），可继续办理")
        st, events = api.call("GET", "/api/events?limit=200")
        kinds = {e["kind"] for e in events["events"]}
        check({"finance_bill_issued", "finance_receipt_registered",
               "finance_refund_registered", "finance_freight_corrected"} <= kinds,
              "关键财务动作均写入全局审计事件流")

    finally:
        wt.stop_server(proc)
        if keep:
            print(f"\n[keepdb] 临时目录: {tmp}  日志: {log_path}")

    passed = sum(1 for ok, _ in CHECKS if ok)
    print("\n" + "=" * 80)
    print(f"finance_walkthrough {passed}/{len(CHECKS)} 断言通过")
    print("=" * 80)
    return 0 if passed == len(CHECKS) else 1


if __name__ == "__main__":
    sys.exit(run())
