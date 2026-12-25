# agents/ — 角色说明与技能的唯一来源

| 目录 | 内容 |
|---|---|
| `agents/roles/<role>/AGENTS.md` | 角色说明母本: 你是谁、负责什么、红线、交付物。占位由 `tools/aipos_cli/charter_render.py` 填值; 红线条文来自 `schema/roles.schema.json` 的 `rule_registry` |
| `agents/skills/<name>/` | 技能母本, 原样分发 |
| `agents/harness/pi/` | pi 适配物(扩展) |

哪个角色装哪些, 只看 `schema/distribution.schema.json` 的 `distributions[]`。工位用 `lybra sync` 拉取, 工位里的副本是生成物, 不要改。

写这些文件时:

- 只写目标、边界、红线和交付物, 模型自己能判断的不教。同一件事只在一处说。
- 不写卡号和事故经过。硬规则的来由与执行它的代码写在 `rule_registry`。
- 本卡的实际取值(路径、命令、基线)由开工材料给出, 不写进角色说明。命令用法写进命令自己的 `--help`(`schema/verbs.schema.json` 的 `cli_help_notes`)。
- 长度建议见 `schema/roles.schema.json` 的 `charter_size_guard.suggested_max_chars`。
