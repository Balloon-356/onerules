# AGENTS.md — onerules 项目设计原则与开发规范

本文档为进入本仓库的开发、测试与审查 Agent 提供项目定位、核心不变量、协作纪律与演进路线。

---

## 1. 产品定位

`onerules` 致力于沉淀并持久化一套属于用户自己的 **AI Coding Agent 偏好设置与经验资产**（规则、Skills、Subagents，及后续的 MCP 与用户偏好配置），以私有真源目录 `~/.onerules/` 为核心，通过严格单向分发跨 **Claude Code**、**Codex CLI** 与 **Antigravity (`agy`)** 同步，并天然支持跨机器迁移。

---

## 2. 架构核心不变量（不可违背）

以下六条为本项目的架构红线，任何新增功能或重构均不得违背：

1. **单一真源 + 统一资产库 + 自选装配与别名**
   - 真源唯一收口在 `~/.onerules/`（可通过 `ONERULES_HOME` 或 `--vault` 覆盖）。
   - 采用**统一资产库**（`skills/`、`agents/`）+ **两层规则与装配声明**（`global/`、`projects/<id>/`）。
   - 各作用域可按需自选装配库中的 Skill / Agent，并通过 `{"source": "<name>", "as": "<alias>"}` 以别名写入目标目录（不强求项目目录内的命名与真源库严格一致，别名重写仅在生成目标字节流时于内存中完成，绝不修改真源）。
2. **严格单向复制 / 编译（真源 → 目标）**
   - `sync` 只允许从 `~/.onerules/` 单向复制或编译（如 Codex `.toml`）到工具目标目录，绝不反向改写 `~/.onerules/` 真源。
3. **目标可写、允许差异、冲突交由用户裁决**
   - 目标文件保持普通可写权限（绝不 `chmod a-w`）。
   - 通过 `.state.json`（SHA-256）追踪上次同步状态；遇到本地漂移、未纳管文件或权限位冲突时立即暂停并报 `CONFLICT`，绝不静默覆盖（仅 `--force` 允许显式覆盖）。
4. **零第三方运行时依赖**
   - 仅使用 **Python >= 3.10** 标准库（`tomllib` 在 3.11+ 可用时用于编译后自校验）。不得引入 PyYAML、Click、Rich 等第三方依赖。
5. **零仓库侵入**
   - 绝不读取/修改目标项目的 `.git/`、`.gitignore` 或 `.git/info/exclude`（`checker.py` 对 `.git` 仅做只读 `.exists()` 边界检查）。
6. **符号链接与路径安全防护**
   - 绝不跟随目标文件或中间父目录中的符号链接进行写入、`diff` 读取或 `--prune` / `detach --clean` 删除。
   - 真源内部任何符号链接或相对路径不得越出 `vault_dir` 边界，亦不得注册与 `vault_dir` 或 `~` 重叠的项目路径。

---

## 3. 协作开发纪律

- **三权分立**：生产代码实现（`onerules/`）、独立测试设计与验证（`tests/`）、只读代码审查（Review）**必须由各自独立的 Agent 执行**，严禁在同一个 Agent 上下文中自写、自测、自审。
- `status` 与 `diff` 等只读检查命令不得产生任何磁盘写入副作用（包括不得改写 `.state.json` 或 `SKILLS.md`）。

---

## 4. 模块划分

- `onerules/paths.py`：Vault 路径解析与三家工具目标目录映射。
- `onerules/manifest.py`：`manifest.json` 校验、`AssetMount` 声明与序列化。
- `onerules/state.py`：`.state.json` 追踪与 SHA-256 工具。
- `onerules/agents_codec.py`：纯标准库 Markdown + YAML frontmatter 解析、别名重写及 Codex `.toml` 编译。
- `onerules/catalog.py`：可视化装配总览 `~/.onerules/SKILLS.md` 生成器。
- `onerules/syncer.py`：单向计划构建、冲突判定、原子写入、prune、adopt、mount/unmount 与 detach。
- `onerules/checker.py`：只读 `status` 诊断（体积上限、遗留 `~/CLAUDE.md`、跨仓库嵌套警告）。
- `onerules/cli.py`：`argparse` 命令行入口。

---

## 5. 演进路线（Roadmap）

- **`v0.1`（已完成）**：两层规则/技能/代理单向同步、Codex TOML 编译、SHA-256 冲突保护、`adopt` / `adopt-global` / `status` / `diff` / `detach`。
- **`v0.2`（当前）**：统一 Skill / Agent 库（`skills/`、`agents/`）、各目录自选装配与别名映射（`mount` / `unmount` + 内存级 frontmatter 改写）、可视化装配总览 `~/.onerules/SKILLS.md`（`catalog`）。
- **`v0.3`（规划）**：MCP 服务器统一配置与三家适配（含 Codex `config.toml` 局部键安全合并）；用户偏好 `settings` 持久化快照与单向写入（冲突交由用户裁决）。
