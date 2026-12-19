#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""管理后台验收（隔离库 + 本地服务，不碰生产/不输出凭据）。
验证：8个admin API鉴权fail-closed、数据准确、分销口径、邮箱脱敏、
      用户管理只读、提现只读、核销幂等、密钥不进响应。"""
import os, sys, json, tempfile, time, sqlite3, urllib.request, urllib.error
ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
PASS = FAIL = 0
def check(cond, name, *extra):
    global PASS, FAIL
    if cond: PASS += 1; print("  PASS", name)
    else: FAIL += 1; print("  FAIL", name, *extra)

def free_port():
    import socket
    s=socket.socket(); s.bind(("127.0.0.1",0)); p=s.getsockname()[1]; s.close(); return p

def start_server(tmp, port):
    import shutil
    shutil.copy(os.path.join(ROOT,"server.py"), os.path.join(tmp,"server.py"))
    if os.path.exists(os.path.join(ROOT,"mailer.py")):
        shutil.copy(os.path.join(ROOT,"mailer.py"), os.path.join(tmp,"mailer.py"))
    env=dict(os.environ)
    for k in list(env.keys()):
        if k.endswith("_API_KEY") or k in ("DATABASE_URL","RENDER","IS_RENDER","PRODUCTION",
            "ADMIN_TOKEN","BACKUP_TOKEN","ALLOW_MOCK_BILLING","UPSTREAM_REGISTRY"):
            env.pop(k,None)
    env.update({"PORT":str(port),"PYTHONUNBUFFERED":"1","ADMIN_TOKEN":"t-admin","BACKUP_TOKEN":"t-backup",
                "RL_REGISTER":"1000","RL_LOGIN":"1000","RL_FORGOT":"1000","RL_RESET":"1000"})
    log=open(os.path.join(tmp,"server.log"),"w",encoding="utf-8")
    proc=__import__("subprocess").Popen([sys.executable,"server.py"],cwd=tmp,env=env,stdout=log,stderr=__import__("subprocess").STDOUT)
    for _ in range(80):
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/health"%port,timeout=2) as r:
                if r.status==200: return proc
        except Exception: pass
        if proc.poll() is not None: break
        time.sleep(0.15)
    return proc

def call(port,path,body=None,token=None,admin=None):
    h={"Content-Type":"application/json"}
    if token: h["Authorization"]="Bearer "+token
    if admin: h["X-Admin-Token"]=admin
    req=urllib.request.Request("http://127.0.0.1:%d%s"%(port,path),
        data=json.dumps(body).encode() if body is not None else None,
        headers=h, method="POST" if body is not None else "GET")
    try:
        with urllib.request.urlopen(req,timeout=10) as r: return r.status,json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try: return e.code,json.loads(e.read().decode())
        except Exception: return e.code,{}
    except Exception as e: return -1,{"error":str(e)}

def seed(tmp):
    db=os.path.join(tmp,"data","gateway.db")
    con=sqlite3.connect(db)
    con.execute("INSERT INTO users(id,email,pw_hash,salt,balance,created,status,partner,referral_code) VALUES('p1','partner@test.com','x','y',0,0,'active',1,'REFCODE')")
    con.execute("INSERT INTO users(id,email,pw_hash,salt,balance,created,status,referred_by) VALUES('b1','buyer@test.com','x','y',50,0,'active','p1')")
    con.execute("INSERT INTO orders(id,user_id,kind,pay,credit,status,created) VALUES('O1','b1','wallet',100,100,'paid',0)")
    con.execute("INSERT INTO orders(id,user_id,kind,pay,credit,status,created) VALUES('O2','b1','weekly',39,60,'pending',0)")
    con.execute("INSERT INTO commissions(id,partner_id,buyer_id,order_id,order_pay,rate,amount,created) VALUES('C1','p1','b1','O1',100,0.1,10,0)")
    con.execute("INSERT INTO payouts(id,user_id,kind,amount,account,status,created) VALUES('PO1','p1','withdraw',10,'acct','pending',0)")
    con.execute("INSERT INTO sub_invites(id,owner_id,token,name,max_uses,used,active,created) VALUES('I1','p1','tok','inv',5,2,1,0)")
    con.execute("INSERT INTO verify_audits(id,order_id,user_id,operator,payment_ref,amount,created) VALUES('A1','O1','b1','admin','txn001',100,0)")
    con.commit(); con.close()

def main():
    print("=== 管理后台验收（隔离库 + 本地服务）===")
    tmp=tempfile.mkdtemp(prefix="admin_")
    port=free_port()
    proc=start_server(tmp,port)
    try:
        seed(tmp)
        A="t-admin"
        # 1) 鉴权 fail-closed
        paths=["/api/admin/overview","/api/admin/orders","/api/admin/users","/api/admin/affiliates",
               "/api/admin/commissions","/api/admin/payouts"]
        for p in paths:
            st,js=call(port,p)
            check(st in (401,503) and js.get("error",{}).get("code") in ("BAD_ADMIN_TOKEN","ADMIN_DISABLED"),
                  f"无令牌拒绝 {p}",(st,js))
        st,js=call(port,"/api/admin/overview",admin="wrong")
        check(st==401,"错误令牌拒绝",(st,js))

        # 2) 概览
        st,ov=call(port,"/api/admin/overview",admin=A)
        check(st==200,"概览 200",(st,ov))
        check(ov.get("users")==2,"概览用户数=2",ov.get("users"))
        check(ov.get("pending_orders")==1,"概览待核订单=1",ov.get("pending_orders"))
        check("非上游实扣" in ov.get("today_rate_cost",{}).get("label",""),"费率成本标注非实扣")

        # 3) 订单 + 审计
        st,od=call(port,"/api/admin/orders?status=pending",admin=A)
        check(st==200 and len(od.get("orders",[]))==1,"待核订单列表=1",(st,od.get("orders")))
        check(od["orders"][0]["user_email"]=="bu***@test.com","订单用户邮箱脱敏",od["orders"][0].get("user_email"))
        check(len(od.get("audits",[]))==1,"核销审计=1",len(od.get("audits",[])))
        st,allod=call(port,"/api/admin/orders",admin=A)
        check(len(allod.get("orders",[]))==2,"全部订单=2",len(allod.get("orders",[])))

        # 4) 用户管理（只读+筛选+脱敏）
        st,us=call(port,"/api/admin/users",admin=A)
        check(st==200 and us.get("count")==2,"用户列表=2",(st,us.get("count")))
        check(all("@test.com" in u["email"] and "buyer@test.com" not in u["email"] for u in us["users"]),
              "用户邮箱脱敏",[u["email"] for u in us["users"]])
        st,usf=call(port,"/api/admin/users?affiliate=partner",admin=A)
        check(usf.get("count")==1,"推广者筛选=1",usf.get("count"))
        st,use=call(port,"/api/admin/users?email=buyer",admin=A)
        check(use.get("count")==1,"邮箱关键词筛选=1",use.get("count"))
        st,det=call(port,"/api/admin/user/b1",admin=A)
        check(st==200 and det["user"]["email"]=="bu***@test.com","用户详情+脱敏",(st,det.get("user")))
        check(len(det.get("orders",[]))==2,"用户详情订单=2",len(det.get("orders",[])))

        # 5) 分销管理（核心口径）
        st,af=call(port,"/api/admin/affiliates",admin=A)
        check(st==200,"分销汇总200",(st,af))
        a=af["affiliates"][0]
        check(a["referred_users"]==1,"分销推荐人数=1",a["referred_users"])
        check(a["invite_links"]==1,"邀请链接数=1",a["invite_links"])
        check(a["paid_orders"]==1,"带来付费订单=1",a["paid_orders"])
        check(abs(a["brought_revenue"]-100)<1e-6,"带来付费=100",a["brought_revenue"])
        check(abs(a["commission_total"]-10)<1e-6,"分成累计=10",a["commission_total"])
        check(abs(a["expected_commission"]-10)<1e-6,"理论分成=10",a["expected_commission"])
        check(a["level"]=="L1" and abs(a["rate"]-0.1)<1e-9,"等级L1费率0.1",(a["level"],a["rate"]))
        check(abs(af["total"]["total_brought_revenue"]-100)<1e-6,"总带来付费=100")
        st,ch=call(port,"/api/admin/affiliate/p1/chain",admin=A)
        check(st==200 and len(ch.get("chain",[]))==1,"推广链路=1",(st,ch.get("chain")))
        check(abs(ch["check"]["commission_sum"]-ch["check"]["expected_sum"])<1e-6,"分成核对:实际=理论",ch["check"])

        # 6) 分成逐笔
        st,cm=call(port,"/api/admin/commissions",admin=A)
        check(st==200 and abs(cm.get("sum_amount",0)-10)<1e-6,"分成合计=10",(st,cm.get("sum_amount")))
        check(cm["commissions"][0]["partner_email"]=="pa***@test.com","分成推广者邮箱脱敏")

        # 7) 提现只读
        st,po=call(port,"/api/admin/payouts",admin=A)
        check(st==200 and po.get("readonly") is True,"提现只读标记",(st,po.get("readonly")))
        check(po.get("pending")==1,"待处理提现=1",po.get("pending"))

        # 8) 核销幂等（复用现有端点）
        st,v1=call(port,"/api/admin/order/verify",{"order_id":"O2","expected_pay":39,"payment_ref":"txn002","operator":"admin"},admin=A)
        check(st==200 and v1.get("already_verified") is False,"核销待核订单成功",(st,v1))
        st,v2=call(port,"/api/admin/order/verify",{"order_id":"O2","expected_pay":39,"payment_ref":"txn002","operator":"admin"},admin=A)
        check(st==200 and v2.get("already_verified") is True,"重复核销幂等",(st,v2))
        con=sqlite3.connect(os.path.join(tmp,"data","gateway.db"))
        na=con.execute("SELECT COUNT(*) FROM verify_audits WHERE order_id='O2'").fetchone()[0]
        nb=con.execute("SELECT balance FROM users WHERE id='b1'").fetchone()[0]
        np=con.execute("SELECT COUNT(*) FROM plans WHERE user_id='b1' AND kind='weekly'").fetchone()[0]
        con.close()
        check(na==1,"核销审计恰好1条",na)
        check(abs(nb-50)<1e-6,"weekly订单不入钱包(钱包仍50)",nb)
        check(np==1,"weekly卡入账恰好1张",np)

        # 9) 密钥不泄露：响应里不出现令牌值
        st,ov=call(port,"/api/admin/overview",admin=A)
        check("t-admin" not in json.dumps(ov),"密钥不出现在响应",ov)

        print("\n========== 结果：管理后台 PASS %d / FAIL %d =========="%(PASS,FAIL))
        return 0 if FAIL==0 else 1
    finally:
        try: proc.terminate()
        except Exception: pass

if __name__=="__main__":
    sys.exit(main())
