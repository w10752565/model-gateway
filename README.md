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

### ✅ 线上持久库已接线（2026-12-17）
- Neon 免费项目 `model-gateway`（Singapore，PostgreSQL 18），专用角色 `gw_app`，连接串已配置为 Render 服务 `huige-model-gateway` 的环境变量 `DATABASE_URL`（**密码只存 Render，不入库、不进文档**）。
- 线上 `/health` 返回 `mode: postgres`；注册 / 建 Key / 调用扣费 / 用户隔离 / 数据看板指标全部实测通过；Render 重启后账号、余额、Key、用量均保留。
- 线上版本 commit `804198a6`（P0+P1+P2+数据看板 + 并发竞态修复）；本地对应 `c3d0604`（同一改动，hash 不同源于网页提交与 git 提交元数据差异）。
- 注意：GitHub 网页上传会把多文件拍平到根目录，`web/console.html` / `web/login.html` 要用网页编辑器按路径单独修正；已校验线上实际读取 `web/` 子目录。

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

---

## 八、P0+P1：分组计费内核 + 控制台（2026-12-17 升级）

仿 HeyRoute 功能结构（自有品牌、中文界面，不照抄其名称/文案/logo）：

- **P0 计费内核**
  - 分组：`standard` 标准(50%) / `fast` 高速(35%) / `claude`(20%) / `gpt`(25%)；12 个模型双价（官方标价 ↔ 本站价 = 标价 × 分组折扣）
  - Key 限制：分组、允许模型、IP 白名单(CIDR)、消费封顶、过期时间、启停/吊销；细分错误码 `invalid_api_key / api_key_disabled / api_key_expired / ip_not_allowed / model_not_found / model_not_allowed_for_key / api_key_quota_exhausted / insufficient_user_quota`
  - 分项计费：Input / Cache read / Cache write / Output × 标价 × 分组折扣（模拟：单轮写 10% 缓存，多轮命中 50% 缓存读）
  - 四层余额：体验券 → 月卡(每日额度，CST 0 点重置) → 7天卡(整池) → 钱包；可切「钱包优先」；单请求可跨层拆扣
  - 注册送 ¥88 钱包 + ¥8 新人体验券（限标准分组，30 天）
  - 订单 / 发票（模拟支付，不接真渠道）
- **P1 控制台**：总览 / API Key / API 用量(按 Key 分段柱图+RPM/TPM) / 用量日志(消费·错误·充值 tab + 成本明细展开) / 充值·订单·发票 / 工单 / 账户设置(改密码)
- 数据库：老库自动补列迁移；备份导出/还原(backup_db.py / restore_db.py) 已同步新增 5 张表
- 自测：`python test_p0p1.py`（临时目录独立实例，不碰正式数据，90 项断言）

---

## 九、P2：子账户 / 推广分佣 / 兑换码 / 签到 / 工单升级（2026-12-17）

- **子账户（团队）**
  - 主账号开关 `users.sub_enabled`（默认关）：关闭时邀请失效、成员 Key 调用返回 `403 sub_accounts_disabled`
  - 邀请链接（`/login?invite=TOKEN`）：限人数 `max_uses` + 有效期 `expires_days` + 可撤销；注册即成为子账户（无注册赠金/体验券）
  - 主账号可直接新建成员（邮箱 + 初始密码 + 消费封顶）
  - 成员独立登录、独立 Key、独立用量/日志；**费用从主账号余额按扣费顺序扣**（usage 记 `payer_id` / `member_email`，主账号总览/日志/日图可看成员归属；子账户总览只统计自己、余额与卡券显示主账号的）
  - 成员消费封顶 `spend_cap`：累计实扣 ≥ 封顶返回 `402 member_quota_exhausted`；可随时改封顶 / 停用启用
  - 子账户禁止：充值/买套餐（`403 SUB_ACCOUNT_FORBIDDEN`）、兑换码、签到、推广分佣、子账户管理
- **推广分佣**
  - 自助成为渠道伙伴 → 生成专属推广码 `RXXXXXX`，链接 `/login?ref=CODE`；注册时归因锁定 `users.referred_by`
  - 等级按「有效付费用户数」（被推荐人至少 1 笔已支付订单）：L1 推广员 10%（0 起）/ L2 金牌推广 15%（≥3）/ L3 城市合伙人 20%（≥10）
  - 每笔被推荐人已支付订单按推荐人当下等级记佣金（`commissions` 表 + `commission_balance/total_commission`）
  - 佣金可「转余额」（即时入钱包）或「申请提现」（最低 ¥1，生成 `payouts` 待处理单）
- **兑换码**：管理员 `POST /api/admin/redeem/gen`（请求头 `X-Admin-Token: $ADMIN_TOKEN`，凭据只从环境变量读、无默认值）批量生成；kind = `wallet` / `voucher` / `weekly` / `monthly`，可设 `value / days / daily / scope_group / max_uses / expires_days / count`；用户侧 `POST /api/redeem` 兑换（错误码 `REDEEM_INVALID / REDEEM_EXPIRED / REDEEM_USED / REDEEM_DUPLICATE`），日志 tab 新增「兑换」
- **每日签到**：`POST /api/checkin` 每日一次（北京时间自然日），基础 ¥0.10，连续第 7 天（及每满 7 天）额外 ¥0.50；断签重置；记录 `checkins` 表
- **工单升级**：分类（配额、计费与退款 / API 与模型调用 / Key 与账户 / 子账户与团队 / 推广与佣金 / 其他）+ 优先级（普通/高/紧急）+ 正文；线程消息 `ticket_messages`（user / system）；每一步（提交、回复、结案）发邮件通知（`mailer.send_text`，未配授权码则记演示备注 `email_sent=0`）；一键结案后不可再回复（`TICKET_CLOSED`）
- 控制台：新增「子账户」「推广分佣」页；充值页加兑换码面板；总览加签到按钮与子账户提示条；工单页重做（分类/优先级/摘要/线程弹窗/回复/结案）；日志加「兑换」tab；登录页支持 `?invite=` / `?ref=` 自动切注册并归因
- 备份：`backup_db.py` / `restore_db.py` / `/api/backup/export` 表清单已补 7 张新表；`/api/reset` 主账号重置会清名下成员与邀请
- 自测：`python test_p2.py`（P2 105 项断言）+ `python test_p0p1.py`（回归 90 项）全过

---

## 十、控制台改版：参考 HeyRoute 的数据看板布局（2026-12-17）

- **`/api/overview` 新增 `dash` 数据块**（原字段全部保留）：陪伴天数 `days_with_us`、连续活跃 `streak`、近 7 天活跃桶 `activity`、请求总数/尝试数/成功率、近 7 天实付/官网价/节省/缓存价值、使用类型画像 `persona`（新手上路/轻量问答者/均衡使用者/内容产出者/深度推理者）、Top5 模型分布 `model_top`、活跃度排名 `percentile`（按付费账号归并，前 N%）、连续活跃里程碑 5/10/15 天、模型数/分组数；全部由 `usage` 实时汇总，不新增表。
  - 缓存价值 = Σ 命中 tokens ×(输入标价 − 缓存读标价)× 分组折扣 / 1e6，与 `compute_cost` 口径一致。
  - 子账户口径：只统计自己的用量；余额仍显示主账号。
- **`web/console.html` 重构（浅色主题 + 左侧分组导航）**：
  - 侧栏分组：数据看板 / 开发者（API Key、使用日志、API 用量）/ 钱包（钱包总览）/ 团队与营销（子账户、渠道推广）/ 帮助与支持（消息与支持、模型与接入）；底部账号区保留「账户设置 / 退出登录」。
  - 顶栏：首页 / 控制台 / 模型 / 帮助与支持 + 中文 chip + 邮箱 · 钱包余额。
  - 数据看板：提示条（近 7 天失败调用 → 一键跳到「使用日志 · 错误」tab）、问候卡（陪伴 N 天 + 近 7 天活跃度柱）、四张 KPI（请求总数 / Token 用量 / 为你节省 / 当前余额+补充额度）、三张卡（使用类型+连续活跃里程碑 / 模型与接口成功率+调用分布 / 成本与节省实际支付+官网价成本+缓存价值）。
  - 「模型价目 + 快速开始 curl」移到新页「模型与接入」；「我的卡 / 券」移到「钱包总览」。
- **自测**：新增 `test_dash.py`（61 项：看板指标/画像/排名/缓存价值/子账户口径/页面元素），三套合计 **PASS 256 / FAIL 0**；另用本机 Chrome 真实浏览器（CDP）登录演示账号，逐项点击 9 个菜单 + 「查看错误日志」「补充额度」，展开错误明细，无 JS 错误；1440 宽整页截图见仓库上级目录 `控制台数据看板_验收截图.png`。
- 原型说明：模型仍为模拟、支付仍为模拟；未推送未部署。

---

## 十一、P3-P7 全量补齐（2026-12-17）

> 依据 REA 对 heyroute.ai 的静态 bundle 逆向（74 路由 / 27 API / 7 分组），把之前缺失的功能补齐。分析报告：`E:/API网站/HeyRoute_REA深度分析报告_v1.0.md`

- **P3 多协议**：`/v1/responses`、`/v1/messages`(+count_tokens)、`/v1beta/models/{m}:generateContent`、`/v1/images/*`、`/v1/videos/*`、余额查询三接口、`/v1/stream/chat/completions` SSE；统一 `gateway_call()` 内核复用鉴权/限流/计费。
- **P4 公开页**：`/pricing`（7 分组双价，配置来自 REA 抓取）、`/docs`（5 类 40 篇）、`/speedtest`、`/privacy-policy`、`/refund-policy`、`/user-agreement`，`/api/pricing` 公开接口。
- **P5 用户增强**：注册验证码挑战/校验、用户名查重、站内消息（收件箱/未读/已读）、邮件通知分类、批量建 Key。
- **P6 渠道与钱包**：渠道路由/上游线路（API Key 只存哈希）/Key 池；人民币钱包、应收账款、授信发放（自动入账+站内信）。
- **P7 企业与运营**：企业客户/额度/账单/报价，运营 analytics/营销看板/agent-ops/部署/边缘池/服务状态/支持管理，统一 `ops_records` 表。
- 新表：inbox / captchas / notify_prefs / channel_routes / upstreams / key_pools / receivables / credit_grants / rmb_wallet / ops_records（备份脚本已同步）。
- 自测：新增 test_p3~test_p7，八套合计 **PASS 361 / FAIL 0**；本地真实浏览器逐页点击新模块 + 6 个公开页均渲染正常。
- 外部依赖（真模型/真支付/OAuth）按辉哥定的策略做 adapter 留位、默认 mock，未接真实凭证。

### 部署记录（2026-12-17）
- GitHub 最新 commit `e580cd61`，Render 已部署成功（Build succeeded）；线上 `/health` = `mode: postgres`。
- 线上端到端验收：`/pricing` `/docs` `/speedtest` `/privacy-policy` 均 200；控制台 `finance/channel/enterprise/ops` 四页浏览器点击正常；`/v1/responses`、`/v1/messages` 线上真实扣费成功（Postgres 模式）。
- 注意：GitHub 网页上传会把 `web/` 拍平，本次用「web 目录上传 + 网页编辑器按路径修正」保证 `web/console.html`/`login.html`/`index.html` 与新增 6 页都在正确子目录，已逐个核验内容。

---

## 十二、免费模型路由出口（2026-12-18）

- **Skill**：`~/.workbuddy/skills/free-model-router/`（SKILL.md + scripts/free_router.py，纯标准库）。四个子命令：`providers`（列 Provider/所需环境变量）、`discover`（拉实时 /v1/models 筛免费模型，无 Key 用内置白名单）、`registry`（生成多候选 UPSTREAM_REGISTRY，默认末尾追加移动云兜底，`--no-fallback` 关闭）、`health`（逐个测活）。
- **内置 8 家免费 Provider**：OpenRouter :free / Gemini Flash / Groq / 智谱 GLM / 硅基流动 / 魔搭 / NVIDIA NIM / Cloudflare Workers AI。Key 全走环境变量占位，脚本不写死。
- **网关改动**：`resolve_candidates()` 兼容 spec 为 dict 或 list；`upstream_completion_multi()` 按序尝试，429/5xx/超时自动切下一家，全挂回落移动云→本地模拟；新增 `free` 分组（pct=0.1）；免费成本 0 修正（`0.0 or 2.0` 的坑）。
- **真 bug 修复**：`upstream_cost()` 里 `spec.get("cost_in",2.0) or 2.0` 把合法成本 0.0 当假值 → 免费上游被算成付费价；改成显式 `is not None` 判断。
- **自测**：新增 `test_free_router.py` 17 项；十套合计 **PASS 401 / FAIL 0**。同步修正 test_p0p1/test_dash 里写死的分组数（4→5）。
- **线上**：commit `8787d0db`，Render 部署成功；线上 free 分组已种入，老移动云链路正常。
- **待用户提供 Key**：目前只有智谱 Key（且已无免费模型，空白名单），其余 7 家需用户注册拿 Key 后填环境变量，Skill 的 registry 才能真跑免费路由。

---

## 十三、移动云上游切换到 V4.1-Flash-1017 企业版（2026-12-18）

- 新增**上游模型别名层** `UPSTREAM_MODEL_ALIAS`（可用环境变量 `UPSTREAM_MODEL_ALIAS` JSON 覆盖）：默认把 `deepseek-v4-flash-0731` → `deepseek-v4.1-flash-1017`。`upstream_completion()` 转发时用 `upstream_model_id()` 替换，注册表/密钥/对外模型 id 全不动。
- 好处：以后换上游版本只改一个别名（或环境变量），不用改注册表、不用碰密钥。
- 1017 企业版价格与 0731 相同（入2/出8/缓存0.04，闲时1/4/0.02）；忙闲时段：工作日 9-12/14-18 高峰，其余闲时。
- 自测 `test_model_alias.py` 4 项；十套全量 405 项 PASS。GitHub `64f34cde`，Render 部署成功。
- 线上实测：HTTP 200，回复带 `[思考过程]`、`usage.completion_tokens_details.reasoning_tokens=20`（V4.1 推理特征），扣费 ¥0.000137、成本 ¥0.000234，与官方价吻合。确认 1017 已生效。

---

## 十四、1017 作为独立模型上架（Harness 可选，2026-12-18）

- 辉哥真实诉求：在 Harness 客户端的模型下拉里能**直接选到 `deepseek-v4.1-flash-1017`**；旧的 0731 选了没输出、不能用。
- 之前只加了内部别名（对外还是 0731），Harness 看不到新名字 → 这次把 1017 作为**独立模型上架**：
  - `server.py` 新增 `_builtin_upstreams()` 内置注册项（`deepseek-v4.1-flash-1017` 和 `deepseek-v4.1-flash`），复用 MOMA_API_KEY，不依赖环境变量注册表、不覆盖已有配置。
  - seed 自动上架到 models 表（standard 组，标价 2/8），`/v1/models` 对外可见。
  - `upstream_model_id()` 保证 1017 转发用自己（不被 0731 的别名误伤）；0731 仍别名到 1017，兼容老 Harness。
- 测试 `test_model_visible.py` 7 项；十二套全量 **PASS 412 / FAIL 0**。GitHub `931057e2`，Render 部署成功。
- 线上实测：`/v1/models` 7 个模型含 1017 与 4.1-flash；用 1017 调用 HTTP 200、回复带 `[思考过程]`、扣费 ¥0.000097。
- 注意：1017 企业版有 max_tokens 限制时回复可能先出思考过程、content 为空——Harness 若设了很小 max_tokens 会看到空正文，属正常，调大即可。


---

## 十五、生产安全配置（P0 整改，2026-12-18）

> 以下为**本地待审分支**改动，**未部署生产**。上线严格按 `P0整改报告_20261218.md` 第五节清单执行。

### 生产开关与启动强校验
- Render 必须显式设 `PRODUCTION=1`（`render.yaml` 已加）；云端未设置则启动失败。
- 生产必需环境变量（**值只在 Render 面板配置，不写源码/仓库/日志/报告**）：`DATABASE_URL`、`ADMIN_TOKEN`、`BACKUP_TOKEN`、`UPSTREAM_REGISTRY`。缺任一启动失败。
- `PRODUCTION` 与 `ALLOW_MOCK_BILLING` 不得同时开启；生产禁止 mock 回答或把 mock 当真实调用计费。
- 生产注册不发可用于付费上游的额度；未配置能力返回 503 不扣费。

### 核销与账本
- 充值只建待核订单（`pending`），零余额变化/零开票/零佣金；管理员 `POST /api/admin/order/verify`（`X-Admin-Token: $ADMIN_TOKEN`）核对收款流水后入账。
- 原子 CAS：仅当订单从 `pending` 翻到 `paid` 且影响 1 行才入账，并发重复核销只成功一次。
- 账本分流：普通钱包订单入 `users.balance`；人民币钱包订单入 `rmb_wallet.balance`，互不混淆。
- 每次核销写 `verify_audits`：订单号、操作人 `operator`、交易凭据引用 `payment_ref`、金额、时间。

### 注册与邮箱验证（2026-12-28）
- 注册表单精简为「邮箱 + 密码」两个输入框：去掉用户名、确认密码、算术验证码（验证码端点保留，带了 token 仍严格校验，可选）。
- 生产模式注册后即向邮箱发送验证邮件：6 位验证码（24 小时有效，最多 5 次尝试）+ 一键链接 `/login?verify=<code>&email=<email>`；重复点击链接幂等返回。
- SMTP 未配置/发送失败时 fail-closed：不留可用验证码，注册响应如实告知，用户可在控制台「账户设置」重发（`POST /api/auth/resend-verification`，限 3 次/5 分钟）。
- 生产模式下未验证邮箱不能每日签到（`EMAIL_NOT_VERIFIED`），关闭"零门槛批量薅签到余额"的口子；验证后恢复。
- 相关端点：`GET /api/auth/verify`、`POST /api/auth/resend-verification`；验收见 `test_email_verify.py`（20 项）与 `test_p0_captcha.py`（新语义 15 项）。

### 备份（凭据只走请求头）
- `backup_db.py` 在线备份从环境变量读 `BACKUP_TOKEN`，通过 `X-Backup-Token` 请求头调用 `/api/backup/export`；**URL 不再带 token**，源码无默认值。
- 服务端 `/api/backup/export` 只认 `X-Backup-Token` 头，旧 `?token=` 查询参数一律 401；`BACKUP_TOKEN` 未配置则 503。
- `ADMIN_TOKEN` 与 `BACKUP_TOKEN` 是两个独立凭据，不得相同、均无默认值。
- 定时任务 `install_backup_task.bat` 运行前检查 `BACKUP_TOKEN` 环境变量存在（值不写入脚本/任务/日志）。

### 测试
- 生产配置/核销/预留/能力分离/备份凭据见 `test_p0_hardening.py`、`test_p0_verify.py`、`test_p0_atomic.py`、`test_p0_startup.py`。
- 全部使用隔离 SQLite + 本地桩，未连生产库、未调真实付费上游。
