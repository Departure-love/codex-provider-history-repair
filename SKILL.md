---
name: codex-provider-history-repair
description: Repair Codex Desktop conversation history after changing provider/model_provider. Use when history, all-project conversations, workspace threads, projectless chats, or old Codex sessions disappear after switching provider, editing provider config, migrating from openai/cliproxyapi/custom, or when session_index.jsonl, state_5.sqlite, rollout JSONL first-line session_meta, or .codex-global-state.json need to be synchronized.
---

# Codex Provider History Repair

## Core Rule

Do not restore threads to their old provider. Codex Desktop filters visible threads by the current provider. The correct repair is to migrate user-visible main threads to the current provider and synchronize both storage layers:

- `state_5.sqlite`: `threads.model_provider`
- rollout JSONL first line: `session_meta.payload.model_provider`
- `session_index.jsonl`: user main thread index
- `.codex-global-state.json`: workspace/projectless hints when present

Always preserve chat body lines. Only edit SQLite metadata, index files, global-state mappings, and the first JSONL line of each rollout.

## Workflow

1. Inspect current state:
   - Use `codex_app.list_threads` first if available to see what the app can actually list.
   - Query `state_5.sqlite` for non-archived user main thread provider counts.
   - Check `session_index.jsonl` line count and JSON validity.

2. Identify user main threads only:
   - Include rows where `archived = 0`.
   - Include `source in ('vscode', 'cli')`.
   - Include `thread_source is null or thread_source = 'user'`.
   - Exclude subagent, guardian, reviewer, and internally spawned threads.

3. Determine the target provider:
   - Default: newest non-archived user main thread's `model_provider`.
   - If the user explicitly says the current provider, pass it with `--target-provider`.
   - Do not infer from older backup names like `provider-to-custom`; those describe past repairs, not necessarily the current provider.

4. Run the bundled script in dry-run mode:

```powershell
python C:\Users\tianle\.codex\skills\codex-provider-history-repair\scripts\repair_codex_provider_history.py --codex-home C:\Users\tianle\.codex
```

5. If the dry-run target and counts look right, apply:

```powershell
python C:\Users\tianle\.codex\skills\codex-provider-history-repair\scripts\repair_codex_provider_history.py --codex-home C:\Users\tianle\.codex --apply
```

Use an explicit provider when needed:

```powershell
python C:\Users\tianle\.codex\skills\codex-provider-history-repair\scripts\repair_codex_provider_history.py --codex-home C:\Users\tianle\.codex --target-provider openai --apply
```

6. Verify using the app layer:
   - Call `codex_app.list_threads` and confirm old threads appear.
   - Search for a known old title or thread id.
   - Read one important restored thread with `codex_app.read_thread` when available.
   - Also verify SQLite counts: all user main threads should share the target provider.

## Script Behavior

The script:

- Creates a backup under `.codex/thread_restore_backups/<timestamp>-provider-history-repair`.
- Backs up `state_5.sqlite`, WAL/SHM files, `session_index.jsonl`, and `.codex-global-state.json`.
- Writes `rollout_first_lines_before_provider_to_<provider>.jsonl` with every original first line.
- Updates only user main threads, not subagents or archived sessions.
- Rebuilds `session_index.jsonl` from user main threads.
- Updates both top-level and nested global-state project/workspace hint fields.

## Validation SQL

Use this query to check the important provider distribution:

```powershell
@'
import sqlite3, json
con = sqlite3.connect(r"C:\Users\tianle\.codex\state_5.sqlite")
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

Expected after repair: one provider bucket for user main threads, matching the current provider.

## Common Failure

If `session_index.jsonl` looks correct but `codex_app.list_threads` still shows only current/new threads, provider synchronization is incomplete. Recheck both:

- `threads.model_provider`
- first line of each rollout JSONL

Both must match the current provider for user main threads.
