#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把本地 HEAD 的文件树同步到 GitHub main（API 方式，适配"本地分支与远端 main 非同一 DAG"的工作流）。

用法：
    python push_github_main.py [--message "提交说明"]

规则：
1. 凭据：同目录 `.gh_pat`（GitHub PAT，只读不打印）。
2. 远端 main 当前树 与 本地 `git ls-tree -r HEAD` 逐文件比对：
   - 内容不同/远端缺失 → 以 blob 上传（utf-8 文本）；
   - 远端有而本地无 → **先备份到 `_github_only_backup/` 再从树上删除**（防误删，删前留档）。
3. 新 commit 以远端 main HEAD 为父提交（fast-forward），随后 PATCH refs/heads/main。
4. 任何一步失败立即退出，绝不 force。
"""
import base64
import json
import os
import shutil
import subprocess
import sys
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.abspath(__file__))
REPO = "w10752565/model-gateway"
BRANCH = "main"
API = "https://api.github.com/repos/" + REPO


def read_token():
    path = os.path.join(ROOT, ".gh_pat")
    if not os.path.exists(path):
        print("[FATAL] 未找到凭据文件 .gh_pat（不要把 token 写进任何其它文件）")
        sys.exit(2)
    tok = open(path, encoding="utf-8").read().strip()
    if not tok:
        print("[FATAL] .gh_pat 为空")
        sys.exit(2)
    return tok


def api(tok, method, path, payload=None):
    url = path if path.startswith("http") else API + path
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": "Bearer " + tok,
        "Accept": "application/vnd.github+json",
        "User-Agent": "gw-sync-script",
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read().decode("utf-8")
            return r.status, (json.loads(body) if body else {})
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode())
        except Exception:
            return e.code, {}
    except Exception as e:
        print("[FATAL] 网络错误：%s" % e)
        sys.exit(2)


def local_tree():
    out = subprocess.run(["git", "-c", "core.quotepath=false", "ls-tree", "-r", "HEAD"], cwd=ROOT,
                         capture_output=True, text=True, encoding="utf-8")
    if out.returncode != 0:
        print("[FATAL] git ls-tree 失败：%s" % out.stderr)
        sys.exit(2)
    files = {}
    for line in out.stdout.splitlines():
        meta, path = line.split("\t", 1)
        parts = meta.split()
        if len(parts) >= 3 and parts[1] == "blob":
            files[path] = parts[2]
    return files


def main():
    tok = read_token()
    st, repo = api(tok, "GET", "")
    if st != 200:
        print("[FATAL] 无法访问仓库（HTTP %s）：%s" % (st, repo.get("message")))
        sys.exit(2)
    st, ref = api(tok, "GET", "/git/ref/heads/" + BRANCH)
    if st != 200:
        print("[FATAL] 读取远端 %s 失败（HTTP %s）" % (BRANCH, st))
        sys.exit(2)
    head_sha = ref["object"]["sha"]
    print("远端 %s HEAD = %s" % (BRANCH, head_sha[:12]))

    st, tree = api(tok, "GET", "/git/trees/%s?recursive=1" % head_sha)
    if st != 200:
        print("[FATAL] 读取远端树失败（HTTP %s）" % st)
        sys.exit(2)
    if tree.get("truncated"):
        print("[FATAL] 远端树过大被截断，需要手动处理")
        sys.exit(2)
    remote = {e["path"]: e["sha"] for e in tree["tree"] if e["type"] == "blob"}

    local = local_tree()
    to_upload = [p for p in sorted(local) if remote.get(p) != local[p]]
    to_delete = sorted(p for p in remote if p not in local)

    print("差异：上传 %d 个文件，删除 %d 个文件" % (len(to_upload), len(to_delete)))
    for p in to_upload:
        print("  + %s" % p)
    for p in to_delete:
        print("  - %s（先备份到 _github_only_backup/）" % p)

    if os.environ.get("DRY_RUN"):
        print("[DRY-RUN] 未做任何改动")
        return

    # 删除前备份远端独有文件
    if to_delete:
        bdir = os.path.join(ROOT, "_github_only_backup")
        os.makedirs(bdir, exist_ok=True)
        for p in to_delete:
            st, blob = api(tok, "GET", "/git/blobs/" + remote[p])
            if st != 200:
                print("[FATAL] 备份远端文件失败：%s" % p)
                sys.exit(2)
            content = base64.b64decode(blob["content"])
            dest = os.path.join(bdir, p.replace("/", "__"))
            with open(dest, "wb") as f:
                f.write(content)
            print("  备份 -> %s" % dest)

    # 并发上传 blob（每请求 ~12s 网络开销，5 线程可把 39 个文件压到 ~2 分钟）
    def upload_one(p):
        with open(os.path.join(ROOT, p), "rb") as f:
            text = f.read().decode("utf-8")
        s, blob = api(tok, "POST", "/git/blobs", {"content": text, "encoding": "utf-8"})
        print("  上传 %s -> %s" % (p, "OK" if s == 201 else "HTTP %s" % s), flush=True)
        return p, s, blob
    entries = []
    with ThreadPoolExecutor(max_workers=5) as pool:
        for p, s, blob in pool.map(upload_one, to_upload):
            if s != 201:
                print("[FATAL] 上传 blob 失败：%s（HTTP %s）" % (p, s))
                sys.exit(2)
            entries.append({"path": p, "mode": "100644", "type": "blob", "sha": blob["sha"]})
    for p in to_delete:
        entries.append({"path": p, "mode": "100644", "type": "blob", "sha": None})

    msg = " ".join(sys.argv[2:]) if len(sys.argv) > 2 and sys.argv[1] == "--message" else \
        "sync: 本地 HEAD 快照同步到 main（内容级对齐）"
    st, new_tree = api(tok, "POST", "/git/trees", {"base_tree": head_sha, "tree": entries})
    if st != 201:
        print("[FATAL] 创建 tree 失败（HTTP %s）：%s" % (st, new_tree.get("message")))
        sys.exit(2)

    local_head_msg = subprocess.run(["git", "log", "-1", "--format=%s"], cwd=ROOT,
                                    capture_output=True, text=True, encoding="utf-8").stdout.strip()
    commit_msg = local_head_msg + "\n\n同步自本地 HEAD（内容级对齐；远端独有文件已备份）"
    st, commit = api(tok, "POST", "/git/commits",
                     {"message": commit_msg, "tree": new_tree["sha"], "parents": [head_sha]})
    if st != 201:
        print("[FATAL] 创建 commit 失败（HTTP %s）：%s" % (st, commit.get("message")))
        sys.exit(2)

    st, ref2 = api(tok, "PATCH", "/git/refs/heads/" + BRANCH, {"sha": commit["sha"]})
    if st != 200:
        print("[FATAL] 更新 %s 失败（HTTP %s）：%s —— 远端未改动，可重试" % (BRANCH, st, ref2.get("message")))
        sys.exit(2)

    print("完成：main %s -> %s（上传 %d，删除 %d）"
          % (head_sha[:12], commit["sha"][:12], len(to_upload), len(to_delete)))
    print("下一步：Render 面板 Manual Deploy latest commit，然后线上复核。")


if __name__ == "__main__":
    main()
