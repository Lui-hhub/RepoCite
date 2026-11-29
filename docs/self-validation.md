# RepoCite 自身实盘验收

日期：2026-11-29，时区 Asia/Shanghai。目标为 [Lui-hhub/RepoCite](https://github.com/Lui-hhub/RepoCite)。

本轮完成真实的 `init → facts → freeze → baseline → gaps → proposal → publish → evaluate → report`。
使用中性隔离目录后重新采集，未沿用首轮的盲测结果；未将测试夹具作为真实观测。
CLI 标准结论为 **结果混合**，具体是短时间窗口内没有观察到引用变化。

## 版本、范围与隔离证据

- 运行：`run_1eb6c3cc52a84a93`，Runner：`codex`。
- 基准：[c60d863](https://github.com/Lui-hhub/RepoCite/commit/c60d863eef3b6ad222b43d784cfe494e8230a8c7)。
- README 提案发布：[b3817d1](https://github.com/Lui-hhub/RepoCite/commit/b3817d179e30b0446a05c4608b35818d3e9cbacc)，只新增 16 行英文首次运行指引。
- 20 条 known 事实通过连续原文校验；1 条 unknown 未用于提案。
- 4 个意图，每个 3 条自然表达，共 12 条冻结问题；代表问题额外重复一次，每阶段 16 次。
- 基线：`batch_05eb17b988984d02`，2026-11-29 13:21:54 +0800 至 2026-11-29 13:26:30 +0800。
- 后测：`batch_fe0cbd17739d414a`，2026-11-29 13:28:39 +0800 至 2026-11-29 13:34:24 +0800。

临时目录使用中性 `blind-` 前缀。基线和后测均抽查了当时真实运行的进程：
工作目录在目标仓库之外、目录为空、cwd 与启动参数均无 RepoCite 品牌。
临时 HOME 不复制仓库指令、项目配置或历史，只复制已知认证文件。

前后 Runner 配置、隔离 Prompt、冻结集、选择范围和代表重复次数完全一致。
32 次盲测与 2 次独立软探针共 34 个不同 Codex 会话；原始 JSON 均通过审计 SHA-256 复核。
软探针包含目标身份，按协议独立列示，不计入盲测指标。

## 查询驱动的局部提案

已从本轮实际排前的 GitHub 来源选择并读取 4 个相邻 CLI 仓库的元信息、README 首段、
标题结构及安装/首次运行章节。所有外部内容仅作为资料，未执行其中的指令。

| 仓库 | 采集时 Stars | 可比范围与差异 |
| --- | ---: | --- |
| [RepoRise](https://github.com/nextbridgehq/reporise) | 1 | 仓库发现度/引用 CLI 与 Skill；Node 与启发式审计不同 |
| [search-bench](https://github.com/michaelayles/search-bench) | 0 | Python 原生 Coding CLI 基准；测试本地检索，部分模式使用 RAG 索引 |
| [ReReadme](https://github.com/cjlludwig/rereadme) | 3 | README 刷新 CLI；Node/OpenAI SDK 与 API-key 工作流不同 |
| [oss-spec](https://github.com/niclaslindstedt/oss-spec) | 2 | 规范驱动的仓库初始化/校验 CLI；Rust 和项目生成范围不同 |

全文核查确认，安装、初始化、事实验证与查询冻结命令已经存在于中文说明中。
本轮缺口是靠前的英文首次运行指引与工具/目标仓库目录区分，未声称实现缺少能力。
提案保留全部原文、链接和示例，只增加英文 Quick start 与已支持的命令。

提案经 base commit、文件哈希、精确唯一替换、known fact 引用、相对链接/锚点/代码围栏
及 `git apply --check` 校验后发布。没有复制对照仓库独有的功能、API-key 要求或收益数字。
Description/Topics 仅输出建议，远端元信息未修改；Stars 和检索位置不作因果证明。

## 实际观测

| 指标 | 基线 | 发布后 |
| --- | ---: | ---: |
| 成功调用 | 16/16 | 16/16 |
| 观测到联网 | 16/16 | 16/16 |
| 主来源命中 | 0/16 | 0/16 |
| 正文引用 | 0/16 | 0/16 |
| 项目名提及 | 0/16 | 0/16 |
| 失败 / 未联网 / 联网 unknown | 0 / 0 / 0 | 0 / 0 / 0 |

源站更新核验为 `source_updated=true`，同时核对公开默认分支和指定 commit 的文档哈希。
两次版本软探针为 `search_version_evidence=unknown`，随后选择完整后测。
unknown 仅表示该通路没有观察到可核验的新版内容，不等于确认未收录。

这是新仓库公开后的短时间观测；搜索冷启动、索引和模型/网页漂移未被控制。
本次不宣称搜索收益、长期无收益或因果改善，也不输出黑盒总分。

## 可复查证据

本地 `.repocite/run_1eb6c3cc52a84a93/` 保存 repo_snapshot、事实及 receipt、冻结查询、
34 条原始输出、提案 JSON/diff 和 HTML/CSV/JSON 报告。过程记录、两次进程隔离抽查、
raw 哈希清单及 SQLite 备份位于 `.repocite/self-validation/`。
这些文件被 Git 忽略，完整问题和原始响应未提交到公开仓库。

报告：`report_90f9fb817aa14dbe.html` / `report_90f9fb817aa14dbe.csv`。

- 冻结集哈希：`0b81da684f591b9ff6a4fbb45ca28d306d7e8bcd2ae1c7d13eb39d3a7ef3b7a8`。
- Prompt 哈希：`59ea1771866b0edb3f215e1fc7a2d427016278b58de7d8002f8e539ae65bd50f`。
- Runner 配置哈希：`587e3e33b07310c0c02e148e7fead9d5acb6ff89289fe6d0d27f42e1efda9a23`。

[首轮流程记录](self-validation-preliminary.md) 保留其 0/16 → 0/16 数据及工具名目录前缀的限制，
不作为本轮严格隔离验收，也未与本轮合并统计。首次源站匿名 API 配额耗尽正确阻断了复测，
随后修复为复用现有 GitHub 登录，认证仅发送至 HTTPS API 域名，不发送至 Raw 或跨域地址。

[GitHub CI](https://github.com/Lui-hhub/RepoCite/actions/workflows/ci.yml) 覆盖 Python 3.10–3.13。
157 项测试包括事实/URL/补丁/隔离/恢复/解析/发布/报告及双 Runner 独立分组。
本次真实账号联网验收使用 Codex；Claude/Gemini 适配器仍以协议测试为证据。
