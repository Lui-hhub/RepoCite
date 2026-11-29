# RepoCite

RepoCite is a local CLI and agent skill for blind-testing whether coding agents
discover and cite a GitHub repository. It reuses your existing local agent
authentication, with no separate Search API key.

It freezes natural queries, runs each question in a fresh process outside the
target checkout, and produces before/after reports. README rewrite proposals
must pass local quote checks and Git snapshot checks before a diff is generated.

面向自带 Coding Agent 的开源仓库检索曝光与 AI 引用优化工作区。Agent 负责读源码、
研究表达与起草改写；本地 CLI 负责事实引文核验、冻结查询、隔离测量、URL 判分、补丁校验
及可复查的前后报告。无需额外 Search API Key，无模型或 ML 依赖。

## Quick start

From this RepoCite checkout, install the CLI, then switch to a committed, clean
checkout of the repository being measured. Replace OWNER/REPO and the target path:

```bash
uv tool install .
cd /path/to/target-repository
repocite skill install
repocite doctor --runner codex
repocite init --repo https://github.com/OWNER/REPO --local . --files README.md
```

Use the installed skill to draft the run's `facts.json` and natural queries.
Verify the facts and review/freeze the queries before starting a blind baseline.

## 安装与检查

Python 3.10+（推荐 3.11）。使用 [uv](https://docs.astral.sh/uv/) 管理环境：

```bash
uv sync --dev
uv run repocite --help
uv run repocite skill install
uv run repocite doctor --runner codex
uv run repocite doctor --runner manual
```

也可用 `uv tool install .` 安装命令。已提交 `uv.lock`；CI 使用 `uv sync --locked`。
内置 Skill 位于 `src/repocite/skill/SKILL.md`，默认安装到项目 `.agents/skills/repocite/`；
`--global` 安装到 `~/.agents/skills/repocite/`，`--target` 可指定其他 Agent 技能目录。

## 完整工作流

在需要优化的、有初始 commit 的公开 GitHub 仓库中运行。允许编辑的文档必须已提交且干净。
以下 `RUN`、`BATCH`、`CHANGE`、`SHA` 为命令输出的实际标识：

```bash
repocite init --repo https://github.com/owner/repo --local . --files README.md
# Agent 写入 .repocite/RUN/facts.json（格式见 examples/）
repocite facts verify --run RUN
# Agent 参考规范起草查询，并用模块化规则体检
repocite queries prompt --run RUN
# Agent 写入 .repocite/RUN/queries.json
repocite queries lint --run RUN
repocite queries freeze --run RUN
repocite measure --run RUN --phase baseline --runner codex
repocite gaps --run RUN --runner codex --fetch-competitors
# Agent 读取对照资料与真实检索词缺失，写入提案
repocite proposal verify --run RUN --file .repocite/RUN/proposals/CHANGE.json
# 打开本地审阅与标注工作台（默认 127.0.0.1:8765，3 小时后自动关闭；支持 --port / --ttl / REPOCITE_REVIEW_PORT / REPOCITE_REVIEW_TTL_SECONDS）
repocite review --run RUN --open
# Agent 读取人工批注与打回意见进行修改
repocite feedback --run RUN --format md
# 用户审阅 .diff 与 .review.md，自行 git apply、commit、push，并按需更新远端元信息
repocite evaluate --run RUN --commit SHA --runner codex
repocite report --run RUN --open
```

默认建议 4–5 个意图 × 3 条自然表达；每个意图恰好一个代表查询。
小规模试跑也支持。每条查询测一次，每条代表查询额外测一次；`--repeats 0` 关闭额外重复。
查询含项目名、组织/作者名、URL 或 `init --forbid BRAND` 词汇时禁止冻结。
若项目名是通用词，可在初始化时加 `--ambiguous-name`；未被明确仓库身份或主来源佐证的
单独名称提及保留 unknown。该声明固定在运行快照中。
`queries freeze --yes` 用于已审阅清单的非交互确认。冻结后修改查询需要新建 run。

每个 Runner 的基线独立，同一 run 可顺次使用多个 Runner；不混算结果。
再次运行 `measure` 不会覆盖该 Runner 的基线；中断后使用：

```bash
repocite resume --run RUN --batch BATCH
repocite evaluate --run RUN --runner codex --recheck --intents intent_1
```

运行失败返回非零退出码，成功调用不可覆盖；失败尝试的原始输出保留。
已成功落盘但尚未提交数据库的调用，可在恢复时补回台账，不再运行子进程。
报告、缺口分析和版本探针读取已有 raw 文件时会复核审计哈希；证据被修改后会停止处理。
补丁校验也检查白名单 Markdown 文件之间的相对链接、章节锚点和引用式链接，避免多文件编辑
破坏原本可用的链接；已有坏链接不会被当作本轮新增错误。

## Runner 配置与隔离

预设为 `codex`、`claude`、`gemini`、`manual`。模板随已安装 CLI 版本可调整，覆盖顺序为
内置 → `~/.repocite/runners.toml` → 项目 `.repocite/runners.toml` → `--config PATH`。
可用 `REPOCITE_CONFIG_HOME` 更改用户配置目录。完整示例见 `examples/runners.toml`。

```toml
[runners.custom]
kind = "cli"
command = ["/usr/local/bin/my-search-agent", "--prompt-file", "{prompt_file}"]
parser = "strict_json"
timeout_seconds = 120
concurrency = 2
```

命令为参数数组，使用 `shell=False`；支持 `{query}`、`{prompt}`、`{prompt_file}`。
自定义脚本需位于目标仓库之外。标准结果包括 `answer`、`searched`（true/false/null）、
`sources`（URL 字符串或含 `url`、`visible_rank`、可选 `title` 的对象）。来源列表未完整暴露时
可设置 `sources_complete: false`，缺失目标将保留 unknown。Markdown 只能确认可见链接，
不能证明联网；`doctor` 仅在观测到真实搜索工具活动及来源时通过。

每题都在仓库外创建独立临时工作目录和进程，临时 HOME 只复制已知认证文件，不复制全局
Agent 指令、历史、项目配置、MCP、插件或 hooks。环境只保留认证、代理、证书和必要系统变量；
可用 `pass_env` 增补非项目变量，Git/项目路径/历史指针等受保护变量不能增补。
Codex 预设开启实时搜索、ephemeral、忽略用户配置和规则，并使用只读沙箱。
使用自定义提供商时请通过环境变量或审阅后的命令参数配置，不会复制整个用户 config。

这是防止意外上下文污染的进程、目录和配置隔离，**不是操作系统级文件访问封锁**。
自定义或恶意 Runner 仍可能主动访问绝对路径；测不可信 Runner 时应使用容器或额外 OS 沙箱。
每种 CLI 的认证方式及联网可见性不同，版本升级后应重新执行 doctor。

## 手工盲测

```bash
repocite measure --run RUN --runner manual --export /tmp/blind_pack.json
# 逐个将 /tmp/blind_pack_tasks/ 中的任务交给独立、干净的会话
repocite import-results --run RUN --batch BATCH --file /tmp/blind_results.json
```

不要将整个任务包放入一次会话。包和逐题文件不含目标身份、仓库路径或历史结果。
重新导出同一路径时，会清理上次清单中未被用户编辑的任务文件，再只写入未完成题目。
已被手工修改的任务文件会被保留，并要求选择新的导出路径。
每个结果必须匹配计划中的 `call_id` 与原查询，保留完整 `raw_output`；
格式见 `examples/manual-results.json`。手工会话隔离与检索活动由执行者保证，CLI 无法独立证明。
可配置多个 `kind = "manual"` 的命名 Runner，用于区分不同网页版产品。

手工 evaluate 先导出软探针，导入后再次 evaluate 并传 `--probe-batch BATCH`；
后测包再按相同方式导入。`resume --export PATH` 可重新导出未完成任务。

## 发布核验与报告解释

`evaluate` 验证指定 SHA 位于公开默认分支、提交与当前源站文档均匹配已验证补丁的预期哈希。
元信息改写可用 `--metadata-updated` 请求远端实值校验；仅元信息提案必须加此参数。
源站校验失败或未知都会停止，`--force-eval` 不会绕过源站校验。

从真实新增文本选择 1–2 条短语做目标可见的版本探针，探针与盲测分开。
`new_observed` 进入全量后测；`old_observed` 延后；`unknown` 不代表确认未收录。
非交互环境默认延后，可显式选择 `--decision defer|affected|full`；`--force-eval`
覆盖软探针等待。局部后测和跨时间 recheck 在报告中独立记录。

报告保存于 `.repocite/RUN/reports/`，含静态 HTML、CSV、JSON。按 Runner、意图和查询列出
主来源命中、正文引用和项目名提及，另列 Issue/PR/Wiki 等相关页面、失败、未搜索、unknown、
耗时及采集时间。URL 按域名及 owner/repo 边界匹配，不用项目名子串判断归属。
官方文档仅按测量前声明的域名及路径前缀匹配。
CSV 通过 `comparison_phase` 区分基线、发布后与跨时间 recheck，补测使用独立的
`recheck_*` 字段，不替换或混入完整发布后观测。

标准结论只有“本轮观察到改善 / 结果混合 / 观察到退步 / 证据不足或观测未完备”。
完整同口径前后观测且全部能证明联网时才判断方向；无变化归为结果混合。
局部后测、失败、未知联网状态和缺少后测会得到证据不足。报告不宣称统计显著性或因果收益。
事实校验只证明引文存在；声明是否被原文支持仍需 Agent 和维护者审阅。

## 开发与验收

```bash
uv sync --locked --dev
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv build
repocite schemas --output .repocite/schemas
```

SQLite 使用六张核心表，额外记录冻结集、Prompt、Runner 配置的哈希和计划信息；
查询主键为 `(run_id, query_id)`，允许不同 run 复用自然的查询 ID。
SQLite 触发器保护冻结查询、已成功观测及 append-only 审计日志。
`.repocite/` 应加入目标仓库 `.gitignore`。本地台账用于追溯，不是防管理员篡改的密码学账本。

详细输入示例见 [examples](examples/)，开发验收记录见 [docs/validation.md](docs/validation.md)。
真实基线和发布后测需要可联网的已登录 Runner、维护者批准并发布的实际改动；离线测试结果
不可充当真实引用改善证据。
