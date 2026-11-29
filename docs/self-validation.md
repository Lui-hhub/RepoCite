# RepoCite 自身首轮流程验证

采集日期：2026-11-29，时区 Asia/Shanghai。目标为 [Lui-hhub/RepoCite](https://github.com/Lui-hhub/RepoCite)。

本轮完成了真实的初始化、事实核验、查询冻结、隔离基线、对照分析、提案校验、文档发布、
源站核验、版本软探针、同口径后测与报告导出。数据来自实际联网 Coding Agent 进程，
未用测试夹具替代真实观测。

**隔离限制：** 这轮使用的临时目录前缀包含 `repocite`。原生 Agent 可见工作目录，因此
测量 RepoCite 自身时可能暴露目标品牌。虽然本轮没有命中或引用，仍不能将它作为严格
无品牌上下文的最终验收。记录保留，修复为中性目录后重新执行真实前后对照。

## 版本与采集范围

- 基准代码：[d5cc23e](https://github.com/Lui-hhub/RepoCite/commit/d5cc23ea1ec68fc7a1169f9113f26efa01e0d4d5)。
- README 提案发布：[c9f4b69](https://github.com/Lui-hhub/RepoCite/commit/c9f4b69ccc7fb8cb97ea3e2961499a560e496059)，仅增加 8 行英文摘要。
- 源站认证读取修复：[18c952b](https://github.com/Lui-hhub/RepoCite/commit/18c952ba18d3f8d49b3dcad26d8ec035d6fc0639)，不改变盲测 Prompt、Runner 配置或评分代码。
- 运行：`run_082023be8353480e`；Runner：`codex`。
- 15 条 known 事实通过原文校验，1 条事实标为 unknown，未用于提案。
- 4 个意图，每个 3 条自然表达，共 12 条冻结查询；每个意图的代表查询额外一次。
- 基线批次：`batch_176c2c51eda04adc`，16 次独立调用。
- 后测批次：`batch_ebadb06d651a44e6`，16 次独立调用。
- 另有 2 次目标可见的版本软探针，独立列示，不计入盲测指标。

基线：2026-11-29 12:56:14 +0800 至 2026-11-29 13:01:02 +0800。
后测：2026-11-29 13:06:20 +0800 至 2026-11-29 13:11:07 +0800。

前后 Runner 配置、隔离 Prompt、完整冻结查询集、选择范围与代表重复次数的哈希/参数一致。
34 条观测的原始输出通过审计 SHA-256 复核，并记录到 34 个不同的 Codex 会话 ID。

## 缺口分析与提案

基线未命中目标。对实际可见来源中的以下 4 个仓库读取了公开元信息、README 标题结构、
首段与相关章节，并核查全部本地 README：

| 仓库 | 采集时 Stars | 可比范围与差异 |
| --- | ---: | --- |
| [RepoRise](https://github.com/nextbridgehq/reporise) | 1 | 最接近的仓库发现度/引用 CLI 与 Agent Skill；Node 生态和启发式评分不同 |
| [AgentReady](https://github.com/stephanemalho/agentready) | 1 | 相邻的本地仓库/Agent 就绪度 CLI；不执行真实引用盲测 |
| [CodeProbe](https://github.com/sourcegraph/codeprobe) | 2 | Python 仓库原生 Agent 评估；评估代码任务，非引用曝光。本次读取实际返回的下游副本 |
| [RepoTracer](https://github.com/repotracer/repotracer) | 37 | 原生已登录 CLI、独立会话与仓库调查工作流；用途不同于发现度测试 |

BlindPilot 因主要服务屏幕阅读器可访问性而排除，没有因名称包含 blind 就纳入功能对照。
Stars 与检索位置仅作为表达线索，不构成权威度或因果控制。

全文核查发现能力已存在于中文段落，缺口是英文定位与执行边界的语言/位置对齐。
提案保留中文正文、链接和示例，在开头增加两个英文段落，所有引用 fact_ids 均为 known。
经过 base commit、文件哈希、唯一替换、事实、Markdown 和 `git apply --check` 校验后发布。
Description/Topics 仅生成建议，本轮没有修改远端元信息。

## 真实结果

| 指标 | 基线 | 发布后 |
| --- | ---: | ---: |
| 成功调用 | 16/16 | 16/16 |
| 观测到联网 | 16/16 | 16/16 |
| 主来源命中 | 0/16 | 0/16 |
| 正文引用 | 0/16 | 0/16 |
| 项目名提及 | 0/16 | 0/16 |
| 失败 / 未联网 / 联网 unknown | 0 / 0 / 0 | 0 / 0 / 0 |

CLI 标准结论：**结果混合**。具体为本次短时间观测未见引用变化。

源站文档哈希与已发布 commit 一致，`source_updated=true`。两次版本探针均没有观察到
可核验的新版内容，`search_version_evidence=unknown`，随后按完整范围执行后测。
这不等于确认未收录，也不证明长期无收益。仓库刚首次公开代码，搜索通路冷启动、
索引更新与模型/网页变化均可能影响这次窗口；本次不作因果或曝光提升承诺。

最初的源站校验遇到共享出口 IP 的匿名 GitHub REST 配额耗尽，按门槛停止了后测。
修复为复用现有 `gh` 登录或环境凭据，仅向 HTTPS `api.github.com` 发送认证，
不向 Raw 域名或跨域重定向发送凭据。重试通过源站门槛后才启动探针和后测。

## 证据与复查

本地工作区 `.repocite/run_082023be8353480e/` 保存事实、冻结查询、快照、34 个逐调用原始 JSON、
已验证提案及 diff，以及 HTML/CSV/JSON 报告。额外过程记录在 `.repocite/self-validation/`。
这些文件被 Git 忽略，完整问题清单和原始响应未提交到公开仓库。

报告文件名：`report_6fdfb229fa2e49b8.html`、`report_6fdfb229fa2e49b8.csv`。
冻结集哈希：`ca208bdf46b13553c92f4a4fefe40fa4e25f8cb2ad4828e4b504fe87f97e46ee`。
Prompt 哈希：`59ea1771866b0edb3f215e1fc7a2d427016278b58de7d8002f8e539ae65bd50f`。
Runner 配置哈希：`587e3e33b07310c0c02e148e7fead9d5acb6ff89289fe6d0d27f42e1efda9a23`。

历史观测保持不可变。实测发现的 GitHub Topics/组织讨论页候选误分类在成对测量结束后
修复并加入回归测试；主目标判分未受影响，旧记录导出缺口候选时重新核对 URL。

[GitHub CI](https://github.com/Lui-hhub/RepoCite/actions/workflows/ci.yml) 覆盖 Python 3.10–3.13。
双 Runner 的相反变化、独立指标与 CSV 分组通过集成测试；本次真实账号实测只使用 Codex。
