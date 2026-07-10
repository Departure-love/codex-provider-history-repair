import ast
import base64
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "repair_codex_provider_history.py"
SPEC = importlib.util.spec_from_file_location("repair_codex_provider_history", SCRIPT)
REPAIR = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(REPAIR)


class RepairScriptTests(unittest.TestCase):
    APPLY = ("--apply", "--confirm-app-closed")

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.codex_home = Path(self.temp_dir.name) / ".codex"
        self.codex_home.mkdir()

    def tearDown(self):
        self.temp_dir.cleanup()

    def rollout(
        self,
        thread_id,
        provider,
        body=b'{"type":"message"}\n',
        *,
        directory="sessions",
        record_type="session_meta",
        include_type=True,
        payload_id=None,
        filename=None,
    ):
        path = self.codex_home / directory / (filename or f"{thread_id}.jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        first = {"payload": {"id": payload_id or thread_id, "model_provider": provider}}
        if include_type:
            first["type"] = record_type
        path.write_bytes(
            json.dumps(first, separators=(",", ":")).encode("utf-8") + b"\r\n" + body
        )
        return path

    def row(
        self,
        thread_id,
        provider,
        rollout_path,
        updated,
        *,
        archived=0,
        source="vscode",
        thread_source="user",
        title=None,
        preview=None,
        cwd=None,
    ):
        return {
            "id": thread_id,
            "title": title or f"title-{thread_id}",
            "preview": preview or f"preview-{thread_id}",
            "model_provider": provider,
            "rollout_path": str(rollout_path),
            "cwd": cwd or str(self.codex_home / "workspaces" / thread_id),
            "updated_at_ms": updated,
            "updated_at": updated // 1000,
            "archived": archived,
            "source": source,
            "thread_source": thread_source,
        }

    def create_threads_table(self, con):
        con.execute(
            """
            create table threads (
                id text primary key,
                title text,
                preview text,
                model_provider text,
                rollout_path text,
                cwd text,
                updated_at_ms integer,
                updated_at integer,
                archived integer,
                source text,
                thread_source text
            )
            """
        )

    def insert_rows(self, path, rows):
        con = sqlite3.connect(path)
        con.executemany(
            """
            insert into threads (
                id, title, preview, model_provider, rollout_path, cwd,
                updated_at_ms, updated_at, archived, source, thread_source
            ) values (
                :id, :title, :preview, :model_provider, :rollout_path, :cwd,
                :updated_at_ms, :updated_at, :archived, :source, :thread_source
            )
            """,
            rows,
        )
        con.commit()
        con.close()

    def database(self, relative_path, rows):
        path = self.codex_home / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(path)
        self.create_threads_table(con)
        con.commit()
        con.close()
        self.insert_rows(path, rows)
        return path

    def providers(self, path):
        con = sqlite3.connect(path)
        result = dict(con.execute("select id, model_provider from threads"))
        con.close()
        return result

    def rollout_provider(self, path):
        with path.open("rb") as handle:
            first = json.loads(handle.readline().decode("utf-8-sig"))
        return first["payload"].get("model_provider")

    def jsonl_entries(self, path):
        return [
            json.loads(line)
            for line in path.read_text(encoding="utf-8-sig").splitlines()
            if line
        ]

    def args(self, *args):
        return REPAIR.parse_args(["--codex-home", str(self.codex_home), *args])

    def run_script(self, *args):
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        completed = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--codex-home",
                str(self.codex_home),
                *args,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            check=False,
        )
        self.assertTrue(completed.stdout.strip(), completed.stderr)
        return completed, json.loads(completed.stdout)

    def test_single_database_apply_preserves_body_and_exact_backups(self):
        body = b'{"type":"message","payload":"body"}\r\n\xff\xfeTAIL\n'
        old_rollout = self.rollout("old", "custom", body)
        current_rollout = self.rollout("current", "openai")
        original_rollout = old_rollout.read_bytes()
        original_first = original_rollout.splitlines(keepends=True)[0]
        db = self.database(
            "state_5.sqlite",
            [
                self.row("old", "custom", old_rollout, 100_000),
                self.row("current", "openai", current_rollout, 200_000),
            ],
        )

        completed, report = self.run_script(*self.APPLY)

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(self.providers(db), {"old": "openai", "current": "openai"})
        with old_rollout.open("rb") as handle:
            handle.readline()
            self.assertEqual(handle.read(), body)
        backup = Path(report["backup"])
        first_line_record = self.jsonl_entries(
            backup / "rollout_first_lines_before.jsonl"
        )[0]
        self.assertEqual(
            base64.b64decode(first_line_record["old_first_line_base64"]), original_first
        )
        self.assertEqual(
            (backup / "rollouts" / "sessions" / "old.jsonl").read_bytes(),
            original_rollout,
        )

    def test_external_selected_database_backup_cannot_collide_with_canonical_backup(self):
        rollout = self.rollout("current", "custom")
        row = self.row("current", "custom", rollout, 100_000)
        root_db = self.database("state_5.sqlite", [row])
        external_db = Path(self.temp_dir.name) / "external" / "state_5.sqlite"
        external_db.parent.mkdir()
        con = sqlite3.connect(external_db)
        self.create_threads_table(con)
        con.commit()
        con.close()
        self.insert_rows(external_db, [row])
        for path, marker in ((root_db, "CANONICAL_ROOT"), (external_db, "SELECTED_EXTERNAL")):
            con = sqlite3.connect(path)
            con.execute("create table backup_marker (value text)")
            con.execute("insert into backup_marker values (?)", (marker,))
            con.commit()
            con.close()

        completed, report = self.run_script(
            "--state-db",
            str(external_db),
            "--target-provider",
            "openai",
            *self.APPLY,
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        backup = Path(report["backup"])
        external_backup = REPAIR.backup_destination(
            self.codex_home, backup, external_db
        )
        root_backup = REPAIR.backup_destination(self.codex_home, backup, root_db)
        self.assertNotEqual(external_backup, root_backup)
        con = sqlite3.connect(external_backup)
        self.assertEqual(
            con.execute("select value from backup_marker").fetchone()[0],
            "SELECTED_EXTERNAL",
        )
        con.close()
        con = sqlite3.connect(root_backup)
        self.assertEqual(
            con.execute("select value from backup_marker").fetchone()[0],
            "CANONICAL_ROOT",
        )
        con.close()

    def test_active_thread_supports_openai_to_opaque_provider(self):
        old_rollout = self.rollout("old", "openai")
        current_rollout = self.rollout("current", "relay-x")
        db = self.database(
            "state_5.sqlite",
            [
                self.row("old", "openai", old_rollout, 100_000),
                self.row("current", "relay-x", current_rollout, 200_000),
            ],
        )

        completed, report = self.run_script(
            "--active-thread-id", "current", *self.APPLY
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(report["target_provider"], "relay-x")
        self.assertEqual(
            self.providers(db), {"old": "relay-x", "current": "relay-x"}
        )

    def test_identical_dual_databases_require_explicit_selection(self):
        rollout = self.rollout("same", "openai")
        row = self.row("same", "openai", rollout, 100_000)
        self.database("state_5.sqlite", [row])
        self.database("sqlite/state_5.sqlite", [row])

        completed, report = self.run_script()

        self.assertEqual(completed.returncode, 2)
        self.assertFalse(report["safe_to_apply"])
        self.assertIn("Multiple readable state databases", report["error"])
        self.assertIn("quick_check=ok", report["error"])

    def test_active_thread_in_both_databases_requires_explicit_selection(self):
        rollout = self.rollout("active", "openai")
        row = self.row("active", "openai", rollout, 100_000)
        self.database("state_5.sqlite", [row])
        self.database("sqlite/state_5.sqlite", [row])

        completed, report = self.run_script("--active-thread-id", "active")

        self.assertEqual(completed.returncode, 2)
        self.assertIn("exists in multiple databases", report["error"])

    def test_unique_active_thread_selection_blocks_other_database_extra_rows(self):
        active_rollout = self.rollout("active", "openai")
        other_rollout = self.rollout("other", "custom")
        root_db = self.database(
            "state_5.sqlite",
            [self.row("active", "openai", active_rollout, 100_000)],
        )
        self.database(
            "sqlite/state_5.sqlite",
            [self.row("other", "custom", other_rollout, 200_000)],
        )

        completed, report = self.run_script("--active-thread-id", "active")

        self.assertEqual(completed.returncode, 2, completed.stderr)
        self.assertEqual(Path(report["state_db"]), root_db)
        self.assertFalse(report["safe_to_apply"])
        self.assertEqual(len(report["database_errors"]), 1)

    def test_shared_thread_field_differences_block_apply(self):
        active_rollout = self.rollout("active", "openai")
        shared_root_rollout = self.rollout("shared-root", "custom")
        shared_nested_rollout = self.rollout("shared-nested", "openai")
        root_db = self.database(
            "state_5.sqlite",
            [
                self.row("active", "openai", active_rollout, 300_000),
                self.row("shared", "custom", shared_root_rollout, 100_000),
            ],
        )
        nested_row = self.row(
            "shared",
            "openai",
            shared_nested_rollout,
            100_000,
            title="different-title",
            preview="different-preview",
            cwd=str(self.codex_home / "different-cwd"),
        )
        self.database("sqlite/state_5.sqlite", [nested_row])

        completed, report = self.run_script(
            "--active-thread-id", "active", "--apply", "--confirm-app-closed"
        )

        self.assertEqual(completed.returncode, 2)
        self.assertEqual(self.providers(root_db)["shared"], "custom")
        differing = report["database_errors"][0]["differing_threads"][0]
        self.assertEqual(
            set(differing["fields"]),
            {"model_provider", "rollout_path", "cwd", "title", "preview"},
        )

    def test_unreadable_canonical_database_blocks_auto_but_explicit_allows(self):
        rollout = self.rollout("current", "custom")
        good_db = self.database(
            "state_5.sqlite", [self.row("current", "custom", rollout, 100_000)]
        )
        bad_db = self.codex_home / "sqlite" / "state_5.sqlite"
        bad_db.parent.mkdir(parents=True)
        bad_db.write_bytes(b"not a sqlite database")

        completed, report = self.run_script("--target-provider", "openai")

        self.assertEqual(completed.returncode, 2)
        self.assertFalse(report["safe_to_apply"])
        self.assertEqual(
            next(item for item in report["state_db_candidates"] if item["selected"])[
                "quick_check"
            ],
            ["ok"],
        )
        self.assertTrue(report["database_errors"])

        completed, report = self.run_script(
            "--state-db", str(good_db), "--target-provider", "openai", *self.APPLY
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(self.providers(good_db), {"current": "openai"})

    def test_quick_check_non_ok_result_is_rejected(self):
        class BrokenConnection:
            def execute(self, statement):
                self_statement = statement.lower()
                if "quick_check" in self_statement:
                    return [("database disk image is malformed",)]
                raise AssertionError(statement)

            def close(self):
                pass

        with mock.patch.object(
            REPAIR, "connect_state_db", return_value=BrokenConnection()
        ):
            with self.assertRaisesRegex(REPAIR.RepairError, "quick_check failed"):
                REPAIR.inspect_state_db(self.codex_home / "state_5.sqlite")

    def test_apply_requires_closed_app_confirmation(self):
        rollout = self.rollout("current", "custom")
        db = self.database(
            "state_5.sqlite", [self.row("current", "custom", rollout, 100_000)]
        )

        completed, report = self.run_script(
            "--target-provider", "openai", "--apply"
        )

        self.assertEqual(completed.returncode, 2)
        self.assertEqual(report["mode"], "apply-blocked")
        self.assertTrue(report["preflight_safe_to_apply"])
        self.assertFalse(report["safe_to_apply"])
        self.assertTrue(report["apply_errors"])
        self.assertEqual(self.providers(db), {"current": "custom"})
        self.assertFalse((self.codex_home / "thread_restore_backups").exists())

    def test_row_added_during_backup_aborts_before_target_writes(self):
        current_rollout = self.rollout("current", "custom")
        late_rollout = self.rollout("late", "custom")
        db = self.database(
            "state_5.sqlite",
            [self.row("current", "custom", current_rollout, 100_000)],
        )
        late_row = self.row("late", "custom", late_rollout, 200_000)
        original_backup = REPAIR.create_backup

        def injecting_backup(*args, **kwargs):
            backup = original_backup(*args, **kwargs)
            self.insert_rows(db, [late_row])
            return backup

        with mock.patch.object(REPAIR, "create_backup", side_effect=injecting_backup):
            with self.assertRaisesRegex(REPAIR.RepairError, "thread set changed"):
                REPAIR.run(
                    self.args("--target-provider", "openai", *self.APPLY)
                )

        self.assertEqual(
            self.providers(db), {"current": "custom", "late": "custom"}
        )
        self.assertEqual(self.rollout_provider(current_rollout), "custom")
        self.assertFalse((self.codex_home / "session_index.jsonl").exists())

    def test_no_database_read_occurs_after_successful_commit(self):
        rollout = self.rollout("current", "custom")
        db = self.database(
            "state_5.sqlite", [self.row("current", "custom", rollout, 100_000)]
        )
        original_main_threads = REPAIR.main_threads
        calls = []

        def fail_fourth_read(con):
            calls.append(1)
            if len(calls) >= 4:
                raise sqlite3.OperationalError("injected post-commit read failure")
            return original_main_threads(con)

        with mock.patch.object(REPAIR, "main_threads", side_effect=fail_fourth_read):
            report, exit_code = REPAIR.run(
                self.args("--target-provider", "openai", *self.APPLY)
            )

        self.assertEqual(exit_code, 0)
        self.assertEqual(report["mode"], "apply")
        self.assertEqual(len(calls), 3)
        self.assertEqual(self.providers(db), {"current": "openai"})

    def test_post_commit_close_error_does_not_turn_success_into_fake_failure(self):
        rollout = self.rollout("current", "custom")
        db = self.database(
            "state_5.sqlite", [self.row("current", "custom", rollout, 100_000)]
        )
        original_connect = REPAIR.connect_state_db

        class CloseRaisesAfterClosing:
            def __init__(self, connection):
                self.connection = connection

            def __getattr__(self, name):
                return getattr(self.connection, name)

            def close(self):
                self.connection.close()
                raise sqlite3.OperationalError("injected close failure")

        def wrapped_connect(path, read_only=False):
            connection = original_connect(path, read_only=read_only)
            if read_only:
                return connection
            return CloseRaisesAfterClosing(connection)

        with mock.patch.object(REPAIR, "connect_state_db", side_effect=wrapped_connect):
            report, exit_code = REPAIR.run(
                self.args("--target-provider", "openai", *self.APPLY)
            )

        self.assertEqual(exit_code, 0)
        self.assertEqual(report["mode"], "apply")
        self.assertEqual(self.providers(db), {"current": "openai"})

    def test_index_write_failure_rolls_back_changed_rollout(self):
        rollout = self.rollout("current", "custom")
        original_rollout = rollout.read_bytes()
        db = self.database(
            "state_5.sqlite", [self.row("current", "custom", rollout, 100_000)]
        )
        index_path = self.codex_home / "session_index.jsonl"
        index_original = b'{"id":"unrelated","extra":true}\n'
        index_path.write_bytes(index_original)
        original_atomic_write = REPAIR.atomic_write_bytes

        def fail_index(path, content, expected_content=REPAIR.NO_EXPECTATION):
            if path.name == "session_index.jsonl":
                raise OSError("injected index write failure")
            return original_atomic_write(path, content, expected_content)

        with mock.patch.object(REPAIR, "atomic_write_bytes", side_effect=fail_index):
            with self.assertRaisesRegex(REPAIR.RepairError, "rollback was attempted"):
                REPAIR.run(
                    self.args("--target-provider", "openai", *self.APPLY)
                )

        self.assertEqual(self.providers(db), {"current": "custom"})
        self.assertEqual(rollout.read_bytes(), original_rollout)
        self.assertEqual(index_path.read_bytes(), index_original)

    def test_global_write_failure_rolls_back_database_rollout_and_index(self):
        rollout = self.rollout("current", "custom")
        db = self.database(
            "state_5.sqlite", [self.row("current", "custom", rollout, 100_000)]
        )
        index_path = self.codex_home / "session_index.jsonl"
        index_original = b'{"id":"unrelated","extra":true}\n'
        index_path.write_bytes(index_original)
        state_path = self.codex_home / ".codex-global-state.json"
        state_original = json.dumps(
            {
                "projectless-thread-ids": ["current"],
                "thread-workspace-root-hints": {"current": "C:/old"},
            }
        ).encode("utf-8")
        state_path.write_bytes(state_original)
        original_atomic_write = REPAIR.atomic_write_bytes

        def fail_global(path, content, expected_content=REPAIR.NO_EXPECTATION):
            if path.name == ".codex-global-state.json":
                raise OSError("injected global write failure")
            return original_atomic_write(path, content, expected_content)

        with mock.patch.object(REPAIR, "atomic_write_bytes", side_effect=fail_global):
            with self.assertRaisesRegex(REPAIR.RepairError, "rollback was attempted"):
                REPAIR.run(
                    self.args(
                        "--target-provider",
                        "openai",
                        "--merge-global-state",
                        *self.APPLY,
                    )
                )

        self.assertEqual(self.providers(db), {"current": "custom"})
        self.assertEqual(self.rollout_provider(rollout), "custom")
        self.assertEqual(index_path.read_bytes(), index_original)
        self.assertEqual(state_path.read_bytes(), state_original)

    def test_truncated_rollout_copy_is_detected_and_full_backup_restores_body(self):
        body = b'{"type":"message","payload":"must-survive"}\nSECOND-LINE\n'
        rollout = self.rollout("current", "custom", body)
        original = rollout.read_bytes()
        db = self.database(
            "state_5.sqlite", [self.row("current", "custom", rollout, 100_000)]
        )

        def truncate_copy(source, destination, length=0):
            destination.write(source.read(1))

        with mock.patch.object(REPAIR.shutil, "copyfileobj", side_effect=truncate_copy):
            with self.assertRaisesRegex(REPAIR.RepairError, "body verification failed"):
                REPAIR.run(
                    self.args("--target-provider", "openai", *self.APPLY)
                )

        self.assertEqual(rollout.read_bytes(), original)
        self.assertEqual(self.providers(db), {"current": "custom"})

    def test_rollout_type_must_be_session_meta(self):
        for include_type, record_type in ((False, "session_meta"), (True, "message")):
            with self.subTest(include_type=include_type, record_type=record_type):
                rollout = self.rollout(
                    "current",
                    "custom",
                    include_type=include_type,
                    record_type=record_type,
                )
                if not (self.codex_home / "state_5.sqlite").exists():
                    self.database(
                        "state_5.sqlite",
                        [self.row("current", "custom", rollout, 100_000)],
                    )
                completed, report = self.run_script("--target-provider", "openai")
                self.assertEqual(completed.returncode, 2)
                self.assertIn("session_meta", report["rollout_errors"][0]["error"])

    def test_nonstandard_json_constant_in_rollout_is_rejected(self):
        rollout = self.codex_home / "sessions" / "current.jsonl"
        rollout.parent.mkdir(parents=True)
        rollout.write_bytes(
            b'{"type":"session_meta","payload":{"id":"current","model_provider":NaN}}\n'
            b'{"type":"message"}\n'
        )
        self.database(
            "state_5.sqlite", [self.row("current", "custom", rollout, 100_000)]
        )

        completed, report = self.run_script("--target-provider", "openai")

        self.assertEqual(completed.returncode, 2)
        self.assertIn("non-standard JSON constant", report["rollout_errors"][0]["error"])

    def test_rollout_payload_id_must_match_database(self):
        rollout = self.rollout("current", "custom", payload_id="wrong")
        self.database(
            "state_5.sqlite", [self.row("current", "custom", rollout, 100_000)]
        )

        completed, report = self.run_script("--target-provider", "openai")

        self.assertEqual(completed.returncode, 2)
        self.assertIn("id mismatch", report["rollout_errors"][0]["error"])

    def test_rollout_outside_session_roots_is_rejected(self):
        rollout = self.rollout("current", "custom")
        outside = self.codex_home / "outside.jsonl"
        outside.write_bytes(rollout.read_bytes())
        self.database(
            "state_5.sqlite", [self.row("current", "custom", outside, 100_000)]
        )

        completed, report = self.run_script("--target-provider", "openai")

        self.assertEqual(completed.returncode, 2)
        self.assertIn("outside Codex", report["rollout_errors"][0]["error"])

    def test_rollout_symbolic_link_is_rejected(self):
        target = self.rollout("real", "custom")
        link = self.codex_home / "sessions" / "linked.jsonl"
        try:
            os.symlink(target, link)
            emulate_symlink = False
        except (OSError, NotImplementedError):
            link.write_bytes(target.read_bytes())
            emulate_symlink = True
        self.database(
            "state_5.sqlite", [self.row("linked", "custom", link, 100_000)]
        )

        if emulate_symlink:
            original_is_symlink = Path.is_symlink

            def fake_is_symlink(path):
                if os.path.normcase(str(path)) == os.path.normcase(str(link)):
                    return True
                return original_is_symlink(path)

            with mock.patch.object(Path, "is_symlink", fake_is_symlink):
                report, exit_code = REPAIR.run(
                    self.args("--target-provider", "openai")
                )
        else:
            completed, report = self.run_script("--target-provider", "openai")
            exit_code = completed.returncode

        self.assertEqual(exit_code, 2)
        self.assertIn("symbolic link", report["rollout_errors"][0]["error"])

    def test_rollout_parent_symbolic_link_is_rejected(self):
        parent = self.codex_home / "sessions" / "linked-parent"
        parent.mkdir(parents=True)
        rollout = parent / "current.jsonl"
        source = self.rollout("source", "custom")
        rollout.write_bytes(source.read_bytes())
        self.database(
            "state_5.sqlite", [self.row("current", "custom", rollout, 100_000)]
        )
        original_is_symlink = Path.is_symlink

        def fake_is_symlink(path):
            if os.path.normcase(str(path)) == os.path.normcase(str(parent)):
                return True
            return original_is_symlink(path)

        with mock.patch.object(Path, "is_symlink", fake_is_symlink):
            report, exit_code = REPAIR.run(self.args("--target-provider", "openai"))

        self.assertEqual(exit_code, 2)
        self.assertIn("symbolic link", report["rollout_errors"][0]["error"])

    def test_non_regular_rollout_path_is_rejected(self):
        directory = self.codex_home / "sessions" / "not-a-file"
        directory.mkdir(parents=True)
        self.database(
            "state_5.sqlite", [self.row("current", "custom", directory, 100_000)]
        )

        completed, report = self.run_script("--target-provider", "openai")

        self.assertEqual(completed.returncode, 2)
        self.assertIn("not a regular file", report["rollout_errors"][0]["error"])

    def test_archived_sessions_rollout_path_is_allowed(self):
        rollout = self.rollout("current", "custom", directory="archived_sessions")
        db = self.database(
            "state_5.sqlite", [self.row("current", "custom", rollout, 100_000)]
        )

        completed, _ = self.run_script("--target-provider", "openai", *self.APPLY)

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(self.providers(db), {"current": "openai"})

    def test_missing_rollout_blocks_apply_before_backup(self):
        missing = self.codex_home / "sessions" / "missing.jsonl"
        db = self.database(
            "state_5.sqlite", [self.row("missing", "custom", missing, 100_000)]
        )

        completed, report = self.run_script(
            "--target-provider", "openai", *self.APPLY
        )

        self.assertEqual(completed.returncode, 2)
        self.assertFalse(report["safe_to_apply"])
        self.assertEqual(self.providers(db), {"missing": "custom"})
        self.assertFalse((self.codex_home / "thread_restore_backups").exists())

    def test_malformed_session_index_blocks_apply(self):
        rollout = self.rollout("current", "custom")
        db = self.database(
            "state_5.sqlite", [self.row("current", "custom", rollout, 100_000)]
        )
        index_path = self.codex_home / "session_index.jsonl"
        original = b'{"id":"good"}\n{not-json}\n'
        index_path.write_bytes(original)

        completed, report = self.run_script(
            "--target-provider", "openai", *self.APPLY
        )

        self.assertEqual(completed.returncode, 2)
        self.assertTrue(report["session_index_errors"])
        self.assertEqual(index_path.read_bytes(), original)
        self.assertEqual(self.providers(db), {"current": "custom"})

    def test_invalid_utf8_session_index_blocks_apply(self):
        rollout = self.rollout("current", "custom")
        self.database(
            "state_5.sqlite", [self.row("current", "custom", rollout, 100_000)]
        )
        index_path = self.codex_home / "session_index.jsonl"
        original = b'\xff\xfe\n'
        index_path.write_bytes(original)

        completed, report = self.run_script(
            "--target-provider", "openai", *self.APPLY
        )

        self.assertEqual(completed.returncode, 2)
        self.assertTrue(report["session_index_errors"])
        self.assertEqual(index_path.read_bytes(), original)

    def test_nonstandard_json_constant_in_index_blocks_apply(self):
        rollout = self.rollout("current", "custom")
        self.database(
            "state_5.sqlite", [self.row("current", "custom", rollout, 100_000)]
        )
        index_path = self.codex_home / "session_index.jsonl"
        original = b'{"id":"current","extra":Infinity}\n'
        index_path.write_bytes(original)

        completed, report = self.run_script(
            "--target-provider", "openai", *self.APPLY
        )

        self.assertEqual(completed.returncode, 2)
        self.assertTrue(report["session_index_errors"])
        self.assertEqual(index_path.read_bytes(), original)

    def test_session_index_merge_preserves_order_unrelated_ids_and_extra_fields(self):
        old_rollout = self.rollout("old", "custom")
        current_rollout = self.rollout("current", "openai")
        self.database(
            "state_5.sqlite",
            [
                self.row("old", "custom", old_rollout, 100_000),
                self.row("current", "openai", current_rollout, 200_000),
            ],
        )
        index_path = self.codex_home / "session_index.jsonl"
        unrelated_raw = b'{ "id": "unrelated", "keep": [1, 2] }\r\n'
        selected_raw = b'{"id":"old","thread_name":"stale","extra":"keep"}\r\n'
        index_path.write_bytes(unrelated_raw + selected_raw)

        completed, _ = self.run_script(*self.APPLY)

        self.assertEqual(completed.returncode, 0, completed.stderr)
        updated = index_path.read_bytes()
        self.assertTrue(updated.startswith(unrelated_raw))
        entries = self.jsonl_entries(index_path)
        self.assertEqual([entry["id"] for entry in entries], ["unrelated", "old", "current"])
        self.assertEqual(entries[0]["keep"], [1, 2])
        self.assertEqual(entries[1]["extra"], "keep")
        self.assertEqual(entries[1]["thread_name"], "title-old")

    def test_session_index_preserves_existing_name_and_time_when_database_lacks_them(self):
        rollout = self.rollout("current", "custom")
        row = self.row("current", "custom", rollout, 0)
        row["title"] = ""
        row["preview"] = ""
        row["updated_at_ms"] = 0
        row["updated_at"] = 0
        self.database("state_5.sqlite", [row])
        index_path = self.codex_home / "session_index.jsonl"
        existing = {
            "id": "current",
            "thread_name": "Keep this name",
            "updated_at": "2024-01-02T03:04:05Z",
            "extra": 7,
        }
        index_path.write_text(json.dumps(existing) + "\n", encoding="utf-8")

        completed, _ = self.run_script(*self.APPLY)

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(self.jsonl_entries(index_path), [existing])

    def test_zero_main_threads_with_nonempty_index_fails_closed(self):
        self.database("state_5.sqlite", [])
        index_path = self.codex_home / "session_index.jsonl"
        original = b'{"id":"keep","extra":true}\n'
        index_path.write_bytes(original)

        completed, report = self.run_script("--target-provider", "openai", *self.APPLY)

        self.assertEqual(completed.returncode, 2)
        self.assertFalse(report["safe_to_apply"])
        self.assertEqual(report["main_threads"], 0)
        self.assertEqual(index_path.read_bytes(), original)

    def test_global_state_is_untouched_by_default_even_when_malformed(self):
        rollout = self.rollout("current", "custom")
        db = self.database(
            "state_5.sqlite", [self.row("current", "custom", rollout, 100_000)]
        )
        state_path = self.codex_home / ".codex-global-state.json"
        original = b"not-json-at-all"
        state_path.write_bytes(original)

        completed, report = self.run_script(
            "--target-provider", "openai", *self.APPLY
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(report["global_state"]["reason"], "not requested")
        self.assertEqual(state_path.read_bytes(), original)
        self.assertEqual(self.providers(db), {"current": "openai"})

    def test_global_state_opt_in_updates_only_evidence_backed_threads(self):
        current_rollout = self.rollout("current", "custom")
        other_rollout = self.rollout("other", "custom")
        current_row = self.row("current", "custom", current_rollout, 100_000)
        other_row = self.row("other", "custom", other_rollout, 200_000)
        self.database("state_5.sqlite", [current_row, other_row])
        existing = {
            "projectless-thread-ids": ["keep", "current"],
            "thread-workspace-root-hints": {
                "keep": "C:/keep",
                "current": "C:/stale",
            },
            "thread-projectless-output-directories": {"keep": "C:/keep/outputs"},
            "electron-saved-workspace-roots": ["C:/keep"],
            "project-order": ["C:/keep"],
            "unrelated": {"preserve": True},
        }
        state_path = self.codex_home / ".codex-global-state.json"
        state_path.write_text(json.dumps(existing), encoding="utf-8")

        completed, _ = self.run_script(
            "--target-provider",
            "openai",
            "--merge-global-state",
            *self.APPLY,
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        updated = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(updated["projectless-thread-ids"], ["keep", "current"])
        self.assertNotIn("other", updated["thread-workspace-root-hints"])
        self.assertEqual(
            updated["thread-workspace-root-hints"]["current"], current_row["cwd"]
        )
        self.assertEqual(updated["unrelated"], {"preserve": True})

    def test_projectless_evidence_alone_does_not_add_workspace_roots(self):
        rollout = self.rollout("current", "custom")
        self.database(
            "state_5.sqlite", [self.row("current", "custom", rollout, 100_000)]
        )
        state_path = self.codex_home / ".codex-global-state.json"
        state_path.write_text(
            json.dumps(
                {
                    "projectless-thread-ids": ["current"],
                    "electron-saved-workspace-roots": ["C:/keep"],
                    "project-order": ["C:/keep"],
                }
            ),
            encoding="utf-8",
        )

        completed, _ = self.run_script(
            "--target-provider",
            "openai",
            "--merge-global-state",
            *self.APPLY,
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        updated = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(updated["electron-saved-workspace-roots"], ["C:/keep"])
        self.assertEqual(updated["project-order"], ["C:/keep"])

    def test_provider_signal_conflict_requires_explicit_target(self):
        rollout = self.rollout("current", "openai")
        db = self.database(
            "state_5.sqlite", [self.row("current", "openai", rollout, 100_000)]
        )
        (self.codex_home / "config.toml").write_text(
            'model_provider = "custom"\n\n[model_providers.custom]\nname = "proxy"\n',
            encoding="utf-8",
        )

        completed, report = self.run_script()
        self.assertEqual(completed.returncode, 2)
        self.assertIn("Provider signals conflict", report["error"])

        completed, report = self.run_script(
            "--target-provider", "custom", *self.APPLY
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(report["target_provider_source"], "explicit --target-provider")
        self.assertEqual(self.providers(db), {"current": "custom"})

    def test_provider_ids_require_exact_case_and_close_typos_warn(self):
        rollout = self.rollout("current", "custom")
        self.database(
            "state_5.sqlite", [self.row("current", "custom", rollout, 100_000)]
        )
        (self.codex_home / "config.toml").write_text(
            'model_provider = "custom"\n\n[model_providers.custom]\nname = "proxy"\n',
            encoding="utf-8",
        )

        completed, report = self.run_script("--target-provider", "Custom")
        self.assertEqual(completed.returncode, 2)
        self.assertIn("case-sensitive", report["error"])

        completed, report = self.run_script("--target-provider", "custm")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertTrue(
            any("resembles known provider" in warning for warning in report["warnings"])
        )

    def test_top_level_provider_close_typo_is_rejected(self):
        rollout = self.rollout("current", "custom")
        self.database(
            "state_5.sqlite", [self.row("current", "custom", rollout, 100_000)]
        )
        (self.codex_home / "config.toml").write_text(
            'model_provider = "custm"\n\n[model_providers.custom]\nname = "proxy"\n',
            encoding="utf-8",
        )

        completed, report = self.run_script()

        self.assertEqual(completed.returncode, 2)
        self.assertIn("may be a typo", report["error"])

    def test_nested_toml_model_provider_is_not_top_level_signal(self):
        rollout = self.rollout("current", "openai")
        self.database(
            "state_5.sqlite", [self.row("current", "openai", rollout, 100_000)]
        )
        (self.codex_home / "config.toml").write_text(
            '[model_providers.custom]\nmodel_provider = "not-top-level"\n',
            encoding="utf-8",
        )

        completed, report = self.run_script()

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIsNone(report["configured_provider"])
        self.assertEqual(report["target_provider"], "openai")

    def test_python_39_fallback_parses_provider_key_not_nested_table_path(self):
        (self.codex_home / "config.toml").write_text(
            'model_provider = "custom"\n\n'
            '[model_providers.custom.options]\ntimeout = 10\n',
            encoding="utf-8",
        )

        with mock.patch.object(REPAIR, "tomllib", None):
            provider, keys = REPAIR.configured_provider(self.codex_home)

        self.assertEqual(provider, "custom")
        self.assertEqual(keys, {"custom"})

    def test_python_39_fallback_decodes_valid_quoted_provider(self):
        (self.codex_home / "config.toml").write_text(
            'model_provider = "foo\'bar!"\n', encoding="utf-8"
        )

        with mock.patch.object(REPAIR, "tomllib", None):
            provider, keys = REPAIR.configured_provider(self.codex_home)

        self.assertEqual(provider, "foo'bar!")
        self.assertEqual(keys, set())

    def test_python_39_fallback_fails_closed_on_escaped_provider(self):
        (self.codex_home / "config.toml").write_text(
            'model_provider = "foo\\u0021"\n', encoding="utf-8"
        )

        with mock.patch.object(REPAIR, "tomllib", None):
            with self.assertRaisesRegex(REPAIR.RepairError, "Escaped TOML strings"):
                REPAIR.configured_provider(self.codex_home)

    def test_python_39_explicit_target_can_override_unparsed_escaped_config(self):
        rollout = self.rollout("current", "custom")
        self.database(
            "state_5.sqlite", [self.row("current", "custom", rollout, 100_000)]
        )
        (self.codex_home / "config.toml").write_text(
            'model_provider = "foo\\u0021"\n', encoding="utf-8"
        )

        with mock.patch.object(REPAIR, "tomllib", None):
            report, exit_code = REPAIR.run(
                self.args("--target-provider", "foo!")
            )

        self.assertEqual(exit_code, 0)
        self.assertEqual(report["target_provider"], "foo!")
        self.assertTrue(
            any("explicit --target-provider" in warning for warning in report["warnings"])
        )

    def test_python_39_explicit_target_can_override_unparsed_escaped_provider_key(self):
        rollout = self.rollout("current", "custom")
        self.database(
            "state_5.sqlite", [self.row("current", "custom", rollout, 100_000)]
        )
        (self.codex_home / "config.toml").write_text(
            'model_provider = "foo!"\n\n'
            '[model_providers."foo\\u0021"]\nname = "proxy"\n',
            encoding="utf-8",
        )

        with mock.patch.object(REPAIR, "tomllib", None):
            report, exit_code = REPAIR.run(
                self.args("--target-provider", "foo!")
            )

        self.assertEqual(exit_code, 0)
        self.assertEqual(report["target_provider"], "foo!")
        self.assertTrue(
            any("explicit --target-provider" in warning for warning in report["warnings"])
        )

    def test_quoted_opaque_provider_key_is_supported_without_whitelist(self):
        rollout = self.rollout("current", "openai")
        db = self.database(
            "state_5.sqlite", [self.row("current", "openai", rollout, 100_000)]
        )
        (self.codex_home / "config.toml").write_text(
            'model_provider = "provider-x.42"\n\n'
            '[model_providers."provider-x.42"]\nname = "proxy"\n',
            encoding="utf-8",
        )

        completed, _ = self.run_script(
            "--target-provider", "provider-x.42", *self.APPLY
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(self.providers(db), {"current": "provider-x.42"})

    def test_null_provider_is_updated(self):
        null_rollout = self.rollout("null", None)
        current_rollout = self.rollout("current", "custom")
        db = self.database(
            "state_5.sqlite",
            [
                self.row("null", None, null_rollout, 100_000),
                self.row("current", "custom", current_rollout, 200_000),
            ],
        )

        completed, report = self.run_script(*self.APPLY)

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(report["sqlite_updates"], 1)
        self.assertEqual(self.providers(db), {"null": "custom", "current": "custom"})

    def test_archived_and_internal_threads_are_not_modified(self):
        current_rollout = self.rollout("current", "openai")
        internal_rollout = self.rollout("internal", "custom")
        archived_rollout = self.rollout("archived", "custom")
        db = self.database(
            "state_5.sqlite",
            [
                self.row("current", "openai", current_rollout, 300_000),
                self.row(
                    "internal",
                    "custom",
                    internal_rollout,
                    200_000,
                    thread_source="subagent",
                ),
                self.row(
                    "archived", "custom", archived_rollout, 100_000, archived=1
                ),
            ],
        )

        completed, report = self.run_script(*self.APPLY)

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(report["main_threads"], 1)
        self.assertEqual(
            self.providers(db),
            {"current": "openai", "internal": "custom", "archived": "custom"},
        )

    def test_python_39_syntax_and_runtime_api_compatibility_guard(self):
        source = SCRIPT.read_text(encoding="utf-8")
        ast.parse(source, filename=str(SCRIPT), feature_version=(3, 9))
        self.assertNotRegex(source, r"\.write_text\([^)]*newline\s*=")


if __name__ == "__main__":
    unittest.main()
