#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""移动云成本对账 + 14 笔固定回放验收（只读，不碰生产/不改价）。
1) 14 笔固定回放：核实用户实扣 0.190433 / 上游成本 0.375326 / 差额 0.184893 与逐笔明细相符。
2) reconcile 模块：逐请求 / 日期模型两种粒度、差额、未匹配、未知项、无账单时不冒充实扣。
"""
import os, sys, json, tempfile, csv, sqlite3
ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
PASS = FAIL = 0
def check(cond, name, *extra):
    global PASS, FAIL
    if cond: PASS += 1; print("  PASS", name)
    else: FAIL += 1; print("  FAIL", name, *extra)

# 报告所称 2026-12-18 14 笔真实 usage 明细（时间, in, out, 缓存, 用户实扣, 我方成本）
ROWS14 = [
    ("11:16",37,38,0,0.000227,0.000378),
    ("11:18",32,33,0,0.000197,0.000328),
    ("11:18",32,36,0,0.000212,0.000352),
    ("11:18",32,40,0,0.000232,0.000384),
    ("11:18",32,40,0,0.000232,0.000384),
    ("11:18",35,40,0,0.000235,0.000390),
    ("11:31",40,54,0,0.000310,0.000512),
    ("11:33",83839,6,0,0.083869,0.167726),
    ("11:35",173,48,0,0.000413,0.000730),
    ("11:35",17289,793,0,0.021254,0.040922),
    ("11:36",18144,449,0,0.020389,0.039880),
    ("13:21",18651,497,0,0.021136,0.041278),
    ("13:25",19046,291,0,0.020501,0.040420),
    ("13:30",19201,405,0,0.021226,0.041642),
]

def make_usage_rows():
    """把 14 笔转成 reconcile.load_usage 形状的 dict。"""
    import time
    base = 1766016000  # 2026-12-18 附近 epoch，仅用于日期分组测试
    out = []
    for i,(tm,tin,tout,cache,ch,up) in enumerate(ROWS14):
        out.append({"ts": base + i*60, "model": "deepseek-v4-flash-0731",
                    "upstream_model": "deepseek-v4.1-flash-1017",
                    "in_tok": tin, "out_tok": tout, "cache_read": cache, "cache_write": 0,
                    "upstream_cost": up, "charged": ch, "usage_source": "real",
                    "usage_confirmed": 1, "request_id": "req14_%02d"%i,
                    "provider_request_id": "moma_req_%02d"%i,
                    "rate_version": "moma-ds-v4flash-0731-day-v1-20261218",
                    "price_version": "client-tier-v1-20261218", "currency": "CNY"})
    return out

def main():
    print("=== 移动云对账 + 14 笔固定回放验收 ===")
    import reconcile as R

    # ---------- 1) 14 笔固定回放 ----------
    print("\n-- 14 笔固定回放（只验账准，不调价/不阻断）--")
    ch_sum = round(sum(r[4] for r in ROWS14), 6)
    up_sum = round(sum(r[5] for r in ROWS14), 6)
    diff = round(up_sum - ch_sum, 6)
    check(ch_sum == 0.190433, "用户实扣合计 0.190433 与逐笔相符", ch_sum)
    check(up_sum == 0.375326, "上游成本合计 0.375326 与逐笔相符", up_sum)
    check(diff == 0.184893, "差额 0.184893 与逐笔相符", diff)
    check(abs(diff - 0.184893) < 1e-9, "差额=成本-实扣", diff)
    # 逐笔：成本 >= 实扣（负毛利），列出每笔差额
    per_diff = [round(r[5]-r[4], 6) for r in ROWS14]
    check(all(d >= 0 for d in per_diff), "14 笔逐笔均为负毛利(成本≥实扣)")
    # 逐笔浮点求和存在 1e-15 级误差，用容差比较（口径见 reconcile.py MONEY_DP=8）
    check(abs(sum(per_diff) - 0.184893) < 1e-6, "逐笔差额合计=0.184893", round(sum(per_diff), 6))
    # 逐笔打印差异（用户要求"列出逐笔差异"）
    print("  逐笔差额(成本-实扣)：")
    for r, d in zip(ROWS14, per_diff):
        print("    %s in=%-6d out=%-4d 实扣=%.6f 成本=%.6f 差=%.6f" % (r[0],r[1],r[2],r[4],r[5],d))
    # 口径：亏损/成本 49.26%、毛利率 -97.09%（仅核对，不用作门槛）
    check(abs(0.184893/0.375326*100 - 49.262) < 0.01, "亏损/成本≈49.3%（仅核对口径）")
    check(abs((0.190433-0.375326)/0.190433*100 - (-97.09)) < 0.01, "毛利率≈-97.1%（仅核对口径）")

    # ---------- 2) 无账单：不冒充实扣 ----------
    print("\n-- 对账：无账单场景 --")
    usage = make_usage_rows()
    res = R.build_reconciliation(usage, [], "none")
    check(res["rate_estimate"]["source"] == "rate_estimate", "费率计算标注 source=rate_estimate（非实扣）")
    check(res["rate_estimate"]["label"].find("非上游实扣") >= 0, "标签明确'非上游实扣'")
    check(res["bill_total"] is None and res["diff"] is None, "无账单：账单/差额=None")
    check(res["status"] == "unverified", "无账单：状态=unverified（不虚报已核对）")
    check(abs(res["rate_estimate"]["amount"] - 0.375326) < 1e-6, "费率计算=14笔成本合计", res["rate_estimate"]["amount"])
    check(abs(res["customer_charged"]["amount"] - 0.190433) < 1e-6, "客户实扣=14笔实扣合计", res["customer_charged"]["amount"])

    # ---------- 3) 逐请求粒度：匹配 / 差额 / 未匹配 ----------
    print("\n-- 对账：逐请求粒度 --")
    bill = []
    for i,r in enumerate(ROWS14):
        # 故意让第2笔账单金额与费率计算差 0.00001（触发 diff）
        amt = r[5] + (0.00001 if i == 1 else 0)
        bill.append({"provider_request_id": "moma_req_%02d"%i, "model": "deepseek-v4.1-flash-1017",
                     "date": "", "amount": round(amt,8), "currency": "CNY", "raw": {}})
    bill.append({"provider_request_id": "moma_req_extra", "model": "x", "date": "",
                 "amount": 0.5, "currency": "CNY", "raw": {}})  # 未匹配
    res2 = R.build_reconciliation(usage, bill, "per_request", diff_tol=0.000001)
    check(res2["granularity"] == "per_request", "粒度=per_request")
    n_match = sum(1 for r in res2["rows"] if r["status"] == "matched")
    n_diff = sum(1 for r in res2["rows"] if r["status"] == "diff")
    check(n_match == 13 and n_diff == 1, "13 匹配 + 1 差额", (n_match, n_diff))
    check("moma_req_extra" in res2["unmatched_requests"], "未匹配请求显式列出")
    check(abs(res2["diff"] - round(0.00001+0.5,8)) < 1e-6, "差额=账单实扣-费率计算", res2["diff"])
    check(res2["status"] == "diff", "有差额+未匹配 → 状态=diff")

    # ---------- 4) 日期+模型粒度 + 未知项 ----------
    print("\n-- 对账：日期+模型粒度 --")
    bill2 = [{"provider_request_id":"", "model":"deepseek-v4.1-flash-1017",
              "date": R._cst_date(usage[0]["ts"]), "amount": round(0.375326,8), "currency":"CNY", "raw":{}},
             {"provider_request_id":"", "model":"deepseek-v4.1-flash-1017",
              "date": R._cst_date(usage[0]["ts"]), "amount": None, "currency":"CNY", "raw":{"note":"缺金额行"}}]
    res3 = R.build_reconciliation(usage, bill2, "daily_model")
    check(res3["granularity"] == "daily_model", "粒度=daily_model")
    check(len(res3["unknown_items"]) == 1, "未知项(缺金额)显式列出", len(res3["unknown_items"]))
    check(any(r["status"] == "matched" for r in res3["rows"]), "日期+模型聚合可匹配")

    # ---------- 5) 未确认 usage 单列 ----------
    print("\n-- 对账：未确认 usage 单列 --")
    usage2 = make_usage_rows()
    usage2[0]["usage_confirmed"] = 0
    res4 = R.build_reconciliation(usage2, [], "none")
    check(res4["unconfirmed_usage"]["count"] == 1, "未确认用量笔数=1", res4["unconfirmed_usage"]["count"])
    check(abs(res4["rate_estimate"]["amount"] - round(0.375326-0.000378,6)) < 1e-6,
          "未确认笔不计入费率估算", res4["rate_estimate"]["amount"])

    # ---------- 6) Markdown 报告口径检查 ----------
    md = R.render_markdown(res)
    check("非实扣" in md and "账单实扣" in md, "报告显式区分费率计算/账单实扣")
    check("差额" in md and "unverified" in md, "报告含差额与未验证状态")

    print("\n========== 结果：对账+回放 PASS %d / FAIL %d ==========" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1

if __name__ == "__main__":
    sys.exit(main())
