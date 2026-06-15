# Codex Provider History Repair

[English](README.md) | [简体中文](README.zh-CN.md)

Repair missing Codex Desktop conversation history after changing the active
provider or `model_provider`.

Codex Desktop filters visible threads by the current provider. If you switch
from `openai` to a custom provider, or from a custom provider back to `openai`,
older conversations can appear to disappear even though their files and database
rows still exist. This project provides a Codex skill and a standalone repair
script that synchronize the provider metadata used by Codex Desktop.

## What It Fixes

The repair updates only user-visible main thread metadata:

- `state_5.sqlite`: `threads.model_provider`
- rollout JSONL first line: `session_meta.payload.model_provider`
- `session_index.jsonl`: user main thread index
- `.codex-global-state.json`: workspace and projectless thread hints, when present

It does not rewrite chat body content.

## Repository Layout

```text
.
+-- SKILL.md
+-- agents/
|   +-- openai.yaml
+-- scripts/
    +-- repair_codex_provider_history.py
```

- `SKILL.md` contains the Codex skill instructions.
- `scripts/repair_codex_provider_history.py` is the repair utility.
- `agents/openai.yaml` provides display metadata for the Codex skill.

## Requirements

- Python 3.9 or newer
- A local Codex Desktop data directory, usually:
  - Windows: `C:\Users\<you>\.codex`
  - macOS/Linux: `~/.codex`

The script uses only Python standard library modules.

## Install as a Codex Skill

Clone this repository into your Codex skills directory:

```powershell
git clone https://github.com/Departure-love/codex-provider-history-repair.git C:\Users\<you>\.codex\skills\codex-provider-history-repair
```

Restart Codex Desktop or reload skills, then ask Codex to repair provider
history using the `codex-provider-history-repair` skill.

## Run Manually

Always start with a dry run:

```powershell
python .\scripts\repair_codex_provider_history.py --codex-home C:\Users\<you>\.codex
```

If the target provider and counts look correct, apply the repair:

```powershell
python .\scripts\repair_codex_provider_history.py --codex-home C:\Users\<you>\.codex --apply
```

You can force the target provider when needed:

```powershell
python .\scripts\repair_codex_provider_history.py --codex-home C:\Users\<you>\.codex --target-provider openai --apply
```

## Safety Behavior

When run with `--apply`, the script creates a timestamped backup under:

```text
<codex-home>/thread_restore_backups/
```

The backup includes:

- `state_5.sqlite`
- `state_5.sqlite-wal`, when present
- `state_5.sqlite-shm`, when present
- `session_index.jsonl`
- `.codex-global-state.json`, when present
- original rollout first lines before provider migration

The script targets only non-archived user main threads:

```sql
archived = 0
and source in ('vscode', 'cli')
and (thread_source is null or thread_source = 'user')
```

Subagents, reviewer threads, guardian threads, internal helper threads, and
archived sessions are intentionally left alone.

## Verify the Repair

After applying, restart Codex Desktop and confirm old conversations are visible.

You can also inspect the provider distribution directly:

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

Expected result: user main threads should be grouped under the current provider.

## Common Failure Mode

If `session_index.jsonl` looks correct but Codex Desktop still shows only newer
threads, provider synchronization is incomplete. Recheck both:

- `threads.model_provider` in `state_5.sqlite`
- `session_meta.payload.model_provider` on the first line of each rollout JSONL

Both must match the active provider for those threads to appear.

## Notes

This is an unofficial utility for local Codex Desktop data repair. Review the
dry-run output before applying changes, and keep the generated backup until you
have verified that your history is visible again.
