#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""git 的 askpass 助手：username 输出 x-access-token，password 从 .gh_pat 读取。
用途：git push 时经 GIT_ASKPASS 提供凭据，token 不出现在命令行/日志里。"""
import os
import sys

arg = (sys.argv[1] if len(sys.argv) > 1 else "").lower()
if "username" in arg:
    print("x-access-token")
else:
    here = os.path.dirname(os.path.abspath(__file__))
    print(open(os.path.join(here, ".gh_pat"), encoding="utf-8").read().strip())
