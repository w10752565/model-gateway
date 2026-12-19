#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""移动云成本对账（2026-12-18 方向更正新增）。

原则（务必遵守）：
1. 严格区分【费率估算】与【移动云实际账单】：
   - 费率估算 = 按 usage token × 生效费率算出的"预期成本"（我们自己的计算值）。
   - 账单实扣 = 移动云账单/可导出消费记录里的真实金额（外部事实）。
   两者永远分列，绝不把费率计算称作"上游实扣"。
2. 按请求时间生效的费率版本计费；usage 里已记录 rate_version / price_version / currency。
3. 与账单按【逐请求】或【日期+模型】粒度关联核对，粒度不足时显式声明。
4. 输出：账单金额、计算金额、差额、未匹配请求、未知项、状态；差额阈值与未知项显式展示。
5. 缺失 usage（usage_confirmed=0）不得当作已确认成本，单列"未确认用量"。

本模块只读，不写生产库、不改价、不调用任何上游。
"""
import os, sys, json, csv, argparse
from collections import defaultdict

MONEY_DP = 8
DEFAULT_DIFF_TOL = 0.000001   # 默认差额阈值（元）：低于此视为一致


def _money(x):
    return round(float(x or 0), MONEY_DP)


def _cst_date(ts):
    """usage.ts 是 UTC epoch（now_ts=time.time()），转北京时间日期 YYYY-MM-DD。"""
    import datetime
    return datetime.datetime.fromtimestamp(float(ts), datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m-%d")


def load_usage(db_path, start=None, end=None, confirmed_only=False):
    """从本地 SQLite usage 表读真实调用。返回 dict 列表。
    start/end 为北京时间日期字符串 YYYY-MM-DD（含端点，按日期过滤）。"""
    import sqlite3
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    cols = {r[1] for r in con.execute("PRAGMA table_info(usage)")}
    con.close()
    need = {"ts", "model", "in_tok", "out_tok", "upstream_cost"}
    if not need.issubset(cols):
        raise ValueError("usage 表缺少必要字段：%s" % (need - cols))
    where, params = [], []
    where.append("usage_source='real'")
    if confirmed_only:
        where.append("usage_confirmed=1")
    # 日期过滤不进 SQL：ts 是 epoch 秒，start/end 是 YYYY-MM-DD 字符串，不能直接比较。
    # 统一在下面按北京时间日期(_cst_date)过滤，避免类型错配导致 0 行。
    q = "SELECT * FROM usage WHERE " + " AND ".join(where) + " ORDER BY ts"
    import sqlite3 as _s
    con = _s.connect(db_path); con.row_factory = _s.Row
    rows = [dict(r) for r in con.execute(q, params)]
    con.close()
    out = []
    for r in rows:
        d = _cst_date(r["ts"])
        if start and d < start: continue
        if end and d > end: continue
        out.append(r)
    return out


def load_bill(path):
    """读移动云账单文件，返回 (records, granularity)。
    自动识别粒度：
      - 含 provider_request_id 列 → per_request（逐请求）
      - 仅含 date/model/amount → daily_model（日期+模型汇总）
    支持 CSV 与 JSON（list of dict）。金额字段兼容 amount/cost/fee/total/实扣/金额。
    """
    if not path or not os.path.exists(path):
        return [], "none"
    ext = os.path.splitext(path)[1].lower()
    if ext == ".json":
        with open(path, "r", encoding="utf-8") as f:
            records = json.load(f)
        if isinstance(records, dict):
            records = records.get("records") or records.get("items") or records.get("bill") or []
    elif ext in (".csv", ".txt"):
        with open(path, "r", encoding="utf-8-sig", newline="") as f:
            records = list(csv.DictReader(f))
    else:
        raise ValueError("不支持的账单文件格式：%s" % ext)
    if not records:
        return [], "none"
    keys = set().union(*[set(r.keys()) for r in records if isinstance(r, dict)])
    has_req = any(k in keys for k in ("provider_request_id", "request_id", "上游请求号"))
    granularity = "per_request" if has_req else "daily_model"
    norm = []
    for r in records:
        if not isinstance(r, dict): continue
        rid = str(r.get("provider_request_id") or r.get("request_id") or r.get("上游请求号") or "").strip()
        model = str(r.get("model") or r.get("upstream_model") or r.get("模型") or "").strip()
        date = str(r.get("date") or r.get("日期") or "").strip()
        amt_raw = None
        for k in ("amount", "cost", "fee", "total", "实扣金额", "金额", "账单金额"):
            if k in r and r[k] not in (None, ""):
                amt_raw = r[k]; break
        try:
            amt = _money(float(amt_raw))
        except (TypeError, ValueError):
            amt = None
        cur = str(r.get("currency") or r.get("币种") or "CNY").strip()
        norm.append({"provider_request_id": rid, "model": model, "date": date,
                     "amount": amt, "currency": cur, "raw": r})
    return norm, granularity


def build_reconciliation(usage_rows, bill_records=None, granularity="none", diff_tol=DEFAULT_DIFF_TOL):
    """核心对账。返回结构化结果 dict。
    - 费率计算值：sum(usage.upstream_cost)，标记 source='rate_estimate'（非实扣）。
    - 账单实扣值：sum(bill.amount)，标记 source='bill_actual'。
    - 差额 = 账单实扣 - 费率计算（有账单时）；无账单时差额=None，状态=unverified。
    """
    bill_records = bill_records or []
    confirmed = [r for r in usage_rows if r.get("usage_confirmed") == 1]
    unconfirmed = [r for r in usage_rows if r.get("usage_confirmed") != 1]
    rate_total = _money(sum(float(r.get("upstream_cost") or 0) for r in confirmed))
    customer_total = _money(sum(float(r.get("charged") or 0) for r in confirmed))
    cur_set = sorted({r.get("currency") or "CNY" for r in confirmed})

    result = {
        "granularity": granularity,
        "rate_estimate": {
            "source": "rate_estimate",  # 明确：这是按费率算的，不是上游实扣
            "label": "费率计算成本（非上游实扣）",
            "amount": rate_total,
            "currency": cur_set[0] if len(cur_set) == 1 else "MIXED",
            "rate_versions": sorted({r.get("rate_version") for r in confirmed if r.get("rate_version")}),
            "price_versions": sorted({r.get("price_version") for r in confirmed if r.get("price_version")}),
            "call_count": len(confirmed),
        },
        "customer_charged": {
            "source": "client_billing",
            "label": "客户实扣合计",
            "amount": customer_total,
            "currency": cur_set[0] if len(cur_set) == 1 else "MIXED",
        },
        "unconfirmed_usage": {
            "count": len(unconfirmed),
            "call_ids": [r.get("request_id") for r in unconfirmed],
            "note": "usage 缺失/未确认，未计入费率估算，不得当作已确认成本",
        },
        "diff_tolerance": _money(diff_tol),
        "rows": [], "unmatched_requests": [], "unknown_items": [],
        "bill_total": None, "diff": None, "status": "unverified",
        "summary": "",
    }

    if granularity == "none" or not bill_records:
        result["summary"] = "未提供移动云账单：仅能给出费率计算值（非实扣），差额未知，状态=unverified。"
        for r in confirmed:
            result["rows"].append({
                "key": r.get("provider_request_id") or r.get("request_id"),
                "date": _cst_date(r["ts"]), "model": r.get("upstream_model") or r.get("model"),
                "rate_cost": _money(r.get("upstream_cost")), "bill_amount": None,
                "diff": None, "status": "no_bill", "rate_version": r.get("rate_version"),
            })
        result["unmatched_requests"] = [r.get("provider_request_id") or r.get("request_id") for r in confirmed]
        return result

    bill_total = _money(sum(float(r["amount"]) for r in bill_records if r.get("amount") is not None))
    result["bill_total"] = bill_total
    unknown = [r for r in bill_records if r.get("amount") is None]
    result["unknown_items"] = [r.get("raw") for r in unknown]

    if granularity == "per_request":
        bill_by_req = {}
        for r in bill_records:
            if r.get("provider_request_id"):
                bill_by_req.setdefault(r["provider_request_id"], []).append(r)
        matched_req = set()
        for u in confirmed:
            key = u.get("provider_request_id") or ""
            bset = bill_by_req.get(key, [])
            bamt = _money(sum(float(x["amount"]) for x in bset if x.get("amount") is not None)) if bset else None
            rate_cost = _money(u.get("upstream_cost"))
            diff = _money(bamt - rate_cost) if bamt is not None else None
            status = ("matched" if diff is not None and abs(diff) <= diff_tol
                      else "diff" if diff is not None else "unmatched")
            if bset: matched_req.add(key)
            result["rows"].append({
                "key": key, "date": _cst_date(u["ts"]),
                "model": u.get("upstream_model") or u.get("model"),
                "rate_cost": rate_cost, "bill_amount": bamt, "diff": diff, "status": status,
                "rate_version": u.get("rate_version"),
            })
        result["unmatched_requests"] = [key for key in bill_by_req if key not in matched_req]
        diff_total = _money(bill_total - rate_total)
        result["diff"] = diff_total
        has_diff = any(r["status"] == "diff" for r in result["rows"]) or abs(diff_total) > diff_tol
        result["status"] = "diff" if has_diff or result["unmatched_requests"] or unknown else "matched"
    else:  # daily_model
        # 按 日期+模型 聚合 usage 费率成本
        agg = defaultdict(float)
        for u in confirmed:
            k = (_cst_date(u["ts"]), u.get("upstream_model") or u.get("model"))
            agg[k] += float(u.get("upstream_cost") or 0)
        bill_agg = defaultdict(float)
        for r in bill_records:
            if r.get("amount") is None: continue
            k = (r.get("date"), r.get("model"))
            bill_agg[k] += float(r["amount"])
        allkeys = sorted(set(agg) | set(bill_agg))
        for k in allkeys:
            rc = _money(agg.get(k, 0)); ba = _money(bill_agg.get(k)) if k in bill_agg else None
            diff = _money(ba - rc) if ba is not None else None
            status = ("matched" if diff is not None and abs(diff) <= diff_tol
                      else "diff" if diff is not None else "unmatched")
            result["rows"].append({"key": "%s|%s" % k, "date": k[0], "model": k[1],
                                   "rate_cost": rc, "bill_amount": ba, "diff": diff,
                                   "status": status, "rate_version": ""})
        result["unmatched_keys"] = [k for k in allkeys if k not in agg or k not in bill_agg]
        diff_total = _money(bill_total - rate_total)
        result["diff"] = diff_total
        has_diff = any(r["status"] == "diff" for r in result["rows"])
        result["status"] = "diff" if has_diff or result.get("unmatched_keys") or unknown else "matched"

    result["summary"] = (
        "粒度=%s ｜ 费率计算(非实扣)=¥%.6f ｜ 账单实扣=¥%.6f ｜ 差额(账单-计算)=¥%.6f ｜ "
        "状态=%s ｜ 差阈值=¥%.6f ｜ 未匹配=%d ｜ 未知项=%d"
        % (granularity, rate_total, bill_total if bill_total is not None else 0,
           diff_total if result["diff"] is not None else 0, result["status"],
           diff_tol, len(result.get("unmatched_requests") or result.get("unmatched_keys") or []),
           len(unknown))
    )
    return result


def render_markdown(res, title="移动云成本对账报告"):
    """把对账结果渲染成 Markdown（显式区分费率估算与账单实扣）。"""
    lines = ["# %s" % title, ""]
    lines.append("> 口径声明：**费率计算值**是按 usage token × 生效费率算出的预期成本，"
                 "**不是上游实扣**；**账单实扣**来自移动云账单/导出记录。两者分列，差额=账单实扣−费率计算。")
    lines.append("")
    lines.append("## 汇总")
    lines.append("")
    lines.append("| 项 | 值 | 来源 |")
    lines.append("|---|---|---|")
    lines.append("| 对账粒度 | %s | bill granularity |" % res["granularity"])
    lines.append("| 调用笔数（已确认 usage） | %d | usage 表 usage_source=real & confirmed=1 |" % res["rate_estimate"]["call_count"])
    lines.append("| 客户实扣合计 | ¥%.6f | %s |" % (res["customer_charged"]["amount"], res["customer_charged"]["currency"]))
    lines.append("| **费率计算成本（非实扣）** | ¥%.6f | rate_estimate |" % res["rate_estimate"]["amount"])
    lines.append("| **账单实扣** | %s | bill_actual |" % ("¥%.6f" % res["bill_total"] if res["bill_total"] is not None else "未提供"))
    lines.append("| 差额（账单−计算） | %s | 差阈值 ¥%.6f |" % (
        ("¥%.6f" % res["diff"]) if res["diff"] is not None else "未知", res["diff_tolerance"]))
    lines.append("| 状态 | %s | matched/diff/unmatched/unverified |" % res["status"])
    lines.append("| 费率版本 | %s | usage.rate_version |" % (", ".join(res["rate_estimate"]["rate_versions"]) or "-"))
    lines.append("| 价格版本 | %s | usage.price_version |" % (", ".join(res["rate_estimate"]["price_versions"]) or "-"))
    lines.append("| 币种 | %s | usage.currency |" % res["rate_estimate"]["currency"])
    lines.append("| 未确认用量笔数 | %d | 不推算为已确认成本 |" % res["unconfirmed_usage"]["count"])
    lines.append("")
    lines.append("## 逐笔 / 逐组明细")
    lines.append("")
    lines.append("| 关联键 | 日期 | 模型 | 费率计算(非实扣) | 账单实扣 | 差额 | 状态 |")
    lines.append("|---|---|---|---|---|---|---|")
    for r in res["rows"]:
        lines.append("| %s | %s | %s | %.6f | %s | %s | %s |" % (
            r.get("key") or "-", r.get("date") or "-", r.get("model") or "-",
            r.get("rate_cost") or 0,
            ("%.6f" % r["bill_amount"]) if r.get("bill_amount") is not None else "-",
            ("%.6f" % r["diff"]) if r.get("diff") is not None else "-",
            r.get("status")))
    lines.append("")
    if res.get("unmatched_requests") or res.get("unmatched_keys"):
        lines.append("## 未匹配请求（账单有但 usage 无，或反之）")
        lines.append("")
        for k in (res.get("unmatched_requests") or res.get("unmatched_keys") or []):
            lines.append("- %s" % k)
        lines.append("")
    if res.get("unknown_items"):
        lines.append("## 未知项（账单缺少可解析金额，显式列出）")
        lines.append("")
        for it in res["unknown_items"]:
            lines.append("- `%s`" % json.dumps(it, ensure_ascii=False)[:200])
        lines.append("")
    lines.append("## 结论")
    lines.append("")
    lines.append(res["summary"])
    lines.append("")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description="移动云成本对账（费率估算 vs 账单实扣）")
    ap.add_argument("--db", required=True, help="本地 SQLite gateway.db 路径")
    ap.add_argument("--bill", help="移动云账单文件（CSV/JSON）")
    ap.add_argument("--start", help="起始日期 YYYY-MM-DD（北京时间）")
    ap.add_argument("--end", help="结束日期 YYYY-MM-DD（北京时间）")
    ap.add_argument("--diff-tol", type=float, default=DEFAULT_DIFF_TOL, help="差额阈值（元）")
    ap.add_argument("--out", help="输出 Markdown 报告路径")
    ap.add_argument("--json", action="store_true", help="同时输出 JSON")
    args = ap.parse_args()

    usage = load_usage(args.db, args.start, args.end)
    bill, gran = load_bill(args.bill)
    res = build_reconciliation(usage, bill, gran, args.diff_tol)
    md = render_markdown(res)
    print(md)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(md)
        print("已写出：", args.out)
    if args.json:
        print("\n=== JSON ===")
        print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
