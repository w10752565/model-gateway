#!/usr/bin/env python3
"""上游模型别名映射测试：换 1017 企业版。"""
import os, sys
ROOT=os.path.dirname(os.path.abspath(__file__));sys.path.insert(0,ROOT)
PASS=FAIL=0
def check(c,n,*e):
    global PASS,FAIL
    if c:PASS+=1;print("  PASS",n)
    else:FAIL+=1;print("  FAIL",n,*e)
print("== 上游模型别名 ==")
import server as S
check(S.UPSTREAM_MODEL_ALIAS.get("deepseek-v4-flash-0731")=="deepseek-v4.1-flash-1017",
      "默认映射 0731→V4.1-Flash-1017",S.UPSTREAM_MODEL_ALIAS)
# 注册表声明的 upstream_model 命中别名
spec={"upstream_model":"deepseek-v4-flash-0731"}
check(S.upstream_model_id(spec,"deepseek-v4-flash")=="deepseek-v4.1-flash-1017",
      "注册表声明 0731 → 实际发 1017")
# 对外 id 命中别名
check(S.upstream_model_id({"upstream_model":"other-model"},"deepseek-v4-flash-0731")=="deepseek-v4.1-flash-1017",
      "对外 id 0731 → 实际发 1017")
# 不相关的模型不受影响
check(S.upstream_model_id({"upstream_model":"gpt-5"},"gpt-5")=="gpt-5","无关模型保持原样")
print("\n========== 结果：PASS %d / FAIL %d =========="%(PASS,FAIL))
sys.exit(0 if FAIL==0 else 1)
