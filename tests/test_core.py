from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from codex_repair.core import (
    diagnose,
    discover_paths,
    normalize_provider,
    rebuild_index_and_projects,
)


class CoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.codex = self.root / ".codex"
        self.backups = self.root / "backups"
        self.codex.mkdir()
        (self.codex / "sessions").mkdir()
        (self.codex / "archived_sessions").mkdir()
        (self.codex / "config.toml").write_text('model_provider = "openai"\n', encoding="utf-8")

        self.project = self.root / "project"
        self.project.mkdir()
        project_id = "local-test"
        state = {
            "local-projects": {
                project_id: {"id": project_id, "name": "project", "rootPaths": [str(self.project)]}
            },
            "electron-saved-workspace-roots": [str(self.project)],
            "project-order": [project_id],
            "thread-workspace-root-hints": {},
            "thread-project-assignments": {},
        }
        (self.codex / ".codex-global-state.json").write_text(json.dumps(state), encoding="utf-8")
        (self.codex / "session_index.jsonl").write_text(
            json.dumps({"id": "old", "thread_name": "Old", "updated_at": "2026-01-01T00:00:00Z"}) + "\n",
            encoding="utf-8",
        )

        database = self.codex / "state_5.sqlite"
        connection = sqlite3.connect(database)
        connection.execute(
            """
            CREATE TABLE threads (
                id TEXT PRIMARY KEY,
                title TEXT,
                first_user_message TEXT,
                model_provider TEXT NOT NULL,
                archived INTEGER NOT NULL DEFAULT 0,
                cwd TEXT,
                source TEXT,
                thread_source TEXT,
                agent_path TEXT,
                rollout_path TEXT,
                updated_at INTEGER,
                updated_at_ms INTEGER
            )
            """
        )
        rows = [
            ("old", "Old task", "", "openai", 0, str(self.project), "vscode", "", "", "", 100, 0),
            ("hidden", "Hidden task", "", "openai_http", 0, str(self.project), "vscode", "", "", "", 200, 0),
            ("archived", "Archived task", "", "openai_http", 1, str(self.project), "vscode", "", "", "", 300, 0),
            ("sub", "Internal subagent", "", "openai_http", 0, str(self.project), '{"subagent":{}}', "subagent", "/root/sub", "", 400, 0),
        ]
        connection.executemany("INSERT INTO threads VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        connection.commit()
        connection.close()
        self.paths = discover_paths(self.codex, self.backups)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_diagnose_reports_provider_mismatch_and_index_gap(self) -> None:
        report = diagnose(self.paths)
        self.assertEqual(report.database_integrity, "ok")
        self.assertEqual(report.root_thread_count, 3)
        self.assertEqual(report.active_provider_mismatch_count, 1)
        self.assertEqual(report.active_provider_mismatches[0]["id"], "hidden")
        self.assertEqual(set(report.missing_from_session_index), {"hidden", "archived"})

    def test_normalize_provider_is_backup_first_and_excludes_archived_and_subagents(self) -> None:
        result = normalize_provider(self.paths, "openai_http", "openai")
        self.assertEqual(result.changed_count, 1)
        backup = Path(result.backup_directory)
        self.assertTrue((backup / "state_5.sqlite").is_file())
        self.assertTrue((backup / "repair-manifest.json").is_file())

        connection = sqlite3.connect(self.paths.database)
        providers = dict(connection.execute("SELECT id, model_provider FROM threads"))
        connection.close()
        self.assertEqual(providers["hidden"], "openai")
        self.assertEqual(providers["archived"], "openai_http")
        self.assertEqual(providers["sub"], "openai_http")

    def test_rebuild_index_filters_subagents_and_repairs_project_mapping(self) -> None:
        result = rebuild_index_and_projects(
            self.paths,
            repair_projects=True,
            register_existing_cwds=False,
            allow_running_for_tests=True,
        )
        self.assertEqual(result.changed_count, 3)
        records = [json.loads(line) for line in self.paths.session_index.read_text(encoding="utf-8").splitlines()]
        self.assertEqual({record["id"] for record in records}, {"old", "hidden", "archived"})
        state = json.loads(self.paths.global_state.read_text(encoding="utf-8"))
        assignments = state["thread-project-assignments"]
        self.assertEqual(set(assignments), {"old", "hidden", "archived"})
        self.assertTrue(Path(result.backup_directory, "sessions").is_dir())


if __name__ == "__main__":
    unittest.main()

