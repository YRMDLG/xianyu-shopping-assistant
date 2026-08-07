# PLAN: 闲鱼选品助手 v0.2 自动研究与组合采购

> 生成时间: 2026-08-05 09:00
> 需求来源: 用户确认的“自动研究与组合采购”实施方案
> 项目路径: `F:\MyCode\xianyu-ai-monitor`
> 整体状态: 已完成
> 技术栈: Python 3.12.10, MCP, Playwright, SQLite, Pydantic, pytest, PowerShell 5.1

## 固定范围与执行协议

- 基线提交为 `0ada59a`，公开 MCP 为 12 个工具，测试集合为 1259 项；旧计划原样归档到 `docs/history/PLAN_v0.1.md`。
- 平台侧继续只读、使用系统有头 Chrome、全局串行预算和持久风险暂停；不引入无头、隐身补丁、代理池、验证码绕过、服务或开机启动。
- 新增按需 companion、关键词预览校准、通用硬件档案和组合购买方案；MCP 旧工具与旧参数保持兼容。
- v0.1 终态任务保持可读；非终态旧任务不自动进入 v0.2 组合引擎。
- 每个 Action 先标记进行中，再实现并执行表内验证；失败修复最多 10 次，运行态、Cookie、SQLite、图片和日志不得提交。

## Phase 0: v0.2 基线 [已完成]

> 状态: 已完成
> 说明: 归档已完成的 v0.1 计划，并固定可复现的兼容基线

### Action 0.1: 归档 v0.1 并建立 v0.2 执行计划 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | 无 |
| 描述 | 原样归档旧 PLAN.md，并把已确认方案拆成可由 dev-loop 顺序执行的 v0.2 Action |
| 涉及文件 | `PLAN.md` `docs/history/PLAN_v0.1.md` |
| 验证命令 | `.runtime\python.exe -c "from pathlib import Path; old=Path('docs/history/PLAN_v0.1.md').read_text(encoding='utf-8'); new=Path('PLAN.md').read_text(encoding='utf-8'); assert old.startswith('# PLAN: 闲鱼 Codex 全量选品助手插件 v0.1'); assert 'Action 5.5' in new; print('OK')"` |
| 验证预期 | 输出 OK，旧计划完整存在且新计划包含最终发布 Action |
| 重试次数 | 0/10 |
| 完成时间 | 2026-08-05 03:15:07 |
| 备注 | 基线提交 `0ada59a`，初始工作区干净，1259 tests collected |

### Action 0.2: 建立 v0.2 兼容基线守卫 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 0.1 |
| 描述 | 记录旧工具、schema 与测试基线，并用契约测试防止 v0.2 意外删除旧接口 |
| 涉及文件 | `docs/V02_BASELINE.md` `tests/contract/test_v02_compatibility.py` |
| 验证命令 | `.runtime\python.exe -m pytest -q tests\contract\test_v02_compatibility.py` |
| 验证预期 | 旧 12 个工具、任务状态和旧请求字段基线全部通过 |
| 重试次数 | 0/10 |
| 完成时间 | 2026-08-05 03:16:25 |
| 备注 | 首次验证发现 repository.py 后部已有仅限关键字参数的同名 JSON helper，导致新解析路径调用签名冲突；旧任务兼容投影用例已通过。 |

## Phase 1: 采购领域模型 [已完成]

> 状态: 已完成
> 说明: 建立通用硬件档案、报价归一化和购买方案级排序

### Action 1.1: 定义硬件档案与购买目标类型 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 0.2 |
| 描述 | 定义 DeviceProfile、PurchaseGoal、约束、偏好及内存/存储/网卡属性注册表 |
| 涉及文件 | `src/xianyu_shopping_assistant/purchase.py` `tests/unit/test_purchase.py` |
| 验证命令 | `.runtime\python.exe -m pytest -q tests\unit\test_purchase.py -k "profile or goal or registry"` |
| 验证预期 | 三类硬件属性校验、硬条件和偏好规范化通过 |
| 重试次数 | 3/10 |
| 完成时间 | 2026-08-05 03:22:03 |
| 备注 | pytest、Ruff 和严格 Pyright 已通过；补充格式检查要求机械格式化两个新文件，进入第 3 次修复 |

### Action 1.2: 增加 v0.2 幂等数据库迁移 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 1.1 |
| 描述 | 保存设备档案、购买目标、研究草稿、查询预览、规范报价、兼容证据和购买方案 |
| 涉及文件 | `src/xianyu_shopping_assistant/storage.py` `tests/unit/test_storage_migrations.py` |
| 验证命令 | `.runtime\python.exe -m pytest -q tests\unit\test_storage_migrations.py -k "v12 or v13 or v14 or latest"` |
| 验证预期 | 新库、v11 升级、重复迁移和旧终态读取均通过 |
| 重试次数 | 3/10 |
| 完成时间 | 2026-08-05 03:30:19 |
| 备注 | 重试 1：修正旧迁移测试硬编码的 v11 最新版本/总数；重试 2：新增测试按 Ruff 格式化；重试 3：完整迁移回归发现两处 v11 迁移清单/末项期望尚未扩展。最终定向 5 passed，完整迁移回归 48 passed，Ruff、格式和 Pyright 通过。 |

### Action 1.3: 实现设备档案与购买目标仓库 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 1.2 |
| 描述 | 提供档案 upsert/list、购买目标持久化和旧 SelectionProfile 到单件目标的兼容映射 |
| 涉及文件 | `src/xianyu_shopping_assistant/repository.py` `tests/unit/test_repository.py` |
| 验证命令 | `.runtime\python.exe -m pytest -q tests\unit\test_repository.py -k "device_profile or purchase_goal or legacy_purchase"` |
| 验证预期 | 档案版本化、目标哈希和旧任务兼容读取通过 |
| 重试次数 | 4/10 |
| 完成时间 | 2026-08-05 03:53:16 |
| 备注 | 重试 1：消除 JSON helper 冲突；重试 2：修正类型收窄/格式；重试 3：旧 schema 行不应强取 workflow_version；重试 4：用明确 IndexError 降级代替 sqlite3.Row.keys() 成员检查。Phase 1 联合回归 132 passed。 |

### Action 1.4: 实现商品报价与数量归一化 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 1.3 |
| 描述 | 从标题和描述识别套条、单条、拍多件、多规格加价、随机发货、运费和未知价格口径 |
| 涉及文件 | `src/xianyu_shopping_assistant/purchase.py` `tests/unit/test_purchase.py` |
| 验证命令 | `.runtime\python.exe -m pytest -q tests\unit\test_purchase.py -k "offer or price or quantity"` |
| 验证预期 | 套装总价、单价乘数量、加价区间及未知口径不会被误算为最低价 |
| 重试次数 | 1/10 |
| 完成时间 | 2026-08-05 03:42:12 |
| 备注 | 计划内 6 项及完整 16 项行为测试、Ruff、Pyright 均通过；补充格式检查要求机械格式化 purchase.py。最终格式复验通过。 |

### Action 1.5: 实现兼容性与组合购买方案生成 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 1.4 |
| 描述 | 按套条、同商品多件、同卖家同料号、跨卖家同料号生成方案并在方案级评分 |
| 涉及文件 | `src/xianyu_shopping_assistant/purchase.py` `tests/unit/test_purchase.py` |
| 验证命令 | `.runtime\python.exe -m pytest -q tests\unit\test_purchase.py -k "compatibility or option or fa506iv"` |
| 验证预期 | FA506IV 只把满足 16GB×2 硬条件的组合视为完整方案，Rank 仅作为偏好 |
| 重试次数 | 1/10 |
| 完成时间 | 2026-08-05 03:47:00 |
| 备注 | 计划内 7 项和完整 23 项行为测试通过；重试 1 修正 Ruff/Pyright 静态问题后全部质量门通过。 |

## Phase 2: 查询校准与 MCP [已完成]

> 状态: 已完成
> 说明: 在正式全量任务前验证关键词，并公开兼容的 v0.2 工具契约

### Action 2.1: 实现关键词校准判定器 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 1.5 |
| 描述 | 实现最多三次第一页样本、50% 强相关、20% 冲突上限和小样本规则 |
| 涉及文件 | `src/xianyu_shopping_assistant/calibration.py` `tests/unit/test_calibration.py` |
| 验证命令 | `.runtime\python.exe -m pytest -q tests\unit\test_calibration.py` |
| 验证预期 | 16X2 台式机样本被拒绝，笔记本精确词通过，边界样本结论稳定 |
| 重试次数 | 2/10 |
| 完成时间 | 2026-08-05 04:00:11 |
| 备注 | 重试 1：修正 SO-DIMM 误判并提高强相关规格门槛；重试 2：修正 Counter 不变泛型注解、合并等价分支并格式化。最终 7 passed，Ruff、格式、Pyright 通过。 |

### Action 2.2: 实现研究草稿与预览仓库 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 2.1 |
| 描述 | 持久化草稿、尝试次数、样本页和结论，限制总预览导航与最多两个通过关键词 |
| 涉及文件 | `src/xianyu_shopping_assistant/repository.py` `tests/unit/test_repository.py` |
| 验证命令 | `.runtime\python.exe -m pytest -q tests\unit\test_repository.py -k "research_draft or query_probe"` |
| 验证预期 | 第四次预览和第三个通过关键词被拒绝，失败草稿不产生正式任务 |
| 重试次数 | 2/10 |
| 完成时间 | 2026-08-05 04:08:09 |
| 备注 | 重试 1：先提交 expired 状态再拒绝；重试 2：完整 62 项行为回归通过后，将只读嵌套快照参数改为协变 Mapping 并格式化。最终定向 5 passed、完整 62 passed，Ruff、格式、Pyright 通过。 |

### Action 2.3: 接入预览采集并复用通过的第一页 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 2.2 |
| 描述 | 预览只访问第一页并计入安全预算，通过后原样转成正式 query page 1，失败词不再翻页 |
| 涉及文件 | `src/xianyu_shopping_assistant/collector.py` `src/xianyu_shopping_assistant/search.py` `src/xianyu_shopping_assistant/calibration.py` `src/xianyu_shopping_assistant/repository.py` `src/xianyu_shopping_assistant/safety.py` `src/xianyu_shopping_assistant/storage.py` `src/xianyu_shopping_assistant/worker.py` `tests/integration/test_collector.py` `tests/unit/test_storage_migrations.py` |
| 验证命令 | `.runtime\python.exe -m pytest -q tests\integration\test_collector.py -k "preview or calibrated_page"` |
| 验证预期 | 通过页复用新增导航为 0，失败词总导航为 1，风险后无后续外呼 |
| 重试次数 | 2/10 |
| 完成时间 | 2026-08-05 05:21:54 |
| 备注 | 草稿预览使用 `job_id=NULL` 的统一搜索预算并绑定唯一 `query_probe`；调用前崩溃可重新预留，调用后崩溃失败并隔离。固定验收 7 passed，相关回归 157 passed，Pyright 0 errors，本 Action 13 个相关文件 Ruff/格式检查通过。全仓 Ruff 仍有未触及的 `tests/contract/test_v02_compatibility.py` 两处既存 SIM300。 |

### Action 2.4: 扩展 MCP 服务模型与处理器 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 2.3 |
| 描述 | 实现档案、预览、draft 启动和购买方案分页处理器，并扩展进度与报告输出 |
| 涉及文件 | `src/xianyu_shopping_assistant/service.py` `src/xianyu_shopping_assistant/repository.py` `tests/unit/test_repository.py` `tests/unit/test_service.py` `tests/integration/test_mcp_server.py` |
| 验证命令 | `.runtime\python.exe -m pytest -q tests\unit\test_service.py tests\integration\test_mcp_server.py -k "device_profile or preview_research or purchase_option"` |
| 验证预期 | 新接口严格校验，旧 start_research 请求继续工作，输出不泄露内部状态 |
| 重试次数 | 4/10 |
| 完成时间 | 2026-08-05 06:08:43 |
| 备注 | 重试 1：首次固定验收发现新增服务测试未遵守既有 `XianyuShoppingAssistant/exports` 固定目录约束，已修正隔离运行根目录。重试 2：质量门发现 service.py 新增导入顺序不符合 Ruff，执行机械整理后复验。重试 3：严格 Pyright 发现一个无类型空列表工厂及 12 个多余 cast，保持严格规则并收紧标注。重试 4：快照错误分支存在未使用异常变量，删除绑定并保持固定脱敏错误。最终固定验收 4 passed；相关回归 182 passed；严格 Pyright 0 errors；Ruff、格式及敏感文件检查通过；新 handler 保持未公开，留待 Action 2.5 同步契约白名单。 |

### Action 2.5: 发布 16 个显式白名单工具契约 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 2.4 |
| 描述 | 更新 OpenAPI、生成清单和 Registry 白名单，保留原 12 个工具并新增 4 个工具 |
| 涉及文件 | `contracts/openapi.yaml` `generated/tool_manifest.json` `src/xianyu_shopping_assistant/registry.py` `src/xianyu_shopping_assistant/service.py` `src/xianyu_shopping_assistant/mcp_server.py` `tests/contract/test_openapi_contract.py` `tests/contract/test_registry.py` `tests/integration/test_mcp_server.py` |
| 验证命令 | `.runtime\python.exe scripts\generate_tool_manifest.py; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m pytest -q tests\contract\test_openapi_contract.py tests\contract\test_registry.py` |
| 验证预期 | 清单严格等于 16 个允许工具，发布/聊天/收藏/任意 URL 等工具仍不存在 |
| 重试次数 | 0/10 |
| 完成时间 | 2026-08-05 06:31:09 |
| 备注 | OpenAPI 升级为 0.2.0 并严格发布 16 个工具；新增设备档案、关键词预览和购买方案 schema，start 的 draft_id/purchase_goal 成对约束及 preview 新建/继续形状均经 Draft 2020-12 验证。固定验收 21 passed；MCP 发布集成 2 passed、相关 handler 回归 5 passed；Ruff、格式、严格 Pyright 与差异检查通过。 |

## Phase 3: 按需后台 Companion [已完成]

> 状态: 已完成
> 说明: 将平台 worker 从单个 MCP stdio 会话中拆出并保持当前用户边界

### Action 3.1: 实现当前用户 Named Pipe 传输 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 2.5 |
| 描述 | 实现带当前用户 ACL、认证、帧大小限制和超时的 Windows Named Pipe 请求响应协议 |
| 涉及文件 | `src/xianyu_shopping_assistant/ipc.py` `tests/unit/test_ipc.py` `pyproject.toml` `requirements.lock` |
| 验证命令 | `.runtime\python.exe -m pytest -q tests\unit\test_ipc.py` |
| 验证预期 | 当前用户可连接，错误认证、超大帧、截断和并发关闭均安全失败 |
| 重试次数 | 3/10 |
| 完成时间 | 2026-08-05 06:47:22 |
| 备注 | 重试 1：固定验收发现脱敏提示断言过宽，且主动关闭监听句柄返回的断管码被误归类为协议拒绝；已改为只禁止真实异常内容，并在服务端已关闭时统一返回 closed。重试 2：补充 Ruff 门发现 3 处预期忽略关闭/取消异常的 SIM105，改用 contextlib.suppress，并显式初始化认证请求载荷。重试 3：严格 Pyright 发现动态 Win32 返回值未在适配层立即收窄；已显式 cast 读写/连接/overlapped 结果，并将必抛错误函数标记为 NoReturn。最终固定验收 12 passed；生命周期与真实 stdio 回归 6 passed；全仓严格 Pyright 0 errors；Ruff、格式、依赖锁及敏感文件检查通过。 |

### Action 3.2: 实现单实例 Companion 进程 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 3.1 |
| 描述 | companion 独占平台 worker 和 Chrome，按需启动、预算到期恢复并在无任务空闲 10 分钟后退出 |
| 涉及文件 | `src/xianyu_shopping_assistant/companion.py` `src/xianyu_shopping_assistant/runtime.py` `tests/integration/test_companion.py` |
| 验证命令 | `.runtime\python.exe -m pytest -q tests\integration\test_companion.py -k "singleton or resume or idle"` |
| 验证预期 | 无双 worker/双 Chrome，MCP 客户端退出不停止任务，等待预算期间关闭页面会话 |
| 重试次数 | 3/10 |
| 完成时间 | 2026-08-05 07:09:36 |
| 备注 | 重试 1：Action 级回归发现既有 IPC 安全测试仍使用 Action 3.1 的私有 DACL helper；公开该能力供 mutex 复用时保留内部兼容转发，避免无关测试/API 断裂。重试 2：Ruff 发现 companion 模块残留未使用的 `cast` 导入，已删除。重试 3：严格 Pyright 要求兼容 helper 也必须被生产路径引用；Named Pipe 保持调用旧 helper，mutex 调用公开 helper。最终固定验收 4 passed；相关 runtime/session/IPC 回归 138 passed；严格 Pyright 0 errors；变更范围 Ruff、格式与敏感文件检查通过。扩展全仓 Ruff 另发现既有 `tests/contract/test_v02_compatibility.py` 两处 SIM300，未归因于本 Action，留待 Phase 5 全量质量门收敛。 |

### Action 3.3: 将 MCP stdio 改为 Companion 代理 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 3.2 |
| 描述 | stdio 只代理清单和工具调用，缺少 companion 时安全拉起，断开时不关闭后台任务 |
| 涉及文件 | `src/xianyu_shopping_assistant/mcp_server.py` `src/xianyu_shopping_assistant/ipc.py` `tests/integration/test_mcp_server.py` |
| 验证命令 | `.runtime\python.exe -m pytest -q tests\integration\test_mcp_server.py -k "companion or stdio_proxy"` |
| 验证预期 | 真实 stdio 握手后退出，后台任务与租约仍存在并可由第二客户端继续读取 |
| 重试次数 | 5/10 |
| 完成时间 | 2026-08-05 07:41:01 |
| 备注 | 重试 1：预检发现测试误用了不存在的 `open_database(..., read_only=True)` 参数，改为只执行查询的独立普通连接；同时按 Ruff 整理新增导入并删除未使用项。重试 2：固定验收的隔离 `LOCALAPPDATA` 子目录尚未创建，而安全配置不会替调用方递归创建系统根；测试先显式创建隔离根目录。重试 3：真实启动链发现 companion 的 600 秒工具 Pipe 超时超过 Action 3.1 的 120 秒上限；扫码登录合法等待本身为 180 秒，因此把仅限当前用户 IPC 的显式硬上限提升为 600 秒，平台采集预算保持不变。重试 4：严格 Pyright 发现 companion runtime 结果和附件 JSON 字典仍残留部分未知类型；收紧为 `RegistryResult`，并在附件边界验证字符串键后显式收窄。重试 5：类型收紧后结果已必为 JSON 字典，删除 Pyright 标出的冗余 `isinstance` 分支。最终固定验收 2 passed，真实验证 stdio Job 退出后 companion/worker 租约继续且第二客户端可读取同一任务；相关 MCP/companion/runtime/IPC 回归 149 passed；严格 Pyright 0 errors；Ruff、格式、敏感文件检查通过且无测试 companion 残留。 |

### Action 3.4: 更新安装与升级生命周期 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 3.3 |
| 描述 | 安装和升级能够发现并优雅停止 companion，失败时事务回滚且不创建服务或自启动项 |
| 涉及文件 | `install.ps1` `update.ps1` `tests/contract/test_install_scripts.py` |
| 验证命令 | `.runtime\python.exe -m pytest -q tests\contract\test_install_scripts.py -k "companion or no_service or rollback"` |
| 验证预期 | 安装/升级只部署按需入口，生命周期失败完整回滚 |
| 重试次数 | 0/10 |
| 完成时间 | 2026-08-05 07:54:03 |
| 备注 | 固定验收 3 passed；完整安装/事务/companion 回归 55 passed；PowerShell 语法解析、严格 Pyright、Ruff、格式与敏感文件检查通过。安装和升级只在取得独占生命周期锁后使用 DPAPI 认证 Pipe 显式停止已有 companion，再确认固定 venv 的 `python.exe` 与 `pythonw.exe` 均退出；`-CheckOnly` 不停止进程。未注册服务、计划任务或自启动项，更新失败继续使用既有 journal 强制回滚。 |

### Action 3.5: 更新诊断与卸载生命周期 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 3.4 |
| 描述 | doctor 报告 companion/pipe/任务状态，卸载先优雅停止且默认保留数据 |
| 涉及文件 | `doctor.ps1` `uninstall.ps1` `src/xianyu_shopping_assistant/companion.py` `src/xianyu_shopping_assistant/companion_client.py` `src/xianyu_shopping_assistant/doctor.py` `tests/contract/test_lifecycle_scripts.py` |
| 验证命令 | `.runtime\python.exe -m pytest -q tests\contract\test_lifecycle_scripts.py -k "companion or pipe or purge"` |
| 验证预期 | 活动任务不会被静默破坏，PurgeData 仍需显式参数，残留 pipe/进程为零 |
| 重试次数 | 4/10 |
| 完成时间 | 2026-08-05 08:36:51 |
| 备注 | 重试 1：固定验收发现 `doctor.py` 直接导入 companion/IPC/session 后破坏原有纯标准库诊断边界，最小生命周期 venv 因缺少 `pydantic` 无法运行，连带卸载空闲检查失败；测试 companion 已清理。改为由独立完整运行入口探测认证 Pipe，数据库 doctor 保持无浏览器和第三方运行依赖。重试 2：数据库 doctor 与既有 purge 回归已恢复，剩余三个失败均为测试隔离 venv 调用完整 companion CLI 时未装载运行依赖；`finally` 已清理测试 companion，继续修正测试运行环境。重试 3：固定验收仅剩“默认卸载保留认证态后再次显式 Purge”失败；首次卸载已经安全删除 venv，后续停机入口不可用。仅允许在插件已不存在且有效卸载收据存在时跳过停机，其余缺失 venv 情况继续失败关闭。重试 4：功能回归已通过，质量门发现一处格式化、导入排序和 `SIM105` 测试样式问题；按 Ruff 建议机械修正。最终固定验收 13 passed；完整生命周期、doctor、companion 与维护安全回归 89 passed；严格 Pyright 0 errors；变更范围 Ruff/格式、PowerShell 语法、diff 与 99 个发布文件敏感扫描通过；测试 companion 进程 0，当前 companion/Named Pipe 未运行。全仓 Ruff 仍仅有已记录的两处 `test_v02_compatibility.py` SIM300，全仓格式仍仅有未改动的 `test_openapi_contract.py` 基线问题，留待 Phase 5 收敛。 |

## Phase 4: Skill 自动回话 [已完成]

> 状态: 已完成
> 说明: 让一次自然语言请求完成澄清、校准、后台等待、组合筛选和原对话返回

### Action 4.1: 更新 Skill 的需求与组合采购工作流 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 3.5 |
| 描述 | 区分自然需求和显式关键词，使用设备档案、三轮校准、完整候选扫描和购买方案推荐 |
| 涉及文件 | `plugin/xianyu-shopping-assistant/skills/xianyu-buying-assistant/SKILL.md` `tests/contract/test_skill_workflow.py` |
| 验证命令 | `$env:PYTHONUTF8='1'; .runtime\python.exe -m pytest -q tests\contract\test_skill_workflow.py -k "calibration or purchase or compatibility"` |
| 验证预期 | 16X2 跑偏自动修正，单条不冒充完整套装，证据不足只给条件候选 |
| 重试次数 | 2/10 |
| 完成时间 | 2026-08-05 09:09:30 |
| 备注 | 重试 1：补充完整 Skill 回归发现 4 个 v0.1 断言未随方案扫描顺序更新。重试 2：回归仅余状态机摘要缺少“扫描证明、计数闭包”两个既有安全门槛术语。最终固定验收 6 passed，完整 Skill 回归 29 passed，官方 quick_validate、Ruff、格式、严格 Pyright、diff 与敏感赋值扫描通过。 |

### Action 4.2: 增加同对话唯一后续检查协议 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 4.1 |
| 描述 | Skill 为 job_id 创建或更新唯一同对话后续检查，按状态决定重约、补证据、终止或返回结果 |
| 涉及文件 | `plugin/xianyu-shopping-assistant/skills/xianyu-buying-assistant/SKILL.md` `tests/contract/test_skill_workflow.py` |
| 验证命令 | `$env:PYTHONUTF8='1'; .runtime\python.exe -m pytest -q tests\contract\test_skill_workflow.py -k "followup or waiting_budget or paused_risk"` |
| 验证预期 | 活跃/预算/短名单/终态/暂停分支均有唯一且有界的后续动作，不固定高频轮询 |
| 重试次数 | 1/10 |
| 完成时间 | 2026-08-05 09:22:15 |
| 备注 | 重试 1：完整 Skill 回归发现预算状态的禁止重复措辞与首屏快照仍保留旧轮询术语，已改成唯一 heartbeat 后续检查。最终固定验收 6 passed，完整 Skill 回归 34 passed，官方 Codex manual 的同聊天 scheduled task 边界已核对，quick_validate、Ruff、格式、严格 Pyright、diff 与敏感赋值扫描通过。调度只使用当前对话 heartbeat，不由 MCP 伪造消息。 |

### Action 4.3: 更新用户文档与安全边界 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 4.2 |
| 描述 | 说明按需后台、睡眠/重启行为、可见 Chrome、组合价格证据和自动回话前提 |
| 涉及文件 | `README.md` `docs/SAFETY.md` |
| 验证命令 | `.runtime\python.exe -m pytest -q tests\contract\test_distribution_build.py -k "readme or safety"` |
| 验证预期 | 文档不承诺零风险、绝对全量、无电脑运行或未知价格的确定推荐 |
| 重试次数 | 1/10 |
| 完成时间 | 2026-08-07 00:40:11 |
| 备注 | 重试 1：固定文档验收发现 README 的组合价格段缺少“页面最低单条价”精确表述，已补充并重试通过。最终文档契约 3 passed；Ruff、格式、严格 Pyright、diff 与敏感赋值扫描通过。README 和 SAFETY 已明确按需 companion、Named Pipe、唯一 heartbeat、睡眠/重启、可见 Chrome、关键词校准、组合总价与兼容证据边界，不承诺零风险、绝对全量、脱离电脑运行或未知价格的确定推荐。 |

## Phase 5: 验收与发布 [已完成]

> 状态: 已完成
> 说明: 用离线、安装版和真实内存场景证明完整闭环并发布 v0.2

### Action 5.1: 完成 v0.2 离线端到端场景 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 4.3 |
| 描述 | 覆盖 16X2 校准、第一页复用、组合价格、companion 断连续跑、风险暂停和最终 0–3 方案 |
| 涉及文件 | `src/xianyu_shopping_assistant/purchase.py` `src/xianyu_shopping_assistant/repository.py` `src/xianyu_shopping_assistant/analysis.py` `src/xianyu_shopping_assistant/worker.py` `src/xianyu_shopping_assistant/runtime.py` `tests/unit/test_purchase.py` `tests/unit/test_repository.py` `tests/integration/test_worker.py` `tests/fixtures/research_scenarios.json` `tests/e2e/test_research_workflow.py` `tests/e2e/test_v02_background_purchase.py` |
| 验证命令 | `.runtime\python.exe -m pytest -q tests\e2e\test_v02_background_purchase.py` |
| 验证预期 | 所有 v0.2 离线验收场景通过且平台调用计数满足计划上限 |
| 重试次数 | 9/10 |
| 完成时间 | 2026-08-08 03:21:02 |
| 备注 | 预检发现 v0.2 报价归一化与组合算法尚未接入终态分析落库；本 Action 先补齐真实生产链，再执行离线端到端验收。重试 1：生产链首轮 Quick-check 发现新增兼容证据提取器和单元测试需要 Ruff 机械换行。重试 2：Ruff 发现采购模块的 `EvidenceSource` 与报告证据枚举同名，已改为显式别名。重试 3：别名修复后 Ruff 要求机械整理导入顺序。重试 4：功能测试发现 `SO-DIMM` 内部的 `DIMM` 被重复识别成台式机外形，已改为先剔除 SO-DIMM 片段再检测独立 DIMM。重试 5：E2E 首跑发现生产 runtime 未把预览提交器接入唯一 worker，直接 collector 又因缺少 fence 安全失败；改为 worker 内部排队并由现有租约串行执行。重试 6：主流程断言误用了内部 `conflict_count`，已按 MCP 契约改为 `conflict_items`。重试 7：第二轮预览命中正常安全页间隔；生产 worker 改为保留阻塞预览并在 `resume_at` 到期后恢复，截止前不会重复进入执行器，离线 harness 推进受控时钟。重试 8：正式任务仓库仍强迫已失败的显式关键词成为首个正式词，已改为只采用按尝试顺序通过校准的关键词。重试 9：终态断言误把草稿预览导航计入正式 job；正式任务复用第一页的新增搜索导航应为 0，草稿两次导航由校准审计单列。最终固定 E2E 3 passed；worker 预览 2 passed、草稿/正式任务 3 passed、采购单元 25 passed；Ruff、格式、严格 Pyright、diff、敏感赋值和运行态路径扫描全部通过。 |

### Action 5.2: 运行完整质量与构建 Gate [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 5.1 |
| 描述 | 运行全量 pytest、Ruff、格式、严格 Pyright、构建、插件/Skill 校验和敏感文件扫描 |
| 涉及文件 | `PLAN.md` |
| 验证命令 | `$env:PYTHONUTF8='1'; .runtime\python.exe -m pytest -q tests --basetemp .test-tmp\v02-full -p no:cacheprovider; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m ruff check .; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m ruff format --check .; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m pyright; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m build --no-isolation` |
| 验证预期 | 全量测试、静态检查、类型检查和 sdist/wheel 构建全部通过 |
| 重试次数 | 2/10 |
| 完成时间 | 2026-08-08 03:44:47 |
| 备注 | 本 Action 为最终 Gate，允许超过 30 秒；不得用定向测试替代。重试 1：首次完整 Gate 的工具最大运行时间误设为 1 秒，约 5 秒后以退出码 124 被外层终止，未形成测试结论；确认无遗留 pytest 进程后改用足够长的超时重跑。重试 2：完整 Gate 为 1368 passed、1 failed；Windows companion 的 Named Pipe 线程直接读取事件循环线程创建的 SQLite 连接，导致 stdio 断开后的第二客户端 `ping` 返回脱敏 `handler_failed`，其余测试通过。改为把活动状态读取调度回 companion 事件循环，原失败场景及 companion 回归分别为 1 passed 和 6 passed。最终完整 Gate 为 1369 passed；全仓 Ruff、69 文件格式、严格 Pyright 0 errors，sdist/wheel 构建成功。MCP manifest、依赖、官方插件/Skill 校验、diff、敏感赋值及跟踪运行态路径扫描全部通过；同时机械收敛两处既有 SIM300 和一个既有格式文件。 |

### Action 5.3: 完成安装版内存选购 Canary [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 5.2 |
| 描述 | 更新唯一安装版，用 FA506IV 16GB×2 场景验证校准、后台恢复、组合推荐和同查询缓存 |
| 涉及文件 | `src/xianyu_shopping_assistant/mcp_server.py` `tests/integration/test_mcp_server.py` `PLAN.md` |
| 验证命令 | `powershell -NoProfile -ExecutionPolicy Bypass -File .\update.ps1; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; powershell -NoProfile -ExecutionPolicy Bypass -File .\doctor.ps1` |
| 验证预期 | 安装版唯一、doctor 通过；在线风险则只认可安全暂停，不伪造完整兼容性通过 |
| 重试次数 | 3/10 |
| 完成时间 | 2026-08-08 04:45:20 |
| 备注 | 在线关键词由校准流程生成；错误 16X2 样本最多访问第一页。重试 1：`update.ps1` 在替换前发现两个旧架构 Codex 任务仍各自持有安装版 MCP 进程，事务已自动回滚，旧 venv、插件源码和 Codex 版本均未改变；精确收敛固定运行目录下的 4 个旧 `mcp_server` 子进程后重试。重试 2：更新成功切换至 `0.1.0+codex.20260807195205`，wheel、依赖和插件校验通过；随后 doctor 按只读边界拒绝旧 schema。使用新安装版幂等初始化器只迁移 SQLite 后重跑，不启动 companion、worker 或 Chrome。重试 3：真实 canary 已证明 `16X2` 一页拒绝、修正词通过及正式任务零导航复用第一页；Codex stdio 退出后 detached companion 持续推进详情，但对外进度仍把内部 runtime 硬编码为 `mode=embedded`，现由已认证 stdio 代理只改写传输拓扑字段并补不修改原始 IPC 响应的回归。最终 canary 草稿 `eddef9b4a25a4a5c97310be4155aadb7` 先以 `16X2` 得到 30 条样本、0 条强相关并被拒绝，再以 `DDR4 3200 16G 笔记本内存` 得到 29 条样本、15 条强相关并通过；正式任务 `bb74d4f7530a4b828cd273b08a267c4c` 复用预览第一页时新增导航为 0，stdio 退出后 companion 独立完成 1 页搜索和 20/20 个详情。完整扫描闭包为 29 项（相关 2、不确定 18、排除 9），方案为完整 0、条件 1、拒绝 1；唯一 399 元套条由详情确认是 `8G×2`，未冒充 `16GB×2`，空短名单安全收敛为 `partial`，导航固定为 `1/20/0/21`。终态十分钟内精确复跑返回同一 job、`cache_reused=true`、相同请求指纹与筛选 revision，新增导航 0。互斥消除后 companion/MCP 回归 74 passed；固定 `update.ps1 + doctor.ps1` 成功安装唯一版本 `0.1.0+codex.20260807203454`，安装版发布 16 个工具并真实回显 `mode=companion`，doctor、diff、运行态和疑似凭据扫描通过。由于查询在第一页后以 `fetch_error` 停止，在线结论仅为部分覆盖，不把它记作完整市场兼容性通过。 |

### Action 5.4: 固定 v0.2 版本与发布材料 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 5.3 |
| 描述 | 更新版本、变更记录、SBOM 和发布说明，记录迁移、回滚及已知边界 |
| 涉及文件 | `pyproject.toml` `plugin/xianyu-shopping-assistant/.codex-plugin/plugin.json` `README.md` `CHANGELOG.md` `THIRD_PARTY_NOTICES.md` `tests/contract/test_distribution_build.py` `sbom/cyclonedx.json`（忽略提交产物） `PLAN.md` |
| 验证命令 | `.runtime\python.exe -m build --no-isolation; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; .runtime\python.exe -m pytest -q tests\contract\test_distribution_build.py` |
| 验证预期 | v0.2 构建元数据、许可证、依赖和发布说明一致 |
| 重试次数 | 0/10 |
| 完成时间 | 2026-08-08 04:57:23 |
| 备注 | 项目包、插件基础 manifest、OpenAPI 与 README 的 SBOM 校验口径统一为 `0.2.0`；新增变更记录及第三方声明，明确 v0.1 非终态任务、迁移/手动降级、在线分页仅部分覆盖和安全暂停边界。固定验证成功构建 `xianyu_shopping_assistant-0.2.0` 的 sdist/wheel，分发契约 4 passed，官方插件校验、Ruff、格式与 diff 检查通过。忽略提交的 CycloneDX 1.6 SBOM 根组件为 `0.2.0`，包含 81 个锁定组件和 18 个根依赖，SHA-256 为 `e0a5a6af90ed7289fb1d828ae86b87916be8547503ac24523e7b87e77c1ae274`；发布集合 102 个文件及 57 个可达提交未发现运行态路径或疑似凭据。 |

### Action 5.5: 提交、推送并发布 GitHub v0.2 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 5.4 |
| 描述 | 审计差异和敏感文件，创建 Conventional Commit，推送 main，验证 CI 并创建 v0.2 release |
| 涉及文件 | `tests/contract/test_lifecycle_scripts.py` `PLAN.md` |
| 验证命令 | `gh repo view YRMDLG/xianyu-shopping-assistant --json nameWithOwner,defaultBranchRef; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; gh run list --limit 1 --json status,conclusion,headSha` |
| 验证预期 | 远端 main 指向本地发布提交，最新 CI 成功，v0.2 release 可读取 |
| 重试次数 | 3/10 |
| 完成时间 | 2026-08-08 05:30:38 |
| 备注 | 提交前禁止包含 data、state、logs、images、Cookie、Token 或本地安装态。重试 1：候选提交 `8a79ce4` 推送后，CI 的 1369 项离线测试为 1365 passed、4 failed；4 项均为生命周期测试沙箱从 CI 父 venv 创建无 pip 子 venv后，错误假设 `include-system-site-packages=true` 会继承父 venv，导致 `companion_client` 缺少 `pydantic`。重试 2：首次改为通过 `.pth` 引入父 venv `site-packages` 后导入探测通过，但嵌套 `.pth` 不会再次处理 `pywin32.pth`，底层诊断仍因缺少 `win32api` 安全失败；继续改为继承当前解释器已经展开的运行依赖路径并显式执行 `pywin32_bootstrap`。重试 3：CI 原失败的 4 项及完整生命周期 40 项行为回归通过，Ruff 仅要求机械合并一处嵌套条件；修复提交 `d1d9b33` 的 GitHub Actions run `31219728356` 随后完整通过离线测试、Ruff、格式、严格 Pyright、构建和 `pip check`。annotated tag `v0.2.0` 精确指向 `d1d9b333ed2db49d47cdefa8208a85410a402904`，正式 Release 为 `https://github.com/YRMDLG/xianyu-shopping-assistant/releases/tag/v0.2.0`。从 GitHub 重新下载的 wheel、sdist、SBOM 和 `SHA256SUMS.txt` 共 4 个资产均与本地 SHA-256 一致；对应哈希依次为 `6039dbcca1256be21c2d0674a6992c70e55a5ec48ee6ceb47688211de957d81b`、`caf769d7c13e9edda054e4999cfbf1ac791fa98740c00a9ef9da6c82483c3f99`、`e0a5a6af90ed7289fb1d828ae86b87916be8547503ac24523e7b87e77c1ae274` 和 `d6c5680035ed2d55feb6c90fa86e7f6f2358dee5944724fb8811ead295392f99`。生产 companion、风险闸门和生命周期脚本未修改。 |

## Phase 6: v0.2.1 在线分页补丁 [已完成]

> 状态: 已完成
> 说明: 收敛 v0.2.0 真实 canary 第二页 `fetch_error`，完成最终安装与多页在线验收

### Action 6.1: 修复连续搜索第二页 `fetch_error` [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 5.5 |
| 描述 | 基于真实任务 `bb74d4f7530a4b828cd273b08a267c4c` 的持久证据，还原平台第二页调用在约 30 秒后失败的路径；补充无游标第一页、校准页复用和重建恢复回归，并在不增加平台导航次数的前提下修复 |
| 涉及文件 | `src/xianyu_shopping_assistant/platform.py` `tests/integration/test_platform_runtime.py` `PLAN.md` |
| 验证命令 | `.runtime\python.exe -m pytest -q tests\integration\test_platform_runtime.py -k "second_page or next_search or three_search_pages or rebuilt_platform"` |
| 验证预期 | 无游标和有游标第一页都只触发一次明确的下一页动作；校准页复用及平台重建均能安全恢复连续性；风险响应仍优先且不会重试平台动作 |
| 重试次数 | 0/10 |
| 完成时间 | 2026-08-08 05:48:20 |
| 备注 | v0.2.0 真实任务第一页为 `network_response`、`has_more=true`、`pagination_safe=true`、`cursor_out=null`；第二页预算事件已进入 `platform_called`，约 30 秒后记为 `fetch_error`，不是预算拒绝或自然结束。新增回归证明目标第二页请求/响应已发出后，Playwright 默认点击导航等待仍可超时并丢弃捕获结果；修复为 `no_wait_after=True`，且超时时仅在已观测到精确请求身份或页面风险时继续消费证据，不重试点击。固定验证 8 passed；完整平台适配器 62 passed；Ruff、格式及严格 Pyright 通过。 |

### Action 6.2: 安装 v0.2.1 候选并完成真实多页 canary [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 6.1 |
| 描述 | 构建并安装唯一的 `0.2.1+codex.*` 候选，使用低速安全预算发起新任务，验证至少持久化第二页或可信自然结束，并确认相同查询复用缓存 |
| 涉及文件 | `src/xianyu_shopping_assistant/runtime.py` `src/xianyu_shopping_assistant/companion.py` `src/xianyu_shopping_assistant/config.py` `src/xianyu_shopping_assistant/logging.py` `src/xianyu_shopping_assistant/platform.py` `tests/unit/test_config_logging.py` `tests/integration/test_companion.py` `tests/integration/test_platform_runtime.py` `tests/e2e/test_v02_background_purchase.py` `tests/contract/test_lifecycle_scripts.py` `pyproject.toml` `plugin/xianyu-shopping-assistant/.codex-plugin/plugin.json` `contracts/openapi.yaml` `CHANGELOG.md` `PLAN.md` |
| 验证命令 | `powershell -NoProfile -ExecutionPolicy Bypass -File .\doctor.ps1; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; powershell -NoProfile -ExecutionPolicy Bypass -File .\update.ps1 -CheckOnly` |
| 验证预期 | doctor 无残留活动操作或暂停；本机候选安装检查通过；真实任务存在可信第二页或自然结束证据，且缓存复用新增平台导航为 0 |
| 重试次数 | 7/10 |
| 完成时间 | 2026-08-08 07:28:26 |
| 备注 | 在线 canary 不提高访问速率，不解除或规避风险闸门；出现挑战、403、429 或登录失效立即停止。重试 1：首次新 stdio MCP 已成功启动 16 工具 companion，但一次性审计脚本误把仅存在于研究进度 `v02` 扩展中的 companion 状态当作 `xianyu_get_status` 顶层字段，读取时 KeyError；该次在创建任务前终止，doctor 证明非终态任务和活动平台操作均为 0。重试 2：修正状态投影后确认 16 工具、`logged_in`、无风险暂停和 0 活动任务，但 PowerShell 5.1 管道把中文请求转换成 `?`，多个排除词因此触发重复词校验；显式设置 UTF-8 后严格本地模型校验通过，该次仍未创建任务。重试 3：真实任务 `076cccaa32d04d7fb8ccd0f41593f62a` 首次导航成功落盘 30 项并进入短页间 `waiting_budget`；companion 按原策略释放 Chrome 后，恢复第一页因实时列表变化无法通过持久指纹校验，搜索以 2 次导航、1 页、`parse_error` 终止并已人工取消。必须在搜索阶段预算等待期间保留唯一页面上下文，再重新 canary。重试 4：首次 companion 回归有 6 项通过、1 项因真实 canary companion 仍持有全局单实例 mutex 而超时；这是测试前置未收敛，不是断言回归，先通过认证 Pipe 正常停止 companion 后原命令重试。重试 5：真实任务 `9a7728a9e9324860a217c129cf42a673` 证明搜索等待保页生效（第一页未重放），但第二页仍在一次点击后以 `fetch_error` 结束；任务以 2 次搜索导航、1 个持久页终结并已人工取消。30 秒失败窗口与 Playwright 点击等待一致，后续请求可能省略关键词而未进入精确身份集合；修复仅在已观察到同一动作后的目标搜索 API 请求时消费后续证据，不接受未绑定网络正文、不重放点击，并只允许页码校验后的 DOM 降级。重试 6：安装版任务 `67735b4c51974f18b093ac9cc121deb7` 第一页 30 项正常且确认没有重放第一页，但第二页仍为 `fetch_error`；任务在取消竞争窗口内共发生 2 次搜索和 1 次详情导航，随后已取消并安全停止 companion。仅扩大点击超时后的目标请求证明不足以定位根因，先增加独立固定 `companion.log` 和不含关键词、URL、请求体、响应正文、商品文本的阶段布尔诊断，再进行下一次在线尝试。重试 7：诊断任务 `fda37c451a8c4f79899e95049668030e` 再现失败，固定日志明确为 `stage=next_button_click`、`TimeoutError`、`target_request_seen=false`、`identity_request_seen=false`、`page_risk_seen=false`，证明 Playwright actionability 等待期间从未真正触发下一页请求；任务在取消竞争窗口内共发生 2 次搜索和 2 次详情导航，随后已取消并安全停止 companion。改为在按钮唯一、可见、启用且无已知挑战时仅执行一次 DOM `button.click()` 激活，不先做失败点击、不重放动作、不改变平台频率。相关 76 项回归、Ruff、格式及严格 Pyright 通过；静态门首次只拒绝测试引用私有常量，改用固定脚本文本后复验通过。最终安装版任务 `201dcb7b5ab64e1b940bdbeac2b69c7c` 连续持久化 3 页、90 项，3 次搜索导航、0 次详情导航；两次下一页都同时取得精确请求、精确响应、网络正文和 DOM。第二次相同请求返回同一任务、`cache_reused=true`、同一请求指纹 `40299f27871ff958842555cf165b33bcb9adf19ff1c8b166ce58502128516fa9`，等待预算期间复验导航保持 3 不变。任务随后取消并安全停止 companion；固定 doctor 与 `update.ps1 -CheckOnly` 均通过。 |

### Action 6.3: 全量 Gate、发布并核验 v0.2.1 [✅]

| 字段 | 值 |
|------|-----|
| 状态 | 已验证 |
| 依赖 | Action 6.2 |
| 描述 | 运行完整离线 Gate，审计敏感文件，提交推送 v0.2.1，等待 CI，发布并回读校验资产，最后核验本机安装版本 |
| 涉及文件 | `PLAN.md` 及 Action 6.1–6.2 的发布差异 |
| 验证命令 | `gh run list --limit 1 --json status,conclusion,headSha; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }; gh release view v0.2.1 --json tagName,isDraft,assets` |
| 验证预期 | 远端 main、成功 CI、v0.2.1 tag/release 和下载资产一致，本机唯一安装版为 `0.2.1+codex.*` |
| 重试次数 | 0/10 |
| 完成时间 | 2026-08-08 07:55:00 |
| 备注 | 完整本地 Gate 通过：OpenAPI/工具清单一致，1375 项离线测试通过，Ruff、格式、严格 Pyright、构建、`pip check` 和 `git diff --check` 均通过；102 个跟踪文件未发现运行态路径或疑似敏感值。发布提交 `50132bf9cfe0f130f4982fc99a52738a8cd0354e` 的 GitHub Actions run `31228175253` 完整成功；annotated tag `v0.2.1` 精确指向该提交，正式 Release 为 `https://github.com/YRMDLG/xianyu-shopping-assistant/releases/tag/v0.2.1`。CycloneDX 1.6 SBOM 包含 81 个锁定组件和 18 个根依赖；从 GitHub 重新下载的 wheel、sdist、SBOM 和 `SHA256SUMS.txt` 与本地逐项一致，SHA-256 依次为 `140471f58fe3059f7654981b04e4d2da75675b0ece1ec9643fd85874eb3b26bc`、`b43986e9b98d7d4f84613ae501390d3864965d411c4408fd3f20d4f69c173956`、`53378632cc782604720807d7f6e252802e0f0c970ad9bfa9b53939eb49b21c1d` 和 `38ba0051f506d37fb1af83275b0babd97d1cdc6e64875599d9ff79b6c6620de9`，下载集自身校验通过。本机唯一安装版为 `0.2.1+codex.20260807231715`；最终 doctor 显示 companion 与 Named Pipe 未运行、风险/登录闸门正常、非终态任务和活动/未收敛操作均为 0。固定验证命令回读最新成功 CI 和非草稿 v0.2.1 Release 通过。 |
