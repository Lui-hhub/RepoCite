# Workspace V1 要求与验收证据

本表以原始 [spec](spec.md) 的要求为范围。单元/受控集成测试只证明对应程序行为，不能
替代真实用户会话、远端发布或公开搜索结果。实盘记录见 [validation.md](validation.md)。

| Spec | 要求及命令 | 当前证据 | 结论 |
| --- | --- | --- | --- |
| §1 | Skill + 确定性 CLI + `.repocite/`，无内置 LLM/ML/Search API | `pyproject.toml`、`src/repocite/`、wheel 内 Skill 及 CLI 安装验证 | 已实现 |
| §1.2、§3.1 | Repo-Aware 与 Blind 分离；每题仓库外新进程、纯净 Prompt、最小环境 | `core/isolation.py`；`test_isolation.py`；真实基线 raw 与进程结果 | 已验证过程与目录/配置隔离；不宣称 OS 文件访问封锁 |
| §3.2 | codex/claude/gemini/custom/manual，用户与项目 TOML 覆盖、timeout/concurrency | `config.py`、`models.py`；配置优先级、子进程和解析测试 | 五种模式已实现；仅 Codex 做了本机真实联网验证 |
| §3.2 | `doctor --runner`，验证执行、真实联网和 URL 解析 | Codex 实时探针成功；manual 返回未独立验证联网；未知联网不通过自检 | 已验证 Codex、manual 分支 |
| §3.3 | 三态搜索、可见来源/主命中/正文引用/名称/相关页面分列 | `core/parsers.py`、`core/url_matcher.py`；URL 边界、通用名称、标题保留等测试 | 已实现；Markdown 无联网轨迹时保留 unknown |
| §4.1 | `init --repo --local --files --docs-url`，HEAD/默认分支/文档 SHA256、公开元信息降级 | `core/workspace.py`；临时 Git 测试与 `pudo/dataset` 实际 gh 元信息快照 | 已实现；远端不可用时保留未知 |
| §4.1 | `facts verify`，连续原文的空白规范化校验与 unknown 禁用 | `core/validators.py`；伪造引文、源文件/receipt 变化及越界测试 | 已验证；语义是否蕴含声明仍需审阅 |
| §4.2 | `queries freeze`，泄露/长度/去重、人工确认、冻结版本 | 严格 Pydantic 契约、确认后重读、SQLite 不可变触发器、Unicode/品牌测试 | 已验证；4–5 意图 × 3 表达为建议默认规模 |
| §4.3 | `measure --phase baseline`，全查询一次 + 代表额外一次，默认 16–20 调用 | 4/5 意图完整计划测试与逐题真实子进程测试 | 默认配额已验证；RepoCite 自身完成 16 次基线与 16 次后测 |
| §4.3 | 单次 raw 先落盘、立即记账；`resume` 仅补未完成；多 Runner 分组 | `core/measure.py`；失败重试、崩溃窗口恢复、独立 Runner/计划及观测不可变测试 | 已验证；原始文件读取复核审计哈希 |
| §3.2、§4.3 | `measure --runner manual --export`、`import-results`，纯净任务包和精确回填 | 无目标身份的逐题文件、批次/原题/原文/来源检查；重导出和重复导入测试 | 已验证程序契约；人工上下文清洁由执行者保证 |
| §4.4 | `gaps` 优先级、保护区域、盲测中实际排前的 GitHub 候选 | 真实缺口包；候选排序及稳定/单次引用标注；多 Runner 测试 | 已实现 |
| §4.4、§5 | Agent 挑选 3–5 个可比仓库、全文核查、1–2 事实约束假设、外部内容只作数据 | 内置 Skill 的明确约束与输入示例 | 已在 RepoCite 实跑：4 个实际来源对照、全文核查、事实约束的局部提案 |
| §4.4 | `proposal verify --file`，base/白名单/唯一替换/known facts/Markdown/difflib | 真实 `git apply` 测试，拒绝 0/多次/重叠/脏文件/跨意图/未知事实/坏链接与锚点 | 已验证，原文不会被 CLI 改写 |
| §4.4 | 无依据时允许 `no_actionable_gap` | 单元测试与真实缩小试跑中的已验证无改写提案 | 已验证 |
| §4.5 | `evaluate --commit --runner [--metadata-updated]`，源站未更新则阻止调用 | 默认分支可达性、指定 commit 与源站内容哈希核对；受控 HTTP 测试 | 真实公开默认分支与文档哈希核验通过，source_updated=true；匿名配额故障正确拦截并修复 |
| §4.5 | 独立 1–2 软探针、new/old/unknown、defer/affected/full、force 只覆盖软信号 | 三态及手工探针往返、源站硬门槛不可绕过、未发布元信息排除测试 | 受控三态分支通过；真实探针为 unknown，已明确选择全量后测，未宣称确认收录 |
| §4.5 | 后测使用相同冻结集、Runner/Prompt，缓存不复用；`--recheck --intents` | 配置/冻结集/Prompt hash，独立批次及 fresh call_id；跨时间明细独立 CSV/JSON | 程序行为与真实成对批次的配置一致性均已验证 |
| §4.5 | `report [--open]`，终端/静态 HTML/CSV、按 Runner/意图/查询、四档结论 | 对改善/混合/退步/不足的测试；真实 baseline-only 报告正确为不足 | 真实前后报告为结果混合（0/16 → 0/16），未宣称真实改善 |
| §5 | `skill install [--target/--global]`，五条行为边界 | wheel 资源安装；Skill 包含禁止主会话自测、事实门槛、注入防护、审阅与发布边界 | 已交付；需真实使用会话持续遵守 |
| §6 | 六张核心表、文件布局、状态、事件审计、命令追溯 | SQLite schema；run 快照、facts/queries/raw/proposals/reports 实际产物 | 已实现；查询主键按 run 作用域扩展并已文档化 |
| §7、§8 | 所列 CLI、Python 3.10+、uv、轻依赖、测试与分发 | `cli.py --help`、`uv.lock`、3.10/3.11 测试、sdist/wheel；CI 矩阵配置 | 本地验证及 GitHub Python 3.10–3.13 CI 矩阵均已执行 |
| §9 M3 | 真实维护仓库完整 `init → publish → evaluate → report`，首份真实前后对照 | RepoCite 自身已完成 16 次基线、事实提案校验与真实发布、源站核验、2 次独立软探针、16 次后测和报告；34 份 raw 哈希/会话 ID 复核通过 | **严格隔离轮次已完成：中性目录、真实 16+16 盲测和 2 次独立探针；结果混合，版本 unknown** |

严格实盘证据见 [self-validation.md](self-validation.md)，含限制的首轮记录单独保留。验收完成证明工作流与台账可复查，
不代表曝光或引用提升。CLI 不会自动应用补丁、推送或修改远端元信息；维护者可由其获授权的
Coding Agent 执行发布。本次 Description/Topics 保持不变。
