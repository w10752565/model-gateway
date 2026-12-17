# AI 模型聚合网关 · 用户体系版（已上线）

按《产品手册 v1.2 / 管理手册 v1.2》口径实现的前端 + 后端。**带注册登录、用户数据隔离、可选持久数据库**。所有模型调用为本地模拟，不连真实模型、不扣真实资金。

## 🌐 线上地址（已部署·免费·自动 HTTPS）

```
https://huige-model-gateway.onrender.com/          ← 落地页
https://huige-model-gateway.onrender.com/login     ← 注册 / 登录
https://huige-model-gateway.onrender.com/console   ← 控制台（需登录）
```

- 托管平台：Render 免费层（$0/月，750 小时额度）
- 源码：`https://github.com/w10752565/model-gateway`
- ⚠️ 免费层 15 分钟无人访问会休眠，**首次打开需等 30-60 秒**唤醒，属正常现象

### 数据库模式（双模式，自动切换）
- **本地**：无 `DATABASE_URL` 时用 `data/gateway.db`（SQLite），双击即用、无需配置
- **云端**：配了 `DATABASE_URL`（Neon Postgres）→ 数据持久，用户/Key/余额/用量重启不丢
- 接线步骤见 `E:\API网站\Neon数据库注册与接线手册.md`

### 凭证体系（两套，互不混淆）
- **登录 token**（`sess-` 开头）：进控制台 `/api/*`，存浏览器 localStorage
- **API Key**（`sk-` 开头）：给 SDK 调 `/v1/*`，关联到注册用户，扣该用户余额
- 注册即送 ¥88 体验金；每个用户只能看到自己的 Key / 用量 / 工单

## 一、启动

需要 Python 3（本机已装 3.13）。在项目目录执行：

```bash
cd E:\API网站\gateway-prototype
python server.py
```

看到下面这行就成了（本地用 SQLite，**不用装任何包**；云端才需要 `pip install -r requirements.txt`）：

```
AI 模型聚合网关 · 用户体系版  （本地）
 数据库   sqlite  [本地文件]
 登录页   http://127.0.0.1:8765/login
 控制台   http://127.0.0.1:8765/console
```

浏览器打开 `http://127.0.0.1:8765/login` 注册一个账号（送 ¥88），或直接开 `/` 看落地页。停止服务：终端按 `Ctrl+C`。

> 本地想测持久 Postgres：设 `DATABASE_URL=postgresql://...` 环境变量再启动即可自动切换（需先 `pip install -r requirements.txt`）。

> 换端口：设环境变量 `PORT`，例如 `set PORT=9000 && python server.py`（Windows cmd）。

## 二、能干什么（对应手册章节）

| 功能 | 位置 | 手册对应 |
|---|---|---|
| 注册 / 登录（邮箱+密码，送体验金） | `/login` | 产品手册 §2 |
| 左下角账号区（头像+邮箱+退出登录） | `/console` 左下 | 竞品对齐 |
| 用户数据隔离（各看各的 Key/余额/用量） | 全站 | 管理手册 §2.2 |
| 落地页三招 / 价格对比 / 省钱计算器 | `/` | 产品手册 §1 |
| 三步接入 + curl 示例 | `/` → 接入 | 产品手册 §2、§4 |
| 总览（余额/调用/消费/Key数/模型） | `/console` | 产品手册 §3 |
| 创建 Key（返回完整 Key 一次）/ 吊销 | 控制台 → API Key 管理 | 产品手册 §5 |
| 用量明细（按时间/Key/模型/费用） | 控制台 → 用量明细 | 产品手册 §3 |
| 充值（模拟）/ Pass 占位 | 控制台 → 充值/Pass | 产品手册 §6 |
| 提工单 | 控制台 → 工单 | 产品手册 § — |
| OpenAI 兼容网关接口 | `/v1/chat/completions` | 产品手册 §4 |
| 模型列表接口 | `/v1/models` | 产品手册 §4 |

## 三、完整调用示例（终端跑）

```bash
# 1. 先去控制台创建一个 Key，拿到完整 key 串，替换下面 $KEY

# 2. 模型列表
curl http://127.0.0.1:8765/v1/models -H "Authorization: Bearer $KEY"

# 3. 聊天补全（OpenAI 格式，换 Base URL 即可用原 SDK）
curl http://127.0.0.1:8765/v1/chat/completions \
  -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"deepseek-chat","messages":[{"role":"user","content":"你好"}]}'
```

返回是标准 OpenAI `chat.completion` 结构，`choices[0].message.content` 里是本地模拟回复，并带 `_notice` 标注模拟与本次计费。

## 四、已验证（端到端）

- 无 Key / 错误 Key → 401；不存在的模型 → 404
- 创建 Key → 只返回一次完整 Key，库里只存哈希 + 尾号
- 聊天补全 → 返回 OpenAI 格式，usage 有 token 计数
- 计费 → 余额扣减可见（88 → 87.9998），用量明细落账
- 限流原型：单 Key 60 秒内 20 次（手册 D6 建议的简化版）
- 工单提交、充值、重置均可用

## 五、数据持久化

数据存在 `data/state.json`（Key 哈希、用量、余额、工单）。删掉该文件即恢复初始状态；控制台也有"重置原型数据"按钮。

## 六、部署到 Render 免费上云（15 分钟，自动 HTTPS）

**原理**：Render 免费层可跑 Python Web 服务（750 小时/月），自带 `https://xxx.onrender.com` 网址和免费 SSL 证书。本项目已做好全部适配（`render.yaml` + `PORT`/`0.0.0.0` 绑定），你只需注册账号、把代码推上 GitHub、点几下。

> ⚠️ 注册 GitHub + Render 账号这一步必须你本人做（要邮箱/手机验证）。我把后面的命令和配置全准备好了。

### 第 0 步：准备两个账号（你本人）
1. GitHub：https://github.com/signup （已有跳过）
2. Render：https://dashboard.render.com/register —— **用 GitHub 账号一键登录**最省事

### 第 1 步：把代码推到 GitHub
在本机打开终端（Git Bash 或 PowerShell），执行（把 `你的GitHub名` 换成你的）：

```bash
cd /e/API网站/gateway-prototype

git init
git add .
git commit -m "AI模型聚合网关原型 v1"
git branch -M main
git remote add origin https://github.com/你的GitHub名/model-gateway.git
git push -u origin main
```

推送时会弹窗要 GitHub 登录——用浏览器登录或 Personal Access Token 均可。
（先去 GitHub 网页点 **New repository**，名字填 `model-gateway`，**不要**勾选 README/.gitignore，创建后把上面 URL 里的 `你的GitHub名` 换成你的用户名。）

### 第 2 步：Render 一键部署（Blueprint）
1. Render 控制台右上角 **New → Blueprint**
2. 选刚推的 `model-gateway` 仓库 → 连接 GitHub 授权
3. Render 会**自动读取 render.yaml**，服务名 `model-gateway`，点 **Apply**
4. 等 2-5 分钟构建完成，状态变 **Live**

### 第 3 步：拿到网址
部署成功后，Render 给你一个网址，形如：

```
https://model-gateway.onrender.com
```

打开就是落地页；`/console` 是控制台；`/v1/chat/completions` 是网关 API。**HTTPS 自动免费配好，不用你管证书。**

### 常见坑（提前告诉你）
- **免费层休眠**：15 分钟没人访问会休眠，第一次打开要等 30-60 秒唤醒——正常现象，不是挂了。
- **数据不持久**：Render 免费层重启会清空 `data/state.json`，即 Key/余额/用量会重置。原型演示够用；要持久数据得挂数据库（见下节）。
- **端口**：已适配，Render 注入 `PORT=10000`，代码读 `RENDER=1` 自动绑 `0.0.0.0`，你不用改任何东西。

### 备选：手动建 Web Service（不用 Blueprint）
若 Blueprint 不顺，可 New → **Web Service**，手动填：
- Language: Python
- Build Command: `pip install -r requirements.txt`
- Start Command: `python server.py`
- 环境变量加 `RENDER=1`
- Health Check Path: `/health`
- Plan: Free

效果一样。

---

## 七、上线到什么程度 / 还缺什么（诚实说明）

按上面部署，你会得到一个**公网可访问、带 HTTPS 的原型站**——可以演示完整调用链路（建 Key、换 Base URL、curl 调用、看用量）。但它是**演示原型**，不是生产系统：

1. **模型是本地模拟** —— 调 `/v1/chat/completions` 返回的是模拟文本，不连真实大模型。要真调需接上游 API Key（手册 D2/D4 未定）。
2. **数据不持久** —— 免费层重启清空，Key/余额丢失。生产需接数据库（SQLite/Postgres）。
3. **支付是模拟的** —— 充值只改本地数字，没接微信/支付宝。
4. **自定义域名/备案** —— 送的 `onrender.com` 域名可直接用；要绑自己的域名（手册 D1 未定）在 Render 控制台加，境外服务无需国内备案。
5. **手册定稿** —— v1.2 第 0 节 D1~D10 待拍板项填平后再谈商业化。

---

*生成：2026-12-17 ｜ 对应手册 v1.2 送审版 ｜ Claw*

