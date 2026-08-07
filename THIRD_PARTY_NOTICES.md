# Third-Party Notices

本项目本身以 Apache License 2.0 发布。此文件记录 v0.2.0 发布时的上游参考输入和直接依赖许可证，不替代各第三方项目随其分发提供的完整许可证文本。精确依赖版本、传递依赖和组件关系以同版本 GitHub Release 附带的 CycloneDX SBOM 为准。

## 上游参考项目

以下项目仅用于研究架构、解析、存储或测试思路，其源码未被整库捆绑进本项目：

| 项目 | 固定修订 | 许可证 | 使用方式 |
|------|----------|--------|----------|
| `fancyboi999/goofish-cli` | `dd65adff42b31aaa6271069445d9d798dd3f61bd` | Apache-2.0 | 参考 MCP、搜索和测试结构 |
| `Usagi-org/ai-goofish-monitor` | `125614626f122606a7b3441aca65a59f4d5b039f` | MIT | 参考解析、持久化和评估思路；未部署其 Web 服务 |

## 明确排除的项目与能力

- `GuangYiDing/cfspider@c2e8b05b1a73ce9902b34c547565bebb879adc5b`（Apache-2.0）仅完成适用性评估，没有引入其 Cloudflare Workers 或分布式代理能力。
- `cv-cat/XianYuApis` 在评估时没有仓库许可证，因此没有复制、改写或分发其代码。
- 自动回复项目、代理池、CTF 沙箱、验证码绕过、浏览器隐身补丁和闲鱼私有接口签名均未引入。

## 直接运行依赖

这些依赖由 Python 包管理器单独安装，不作为本项目源码捆绑：

| 包 | 许可证标识 |
|----|------------|
| `httpx` | BSD-3-Clause |
| `mcp` | MIT |
| `Pillow` | MIT-CMU |
| `playwright` | Apache-2.0 |
| `pydantic` | MIT |
| `pywin32` | PSF-2.0 |
| `PyYAML` | MIT |

## 直接开发与构建依赖

| 包 | 许可证标识 |
|----|------------|
| `build` | MIT |
| `cyclonedx-bom` | Apache-2.0 |
| `hatchling` | MIT |
| `pip` | MIT |
| `pip-tools` | BSD-3-Clause |
| `pyright` | MIT |
| `pytest` | MIT |
| `pytest-asyncio` | Apache-2.0 |
| `pytest-cov` | MIT |
| `ruff` | MIT |
| `setuptools` | MIT |

第三方名称、商标和项目名称归其各自权利人所有。“闲鱼”“Xianyu”“Goofish”及相关标识归平台权利人所有；本项目是非官方个人研究工具，与平台运营方不存在隶属或背书关系。
