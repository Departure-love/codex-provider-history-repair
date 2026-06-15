# Codex Provider History Repair

[English](README.md) | [简体中文](README.zh-CN.md)

修复在切换 Codex Desktop 的 provider 或 `model_provider` 之后，历史会话看起来“消失”的问题。

Codex Desktop 会按当前 provider 过滤可见会话。比如你从 `openai` 切到自定义 provider，或者从自定义 provider 切回 `openai`，旧会话可能不再出现在列表里，但对应的数据库记录和 rollout 文件通常还在本地。这个项目提供一个 Codex skill 和一个独立修复脚本，用来同步 Codex Desktop 依赖的 provider 元数据。

## 修复范围

脚本只更新用户可见的主会话元数据：

- `state_5.sqlite`：`threads.model_provider`
- rollout JSONL 第一行：`session_meta.payload.model_provider`
- `session_index.jsonl`：用户主会话索引
- `.codex-global-state.json`：工作区和 projectless 会话提示信息，如果文件存在

它不会改写聊天正文内容。

## 仓库结构

```text
.
+-- SKILL.md
+-- agents/
|   +-- openai.yaml
+-- scripts/
    +-- repair_codex_provider_history.py
```

- `SKILL.md` 是 Codex skill 的操作说明。
- `scripts/repair_codex_provider_history.py` 是实际修复工具。
- `agents/openai.yaml` 提供 Codex skill 的显示信息。

## 环境要求

- Python 3.9 或更新版本
- 本地 Codex Desktop 数据目录，通常是：
  - Windows：`C:\Users\<you>\.codex`
  - macOS/Linux：`~/.codex`

脚本只使用 Python 标准库。

## 作为 Codex Skill 安装

把仓库克隆到 Codex skills 目录：

```powershell
git clone https://github.com/Departure-love/codex-provider-history-repair.git C:\Users\<you>\.codex\skills\codex-provider-history-repair
```

重启 Codex Desktop 或重新加载 skills，然后让 Codex 使用 `codex-provider-history-repair` skill 修复 provider 历史记录。

## 手动运行

一定先 dry-run：

```powershell
python .\scripts\repair_codex_provider_history.py --codex-home C:\Users\<you>\.codex
```

确认输出里的目标 provider 和会话数量无误后，再应用修复：

```powershell
python .\scripts\repair_codex_provider_history.py --codex-home C:\Users\<you>\.codex --apply
```

需要时也可以明确指定目标 provider：

```powershell
python .\scripts\repair_codex_provider_history.py --codex-home C:\Users\<you>\.codex --target-provider openai --apply
```

## 安全机制

使用 `--apply` 时，脚本会在下面的位置创建带时间戳的备份：

```text
<codex-home>/thread_restore_backups/
```

备份内容包括：

- `state_5.sqlite`
- `state_5.sqlite-wal`，如果存在
- `state_5.sqlite-shm`，如果存在
- `session_index.jsonl`
- `.codex-global-state.json`，如果存在
- provider 迁移前的 rollout 第一行原始内容

脚本只处理未归档的用户主会话：

```sql
archived = 0
and source in ('vscode', 'cli')
and (thread_source is null or thread_source = 'user')
```

subagent、reviewer、guardian、内部辅助线程以及已归档会话都会被跳过。

## 验证修复

应用修复后，重启 Codex Desktop，并确认旧会话重新出现在列表中。

也可以直接检查 provider 分布：

```powershell
@'
import json
import sqlite3

con = sqlite3.connect(r"C:\Users\<you>\.codex\state_5.sqlite")
con.row_factory = sqlite3.Row
rows = [dict(r) for r in con.execute("""
select model_provider, count(*) c
from threads
where archived=0
  and source in ('vscode','cli')
  and (thread_source is null or thread_source='user')
group by model_provider
order by model_provider
""")]
print(json.dumps(rows, ensure_ascii=False, indent=2))
con.close()
'@ | python -
```

预期结果：用户主会话应该归到当前 provider 下面。

## 常见问题

如果 `session_index.jsonl` 看起来正确，但 Codex Desktop 仍然只显示新会话，通常说明 provider 同步还不完整。请重点检查：

- `state_5.sqlite` 里的 `threads.model_provider`
- 每个 rollout JSONL 第一行里的 `session_meta.payload.model_provider`

这些字段都必须和当前 provider 一致，对应会话才会重新可见。

## 说明

这是一个非官方的本地 Codex Desktop 数据修复工具。应用修复前请先检查 dry-run 输出，并在确认历史会话恢复之前保留自动生成的备份。
