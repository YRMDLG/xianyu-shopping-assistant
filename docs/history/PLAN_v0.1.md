# PLAN: 闲鱼 Codex 全量选品助手插件 v0.1

> 生成时间: 2026-07-11 03:30
> 需求来源: 用户确认的“接近全量采集 + Codex MCP/Skill 推荐”方案
> 项目路径: `F:\MyCode\xianyu-ai-monitor`
> 整体状态: 已完成
> 技术栈: Python 3.12.10, Playwright, MCP Python SDK, SQLite, Pydantic, Pillow, pytest, Ruff, Pyright, PowerShell 5.1

## 固定范围与执行协议

- 交付个人 Codex 插件 `xianyu-shopping-assistant` 和 Skill `xianyu-buying-assistant`。
- “全量”仅表示当前账号、采集时间内，闲鱼网页版能够连续发现的全部结果；缺页或风控必须报告部分覆盖。
- 第一个在线测试关键词逐字使用 `小米pad7S Pro 12+256`，第二个关键词只能作为可选规范化别名 `小米 Pad 7S Pro 12+256`。
- 平台只读，不收藏、不聊天、不发布、不删除、不下单；不实现代理池、账号池、验证码绕过或浏览器指纹伪造。
- 每次只执行一个 Action：标记进行中 -> 实现 -> 运行表内验证命令 -> 修复至通过 -> 更新状态 -> 敏感文件检查 -> `git-commit` 提交。
- 单个 Action 最多允许 10 次正式验证；第 10 次仍失败才标记“需人工介入”，此前持续执行“验证 -> 修复 -> 重试”，避免无人值守时因三次上限提前中断。
- `PLAN_REVIEW.md` 作为旧方案审阅记录永久保留，不在实施中改写。

## Phase 0: 基线与供应链 [✅]

> 状态: 已完成
> 说明: 建立独立 Git、固定运行环境，并记录可审计的上游与许可证基线

### Action 0.1: 建立新计划、忽略规则与 Git 基线 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | 无 |
| 描述 | 完整替换旧计划，新增敏感运行态和构建产物忽略规则，初始化独立 Git 仓库 |
| 涉及文件 | `PLAN.md` `.gitignore` |
| 验证命令 | `git rev-parse --is-inside-work-tree; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; git check-ignore --no-index .runtime/ data/ logs/ exports/ images/ build/ dist/; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; if (-not (Test-Path PLAN_REVIEW.md)) { exit 1 }` |
| 验证预期 | Git 仓库存在，所有运行态目录均被忽略，`PLAN_REVIEW.md` 保留 |
| 重试次数 | 1/10 |
| 完成时间 | 2026-07-11 04:14:06 |
| 备注 | 首次验证因不存在目录缺少尾随斜杠而失败，已修正验证命令；首次提交仅包含计划、审阅记录和忽略规则 |

### Action 0.2: 固定项目 Python 3.12.10 与依赖 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 0.1 |
| 描述 | 用官方签名安装器创建项目隔离 Python 3.12.10，配置 pyproject、哈希锁文件、Ruff、Pyright 和 pytest |
| 涉及文件 | `scripts/bootstrap-dev.ps1` `pyproject.toml` `requirements.lock` |
| 验证命令 | `powershell -NoProfile -ExecutionPolicy Bypass -File scripts\bootstrap-dev.ps1 -Check; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -c "import sys; assert sys.version_info[:3] == (3, 12, 10)"; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; $registered = (py -0p 2>&1 | Out-String); if ($registered -match [regex]::Escape((Resolve-Path '.runtime').Path)) { exit 1 }` |
| 验证预期 | 隔离解释器为 3.12.10，锁定依赖可完整安装，不修改系统 PATH 或 py launcher |
| 重试次数 | 0/10 |
| 完成时间 | 2026-07-11 04:23:10 |
| 备注 | 首次检查发现官方安装器注册了项目解释器，已增加精确清理和验证；`.runtime` 仅为本地开发运行态，不提交 |

### Action 0.3: 固定许可证与调研记录 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 0.2 |
| 描述 | 添加 Apache-2.0、第三方声明和调研记录，固定所有参考提交、许可证、已知风险及排除理由 |
| 涉及文件 | `LICENSE` `NOTICE` `docs/RESEARCH.md` |
| 验证命令 | `.runtime\python.exe -c "from pathlib import Path; t=Path('docs/RESEARCH.md').read_text('utf-8'); assert all(x in t for x in ['dd65adff42b31aaa6271069445d9d798dd3f61bd','125614626f122606a7b3441aca65a59f4d5b039f','c2e8b05b1a73ce9902b34c547565bebb879adc5b','#488','#491']); assert Path('LICENSE').exists() and Path('NOTICE').exists()"` |
| 验证预期 | 固定提交、许可证、安全问题和排除决策均可离线审计 |
| 重试次数 | 1/10 |
| 完成时间 | 2026-07-11 04:26:56 |
| 备注 | Usagi 仅参考数据管线，不复制其 Web 服务和规避逻辑 |

### Action 0.4: 记录上游原始基线 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 0.3 |
| 描述 | 在临时目录检出固定版 goofish-cli，运行原始 pytest、ruff 和构建并记录真实结果 |
| 涉及文件 | `scripts/verify-upstream.ps1` `docs/UPSTREAM_BASELINE.md` |
| 验证命令 | `powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify-upstream.ps1 -VerifyRecorded` |
| 验证预期 | 提交 SHA、命令、退出码和环境均有记录；失败也按真实基线记录而非伪造通过 |
| 重试次数 | 0/10 |
| 完成时间 | 2026-07-11 04:33:37 |
| 备注 | 上游结果：安装 0、pytest 1（117 passed/2 failed）、ruff 0、build 0；上游失败不阻断本项目 |

## Phase 1: Codex 插件与契约 [✅]

> 状态: 已完成
> 说明: 建立可安装插件、隐式触发 Skill 和 OpenAPI 单一工具契约

### Action 1.1: 创建插件清单与 MCP 启动配置 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Phase 0 全部 |
| 描述 | 使用 plugin-creator 创建插件根、只读能力清单、stdio MCP 配置和启动包装器 |
| 涉及文件 | `plugin/xianyu-shopping-assistant/.codex-plugin/plugin.json` `plugin/xianyu-shopping-assistant/.mcp.json` `plugin/xianyu-shopping-assistant/scripts/start-mcp.ps1` |
| 验证命令 | `.runtime\python.exe C:\Users\YRMDLG\.codex\skills\.system\plugin-creator\scripts\validate_plugin.py plugin\xianyu-shopping-assistant` |
| 验证预期 | 插件名、版本、能力和 MCP companion 均通过当前 Codex 校验器 |
| 重试次数 | 0/10 |
| 完成时间 | 2026-07-11 04:36:24 |
| 备注 | 不在此 Action 安装到个人 marketplace |

### Action 1.2: 创建隐式触发的购买助手 Skill [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 1.1 |
| 描述 | 使用 skill-creator 初始化 Skill，定义闲鱼选品触发语义、MCP 依赖和不可信数据边界 |
| 涉及文件 | `plugin/xianyu-shopping-assistant/skills/xianyu-buying-assistant/SKILL.md` `plugin/xianyu-shopping-assistant/skills/xianyu-buying-assistant/agents/openai.yaml` |
| 验证命令 | `$env:PYTHONUTF8='1'; .runtime\python.exe C:\Users\YRMDLG\.codex\skills\.system\skill-creator\scripts\quick_validate.py plugin\xianyu-shopping-assistant\skills\xianyu-buying-assistant` |
| 验证预期 | Skill 命名、frontmatter、UI 元数据和隐式调用策略全部有效 |
| 重试次数 | 1/10 |
| 完成时间 | 2026-07-11 04:45:35 |
| 备注 | 首次验证因系统校验器按 GBK 读取 UTF-8 中文而失败，已显式启用 PYTHONUTF8；完整工作流在 Action 4.2 前向验证 |

### Action 1.3: 建立 OpenAPI 工具契约 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 1.2 |
| 描述 | 定义 12 个任务型只读工具、分页、任务状态和统一错误结构，生成 MCP manifest |
| 涉及文件 | `contracts/openapi.yaml` `generated/tool_manifest.json` `tests/contract/test_openapi_contract.py` |
| 验证命令 | `.runtime\python.exe -m pytest tests\contract\test_openapi_contract.py -q` |
| 验证预期 | 工具名唯一、schema 严格、无任意 URL/路径/秘密字段，清单与 OpenAPI 完全一致 |
| 重试次数 | 1/10 |
| 完成时间 | 2026-07-11 04:58:21 |
| 备注 | 首次验证因测试辅助函数的 list 分支位置错误而无法收集，已修正；生成器校验为 12 tools、0 errors、0 warnings，并补回严格 additionalProperties；Breaking change 必须新增工具 ID，不原地改名 |

### Action 1.4: 实现公共类型、错误与白名单 Registry [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 1.3 |
| 描述 | 实现任务状态、中文错误 envelope 和显式工具 Registry，拒绝任何未列入契约的处理器 |
| 涉及文件 | `pyproject.toml` `src/xianyu_shopping_assistant/__init__.py` `src/xianyu_shopping_assistant/models.py` `src/xianyu_shopping_assistant/registry.py` `tests/contract/test_registry.py` |
| 验证命令 | `.runtime\python.exe -m pytest tests\contract\test_registry.py -q` |
| 验证预期 | Registry 仅含契约工具，错误均包含 code/message/retryable/details |
| 重试次数 | 0/10 |
| 完成时间 | 2026-07-11 05:12:05 |
| 备注 | pytest 通过 src 导入源码，Pyright 使用项目 `.runtime` 解析依赖；错误不保留内部 traceback 因果链，Phase 1 契约回归 12 passed；所有日志和用户错误使用中文 |

## Phase 2: 持久任务与安全基础 [已完成]

> 状态: 已完成
> 说明: 建立本地数据、加密登录态、预算、风控和可恢复 worker

### Action 2.1: 实现配置、固定路径与脱敏日志 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Phase 1 全部 |
| 描述 | 固定运行目录、保守预算、允许域名和日志脱敏策略，禁止从 MCP 调整安全下限 |
| 涉及文件 | `src/xianyu_shopping_assistant/config.py` `src/xianyu_shopping_assistant/logging.py` `tests/unit/test_config_logging.py` |
| 验证命令 | `.runtime\python.exe -m pytest tests\unit\test_config_logging.py -q` |
| 验证预期 | 默认预算符合计划，Cookie/Token/Authorization 不出现在日志中 |
| 重试次数 | 0/10 |
| 完成时间 | 2026-07-11 05:21:42 |
| 备注 | 搜索 15–30 秒/10 页冷却 300 秒/2h 20/日 60；详情初始保守档为 15–30 秒/20 项冷却 600 秒/2h 40/日 120，Action 4.14 基于固定上游与真实 canary 复核后调整为均衡档 12–24 秒/20 项冷却 300 秒/2h 60/日 180；卖家 20–40 秒/5 项冷却 300 秒/2h 10/任务 20；全局平台并发 1；运行目录固定为 `%LOCALAPPDATA%\XianyuShoppingAssistant`，日志仅写脱敏 stderr 和轮转文件 |

### Action 2.2: 建立 SQLite 幂等迁移 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 2.1 |
| 描述 | 建立 WAL 数据库、版本化 schema 和任务/页面/商品/详情/卖家/图片/预算/风险/租约表 |
| 涉及文件 | `src/xianyu_shopping_assistant/storage.py` `tests/unit/test_storage_migrations.py` |
| 验证命令 | `.runtime\python.exe -m pytest tests\unit\test_storage_migrations.py -q` |
| 验证预期 | 空库和重复迁移均成功，约束、索引、外键和 WAL 正确 |
| 重试次数 | 2/10 |
| 完成时间 | 2026-07-11 05:36:48 |
| 备注 | 首次验证因测试直接比较 sqlite3.Row 与 tuple 而失败；第二次发现双连接首次切换 WAL 的锁竞态，已增加仅限本地 WAL 初始化的短时重试；v1 共 20 张 STRICT 表，迁移含校验和与原子回滚，预算/风险审计不随任务删除；不使用 ORM，保持迁移和 SQL 可审计 |

### Action 2.3: 实现任务仓库、缓存与 30 天保留 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 2.2 |
| 描述 | 实现任务 CRUD、检查点、游标分页、10 分钟查询复用、30 天快照清理和未再次发现语义 |
| 涉及文件 | `src/xianyu_shopping_assistant/storage.py` `src/xianyu_shopping_assistant/repository.py` `tests/unit/test_storage_migrations.py` `tests/unit/test_repository.py` |
| 验证命令 | `.runtime\python.exe -m pytest tests\unit\test_repository.py -q` |
| 验证预期 | 重复请求不创建新任务，分页无遗漏，清理不删除登录态，缺席项不标记售出 |
| 重试次数 | 1/10 |
| 完成时间 | 2026-07-11 05:58:18 |
| 备注 | 定向 8 passed、迁移 8 passed、全量 32 passed，Ruff/Pyright 通过；缓存键保留原始平台词，任务与查询均用 revision CAS，任务/候选游标冻结首屏快照，乱序观测保持最早/最晚时间；仅清理 finished_at 明确且超过 30 天的终态任务，登录态、预算和风险状态均保留；数据库不保存账号密码 |

### Action 2.4: 实现 DPAPI 登录态与有头 Chrome 会话 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 2.3 |
| 描述 | 使用当前用户 DPAPI 加密 Playwright storage_state，打开系统 Chrome 专用会话并自动检测扫码完成 |
| 涉及文件 | `src/xianyu_shopping_assistant/session.py` `tests/unit/test_session_security.py` |
| 验证命令 | `.runtime\python.exe -m pytest tests\unit\test_session_security.py -q` |
| 验证预期 | Windows 可加密往返，非 Windows 测试使用受控替身，源码无 Cookie 注入或指纹修改 |
| 重试次数 | 1/10 |
| 完成时间 | 2026-07-11 06:37:54 |
| 备注 | Windows 真实 DPAPI 与离线替身共 18 passed，全量 50 passed，Ruff、Action 定向 Pyright 及全部 src Pyright 通过；登录态严格校验后仅以当前用户 DPAPI 密文原子保存，失败保留旧状态；固定 `channel=chrome`、`headless=false` 和非持久上下文，不读取日常 Chrome Profile，不注入 Cookie，不修改 UA/webdriver/AutomationControlled；全项目 Pyright 另发现既有 contract 测试 8 个 Unknown 类型问题，须在 Phase Gate 前独立修复 |

### Action 2.5: 实现预算器与持久风控闸门 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 2.4 |
| 描述 | 实现搜索/详情/卖家滚动预算、等待窗口、跨进程平台单飞、扫码登录安全编排、挑战/403/429/登录/业务码分类和首次触发暂停 |
| 涉及文件 | `src/xianyu_shopping_assistant/storage.py` `src/xianyu_shopping_assistant/repository.py` `src/xianyu_shopping_assistant/safety.py` `src/xianyu_shopping_assistant/session.py` `tests/unit/test_storage_migrations.py` `tests/unit/test_repository.py` `tests/unit/test_safety.py` `tests/unit/test_session_security.py` |
| 验证命令 | `.runtime\python.exe -m pytest tests\unit\test_safety.py tests\unit\test_session_security.py tests\unit\test_storage_migrations.py tests\unit\test_repository.py -q` |
| 验证预期 | 达到预算进入 waiting_budget；风险首次出现持久暂停且后续平台调用计数为零 |
| 重试次数 | 0/10（第二轮） |
| 完成时间 | 2026-07-11 08:42:01 |
| 备注 | 风控恢复不暴露为 MCP 工具；首轮第 3 次正式 Quick-check 为 39 passed/1 failed，原因是旧测试仍假设跨导航类型可零间隔调用，保留记录后按用户持续完成授权开启第二轮；第二轮正式 Quick-check 102 passed，全量 118 passed，Ruff 与定向严格 Pyright 通过。研究与扫码共享 SQLite 单飞；登录等待期间持续识别主框架 403/429 和可见挑战；DPAPI 保存成功后才清登录暂停；证据严格类型化；SQLite 安全写失败通过进程共享 latch 关闭全部仓库实例；v2 安全状态保守迁移且候选在等待、暂停、失败、取消时仍可本地读取。硬崩溃遗留活动槽由 Action 2.6 原子收敛 |

### Action 2.6: 实现单例可恢复 Worker [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 2.5 |
| 描述 | 使用 SQLite 事务租约、心跳和检查点运行一个后台 worker，支持取消、崩溃接管和预算到期恢复 |
| 涉及文件 | `src/xianyu_shopping_assistant/worker.py` `tests/integration/test_worker.py` |
| 验证命令 | `.runtime\python.exe -m pytest tests\integration\test_worker.py -q` |
| 验证预期 | 不产生双 worker，重启不重复完成步骤，取消只改变本地任务状态 |
| 重试次数 | 0/10 |
| 完成时间 | 2026-07-11 13:22:52 |
| 备注 | 不注册 Windows 服务、不自启动；正式 Quick-check 28 passed，Action 2.5 回归 117 passed，全量 161 passed，Ruff 与定向严格 Pyright 通过。SQLite 租约 45 秒、10 秒心跳与单调 fencing token 覆盖 reserve/authorize/checkpoint/风险/失败/取消；同 owner 也不能复用未过期租约。接管在同一事务收敛 reserved、未知 platform_called 与中断登录，后两者持久隔离 240 秒；已提交详情/卖家 checkpoint 不降级、不重放。长步骤独立心跳、空闲 supervisor、取消清理、扫码 240 秒边界、预算精确恢复、旧 worker 六类 mutation 和推进时钟均有双连接回归；最终只读安全审计未发现 P1/P2。真实 Windows 硬崩溃与断电仍由后续离线 E2E/安装验收覆盖 |

## Phase 3: 分层采集、分析与导出 [✅]

> 状态: 已完成
> 说明: 实现先全列表、后全相关详情、再短名单证据的保守采集链路

### Action 3.1: 实现搜索响应解析与安全翻页 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Phase 2 全部 |
| 描述 | 解析搜索响应，记录页面指纹/游标/平台计数，处理自然结束、重复页、连续空页和 200 页上限 |
| 涉及文件 | `src/xianyu_shopping_assistant/search.py` `src/xianyu_shopping_assistant/repository.py` `tests/unit/test_search.py` `tests/unit/test_repository.py` `tests/integration/test_worker.py` |
| 验证命令 | `.runtime\python.exe -m pytest tests\unit\test_search.py -q` |
| 验证预期 | 多页 fixture 全部入库，任何缺口或非自然结束均标记 partial |
| 重试次数 | 1/10 |
| 完成时间 | 2026-07-11 15:12:00 |
| 备注 | 页面响应优先解析商品，DOM 可提供下一页按钮和当前页码证据；游标和平台总数为可选证据，不实现私有签名。首次正式 Quick-check 为 2 passed、16 failed，修复后最终 34 passed；支持真实 Usagi 嵌套结构、带 DOM 页码校验的无游标跨重启续页、全部网络终止证据与 DOM 的按钮/计数/商品 ID 集合交叉校验、原始条目证据、重复页/连续无新增/200 页上限及矛盾空页保守停止。同页重复 ID 分离实际快照位置与首次发现位置。搜索页、商品关联、query/job revision 与 fenced 预算完成原子提交，成功/故障注入集成 29 passed；旧 checkpoint 入口也拒绝超页、伪造累计数和非法终态。全量 196 passed，Ruff、定向严格 Pyright、diff 与敏感扫描通过 |

### Action 3.2: 实现高召回初筛与详情解析 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 3.1 |
| 描述 | 将列表项分为相关/不确定/明确排除，并解析详情描述、价格、成色、互动、图片 URL 和最小卖家指标 |
| 涉及文件 | `src/xianyu_shopping_assistant/details.py` `tests/unit/test_details.py` |
| 验证命令 | `.runtime\python.exe -m pytest tests\unit\test_details.py -q` |
| 验证预期 | 配件/求购/维修/租赁可解释排除，标题含糊项保留，详情字段稳定降级 |
| 重试次数 | 2/10 |
| 完成时间 | 2026-07-11 16:06:22 |
| 备注 | 商品与卖家文本仅作为不可信数据保留，不参与指令执行。首次正式 Quick-check 为 21 passed/1 failed，修复 DOM snake_case 降级；补充误杀边界后第 2 次为 30 passed/1 failed，修复维修服务与配件原因优先级；最终 34 passed。实现真实 `itemDO/sellerDO` 可选字段、网络优先/结构化 DOM 降级、商品 ID 归属校验、图片域名/协议校验、卖家公开指标白名单和异常字段稳定降级；高召回规则覆盖配件主体、求购、维修、租赁、错型号、否定语义、随附配件及混合型号。两轮只读审计发现的异常指数价格、本体误杀、备用卖家名、ID-only/seller-only 网络空详情均已补回归。搜索联动 68 passed，全量 230 passed，Ruff、Action 格式、定向严格 Pyright、全部 src Pyright、diff 与敏感扫描通过；全项目 Pyright 仍只有已记录的 contract 测试 8 个既有 Unknown 问题，留待 Phase Gate 修复 |

### Action 3.3: 实现搜索与详情两阶段采集器 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 3.2 |
| 描述 | 先串行完成最多两个关键词的全部列表快照，再对相关和不确定项逐个补详情并逐项落盘；详情尝试必须与安全预留及已知失败原子关联，确保崩溃后不重放 |
| 涉及文件 | `src/xianyu_shopping_assistant/collector.py` `src/xianyu_shopping_assistant/repository.py` `src/xianyu_shopping_assistant/safety.py` `src/xianyu_shopping_assistant/worker.py` `tests/integration/test_collector.py` `tests/unit/test_repository.py` `tests/unit/test_safety.py` |
| 验证命令 | `.runtime\python.exe -m pytest tests\integration\test_collector.py -q` |
| 验证预期 | 原关键词顺序不变、跨关键词按商品 ID 去重、中断后从正确阶段继续 |
| 重试次数 | 1/10 |
| 完成时间 | 2026-07-11 17:38:53 |
| 备注 | 所有平台 I/O 全局串行，每步最多一次导航；实施审计补入严格请求条件恢复、预算事件与详情尝试事务钩子、默认登录 fail-closed、真实 worker 预算到期续跑及注入时钟。首次正式 Quick-check 因 `Protocol` 导入模块错误在测试收集阶段失败，保留重试 1/10；最终 Quick-check 22 passed，安全/仓库/worker/collector 联动 124 passed，全量 259 passed，Ruff、Action 新文件格式、定向严格 Pyright、全部 src Pyright、diff 与敏感扫描均通过。列表全部结束后才分类和采详情，原始关键词顺序、跨词去重、逐页/逐项断点、已知失败与未知结果分离、风险 hook 失败仍持久暂停、取消在 reserve 前后及平台返回各阶段的原子收敛均有回归；两轮最终只读复审未发现 P1/P2 |

### Action 3.4: 实现短名单卖家与图片补证据 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 3.3 |
| 描述 | 前 20 项按唯一卖家补首屏公开画像，前 10 项每项最多 5 图；校验来源、MIME、大小并清元数据 |
| 涉及文件 | `src/xianyu_shopping_assistant/enrichment.py` `src/xianyu_shopping_assistant/safety.py` `tests/unit/test_enrichment.py` `tests/unit/test_safety.py` `tests/integration/test_worker.py` |
| 验证命令 | `.runtime\python.exe -m pytest tests\unit\test_enrichment.py -q` |
| 验证预期 | 数量和域名硬限制生效，同卖家只访问一次，恶意图片与重定向被拒绝 |
| 重试次数 | 0/10 |
| 完成时间 | 2026-07-11 18:53:55 |
| 备注 | 不遍历卖家全部历史商品或评价。正式 Quick-check 首次通过，最终 58 passed；全量 320 passed，Ruff、Action 新文件格式、定向严格 Pyright、全部 src Pyright、diff 与敏感扫描通过。实现 20/10/5 硬限制、原子幂等短名单、唯一卖家预算导航、Usagi 固定 `module/base/ylzTags/tabs` 首屏结构、全显式卖家 ID 绑定、worker 阶段分发、图片固定域名与目录、无代理/认证/重定向、HTTP identity/raw 流式双 5 MiB 限制、总超时、Pillow 格式/帧数/像素验证、1600 像素统一 JPEG 去元数据及内容寻址写入。静态图片 403/429 通过被动风险入口原子失败当前图片并持久 `paused_risk`；旧 fence、重复风险和失败检查点 fail-closed 均有回归。补充修复 worker 隔离边界测试遗漏固定时钟；两轮最终只读审查未发现剩余 P1/P2 |

### Action 3.5: 实现市场统计、透明评分与报告 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 3.4 |
| 描述 | 基于完整相关数据计算中位数/分位数/异常低价/证据完整度/卖家信号/风险标签，生成覆盖报告 |
| 涉及文件 | `src/xianyu_shopping_assistant/analysis.py` `src/xianyu_shopping_assistant/models.py` `src/xianyu_shopping_assistant/storage.py` `src/xianyu_shopping_assistant/repository.py` `src/xianyu_shopping_assistant/worker.py` `src/xianyu_shopping_assistant/collector.py` `src/xianyu_shopping_assistant/enrichment.py` `tests/unit/test_analysis.py` `tests/unit/test_enrichment.py` `tests/unit/test_storage_migrations.py` `tests/integration/test_collector.py` `tests/integration/test_worker.py` |
| 验证命令 | `.runtime\python.exe -m pytest tests\unit\test_analysis.py -q` |
| 验证预期 | 所有分数可追溯到真实字段，低价异常不会自动成为最佳，报告包含覆盖和失败计数 |
| 重试次数 | 1/10 |
| 完成时间 | 2026-07-11 20:16:24 |
| 备注 | 分数仅用于排序，最终判断由当前 Codex 完成。正式 Quick-check 最终 20 passed，全量 356 passed，Ruff、全部 src 严格 Pyright、diff 与敏感扫描通过；一次重试来自启用严格 worker fence 后旧测试仍匹配旧错误文案。实现详情完成后的 fenced 全市场预评分，marker 当前后 worker 才在 `awaiting_shortlist` idle，短名单入口同事务重算公式闭包，防止抢跑或篡改排名；最终报告在补证据终结后重建，终态 `partial` 可纯本地幂等补算。价格母集严格为 relevant + 详情成功 + 正价，Type-7/IQR/小样本/零价/uncertain 均有回归，异常或不可比较价格不会自动排首；卖家主页和净化图片不改变总分，图片成功率按单张统计。空市场与全详情失败无需短名单即可安全终结；报告只返回前 20 个摘要，完整候选继续走分页。v5 分析 marker 支持 v4 数据幂等升级；两轮最终只读审计未发现剩余 P1/P2 |

### Action 3.6: 实现固定目录 JSONL/安全 CSV 导出 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 3.5 |
| 描述 | 导出完整数据集到固定目录，实施路径包含检查、CSV 公式注入防护并返回 SHA-256 |
| 涉及文件 | `src/xianyu_shopping_assistant/export.py` `tests/unit/test_export.py` |
| 验证命令 | `.runtime\python.exe -m pytest tests\unit\test_export.py -q` |
| 验证预期 | 计数与数据库一致，路径不可越界，CSV 危险单元格被转义，哈希可重算 |
| 重试次数 | 0/10 |
| 完成时间 | 2026-07-11 21:19:56 |
| 备注 | MCP 不接受用户指定文件路径。正式 Quick-check 最终 34 passed，全量 390 passed，Ruff、全部 src 严格 Pyright、Action 文件格式、diff 与敏感扫描通过；两轮最终只读审计未发现剩余 P1/P2。实现独立 research_metadata + 全量 candidate 记录，record_count 只计候选；导出规范化筛选条件、查询/页面覆盖、全部列表快照、成功详情、失败 partial_detail 白名单、详情/卖家尝试、公开卖家指标、图片安全元数据、短名单及评分排名，零候选仍保留研究元数据，缺失字段保持 null。JSONL 为确定性 UTF-8/LF，CSV 固定列并覆盖 Unicode 空白/控制字符后的公式注入；interaction/seller metrics 二次类型化白名单，不导出原始响应、URL、本地路径或凭据。文件名编码 job revision、范围、schema 和完整内容 SHA-256；同句柄 fstat-hash-fstat、运行期 reparse 检查、同目录临时文件、fsync、原子发布和发布后目标重哈希封闭内容完整性。revision + SQLite data_version + total_changes 拒绝同连接或第二连接未升版本的陈旧快照；审计失败只清理由本轮拥有且无匹配审计的发布文件，既有文件/审计幂等复用 |

## Phase 4: MCP、安装与验收 [✅]

> 状态: 已完成
> 说明: 接通 Codex 工具和 Skill，完成 Windows 安装、离线 E2E 与在线验收

### Action 4.1: 实现 12 个 MCP 工具与 stdio 服务 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Phase 3 全部 |
| 描述 | 将服务层绑定到显式 Registry，分页返回紧凑数据；stdout 只用于 MCP 协议，日志写 stderr/文件 |
| 涉及文件 | `contracts/openapi.yaml` `generated/tool_manifest.json` `pyproject.toml` `src/xianyu_shopping_assistant/service.py` `src/xianyu_shopping_assistant/mcp_server.py` `src/xianyu_shopping_assistant/registry.py` `src/xianyu_shopping_assistant/repository.py` `src/xianyu_shopping_assistant/analysis.py` `src/xianyu_shopping_assistant/details.py` `src/xianyu_shopping_assistant/search.py` `tests/integration/test_mcp_server.py` `tests/contract/test_openapi_contract.py` `tests/unit/test_details.py` |
| 验证命令 | `.runtime\python.exe -m pytest tests\integration\test_mcp_server.py -q` |
| 验证预期 | 12 个工具可调用，输入输出符合契约，错误结构一致且无秘密泄漏 |
| 重试次数 | 1/10 |
| 完成时间 | 2026-07-11 22:44:58 |
| 备注 | 首次正式 Quick-check 为 9 passed/3 failed，修复规范化词组测试、真实 JPEG fixture 和 slots 报告映射后最终 15 passed；全量 407 passed，Ruff、全部 src + Action 测试严格 Pyright、wheel/内置 manifest、Action 文件格式、diff 与敏感高熵扫描通过。低层 MCP Server 精确发布 manifest 并用 Registry 严格校验额外字段/类型/const；成功 JSON、中文错误与净化 ImageContent 分离，真实 stdio 子进程握手通过。候选四种排序、WAL 只读快照与 revision 复核、按 revision 分析缓存、输出 JSON 4 MiB、图片总计 25 MiB、详情文本上限、固定域名 URL/目录/TOCTOU/hash/MIME 校验均有回归；两轮只读审计未发现剩余 P1/P2。生产平台适配与 worker 缺口已新增为阻断发布的 Action 4.2 |

### Action 4.2: 实现有头网页适配器与 worker 运行时装配 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 4.1 |
| 描述 | 实现只读 CollectorPlatform/SellerProfilePlatform 页面适配器，捕捉自然响应与结构化 DOM 降级证据；用独立 SQLite 连接装配 ResearchCollector、ResearchEnricher、ResearchAnalyzer 和单例 worker，并由 MCP stdio 生命周期安全启动/停止 |
| 涉及文件 | `src/xianyu_shopping_assistant/platform.py` `src/xianyu_shopping_assistant/runtime.py` `src/xianyu_shopping_assistant/session.py` `src/xianyu_shopping_assistant/service.py` `src/xianyu_shopping_assistant/worker.py` `src/xianyu_shopping_assistant/mcp_server.py` `tests/integration/test_platform_runtime.py` `tests/integration/test_worker.py` `tests/unit/test_session_security.py` `tests/unit/test_safety.py` |
| 验证命令 | `.runtime\python.exe -m pytest tests\integration\test_platform_runtime.py -q` |
| 验证预期 | 默认运行时创建任务后可被 worker 推进；搜索/详情/卖家页面均只用专用有头 Chrome 和加密登录态，风险证据完整且没有双重预算、私有签名或后台平台并发 |
| 重试次数 | 1/10 |
| 完成时间 | 2026-07-12 00:43:06 |
| 备注 | Action 4.1 审计发现原计划缺少生产平台传输与 worker 装配；首次正式 Quick-check 为 12 passed/2 failed：目标详情响应被后续同端点错 ID 响应覆盖，且空闲 runtime 停止后 worker 租约未释放；最终正式 Quick-check 32 passed，全量 453 passed，Ruff、全部 src + Action 测试严格 Pyright、wheel/内置 manifest、diff 与敏感高熵扫描通过。系统 Chrome 固定有头专用上下文，DPAPI 状态仅保留 Goofish/Taobao 登录域；页面自然响应绑定本次动作 Request、关键词/页码/可用游标或公开 ID，详情与卖家 DOM 降级必须有独立 canonical/data/结构化 JSON 身份；延迟 document 403/429 与挑战立即中断，风险结果即使页面连续关闭失败也先持久暂停并 poison 会话。MCP 与单 worker 使用独立 SQLite 连接同生共死，停止时先关闭接单门并排空已接纳调用；搜索 owner 保持连续页面，登录竞争不终止 worker。补充全项目 Pyright 仍有 29 个既有测试类型问题，均不在本 Action 改动文件，保留到最终 Phase Gate 清零；两轮最终只读审计未发现剩余 P1/P2 |

### Action 4.3: 完成 Skill 工作流并独立前向测试 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 4.2 |
| 描述 | 让 Skill 解析需求、最多生成一个别名、轮询任务、遍历全部候选、选择 20/10 短名单并推荐 3 项 |
| 涉及文件 | `plugin/xianyu-shopping-assistant/skills/xianyu-buying-assistant/SKILL.md` `tests/contract/test_skill_workflow.py` |
| 验证命令 | `.runtime\python.exe -m pytest tests\contract\test_skill_workflow.py -q` |
| 验证预期 | 原始关键词不被改写，所有游标被消费，覆盖不足时不声称全量或虚构证据 |
| 重试次数 | 2/10 |
| 完成时间 | 2026-07-12 01:34:54 |
| 备注 | 首次正式 Quick-check 为 1 passed/8 failed：Skill 尚未把原词不改写、逐状态工具动作、游标赋值、20/10/50/10/5 上限、补证据后轮询、报告终态、推荐不足不凑数和不可信内容处理写成可机器验证的不变量；第二次为 7 passed/2 failed；最终强化契约后 10 passed。全量 463 passed、Ruff、全部 src + Action 测试严格 Pyright、官方 skill-creator 校验、diff 与敏感高熵扫描通过。Skill 固定原始关键词、最多一别名和 12 状态分派，候选按稳定游标消费全部页并处理 snapshot revision，只有详情成功的 relevant/uncertain 项进入一次性 20/10 调查短名单；空数组、报告未就绪、25 MiB 图片上限、跨对话短名单丢失和统一工具错误均安全降级。无上下文嵌套子代理使用 `小米7sPRO12+256` 完成离线前向测试，正确生成可选单别名、完整工具轨迹、预算等待答复和 0–3 推荐边界，未访问平台、未虚构商品、未修改文件 |

### Action 4.4: 实现安装与诊断脚本 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 4.3 |
| 描述 | 安装隔离 Python/venv/运行时和个人 marketplace 插件，检查 Codex/Chrome/签名，并提供 doctor 风控恢复 |
| 涉及文件 | `install.ps1` `doctor.ps1` `src/xianyu_shopping_assistant/doctor.py` `tests/contract/test_install_scripts.py` |
| 验证命令 | `powershell -NoProfile -ExecutionPolicy Bypass -File install.ps1 -CheckOnly; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m pytest tests\contract\test_install_scripts.py -q` |
| 验证预期 | 检查模式无副作用，安装路径和 marketplace 合并安全，doctor 才能明确恢复风险暂停 |
| 重试次数 | 2/10 |
| 完成时间 | 2026-07-12 02:36:14 |
| 备注 | 第 1 次正式 Quick-check 在 Windows PowerShell 5.1 解析阶段失败：无 BOM UTF-8 中文被按本地代码页读取；第 2 次为 5 passed/4 failed，其中两项是隔离夹具漏建 APPDATA、一项写死 pip-compile 头部行号、一项要求固定 source.path 字面量，均未进入安装写入；最终 Quick-check 12 passed。`-CheckOnly` 在隔离 profile 验证零文件/注册表/插件副作用；实际安装固定 Python 3.12.10、官方签名、哈希锁依赖、PEP 514 注册备份恢复、子路径 reparse 拒绝、venv 暂存切换、marketplace 严格结构/未知字段/用户 policy 保留/原子发布，以及 Codex add 失败回滚。doctor 使用可测试 Python 模块，默认 immutable 只读且遇非空 WAL 安全拒绝，双确认恢复检查 schema/完整性/外键/活动槽/预算/attempt/租约/quarantine，并只 CAS 更新 risk_state/platform_gate，保留 risk_event、登录暂停、预算和历史任务。全量 475 passed、Ruff、全部 src + Action 测试严格 Pyright、wheel、官方插件校验、差异/敏感/高熵扫描通过；两轮最终只读审计未发现剩余 P1/P2。不修改系统 PATH、py 或其他项目环境 |

### Action 4.5: 实现更新与卸载脚本 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 4.4 |
| 描述 | 实现带 cachebuster 的更新和默认保留数据的卸载，只有 -PurgeData 删除登录态与缓存 |
| 涉及文件 | `install.ps1` `doctor.ps1` `update.ps1` `uninstall.ps1` `plugin/xianyu-shopping-assistant/scripts/start-mcp.ps1` `src/xianyu_shopping_assistant/config.py` `src/xianyu_shopping_assistant/doctor.py` `src/xianyu_shopping_assistant/lifecycle_lock.py` `src/xianyu_shopping_assistant/marketplace.py` `src/xianyu_shopping_assistant/mcp_server.py` `tests/unit/test_config_logging.py` `tests/unit/test_lifecycle_lock.py` `tests/unit/test_marketplace.py` `tests/contract/test_install_scripts.py` `tests/contract/test_lifecycle_scripts.py` |
| 验证命令 | `.runtime\python.exe -m pytest tests\contract\test_lifecycle_scripts.py tests\contract\test_install_scripts.py tests\unit\test_lifecycle_lock.py tests\unit\test_marketplace.py -q` |
| 验证预期 | MCP/doctor 与维护脚本跨进程互斥；更新不破坏 marketplace；普通卸载保留数据；PurgeData 仅删除固定运行目录并可安全续清理 |
| 重试次数 | 0/10 |
| 完成时间 | 2026-07-12 05:02:08 |
| 备注 | 不手工改写已安装插件缓存。最终正式 Quick-check 62 passed；全量 525 passed，Ruff、Action 涉及文件严格 Pyright、wheel/sdist、官方插件校验、PowerShell 5.1 AST/BOM、差异/敏感/规避实现扫描均通过。MCP 包装器在解释器启动前持共享锁，安装/更新/卸载持独占锁；marketplace 使用 V2 完整性 journal、幂等 commit receipt、ReplaceFileW 部分失败收敛、并发版本/conflict 证据保留和按 Windows 句柄精确 sidecar 清理。更新与卸载可恢复 orphan；Codex 后验要求同 pluginId 唯一记录且以真实 list 状态判定；默认卸载保留数据，Purge 可跨 marketplace 变更及 owner-only 窗口幂等重试。两轮最终只读审计未发现剩余 P1/P2。恢复保证覆盖进程崩溃，不承诺突然断电时的目录元数据持久性。全项目 Pyright 的 29 个既有测试类型问题保持在 Action 4.7 Gate 清零 |

### Action 4.6: 完成离线 E2E 与安全回归 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 4.5 |
| 描述 | 覆盖多页、重复、空结果、DOM 变化、详情失败、重启、取消、登录失效、挑战、403、429 和风险后零外呼 |
| 涉及文件 | `src/xianyu_shopping_assistant/repository.py` `tests/e2e/test_research_workflow.py` `tests/fixtures/research_scenarios.json` |
| 验证命令 | `.runtime\python.exe -m pytest tests\e2e\test_research_workflow.py -q` |
| 验证预期 | 所有离线工作流通过，数据库/报告/导出计数一致，风险后无平台调用 |
| 重试次数 | 2/10 |
| 完成时间 | 2026-07-12 05:57:24 |
| 备注 | 离线 fixture 不包含真实 Cookie 或账号数据。首次正式 Quick-check 为 5 passed/4 failed，原因是 E2E 风险断言误用了不存在的 `risk_state.reason` 列，已按真实 schema 改为 `reason_code`；第二次审计强化后的 Quick-check 为 10 passed/1 failed，发现 MCP `score_desc` 未遵循分析器持久 `rank_position` 的同分顺序，已统一分页排序。最终正式 Quick-check 11 passed，全量 536 passed，Ruff、格式、Action 文件严格 Pyright、fixture 契约、diff 与敏感扫描均通过。真实双连接工作流覆盖 5 个搜索页、跨词去重、DOM 降级、详情失败、固定评分/短名单/卖家/图片 oracle、报告及 JSONL/CSV；完整列表后重建平台与 worker 不重放，中途重启安全标记 partial 并继续别名；登录失效、挑战、403、429、取消及卖家风控后待处理图片在轮询和重启后均零外呼。两轮最终只读复核未发现剩余 P1/P2 |

### Action 4.7: 运行发布 Gate 并安装个人插件 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 4.6 |
| 描述 | 运行全量 pytest、Ruff、Pyright、wheel、SBOM、插件校验和敏感扫描，然后执行实际个人安装与新任务发现性检查 |
| 涉及文件 | `README.md` `docs/SAFETY.md` `src/xianyu_shopping_assistant/{config,maintenance,repository,runtime,storage,worker}.py` `tests/unit/{test_maintenance,test_storage_migrations}.py` `tests/integration/test_worker.py` 及发布 Gate 触及文件 |
| 验证命令 | `.runtime\python.exe -m pytest -q; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m ruff check .; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m ruff format --check .; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m pyright; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m build --no-isolation; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; powershell -NoProfile -ExecutionPolicy Bypass -File install.ps1` |
| 验证预期 | 所有 Gate 通过，个人 marketplace 中插件安装记录唯一且启用；随后由用户新建 Codex 任务实际调用 `xianyu_get_status` 验证 companion MCP，`codex mcp list` 不作为充分证据 |
| 重试次数 | 3/10 |
| 完成时间 | 2026-07-12 07:59:57 |
| 备注 | 构建产物和 SBOM 放入忽略目录，不提交。第 1 次正式 Gate：545 passed，Ruff、全仓格式、Pyright 0、wheel/sdist 均通过；实际安装因机器已有同版本 Python bundle 而未生成新目录，已改为固定哈希和 PSF 签名的 MSI 行政映像。第 2 次正式命令全部通过且完成幂等安装，随后供应链审计发现聚合 EXE 的中断下载缓存不能自愈，已统一改为临时下载、验证后原子提交。第 3 次正式命令仍为 545 passed 且安装成功，但发布审计发现启动维护会同步阻塞 MCP 事件循环；后续修复复核又发现陈旧文件引用、父任务取消孤儿线程及 fence 绑定边界，故保留为失败并继续修复。第 4 次正式 Gate 最终为 549 passed，Ruff、47 文件格式、全项目 Pyright 0、wheel/sdist、实际幂等安装、官方插件/Skill 校验、pip check、doctor、敏感扫描均通过；SBOM 为 81 个锁定组件、82 个依赖节点、17 个根直接依赖，SHA-256 `93ACD0D9DF0B8B392293D93A631E36EB33788D435BB657A54F80F9E538BF793D`。个人插件记录唯一且启用，已安装 companion MCP 实际握手得到 12 个工具并成功调用 `xianyu_get_status`；schema v6、平台调用 0、任务 0。维护改用线程内专用连接、单任务事务、事务内 fence 续租、协作取消和引用复检；两路最终只读审计均未发现 P1/P2。真实扫码与新任务在线发现性留给 Action 4.12/4.13 验收。 |

### Action 4.8: 修复无人值守研究闭环与筛选语义 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 4.7 |
| 描述 | 修复长任务缓存复用、用户需求未参与候选证据/排序、类别排除误伤、登录风险错误泛化、进度快照一致性、详情响应上限及 Skill 无有界等待导致单次提问提前结束的问题，并更新已安装插件 |
| 涉及文件 | `contracts/openapi.yaml` `generated/tool_manifest.json` `plugin/xianyu-shopping-assistant/skills/xianyu-buying-assistant/SKILL.md` `src/xianyu_shopping_assistant/{analysis,details,models,repository,service}.py` `tests/unit/{test_analysis,test_details,test_repository}.py` `tests/integration/test_mcp_server.py` `tests/contract/{test_openapi_contract,test_registry,test_skill_workflow}.py` `README.md` |
| 验证命令 | `.runtime\python.exe -m pytest tests\unit\test_repository.py tests\unit\test_details.py tests\unit\test_analysis.py tests\integration\test_mcp_server.py tests\contract\test_openapi_contract.py tests\contract\test_registry.py tests\contract\test_skill_workflow.py -q; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m ruff check .; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m ruff format --check .; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m pyright; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m build --no-isolation; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; powershell -NoProfile -ExecutionPolicy Bypass -File update.ps1` |
| 验证预期 | 活动任务始终复用且终态按完成时间缓存 10 分钟；完整请求条件形成可追溯候选证据；合法整机描述不被类别词误排；进度工具读取一致快照并可有界等待；全量紧凑比较与有界详情前沿不会超过响应上限；登录风控保持明确安全错误；已安装插件为新 cachebuster 版本 |
| 重试次数 | 1/10 |
| 完成时间 | 2026-07-12 09:06:12 |
| 备注 | 审计发现的发布后验收阻断项；本 Action 不访问闲鱼。第 1 次正式命令为 126 passed、Ruff/格式/Pyright 全通过，全量另为 567 passed；随后只读复审发现全详情上下文无界、进度跨提交混读和否定语境误判，故记为第 1 次失败并继续修复。第 2 次正式命令为 142 passed、Ruff、47 文件格式、全项目 Pyright 0、wheel/sdist 和实际 `update.ps1` 均通过；最终全量为 583 passed，官方插件/Skill 校验通过，MCP 严格校验 12 工具且 0 错误/0 警告，diff/运行态/敏感扫描通过。已安装版本为 `0.1.0+codex.20260712010245`，仓库与安装副本的 Skill/manifest SHA-256 一致；真实 stdio 握手确认 12 工具、进度等待上限 60、详情批量上限 10，状态为未登录、无风险暂停、任务 0、平台预算使用 0。单次进度调用最多等待 60 秒；整体研究仍受 Codex 任务生命周期与本地资源约束，不能承诺应用退出后自动唤醒模型。 |

### Action 4.9: 收敛最终需求与安全审计缺口 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 4.8 |
| 描述 | 修复跨进程搜索续采、短名单恢复、超大候选上下文、任意排除词否定误伤、风险后图片并发外呼及安装源重解析点，并校正文档语义 |
| 涉及文件 | `PLAN.md` `README.md` `docs/SAFETY.md` `contracts/openapi.yaml` `generated/tool_manifest.json` `plugin/xianyu-shopping-assistant/skills/xianyu-buying-assistant/SKILL.md` `src/xianyu_shopping_assistant/{analysis,collector,details,enrichment,mcp_server,models,platform,safety,search,service,text_matching}.py` `scripts/generate_tool_manifest.py` `scripts/lifecycle_transaction.ps1` `install.ps1` `update.ps1` `uninstall.ps1` `doctor.ps1` 及对应 unit/integration/contract/E2E 测试 |
| 验证命令 | `.runtime\python.exe -m pytest -q; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m ruff check .; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m ruff format --check .; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m pyright; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m build --no-isolation; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; powershell -NoProfile -ExecutionPolicy Bypass -File update.ps1; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; powershell -NoProfile -ExecutionPolicy Bypass -File doctor.ps1` |
| 验证预期 | 进程重建后在可证明页链时逐页校验并继续剩余搜索；已提交短名单可从同一快照恢复；完整已评分集按价格安全、结构化条件满足度及多样通道有界归并，Codex 上下文只读取前沿；否定排除词不误杀；同目标 API 风险不受数据身份过滤且风险暂停后零外呼；图片与页面共享单飞槽；安装和更新拒绝祖先及子树重解析点；全部 Gate 与实际更新通过 |
| 重试次数 | 1/10 |
| 完成时间 | 2026-07-12 15:15:27 |
| 备注 | 本 Action 未访问闲鱼；人工扫码留给 Action 4.12。第 1 次正式 Gate 因外层执行器误设 1 秒超时，在 pytest 尚未完成时被终止，保留为失败记录。第 2 次完整 Gate 为 733 passed，Ruff、50 文件格式、全项目 Pyright 0、wheel/sdist、实际 `update.ps1` 和 `doctor.ps1` 全通过。官方源/安装插件与 Skill 校验通过，MCP 严格校验 12 工具且 0 错误/0 警告，生成清单、diff、运行态与敏感凭据扫描通过。已安装唯一启用版本为 `0.1.0+codex.20260712065306`；源码与安装副本 Skill SHA-256 `86588DB09FC6D260B9D6CAAC858B660A262AE0FCACE70E7342260BE5EBB20411`、manifest SHA-256 `CCF9C29FC19A9684CDE1F87D4BC3DE519A3EC63AF7B34D1EEB2376673120B8B6` 分别一致，无 lifecycle journal 或 stage/failed 残留。真实 stdio 握手发布 12 个白名单工具并成功调用 `xianyu_get_status`：未登录、无风险暂停、活动任务 0，未打开浏览器或产生平台调用。 |

### Action 4.10: 补齐在线验收可观测性与跨任务恢复 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 4.9 |
| 描述 | 以加法式契约回显可确定重放的完整研究请求及指纹，返回逐任务搜索/详情/卖家平台导航计数，并让缓存详情携带持久短名单所需的完整候选摘要，保证跨 Codex 任务可恢复推荐且缓存复跑可直接证明零新增导航 |
| 涉及文件 | `PLAN.md` `README.md` `contracts/openapi.yaml` `generated/tool_manifest.json` `plugin/xianyu-shopping-assistant/skills/xianyu-buying-assistant/SKILL.md` `src/xianyu_shopping_assistant/service.py` 及对应 integration/contract/E2E 测试 |
| 验证命令 | `.runtime\python.exe scripts\generate_tool_manifest.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m pytest -q tests\integration\test_mcp_server.py tests\contract\test_openapi_contract.py tests\contract\test_skill_workflow.py tests\e2e\test_research_workflow.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m ruff check src\xianyu_shopping_assistant\service.py tests\integration\test_mcp_server.py tests\contract\test_openapi_contract.py tests\contract\test_skill_workflow.py tests\e2e\test_research_workflow.py scripts\generate_tool_manifest.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m ruff format --check src\xianyu_shopping_assistant\service.py tests\integration\test_mcp_server.py tests\contract\test_openapi_contract.py tests\contract\test_skill_workflow.py tests\e2e\test_research_workflow.py scripts\generate_tool_manifest.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m pyright src\xianyu_shopping_assistant\service.py tests\integration\test_mcp_server.py tests\contract\test_openapi_contract.py tests\contract\test_skill_workflow.py tests\e2e\test_research_workflow.py` |
| 验证预期 | 12 个工具名和只读白名单不变；进度、任务列表和报告返回同一完整请求、稳定 SHA-256 指纹及逐任务三类导航计数；相同请求复用同一 `job_id`、`cache_reused=true` 且导航计数不变；终态持久短名单可仅凭进度和缓存详情恢复 URL、价格位置、评分组成、风险标签与证据；生成清单、契约、Skill 和运行模型严格一致 |
| 重试次数 | 0/10 |
| 完成时间 | 2026-07-12 16:44:48 |
| 备注 | 本 Action 只做离线实现与验证，未打开浏览器或访问闲鱼。第一次正式 Quick-check 为 77 passed，Ruff、6 文件格式检查及定向严格 Pyright 0 错误；官方 Skill 校验通过，生成清单仍为 12 个只读白名单工具且无差异。完整请求回显使用持久缓存键的规范文本与排序词组，可原样重放并保持同一 SHA-256 指纹；原始关键词仍逐字保留。E2E 在研究终态后重建整个 MCP service，仅凭持久短名单与详情 `summary` 恢复 URL、价格百分位、评分组成、风险和证据，并证明相同请求复跑后 `job_id`、指纹及 search/detail/seller/total 导航计数均不变。平台导航计数不包含登录页和静态图片请求。 |

### Action 4.11: 补齐任务发现分页与终态窗口契约 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 4.10 |
| 描述 | 让新 Codex 任务遍历全部本地任务分页后再按完整请求恢复；在进度和报告中回显可信完成时间供 10 分钟缓存窗口验收；把缓存详情所需的当前分析状态前置条件写入 OpenAPI 唯一事实源 |
| 涉及文件 | `PLAN.md` `README.md` `contracts/openapi.yaml` `generated/tool_manifest.json` `plugin/xianyu-shopping-assistant/skills/xianyu-buying-assistant/SKILL.md` `src/xianyu_shopping_assistant/service.py` 及对应 integration/contract/E2E 测试 |
| 验证命令 | `.runtime\python.exe scripts\generate_tool_manifest.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m pytest -q tests\integration\test_mcp_server.py tests\contract\test_openapi_contract.py tests\contract\test_skill_workflow.py tests\e2e\test_research_workflow.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m ruff check src\xianyu_shopping_assistant\service.py tests\integration\test_mcp_server.py tests\contract\test_openapi_contract.py tests\contract\test_skill_workflow.py tests\e2e\test_research_workflow.py scripts\generate_tool_manifest.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m ruff format --check src\xianyu_shopping_assistant\service.py tests\integration\test_mcp_server.py tests\contract\test_openapi_contract.py tests\contract\test_skill_workflow.py tests\e2e\test_research_workflow.py scripts\generate_tool_manifest.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m pyright src\xianyu_shopping_assistant\service.py tests\integration\test_mcp_server.py tests\contract\test_openapi_contract.py tests\contract\test_skill_workflow.py tests\e2e\test_research_workflow.py` |
| 验证预期 | 未知 `job_id` 时以 50 条分页遍历到 `has_more=false`，拒绝缺失或重复游标且可发现第 51 条之后的精确任务；所有进度显式返回 `finished_at`，终态报告保证为有效时间；缓存复跑可证明发生在完成后 10 分钟内；详情工具清单明确 `awaiting_shortlist`、`completed`、`partial` 与当前分析快照前置条件；12 工具名和安全边界不变 |
| 重试次数 | 0/10 |
| 完成时间 | 2026-07-12 18:14:03 |
| 备注 | 本 Action 只做离线实现与验证，未打开浏览器或访问闲鱼。第一次正式 Quick-check 为 79 passed，Ruff、6 文件格式检查及定向严格 Pyright 0 错误；官方 Skill 校验与 OpenAPI 生成一致性通过，工具名仍为 12 个。集成测试创建 55 个任务并以 50 条分页完整遍历两页，证明第 51 条后的任务可发现且无游标重复；Skill 对缺失/重复游标安全失败并在扫完全部页后才精确匹配。进度对非终态显式返回 `finished_at=null`，取消和报告终态返回持久完成时间；E2E 证明复跑发生在 `finished_at + 10 分钟` 内且复用响应保持同一时间。详情工具生成描述明确三个允许状态及 `analysis_not_ready`，任务分页只访问本地 SQLite，不消耗平台预算。 |

### Action 4.12: 修复真实 Chrome 登录态保存兼容性与诊断 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 4.11 |
| 描述 | 修复 Playwright 1.61 与 Chrome 150 实际 `storage_state` 中分区 Cookie 字段的严格模型兼容问题；仅显式、有界支持已确认字段，继续拒绝未知结构；返回不含秘密的失败阶段码，更新已安装插件并完成真实扫码和跨 MCP 进程重载验证 |
| 涉及文件 | `PLAN.md` `src/xianyu_shopping_assistant/session.py` `src/xianyu_shopping_assistant/service.py` `tests/unit/test_session_security.py` `tests/integration/test_mcp_server.py` |
| 验证命令 | 自动: `.runtime\python.exe -m pytest tests\unit\test_session_security.py tests\integration\test_mcp_server.py -q; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m ruff check src\xianyu_shopping_assistant\session.py src\xianyu_shopping_assistant\service.py tests\unit\test_session_security.py tests\integration\test_mcp_server.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m ruff format --check src\xianyu_shopping_assistant\session.py src\xianyu_shopping_assistant\service.py tests\unit\test_session_security.py tests\integration\test_mcp_server.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m pyright src\xianyu_shopping_assistant\session.py src\xianyu_shopping_assistant\service.py tests\unit\test_session_security.py tests\integration\test_mcp_server.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m pytest -q; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m build --no-isolation; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; powershell -NoProfile -ExecutionPolicy Bypass -File update.ps1; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; powershell -NoProfile -ExecutionPolicy Bypass -File doctor.ps1`；人工: 更新后调用一次 `xianyu_open_login(confirm=true)`，确认加密文件存在且不含明文 JSON，同一 MCP 进程与完全重启后的新 stdio MCP 均返回 `login_state=logged_in` |
| 验证预期 | Windows DPAPI 往返通过；真实 Playwright 分区 Cookie 状态可严格校验、加密落盘并恢复，未知字段仍拒绝；错误只返回脱敏阶段码；更新后扫码成功，同一及新 stdio MCP 进程均返回 `logged_in`；不读取日常 Chrome Profile、不手工注入 Cookie，仅恢复本插件 DPAPI 加密状态，不修改 UA 或浏览器指纹 |
| 重试次数 | 1/10 |
| 完成时间 | 2026-07-12 22:33:36 |
| 备注 | 首次真实扫码已证明网页端完成登录，但加密状态文件未生成；开发和安装运行时的 Windows DPAPI 往返均通过。Playwright 1.61 协议 `NetworkCookie` 可返回 `partitionKey` 与 `_crHasCrossSiteAncestor`，修复前严格模型未声明这两个字段；修复保持 `extra="forbid"`，没有记录 Cookie 名值或完整状态。第 1 次正式验证的定向测试、静态检查、全量测试、构建和插件切换均已推进，但外层 10 分钟超时发生在旧 venv 的 `backup_cleanup`；后台事务随后自行完成，journal 清除、生命周期锁释放、源码与安装运行时 SHA-256 一致且 doctor 通过，仍按退出码 124 记为失败。第 2 次拆分正式验证通过：84 项定向测试、750 项全量测试、Ruff、格式、Pyright、wheel/sdist、实际 `update.ps1`、doctor、官方插件/Skill 校验、源码/安装运行时哈希和敏感运行态检查均通过；安装版本为 `0.1.0+codex.20260712140709`。本机隔离 Chrome 合成 CHIPS 状态已完成捕获 -> 严格模型 -> Windows DPAPI -> 新上下文恢复。更新后的第 1 次人工扫码等待 180 秒后返回 `LoginTimeoutError`，无风险暂停、无 schema/DPAPI 错误且未写入状态；用户再次明确确认后，第 2 次扫码成功，同一 MCP 与全新 stdio MCP 均为 `logged_in`。加密文件为普通文件、版本 1、252562 字节，不含明文 `"cookies"` 标记；doctor 仍显示无风险暂停和未收敛操作。 |

### Action 4.13: 恢复完整紧凑候选的游标分批比较 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 4.12 |
| 描述 | 将常规推荐从一次最多 20 条的 `frontier` 改为当前分析快照下 `cursor=null, limit=50, relevance=all, order_by=stable` 的精简 `scan` 投影逐页消费；Codex 比较全部紧凑候选且只维护最多 20 项滚动短名单，完整扫描后才分批读取详情并提交补证据集合；把扫描 revision、期望总数、已处理唯一数和完成证明持久化，供跨 Codex 任务恢复与服务端短名单门禁使用 |
| 涉及文件 | `.gitignore` `PLAN.md` `README.md` `docs/SAFETY.md` `contracts/openapi.yaml` `generated/tool_manifest.json` `plugin/xianyu-shopping-assistant/skills/xianyu-buying-assistant/SKILL.md` `src/xianyu_shopping_assistant/{storage,repository,service,enrichment,mcp_server}.py` `tests/unit/{test_storage_migrations,test_repository,test_enrichment}.py` `tests/integration/test_mcp_server.py` `tests/contract/{test_openapi_contract,test_skill_workflow}.py` `tests/e2e/test_research_workflow.py` |
| 验证命令 | `.runtime\python.exe scripts\generate_tool_manifest.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m pytest -q tests\unit\test_storage_migrations.py tests\unit\test_repository.py tests\unit\test_enrichment.py tests\integration\test_mcp_server.py tests\contract\test_openapi_contract.py tests\contract\test_registry.py tests\contract\test_skill_workflow.py tests\e2e\test_research_workflow.py --basetemp .test-tmp\action-4.13-targeted -p no:cacheprovider; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m ruff check .; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m ruff format --check .; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m pyright; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m pytest -q --basetemp .test-tmp\action-4.13-full -p no:cacheprovider; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m build --no-isolation; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; $env:PYTHONUTF8='1'; .runtime\python.exe C:\Users\YRMDLG\.codex\skills\.system\plugin-creator\scripts\validate_plugin.py plugin\xianyu-shopping-assistant; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe C:\Users\YRMDLG\.codex\skills\.system\skill-creator\scripts\quick_validate.py plugin\xianyu-shopping-assistant\skills\xianyu-buying-assistant; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; powershell -NoProfile -ExecutionPolicy Bypass -File update.ps1; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; powershell -NoProfile -ExecutionPolicy Bypass -File doctor.ps1` |
| 验证预期 | 12 个工具名和平台只读白名单不变；分析未就绪统一返回可重试 `analysis_not_ready`；候选页回显 `snapshot_revision`，旧 revision 游标及跨连接变化统一返回可重试 `candidate_snapshot_changed`；每页 `job_id`、revision、total 恒定，ID 不重复，非末页有唯一非空游标，末页游标为空；最终 `processed_unique = total = counts.unique_items` 且分类计数闭包一致；只有匹配当前分析 revision 的持久完整扫描证明才能提交短名单；快照变化时清空累计状态并最多从第一页重启一次；55 个候选且最佳项位于第 51 项之后的测试证明没有首屏偏置；Skill 只保留最多 20 项滚动短名单并以每批最多 10 项读取其详情，安装副本更新成功 |
| 重试次数 | 2/10 |
| 完成时间 | 2026-07-13 03:26:31 |
| 备注 | 本 Action 未访问闲鱼；`frontier` 仅保留兼容审查，常规推荐固定逐页扫描完整紧凑候选。第 1 次正式 Gate 的定向测试为 213 passed，Ruff、50 文件格式与 Pyright 0 错误；全量测试在 managed sandbox 中为 741 passed/17 failed/1 skipped，失败均来自安装检查网络被阻断或生命周期测试的 `Get-CimInstance` 被拒绝，按失败计数；沙箱外重跑为 759 passed。第 2 次 Gate 的构建、官方插件/Skill 校验及实际更新成功，但 doctor 因现有运行库仍为 schema v6 而拒绝；新安装运行时使用与 MCP 启动相同的幂等初始化器事务迁移到 v7 后 doctor 通过，仍按失败计数。第 3 次完整 Gate 为定向 213 passed、全量 759 passed，Ruff、50 文件格式、全项目 Pyright 0、wheel/sdist、官方插件/Skill 校验、实际幂等更新和 doctor 全部通过。最终安装版本为 `0.1.0+codex.20260712190748`，个人插件记录唯一且启用；源码与安装副本 Skill SHA-256 均为 `E354A168573AF41D892AF94D67745FE282D4F4B509DE06C96997D74E638B6161`，manifest 均为 `5CBA66E0499B36A418651B40EE310B3D60D9E46EF1BF6DED9423EE3934808FF3`，无 lifecycle journal 或 stage 残留。真实已安装 stdio MCP 发布 12 个白名单工具并成功调用 `xianyu_get_status`：`logged_in`、无风险暂停、活动任务 0、平台预算使用 0。离线 E2E 真实走 55 个相关商品的搜索解析、详情、评分和两页扫描，最佳候选位于第 51 项且进入滚动短名单；未绑定旧 revision/不同总数可从第一页重建，绑定后禁止覆盖。契约审查修正跨任务游标文案及有状态候选扫描的 readOnly/idempotent 注解；19 个变更文件的敏感路径、凭据和规避实现扫描通过。 |

### Action 4.14: 执行真实关键词在线验收 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 4.13 |
| 描述 | 将真实验收改为可审计且优先缩短首次有用结果时间的两阶段漏斗：第一阶段完整保存列表标题/富标题、价格、地区和缩略图，只对明确错型号、配件/求购/维修/租赁、已知价格超出用户硬预算或标题明确瑕疵的商品跳过详情；原始关键词第一页落盘后，进度只读发布一次 `first_page_snapshot`，以清洗后的最多 10 项列表数据尽早展示市场概览，但明确它仅代表原词第一页、未核验详情成色或芝麻信用且不是购买建议。第二阶段先按“相关且预算内 → 不确定且预算内 → 相关但信息不足 → 其余保留项”分层，再在同层内按用户偏好价带、列表近新证据、明确随商品赠送的附件及列表信息完整度优先采详情。用户后补的“差不多 `2000–2500` 元”保留为研究请求偏好价带，独立筛选档案只把 `2500` 元设为硬上限、最低价设为 `null`；低于 `2000` 元的相关项不硬删，而是结合市场分布、描述完整度和信用证据标记异常低价并降权。至少 8 个高潜详情尝试终结、至少 1 个详情成功，且至少 3 个候选已有结构化偏好证据时，进度显式发布只读 `provisional_preview`；若 8 次后仍不足 3 个偏好合格候选，则在 10 次详情尝试终结时兜底开放并如实报告不足。Codex 可通过现有候选与详情工具的 `analysis_scope=provisional` 读取最多 20 个单页暂定前沿及每批最多 10 个缓存详情；候选页的 `snapshot_revision` 必须原样绑定详情请求与响应，revision 变化时丢弃整次暂定结果。暂定分析只给带样本数、剩余数和证据局限的条件建议，不得持久化评分、排名、扫描证明或短名单，不产生平台导航，不阻塞同一 worker 继续采长尾，也不得触发卖家页、图片下载或在售刷新；后续详情允许替换暂定候选。近乎全新/无磕碰、芝麻信用良好/优秀/极好及赠品偏好也保存到该版本化筛选档案，不修改原始 `research_request` 或请求指纹；全量紧凑扫描必须回显缩略图、筛选决策、信用来源、近新/瑕疵/赠品信号和完整安全图片 URL 数量。详情与卖家主页公开信用指标按来源合并，冲突或缺失均要求人工核实；自然详情响应中若被动带回首屏评论，只保存去标识且有界的文本，不滚动或翻页。短名单最多 20 个卖家、10 个图片/在售候选；在最终报告前对在售候选执行一次正常详情预算内的只读刷新，只有显式状态才记在售/不可用，未知不得推断。允许空短名单正常终结且推荐 0 个。保留真实 canary 已支持的详情均衡档 `12–24 秒 / 每 20 项冷却 5 分钟 / 2 小时 60 项 / 每日 180 项`，先用列表硬筛和高潜先行减少首次等待；现有证据不足以把长期预算提高到 `80/240`，后续提速必须作为独立受控 canary。继续保持全局串行和首次风险即持久暂停。暂定建议后仍须完成全部候选扫描、0–3 个最终真实推荐及 `finished_at + 10 分钟` 内原样缓存零导航复跑。 |
| 涉及文件 | `PLAN.md`、`README.md`、`contracts/openapi.yaml`、`generated/tool_manifest.json`、`docs/RESEARCH.md`、`docs/SAFETY.md`、`install.ps1`、`update.ps1`、`scripts/generate_tool_manifest.py`、`plugin/xianyu-shopping-assistant/.codex-plugin/plugin.json`、`plugin/xianyu-shopping-assistant/.mcp.json`、`plugin/xianyu-shopping-assistant/skills/xianyu-buying-assistant/SKILL.md`、`src/xianyu_shopping_assistant/{analysis,collector,config,details,doctor,enrichment,export,mcp_server,models,platform,repository,runtime,safety,search,selection,service,snapshot_evidence,storage,text_matching,worker}.py`、`tests/{unit,integration,contract,e2e}` 中对应回归；在线运行产物禁止提交 |
| 验证命令 | 自动: `$env:PYTHONUTF8='1'; .runtime\python.exe scripts\generate_tool_manifest.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m pytest -q tests\unit tests\integration tests\contract tests\e2e --basetemp .test-tmp\action-4.14-full -p no:cacheprovider; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m ruff check .; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m ruff format --check .; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m pyright; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m build --no-isolation; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe C:\Users\YRMDLG\.codex\skills\.system\plugin-creator\scripts\validate_plugin.py plugin\xianyu-shopping-assistant; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe C:\Users\YRMDLG\.codex\skills\.system\skill-creator\scripts\quick_validate.py plugin\xianyu-shopping-assistant\skills\xianyu-buying-assistant; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; powershell -NoProfile -ExecutionPolicy Bypass -File update.ps1; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; & "$env:LOCALAPPDATA\XianyuShoppingAssistant\venv\Scripts\python.exe" -c "from xianyu_shopping_assistant.config import load_config; from xianyu_shopping_assistant.storage import get_schema_version, initialize_database; connection=initialize_database(load_config().paths.database_path); print(f'[迁移] schema v{get_schema_version(connection)}'); connection.close()"; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; powershell -NoProfile -ExecutionPolicy Bypass -File doctor.ps1`；人工: 更新当前任务的独立筛选档案，确认原请求指纹不变且零平台导航；以 `小米pad7S Pro 12+256` 和唯一别名继续两阶段采集，在现有 `60/180` 详情档位记录列表硬筛跳过数与实际节省导航；确认首屏快照只含原始关键词第一页、最多 10 项和三条固定限制，读取时平台导航增量为 0；确认暂定预览只在“8 次终结且 3 个偏好合格”或“10 次终结兜底”且至少 1 个详情成功时开放，候选页与详情请求/响应使用同一 `snapshot_revision`，读取时平台导航增量为 0；完成完整扫描、空或非空短名单补证据及一次性在售刷新；核对 `checked_at <= finished_at`、全量导出、0–3 个推荐，并在完成后 10 分钟内原样重放完整请求。 |
| 验证预期 | 迁移对旧库幂等且在途任务保守回填；筛选档案有独立 hash/revision，更新不改变原请求指纹或产生平台导航；明确不符项零详情导航但保留在导出中，筛选闭包满足 `selected + skipped = relevant + uncertain`；当前近似预算档案只把 `2500` 元作为硬上限，低于 `2000` 元的相关项仍进入详情并带异常低价证据，不把低价本身当成骗子结论；详情先按四层优先级、再按偏好价带/近新/明确赠品/信息完整度稳定排序。原始关键词第一页落盘前首屏快照不可读，落盘后只读返回该页清洗结果、最多 10 项和三条固定限制且零平台导航。少于 8 个终结详情，或 8 次时少于 3 个偏好合格候选，暂定预览不可读；达到 8 次、至少 3 个偏好合格候选且至少 1 个成功详情，或达到 10 次且至少 1 个成功详情时开放兜底。达到门槛后 `provisional_preview` 回显成功样本数和剩余详情数，`analysis_scope=provisional` 只允许单页最多 20 个前沿及其缓存详情、候选页 `snapshot_revision` 必须原样绑定详情请求/响应、revision 变化时丢弃整次暂定结果，并保持零平台导航、零持久评分/排名/扫描证明/短名单；worker 继续长尾且后续快照可替换暂定候选，Skill 必须把它称为条件建议并继续轮询，不能补卖家/图片/在售证据或冒充最终推荐。最终完整扫描仍不得因暂定前沿或详情读取上限漏掉后部最佳项；详情/主页芝麻等级不丢失且冲突可见；全部安全图片 URL 被保存，附件按页有界读取；评论仅为同次导航自然首屏的去标识不可信文本；在售刷新只能绑定最终短名单、最多 10 项、风险后零外呼、全部终结后才写 `finished_at`；空短名单可终结且推荐 0 个；真实两阶段续跑在 `60/180` 档位无新增风险，且跳过详情数可审计；不得把本次样本宣称为通用安全区间或据此自动提高到 `80/240`；终态缓存复跑保持同一 `job_id`、请求指纹、筛选档案 hash、`finished_at` 和全部导航计数不变。若在线只触发风控，只能记录“安全暂停已验证、在线兼容性未验证”。 |
| 重试次数 | 10/10 |
| 完成时间 | 2026-07-15 05:42:53 |
| 第 7–10 次 Gate | 第 7 次为 `1157 passed`，实际更新、schema v10 和 doctor 通过，安装版 `0.1.0+codex.20260714193215`；真实升级任务暴露中间版分析快照仍标为 v4、worker 因版本号相同不重算的问题，最终分析契约升为 v5。第 8 次同为 `1157 passed`，安装版 `0.1.0+codex.20260714200629`，v5 对旧 `awaiting_shortlist` 快照完成零导航重算。第 9 次为 `1159 passed`，修复导出在 worker 心跳并发下把全库 `data_version` 变化误判为研究快照变化的问题，安装版 `0.1.0+codex.20260714210201`。第 10 次为 `1165 passed`，Ruff、54 文件格式、Pyright 0 错误、wheel/sdist、官方插件/Skill 校验、实际更新、schema v10 和 doctor 全部通过；最终唯一安装版为 `0.1.0+codex.20260714213420`。 |
| 在线终态 | 任务 `475269edfec04573b90b544d8a978a66` 于北京时间 `2026-07-15 04:38:18.958` 以 `partial` 终结；导航为搜索 21、详情 309、卖家 10、合计 340，无登录或风险暂停。完整紧凑扫描为 11 页、`540/540`，分类闭包为 211 relevant、78 uncertain、251 excluded；详情 `261/263` 成功，卖家 `10/10` 成功，图片 `0/26` 成功。原词 1 页后 `parse_error`，别名 18 页后 `fetch_error`，因此只能声明当前已发现数据的完整分析，不能声明平台全量。最终没有候选取得明确 `available` 状态，正式推荐为 0；商品 `1037849043367` 与 `1051227122781` 仅保留为必须先人工确认仍在售及实物状态的条件候选。 |
| 缓存与导出 | 在 `finished_at + 10 分钟`内原样复跑返回同一 `job_id`、`cache_reused=true`，请求指纹 `d132f5d3fefcefa6c6d4b8d68c617cce2e1b0097c025218b16be0dd3b64dbf96`、筛选档案 hash `70cfd5058b147fea8dbd6cf2d85d36a9ca8713f038e6d90edf6c47ae03ad0163`、档案 revision 2、完成时间及 `21/309/10/340` 导航计数均不变。JSONL 与 CSV 均导出 540 条；SHA-256 分别为 `44bf47ea3ca308793d702b6be3addd1b5d70bf3e0db2226253a7eafe595eac94` 与 `e68fea000ab06e5ddb6a9cb9f934392038e12402c27902742d37ae28cb4106cc`。 |
| 图片与收尾 | 本次 26 张图片均因历史任务保存的白名单 CDN HTTP URL 在网络前被安全拒绝，没有产生图片外呼。最终实现只把三个精确阿里 CDN、无用户信息、无显式 HTTP 端口、无 fragment 且路径非空的 HTTP URL 本地规范化为 HTTPS；fetcher 仍拒绝 HTTP，HEIC/MIME 策略未放宽，旧 `metadata_only` 行也在读取时规范化。第 10 次 Gate 已证明修复进入安装副本，但本终态任务不自动重试图片，所以“图片在线成功”仍未验证。空闲期 WAL checkpoint 为 `(0,0,0)`、SQLite `quick_check=ok`，插件缓存唯一、生命周期无 journal/stage/backup/failed 残留，运行态跟踪与疑似凭据扫描均为 0。 |
| 备注 | 第 1 次新 Codex 任务验收未产生平台导航：Skill 已加载，但 companion MCP 没有工具缓存。Codex App Server 日志确认已发现并启动该服务，随后 Windows PowerShell 启动横幅污染 stdout，`rmcp` 对 `Windows PowerShell`/版权提示报 JSON 解析失败，状态持续 `has_cached_tools=false`；修复入口增加 `-NoLogo`，并固定 `cwd=.` 与 `./scripts/start-mcp.ps1`。修复后的独立 Codex 进程已真实调用 `xianyu_get_status`，返回已登录且无风险暂停。旧验收词在 17 页得到 496 条宽泛结果；用户据此明确把首词纠正为 `小米pad7S Pro 12+256`，旧任务 `8105fd62e953422d929d6b558cc8e7ce` 已确认取消且不参与推荐。新任务 `475269edfec04573b90b544d8a978a66` 已逐字保存首词 `小米pad7S Pro 12+256` 和别名 `小米 Pad 7S Pro 12+256`，请求指纹为 `d132f5d3fefcefa6c6d4b8d68c617cce2e1b0097c025218b16be0dd3b64dbf96`；当前因全局两小时搜索预算处于 `waiting_budget`，计划于 `2026-07-13 06:33:36 +08:00` 恢复，两个查询均尚未产生平台导航。预算前的全新 Codex CLI 已真实发现工具、核对登录/指纹并完成 5 次 `after_revision=2, wait_seconds=60` 长轮询，导航计数保持 0；CLI 随后自行结束，未满足 Skill 的单轮持续等待要求，因此改由同线程心跳在预算前只读观察、预算释放后反复恢复同一 job，不能把本次视为在线兼容性通过。该次退出还留下非零 WAL；生命周期空闲检查已证明无活动 worker 后安全收敛 WAL。代码审计发现 runtime 页面关闭异常会跳过两个数据库连接关闭、数据库初始化 SQLite 异常会泄漏已创建连接，现作为第 2/10 次重试修复并补真实 WAL/stdio 回归；相关模块 `134 passed`，当前全量预回归 `764 passed`，Ruff、50 文件格式、Pyright、sdist/wheel 均通过。`update.ps1` 的首次外层 10 分钟超时由 journal 在第二次运行幂等收敛，实际安装版本 `0.1.0+codex.20260712220143` 唯一启用，源码与安装包修复文件哈希一致，lifecycle stage/backup/journal 为空且 doctor 通过。详情节奏复核后采用 `12–24 秒 / 每 20 项冷却 5 分钟 / 2 小时 60 项 / 每日 180 项` 的均衡档，更新后的唯一启用版本为 `0.1.0+codex.20260713121506`，源码与安装副本配置哈希一致；真实 canary 从详情导航 100、成功详情 63 开始，新增 80 次导航并全部成功落盘，总导航 180、成功详情 143，0 个新错误码、0 个新增风险事件或登录/风险暂停。前 40 次中 38 个非冷却调用间隔为 `13.022–25.036` 秒、P50 `19.010` 秒、P95 `25.026` 秒；第 60 个两小时窗口调用后准确等待到最早窗口调用加 2 小时。首个 20 项 canary 和最终 80 项持续段正常关闭后，活动操作与未收敛 attempt 均为 0、WAL 为 0；批次冷却样本分别混有停机恢复或被两小时上限支配，只能证明没有早于 5 分钟。第 181 个详情名额申请没有产生平台外呼，任务在导航仍为 180 时进入 `waiting_budget`，准确等待到当日最早详情调用加 24 小时，即 `2026-07-14 14:33:42 +08:00`；当前还有相关 34 项、不确定 179 项详情待采。该证据只证明本账号与网络下的短期兼容性，不足以声称通用安全区间或支持继续提速。第 3 次正式 Gate 的 1091 项全量测试、Ruff、54 文件格式、Pyright 0 错误、sdist/wheel 和官方插件校验均通过，但官方 Skill 校验脚本按系统 GBK 读取中文 `SKILL.md` 时抛出 `UnicodeDecodeError`；fail-fast 保证 `update.ps1` 和 `doctor.ps1` 未执行，验证命令已显式固定 `PYTHONUTF8=1`。第 6 次正式 Gate 的 1141 项全量测试、Ruff、54 文件格式、Pyright 0 错误、sdist/wheel 及官方插件/Skill 校验均通过，但实际 `update.ps1` 检测到生命周期锁被另一闲鱼助手进程占用并完成回滚；schema 与 doctor 因 fail-fast 未执行，按失败计数，必须查明持有者和回滚状态后再重试。不能绕过验证码或把安全暂停当作完整验收；扫码和风险人工确认不受 10 次自动修复上限影响 |

### Action 4.15: 完成重启后的最终安装版强证据审计 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 4.14 |
| 描述 | 在不重新搜索、不开详情页且不修改终态研究任务的前提下，固化并执行最终安装副本审计：先安全收敛 Codex companion，证明已安装 stdio MCP 能从干净生命周期完成 `initialize`、精确发布 12 个白名单工具并只读调用状态与终态报告；再由全新 `codex exec --ephemeral` 任务实际加载最终 Skill 并调用状态、报告、候选分页和缓存详情，确认不是模型复述且平台导航不变；最后只对终态任务已捕捉的一张精确白名单阿里 CDN 图片执行一次无 Cookie、无重定向的 HTTPS 内存 canary，验证 MIME、5 MiB、1600 像素、SHA-256 和元数据清除，且不写图片、不改变任务、候选、图片记录或平台预算。任何 403/429 立即持久风控暂停且不重试；单次成功仅证明该响应链路，不外推为通用安全区间。 |
| 涉及文件 | `PLAN.md`、`scripts/audit_installed_plugin.py`、`contracts/openapi.yaml`、`generated/tool_manifest.json`、`plugin/xianyu-shopping-assistant/skills/xianyu-buying-assistant/SKILL.md`、`src/xianyu_shopping_assistant/enrichment.py`、`src/xianyu_shopping_assistant/service.py`、`tests/unit/test_audit_installed_plugin.py`、`tests/unit/test_enrichment.py`、`tests/contract/test_openapi_contract.py`、`tests/contract/test_skill_workflow.py`、`tests/integration/test_mcp_server.py`、`tests/e2e/test_research_workflow.py`；若审计继续暴露产品缺陷，再单独扩展对应源码与回归范围 |
| 验证命令 | 自动: `$env:PYTHONUTF8='1'; .runtime\python.exe scripts\generate_tool_manifest.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m pytest -q tests\unit tests\integration tests\contract tests\e2e --basetemp .test-tmp\action-4.15-full -p no:cacheprovider; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m ruff check .; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m ruff format --check .; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m pyright; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m build --no-isolation; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe C:\Users\YRMDLG\.codex\skills\.system\plugin-creator\scripts\validate_plugin.py plugin\xianyu-shopping-assistant; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe C:\Users\YRMDLG\.codex\skills\.system\skill-creator\scripts\quick_validate.py plugin\xianyu-shopping-assistant\skills\xianyu-buying-assistant`；实机: 在 companion 已收敛时运行 `update.ps1` 安装最终副本；在无非终态任务时运行安装版 stdio 审计；运行全新只读 `codex exec --ephemeral --json` 并核对真实插件工具事件；对固定历史缓存图片执行一次显式确认的 HTTPS 内存 canary；最后运行 `doctor.ps1`、SQLite quick-check、WAL 与生命周期残留检查 |
| 验证预期 | final 与 provisional 的详情请求都必须显式绑定非空 `snapshot_revision`；旧 revision 统一返回可重试 `candidate_snapshot_changed`；混合批次中的详情失败、无当前排名和未知 ID 按输入顺序进入 `missing_candidate_ids`，同批有效项保持输入顺序正常返回。最终安装版版本唯一且源码/缓存/venv 哈希一致；stdio 工具名精确等于 12 个 manifest 白名单，状态为已登录且无风险暂停，终态报告为任务 `475269edfec04573b90b544d8a978a66`、状态 `partial`、候选 `540`、导航 `21/309/10/340`；全新 Codex JSONL 包含状态、报告、候选与详情的真实 MCP 调用事件，最多允许 10 条退出码为 0 且只读取唯一最终缓存 `SKILL.md` 的 `Get-Content`/`Select-Object` 命令，不允许读取其他文件、登录、启动研究、平台写操作或其他 shell 副作用；图片请求仅一次 `img.alicdn.com` HTTPS GET，成功时得到受限且清除元数据的 JPEG；所有只读审计前后研究任务、导航、预算、候选、扫描、详情、图片数据库行和图片目录不变，平台 gate 除只读 canary 占用产生的 `updated_at` 外语义不变，进程退出后 WAL 收敛且 doctor 通过。若 CDN 返回含重定向头的 403/429，也必须优先新增持久风险暂停并停止后续外呼，不能把该情形记为图片在线成功。 |
| 重试次数 | 10/10 |
| 完成时间 | 2026-07-15 11:24:31 +08:00 |
| 第 10 次后续 | 最终自动 Gate 为 `1186 passed in 277.51s`，Ruff、56 文件格式、Pyright 0 错误、wheel/sdist、官方插件和 Skill 校验全绿；最终安装版为唯一缓存 `0.1.0+codex.20260715022251`。首次实机更新曾安装中间版本 `0.1.0+codex.20260715020240`；随后独立审查发现通用 `candidate_snapshot_changed` 规则会错误要求终态重扫，与分阶段恢复语义冲突，已拆分为 provisional 回轮询、`awaiting_shortlist` 最多重扫一次、终态重读进度后最多重试详情一次，并明确禁止终态重扫。最终定向 MCP/契约/E2E 回归为 `99 passed`，两路独立只读复查均未发现 P1/P2。 |
| 最终安装版 Gate | 重启后先精确停止 3 棵由 Codex App 拉起的 companion 进程树，租约自然过期后 `wal_checkpoint(TRUNCATE)=(0,0,0)` 且 doctor 通过。安装版 stdio 审计从唯一最终缓存完成 `initialize`，精确发布 12 个白名单工具并只读取得 `logged_in`、`risk_paused=false`、任务 `475269edfec04573b90b544d8a978a66`、`partial`、540 项和导航 `21/309/10/340`。全新隔离 `codex exec --ephemeral --json` 最终仅执行 4 条退出码为 0 的 `Get-Content`/`Select-Object` Skill 读取命令，MCP 顺序精确为 `status -> report -> candidates -> details -> report`；候选 `1061145931971` 由单项 `score_desc` 页动态满足 `relevant`、详情已选择/成功及非空评分/排名，候选页、详情请求和响应 revision 均为 `1041`，缺失集合为空。JSONL 共 24 个事件，SHA-256 `36dc01843453a97d4c4790579f9bfe79044c54a4058ea682c3b30d4437cb7576`；前后导航及任务、预算、风险、候选、详情、图片目录摘要完全不变。两次前置诊断分别因 `code_mode` 改用 Node REPL并在上游断流后重复候选调用、以及最终消息擅增商品字段而被严格拒绝，均未改变数据库或平台导航；最终通过时禁用无关 MCP/code_mode，并以一次性 JSON Schema 限制最终输出。 |
| 图片 canary | 仅对目标终态任务的历史缓存 `image_id=600` 执行一次显式确认的 `img.alicdn.com` HTTPS GET，无 Cookie、无代理、禁重定向且未重试。响应 89,052 字节，生产净化后得到 1080x1440、210,516 字节的单帧 RGB JPEG，最长边不超过 1600，元数据已清除，SHA-256 `c85fec64db4797edd299dd41f8051c1734a9fe650182d3e13f296689df9b1b02`；未出现 403/429，任务、预算、风险、图片行和图片目录摘要不变。该结果只证明这一固定 CDN 响应链路，不外推为通用安全区间。 |
| 最终收尾 | `doctor.ps1` 通过；SQLite schema v10、`quick_check=ok`、外键错误 0、WAL 0；活动平台操作、未收敛 attempt、companion/`codex exec` 进程均为 0；风险与登录闸门未暂停。生命周期目录为空，无 journal/stage/backup/failed 残留；缓存版本唯一。源码与安装版 `service.py`、`enrichment.py` 哈希一致，源码/个人插件/缓存 Skill 哈希一致；个人插件与缓存 manifest 完全一致，仓库 manifest 只因安装 cachebuster 版本字段不同。Git 未跟踪项仅为本 Action 的审计脚本和测试，敏感运行态文件跟踪数与疑似真实凭据特征命中数均为 0。 |
| 备注 | 本 Action 是 Action 4.14 后的证据补全，不重写其十次 Gate。重启后的当前旧任务仍引用已删除的旧 Skill 缓存且直接工具 transport 已关闭，不能作为最终安装版新任务证据；这正是全新 Codex 任务验收要排除的情形。第 1 次定向验证为 9 passed/1 failed：MockTransport fixture 把已消费的 `content` 响应交给生产流式读取器而触发 `StreamConsumed`，没有联网或触碰生产数据库；已改为一次性 `AsyncByteStream` 后重试。第 2 次 pytest 为 10 passed，Ruff 随后发现 1 处可合并上下文和 2 处多余 `.keys()`，已按等价样式修正。第 3 次测试与 Ruff 规则检查通过，格式检查要求重排审计脚本，交由项目固定 formatter 处理。第 4 次测试、Ruff 与格式通过，严格 Pyright 报告 9 个嵌套映射、临时流、生成器和测试可见性类型问题，已显式收窄而不改变行为。第 5 次实机审计在启动 MCP 前失败：`sqlite3.Row` 迭代值被误当列名而触发 `IndexError`，无平台调用或持久变化；已改为索引配对列名、补真实 Row 回归，并脱敏未知 CLI 异常。第 6 次仍在启动 MCP 前由前置检查误报单飞槽占用；根因是另一处 Row 值迭代，已改为固定活动列白名单并补回归，数据库和平台均未变化。第 7 次新 Codex 验收提示同时要求显式读取 Skill 且禁止终端，模型因此产生非 MCP 事件并被机器拒绝；临时任务退出后导航仍为 `21/309/10/340`，已拆分为“唯一最终 Skill 缓存哈希”证据与不显式读文件的纯 MCP 新任务证据。第 8 次去除 Skill 读取要求后仍产生 5 个命令执行（10 条 started/completed 事件），未形成可接受的直接插件调用证据；项目外最小探针随后证明最终 Skill 被精确读取且 `xianyu_get_status` 形成真实 `mcp_tool_call`，stderr 无协议或凭据异常。第 9 次完整流程把 3 条同一 Skill 的分段读取误判为额外命令；非 Gate 旁路诊断现已证明 6 条命令全部仅以 `Get-Content`/`Select-Object` 读取唯一最终缓存 Skill，随后严格完成状态、报告、候选、详情、报告 5 个 MCP 调用，前后导航保持 `21/309/10/340`。正式第 10 次前的代码审查另发现带 `Location` 的 403/429 会被重定向分支先吞掉、目标任务快照覆盖不全、MCP 文本正文未与结构化对象核对及 stderr JSON 凭据键漏检，已纳入本 Action 修复与回归。重启后确认未检查 WAL 来自当前 companion，安全停止精确进程树并执行 `wal_checkpoint(TRUNCATE)=(0,0,0)` 后 doctor 全绿；安装版 stdio 审计再次通过且导航保持 `21/309/10/340`。独立正式事件审查确认详情调用因混入详情失败、详情成功但无当前排名的候选而整批触发 `candidate_summary_unavailable`，且 final 请求遗漏 `snapshot_revision`；现改为两种作用域统一强制快照绑定、逐项 missing 降级和 Skill 资格过滤，定向 MCP/契约/E2E 回归为 `99 passed`。 |

### Action 4.16: 恢复终态短名单的在售与图片正向证据闭环 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 4.15 |
| 描述 | 修复完成性审计确认的正向证据缺口：详情网络响应仅在 `upstream_shape` 下把固定提交参考实现已经使用的 `itemStatus=0/1` 解释为在售/不可用，同时保留 `itemStatusStr` 等显式文字且对冲突证据降级为未知；DOM 降级只在已绑定目标商品的主详情区域读取精确状态文字或未禁用的明确购买 CTA，不因页面可打开、链接存在或通用按钮推断在售。详情快照仅保存规范状态及脱敏来源形态/冲突原因，不保存原始响应。图片策略拒绝改为稳定的非敏感原因码，仍保持 HTTPS、精确域名、无重定向、MIME、5 MiB、1600 像素和元数据清除边界。为已经终态且使用旧解析/HTTP 图片记录的持久短名单，在现有 `xianyu_enrich_candidates` 上增加向后兼容的可选 `retry_failed=false` 与 `confirm_retry=false`；只有两者均为真、任务为 `completed/partial`、风险与登录闸门正常、提交集合与原持久短名单完全一致、失败属于当前修复白名单且同一内部 repair key 从未执行时，才允许一次性重开 `enriching`。旧在售记录还必须同时具有 `network_response` 来源的 attempt 与 snapshot，二者都为 `unknown` 且含 `availability_status_invalid`，attempt #1 成功、无错误码并绑定已完成的平台详情导航；旧脱敏快照未保存原始 `itemStatus`，因此该资格不证明具体上游字段形态。修复只重置这些旧 parse-invalid 在售记录与可安全规范化的旧图片失败，保留卖家成功证据、搜索/详情/扫描证明、请求指纹和候选集合；不重试明确 `unavailable`、风险失败、任意 URL 或新候选。全部平台调用继续走原预算、租约和首次风险即暂停路径，修复完成后恢复原 `partial/completed` 覆盖结论并生成新分析 revision。最终报告在单一 SQLite 快照内读取；跨 companion 的 revision 变化返回可重试 `report_snapshot_changed`，不得拼接不同 revision。 |
| 涉及文件 | `PLAN.md`、`contracts/openapi.yaml`、`generated/tool_manifest.json`、`README.md`、`docs/SAFETY.md`、`plugin/xianyu-shopping-assistant/skills/xianyu-buying-assistant/SKILL.md`、`scripts/audit_installed_plugin.py`、`src/xianyu_shopping_assistant/{analysis,details,effective_values,enrichment,export,models,platform,repository,service,storage}.py`、`tests/unit/{test_analysis,test_audit_installed_plugin,test_details,test_enrichment,test_export,test_repository,test_storage_migrations}.py`、`tests/integration/{test_mcp_server,test_platform_runtime,test_worker}.py`、`tests/contract/{test_openapi_contract,test_registry,test_skill_workflow}.py`、`tests/e2e/test_research_workflow.py`；在线运行产物禁止提交 |
| 验证命令 | 自动: `$env:PYTHONUTF8='1'; .runtime\python.exe scripts\generate_tool_manifest.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m pytest -q tests\unit\test_analysis.py tests\unit\test_audit_installed_plugin.py tests\unit\test_details.py tests\unit\test_enrichment.py tests\unit\test_export.py tests\unit\test_repository.py tests\unit\test_storage_migrations.py tests\integration\test_platform_runtime.py tests\integration\test_worker.py tests\integration\test_mcp_server.py tests\contract\test_openapi_contract.py tests\contract\test_registry.py tests\contract\test_skill_workflow.py tests\e2e\test_research_workflow.py --basetemp .test-tmp\action-4.16 -p no:cacheprovider; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m ruff check .; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m ruff format --check .; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m pyright; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m build --no-isolation; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe C:\Users\YRMDLG\.codex\skills\.system\plugin-creator\scripts\validate_plugin.py plugin\xianyu-shopping-assistant; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe C:\Users\YRMDLG\.codex\skills\.system\skill-creator\scripts\quick_validate.py plugin\xianyu-shopping-assistant\skills\xianyu-buying-assistant`；实机: 收敛旧 companion 后运行 `update.ps1`；先在迁移至 v11 的生产数据库临时副本上精确预检 8 个在售目标、18 张图片（4 个候选），并确认另外 2 个明确 `unavailable` 候选零重试；再从全新 Codex 任务或严格 stdio 客户端对任务 `475269edfec04573b90b544d8a978a66` 仅提交一次原短名单修复，等待上述目标全部终结，通过安装版 MCP 读取进度、报告、详情与净化图片并运行自然语言推荐 Gate；最后运行 `doctor.ps1`、SQLite quick-check、WAL、导航差值、风险事件、图片目录和敏感日志审计。 |
| 验证预期 | 固定上游真实形态 `itemStatus=0/1`、显式文字、DOM 精确状态/CTA、冲突及未知路径均有回归；不能由页面存在推断在售。默认或未双确认的终态重试零写入零外呼；未知任务、集合漂移、第二次相同 repair key、风险暂停、登录失效、明确不可用或非白名单失败全部拒绝。合法修复保持 12 个工具名不变、旧调用参数继续有效，只重跑原短名单中允许的失败步骤；风险后所有待处理外呼归零。最终报告必须来自单一 SQLite 快照，跨 companion revision 变化时返回可重试 `report_snapshot_changed`。至少一条离线正向 E2E 必须经过 `ResearchEnricher -> ImageStore -> SQLite cached -> xianyu_get_candidate_images` 并得到 `available` 候选；实机若无 403/429/挑战，则至少一张原短名单图片进入 `cached` 且安装版 MCP 返回附件，并按最新明确在售、有效芝麻信用、价格/成色/瑕疵/赠品证据输出 0–3 个建议。若真实刷新仍全部未知或平台触发风险，只能保留条件候选或安全暂停并把在线兼容性标为未通过，不能伪造正式推荐。 |
| 重试次数 | 10/10 |
| 第 1 次验证 | v6 定向回归为 `72 passed, 1 failed`；失败仅因测试夹具 SQL patch 命中同文件更早的同形语句，目标语句仍有 3 个占位符却传入 4 个值，未启动平台访问、未修改生产数据库。已还原误命中并对目标夹具精确加入 `analysis_version`。 |
| 第 2 次验证 | effective 值接入后的核心回归为 `186 passed, 2 failed`；一处 SQL 作用域测试仍匹配旧 `COALESCE(d.title, ...)` 文本，一处 MCP 详情测试尚未接纳新增的初始标题/价格审计字段。两条产品查询均已成功执行，未启动平台访问、未修改生产数据库；已更新契约断言并增加报告/详情摘要生效值一致性检查。 |
| 第 3 次验证 | effective 值矩阵定向回归为 `64 passed, 3 failed`；两处测试夹具使用了数据库约束不允许的刷新 attempt 状态 `failed`，一处 CSV 仍断言旧导出 schema v4 文件名。均为测试数据或旧断言问题，未启动平台访问、未修改生产数据库。 |
| 第 4 次验证 | 刷新标题派生重算新增场景为 `3 passed, 2 failed`；两项产品行为均已正确淘汰候选，失败仅因测试预期写成旧的原因码，实际稳定原因码分别为 `detail_user_exclude_term` 与 `explicit_defect`。未启动平台访问、未修改生产数据库。 |
| 第 5 次验证 | 分析与仓库整文件回归为 `128 passed, 1 failed`；新增 effective CTE 被普通详情信号重算无条件引用，使一个只建立最小旧表的空文本兼容测试缺少刷新表。终态刷新行为测试均已通过；修复为仅在成功刷新重算分支引入刷新表依赖，未启动平台访问、未修改生产数据库。 |
| 第 6 次验证 | MCP、契约与安装审计定向回归为 `32 passed, 1 failed`；合成终态任务未建立正式候选扫描证明，却请求了 `projection=scan`，服务按契约返回 `candidate_page_invalid`。改用不要求扫描会话的 `summary` 投影验证同一生效值，未启动平台访问、未修改生产数据库。 |
| 第 7 次验证 | 修正投影后的定向回归仍为 `32 passed, 1 failed`；候选页已正确返回刷新后 3000 元且评分/排名为空，但合成刷新标题未包含任务目标词，被新增终态相关性重算正确移出相关市场样本，故报告最高价为 null。改为仍匹配目标词的涨价标题后重试，未启动平台访问、未修改生产数据库。 |
| 第 8 次验证 | 单项 MCP 重试为 `1 failed`；只读检查临时数据库确认合成夹具没有持久列表快照，终态重放按契约保守归为 `uncertain`，而市场价格统计只采 `relevant`，故最高价为 null。相关市场包含刷新价已由多候选单测覆盖；MCP 用例收窄为验证刷新值可见、评分/排名为空且报告不推荐。未启动平台访问、未修改生产数据库。 |
| 第 9 次验证 | 完整 Action pytest 为 `771 passed, 2 failed`；全部产品测试已通过，两处失败均为 Skill 契约断言未同步：在售证据字段全集漏列新增的初始标题/价格，终态快照恢复文案缺少测试要求的显式“新 revision / 最多重试详情一次”。构建及后续校验因 pytest 失败未执行；未启动平台访问、未修改生产数据库。 |
| 第 10 次验证 | 完整 Action 自动 Gate 通过：`773 passed`（102.25 秒），Ruff 全部规则通过，57 个文件格式检查通过，Pyright 为 `0 errors, 0 warnings, 0 informations`，sdist/wheel 构建成功，官方插件与 Skill 校验均通过。该自动 Gate 未启动平台访问、未修改生产数据库；Action 继续等待安装版更新、生产库临时副本预检及一次性实机修复验收。 |
| 实机预检 | 精确停止重启后 3 棵旧 companion 共 6 个、且仅限完整 `-m xianyu_shopping_assistant.mcp_server` 命令行匹配的 Python 进程；事务化 `update.ps1` 成功安装唯一版本 `0.1.0+codex.20260715081936`。生产库源文件 SHA-256 在 SQLite `backup` 前后保持 `4d07ee5b2fb783b412a86589aeb9250e2c65b6e1eb5844044aa9956aa36392a8`；临时副本由 schema v10 幂等迁移至 v11。前两次临时审计分别因误用不存在的 `request_fingerprint` 列、以及把 6 个原图片候选误写成 4 个并把 `position > 5` 错按全库计数而在 repair 前停止；修正为真实 `normalized_request_hash`、原 6 个图片候选和短名单作用域后通过：本地分析 `revision 1041 -> 1042`、一次性重开 `1042 -> 1043`，精确产生 8 个在售目标与 18 张图片/4 个候选；`1064498222733`、`1065775145946` 两个明确 `unavailable` 候选及其 8 张旧拒绝图片零重试，7 张位置大于 5 的图片保持 `metadata_only`，导航仍为 `21/309/10`，请求指纹、卖家证据和候选扫描集合不变。所有失败和成功预检都只操作忽略提交的临时副本，没有平台访问或生产业务写入。 |
| 在线修复 | 从唯一安装缓存启动严格 stdio MCP；状态为已登录、无风险暂停，先纯本地把生产终态分析升级为 v6/revision 1042，再且仅调用一次双确认 `xianyu_enrich_candidates`，repair 在 revision 1043 重开并于 revision 1084 恢复原 `partial` 覆盖结论。8 个目标均以 attempt #2 成功刷新为 `available`；18 张目标图片中 13 张经 HTTPS、无重定向、5 MiB、1600 像素和去元数据策略进入 `cached`，5 张以稳定原因 `image_status_rejected` 拒绝。导航只增加 8 次详情调用，从 `21/309/10` 变为 `21/317/10`；搜索与卖家导航无增量，风险事件增量 0，两个明确不可用候选仍只有原 attempt #1。repair ledger 为 `completed`，未收敛预算、详情、卖家、刷新 attempt 及活动平台槽均为 0。 |
| 安装版读取 | 最终安装版 MCP 只读审计返回 12 个白名单工具、`logged_in`、540/540 完整候选和精确导航总数 348，调用前后数据库快照不变。`xianyu_get_candidate_images` 对 4 个目标候选返回 13 个真实 `ImageContent` JPEG 附件；全部 base64 可解码、RGB 单帧、最长边不超过 1600、EXIF/ICC/XMP/comment 为空，并与 SQLite 大小、尺寸和 SHA-256 一致。视觉复核确认 `1058648278886` 的后盖和四边覆盖最完整且未见明显磕碰；`1051227122781` 的正反面未见明显损伤但缺少裸机四边近照；`982129606556` 展示开机及键盘/充电器等套装，但保护壳遮挡了裸机边框和后盖。图片只支持当前分辨率下的有限观察，不能替代收货验机。 |
| 推荐 Gate | 按用户 2000–2500 元、近乎全新、无磕碰、信用不能过低、配件加分的要求，最终形成 3 个有条件建议且不把卖家文案当事实：首选 `1051227122781`（2288 元、已刷新在售、信用优秀、账号 2035 天/6 件在售、3 张净化图、无明确瑕疵；需补裸机四边和屏幕白底图，24 小时回复率低于 50%）；次选 `982129606556`（2249 元、信用极好、5 张净化图，文案及画面支持键盘/充电器等套装；182 件在售且保护壳遮挡机身，必须确认配件确实包含并补裸机近照）；第三 `1058648278886`（2199 元、5 张四边/后盖图、未见明显磕碰；仅信用良好、108 件在售且单机无配件，按商家型卖家提高验机和售后核实标准）。`1037849043367` 作为偏个人卖家备选（2385 元、信用极好、3 件在售、声称送保护套），但没有本轮缓存图片，补图前不进入前三正式购买顺序。 |
| 最终收尾 | `doctor.ps1` 通过；SQLite schema v11、`quick_check=ok`、外键错误 0、`wal_checkpoint(TRUNCATE)=(0,0,0)`，最终无 WAL/SHM、无 companion 进程和生命周期残留。仓库 82 个跟踪文件中运行态/敏感文件 0，高熵凭据命中 0；运行日志仅有 0 字节安装审计日志，疑似 Cookie/Token/Authorization 赋值命中 0。生产数据、图片、登录态和所有临时审计产物均保持在 Git 忽略范围。 |
| 完成时间 | 2026-07-15 17:03:51 +08:00 |
| 审计基线 | 旧任务 10/10 在售刷新导航成功，但为 8 `unknown`（均含 `availability_status_invalid`）和 2 `unavailable`；26 张图均为旧 HTTP `img.alicdn.com` 地址并以通用 `image_policy_rejected` 拒绝；卖家 10/10 成功且 7 项信用无冲突。该 Action 只修复证据闭环，不把旧任务的 `parse_error/fetch_error` 部分覆盖改写为自然结束，也不提高平台速率。 |

### Action 4.17: 验证全新 Codex 任务的隐式触发与零导航缓存重放 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 4.16 |
| 描述 | 从两个彼此独立的 `codex exec --ephemeral` 任务原样提交自然语言购买复核请求；提示不点名 Skill、插件、MCP 或工具 ID，只允许读取任务 `475269edfec04573b90b544d8a978a66` 的终态缓存。机器核对唯一安装缓存 Skill 的只读加载、真实插件 MCP 事件、固定任务/revision、输出 Schema、禁止工具集合，以及 T0/T1/T2 的任务、候选、预算、风险、图片目录和导航摘要完全相等。该 Gate 不搜索、不打开详情页或卖家页、不刷新在售、不读取图片、不新建、补证据、导出、取消或修复任务。 |
| 涉及文件 | `PLAN.md`；临时输出 Schema 位于已忽略的 `.test-tmp`，验证后删除且不提交 |
| 验证命令 | 自动: `$env:PYTHONUTF8='1'; .runtime\python.exe -m pytest -q tests\unit\test_audit_installed_plugin.py tests\contract\test_skill_workflow.py tests\integration\test_mcp_server.py --basetemp .test-tmp\action-4.17 -p no:cacheprovider; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m ruff check scripts\audit_installed_plugin.py tests\unit\test_audit_installed_plugin.py tests\contract\test_skill_workflow.py tests\integration\test_mcp_server.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; git diff --check`；实机: 动态取得 T0 摘要；串行运行两个全新只读 Codex 任务并在其后取得 T1/T2；核对不同 `thread_id`、只读 Skill 命令、允许 MCP 工具、终态 revision 与 Schema；精确收敛闲鱼 companion，执行干净 checkpoint 后运行 `doctor.ps1`、SQLite `quick_check`/外键/WAL/未结操作、唯一安装缓存、源码/安装哈希、敏感日志和 Git 清洁审计。 |
| 验证预期 | 两个正式任务退出码均为 0、各自只有一个且互不相同的 `thread_id`；至少一次终端只读打开唯一缓存 `SKILL.md`，不得读取数据库、源码或商品文件；MCP server 只能为 `xianyu-shopping-assistant`，工具只能为状态、进度、报告和缓存详情，所有 started/completed 成对且无工具错误。最终均返回同一 `job_id`、`partial`、snapshot revision `1084`、0–3 个实际详情候选及导航 `21/317/10/348`。T0/T1/T2 的完整业务摘要逐字段相等，证明两次新增平台导航均为 0；最终 doctor、数据库、安装、敏感扫描及 Git 工作区全部通过。 |
| 重试次数 | 4/10 |
| 第 1 次验证 | 首个宽泛自然语言探针要求重新比较全部 540 个已扫描候选，在当前 `gpt-5.6-sol`/`ultra` 配置下超过 15 分钟外层上限，未产出可审计 JSON；进程终止前导航仍为 `21/317/10`、活动平台槽为空、无非终态任务，T0/T1 业务摘要完全相等。该次只证明零副作用，不计入口通过；正式 Gate 改为读取已由 540/540 完整扫描绑定的持久短名单，并用固定 JSON Schema 与 `medium` 推理限制输出。 |
| 第 2 次验证 | 自动回归已经 `111 passed` 且 Ruff、`git diff --check` 通过；最终清洁脚本精确匹配 4 个 MCP Python 后，停止子进程使一个 venv 包装父进程自然退出，后续 `Stop-Process -ErrorAction Stop` 因 PID 已不存在而把正常竞态记为退出码 1。复核确认所有目标 Python 和 `start-mcp.ps1` 均为 0、未匹配或停止其他 Python；幂等清洁改为 PID 已自然退出即成功后重试 doctor。 |
| 第 3 次验证 | 幂等清洁通过并确认 MCP Python/启动脚本均为 0；直接运行只读 `doctor.ps1` 因检测到尚未 checkpoint 的 WAL 而按设计退出 1。未发生业务或平台写入；修正最终顺序为在所有 companion 已归零后先执行 `wal_checkpoint(TRUNCATE)`，再由 doctor 验证无 WAL/SHM。 |
| 第 4 次验证 | 最终验证通过：定向回归 `111 passed`，Ruff 与 `git diff --check` 通过；幂等精确进程收敛通过，`wal_checkpoint(TRUNCATE)=(0,0,0)`、schema v11、`quick_check=ok`、外键错误 0、WAL/SHM 均不存在，`doctor.ps1` 显示风险/登录未暂停、活动操作与全部未结尝试为 0。28 个源码 Python 文件与安装版逐一同哈希；仓库/个人源/唯一缓存的 Skill 和 MCP 配置一致，唯一缓存为 `0.1.0+codex.20260715081936`。83 个跟踪文件中运行态/敏感文件 0，高熵凭据命中 0，运行日志 1 个且 0 字节，生命周期残留 0；临时输出 Schema 已删除。 |
| 正式 Codex Gate | 第一个正式任务退出码 0，耗时 449.5 秒，thread `019f6535-7ba4-7630-a78c-4ffb6f76882f`；第二个原样重放任务退出码 0，耗时 277.3 秒，thread `019f653e-48cd-7c23-95dd-096a77f7406b`。两者均隐式读取唯一缓存版本 `0.1.0+codex.20260715081936` 的 Skill，并只调用状态、进度、终态报告和绑定 revision `1084` 的缓存详情；禁止工具集合为空，输出符合 Schema。两次答案均只把 `partial` 当前账号缓存作为有限覆盖并给出 3 个有条件建议；模型元数据缺失仅产生 CLI fallback 警告，不是插件工具错误，未改变业务状态。 |
| 零导航证明 | T0、T1、T2 的 `job_digest=56642079...`、`target_dataset_digest=acc78a1f...`、`budget_digest=c1bc1485...`、`risk_digest=f44c6d88...`、`risk_event_digest=4de5449d...`、`platform_gate_digest=4355df02...`、`image_files_digest=f967b489...` 逐字段相等；三次导航均为 search/detail/seller/total=`21/317/10/348`，所以两个新任务的平台导航增量分别为 0。 |
| 完成时间 | 2026-07-15 18:29:29 +08:00 |

## Phase 5: GitHub 发布与持续验证 [✅]

> 状态: 已完成
> 说明: 修复公开仓库使用体验，完成独立代码审查和全量发布 Gate，再以公开仓库形式上传 GitHub

### Action 5.1: 完成公开发布审计并形成发布候选 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 4.17 |
| 描述 | 三路独立只读审查覆盖核心 SQLite/采集/风险状态机、MCP/Skill/安装生命周期和 GitHub 发布就绪度；修复所有 P1/P2 及确定的公开使用问题。README 不再写死本机路径，项目元数据声明仓库与文档地址；新增 Windows CI，使用哈希锁依赖执行离线全量测试、Ruff、Pyright、构建和生成契约检查；新增 GitHub 安全报告入口。修复风险页面清理失败时风险证据丢失、取消覆盖持久暂停、状态筛选任务分页漂移及读快照竞态、CI 前序退出码被覆盖、已撤回构建依赖和无 Git 源码包误收运行态目录。发布前扫描当前发布集合与完整 Git 历史中的凭据和运行态文件且只报告命中文件名，不提交数据库、DPAPI 登录态、日志、图片、导出、SBOM 或构建产物。本 Action 只在完整本地 Gate 通过后形成发布候选提交。 |
| 涉及文件 | `PLAN.md`、`README.md`、`pyproject.toml`、`requirements.lock`、`.github/workflows/ci.yml`、`SECURITY.md`、插件 manifest、风险/会话/仓储实现及对应测试 |
| 验证命令 | `$env:PYTHONUTF8='1'; .runtime\python.exe scripts\generate_tool_manifest.py --check; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m pytest -q tests\unit tests\integration tests\contract tests\e2e --basetemp .test-tmp\action-5.1-full -p no:cacheprovider; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m ruff check .; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m ruff format --check .; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m pyright; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m build --no-isolation; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m pip check; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe C:\Users\YRMDLG\.codex\skills\.system\plugin-creator\scripts\validate_plugin.py plugin\xianyu-shopping-assistant; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe C:\Users\YRMDLG\.codex\skills\.system\skill-creator\scripts\quick_validate.py plugin\xianyu-shopping-assistant\skills\xianyu-buying-assistant; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; powershell -NoProfile -ExecutionPolicy Bypass -File install.ps1 -CheckOnly; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; git diff --check`；再生成并验证忽略提交的 CycloneDX 1.6 SBOM，执行当前树/完整 Git 历史敏感扫描、Git 完整性/大文件/运行态检查和 `doctor.ps1`；全部通过后用 `git-commit` 创建发布候选提交。 |
| 验证预期 | 全部独立审查无未修复 P1/P2；全量测试、格式、类型、构建、依赖、插件/Skill、安装只读检查、SBOM、数据库诊断和敏感扫描全部通过。仓库中无凭据或运行态文件；发布候选提交成功且提交后 Git 工作区干净。不声称数学意义上的零缺陷，只声明在既定边界、测试矩阵与实机证据内没有已知阻断缺陷。 |
| 重试次数 | 1/10 |
| 第 1 次验证 | 初始完整 Gate 为 `1256 passed`，Ruff、58 文件格式、Pyright、构建、依赖、插件/Skill 与安装只读检查均通过；独立只读复审随后发现 Windows CI 把 Ruff lint/format 放在同一 PowerShell step，前序失败可能被后序成功退出码覆盖，故本轮不作为发布通过。复审同时指出 `list_jobs` 仓储方法本身未绑定状态摘要、总数和页面行的同一读快照；生产 MCP 虽已有外层快照，仍一并修复仓储边界并补双连接竞态回归。 |
| 最终验证 | CI 拆为两个独立 step；`list_jobs` 在无外部事务时自行使用 deferred 读事务，已有事务时只借用调用方快照。双连接定向回归与 MCP 集成为 `120 passed`，独立复核未发现新增 P1/P2/P3。最终完整 Gate 为 `1257 passed`（455.27 秒），Ruff 全规则、58 文件格式、全项目 Pyright `0 errors, 0 warnings`、sdist/wheel、`pip check`、官方插件/Skill 校验和 `install.ps1 -CheckOnly` 全部通过。 |
| 发布卫生 | 实际发布集合 86 个文件，当前集合和 37 个可达提交的高置信凭据命中、运行态/敏感路径均为 0；`git fsck --full --strict` 无损坏，仅有 1 个不会推送的 dangling blob，可达 Git blob 大于 5 MiB 为 0。CycloneDX 1.6 SBOM 为 81 个组件、82 个依赖节点、17 个根直接依赖，SHA-256 `B99748275EBFA16EF9FA055BD181BBBD9D2CD883515F4F2BB0ED183D069AF3B1`，位于忽略目录。精确收敛插件 companion 后，SQLite `wal_checkpoint(TRUNCATE)=(0,0,0)`、`quick_check=ok`、外键错误 0，doctor 显示风险/登录未暂停且全部未结操作为 0；WAL/SHM 均不存在。 |
| 公开记录 | `PLAN.md`、`PLAN_REVIEW.md` 与上游基线保留本机项目路径、真实验收任务/商品 ID 等开发审计记录；这些不是凭据，但公开后会长期可见。依据用户要求保留计划与审阅历史，本次不重写 Git 历史。 |
| 完成时间 | 2026-07-15 23:55:27 +08:00 |

### Action 5.2: 创建公开 GitHub 仓库并验证远端 CI [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 5.1 |
| 描述 | 创建公开仓库 `YRMDLG/xianyu-shopping-assistant`，添加 `origin` 并推送 `main`；设置中文描述和主题，启用 GitHub 私密漏洞报告以兑现 `SECURITY.md`，核对远端默认分支与提交 SHA，并等待 Windows CI 成功。远端只接收 Git 已跟踪内容，不创建 release 或 tag。 |
| 涉及文件 | `PLAN.md`；GitHub 仓库设置与 `origin` 远端 |
| 验证命令 | `gh repo create YRMDLG/xianyu-shopping-assistant --public --source . --remote origin`；`git push -u origin main`；`gh api --method PUT repos/YRMDLG/xianyu-shopping-assistant/private-vulnerability-reporting`；`gh repo edit` 设置描述和 topics；用 `gh repo view`、`gh api` 与 `git rev-parse HEAD` 核对公开性、默认分支、漏洞报告状态及远端 SHA；保存精确 `HEAD`，用 `gh run list -w ci.yml -b main -c $sha -e push` 取得对应 `databaseId`，再用 `gh run watch $runId --exit-status` 等待该提交的 CI 成功。PLAN 收尾提交推送后按新 `HEAD` 再执行一次同样检查。 |
| 验证预期 | 仓库公开可读、默认分支为 `main`，私密漏洞报告已启用，远端 `main` SHA 等于本地 HEAD，CI 结论为 `success`；记录结果后提交并推送 PLAN 收尾，最终远端 SHA 与本地一致且工作区干净。 |
| 重试次数 | 4/10 |
| 第 1 次验证 | 已创建公开仓库 `YRMDLG/xianyu-shopping-assistant`，设置 `main`、中文描述、`codex/mcp/playwright/python/second-hand/xianyu` topics 并启用私密漏洞报告；首次远端 SHA `a991221fad8f9a2aff3a6ecab0386c21ffa4953a` 与本地一致。对应 CI run `29431207563` 在“检查生成契约”失败：Windows runner 将 `generated/tool_manifest.json` 的 743 个 LF checkout 为 CRLF，而生成器按固定 LF 字节比较；错误输出又因 Python 默认 cp1252 无法打印中文而遮蔽原始诊断。该轮未进入 pytest，按失败保留并修复跨平台换行与 CI UTF-8。 |
| 第 2 次验证 | 提交 `13138f7d71ce31f623e060a80fb6d0e57bf69c1a` 对应 CI run `29432274736` 已证明 UTF-8 与生成契约检查通过；“运行离线测试”随后在 fixture 初始化前失败。根因是干净 checkout 不存在 `.test-tmp`，而 pytest 对嵌套 `--basetemp .test-tmp\ci` 只创建末级目录、不创建父目录，产生 `FileNotFoundError`。改为可直接在仓库根下创建的 `--basetemp .test-tmp` 并增加工作流契约断言。 |
| 第 3 次验证 | 提交 `45b19ed2c29167e2a7d8b9dced47af56079af3b3` 对应 CI run `29433042294` 已证明 UTF-8、生成契约和可创建 pytest 临时目录均通过；完整测试实际运行后为 `32 failed, 1226 passed, 1 warning`。失败分为四类：生命周期隔离 PowerShell 环境未自动加载 `Get-FileHash`；官方 cachebuster 合约测试错误依赖 CI 用户目录中的 `plugin-creator`；真实 MCP stdio 子进程提前关闭；大目录维护心跳测试未删除过期孤儿图。`Event loop is closed` 警告伴随前序失败后的 worker 清理，须在定向修复后确认是否独立存在。 |
| 第 3 次修复 | 产品生命周期脚本已用带 `finally` 释放的 .NET 流式 SHA-256 完全替代 `Get-FileHash`，并以清空模块路径、卸载 Utility 和禁用自动加载的 Windows PowerShell 5.1 子进程验证；维护失败确认是 `sleep(0)` 未给 `to_thread` 足够调度时间，改为真实截止时间且在 `finally` 无条件关闭 runtime，伴随 warning 随之消失；MCP 测试通过 `.pth` 构造可复现的已安装子 venv，显式执行 `pywin32_bootstrap` 并强制验证 `pywintypes`、`win32api`、`win32job` 及项目 MCP，失败 stderr 由现有日志策略脱敏并截断；官方 cachebuster 黑盒测试仅在本机 Codex 集成环境执行，干净 CI 缺 helper 时显式 skip，仓库静态调用、单 suffix 和回滚契约始终执行。定向回归分别为生命周期 `81 passed`、MCP/插件 `103 passed`、维护 `16 passed`；独立 combined diff 审查发现的 PyWin32 假阳性修复后无剩余 P1/P2/P3。最终完整本地 Gate 连续两次均为 `1259 passed`，Ruff、58 文件格式、全项目 Pyright、sdist/wheel、`pip check`、官方插件/Skill 校验及 `install.ps1 -CheckOnly` 全部通过；87 个发布文件中运行态/敏感路径和高置信凭据命中均为 0，doctor 显示无风险暂停或未收敛操作。 |
| 第 4 次验证 | 修复提交 `260f9e0ecc455dd1d1d9ea019f159a5d5b9897ae` 对应 CI run `29438860553` 成功，Windows Python 3.12.10 job 的契约、离线测试、Ruff、格式、Pyright、sdist/wheel 和 `pip check` 全部通过；远端测试为 `1258 passed, 1 skipped`，唯一 skip 是干净 runner 按设计缺少用户级官方 `plugin-creator` helper 的黑盒集成，仓库内相关静态与回滚契约已执行。普通 Git Smart HTTP 写入因网络连续 reset 未到达远端，改用已认证 `gh api` 逐个上传并核对 10 个 blob、树及 commit SHA，最终以 `force=false` 从父提交 `45b19ed2c29167e2a7d8b9dced47af56079af3b3` 快进 `main`；GitHub 返回的 commit SHA、远端 `main`、本地 `HEAD` 与 `origin/main` 四者完全一致。仓库保持 public、默认分支 `main`、中文描述和既定 topics，私密漏洞报告为 enabled。 |
| 完成时间 | 2026-07-16 02:07:01 +08:00 |
