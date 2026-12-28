#!/usr/bin/env python3
"""逐套跑全部 test_*.py，记录 PASS/FAIL、命令、环境摘要到 regresults.json。"""
import subprocess, sys, os, glob, json, time, re
ROOT = os.path.dirname(os.path.abspath(__file__))
tests = sorted(os.path.basename(f) for f in glob.glob(os.path.join(ROOT, "test_*.py")))
results = []
for t in tests:
    cmd = [sys.executable, t]
    t0 = time.time()
    try:
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", env=env, timeout=240)
        out = (r.stdout or "") + (r.stderr or "")
        # 只从"结果"汇总行取 PASS/FAIL 数字，避免逐条 PASS 行重复累加
        summary = ""
        for line in out.splitlines():
            if "结果" in line:
                summary = line.strip()
        m = re.search(r"PASS\s*(\d+).*?FAIL\s*(\d+)", summary)
        if m:
            passed, failed = int(m.group(1)), int(m.group(2))
        else:
            passed = len(re.findall(r"^\s*PASS\s", out, re.M))
            failed = len(re.findall(r"^\s*FAIL\s", out, re.M))
        crashed = r.returncode != 0 and failed == 0
        results.append({"test": t, "cmd": "python " + t, "rc": r.returncode,
                        "pass": passed, "fail": failed, "crashed": crashed,
                        "summary": summary[:200], "secs": round(time.time()-t0, 1)})
        status = "CRASH" if crashed else ("FAIL" if failed else "PASS")
        print(f"[{status}] {t}: {summary[:120] or ('rc='+str(r.returncode))}")
    except subprocess.TimeoutExpired:
        results.append({"test": t, "cmd": "python " + t, "rc": -1,
                        "pass": 0, "fail": 0, "crashed": True,
                        "summary": "TIMEOUT", "secs": 240})
        print(f"[TIMEOUT] {t}")
with open(os.path.join(ROOT, "regresults.json"), "w", encoding="utf-8") as f:
    json.dump(results, f, ensure_ascii=False, indent=2)
tp = sum(r["pass"] for r in results); tf = sum(r["fail"] for r in results)
print(f"=== 合计 PASS {tp} / FAIL {tf} / 套数 {len(results)} ===")
