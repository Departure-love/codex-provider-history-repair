# Codex Provider History Repair

[English](README.md) | [简体中文](README.zh-CN.md)

Restore Codex Desktop conversations hidden after any `model_provider` switch.
Provider IDs are treated as opaque, case-sensitive strings; the script does not
hard-code a migration direction or a provider allowlist.

Codex Desktop may filter visible tasks by the current provider even though old
SQLite rows and rollout files are still present. This repository provides a
Codex skill and a standalone repair script that synchronize the relevant
metadata while preserving every rollout body byte.

## Repair Scope

The script updates non-archived user main tasks in:

- the explicitly identified active `state_5.sqlite`;
- rollout JSONL `session_meta.payload.model_provider` on the first line;
- `session_index.jsonl`, by merging selected task IDs into the existing index;
- `.codex-global-state.json` only with the explicit `--merge-global-state`
  opt-in.

It never merges rows between two state databases. Archived tasks, subagents,
reviewers, guardians, and other internally spawned tasks are excluded.

## Requirements

- Python 3.9 or newer
- A Codex home, normally `C:\Users\<you>\.codex` on Windows or
  `~/.codex` on macOS/Linux

No third-party package is required. On Python 3.9/3.10 the script uses a
fail-closed fallback for the small part of TOML it needs, or uses `tomli` when
already installed. CI exercises Python 3.9, 3.11, and 3.13.

## Install as a Codex Skill

```powershell
git clone https://github.com/Departure-love/codex-provider-history-repair.git `
  C:\Users\<you>\.codex\skills\codex-provider-history-repair
```

Restart Codex Desktop or reload skills, then invoke
`$codex-provider-history-repair`.

## Safe Workflow

Applying while Codex Desktop is running is not supported. A size/mtime check
cannot close the race between checking a rollout and replacing it. Follow this
sequence:

1. While Codex is open, record the current user task ID from the app layer.
2. Run an initial dry-run. This is safe while Codex remains open.
3. Review and resolve every database, provider, rollout, and index warning.
4. Fully exit Codex Desktop.
5. From an external terminal, rerun the same dry-run against the now-closed
   data directory.
6. Without reopening Codex, run apply with the same selection arguments plus
   `--confirm-app-closed`.
7. Reopen Codex and verify a restored task.

Initial and post-exit dry-run:

```powershell
python .\scripts\repair_codex_provider_history.py `
  --codex-home C:\Users\<you>\.codex `
  --active-thread-id <current-task-id>
```

Apply only from the external terminal after the second dry-run:

```powershell
python .\scripts\repair_codex_provider_history.py `
  --codex-home C:\Users\<you>\.codex `
  --active-thread-id <current-task-id> `
  --apply `
  --confirm-app-closed
```

`--confirm-app-closed` is an explicit assertion, not process detection. Never
pass it while Codex Desktop is still running.

## Database Selection

The script inspects both canonical locations when present:

- `<codex-home>/sqlite/state_5.sqlite`
- `<codex-home>/state_5.sqlite`

Every readable candidate must pass `PRAGMA quick_check`. Automatic selection
succeeds only when either:

- exactly one canonical database is readable; or
- `--active-thread-id` occurs in exactly one readable database.

If two readable databases exist and no current task ID uniquely identifies
one, the script refuses to guess—even when their rows are identical or one has
newer timestamps. Pass a separately verified `--state-db` path. An unreadable
canonical candidate also blocks automatic apply; an explicit `--state-db`
acknowledges that specific ambiguity.

Even with an explicit selection, apply is blocked if another readable database
contains user main task IDs absent from the selected database, or if shared IDs
disagree on provider, rollout path, cwd, title, or preview. The script reports
these conditions but does not reconcile split databases.

Explicit selection must also start with a dry-run:

```powershell
python .\scripts\repair_codex_provider_history.py `
  --codex-home C:\Users\<you>\.codex `
  --state-db C:\Users\<you>\.codex\state_5.sqlite `
  --target-provider openai
```

After Codex is fully closed, rerun that dry-run and then append
`--apply --confirm-app-closed`.

## Provider Selection

Provider IDs are exact opaque strings. The signals are:

1. explicit `--target-provider`;
2. provider of `--active-thread-id`;
3. top-level `config.toml` `model_provider`;
4. provider of the newest selected user main task.

Without an explicit target, conflicting non-empty signals stop the repair and
require `--target-provider`. Exact-case mismatches are errors. A similar but
unknown explicit value is shown as a prominent warning because it may be either
a typo or a legitimate new opaque ID.

This handles third-party-to-official, official-to-third-party, and arbitrary
configured-provider switches with the same code path.

## Reviewing the JSON Report

Check at least:

- `state_db`, `state_db_selection`, and every candidate `quick_check` result;
- `threads_not_in_selected_db` and `differing_threads`;
- `target_provider`, `target_provider_source`, and all `warnings`;
- `database_errors`, `rollout_errors`, `session_index_errors`, and
  `global_state_errors`;
- `preflight_safe_to_apply` and `safe_to_apply`.

If planning stops earlier with `mode: "error"`, inspect the top-level `error`;
the detailed candidate and preflight arrays exist only after a plan is built.

For a dry-run, `safe_to_apply: true` means only that the current preflight
passed. It does not prove that the human-selected database/provider is correct,
that the later apply sees the same state, or that Codex has been closed. Apply
reruns all preflight checks and additionally requires the app-closed assertion.

## Optional Global-State Merge

The default is to leave `.codex-global-state.json` byte-for-byte untouched.
Add `--merge-global-state` to both the reviewed dry-run and apply only when
workspace/projectless hints are known to need repair.

The opt-in merge preserves unrelated fields and ordering. It updates mappings
only for task IDs already evidenced by existing projectless or workspace-hint
state. Merely having a task `cwd` does not classify it as projectless, and
projectless evidence alone does not add a saved workspace root.

## Safety Guarantees

Before apply, the script:

- filters only `archived = 0`, `source in ('vscode', 'cli')`, and user/null
  `thread_source` rows;
- runs `PRAGMA quick_check` and rejects ambiguous or split state databases;
- requires at least one selected user main task;
- verifies each rollout is a regular, non-symlink file under `sessions` or
  `archived_sessions`;
- requires first-line `type == "session_meta"` and a payload ID matching the
  SQLite task ID;
- validates every existing session-index JSONL record.

During apply, it:

- creates an online SQLite backup plus copies relevant state files;
- stores exact original rollout first-line bytes as base64 and full copies of
  every rollout that will change;
- begins a write transaction and rechecks the complete task plan fingerprint;
- changes only rollout first lines and verifies the remaining body length and
  SHA-256;
- merges index entries by ID, preserving unrelated IDs, order, and extra fields;
- verifies SQLite and rollout providers before commit.

Failures before commit trigger SQLite rollback and restoration of modified
files, using full rollout backups when needed. After a successful commit, the
script performs no further fallible reads and never reports a fake file
rollback for an already committed database.

## Verification

After reopening Codex:

1. Confirm old tasks appear.
2. Open one important restored task and verify its body.
3. Exit Codex again and repeat the dry-run with the same selectors.

The final dry-run should show one provider bucket, `sqlite_updates: 0`,
`rollout_updates: 0`, no errors, and `safe_to_apply: true`.

## Tests

```powershell
python -m py_compile scripts\repair_codex_provider_history.py `
  tests\test_repair_codex_provider_history.py
python -m unittest discover -s tests -v
```

The 47-test suite covers database ambiguity/corruption, provider conflicts,
rollout path/type/body safety, exact backups, non-destructive index merging,
global-state opt-in behavior, write-race and failure injection, Python 3.9
compatibility, and archived/internal task exclusion.

## Note

This is an unofficial local repair utility. Keep the generated backup until
app-layer verification succeeds.
