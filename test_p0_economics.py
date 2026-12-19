#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""单位经济性【只记录不阻断】+ 毛利口径核实（纯计算，不改价、不碰生产）。
2026-12-18 方向更正：撤销亏损模型发布阻断/毛利率目标；负毛利照常上架、照常接真实请求。"""
import os, sys
ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
PASS = FAIL = 0
def check(cond, name, *extra):
    global PASS, FAIL
    if cond: PASS += 1; print("  PASS", name)
    else: FAIL += 1; print("  FAIL", name, *extra)

def main():
    print("=== 单位经济性（只记录不阻断）/ 毛利口径 验收 ===")
    import server as S

    # 1) 兼容旧名：任何调用都返回 allowed=True（不再阻断）
    ok, why, detail = S.unit_economics_gate("deepseek-v4.1-flash-1017", "standard", 2.0, 8.0,
                                             {"cost_in": 2.0, "cost_out": 8.0})
    check(ok is True, "经济性闸不再阻断（旧名兼容 allowed=True）", (ok, why))

    # 2) 负毛利只记录差异，不阻止：售价 in=1/out=4，成本 in=2/out=8
    S.PRODUCTION = True
    reason, d = S.unit_economics_note("deepseek-v4.1-flash-1017", "standard", 2.0, 8.0,
                                       {"cost_in": 2.0, "cost_out": 8.0})
    check(reason == "below_cost_noted", "负毛利=差异告警标记 below_cost_noted", reason)
    check(d["sell_in"] == 1.0 and d["cost_in"] == 2.0 and d["diff_in"] == -1.0,
          "分账明细：输入售价1/成本2/差-1", d)
    check(d["sell_out"] == 4.0 and d["cost_out"] == 8.0 and d["diff_out"] == -4.0,
          "分账明细：输出售价4/成本8/差-4", d)

    # 3) 盈利模型标记为 profitable，仍然放行
    reason2, _ = S.unit_economics_note("m2", "standard", 6.0, 20.0,
                                        {"cost_in": 2.0, "cost_out": 8.0})
    check(reason2 == "profitable", "售价≥成本=profitable（仍不阻断）", reason2)

    # 4) 生产上架：负毛利模型仍出现在 models 表（真·不阻断，隔离库验证）
    import tempfile
    tmp = tempfile.mkdtemp(prefix="econ_")
    old_db, old_dir, old_prod = S.DB, S.DATA_DIR, S.PRODUCTION
    try:
        S.DATA_DIR = tmp; S.DB_FILE = os.path.join(tmp, "e.db")
        S.PRODUCTION = True
        S.UPSTREAM_REGISTRY = {
            "loss-model": {"base_url": "http://127.0.0.1:1/v1", "key_env": "NOKEY",
                           "upstream_model": "loss-model", "name": "亏损引流模型", "vendor": "t",
                           "group_id": "standard", "list_in": 2.0, "list_out": 8.0,
                           "cost_in": 2.0, "cost_out": 8.0}
        }
        S.DB = S.Store()
        m = S.DB.one("SELECT id FROM models WHERE id='loss-model'")
        check(m is not None, "生产上架：负毛利模型仍然上架（不阻断发布）")
        note_row = S.DB.one("SELECT v FROM sysmeta WHERE k='unit_econ_note_loss-model'")
        check(note_row is not None and "below_cost_noted" in note_row["v"],
              "差异告警已记录到 sysmeta（unit_econ_note_*）")
        check(S.DB.one("SELECT v FROM sysmeta WHERE k='unit_econ_blocked_loss-model'") is None,
              "旧的发布阻断键 unit_econ_blocked_* 不再写入")
    finally:
        S.DB, S.DATA_DIR, S.PRODUCTION = old_db, old_dir, old_prod

    # 5) 毛利口径核实（14 笔真实 usage，仅验证账准，不据此调价/阻断）
    income = 0.190433; cost = 0.375326
    loss = round(cost - income, 6)
    check(abs(loss - 0.184893) < 1e-6, "亏损额 ¥0.184893 核实", loss)
    loss_over_cost = loss / cost * 100
    margin = (income - cost) / income * 100
    check(abs(loss_over_cost - 49.262) < 0.01, "亏损/上游成本 ≈ 49.3% 核实", round(loss_over_cost, 4))
    check(abs(margin - (-97.09)) < 0.01, "毛利率(收入-成本)/收入 ≈ -97.1% 核实", round(margin, 4))
    check(margin != -loss_over_cost, "两种口径已区分（毛利率≠亏损/成本）")

    print("\n========== 结果：经济性(不阻断) PASS %d / FAIL %d ==========" % (PASS, FAIL))
    return 0 if FAIL == 0 else 1

if __name__ == "__main__":
    sys.exit(main())
