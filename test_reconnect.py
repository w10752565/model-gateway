# -*- coding: utf-8 -*-
"""回归测试：Postgres 连接被服务端关闭后 Store 应自动重连（线上 502 根因）。

不连真实 Postgres：用一个 FakeConn 模拟 psycopg 连接被关闭后 cursor() 抛
OperationalError，验证 Store.query/execute 能重连并重试成功。
"""
import sys
import types
import importlib.util

PASS = 0
FAIL = 0


def check(cond, msg, extra=None):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  PASS", msg)
    else:
        FAIL += 1
        print("  FAIL", msg, extra if extra is not None else "")


def load_server_module():
    # 用本地 sqlite 模式加载（无 DATABASE_URL），只为拿到 Store 类
    import os
    os.environ.pop("DATABASE_URL", None)
    spec = importlib.util.spec_from_file_location("gw_server", "server.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeClosedConn:
    """模拟已被 Render/Neon 回收的 psycopg 连接：closed=True，cursor 抛连接关闭异常。"""
    closed = True

    def close(self):
        pass

    def cursor(self):
        raise RuntimeError("the connection is closed")


class FakeGoodConn:
    """重连后的健康连接：cursor().execute() 正常，fetchall 返回一行。"""
    closed = False

    def __init__(self):
        self.executed = []

    def close(self):
        self.closed = True

    def cursor(self):
        conn = self

        class Cur:
            def execute(self, sql, params=()):
                conn.executed.append((sql, params))
                if "closed" in str(sql):
                    raise RuntimeError("the connection is closed")
            def fetchall(self):
                return [{"v": "ok"}]
        return Cur()


def main():
    mod = load_server_module()
    Store = mod.Store

    print("== 1. pg 连接被关闭 -> query 自动重连 ==")
    s = object.__new__(Store)
    s.pg = True
    s._psycopg = None
    good = FakeGoodConn()
    s.conn = FakeClosedConn()
    s._new_conn = lambda: good
    rows = s.query("SELECT 1")
    check(rows == [{"v": "ok"}], "连接关闭后 query 重试成功", rows)
    check(s.conn is good and len(good.executed) == 1, "已换成新连接并执行查询")

    print("== 2. execute 同样能重连，且 SQL 占位符转换正确 ==")
    s2 = object.__new__(Store)
    s2.pg = True
    s2.conn = FakeClosedConn()
    good2 = FakeGoodConn()
    s2._new_conn = lambda: good2
    s2.execute("INSERT INTO t(v) VALUES(?)", ("x",))
    check(good2.executed == [("INSERT INTO t(v) VALUES(%s)", ("x",))],
          "pg 模式 ? -> %s 转换 + 重试执行", good2.executed)

    print("== 3. sqlite 模式不受影响（_conn_usable 恒 True） ==")
    s3 = object.__new__(Store)
    s3.pg = False
    s3.conn = object()  # 无所谓，sqlite 分支不检查
    check(s3._conn_usable() is True, "sqlite 模式始终视为可用")

    print("\n=========== 结果：reconnect PASS %d / FAIL %d ===========" % (PASS, FAIL))
    sys.exit(0 if FAIL == 0 else 1)


if __name__ == "__main__":
    main()
