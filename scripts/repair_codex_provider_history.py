#!/usr/bin/env python3
import argparse
import base64
import copy
import difflib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
from datetime import datetime, timezone
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.9 and 3.10
    try:
        import tomli as tomllib
    except ModuleNotFoundError:
        tomllib = None


MAIN_THREAD_WHERE = """
archived = 0
and source in ('vscode', 'cli')
and (thread_source is null or thread_source = 'user')
"""


class RepairError(Exception):
    pass


NO_EXPECTATION = object()


def reject_nonstandard_json_constant(value):
    raise ValueError(f"non-standard JSON constant {value}")


def strict_json_loads(value):
    return json.loads(value, parse_constant=reject_nonstandard_json_constant)


def strip_unc_prefix(value):
    text = str(value)
    if text.startswith("\\\\?\\UNC\\"):
        return "\\\\" + text[8:]
    if text.startswith("\\\\?\\"):
        return text[4:]
    return text


def as_path(value):
    if not value:
        raise RepairError("missing rollout path")
    return Path(strip_unc_prefix(value))


def iso_from_ms(ms):
    value = ms or 0
    return datetime.fromtimestamp(value / 1000, timezone.utc).isoformat().replace("+00:00", "Z")


def thread_timestamp(row):
    return row.get("effective_updated_at_ms") or row.get("updated_at_ms") or (row.get("updated_at") or 0) * 1000


def connect_state_db(path, read_only=False):
    if read_only:
        uri = path.resolve().as_uri() + "?mode=ro"
        con = sqlite3.connect(uri, uri=True, timeout=10)
    else:
        con = sqlite3.connect(str(path), timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("pragma busy_timeout = 10000")
    return con


def main_threads(con):
    return [
        dict(row)
        for row in con.execute(
            f"""
            select id, title, preview, model_provider, rollout_path, cwd,
                   updated_at_ms, updated_at,
                   coalesce(updated_at_ms, updated_at * 1000, 0) as effective_updated_at_ms
            from threads
            where {MAIN_THREAD_WHERE}
            order by effective_updated_at_ms asc, id asc
            """
        )
    ]


def provider_counts(rows):
    counts = {}
    for row in rows:
        provider = row.get("model_provider") or "(missing)"
        counts[provider] = counts.get(provider, 0) + 1
    return dict(sorted(counts.items()))


def rows_fingerprint(rows):
    payload = [
        (
            row.get("id"),
            row.get("model_provider"),
            strip_unc_prefix(row.get("rollout_path") or ""),
            thread_timestamp(row),
        )
        for row in rows
    ]
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def rows_plan_fingerprint(rows):
    payload = [
        (
            row.get("id"),
            row.get("title"),
            row.get("preview"),
            row.get("model_provider"),
            strip_unc_prefix(row.get("rollout_path") or ""),
            strip_unc_prefix(row.get("cwd") or ""),
        )
        for row in sorted(rows, key=lambda item: item.get("id") or "")
    ]
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def inspect_state_db(path):
    con = connect_state_db(path, read_only=True)
    try:
        quick_check_rows = [row[0] for row in con.execute("pragma quick_check")]
        if quick_check_rows != ["ok"]:
            detail = "; ".join(str(item) for item in quick_check_rows) or "no result"
            raise RepairError(f"PRAGMA quick_check failed: {detail}")
        rows = main_threads(con)
    finally:
        con.close()
    newest = rows[-1] if rows else None
    return {
        "path": path,
        "rows": rows,
        "thread_count": len(rows),
        "provider_counts": provider_counts(rows),
        "newest_thread_id": newest.get("id") if newest else None,
        "newest_provider": newest.get("model_provider") if newest else None,
        "newest_updated_at_ms": thread_timestamp(newest) if newest else 0,
        "fingerprint": rows_fingerprint(rows),
        "plan_fingerprint": rows_plan_fingerprint(rows),
        "quick_check": quick_check_rows,
    }


def state_db_paths(codex_home, explicit_path=None):
    paths = []
    if explicit_path:
        paths.append(Path(explicit_path).expanduser().resolve())
    paths.extend(
        [
            (codex_home / "sqlite" / "state_5.sqlite").resolve(),
            (codex_home / "state_5.sqlite").resolve(),
        ]
    )
    unique = []
    seen = set()
    for path in paths:
        key = os.path.normcase(str(path))
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique


def resolve_state_db(codex_home, explicit_path=None, active_thread_id=None):
    candidates = []
    invalid = []
    for path in state_db_paths(codex_home, explicit_path):
        if not path.exists():
            continue
        try:
            candidates.append(inspect_state_db(path))
        except Exception as exc:
            invalid.append({"path": str(path), "error": str(exc)})

    if not candidates:
        checked = ", ".join(str(path) for path in state_db_paths(codex_home, explicit_path))
        raise RepairError(f"No readable state database found. Checked: {checked}")

    if explicit_path:
        explicit = Path(explicit_path).expanduser().resolve()
        selected = next((item for item in candidates if item["path"] == explicit), None)
        if selected is None:
            raise RepairError(f"Explicit state database is not readable: {explicit}")
        if active_thread_id and not any(row["id"] == active_thread_id for row in selected["rows"]):
            raise RepairError(
                f"Active thread {active_thread_id} is not present in explicit state database {explicit}."
            )
        return selected, candidates, invalid, "explicit --state-db"

    if active_thread_id:
        matches = [
            candidate
            for candidate in candidates
            if any(row["id"] == active_thread_id for row in candidate["rows"])
        ]
        if not matches:
            raise RepairError(
                f"Active thread {active_thread_id} was not found in any state database; pass --state-db explicitly."
            )
        if len(matches) == 1:
            return matches[0], candidates, invalid, "matched --active-thread-id"
        paths = ", ".join(str(candidate["path"]) for candidate in matches)
        raise RepairError(
            f"Active thread {active_thread_id} exists in multiple databases (all quick_check=ok): {paths}. "
            "Content similarity does not prove which file the app uses; pass --state-db."
        )

    if len(candidates) == 1:
        return candidates[0], candidates, invalid, "only readable state database"
    paths = ", ".join(
        f"{candidate['path']} (quick_check={','.join(candidate['quick_check'])})"
        for candidate in candidates
    )
    raise RepairError(
        f"Multiple readable state databases exist: {paths}. Recency or identical content does not prove "
        "which file the app uses; pass --active-thread-id or --state-db."
    )


def decode_basic_toml_string(token):
    inner = token[1:-1]
    if "\\" in inner:
        raise RepairError(
            "Escaped TOML strings require Python 3.11+ or the optional tomli package."
        )
    return inner


def fallback_top_level_provider(text):
    pattern = re.compile(
        r'''^model_provider\s*=\s*("(?:\\.|[^"\\])*"|'[^']*')\s*(?:#.*)?$'''
    )
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            break
        if not re.match(r"^model_provider\s*=", line):
            continue
        match = pattern.match(line)
        if not match:
            raise RepairError(
                "Could not safely parse top-level model_provider without tomllib; "
                "use Python 3.11+, install tomli, or pass --target-provider explicitly."
            )
        token = match.group(1)
        try:
            if token.startswith('"'):
                return decode_basic_toml_string(token)
            return token[1:-1]
        except Exception as exc:
            raise RepairError(
                f"Could not parse top-level model_provider without tomllib: {exc}"
            ) from exc
    return None


def fallback_provider_keys(text):
    keys = set()
    pattern = re.compile(
        r'''^\s*\[\s*model_providers\s*\.\s*'''
        r'''(?:"((?:\\.|[^"\\])*)"|'([^']*)'|([A-Za-z0-9_-]+))'''
        r'''(?:\s*\.[^\]]+)?\s*\]\s*(?:#.*)?$'''
    )
    for raw_line in text.splitlines():
        match = pattern.match(raw_line)
        if not match:
            continue
        if match.group(1) is not None:
            try:
                key = decode_basic_toml_string('"' + match.group(1) + '"')
            except Exception as exc:
                raise RepairError(
                    f"Could not parse quoted model_providers key without tomllib: {exc}"
                ) from exc
        else:
            key = match.group(2) or match.group(3)
        if key:
            keys.add(key)
    return keys


def configured_provider_details(codex_home, allow_unparsed_provider=False):
    config_path = codex_home / "config.toml"
    if not config_path.exists():
        return None, set(), []
    text = config_path.read_text(encoding="utf-8-sig")
    if tomllib is None:
        provider_keys = set()
        try:
            provider_keys = fallback_provider_keys(text)
            provider = fallback_top_level_provider(text)
        except RepairError as exc:
            if not allow_unparsed_provider:
                raise
            return (
                None,
                provider_keys,
                [
                    f"Could not parse config.toml model_provider with the Python 3.9/3.10 "
                    f"fallback ({exc}); explicit --target-provider remains authoritative."
                ],
            )
    else:
        try:
            data = tomllib.loads(text)
        except Exception as exc:
            raise RepairError(f"Could not parse config.toml: {exc}") from exc
        provider = data.get("model_provider")
        model_providers = data.get("model_providers", {})
        if model_providers is None:
            model_providers = {}
        if not isinstance(model_providers, dict):
            raise RepairError("config.toml model_providers must be a table.")
        provider_keys = set(model_providers)
    if provider is None:
        return None, provider_keys, []
    if not isinstance(provider, str) or not provider.strip():
        raise RepairError("Top-level config.toml model_provider must be a non-empty string.")
    provider = provider.strip()
    if provider not in provider_keys:
        case_match = next(
            (item for item in provider_keys if item.casefold() == provider.casefold()), None
        )
        if case_match:
            raise RepairError(
                f"Top-level model_provider {provider!r} does not exactly match configured "
                f"model_providers key {case_match!r}."
            )
        close_matches = difflib.get_close_matches(
            provider, sorted(provider_keys), n=1, cutoff=0.8
        )
        if close_matches:
            raise RepairError(
                f"Top-level model_provider {provider!r} may be a typo for configured "
                f"model_providers key {close_matches[0]!r}."
            )
    return provider, provider_keys, []


def configured_provider(codex_home):
    provider, provider_keys, _ = configured_provider_details(codex_home)
    return provider, provider_keys


def select_target_provider(
    explicit_provider, active_thread_id, selected, config_provider, config_provider_keys
):
    warnings = []
    newest_provider = selected.get("newest_provider")
    active_provider = None
    if active_thread_id:
        active_row = next((row for row in selected["rows"] if row["id"] == active_thread_id), None)
        if active_row:
            active_provider = active_row.get("model_provider")

    row_providers = {
        str(row["model_provider"]).strip()
        for row in selected["rows"]
        if row.get("model_provider") and str(row["model_provider"]).strip()
    }
    known_providers = set(config_provider_keys) | row_providers
    if config_provider:
        known_providers.add(config_provider)

    if explicit_provider:
        target = explicit_provider.strip()
        source = "explicit --target-provider"
        if target not in known_providers:
            case_match = next(
                (item for item in known_providers if item.casefold() == target.casefold()), None
            )
            if case_match:
                raise RepairError(
                    f"Explicit target provider {target!r} does not exactly match known provider "
                    f"{case_match!r}. Provider IDs are case-sensitive."
                )
            close_matches = difflib.get_close_matches(
                target, sorted(known_providers), n=1, cutoff=0.75
            )
            if close_matches:
                warnings.append(
                    f"Explicit target provider {target!r} resembles known provider "
                    f"{close_matches[0]!r}. Verify the exact opaque provider ID before applying."
                )
            else:
                warnings.append(
                    f"Explicit target provider {target!r} is not present in config.toml; "
                    "continuing because provider IDs are opaque and the explicit value is authoritative."
                )
    else:
        signals = []
        if active_provider:
            signals.append(("--active-thread-id", str(active_provider).strip()))
        if config_provider:
            signals.append(("top-level config.toml", config_provider.strip()))
        if newest_provider:
            signals.append(("newest user main thread", str(newest_provider).strip()))
        distinct = {provider for _, provider in signals if provider}
        if len(distinct) > 1:
            detail = ", ".join(f"{name}={provider!r}" for name, provider in signals)
            raise RepairError(
                f"Provider signals conflict ({detail}). Pass --target-provider with the exact "
                "current provider after verifying config.toml."
            )
        if active_provider:
            target = str(active_provider).strip()
            source = "provider of --active-thread-id"
        elif config_provider:
            target = config_provider.strip()
            source = "top-level config.toml model_provider"
        elif newest_provider:
            target = str(newest_provider).strip()
            source = "provider of newest user main thread"
        else:
            raise RepairError(
                "Could not infer the current provider. Pass --target-provider or --active-thread-id."
            )

    if not target:
        raise RepairError("Target provider must be a non-empty string.")
    if config_provider and config_provider != target:
        warnings.append(
            f"config.toml says {config_provider!r}, but {source} selected {target!r}."
        )
    if newest_provider and newest_provider != target:
        warnings.append(
            f"Newest thread says {newest_provider!r}, but {source} selected {target!r}."
        )
    return target, source, warnings


def line_ending(raw_line):
    if raw_line.endswith(b"\r\n"):
        return b"\r\n"
    if raw_line.endswith(b"\n"):
        return b"\n"
    if raw_line.endswith(b"\r"):
        return b"\r"
    return b""


def validate_rollout_path(codex_home, value):
    rollout = as_path(value).expanduser()
    if not rollout.is_absolute():
        raise RepairError("rollout path is not absolute")

    absolute = Path(os.path.abspath(str(rollout)))
    allowed_roots = [codex_home / "sessions", codex_home / "archived_sessions"]
    matched_root = None
    relative = None
    for root in allowed_roots:
        root_absolute = Path(os.path.abspath(str(root)))
        try:
            candidate_relative = absolute.relative_to(root_absolute)
        except ValueError:
            continue
        matched_root = root_absolute
        relative = candidate_relative
        break
    if matched_root is None:
        raise RepairError("rollout path is outside Codex sessions/archived_sessions")

    current = matched_root
    if current.is_symlink():
        raise RepairError("rollout path uses a symbolic-link sessions root")
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise RepairError("rollout path uses a symbolic link")
    try:
        resolved = absolute.resolve(strict=True)
    except OSError as exc:
        raise RepairError(f"missing or unreadable rollout file: {exc}") from exc
    try:
        resolved.relative_to(matched_root.resolve(strict=False))
    except ValueError as exc:
        raise RepairError("resolved rollout path escapes Codex sessions root") from exc
    try:
        mode = resolved.lstat().st_mode
    except OSError as exc:
        raise RepairError(f"could not stat rollout file: {exc}") from exc
    if not stat.S_ISREG(mode):
        raise RepairError("rollout path is not a regular file")
    return resolved


def prepare_rollout(codex_home, row, target_provider):
    rollout = validate_rollout_path(codex_home, row.get("rollout_path"))
    body_hasher = hashlib.sha256()
    body_length = 0
    with rollout.open("rb") as handle:
        raw_first = handle.readline()
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            body_hasher.update(chunk)
            body_length += len(chunk)
    if not raw_first:
        raise RepairError("empty")
    ending = line_ending(raw_first)
    content = raw_first[: -len(ending)] if ending else raw_first
    has_bom = content.startswith(b"\xef\xbb\xbf")
    try:
        first = strict_json_loads(content.decode("utf-8-sig"))
    except Exception as exc:
        raise RepairError(f"invalid first-line JSON: {exc}") from exc
    if not isinstance(first, dict) or first.get("type") != "session_meta":
        raise RepairError("first line type is not session_meta")
    payload = first.get("payload") if isinstance(first, dict) else None
    if not isinstance(payload, dict):
        raise RepairError("first line has no session_meta payload")
    if payload.get("id") != row["id"]:
        raise RepairError("first-line id mismatch")
    old_provider = payload.get("model_provider")
    updated_first = raw_first
    if old_provider != target_provider:
        payload["model_provider"] = target_provider
        first["payload"] = payload
        encoded = json.dumps(first, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if has_bom:
            encoded = b"\xef\xbb\xbf" + encoded
        updated_first = encoded + ending
    return {
        "thread_id": row["id"],
        "path": rollout,
        "old_provider": old_provider,
        "original_first_line": raw_first,
        "updated_first_line": updated_first,
        "needs_update": old_provider != target_provider,
        "body_length": body_length,
        "body_sha256": body_hasher.hexdigest(),
    }


def preflight_rollouts(codex_home, rows, target_provider):
    plans = []
    errors = []
    for row in rows:
        try:
            plans.append(prepare_rollout(codex_home, row, target_provider))
        except Exception as exc:
            errors.append(
                {
                    "thread_id": row.get("id"),
                    "path": strip_unc_prefix(row.get("rollout_path") or ""),
                    "error": str(exc),
                }
            )
    return plans, errors


def desired_index_fields(row, new_entry=False):
    fields = {}
    name = row.get("title") or row.get("preview")
    timestamp = thread_timestamp(row)
    if name:
        fields["thread_name"] = name
    elif new_entry:
        fields["thread_name"] = "Untitled"
    if timestamp:
        fields["updated_at"] = iso_from_ms(timestamp)
    elif new_entry:
        fields["updated_at"] = iso_from_ms(0)
    return fields


def prepare_session_index(path, rows):
    exists = path.exists()
    original = path.read_bytes() if exists else b""
    raw_lines = original.splitlines(keepends=True)
    parsed = []
    invalid = []
    seen_ids = set()
    has_bom = False
    default_ending = None

    for number, raw_line in enumerate(raw_lines, 1):
        ending = line_ending(raw_line)
        if ending and default_ending is None:
            default_ending = ending
        content = raw_line[: -len(ending)] if ending else raw_line
        if number == 1 and content.startswith(b"\xef\xbb\xbf"):
            has_bom = True
            content = content[3:]
        try:
            if not content:
                raise ValueError("empty JSONL record")
            entry = strict_json_loads(content.decode("utf-8"))
            if not isinstance(entry, dict):
                raise ValueError("record is not a JSON object")
            thread_id = entry.get("id")
            if not isinstance(thread_id, str) or not thread_id:
                raise ValueError("record id is not a non-empty string")
            if thread_id in seen_ids:
                raise ValueError(f"duplicate record id {thread_id!r}")
            seen_ids.add(thread_id)
            parsed.append(
                {
                    "id": thread_id,
                    "entry": entry,
                    "raw": raw_line,
                    "ending": ending,
                    "line": number,
                }
            )
        except Exception as exc:
            invalid.append({"line": number, "error": str(exc)})

    status = {
        "exists": exists,
        "lines": len(raw_lines),
        "valid_lines": len(parsed),
        "invalid_lines": invalid,
    }
    if invalid:
        status.update({"entries_after": len(parsed), "would_update": False})
        return (
            {"path": path, "exists": exists, "original": original, "updated": original},
            status,
            [
                {
                    "path": str(path),
                    "error": f"session_index.jsonl contains {len(invalid)} invalid record(s)",
                    "invalid_lines": invalid,
                }
            ],
        )

    default_ending = default_ending or b"\n"
    rows_by_id = {row["id"]: row for row in rows}
    output = []
    indexed_target_ids = set()
    for item in parsed:
        row = rows_by_id.get(item["id"])
        if row is None:
            output.append(item["raw"])
            continue
        indexed_target_ids.add(item["id"])
        updated_entry = dict(item["entry"])
        updated_entry.update(desired_index_fields(row))
        if updated_entry == item["entry"]:
            output.append(item["raw"])
            continue
        encoded = json.dumps(updated_entry, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
        if item["line"] == 1 and has_bom:
            encoded = b"\xef\xbb\xbf" + encoded
        output.append(encoded + item["ending"])

    missing_rows = [row for row in rows if row["id"] not in indexed_target_ids]
    if missing_rows and output and not line_ending(output[-1]):
        output[-1] += default_ending
    for row in missing_rows:
        entry = {"id": row["id"]}
        entry.update(desired_index_fields(row, new_entry=True))
        encoded = json.dumps(entry, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if not output and has_bom:
            encoded = b"\xef\xbb\xbf" + encoded
        output.append(encoded + default_ending)

    updated = b"".join(output)
    status.update(
        {
            "entries_after": len(parsed) + len(missing_rows),
            "selected_entries_updated": len(indexed_target_ids),
            "selected_entries_added": len(missing_rows),
            "would_update": updated != original,
        }
    )
    return (
        {"path": path, "exists": exists, "original": original, "updated": updated},
        status,
        [],
    )


def merge_sequence(container, key, additions):
    current = container.get(key, [])
    if not isinstance(current, list):
        raise RepairError(f"Global-state field {key!r} is not a list.")
    result = list(current)
    seen = set(result)
    for value in additions:
        if value not in seen:
            seen.add(value)
            result.append(value)
    container[key] = result


def merge_mapping(container, key, additions):
    current = container.get(key, {})
    if not isinstance(current, dict):
        raise RepairError(f"Global-state field {key!r} is not an object.")
    merged = dict(current)
    merged.update(additions)
    container[key] = merged


def update_global_container(container, rows_by_id):
    projectless = container.get("projectless-thread-ids", [])
    hints = container.get("thread-workspace-root-hints", {})
    output_dirs = container.get("thread-projectless-output-directories", {})
    if not isinstance(projectless, list):
        raise RepairError("Global-state field 'projectless-thread-ids' is not a list.")
    if not isinstance(hints, dict):
        raise RepairError("Global-state field 'thread-workspace-root-hints' is not an object.")
    if not isinstance(output_dirs, dict):
        raise RepairError(
            "Global-state field 'thread-projectless-output-directories' is not an object."
        )
    if any(not isinstance(item, str) for item in projectless):
        raise RepairError("Global-state projectless thread IDs must be strings.")

    evidence_ids = []
    seen_evidence = set()
    for thread_id in list(projectless) + list(hints) + list(output_dirs):
        if thread_id not in seen_evidence:
            seen_evidence.add(thread_id)
            evidence_ids.append(thread_id)
    supported_rows = []
    for thread_id in evidence_ids:
        row = rows_by_id.get(thread_id)
        cwd = strip_unc_prefix(row.get("cwd") or "") if row else ""
        if row and cwd:
            supported_rows.append((thread_id, cwd))

    updated_hints = dict(hints)
    updated_outputs = dict(output_dirs)
    projectless_set = set(projectless)
    supported_projectless = False
    for thread_id, cwd in supported_rows:
        if thread_id in hints or thread_id in projectless_set:
            updated_hints[thread_id] = cwd
        if thread_id in output_dirs or thread_id in projectless_set:
            updated_outputs[thread_id] = str(Path(cwd) / "outputs")
        if thread_id in projectless_set:
            supported_projectless = True
    if updated_hints != hints or (
        supported_projectless and "thread-workspace-root-hints" not in container
    ):
        container["thread-workspace-root-hints"] = updated_hints
    if updated_outputs != output_dirs or (
        supported_projectless and "thread-projectless-output-directories" not in container
    ):
        container["thread-projectless-output-directories"] = updated_outputs

    roots = []
    seen_roots = set()
    for thread_id, cwd in supported_rows:
        if thread_id not in hints:
            continue
        if cwd not in seen_roots:
            seen_roots.add(cwd)
            roots.append(cwd)
    for key in ("electron-saved-workspace-roots", "project-order"):
        if key in container:
            merge_sequence(container, key, roots)
    return len(supported_rows), len(roots)


def prepare_global_state(codex_home, rows, merge_requested):
    path = codex_home / ".codex-global-state.json"
    if not merge_requested:
        return None, {"would_update": False, "reason": "not requested"}
    if not path.exists():
        return None, {"would_update": False, "reason": "missing"}

    original = path.read_bytes()
    has_bom = original.startswith(b"\xef\xbb\xbf")
    try:
        data = strict_json_loads(original.decode("utf-8-sig"))
    except Exception as exc:
        raise RepairError(f"Could not parse .codex-global-state.json: {exc}") from exc
    if not isinstance(data, dict):
        raise RepairError(".codex-global-state.json must contain a JSON object.")
    original_data = copy.deepcopy(data)

    rows_by_id = {row["id"]: row for row in rows}
    supported_count = 0
    root_count = 0
    supported, roots = update_global_container(data, rows_by_id)
    supported_count += supported
    root_count += roots
    state = data.get("electron-persisted-atom-state")
    if state is not None and not isinstance(state, dict):
        raise RepairError("electron-persisted-atom-state must be a JSON object.")
    if state is not None:
        supported, roots = update_global_container(state, rows_by_id)
        supported_count += supported
        root_count += roots

    if data == original_data:
        encoded = original
    else:
        encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if has_bom:
            encoded = b"\xef\xbb\xbf" + encoded
    return (
        {"path": path, "original": original, "updated": encoded},
        {
            "would_update": encoded != original,
            "mode": "evidence-based merge",
            "evidence_backed_thread_mappings": supported_count,
            "roots_considered": root_count,
        },
    )


def backup_destination(codex_home, backup, source):
    try:
        return backup / source.resolve().relative_to(codex_home.resolve())
    except ValueError:
        parent_key = os.path.normcase(str(source.resolve(strict=False).parent)).encode(
            "utf-8"
        )
        parent_hash = hashlib.sha256(parent_key).hexdigest()[:16]
        return backup / "external" / parent_hash / source.name


def copy_optional_backup(codex_home, backup, source):
    if not source.exists():
        return
    destination = backup_destination(codex_home, backup, source)
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)


def write_text_lf(path, content):
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(content)


def create_backup(codex_home, state_db, source_con, rollout_plans, manifest):
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f-provider-history-repair")
    backup = codex_home / "thread_restore_backups" / stamp
    backup.mkdir(parents=True, exist_ok=False)

    db_backup = backup_destination(codex_home, backup, state_db)
    db_backup.parent.mkdir(parents=True, exist_ok=True)
    destination_con = sqlite3.connect(str(db_backup))
    try:
        source_con.backup(destination_con)
    finally:
        destination_con.close()

    for suffix in ("-wal", "-shm"):
        copy_optional_backup(codex_home, backup, Path(str(state_db) + suffix))
    selected_key = os.path.normcase(str(state_db.resolve()))
    for candidate in (
        codex_home / "sqlite" / "state_5.sqlite",
        codex_home / "state_5.sqlite",
    ):
        if os.path.normcase(str(candidate.resolve())) == selected_key:
            continue
        copy_optional_backup(codex_home, backup, candidate)
        for suffix in ("-wal", "-shm"):
            copy_optional_backup(codex_home, backup, Path(str(candidate) + suffix))

    for name in ["session_index.jsonl", ".codex-global-state.json", "config.toml"]:
        copy_optional_backup(codex_home, backup, codex_home / name)

    rollout_backup_count = 0
    for plan in rollout_plans:
        if not plan["needs_update"]:
            continue
        relative = plan["path"].resolve().relative_to(codex_home.resolve())
        destination = backup / "rollouts" / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(plan["path"], destination)
        rollout_backup_count += 1

    first_lines = backup / "rollout_first_lines_before.jsonl"
    with first_lines.open("w", encoding="utf-8", newline="\n") as handle:
        for plan in rollout_plans:
            handle.write(
                json.dumps(
                    {
                        "thread_id": plan["thread_id"],
                        "path": str(plan["path"]),
                        "old_provider": plan["old_provider"],
                        "old_first_line_base64": base64.b64encode(
                            plan["original_first_line"]
                        ).decode("ascii"),
                        "old_first_line_length": len(plan["original_first_line"]),
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )

    manifest["full_rollout_backups"] = rollout_backup_count
    manifest_path = backup / "repair_manifest.json"
    write_text_lf(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    return backup


def atomic_write_bytes(path, content, expected_content=NO_EXPECTATION):
    current = path.read_bytes() if path.exists() else None
    if expected_content is not NO_EXPECTATION and current != expected_content:
        raise RepairError(f"File changed during repair: {path}")
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if path.exists():
            shutil.copystat(path, temp_path)
        os.replace(temp_path, path)
    except Exception:
        try:
            temp_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def atomic_replace_first_line(path, new_first_line, expected_first_line):
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    temp_path = Path(temp_name)
    try:
        original_stat = path.stat()
        with path.open("rb") as source:
            current_first = source.readline()
            if current_first != expected_first_line:
                raise RepairError(f"Rollout changed during repair: {path}")
            with os.fdopen(fd, "wb") as destination:
                fd = None
                destination.write(new_first_line)
                shutil.copyfileobj(source, destination, length=1024 * 1024)
                destination.flush()
                os.fsync(destination.fileno())
        latest_stat = path.stat()
        if (
            latest_stat.st_size != original_stat.st_size
            or latest_stat.st_mtime_ns != original_stat.st_mtime_ns
        ):
            raise RepairError(f"Rollout body changed during repair: {path}")
        shutil.copystat(path, temp_path)
        os.replace(temp_path, path)
    except Exception:
        if fd is not None:
            os.close(fd)
        try:
            temp_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def verify_rollout_provider(plan, target_provider):
    path = plan["path"]
    body_hasher = hashlib.sha256()
    body_length = 0
    with path.open("rb") as handle:
        raw_first = handle.readline()
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            body_hasher.update(chunk)
            body_length += len(chunk)
    ending = line_ending(raw_first)
    content = raw_first[: -len(ending)] if ending else raw_first
    first = strict_json_loads(content.decode("utf-8-sig"))
    if not isinstance(first, dict) or first.get("type") != "session_meta":
        raise RepairError(f"Post-write rollout type verification failed: {path}")
    payload = first.get("payload") or {}
    if payload.get("id") != plan["thread_id"] or payload.get("model_provider") != target_provider:
        raise RepairError(f"Post-write rollout verification failed: {path}")
    if body_length != plan["body_length"] or body_hasher.hexdigest() != plan["body_sha256"]:
        raise RepairError(f"Post-write rollout body verification failed: {path}")


def restore_file(path, existed, original, expected_content):
    if existed:
        atomic_write_bytes(path, original, expected_content=expected_content)
    elif path.exists():
        if path.read_bytes() != expected_content:
            raise RepairError(f"File changed before rollback: {path}")
        path.unlink()


def apply_repair(codex_home, selected, target_provider, target_source, rollout_plans, index_plan, global_plan):
    state_db = selected["path"]
    con = connect_state_db(state_db, read_only=False)
    backup = None
    committed = False
    changed_rollouts = []
    index_applied = False
    global_applied = False
    index_path = index_plan["path"]
    index_existed = index_plan["exists"]
    index_original = index_plan["original"]
    try:
        manifest = {
            "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "state_db": str(state_db),
            "target_provider": target_provider,
            "target_provider_source": target_source,
            "thread_count": len(selected["rows"]),
            "database_backup_method": "sqlite online backup API",
        }
        backup = create_backup(codex_home, state_db, con, rollout_plans, manifest)
        con.execute("begin immediate")
        locked_rows = main_threads(con)
        if rows_plan_fingerprint(locked_rows) != selected["plan_fingerprint"]:
            raise RepairError(
                "User main thread set changed after preflight; no repair data was committed. "
                "Run a new dry-run before applying."
            )

        for plan in rollout_plans:
            if not plan["needs_update"]:
                continue
            atomic_replace_first_line(
                plan["path"], plan["updated_first_line"], plan["original_first_line"]
            )
            changed_rollouts.append(plan)

        if index_plan["updated"] != index_original:
            atomic_write_bytes(
                index_path,
                index_plan["updated"],
                expected_content=index_original if index_existed else None,
            )
            index_applied = True

        if global_plan and global_plan["updated"] != global_plan["original"]:
            atomic_write_bytes(
                global_plan["path"],
                global_plan["updated"],
                expected_content=global_plan["original"],
            )
            global_applied = True

        sqlite_updates = 0
        for row in selected["rows"]:
            cursor = con.execute(
                f"""
                update threads
                set model_provider = ?
                where id = ?
                  and {MAIN_THREAD_WHERE}
                  and (model_provider is null or model_provider <> ?)
                """,
                (target_provider, row["id"], target_provider),
            )
            sqlite_updates += max(cursor.rowcount, 0)

        after_rows = main_threads(con)
        after_by_id = {row["id"]: row for row in after_rows}
        for row in selected["rows"]:
            if after_by_id[row["id"]].get("model_provider") != target_provider:
                raise RepairError(f"Post-write SQLite verification failed: {row['id']}")
        for plan in rollout_plans:
            verify_rollout_provider(plan, target_provider)

        con.commit()
        committed = True
        return backup, sqlite_updates, after_rows
    except Exception as exc:
        if committed:
            raise RepairError(
                f"Repair was committed; no file rollback was attempted after commit: {exc}. "
                f"Backup: {backup}."
            ) from exc
        rollback_errors = []
        try:
            con.rollback()
        except Exception as rollback_exc:
            rollback_errors.append(f"SQLite rollback failed: {rollback_exc}")
        for plan in reversed(changed_rollouts):
            try:
                relative = plan["path"].resolve().relative_to(codex_home.resolve())
                rollout_backup = backup / "rollouts" / relative
                atomic_write_bytes(
                    plan["path"],
                    rollout_backup.read_bytes(),
                )
            except Exception as rollback_exc:
                rollback_errors.append(str(rollback_exc))
        if index_applied:
            try:
                restore_file(
                    index_path,
                    index_existed,
                    index_original,
                    index_plan["updated"],
                )
            except Exception as rollback_exc:
                rollback_errors.append(str(rollback_exc))
        if global_applied:
            try:
                atomic_write_bytes(
                    global_plan["path"],
                    global_plan["original"],
                    expected_content=global_plan["updated"],
                )
            except Exception as rollback_exc:
                rollback_errors.append(str(rollback_exc))
        suffix = f" Backup: {backup}." if backup else ""
        if rollback_errors:
            suffix += " Rollback errors: " + "; ".join(rollback_errors)
        raise RepairError(f"Repair failed and rollback was attempted: {exc}.{suffix}") from exc
    finally:
        try:
            con.close()
        except Exception:
            if not committed:
                raise


def comparable_row_value(row, field):
    value = row.get(field)
    if field in ("rollout_path", "cwd"):
        return strip_unc_prefix(value or "")
    return value


def public_candidates(candidates, invalid, selected, active_thread_id):
    selected_by_id = {row["id"]: row for row in selected["rows"]}
    selected_ids = set(selected_by_id)
    result = []
    for candidate in candidates:
        candidate_by_id = {row["id"]: row for row in candidate["rows"]}
        candidate_ids = set(candidate_by_id)
        differing_threads = []
        for thread_id in sorted(candidate_ids & selected_ids):
            if candidate["path"] == selected["path"]:
                continue
            differing_fields = [
                field
                for field in ("model_provider", "rollout_path", "cwd", "title", "preview")
                if comparable_row_value(candidate_by_id[thread_id], field)
                != comparable_row_value(selected_by_id[thread_id], field)
            ]
            if differing_fields:
                differing_threads.append(
                    {"thread_id": thread_id, "fields": differing_fields}
                )
        result.append(
            {
                "path": str(candidate["path"]),
                "selected": candidate["path"] == selected["path"],
                "main_threads": candidate["thread_count"],
                "provider_counts": candidate["provider_counts"],
                "newest_thread_id": candidate["newest_thread_id"],
                "newest_provider": candidate["newest_provider"],
                "newest_updated_at_ms": candidate["newest_updated_at_ms"],
                "quick_check": candidate["quick_check"],
                "contains_active_thread": bool(
                    active_thread_id
                    and any(row["id"] == active_thread_id for row in candidate["rows"])
                ),
                "threads_not_in_selected_db": len(candidate_ids - selected_ids),
                "thread_ids_not_in_selected_db": sorted(candidate_ids - selected_ids),
                "differing_threads": differing_threads,
            }
        )
    result.extend(
        {
            "path": item["path"],
            "selected": False,
            "quick_check": item.get("quick_check"),
            "error": item["error"],
        }
        for item in invalid
    )
    return result


def run(args):
    codex_home = Path(args.codex_home).expanduser().resolve()
    selected, candidates, invalid, selection_reason = resolve_state_db(
        codex_home, args.state_db, args.active_thread_id
    )
    config_provider, config_provider_keys, config_warnings = configured_provider_details(
        codex_home, allow_unparsed_provider=bool(args.target_provider)
    )
    target, target_source, warnings = select_target_provider(
        args.target_provider,
        args.active_thread_id,
        selected,
        config_provider,
        config_provider_keys,
    )
    warnings = config_warnings + warnings

    candidate_report = public_candidates(candidates, invalid, selected, args.active_thread_id)
    database_errors = []
    if not selected["rows"]:
        message = (
            "Selected database contains zero non-archived user main threads; refusing to apply."
        )
        warnings.append(message)
        database_errors.append({"path": str(selected["path"]), "error": message})
    for candidate in candidate_report:
        if candidate.get("threads_not_in_selected_db", 0):
            message = (
                f"{candidate['path']} contains {candidate['threads_not_in_selected_db']} user main "
                "thread(s) not present in the selected database; this script does not merge databases."
            )
            warnings.append(message)
            database_errors.append({"path": candidate["path"], "error": message})
        if candidate.get("differing_threads"):
            message = (
                f"{candidate['path']} disagrees with the selected database for "
                f"{len(candidate['differing_threads'])} shared user main thread(s); "
                "this script does not reconcile split databases."
            )
            warnings.append(message)
            database_errors.append(
                {
                    "path": candidate["path"],
                    "error": message,
                    "differing_threads": candidate["differing_threads"],
                }
            )
        if candidate.get("error"):
            message = f"Could not inspect {candidate['path']}: {candidate['error']}"
            if args.state_db:
                warnings.append(message + " (ignored because --state-db was explicit)")
            else:
                warnings.append(message)
                database_errors.append({"path": candidate["path"], "error": message})

    rows = selected["rows"]
    before = provider_counts(rows)
    sqlite_updates_expected = sum(
        1 for row in rows if row.get("model_provider") != target
    )
    rollout_plans, rollout_errors = preflight_rollouts(codex_home, rows, target)
    rollout_updates = sum(1 for plan in rollout_plans if plan["needs_update"])

    index_path = codex_home / "session_index.jsonl"
    index_plan, index_status, index_errors = prepare_session_index(index_path, rows)

    global_errors = []
    global_plan = None
    try:
        global_plan, global_status = prepare_global_state(
            codex_home, rows, args.merge_global_state
        )
    except Exception as exc:
        global_status = {"would_update": False, "error": str(exc)}
        global_errors.append({"path": str(codex_home / ".codex-global-state.json"), "error": str(exc)})

    preflight_safe_to_apply = not (
        database_errors or rollout_errors or index_errors or global_errors
    )
    apply_errors = []
    if args.apply and not args.confirm_app_closed:
        apply_errors.append(
            {
                "error": "--apply requires --confirm-app-closed after Codex Desktop is fully exited."
            }
        )
    safe_to_apply = preflight_safe_to_apply and not apply_errors
    report = {
        "mode": "dry-run" if not args.apply else "apply-blocked",
        "codex_home": str(codex_home),
        "state_db": str(selected["path"]),
        "state_db_selection": selection_reason,
        "state_db_candidates": candidate_report,
        "active_thread_id": args.active_thread_id,
        "target_provider": target,
        "target_provider_source": target_source,
        "configured_provider": config_provider,
        "configured_provider_keys": sorted(config_provider_keys),
        "main_threads": len(rows),
        "provider_counts_before": before,
        "provider_counts_after": {target: len(rows)} if rows else {},
        "sqlite_updates": sqlite_updates_expected,
        "rollout_updates": rollout_updates,
        "session_index": index_status,
        "global_state": global_status,
        "preflight_safe_to_apply": preflight_safe_to_apply,
        "safe_to_apply": safe_to_apply,
        "app_closed_confirmed": bool(args.confirm_app_closed),
        "warnings": warnings,
        "database_errors": database_errors,
        "rollout_errors": rollout_errors,
        "session_index_errors": index_errors,
        "global_state_errors": global_errors,
        "apply_errors": apply_errors,
        "backup": None,
    }

    if not args.apply:
        return report, 0 if safe_to_apply else 2
    if not safe_to_apply:
        return report, 2

    backup, sqlite_updates, after_rows = apply_repair(
        codex_home,
        selected,
        target,
        target_source,
        rollout_plans,
        index_plan,
        global_plan,
    )
    report.update(
        {
            "mode": "apply",
            "provider_counts_after": provider_counts(after_rows),
            "sqlite_updates": sqlite_updates,
            "safe_to_apply": True,
            "backup": str(backup),
        }
    )
    return report, 0


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Repair Codex Desktop history visibility after model_provider changes."
    )
    parser.add_argument("--codex-home", default=str(Path.home() / ".codex"))
    parser.add_argument(
        "--active-thread-id",
        help="Current user task ID from codex_app.list_threads; strongest automatic DB/provider signal.",
    )
    parser.add_argument(
        "--state-db",
        help="Explicit state_5.sqlite path. Use when automatic selection reports ambiguity.",
    )
    parser.add_argument(
        "--target-provider",
        help="Exact current provider ID (for example openai, custom, cliproxyapi, or anyrouter).",
    )
    parser.add_argument("--apply", action="store_true", help="Write changes. Omit for dry-run.")
    parser.add_argument(
        "--confirm-app-closed",
        action="store_true",
        help="Required with --apply: confirm Codex Desktop is fully exited.",
    )
    parser.add_argument(
        "--merge-global-state",
        action="store_true",
        help="Opt in to evidence-based .codex-global-state.json hint updates.",
    )
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        report, exit_code = run(args)
    except (RepairError, OSError, sqlite3.Error, ValueError) as exc:
        report = {
            "mode": "error",
            "codex_home": str(Path(args.codex_home).expanduser()),
            "error": str(exc),
            "safe_to_apply": False,
        }
        exit_code = 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
