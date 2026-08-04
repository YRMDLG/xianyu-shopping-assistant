# v0.2 兼容基线

v0.2 开发从提交 `0ada59a` 开始。该提交具备以下公开基线：

- 12 个显式白名单 MCP 工具；
- 12 个持久研究任务状态；
- `xianyu_start_research` 以 `original_keyword` 为唯一必填字段；
- `xianyu_get_research_progress`、候选分页、短名单补证据、报告、导出和取消接口；
- SQLite schema v11；
- 1259 项 pytest 测试集合。

v0.2 可以增加工具、可选请求字段、输出字段和数据库迁移，但不得删除或重命名旧工具、旧任务状态和旧请求字段。旧式 `xianyu_start_research` 调用必须继续通过严格校验；旧终态任务必须保持可读。

平台能力继续只读。任何新接口都不得接受 Cookie、Token、任意 URL、任意文件路径、代理、请求头、验证码或风控解除参数。
