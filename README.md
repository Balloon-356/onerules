# onerules

[![CI](https://github.com/Balloon-356/onerules/actions/workflows/ci.yml/badge.svg)](https://github.com/Balloon-356/onerules/actions/workflows/ci.yml)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)
![Zero Dependencies](https://img.shields.io/badge/dependencies-zero%20(stdlib%20only)-brightgreen.svg)
[![License: MIT](https://img.shields.io/badge/license-MIT-yellow.svg)](LICENSE)

> 面向 **Claude Code**、**Codex CLI** 与 **Antigravity (`agy`)** 的单向、单一真源配置分发工具（Python 标准库零依赖）。

`onerules` 将全局与项目级的 **Rules（指令规则）**、**统一资产库（Skills / Agents）** 与 **按作用域自选装配（支持目标别名）** 统一收口在私有真源目录 `~/.onerules/` 中，通过**严格单向复制与必要的格式适配**分发到各工具的目标位置，同时允许目标副本保留局部差异并在冲突时交由用户裁决。

---

## 核心理念

- **单一真源、统一资产库、按需装配**：Skill 与 Agent 统一存放在 `~/.onerules/skills/` 与 `~/.onerules/agents/` 资产库中，`global` 与各 `projects/<id>` 在 `manifest.json` 中按需声明挂载，支持用 `{"source": "...", "as": "..."}` 为目标目录指定别名（同时也完全兼容 `v0.1` 的目录局部 `skills_dir` / `agents_dir`）。
- **单向分发、隔离真源**：`sync` 仅从 `~/.onerules/` 单向写入各工具目标目录，别名改写仅在内存中生成目标字节流，绝不反向改写真源。
- **允许差异、人工裁决**：目标文件始终保持普通可写权限（绝不 `chmod a-w`）。若目标文件与 `.state.json` 记录的 SHA-256 不一致或属于未纳管文件，默认报告 `CONFLICT` 并跳过，由用户通过 `diff` 检查或 `--force` 覆盖。
- **可视化装配总览**：每次非 dry-run `sync` 后自动刷新 `~/.onerules/SKILLS.md`（或通过 `onerules catalog` 手动生成），一目了然查看各目录装配矩阵与备用 Skills。
- **零侵入与安全边界**：
  - 绝不修改目标仓库的 `.git/`、`.gitignore` 或 `.git/info/exclude`。
  - 绝不跟随目标位置的符号链接（或经由符号链接父目录）进行读写与清理（默认报 `CONFLICT`）。
  - 同步 `skills/` 时仅操作具体 `<skill_name>/` 子目录，绝不清理 `.system`、`.trash` 等同级目录；执行 `adopt-global --include-skills` / `adopt --include-skills` 时会自动忽略不含 `SKILL.md` 的内部目录（如 Claude 的 `synced/`）。

---

## 架构总览

```mermaid
flowchart LR
    subgraph Vault["私有真源 (~/.onerules/)"]
        M["manifest.json"]
        S[".state.json (SHA-256)"]
        L["统一资产库<br/>skills/ · agents/"]
        G["global/<br/>AGENTS.md (+ 挂载清单)"]
        P["projects/&lt;id&gt;/<br/>AGENTS.md (+ 挂载清单)"]
        C["SKILLS.md (装配总览)"]
    end

    L -->|"按需装配 / 别名改写"| G
    L -->|"按需装配 / 别名改写"| P
    G -->|"单向复制"| GC["Claude (~/.claude/)"]
    G -->|"单向复制 / TOML 编译"| GX["Codex (~/.codex/)"]
    G -->|"单向复制"| GA["Antigravity (~/.gemini/)"]

    P -->|"单向复制"| PC["Project .claude/ & CLAUDE.md"]
    P -->|"单向复制 / TOML 编译"| PX["Project .codex/ & AGENTS.md"]
    P -->|"单向复制"| PA["Project .agents/ & AGENTS.md"]
```

### 真源目录结构

```text
~/.onerules/
├── manifest.json             # 清单：启用工具、资产库路径、全局与各项目规则及挂载声明
├── .state.json               # 已分发目标文件的 SHA-256 与来源追踪
├── SKILLS.md                 # 自动生成的可视化 Skills 装配总览（matrix + 清单 + 备用）
├── backups/                  # adopt / adopt-global 自动生成的带时间戳备份
├── skills/<skill_name>/      # 统一 Skill 资产库
├── agents/<agent>.md         # 统一 Agent 资产库（Markdown + YAML frontmatter）
├── global/
│   ├── AGENTS.md             # 全局规则
│   ├── skills/               # （可选）全局局部 skills
│   └── agents/               # （可选）全局局部 agents
└── projects/
    └── <project_id>/
        ├── AGENTS.md         # 项目规则
        ├── skills/           # （可选）项目局部 skills
        └── agents/           # （可选）项目局部 agents
```

---

## 统一资产库与别名装配

在 `manifest.json` 中（保持 `"version": 1` 向后兼容）：

```json
{
  "version": 1,
  "tools": ["claude", "codex", "antigravity"],
  "skills_library": "skills",
  "agents_library": "agents",
  "global": {
    "rules": "global/AGENTS.md",
    "skills": [
      "projtool-bootstrap",
      {"source": "steward-progress", "as": "progress"}
    ],
    "agents": [
      "reviewer",
      {"source": "code-auditor", "as": "auditor"}
    ]
  },
  "projects": {
    "my-app": {
      "path": "~/my-app",
      "rules": "projects/my-app/AGENTS.md",
      "skills": [
        "ros-env",
        {"source": "project-progress", "as": "progress"}
      ],
      "agents": []
    }
  }
}
```

- **别名规则**：
  - 使用 `{"source": "steward-progress", "as": "progress"}` 时，目标目录落地名称为 `progress`（如 `~/.claude/skills/progress/`），且会在内存中将 `SKILL.md` 的 YAML frontmatter `name:` 重写为 `progress`（无 `name:` 时在 frontmatter 顶部插入），**绝不修改真源库文件**。
  - Agent 别名同样在内存中将 Claude/Antigravity `.md` 的 `name:` 改写为别名，并为 Codex 编译出 `name = "<alias>"` 的 `<alias>.toml`。
- **冲突保护**：同一作用域内不允许重复的挂载目标名；若某作用域的 `skills_dir` / `agents_dir` 存在与挂载目标名相同的局部资产，会在规划阶段直接报错提示，避免互相覆盖。

---

## 目标目录映射

### 全局层（`global`）

| 配置类型 | 真源来源 | Claude Code | Codex CLI | Antigravity |
| :--- | :--- | :--- | :--- | :--- |
| **Rules** | `global/AGENTS.md` | `~/.claude/CLAUDE.md` | `~/.codex/AGENTS.md` | `~/.gemini/AGENTS.md` |
| **Skills** | `skills/<src>/` (或 `global/skills/`) | `~/.claude/skills/<target>/` | `~/.codex/skills/<target>/` | `~/.gemini/config/skills/<target>/` |
| **Agents** | `agents/<src>.md` (或 `global/agents/`) | `~/.claude/agents/<target>.md` | `~/.codex/agents/<target>.toml` *(编译)* | `~/.gemini/config/agents/<target>.md` |

### 项目层（`projects.<id>` -> `<path>`）

| 配置类型 | 真源来源 | Claude Code | Codex CLI | Antigravity |
| :--- | :--- | :--- | :--- | :--- |
| **Rules** | `projects/<id>/AGENTS.md` | `<path>/CLAUDE.md` | `<path>/AGENTS.md` | `<path>/AGENTS.md` |
| **Skills** | `skills/<src>/` (或 `projects/<id>/skills/`) | `<path>/.claude/skills/<target>/` | `<path>/.agents/skills/<target>/` | `<path>/.agents/skills/<target>/` |
| **Agents** | `agents/<src>.md` (或 `projects/<id>/agents/`) | `<path>/.claude/agents/<target>.md` | `<path>/.codex/agents/<target>.toml` *(编译)* | `<path>/.agents/agents/<target>.md` |

> 说明：Codex 与 Antigravity 在项目层共用的 `<path>/AGENTS.md` 与 `<path>/.agents/skills/<target>/` 会在同步计划中自动去重，仅写入一次并同时标记所属工具。同步 Skills 时会自动跳过 `.DS_Store`、`__pycache__` 与 `*.pyc`，并保留可执行文件权限位。

---

## Subagent 编译规则（`agents/*.md` -> Codex `.toml`）

真源中的 `agents/<name>.md` 采用标准 Markdown + YAML frontmatter：

```markdown
---
name: reviewer
description: Focused code reviewer
model: claude-sonnet-4-5
codex:
  model: gpt-5.3-codex
  model_reasoning_effort: high
---

Review changes carefully and report concrete bugs first.
```

- **Claude Code / Antigravity**：原样复制 `.md` 文件（若通过别名挂载，仅在内存中重写 `name:`）。
- **Codex CLI**：自动编译为 `<target>.toml`（包含 `name`、`description`、`developer_instructions`）：
  - 顶层 `model`（常为 Claude 专属模型名）**不会**转发给 Codex。
  - 仅当 frontmatter 中显式配置了 `codex:` 子块（如 `codex.model`、`codex.model_reasoning_effort`）时才写入对应字段。

---

## 安装与快速开始

需要 **Python >= 3.10**，无任何第三方运行时依赖。

### 安装方式

```bash
# 方式 1：使用 pip 直接从 GitHub 安装
pip install git+https://github.com/Balloon-356/onerules.git

# 方式 2：使用 uv 全局安装为命令行工具
uv tool install git+https://github.com/Balloon-356/onerules.git

# 方式 3：本地开发 / 离线可编辑安装
git clone https://github.com/Balloon-356/onerules.git
cd onerules
pip install --no-build-isolation -e .
```

### 快速上手

```bash
# 1. 初始化真源目录 ~/.onerules/（含统一库 skills/ 与 agents/）
onerules init

# 2a. 从已有配置导入到统一库并自动挂载
# （--include-skills 会自动跳过无 SKILL.md 的内部目录，如 Claude 的 synced/）
onerules adopt-global --include-skills --include-agents --library --append-snippet
onerules adopt ~/workspace/my-app --include-skills --include-agents --library

# 2b. 或在统一库中维护 skill 后按需挂载 / 设别名
onerules mount my-app project-progress --as progress
onerules unmount my-app old-skill

# 3. 预览并执行单向同步（自动刷新 ~/.onerules/SKILLS.md）
onerules sync --dry-run
onerules sync

# 4. 单独刷新装配总览 / 生成离线 HTML 看板 / 查看只读状态与差异
onerules catalog
onerules catalog --format html
onerules status
onerules diff
```

可通过 `--vault PATH` 或环境变量 `ONERULES_HOME` 覆盖真源目录位置（工具目标路径始终解析在当前用户主目录下）。

---

## CLI 命令参考

全局选项：`--vault PATH`（优先级高于 `ONERULES_HOME` 与默认 `~/.onerules`）。

| 命令 | 说明 | 常用选项 |
| :--- | :--- | :--- |
| `onerules init` | 初始化真源目录、`skills/`、`agents/`、`manifest.json` 与默认 `global/AGENTS.md` | `--vault PATH` |
| `onerules add <dir>` | 将 `<dir>` 注册到 `manifest.json` 并生成初始 `AGENTS.md`（若不存在） | `--name ID` |
| `onerules adopt-global` | 从 `~/CLAUDE.md`（及工具目录）导入全局配置并备份到 `backups/` | `--include-skills`, `--include-agents`, `--library`, `--append-snippet`, `--remove-legacy`, `--force` |
| `onerules adopt <dir>` | 从已有项目导入规则/skills/agents 并注册（自动跳过无 `SKILL.md` 的非 skill 目录） | `--name ID`, `--from auto\|agents\|claude`, `--include-skills`, `--include-agents`, `--library`, `--force` |
| `onerules mount <scope> <name>` | 从统一库挂载 Skill 或 Agent 到指定作用域（支持 `--as` 别名） | `--kind skill\|agent`, `--as ALIAS` |
| `onerules unmount <scope> <target>` | 从指定作用域卸载已挂载的 Skill 或 Agent | `--kind skill\|agent` |
| `onerules catalog` | 生成可视化装配总览 `~/.onerules/SKILLS.md` 与/或离线只读 HTML 资产看板 `~/.onerules/DASHBOARD.html` | `--format md\|html\|both`, `--output PATH` |
| `onerules sync` | 执行单向分发同步并刷新 `SKILLS.md` | `--dry-run`, `--force`, `--prune`, `--scope global\|<id>`, `--no-catalog` |
| `onerules diff` | 输出与真源存在差异的目标文件 unified diff | `--scope global\|<id>` |
| `onerules status` | 只读检查各作用域同步状态、规则体积上限及继承冲突风险 | `--scope global\|<id>` |
| `onerules detach <id>` | 从 `manifest.json` 移除项目注册（保留真源目录内文件作为备份） | `--clean`, `--force` |

### 冲突语义与退出码

- `CREATE`：目标文件不存在，直接写入。
- `UP_TO_DATE`：目标文件 SHA-256 与真源一致，跳过（确保 `.state.json` 已登记）。
- `UPDATE`：真源已更新且目标文件自上次同步后未被本地修改（`sha256(dst) == prev_sha256`），安全覆盖。
- `CONFLICT`：目标文件被本地修改、属于未纳管历史文件、目标是符号链接或位于符号链接父目录下。默认跳过不覆盖；传入 `--force` 可覆盖常规冲突（符号链接父目录仍拒绝写入）。
- `--prune`：清理 `.state.json` 中已不再属于当前同步计划的目标文件（如卸载后的副本）；若文件已被本地修改则报 `PRUNE_CONFLICT` 并跳过（除非 `--force`）。
- **退出码**：
  - `0`：正常完成（`status` 中的 `drift` 与诊断告警仅作提示，也返回 `0`）。
  - `1`：配置校验失败或运行时错误（如清单缺失、路径越界、挂载源缺失、`adopt` 规则冲突、空 `--vault` 等）。
  - `2`：`sync` 期间存在被跳过的 `CONFLICT` / `PRUNE_CONFLICT`，或 CLI 参数语法错误（`argparse` 默认行为）。

### `status` 诊断项

- **单文件体积告警**：任一 `AGENTS.md` 超过 `24,000` 字节（Antigravity 上限）。
- **合并体积告警**：`global + (同仓库祖先项目) + project` 规则总计超过 `32,768` 字节（Codex 默认 `project_doc_max_bytes` 上限）。
- **遗留 `~/CLAUDE.md` 告警**：检测到 `~/CLAUDE.md` 存在时提示 Claude Code 可能与 `~/.claude/CLAUDE.md` 重复加载。
- **非共享 Git 仓库嵌套目录告警**：当两个已注册项目存在祖先-后代路径关系且不在同一 Git 仓库内时，提示 Claude 与 Codex 的规则继承边界差异。

---

## 开发与测试

项目仅使用 Python 标准库内置的 `unittest`，无需额外测试依赖：

```bash
python3 -m py_compile onerules/*.py
python3 -m unittest discover -s tests -v
```

架构核心不变量与开发协作规范请参阅 [AGENTS.md](AGENTS.md)，版本变更记录请参阅 [CHANGELOG.md](CHANGELOG.md)。

---

## License

[MIT](LICENSE) © 2026
