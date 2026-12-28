#!/usr/bin/env python3
"""免费模型多候选路由专项测试：故障转移 / 429切换 / 全挂回落 / 成本0 / free分组。"""
import os, sys, json, tempfile, shutil, threading, subprocess, time, urllib.request, urllib.error

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
PASS = FAIL = 0
def check(cond, name, *extra):
    global PASS, FAIL
    if cond: PASS += 1; print("  PASS", name)
    else: FAIL += 1; print("  FAIL", name, *extra)

_used_ports=set()
def free_port():
    import socket
    while True:
        s=socket.socket(); s.bind(("127.0.0.1",0)); p=s.getsockname()[1]; s.close()
        if p not in _used_ports:
            _used_ports.add(p); return p

def fake_upstream(port, mode):
    """mode: ok / 429 / 500 / down。返回 OpenAI 兼容响应或错误。"""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    ok_body=json.dumps({"choices":[{"message":{"role":"assistant","content":"from-%d"%port}}],
        "usage":{"prompt_tokens":100,"completion_tokens":50,"prompt_tokens_details":{"cached_tokens":20}}}).encode()
    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            if mode=="429": self.send_response(429)
            elif mode=="500": self.send_response(500)
            elif mode=="ok": self.send_response(200)
            self.send_header("Content-Type","application/json")
            if mode=="ok":
                self.send_header("Content-Length",str(len(ok_body)));self.end_headers();self.wfile.write(ok_body)
            else:
                b=json.dumps({"error":{"message":"sim %s"%mode}}).encode()
                self.send_header("Content-Length",str(len(b)));self.end_headers();self.wfile.write(b)
        def log_message(self,*a):pass
    srv=HTTPServer(("127.0.0.1",port),H)
    threading.Thread(target=srv.serve_forever,daemon=True).start()
    return srv

def start_server(tmp,port,registry):
    shutil.copy(os.path.join(ROOT,"server.py"),os.path.join(tmp,"server.py"))
    if os.path.exists(os.path.join(ROOT,"mailer.py")): shutil.copy(os.path.join(ROOT,"mailer.py"),os.path.join(tmp,"mailer.py"))
    shutil.copytree(os.path.join(ROOT,"web"),os.path.join(tmp,"web"))
    env=dict(os.environ);env.update({"PORT":str(port),"UPSTREAM_REGISTRY":json.dumps(registry),
        "MOMA_API_KEY":"x","FREE_API_KEY":"x"})
    return subprocess.Popen([sys.executable,"server.py"],cwd=tmp,env=env,
        stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)

def call(port,path,body=None,tok=None,key=None):
    h={"Content-Type":"application/json"}
    if tok:h["Authorization"]="Bearer "+tok
    if key:h["Authorization"]="Bearer "+key
    req=urllib.request.Request("http://127.0.0.1:%d%s"%(port,path),
        data=json.dumps(body).encode() if body is not None else None,headers=h,
        method="POST" if body is not None else "GET")
    try:
        with urllib.request.urlopen(req,timeout=30) as r:return r.status,json.loads(r.read().decode())
    except urllib.error.HTTPError as e:return e.code,json.loads(e.read().decode())

def spec(port,name,provider,group="free"):
    return {"base_url":"http://127.0.0.1:%d/v1"%port,"key_env":"FREE_API_KEY",
        "upstream_model":"deepseek-v4-flash-0731","name":name,"vendor":"测试",
        "group_id":group,"list_in":2.0,"list_out":8.0,
        "cost_in":0.0,"cost_out":0.0,"cost_cache_read":0.0,"cost_cache_write":0.0,"provider":provider}

def main():
    print("== 免费模型多候选路由专项 ==")
    os.environ["FREE_API_KEY"] = "test-key"
    import server as S
    # 单元：resolve_candidates
    check(S.resolve_candidates(None)==[],"None→空")
    check(len(S.resolve_candidates({"base_url":"x"}))==1,"dict→单候选")
    check(len(S.resolve_candidates([{"base_url":"x"},{"base_url":"y"},{}]))==2,"list→过滤无效")
    # 单元：多候选故障转移（mock 上游，不启服务）
    p429,pok,p500 = free_port(),free_port(),free_port()
    cands=[spec(p429,"A","p429"),spec(pok,"B","pOK"),spec(p500,"C","p500")]
    s1=fake_upstream(p429,"429");s2=fake_upstream(pok,"ok");s3=fake_upstream(p500,"500")
    try:
        result,used,attempts=S.upstream_completion_multi("m",cands,[{"role":"user","content":"hi"}],{})
        check("from-%d"%pok in result[0],"429后切到OK候选，拿到正确回复")
        check(used["provider"]=="pOK","记录实际成功的候选 pOK")
        check(attempts[0]["ok"] is False and attempts[1]["ok"] is True and len(attempts)==2,"attempts 记录切换过程")
        check(result[3]==20,"缓存命中 token 从成功候选解析=20")
    finally:
        s1.shutdown();s2.shutdown();s3.shutdown()
    # 单元：全挂抛错
    pdown=free_port();s4=fake_upstream(pdown,"500")
    try:
        try:
            S.upstream_completion_multi("m",[spec(pdown,"D","pdown")],[{"role":"user","content":"hi"}],{})
            check(False,"全挂应抛错")
        except RuntimeError as e:
            check("all 1 upstreams failed" in str(e),"全挂抛 RuntimeError 含尝试数")
    finally:s4.shutdown()

    # 端到端：在线实例验证 free 分组 + 多候选 + 成本0 + 回落
    import random,string
    tmp=tempfile.mkdtemp(prefix="fr_");port=free_port()
    okport=free_port()
    srv_ok=fake_upstream(okport,"ok")
    registry={"free-glm":[spec(free_port(),"down1","down1"),spec(okport,"ok2","ok2")]}
    p=start_server(tmp,port,registry)
    try:
        for _ in range(50):
            try:urllib.request.urlopen("http://127.0.0.1:%d/health"%port,timeout=1);break
            except Exception:time.sleep(0.15)
        em="fr_%s@t.com"%("".join(random.choices(string.ascii_lowercase,k=6)))
        st,j=call(port,"/api/auth/register",{"email":em,"password":"pass123","password2":"pass123"})
        tok=j["token"]
        st,ov=call(port,"/api/overview",tok=tok)
        check(any(g["id"]=="free" for g in ov.get("groups",[])),"free 分组已种入")
        check(any(m["id"]=="free-glm" for m in ov.get("models",[])),"free-glm 模型已上架",
              [m["id"] for m in ov.get("models",[])][:20])
        # 建 free 分组 Key
        st,j=call(port,"/api/key/create",{"name":"fr","group_id":"free"},tok)
        check(st==200,"建 free 分组 Key",st,j)
        k=j["key"]
        st,r=call(port,"/v1/chat/completions",{"model":"free-glm","messages":[{"role":"user","content":"hi"}]},key=k)
        check(st==200,"多候选调用成功（第一个挂→切第二个）",st,r)
        b=r.get("_billing") or {}
        check(b.get("via_upstream") is True,"via_upstream=True")
        check(b.get("provider")=="ok2","provider=ok2（实际成功候选）",b.get("provider"))
        check(b.get("cache_read")==20,"缓存命中=20")
        # 成本0：查 usage
        st,lg=call(port,"/api/logs",tok=tok)
        rec=(lg.get("logs") or [{}])[0]
        check(abs(float(rec.get("upstream_cost") or 0))<1e-9,"免费上游成本=0",rec.get("upstream_cost"))
        ua=rec.get("upstream_usage") or ""
        if isinstance(ua,str):
            try:ua=json.loads(ua)
            except:ua={}
        check(ua.get("provider")=="ok2" and len(ua.get("attempts",[]))==2 and ua["attempts"][0]["ok"] is False,"落库记录 provider 与切换 attempts",ua)
    finally:
        p.terminate();srv_ok.shutdown();shutil.rmtree(tmp,ignore_errors=True)
    print("\n========== 结果：PASS %d / FAIL %d =========="%(PASS,FAIL))
    return 0 if FAIL==0 else 1

if __name__=="__main__":sys.exit(main())
