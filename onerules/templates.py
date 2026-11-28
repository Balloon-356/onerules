"""Starter templates and approved macro rule blocks for onerules."""

GLOBAL_ONERULES_SNIPPET = """## 多 Agent 配置统一管理（onerules）

本机同时使用 Claude Code、Codex、Antigravity，为避免各家规则、skills、agents 各自为政，采用 `onerules` 统一管理，核心思路如下：

- **单一真源、两层组织**：全局通用配置与各目录定制配置统一收口在 `~/.onerules/`（全局层 + 项目层），一套内容同时服务所有 Agent。
- **单向分发、隔离真源**：由 `onerules` 将真源单向复制（及必要的格式适配）到各工具与目标目录，绝不反向改写 `~/.onerules/`。
- **允许差异、人工裁决**：目标目录的副本允许局部演进，不强制实时一致；需长期沉淀或跨 Agent 生效的变更应回真源维护后同步，同步冲突由用户决定。

需要新增/修改托管配置、了解具体目录映射或命令用法时，查阅 `~/onerules/README.md` 或运行 `onerules --help`。"""

DEFAULT_GLOBAL_RULES = f"""# Global Agent Rules

{GLOBAL_ONERULES_SNIPPET}
"""


def project_rules_template(project_id: str, project_path: str) -> str:
    """Return starter AGENTS.md content for a newly registered project."""
    return (
        f"# Project Rules: {project_id}\n\n"
        f"<!-- Target directory: {project_path} -->\n\n"
        "Add project-specific instructions for Claude Code, Codex, and Antigravity here.\n"
    )
