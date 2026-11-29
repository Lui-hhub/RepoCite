# RepoCite

[English](README.md) · **简体中文**

RepoCite 是一个面向公开 GitHub 仓库的**开源本地 CLI 与 Agent 协作工作区**：用于隔离盲测 AI 编程助手（`codex` / `claude` / `gemini`）是否能检索、推荐并引用你的仓库，诊断 README 与 GitHub 元信息中缺失的真实搜索词，并对照低 Star 同类竞品生成有源码事实依据的文档与元信息改写提案（支持编辑现有文档及新建如 `README.zh-CN.md` 的多语言文档，无需额外 Search API Key）。

**分工定位（Human + Coding Agent）：**
- **人类维护者**：只负责**在聊天框提需求**、在**本地网页审阅台（`http://127.0.0.1:8765/`）划选批注与拍板**、以及**确认发布改写**——日常使用无需手敲子命令。
- **Coding Agent**：全权调用 `repocite` CLI（读源码、提炼事实、起草并检查查询、跑隔离盲测、拉取低 Star 竞品、生成提案与 `.diff`、启动本地审阅台并按你的批注返工）。全部 Agent 操作规范见 [SKILL.md](src/repocite/skill/SKILL.md)。

---

## 1. 安装、更新与卸载（极简命令）

> **RepoCite 本身不需要 `git clone` 到本地即可使用**；仅当你要测量/优化某个目标仓库时，那个**目标仓库**需要在本地有 Git 克隆。

1. **普通使用者（免 `git clone`，直接安装/更新）**：
   ```bash
   # 安装
   uv tool install git+https://github.com/Lui-hhub/RepoCite
   repocite skill install --global

   # 更新
   uv tool upgrade repocite && repocite skill install --global --force
   ```
2. **本地开发模式（已 `git clone` 本仓库源码时）**：
   ```bash
   ./install.sh
   ```
   - 脚本会自动完成**可编辑安装（`-e`）**并将全局技能 `~/.agents/skills/repocite/SKILL.md` **软链**到本仓库源码。
   - 平时修改代码、`SKILL.md` 或 `git pull` 拉取更新，**均实时生效，无需重跑**；仅当 `pyproject.toml` 依赖变化时重跑一次 `./install.sh`。
3. **彻底卸载（一条命令）**：
   ```bash
   repocite uninstall
   ```
   会自动停止后台审阅台、清理全局 Skill（`~/.agents/skills/repocite`）、清理全局配置（`~/.repocite`，可加 `--keep-config` 保留自定义 `runners.toml`）并卸载全局 CLI 工具。
   > **可选手动清理**：由于 RepoCite 不集中记录你测过哪些目标仓库，各目标仓库本地生成的实验台账不会自动删除（不影响仓库源码），如需清理请按需手动执行：
   > ```bash
   > rm -rf /path/to/target-repo/.repocite
   > ```
4. **确认本地 Agent 与目标仓库**：确保至少有一个本地 Coding Agent（如 `codex`、`claude` 或 `gemini`）已登录且可联网搜索（无需额外 Search API Key）；被测量的目标仓库需已有初始 commit 且工作区干净，并将 `.repocite/` 加入其 `.gitignore`。

---

## 2. 人类日常协作流程（支持两种模式）

在你要优化的**目标仓库目录**打开 Coding Agent，全程通过聊天与本地审阅台完成。你可以选择：
- **Human-in-the-Loop 模式（默认，`hitl`）**：查询集、竞品与改写提案每一步都经过你在审阅台确认或批注，适合精细打磨。
- **快速模式（`fast`）**：在聊天中指定“用快速模式”，Agent 会全程自主完成查询生成、基线盲测、竞品分析并直接产出提案与审阅台供你最终拍板，中间不打断。

### 第 1 步：向 Agent 下达测试需求（可附 1–2 句目标查询）
在聊天框里用大白话告诉 Agent 你希望用户通过什么问题搜到你的仓库（可选但强烈推荐）：
> “用 repocite 测一下这个仓库。我想解决的问题类似：‘有没有能让我的 GitHub 仓库更容易被 AI 检索到的工具？’（或指定快速模式 / 语言偏好）。”

- 在 **Human-in-the-Loop 模式**下，Agent 会把你的初始目标查询作为口吻锚点，生成更多接地气的测试问题并拉起审阅台；
- 在 **快速模式**下，即使不给初始查询，Agent 也会自主提炼定位并直接推进到第 3 步的提案与审阅台。

### 第 2 步：在审阅台确认查询集
点开 Agent 发给你的本地审阅台地址（默认 `http://127.0.0.1:8765/`）：
- 查看查询类型分布（工具发现/对比 vs How-to 教程）与规则告警；
- 可以直接划选任意段落添加批注，或点击**通过 / 要求修改 / 打回重做**；
- 若有修改意见，点右上角**“复制给 Agent 的返工指令”**发回聊天框；若没问题，在聊天框回复 **“查询集确认，开始跑盲测基线”**。

### 第 3 步：看低 Star 竞品与提案，在审阅台批注或打回
基线测完后，让 Agent 拉取竞品并起草改写提案：
> “查看缺口与低 Star 竞品，结合缺失检索词生成文档和 GitHub 元信息改写提案，刷新审阅台。”

重新刷新审阅台即可直接看到：
- **检索漏斗与词项缺口**：Agent 实际发出的搜索词 vs 你当前文档缺失的关键词；
- **低 Star 高参考竞品**：按 Stars 过滤排名靠前的小仓库，查看它们的 `description`、`topics` 与结构，可一键点击批注或排除；
- **GitHub 元信息对照表**：远端当前 `description` / `topics` 与提案建议值并行展示（附可参考的 `gh repo edit` 命令）；
- **文档修改理由与 Unified Diff**：绿色/红色高亮展示所有改动及依据。

对不满意的理由、文案或竞品参考，**直接划选添加批注或点“打回重做”**，然后让 Agent 读取反馈修订。

### 第 4 步：确认并发布改动
审阅通过后，由你审阅最终 `.diff` 并自行完成发布（或明确授权 Agent 执行）：
1. 应用补丁并推送到 GitHub 默认分支（`git apply` → `git commit` → `git push`）；
2. 若采纳了 `description` / `topics` 建议，同步更新 GitHub 仓库主页的 About 元信息。

### 第 5 步：等待收录后复测并看报告
搜索引擎抓新版本需要时间（新仓或大改通常需数天至数周，刚 push 就复测容易仍是 `0/N`）：
- 过几天让 Agent 执行发布后评估与版本探针（如果更新了 GitHub About，告诉 Agent 一并核对远端元信息）；
- 最后点开 Agent 打开的静态 HTML 报告，查看每个 Runner、每个意图的**基线 → 发布后**对照结果与四种标准结论：
  - **本轮观察到改善** / **结果混合** / **观察到退步** / **证据不足或观测未完备**。

---

## 3. 本地审阅台默认行为与可配置项

- **默认地址与端口**：`http://127.0.0.1:8765/`（可通过环境变量 `REPOCITE_REVIEW_PORT` 更改）。
- **自动关闭时限（TTL）**：默认启动 **3 小时（10800 秒）**后自动退出释放端口，无需人工手动关闭（可通过环境变量 `REPOCITE_REVIEW_TTL_SECONDS` 调整，设为 `0` 关闭自动退出）。
- **自动接管旧实例**：3 小时内如果你切换了新 run 或另一个仓库，Agent 再次启动 `8765` 审阅台时会自动关闭上一个 RepoCite 实例并无缝接管端口。

---

## 4. 隔离边界、手工盲测与报告约束

- **进程与目录隔离**：每条盲测查询都在目标仓库之外新建独立临时目录和子进程，临时 `HOME` 仅拷贝已知认证文件，不带入全局指令、历史、MCP、插件或 hooks（这是防止意外上下文污染的隔离，**不是 OS 级沙箱**）。
- **手工盲测（网页端产品）**：若想测网页版 AI，可让 Agent 导出逐题任务包，你再**逐题粘贴到各自独立的新建无痕/干净对话**中，将完整输出交给 Agent 导回（不要把整个任务包粘进同一个对话）。
- **克制结论**：只有当同一 Runner 的完整前后观测全部确认联网且同口径可比时才判断方向；出现失败、未搜索、`unknown` 或局部复测时固定归为“证据不足或观测未完备”；本工具不宣称统计显著性或保证排名提升。

---

## 5. 开发与自检（仓库维护者）

```bash
uv sync --locked --dev
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv build
```

- 完整示例输入见 [examples/](examples/)，设计规范与验收记录见 [docs/validation.md](docs/validation.md) 与 [docs/spec.md](docs/spec.md)。
- 全部 Agent CLI 指令与调用协议见 [src/repocite/skill/SKILL.md](src/repocite/skill/SKILL.md)。
