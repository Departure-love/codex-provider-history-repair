#!/usr/bin/env python3
import argparse
import json
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path


MAIN_THREAD_WHERE = """
archived = 0
and source in ('vscode', 'cli')
and (thread_source is null or thread_source = 'user')
"""


def strip_unc_prefix(value):
    text = str(value)
    if text.startswith("\\\\?\\"):
        text = text[4:]
    return text


def as_path(value):
    return Path(strip_unc_prefix(value))


def iso_from_ms(ms):
    if ms:
        return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat().replace("+00:00", "Z")
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def connect_state_db(codex_home):
    path = codex_home / "state_5.sqlite"
    if not path.exists():
        raise SystemExit(f"Missing state database: {path}")
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    return con


def current_provider(con):
    row = con.execute(
        f"""
        select model_provider
        from threads
        where {MAIN_THREAD_WHERE}
        order by coalesce(updated_at_ms, updated_at * 1000) desc, id desc
        limit 1
        """
    ).fetchone()
    if not row or not row["model_provider"]:
        raise SystemExit("Could not infer current provider from the newest user main thread.")
    return row["model_provider"]


def main_threads(con):
    return [
        dict(row)
        for row in con.execute(
            f"""
            select id, title, preview, model_provider, rollout_path, cwd, updated_at_ms, updated_at
            from threads
            where {MAIN_THREAD_WHERE}
            order by coalesce(updated_at_ms, updated_at * 1000) asc, id asc
            """
        )
    ]


def provider_counts(rows):
    counts = {}
    for row in rows:
        provider = row.get("model_provider") or "(missing)"
        counts[provider] = counts.get(provider, 0) + 1
    return dict(sorted(counts.items()))


def make_backup(codex_home):
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-provider-history-repair")
    backup = codex_home / "thread_restore_backups" / stamp
    backup.mkdir(parents=True, exist_ok=False)
    for name in [
        "state_5.sqlite",
        "state_5.sqlite-wal",
        "state_5.sqlite-shm",
        "session_index.jsonl",
        ".codex-global-state.json",
    ]:
        src = codex_home / name
        if src.exists():
            shutil.copy2(src, backup / name)
    return backup


def update_rollouts(rows, target_provider, backup, apply):
    changed = 0
    errors = []
    backup_path = backup / f"rollout_first_lines_before_provider_to_{target_provider}.jsonl"
    with backup_path.open("w", encoding="utf-8", newline="\n") as out:
        for row in rows:
            rollout = as_path(row["rollout_path"])
            record = {
                "thread_id": row["id"],
                "path": str(rollout),
                "old_provider": row.get("model_provider"),
            }
            if not rollout.exists():
                record["error"] = "missing"
                errors.append(record)
                out.write(json.dumps(record, ensure_ascii=False) + "\n")
                continue

            lines = rollout.read_text(encoding="utf-8", errors="replace").splitlines()
            if not lines:
                record["error"] = "empty"
                errors.append(record)
                out.write(json.dumps(record, ensure_ascii=False) + "\n")
                continue

            record["old_first_line"] = lines[0]
            out.write(json.dumps(record, ensure_ascii=False) + "\n")

            try:
                first = json.loads(lines[0])
                payload = first.get("payload") or {}
                if payload.get("id") != row["id"]:
                    raise ValueError("first-line id mismatch")
                if payload.get("model_provider") != target_provider:
                    changed += 1
                    if apply:
                        payload["model_provider"] = target_provider
                        first["payload"] = payload
                        lines[0] = json.dumps(first, ensure_ascii=False, separators=(",", ":"))
                        rollout.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
            except Exception as exc:
                record["error"] = str(exc)
                errors.append(record)
    return changed, errors


def rebuild_session_index(codex_home, rows, apply):
    entries = []
    for row in rows:
        entries.append(
            {
                "id": row["id"],
                "thread_name": row.get("title") or row.get("preview") or "Untitled",
                "updated_at": iso_from_ms(row.get("updated_at_ms") or (row.get("updated_at") or 0) * 1000),
            }
        )
    if apply:
        index_path = codex_home / "session_index.jsonl"
        with index_path.open("w", encoding="utf-8", newline="\n") as handle:
            for entry in entries:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return len(entries)


def repair_global_state(codex_home, rows, apply):
    path = codex_home / ".codex-global-state.json"
    if not path.exists():
        return {"updated": False, "reason": "missing"}

    data = json.loads(path.read_text(encoding="utf-8"))
    roots = []
    root_seen = set()
    hints = {}
    projectless = []
    output_dirs = {}
    for row in rows:
        thread_id = row["id"]
        cwd = strip_unc_prefix(row.get("cwd") or "")
        if not cwd:
            continue
        projectless.append(thread_id)
        hints[thread_id] = cwd
        outputs = str(Path(cwd) / "outputs")
        output_dirs[thread_id] = outputs
        if cwd not in root_seen:
            root_seen.add(cwd)
            roots.append(cwd)

    # These fields have appeared both top-level and under electron-persisted-atom-state
    # across Codex Desktop builds. Keep the top-level copy authoritative and mirror it.
    data["projectless-thread-ids"] = projectless
    data["thread-workspace-root-hints"] = hints
    data["thread-projectless-output-directories"] = output_dirs
    data["electron-saved-workspace-roots"] = roots
    data["project-order"] = roots
    data.setdefault("active-workspace-roots", [])

    state = data.setdefault("electron-persisted-atom-state", {})
    state["projectless-thread-ids"] = projectless
    state["thread-workspace-root-hints"] = hints
    state["thread-projectless-output-directories"] = output_dirs
    state["electron-saved-workspace-roots"] = roots
    state["project-order"] = roots

    if apply:
        path.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return {"updated": True, "roots": len(roots), "projectless": len(projectless), "hints": len(hints)}


def main():
    parser = argparse.ArgumentParser(
        description="Repair Codex Desktop history visibility after model_provider changes."
    )
    parser.add_argument("--codex-home", default=str(Path.home() / ".codex"))
    parser.add_argument("--target-provider", help="Provider to migrate visible user main threads to. Defaults to newest main thread provider.")
    parser.add_argument("--apply", action="store_true", help="Write changes. Omit for dry-run.")
    parser.add_argument("--skip-global-state", action="store_true", help="Do not update .codex-global-state.json project hints.")
    args = parser.parse_args()

    codex_home = Path(args.codex_home)
    con = connect_state_db(codex_home)
    target = args.target_provider or current_provider(con)
    rows = main_threads(con)
    before = provider_counts(rows)

    backup = make_backup(codex_home) if args.apply else codex_home / "thread_restore_backups" / "DRY-RUN"

    sqlite_updates = sum(1 for row in rows if row.get("model_provider") != target)
    rollout_updates, rollout_errors = update_rollouts(rows, target, backup, args.apply) if args.apply else (sqlite_updates, [])

    if args.apply:
        con.execute(
            f"""
            update threads
            set model_provider = ?
            where {MAIN_THREAD_WHERE}
              and model_provider != ?
            """,
            (target, target),
        )
        con.commit()
        rows = main_threads(con)

    index_count = rebuild_session_index(codex_home, rows, args.apply)
    global_state = None
    if not args.skip_global_state:
        global_state = repair_global_state(codex_home, rows, args.apply)

    after = provider_counts(rows)
    con.close()

    print(
        json.dumps(
            {
                "mode": "apply" if args.apply else "dry-run",
                "codex_home": str(codex_home),
                "backup": str(backup) if args.apply else None,
                "target_provider": target,
                "main_threads": len(rows),
                "provider_counts_before": before,
                "provider_counts_after": after,
                "sqlite_updates": sqlite_updates,
                "rollout_updates": rollout_updates,
                "session_index_entries": index_count,
                "global_state": global_state,
                "rollout_errors": rollout_errors,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
