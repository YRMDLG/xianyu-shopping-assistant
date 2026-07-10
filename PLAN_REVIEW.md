# `PLAN.md` 审阅报告、改进建议与对话留档

> 审阅日期：2026-07-11  
> 被审阅文件：`F:\MyCode\xianyu-ai-monitor\PLAN.md`  
> 上游项目：`tristanwqy/GooFish-AIMonitor`  
> 上游版本：`v0.1.5`  
> 报告性质：解释型审阅 + 修改参考  
> 本次操作：只新增本报告，不修改原 `PLAN.md`

## 1. 文档边界

本报告尽可能完整地收录以下内容：

- 对现有 `PLAN.md` 的全部审阅结论。
- 本地项目状态和上游仓库的可核查证据。
- 每项结论背后的公开分析依据和决策理由。
- 按严重程度整理的全部改进建议。
- 对每一个现有 Action 的具体修改意见。
- 推荐的新 Phase/Action 结构。
- 本轮用户可见对话的记录和摘要。

本报告不包含以下内容：

- 模型隐藏的内部思维链、逐 token 推理或未公开的内部草稿。
- 系统提示词、开发者提示词、工具认证信息或 GitHub Token。
- 与结论无关的原始工具调用细节。

不能公开的隐藏思维链由“分析依据与推理摘要”代替。该部分使用“事实 -> 风险 -> 结论 -> 建议”的形式，保证结论可以独立复核。

## 2. 执行摘要

现有计划的总体方向正确，但还不适合直接交给 `dev-loop` 执行。

计划做得较好的部分：

- 选择的上游仓库、`v0.1.5` Release 和 MIT 许可证都真实存在。
- 安全边界写得比较明确：默认只读、人工登录、禁止验证码绕过、禁止指纹伪造和账号池。
- 大部分列出的上游源码和测试路径真实存在。
- Markdown 表格、Action 编号、状态值和依赖格式基本符合 `dev-plan` 模板。
- 已经意识到 AI 应使用结构化输出、失败时不应默认放行。
- 已考虑 Windows 安装包、Chromium、自检、SHA-256 和人工在线冒烟。

当前最严重的问题：

1. 项目目录还不是 Git 仓库，Action 1.1 没有定义可执行的上游导入流程。
2. 上游正式基线是 Python 3.12，而计划把它降到 3.10，却只安排了两个局部测试。
3. “强制只读”没有覆盖 CLI、Pipeline 和底层收藏模块。
4. AI 缓存目标无法由当前数据模型和 Action 3.2 列出的三个文件实现。
5. 风控熔断只覆盖搜索页，没有覆盖首页、收藏列表和详情页。
6. 多个验证命令不能证明其对应的验证预期。
7. 登录态、数据库、日志和安装包被写成普通“涉及文件”，与每 Action 自动提交存在冲突。
8. Windows 构建脚本当前没有计划所假设的 `-CheckOnly`、`safe` 模式和 SHA 文件生成能力。
9. 一次人工采集不能同时验证成功路径、去重和风控暂停。

结论：建议先重写 Phase 1、Action 2.4、Action 2.5、Phase 3 和 Phase 4，再开始实现。

## 3. 已核验事实

### 3.1 本地项目状态

审阅时，`F:\MyCode\xianyu-ai-monitor` 中只有：

```text
PLAN.md
```

目录中没有：

- `.git/`
- 上游源码
- `pyproject.toml`
- `frontend/`
- `tests/`
- 项目级 `AGENTS.md`

因此，现有计划中的文件路径虽然大部分与上游相符，但在本地都尚不存在；所有验证命令也暂时无法执行。

### 3.2 上游身份

已通过已认证的 GitHub CLI 只读核验：

- 仓库：`https://github.com/tristanwqy/GooFish-AIMonitor`
- 仓库未归档，不是 Fork。
- 默认分支：`main`
- 最新 Release：`v0.1.5`
- 发布时间：2026-06-29
- 许可证：MIT
- `v0.1.5` 是 annotated tag。
- Tag 对象：`69a9dd29eaaa992b0148ef5c0b6d2c62da022160`
- 解引用后的提交：`c4116b3bd0a3976261d0d6117a3152084dd9851d`
- LICENSE 原版权行：`Copyright (c) 2026 WEI Qiyun`

计划不能只记录 `v0.1.5` 这个可移动的名称，还应固定其 commit SHA。

### 3.3 上游技术契约

上游 `v0.1.5` 的明确约束：

- `pyproject.toml`：`requires-python = ">=3.12"`
- Pyright：Python 3.12
- Release Workflow：Python 3.12、Node 22
- Docker：Python 3.12；Node 镜像与发布工作流版本不完全相同
- 前端：React 18、Vite 5.4
- Python 测试文件：19 个
- 搜索到的 Python 测试函数定义：106 个
- 前端测试文件：0 个
- GitHub Workflow 只有 Release 构建，没有独立 pytest/前端测试 CI

上游的权威验证包括：

```text
pytest
pyright
npm run build
```

现有计划没有把 Pyright 纳入最终验证。

### 3.4 上游真实模块关系

与本计划直接相关的主要调用链：

```text
Web 收藏：web/app.py -> web/runner.py -> service.py -> favorite.py
CLI 收藏：cli.py -> pipeline.py -> favorite.py
搜索：service.py -> search.py -> Playwright
收藏刷新：web/runner.py -> service.py -> favorites_list.py / price_monitor.py
详情核活：web/runner.py -> service.py -> liveness.py
AI：service.py -> review.py -> OpenAI 兼容接口
配置：config.py -> storage/orm.py -> web/dto.py -> Settings.jsx
数据库升级：storage/orm.py -> storage/migrate.py
```

这说明“只读”“风控熔断”“配置校验”和“AI 缓存”都不是单文件局部修改。

### 3.5 上游 Windows 构建现状

当前构建流程实际是：

```text
前端构建
  -> PyInstaller onedir
  -> copy_browsers.py 拷贝 Playwright Chromium
  -> 打包程序 --selfcheck
  -> Inno Setup 生成 EXE
```

当前 `packaging/build_windows.ps1`：

- 只有一个字符串参数 `Version`。
- 没有 `[switch]$CheckOnly`。
- 没有安全模式或 Flavor 参数。
- 传入 `safe` 只会把版本号变成 `safe`。
- 不生成 `SHA256SUMS.txt`。
- 会删除并重建项目内的 `dist/` 和 `build/`。

当前 `.gitignore` 已忽略 `data/`、`.env`、`.venv/`、`dist/`、`build/`，但没有忽略 `packaging/Output/`。

## 4. 分级问题与全部改进建议

## 4.1 P0：执行阻断问题

### P0-1：Git 导入流程没有定义

对应位置：`PLAN.md:L24-L36`

事实：

- 当前目录不是 Git 仓库。
- 当前目录非空，已经存在 `PLAN.md`。
- Action 1.1 同时承担导入上游、许可证审计、研究文档、Git 历史和首个定制提交。
- “上游源码机械导入”和“自定义修改不能在同一提交”与现有 Action 边界冲突。

风险：

- 直接 `gh repo clone ... .` 会因目录非空而失败。
- 先提交本地 `PLAN.md` 再合并上游，会形成无关历史，增加导入复杂度。
- `git merge-base --is-ancestor v0.1.5 HEAD` 不能证明 tag 来自指定上游。
- 本地 tag 可以被错误创建或移动，现有验证仍可能通过。

建议：

1. 把 Action 1.1 拆成“建立上游 Git 基线”和“许可证/风险审计”两个 Action。
2. 明确选择一种导入方式：
   - 在临时空目录 clone 固定 tag，然后迁入目标目录；或
   - 在当前目录 `git init`，添加 upstream，fetch 固定 tag，从固定 SHA 建立分支，再提交未跟踪的 `PLAN.md`。
3. 同时记录 tag、tag object、commit SHA、remote URL 和获取日期。
4. 第一个定制提交只包含 `PLAN.md`、`.gitignore`、`docs/RESEARCH.md` 等定制文件。
5. 明确每个 Action 验证通过后调用 `git-commit` 技能，并把本次 `PLAN.md` 状态更新纳入同一提交。

建议验证内容：

```powershell
git remote get-url upstream
git rev-parse "v0.1.5^{commit}"
git merge-base --is-ancestor v0.1.5 HEAD
```

其中 `git rev-parse` 的结果必须等于：

```text
c4116b3bd0a3976261d0d6117a3152084dd9851d
```

### P0-2：敏感运行态和二进制产物可能进入提交

对应位置：`PLAN.md:L214`、`PLAN.md:L228`

问题文件：

- `data/storage_state.json`
- `data/xianyu.db`
- `data/app.log`
- `packaging/Output/*.exe`
- `packaging/Output/SHA256SUMS.txt`

风险：

- `storage_state.json` 可能包含 Cookie 和登录态。
- SQLite 数据库可能包含商品、卖家、监控条件和本地配置。
- 日志可能包含异常响应、URL、Token 或 Authorization 信息。
- 安装包体积大，不适合作为普通源码提交。
- 全局流程要求每个 Action 验证后提交，容易让“涉及文件”被误理解为应暂存文件。

建议：

1. 将这些文件从“涉及文件”改为“运行产物（禁止提交）”。
2. 在第一个定制 Action 中补充 `.gitignore`：

```gitignore
packaging/Output/
*.db
*.db-shm
*.db-wal
*.log
*.log.*
```

3. 保留上游已有的 `data/`、`.env`、`.venv/`、`dist/`、`build/` 忽略规则。
4. 每次提交前验证敏感路径均未被跟踪。
5. 安装包应进入 Release 或外部制品目录，而不是 Git 历史。
6. 增加自动 secret scan，而不是只靠人工查看日志。

## 4.2 P1：高风险设计问题

### P1-1：Python 3.10 与上游发布基线冲突

对应位置：`PLAN.md:L7`、`PLAN.md:L22`、`PLAN.md:L38-L50`

事实：

- 本机默认 Python 是 3.10.0。
- 上游要求 Python 3.12+。
- 上游发布和类型检查都基于 3.12。
- 当前源码没有发现明显只能在 3.11/3.12 使用的语法，但这不能证明依赖、打包和类型检查支持 3.10。

风险：

- 把 `requires-python` 改成 3.10 只能改变声明，不能证明兼容。
- 宽松的 `>=` 依赖可能在未来解析到不再支持 3.10 的版本。
- 只跑 `test_cli_smoke.py` 和 `test_config.py` 会漏掉数据库、Web、Playwright、AI 和打包问题。
- Python 3.10.0 是该大版本的早期补丁版本，不适合作为长期交付基线。

首选建议：

- 为该项目单独安装 Python 3.12，并保留上游发布基线。

如果必须支持 Python 3.10：

1. 把 Action 命名改为“Python 3.10 兼容性移植”。
2. 同步修改 `pyproject.toml`、Pyright 配置、Docker、Release Workflow、构建脚本和文档。
3. 固定到最新可用的 Python 3.10 补丁版本，而不是 3.10.0。
4. 锁定 Python 依赖版本。
5. 验证 `compileall`、全量 pytest、Pyright、前端构建和 Windows 安装包。
6. 如果 3.10 不是明确业务约束，应避免引入这项额外维护成本。

### P1-2：只读改造遗漏 CLI 和底层写路径

对应位置：`PLAN.md:L113-L139`

现有写路径不止 Web：

```text
web/app.py -> web/runner.py -> service.py -> favorite.py
cli.py -> pipeline.py -> favorite.py
```

问题：

- Action 2.5 只列 `service.py`、`web/app.py` 和测试。
- 上游 CLI 默认可能收藏，只有特定 dry-run 路径不写。
- 前端 `api.js` 仍调用 approve 接口。
- `Recommendations.jsx`、`Drops.jsx` 和通知事件仍使用“收藏”语义。
- 隐藏按钮不能证明后台写入口不存在。

建议：

1. 明确只读是系统级不变量，而不是前端展示策略。
2. 覆盖 `cli.py`、`pipeline.py`、`favorite.py`、`service.py`、`web/runner.py`、`web/app.py` 和 `frontend/src/api.js`。
3. 删除平台写函数，或使其在所有模式下明确拒绝执行。
4. 把“批准”重新定义为本地候选状态，不设置远端 `favorited` 语义。
5. 重新检查 Favorite、Drop、Event 和邮件通知的业务含义。
6. 后端测试应断言平台写函数调用次数为 0。
7. API 测试应断言原平台写路由不存在、返回 404/405，或只能改变本地状态。
8. CLI 测试必须覆盖默认运行路径，而不只测试 Web。

### P1-3：是否保留收藏降价监控没有决策

对应位置：`PLAN.md:L12-L16`、`PLAN.md:L71-L125`

用户原始需求是“按关键词持续捕捉闲鱼商品，并交给 AI 筛选”。上游还包含：

- 读取收藏夹
- 收藏降价监控
- 详情页核活
- 邮件通知
- 收藏事件流

问题：

- 这些功能会带来额外平台访问，但不在原始需求中。
- “只读”并不等于“低访问量”。
- 收藏刷新目前是独立定时任务，默认频率和页数与关键词搜索不同。
- 计划没有明确是保留、默认关闭还是删除这些功能。

建议先做产品决策：

- 最小化方案：移除或默认关闭收藏刷新、降价监控和详情核活，只保留关键词搜索与 AI 筛选。
- 保留方案：将所有收藏/详情访问纳入同一个全局预算、熔断器和只读审计范围。

### P1-4：Action 3.2 的缓存目标需要新数据模型

对应位置：`PLAN.md:L160-L172`

现有模型限制：

- `ItemRow.item_id` 是唯一主键。
- 每个商品只有一个 `watch_name`。
- 已推荐商品会在更新标题和价格之前被跳过。
- `PriceHistory` 只保存价格，不保存标题、条件或内容哈希。
- 没有 review cache 表。
- 没有模型、provider、参数、提示词或 schema 版本字段。

因此，以下目标无法在现有三个文件内实现：

- 同一商品按不同监控条件分别审核。
- 商品内容变化后重新评估。
- 根据模型和提示词版本使缓存失效。
- 并发任务只调用一次 AI。
- 保留商品快照。

建议的数据结构：

```text
items
  商品身份和最新状态

item_observations
  商品快照、标题、价格、内容哈希、观测时间

recommendations
  item_id + watch_id + observation_id + 本地审核状态

review_cache
  input_hash + provider + model + parameters_hash + prompt_version + schema_version
  verdict + reason + status + created_at + expires_at
```

建议拆分：

1. 新表、唯一约束和幂等迁移。
2. 商品快照和多监控条件关联。
3. 缓存键、命中规则和失败 TTL。
4. 内容变化后的重新评估。
5. 并发唯一约束和重复调用测试。

涉及文件至少包括：

- `storage/orm.py`
- `storage/migrate.py`
- `storage/repo.py`
- `service.py`
- 迁移测试
- Repo/Service 测试
- DTO 和前端（如果需要展示历史或审核状态）

### P1-5：配置变更遗漏数据库迁移

对应位置：`PLAN.md:L71-L97`

上游明确规定：修改 `storage/orm.py` 的列后，必须同步修改 `storage/migrate.py`。

问题：

- Action 2.2 列出了 `storage/orm.py`，但没有 `storage/migrate.py`。
- 没有旧数据库升级测试。
- `create_all()` 不会给现有 SQLite 表添加列。
- 配置必须贯穿 `config.py -> AppConfig -> DTO -> 设置页`，现有拆分容易产生不完整的中间提交。

建议：

1. 把 schema 迁移做成独立原子 Action。
2. 使用旧版数据库 fixture 验证升级。
3. 验证迁移幂等性：连续运行两次，第二次新增列数为 0。
4. 配置校验应同时覆盖默认值、数据库旧值、API 输入和调度器实际值。
5. 每一个 Action 提交都必须保持应用可启动、测试可通过。

### P1-6：风控熔断覆盖范围不足

对应位置：`PLAN.md:L99-L111`

平台访问入口包括：

- 首页登录检查
- 搜索页和搜索 API
- 收藏列表
- 商品详情页核活
- 登录状态页

问题：

- Action 2.4 只列 `search.py` 和 `web/runner.py`。
- 403/429 可能出现在任意页面或接口。
- 某些平台风险信号可能包装在 HTTP 200 的业务响应中。
- 正常页面可能预加载 Baxia SDK，不能仅通过 HTML 包含 `baxia` 或 `captcha` 字符串判断挑战页。
- 当前 runner 会捕获广泛异常并转成字符串，可能丢失风险异常语义。

建议：

1. 新增公共 `RiskDetected` 类型化异常和风险分类器。
2. 根据目标 API 状态、可见挑战元素、跳转 URL 和可靠业务错误码判断。
3. 在所有 Playwright 页面和 response 路径统一使用。
4. 风险触发后持久化 `PAUSED_RISK`，不要只保存在进程内。
5. 取消排队任务，后续平台网络调用次数必须为 0。
6. 重启应用后仍保持暂停。
7. 只能由人工明确恢复。
8. 使用离线 fixture 分别测试正常页、验证页、403、429、登录失效和业务风控码。

### P1-7：访问预算不是全局预算

对应位置：`PLAN.md:L13`、`PLAN.md:L77-L108`

“每个监控条件一页”和“最短 10 分钟”不能阻止突发：

- 用户可以创建大量监控条件。
- 收藏刷新是另一条定时任务。
- 详情核活可能打开很多详情页。
- 手动 `/api/run` 可能绕过定时间隔。
- 重启、睡眠恢复或调度补跑可能形成短时集中访问。

建议定义：

- 最大启用监控条件数。
- 每轮最大搜索导航数。
- 每轮最大详情页数。
- 每日总预算。
- 全账号并发固定为 1。
- 所有入口共享最小请求间隔。
- 手动运行服务端冷却时间。
- APScheduler 使用 `max_instances=1`、`coalesce=True` 且禁止 catch-up burst。
- 风控触发后整个账号共享熔断状态。

验收应检查调用次数和时间间隔，而不是只检查配置值。

### P1-8：AI 安全目标需要改成可验证边界

对应位置：`PLAN.md:L146-L158`

上游已经具备：

- 优先请求 JSON Schema 输出。
- 兼容裸 JSON 数组和部分非标准返回。
- 对 429 等错误提供中文友好信息。

真正需要修改的是：

- 失败时当前是 fail-open，会把商品标为 `ok=True`。
- 缺失的裁决项也会默认放行。
- 普通回退解析并没有严格使用 Pydantic schema 校验。
- `bool("false")` 之类的宽松转换可能得到错误结果。
- `ReviewVerdict.ok` 当前不是三态。
- “提示注入不改变模型指令”无法由单元测试绝对证明。

建议：

1. 将审核状态设计为 `通过 / 不通过 / 待人工复核`，不要把失败映射为通过。
2. 商品文本放在明确的不可信 data 边界内。
3. 模型无工具权限，不能访问本机、会话、Cookie 或平台写接口。
4. 使用严格 Pydantic schema：`extra=forbid`、严格布尔、索引范围检查、字符串长度限制。
5. 缺项、重复索引、越界索引、非法类型、空响应和解析失败全部进入人工复核。
6. 限制标题、卖家文本和用户要求的输入长度。
7. 增加单轮和每日 Token/费用上限。
8. 对失败结果设置短 TTL，避免连续重复调用。
9. 测试目标改成“恶意商品文本不能改变程序控制流或触发工具”，而不是声称能够证明模型永不受提示注入影响。

### P1-9：AI 密钥和登录态落盘策略不完整

对应位置：`PLAN.md:L14`、`PLAN.md:L77`、`PLAN.md:L185-L191`

现状：

- 上游支持把 AI Token 写入 SQLite AppConfig。
- API 不回传明文 Token，但数据库仍可能明文保存。
- Playwright 登录态保存在 `storage_state.json`。
- 安装版数据目录为用户目录，而不是项目目录。

建议：

1. 明确 Token 的唯一权威来源。
2. 首选 Windows Credential Manager 或 DPAPI。
3. 最低要求是使用用户专属目录和 ACL，禁止进入 SQLite、前端状态、localStorage 和日志。
4. API 只返回“是否已配置”和必要掩码，不返回实际值。
5. 明确登录态生命周期、退出登录、清理数据和卸载行为。
6. 登录态不能被导出、打包、备份或提交。
7. 添加 caplog/异常路径测试，断言 Cookie、Authorization、API Key 不出现在日志和响应中。

### P1-10：本地 Web 服务缺少明确威胁模型

对应位置：`PLAN.md:L85-L125`

上游桌面版默认绑定 `127.0.0.1`，这是正确基础，但仍应考虑：

- 恶意网页对 localhost 发起 CSRF 请求。
- DNS rebinding 或异常 Host Header。
- 无鉴权的 `/api/run`、登录、退出、审批等 POST 路由。
- 生产环境 API 文档暴露。
- API 配置接口可能修改密钥和平台访问行为。

建议增加“本地 Web 安全边界”Action：

- 只监听 `127.0.0.1`。
- UI 与 API 同源。
- 严格 Host 校验。
- 不启用宽松 CORS。
- 对状态改变请求增加 CSRF/一次性启动令牌或等价保护。
- 生产包禁用或限制 `/docs`、`/redoc` 和 OpenAPI。
- 测试外部 Host、跨域和无令牌请求被拒绝。

### P1-11：缺少可复现依赖和原始基线测试

对应位置：`PLAN.md:L38-L50`、`PLAN.md:L127-L139`

问题：

- Phase 1 只创建 Python venv，没有 `npm ci` Action。
- `npm run build` 在干净检出中会因没有 `node_modules` 失败。
- PyInstaller 不是上游项目的常规运行依赖。
- Python 依赖使用大量 `>=`，结果会随时间漂移。
- 没有在任何自定义改动前运行完整上游测试和前端构建。
- 没有记录上游已知失败，后续无法区分基线问题和定制回归。

建议：

1. 导入后先在上游原生 Python 3.12 环境运行：
   - 全量 pytest
   - Pyright
   - `npm ci`
   - 前端 build
2. 保存真实输出和已知失败。
3. 增加 Python lockfile 或固定的构建 requirements。
4. 使用上游 `package-lock.json` 和 `npm ci`。
5. 固定 Playwright、Chromium、PyInstaller、Node 和 Inno Setup 的交付版本。
6. 如果继续支持 Python 3.10，再在独立 Action 中运行第二套兼容矩阵。

### P1-12：前端验证只有构建，没有行为测试

对应位置：`PLAN.md:L127-L139`、`PLAN.md:L207-L219`

问题：

- `npm run build` 只能证明能编译。
- 不能证明收藏按钮、调用和文字已经移除。
- 不能证明本地审批、暂停状态、错误提示和安全设置可用。
- 上游没有前端测试框架。

建议：

1. 增加 Vitest + React Testing Library。
2. 测试推荐卡不存在平台收藏操作。
3. 测试本地“保留/忽略/人工复核”等状态。
4. 测试风险暂停和非法配置中文错误。
5. 测试不可信标题不会产生 XSS。
6. 如果保留导出，测试 CSV 公式注入。
7. 增加本地 UI/API Playwright E2E，全部使用 fixture，禁止访问真实闲鱼。

### P1-13：文档验证命令与验收目标无关

对应位置：`PLAN.md:L179-L191`

问题：

- 跑 `test_config.py` 和 `test_cli_smoke.py` 不能证明 README 命令正确。
- 不能证明文档链接有效。
- 不能证明示例没有秘密。
- 上游已有 `docs/RELEASE.md`，再新建 `docs/BUILD.md` 可能形成重复信息源。

建议：

1. 优先扩展现有 `docs/RELEASE.md`，除非 `BUILD.md` 有明确独立读者和用途。
2. 对 Markdown 运行链接检查和格式检查。
3. 实际执行文档中的安装、启动、测试和构建命令。
4. 对 `.env.example`、README 和 docs 做敏感模式扫描。
5. 文档 Action 放到最终行为和打包接口确定之后，避免先写后漂移。

### P1-14：Windows 构建接口和产物承诺不一致

对应位置：`PLAN.md:L193-L219`

问题：

- 当前脚本没有 `-CheckOnly`。
- 当前脚本没有安全 Flavor。
- `safe` 只是版本字符串。
- 当前脚本不生成 SHA-256 文件。
- Action 4.3 只列产物，没有任何实现 SHA 生成逻辑的源文件。
- 缺依赖时的中文诊断不能只靠“依赖齐全时 CheckOnly 成功”来验证。
- 构建脚本调用全局 `python`，不保证使用 `.venv`。

建议：

1. 为脚本实现明确参数：

```powershell
param(
    [string]$Version,
    [switch]$CheckOnly
)
```

2. Flavor 与版本分离；版本使用可追踪的语义版本，例如 `0.1.5-safe.1`。
3. 所有 Python 命令使用项目虚拟环境的解释器。
4. 检查 Node、npm、Python、PyInstaller、Playwright Chromium 和 Inno Setup。
5. 将依赖检查提取为可测试函数，测试成功和缺失分支。
6. 构建完成后先运行打包程序 `--selfcheck`，再生成哈希。
7. 使用 `Get-FileHash` 重新计算并与文件内容比较。
8. `packaging/Output/` 加入 `.gitignore`。

### P1-15：Windows 安装验收不足

对应位置：`PLAN.md:L207-L233`

上游已实现 Chromium 打包和 `--selfcheck`，但仍缺少：

- 干净 Windows 10 标准用户环境。
- 不依赖开发机 Python、Node、`.venv`、全局 Chromium 或 Inno Setup 的启动验证。
- 安装、首次启动、退出、再次启动。
- 端口占用处理。
- 单实例策略。
- 升级时保留数据库和登录态。
- 卸载时保留或清除敏感数据的明确选择。
- 安装目录和用户数据目录权限验证。

安装版的数据实际位于：

```text
%APPDATA%\GooFish-AIMonitor
```

不是项目的 `data/` 目录。计划必须区分源码运行和安装包运行。

### P1-16：最终在线冒烟存在假阳性

对应位置：`PLAN.md:L221-L233`

问题：

- 一次运行不能验证去重。
- 风控是否出现不可控。
- “成功或安全暂停都通过”会掩盖选择器失效、登录失败或错误风控判断。
- 若只发生暂停，字段、AI、入库和去重均没有被验证。

建议拆成：

1. 确定性离线 E2E：正常页面 fixture。
2. 确定性离线 E2E：重复页面 fixture，AI 调用次数保持不变。
3. 确定性离线 E2E：挑战页、403、429，触发持久暂停。
4. 人工在线冒烟：同一个条件运行两次。
5. 第一次验证采集、字段、AI 和入库。
6. 第二次验证无重复入库、无重复 AI 调用。
7. 若在线只遇到风控，应记录“安全停止已验证，在线兼容性未验证”，不能把整个 Action 标为通过。

### P1-17：需求范围有未实现项和未定义项

对应位置：`PLAN.md:L4`、`PLAN.md:L12`、`PLAN.md:L177-L191`

问题：

- 范围写了“导出”，后面没有导出 Action。
- “持续捕捉”没有说明关闭窗口后是否继续。
- 没有说明 Windows 睡眠/唤醒行为。
- 没有说明是否开机启动、托盘运行或后台服务。
- 没有说明错过任务是否补跑。
- 收藏降价、邮件和详情核活是否保留未明确。

建议：

- 如果不做导出，从范围删除“导出”。
- 如果要做导出，新增 Action，定义字段、UTF-8 编码、隐私脱敏和 CSV 公式注入防护。
- 明确“仅应用运行时监控”，或增加托盘/开机启动设计。
- 睡眠恢复后不应集中补跑平台请求。

### P1-18：合规与供应链范围不足

对应位置：`PLAN.md:L11`、`PLAN.md:L185-L191`

MIT 许可证只解决上游源码授权，不代表闲鱼允许自动化访问，也不解决卖家数据和 AI 第三方处理问题。

建议：

1. 在 Phase 1 就记录平台条款链接、获取日期和风险结论。
2. 明确该工具非闲鱼官方产品。
3. 明确存在账号限制、封禁或功能失效风险。
4. 不转售、不公开卖家个人数据。
5. 向第三方 AI 发送文本前做数据最小化和首次告知。
6. 记录发送字段和模型服务商数据政策。
7. 保留上游 LICENSE 原文和版权行。
8. 记录第三方依赖许可证，生成 SBOM 或至少 NOTICE 清单。
9. 固定依赖并做基础漏洞扫描。

## 4.3 P2：计划质量和可维护性问题

### P2-1：Action 依赖过度串行

对应位置：`PLAN.md:L132`、`PLAN.md:L151`

Action 3.1 的 AI 后端加固并不依赖 Action 2.6 的前端页面完成。当前依赖会让一个前端构建问题阻塞所有 AI 工作。

建议：

- Action 3.1 依赖后端只读边界完成即可。
- 前端只读页面可以依赖后端 API 契约。
- 依赖字段只表达真实技术依赖，不表达“文档顺序”。

### P2-2：部分 Action 违反原子性

典型位置：`PLAN.md:L24-L36`、`PLAN.md:L160-L172`、`PLAN.md:L207-L219`

问题：

- Action 1.1 同时导入整个上游、初始化 Git、审计和写文档。
- Action 3.2 实际需要 schema、迁移、缓存、快照、服务和测试。
- Action 4.3 同时跑全量测试、前端构建、Windows 打包、自检和哈希。

建议按单一失败原因拆分，每个 Action 只解决一个可验证问题。

### P2-3：Action 4.3 明确违反 Quick-check 约束

对应位置：`PLAN.md:L215-L219`

`dev-plan` 要求 Action 验证通常少于 30 秒。当前计划在备注中承认打包可能超时，但备注不能自动修改执行协议。

建议：

- 将快速单测、全量回归、前端构建、打包、自检和哈希拆成不同 Gate。
- 如果打包天然超过 30 秒，在 PLAN 中明确“长时 Release Gate”的执行规则，而不是把它伪装成 Quick-check。
- 每个实现 Action 仍应有一个小于 30 秒的针对性验证。

### P2-4：状态存在多个事实源

对应位置：`PLAN.md:L6`、`PLAN.md:L19-L28`

状态同时存在于：

- 整体状态
- Phase 图标
- Phase 状态字段
- Action 图标
- Action 表格状态

`dev-loop` 主要读取 Action 表格状态，其他状态可能长期不同步。

建议：

- Action 表格状态作为唯一事实源。
- Phase 和整体状态根据 Action 状态推导。
- 每次 Action 完成后同步更新 Phase 图标和整体状态。
- 在 PLAN 开头写明同步规则。

### P2-5：验收描述不够可观察

典型表述：

- “明确中文错误”
- “安全默认值生效”
- “所有入口被阻止”
- “安全暂停”
- “提示注入不改变指令”

建议改成 Given/When/Then 和具体数值，例如：

- 周期小于 10 分钟时 API 返回 HTTP 422 和固定错误码。
- 风控后数据库状态为 `PAUSED_RISK`。
- 风控后 scheduler 不再执行，平台外呼次数为 0。
- 重启后仍是 `PAUSED_RISK`。
- CLI 和 Web 的平台收藏函数调用次数均为 0。
- 日志扫描对 Cookie、Authorization 和测试 Token 的命中数为 0。
- 缓存并发测试中两个任务只产生一次 AI 请求。
- 安装包在无 Python/Node 的干净机上启动并通过健康检查。

### P2-6：SHA-256 不能替代发布者身份

对应位置：`PLAN.md:L213-L219`

把哈希文件和 EXE 放在同一位置只能帮助检查传输完整性，不能证明发布者身份。

建议：

- 产物名称包含版本和架构。
- 如果具备证书，先 Authenticode 签名，再计算 SHA-256。
- 如果不签名，文档明确说明 Windows SmartScreen 可能警告。
- 记录可验证的发布来源。
- 哈希必须由独立命令实时重算并比较。

## 5. 对现有每个 Action 的具体意见

| Action | 当前判断 | 建议调整 |
|---|---|---|
| 1.1 导入并审计上游 | 阻断，职责过多 | 拆为 Git 基线、许可证审计、风险研究；固定 commit SHA；先处理非空目录；增加 `.gitignore` 和提交协议 |
| 1.2 Python 3.10 环境 | 验证严重不足 | 首选改为 Python 3.12；若坚持 3.10，升级为完整兼容性移植，覆盖全量测试、Pyright、Docker、CI 和打包 |
| 2.1 浏览器会话 | 文件范围不完整 | `pick_profile`、`human_scroll` 还被登录、收藏、搜索、discover 等模块引用；区分“加载页面所需滚动”和“拟人规避” |
| 2.2 安全默认值 | 缺迁移、数值和全局预算 | 补 `storage/migrate.py`；定义监控条件数、详情页数、每日预算；AI 默认应未配置/关闭，而不是默认无效模型组合 |
| 2.3 Web 配置与调度器 | 只覆盖两层，缺手动入口 | 覆盖 DTO、API、DB 旧值、scheduler start/reschedule 和 `/api/run` 冷却；两个调度任务都受限 |
| 2.4 风控熔断 | 覆盖范围不足 | 使用公共分类器和类型化异常；覆盖首页、搜索、收藏、详情；持久暂停；测试触发后外呼为 0 |
| 2.5 后端只读 | 遗漏 CLI 和底层模块 | 覆盖 `cli.py`、`pipeline.py`、`favorite.py`、runner、API；平台写能力删除或不可达；本地审批语义重新定义 |
| 2.6 前端只读 | 构建不能验证行为 | 覆盖 `api.js`、Recommendations、Drops、Settings 等；增加 Vitest/RTL；测试按钮、调用和文案 |
| 3.1 AI 加固 | 目标正确但文件范围不足 | 从 fail-open 改三态会影响 review、service、repo、DTO、前端；使用严格 schema；把提示注入目标改成可测边界 |
| 3.2 去重与缓存 | 当前数据模型无法实现 | 拆为 schema/migration、snapshot、cache service、内容变化重评、并发唯一约束多个 Action |
| 4.1 文档 | 验证命令无关、顺序偏早 | 最终行为确定后再写；扩展现有 `docs/RELEASE.md`；实际执行文档命令、检查链接和敏感信息 |
| 4.2 Windows 脚本 | 计划假设的接口不存在 | 明确实现 `-CheckOnly`、虚拟环境解释器、依赖检查、中文失败分支、语义版本和 SHA 生成 |
| 4.3 全量测试与打包 | 非原子、超 Quick-check | 拆为全量回归、前端构建、Windows 打包、自检、哈希比较；产物禁止提交 |
| 4.4 在线冒烟 | 一次运行不能验去重，暂停不等于成功 | 离线 fixture 和在线测试分离；在线同一条件运行两次；安全暂停与主流程成功分别记账 |

## 6. 推荐的新计划结构

下面是建议结构，不是已经修改后的正式 `PLAN.md`。

### Phase 0：关键决策与 Git 基线

#### Action 0.1：确认产品范围

确认：

- Python 3.12 还是明确支持 3.10。
- 是否保留收藏降价监控、详情核活和邮件通知。
- 是否实现导出。
- “持续运行”是否要求托盘、后台或开机启动。
- AI Token 使用 Credential Manager/DPAPI 还是本地 secret 文件。
- Windows 安装包是否签名。

#### Action 0.2：建立固定上游 Git 基线

- 添加 upstream remote。
- 固定 `v0.1.5` 和 commit SHA。
- 保持上游历史为祖先。
- 处理当前非空目录。

#### Action 0.3：建立忽略规则与提交门禁

- 忽略运行态和制品。
- 增加敏感信息扫描。
- 写清每 Action 的提交协议。

#### Action 0.4：许可证、条款和供应链记录

- 保留 MIT 和版权。
- 记录平台条款风险。
- 建立第三方依赖清单。

### Phase 1：可复现原始基线

#### Action 1.1：建立 Python 3.12 环境和锁定依赖

#### Action 1.2：安装前端依赖并固定 Node 版本

#### Action 1.3：原样运行全量 pytest、Pyright 和前端构建

#### Action 1.4：仅在已确认需要时实施 Python 3.10 兼容

### Phase 2：安全采集基础

#### Action 2.1：配置 schema 和旧数据库迁移

#### Action 2.2：全局访问预算与调度约束

#### Action 2.3：公共风险分类器

#### Action 2.4：持久化熔断与人工恢复

#### Action 2.5：删除底层平台写能力

#### Action 2.6：CLI 强制只读

#### Action 2.7：Web API 本地审批和安全边界

#### Action 2.8：前端只读工作流和行为测试

### Phase 3：AI 审核与缓存

#### Action 3.1：严格三态审核和结构化验证

#### Action 3.2：Observation/Recommendation/ReviewCache schema 与迁移

#### Action 3.3：缓存键、TTL 和并发唯一约束

#### Action 3.4：内容变化快照与重新评估

#### Action 3.5：Token、费用、隐私和日志脱敏

### Phase 4：确定性产品验证

#### Action 4.1：前端单元测试

#### Action 4.2：本地 UI/API E2E fixture

#### Action 4.3：正常、重复、挑战、403、429 离线场景

#### Action 4.4：最终用户文档和安全说明

### Phase 5：Windows 交付

#### Action 5.1：构建依赖预检和失败分支测试

#### Action 5.2：Windows 打包、自检和 SHA-256

#### Action 5.3：干净 Windows 10 安装与启动

#### Action 5.4：升级、数据保留、卸载和端口占用

#### Action 5.5：人工登录与两轮在线冒烟

## 7. 建议的执行协议

每个 Action 应执行：

```text
读取 PLAN
  -> 检查依赖
  -> 标记进行中
  -> 实现一个原子改动
  -> 立即运行 Action 指定的 Quick-check
  -> 失败则修复并重试，最多 3 次
  -> 通过后标记已验证、填写完成时间
  -> 检查敏感文件和运行产物未被暂存
  -> 使用 git-commit 技能提交
  -> 进入下一个 Action
```

提交应包含：

- 本 Action 的源码、测试和必要文档。
- `PLAN.md` 的状态更新。

提交不应包含：

- `.venv/`
- `node_modules/`
- 登录态
- 数据库
- 日志
- 浏览器 profile
- `dist/`
- `build/`
- `packaging/Output/`
- 安装包

建议设置三类 Gate：

1. Quick-check：每个实现 Action 后立即运行，目标少于 30 秒。
2. Phase Gate：每个 Phase 完成后运行相关模块回归。
3. Release Gate：允许较长时间，运行全量测试、前端构建、Windows 打包、自检和干净机安装。

## 8. 需要用户明确确认的决策

在重写 `PLAN.md` 前，建议明确以下问题：

1. 是否接受本项目使用 Python 3.12，而不是默认 Python 3.10？
2. 是否保留“读取现有闲鱼收藏夹和降价监控”？
3. 是否保留邮件通知？
4. 是否需要 CSV/JSON 导出？
5. 应用关闭后是否仍要监控？
6. 是否需要开机启动或托盘运行？
7. AI Token 是否允许保存在 SQLite？建议不允许。
8. 是否接受使用 Windows Credential Manager/DPAPI？
9. Windows 安装包是否需要代码签名？
10. 在线冒烟如果只触发风控，是否接受将交付状态标为“在线兼容性未验证”？

## 9. 可公开的分析依据与推理摘要

这一节替代不可披露的隐藏内部思维链。

### 9.1 从本地状态到 Git 阻断结论

```text
观察：目录只有 PLAN.md，且没有 .git
  -> Action 1.1 的 merge-base 命令当前无法执行
  -> 目标目录又不是空目录，直接 clone 也可能失败
  -> 必须在计划中明确导入算法和提交边界
```

### 9.2 从上游契约到 Python 建议

```text
观察：pyproject、Pyright、Docker、Release 都以 Python 3.12 为基线
  -> Python 3.10 不是简单改版本字段
  -> 两个局部测试无法证明整个项目兼容
  -> 没有强制需求时，应保留 3.12
```

### 9.3 从调用链到只读覆盖结论

```text
观察：Web 和 CLI 都能到达 favorite.py
  -> 只隐藏前端按钮或修改 Web API 仍保留写路径
  -> 只读必须从底层能力、CLI、Web 和前端共同保证
```

### 9.4 从数据库结构到缓存重构结论

```text
观察：ItemRow 以 item_id 为唯一键，只有一个 watch_name，没有 snapshot/cache 字段
  -> 无法表达同一商品按多个条件审核
  -> 无法表达模型、提示词和内容版本
  -> Action 3.2 必须拆分并增加新表与迁移
```

### 9.5 从平台访问路径到熔断结论

```text
观察：平台访问不只有 search.py，还有首页、收藏列表和详情核活
  -> 只在搜索页检测风险会漏掉其他访问
  -> 熔断必须放在公共层，并且持久化到数据库
```

### 9.6 从验证命令到“无法证明”结论

```text
观察：npm build 只检查编译；pytest config 不能检查文档；CheckOnly 成功不能检查缺依赖分支
  -> 当前验证预期超出了命令实际可观察范围
  -> 需要行为测试、失败分支测试和独立哈希比较
```

### 9.7 从一次在线运行到假阳性结论

```text
观察：去重至少需要两次相同输入；风控事件不确定
  -> 一次运行无法验证去重
  -> 安全暂停也不能证明正常采集成功
  -> 正常路径、重复路径和风控路径必须分开验收
```

## 10. 用户可见对话留档

### 10.1 用户提供的工作约束摘要

用户在本轮开头提供了全局 `AGENTS.md` 约束，主要包括：

- 所有对话、解释、注释、日志和错误提示使用中文。
- Windows 10 Pro、PowerShell 5.1、默认 Python 3.10。
- 搜索优先使用 `rg`，写文件使用 UTF-8。
- 需求不明确时主动确认。
- 开发流程使用 Plan -> Implement -> Verify -> Fix。
- 每个 Action 实现后立即测试，通过后使用 `git-commit` 技能提交。
- 不跳过 Git hooks，不使用 `--no-verify`。

### 10.2 原始审阅请求

用户：

> F:/MyCode/xianyu-ai-monitor/PLAN.md，这份md文件你看一下呢，有什么问题和需要改进的，给我提出意见

### 10.3 审阅过程中的用户可见进度消息

助手：

> 我会先按 `dev-plan` 技能的评审标准通读这份 `PLAN.md`，再结合项目现有代码、配置和测试入口核对它是否可执行。这里只做审阅和建议，不会修改文件或提交代码。

助手：

> 技能要求重点检查 Action 的原子性、依赖顺序、可直接执行的验证命令，以及每个阶段是否能独立交付。我现在读取模板和项目结构，并核对项目内是否还有更具体的 `AGENTS.md` 或技术约定。

助手：

> 项目目录目前不是 Git 仓库，这本身会影响计划里“每个 Action 完成后提交”的流程。我先继续读取文件；稍后会判断这是尚未初始化的空项目，还是实际仓库位于子目录。

助手：

> 目前目录里只有 `PLAN.md`，没有源码、Git 元数据或需求文档，因此计划中的文件名和测试入口都还只是推定。计划引用了明确的 GitHub 上游，我会按 `gh-cli` 技能只读核验 v0.1.5 的真实目录、许可证、运行方式和现有测试，这能区分“格式问题”和“执行时一定会卡住的问题”。

助手：

> 我会把评审拆成三条并行线：一条检查 `dev-loop` 能否按格式执行，一条核验上游 v0.1.5 的真实结构，一条审视架构、测试与交付范围。这样最终意见会按“阻塞执行 / 高风险 / 可优化”分级，而不是只挑 Markdown 表述。

助手：

> 已经确认上游仓库、MIT 许可证和 v0.1.5 Release 都真实存在，计划选的基线不是虚构的。但本地目录非空且未初始化 Git，Action 1.1 目前没有写清楚“如何把现有 PLAN 与上游 Git 历史合并”，按现状直接克隆或直接验证都可能失败。

助手：

> 上游 v0.1.5 的计划所列大部分源码和测试文件确实存在，说明作者做过初步代码对照。接下来我会检查上游自身的 `AGENTS.md`、依赖版本和打包脚本，因为导入后这些规则会成为项目约束，且可能改变 Action 的拆分顺序。

助手：

> 上游核验发现两个会直接改变计划的事实：其正式运行/发布基线是 Python 3.12，而不是 3.10；此外“只读”不能只改 Web，原 CLI 还存在 `cli.py -> pipeline.py -> favorite.py` 的平台收藏链路。AI 缓存也不是改 `repo.py` 两个函数就够，现有表结构无法表达“同一商品按不同监控条件和提示词分别复核”。

### 10.4 首次审阅结论原文

助手：

> **总体结论**
>
> 这份 `PLAN.md` 的方向是合理的：安全边界明确，上游项目和 `v0.1.5`、MIT 许可证都真实存在，大部分文件路径也准确。Markdown 格式、Action 编号、状态值和依赖写法基本符合 `dev-plan/dev-loop` 规范。
>
> 但它目前还不适合直接执行。主要问题不是格式，而是 Git 初始化、Python 版本、只读覆盖、数据库设计和验证闭环尚未落地。
>
> **必须先改**
>
> 1. **Action 1.1 当前无法直接执行**
>
>    当前目录只有 `PLAN.md`，还不是 Git 仓库。Action 1.1 没有说明如何在非空目录中保留上游历史、导入现有 PLAN，并划分上游与定制提交。
>
>    建议明确：初始化仓库、添加 `upstream`、fetch tag，固定 `v0.1.5` 对应提交 `c4116b3bd0a3976261d0d6117a3152084dd9851d`，从该提交创建本地分支，再把 `PLAN.md`、`.gitignore`、`docs/RESEARCH.md` 作为第一个定制提交。
>
> 2. **不建议把上游从 Python 3.12 降到 3.10**
>
>    Action 1.2 把这件事描述成“不改变业务行为”，但上游明确要求 Python `>=3.12`，Pyright、Docker 和发布工作流也都基于 3.12。
>
>    优先建议直接为该项目安装 Python 3.12。若必须支持 3.10，应将其定义为“兼容性移植”，同步修改 `pyproject.toml`、Pyright、Docker、CI、打包配置，并运行全量测试，而不是只跑两个 smoke 测试。
>
> 3. **只读模式没有覆盖所有平台写入口**
>
>    Action 2.5 只列了 `service.py` 和 Web API，但上游 CLI 还有 `cli.py -> pipeline.py -> favorite.py`。这条路径默认可能执行闲鱼收藏。前端的 `api.js`、`Drops.jsx` 和事件/通知语义也会受影响。
>
> 4. **AI 缓存 Action 需要重新设计数据模型**
>
>    Action 3.2 无法仅靠 `repo.py`、`service.py` 和一个测试实现。现有商品表以 `item_id` 为唯一主键，只能记录一个 `watch_name`，也没有内容快照、模型、提示词版本或缓存键。
>
> 5. **风控熔断覆盖范围不足**
>
>    Action 2.4 只强调搜索页，但上游还会访问首页、收藏列表和商品详情页。任何一个入口都可能遇到验证码、403、429 或登录失效。
>
> 6. **多处验证命令无法证明验收结论**
>
>    前端构建成功不能证明写操作按钮已经消失；配置测试不能证明文档命令正确；CheckOnly 不能证明缺依赖分支；完整打包命令没有独立重算 SHA-256。
>
> 7. **运行产物不能列作提交文件**
>
>    安装包、哈希、登录态和数据库应标为“运行产物，禁止提交”，而不是普通“涉及文件”。
>
> 8. **Windows 打包描述与现有脚本不一致**
>
>    上游 `build_windows.ps1` 当前没有 `-CheckOnly`，`safe` 只是被当成版本字符串，也不会生成 `SHA256SUMS.txt`。
>
> 9. **最终人工冒烟存在假阳性**
>
>    只运行一次无法验证去重；“采集成功或遇到风控暂停都算通过”也无法证明主流程可用。
>
> **范围还需确认**
>
> 范围说明写了“导出”，后面没有导出 Action；“持续捕捉”也没有说明关闭窗口、睡眠恢复和开机启动时的行为。另外，上游收藏降价监控、邮件通知和详情核活是否保留，也应明确。
>
> 建议将计划重排为：Git/固定 SHA/许可证/.gitignore；上游原样基线测试；运行版本和依赖锁定；数据迁移、访问预算和统一熔断；所有入口强制只读；AI 三态审核与缓存；前端行为测试；Windows 构建和干净机安装；最终文档和人工冒烟。
>
> 建议至少修完前五项再交给 `dev-loop`。本次只读审阅，没有修改该文件。

### 10.5 生成本报告的请求

用户：

> 把你的所有建议以及所有思考过程以及对话，都弄成一个md文件，放在F:/MyCode/xianyu-ai-monitor文件夹下

助手：

> 我会生成 `F:\MyCode\xianyu-ai-monitor\PLAN_REVIEW.md`。我可以完整收录评审结论、证据、改进建议、决策依据和本轮对话摘要，但不能导出隐藏的内部思维链；我会用可核查的“分析依据与推理摘要”替代，确保内容仍然足够完整。此次使用 `documentation-writer` 技能来组织这份评审文档。

助手：

> 我会按“解释 + 参考”型文档组织：先说明可披露边界，再给执行摘要、上游核验事实、全部问题清单、逐 Action 建议、推荐的新阶段结构、待确认决策，最后附用户可见对话记录。这样既能留档，也能直接作为下一版 `PLAN.md` 的修改依据。

## 11. 最终建议

现有 `PLAN.md` 不应直接执行。最合理的下一步是：

1. 先确认第 8 节列出的产品和技术决策。
2. 按第 6 节重写 Phase 和 Action。
3. 保留现有计划中已经正确的安全约束。
4. 将每个 Action 缩小为真正原子、可在短时间内验证的改动。
5. 在正式开始前，确保 Git 基线、忽略规则、Python 版本和上游基线测试已经闭环。

在这些问题修正之前启动 `dev-loop`，最可能在 Git 导入、Python 环境、数据库迁移、前端依赖或 Windows 打包阶段中断，并且部分“验证通过”仍不能证明对应需求已经实现。
