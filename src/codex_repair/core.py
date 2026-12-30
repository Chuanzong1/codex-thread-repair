from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import tomllib
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable


class RepairError(RuntimeError):
    """Raised when a repair precondition or validation fails."""


@dataclass(frozen=True)
class CodexPaths:
    home: Path
    database: Path
    config: Path
    global_state: Path
    session_index: Path
    sessions: Path
    archived_sessions: Path
    backup_root: Path


@dataclass(frozen=True)
class ThreadRecord:
    id: str
    title: str
    provider: str
    archived: bool
    cwd: str
    source: str
    thread_source: str
    agent_path: str
    rollout_path: str
    updated_at: int
    updated_at_ms: int
    subagent: bool


@dataclass
class Diagnosis:
    codex_home: str
    database: str
    database_integrity: str
    active_provider: str
    root_thread_count: int
    archived_thread_count: int
    provider_counts: dict[str, int]
    active_provider_mismatch_count: int
    active_provider_mismatches: list[dict[str, object]]
    session_index_count: int
    missing_from_session_index: list[str]
    extra_in_session_index: list[str]
    existing_unregistered_cwds: list[str]
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass
class RepairResult:
    operation: str
    changed_count: int
    backup_directory: str
    details: dict[str, object]

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def discover_paths(
    codex_home: str | os.PathLike[str] | None = None,
    backup_root: str | os.PathLike[str] | None = None,
) -> CodexPaths:
    home = Path(codex_home or os.environ.get("CODEX_HOME") or (Path.home() / ".codex")).expanduser()
    if not home.is_dir():
        raise RepairError(f"Codex data directory does not exist: {home}")

    databases = list(home.glob("state_*.sqlite"))
    if not databases:
        raise RepairError(f"No state_*.sqlite database found in {home}")

    def database_key(path: Path) -> tuple[int, float]:
        try:
            number = int(path.stem.split("_")[-1])
        except ValueError:
            number = -1
        return number, path.stat().st_mtime

    database = max(databases, key=database_key)
    default_backup_root = Path.home() / "Documents" / "CodexThreadRepair" / "backups"
    return CodexPaths(
        home=home,
        database=database,
        config=home / "config.toml",
        global_state=home / ".codex-global-state.json",
        session_index=home / "session_index.jsonl",
        sessions=home / "sessions",
        archived_sessions=home / "archived_sessions",
        backup_root=Path(backup_root).expanduser() if backup_root else default_backup_root,
    )


def active_provider(paths: CodexPaths) -> str:
    if not paths.config.is_file():
        return "openai"
    try:
        with paths.config.open("rb") as handle:
            config = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise RepairError(f"Cannot parse {paths.config}: {exc}") from exc
    value = config.get("model_provider", "openai")
    if not isinstance(value, str) or not value.strip():
        raise RepairError("model_provider must be a non-empty string")
    return value.strip()


def _connect_readonly(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    return connection


def _thread_columns(connection: sqlite3.Connection) -> set[str]:
    return {str(row[1]) for row in connection.execute("PRAGMA table_info(threads)")}


def _is_subagent(source: str, thread_source: str, agent_path: str) -> bool:
    if thread_source.casefold() == "subagent" or bool(agent_path.strip()):
        return True
    if "subagent" in source.casefold():
        return True
    try:
        parsed = json.loads(source)
    except (json.JSONDecodeError, TypeError):
        return False
    return isinstance(parsed, dict) and "subagent" in parsed


def load_threads(paths: CodexPaths) -> tuple[str, list[ThreadRecord]]:
    connection = _connect_readonly(paths.database)
    try:
        integrity = str(connection.execute("PRAGMA integrity_check").fetchone()[0])
        if integrity != "ok":
            return integrity, []
        columns = _thread_columns(connection)
        required = {"id", "model_provider"}
        if not required.issubset(columns):
            raise RepairError(f"Unsupported threads schema; missing columns: {sorted(required - columns)}")

        wanted = {
            "id": "''",
            "title": "''",
            "first_user_message": "''",
            "model_provider": "''",
            "archived": "0",
            "cwd": "''",
            "source": "''",
            "thread_source": "''",
            "agent_path": "''",
            "rollout_path": "''",
            "updated_at": "0",
            "updated_at_ms": "0",
        }
        expressions = [name if name in columns else f"{fallback} AS {name}" for name, fallback in wanted.items()]
        rows = connection.execute(f"SELECT {', '.join(expressions)} FROM threads").fetchall()
    finally:
        connection.close()

    threads: list[ThreadRecord] = []
    for row in rows:
        source = str(row["source"] or "")
        thread_source = str(row["thread_source"] or "")
        agent_path = str(row["agent_path"] or "")
        title = str(row["title"] or row["first_user_message"] or "Untitled task")
        threads.append(
            ThreadRecord(
                id=str(row["id"]),
                title=" ".join(title.split()),
                provider=str(row["model_provider"] or ""),
                archived=bool(row["archived"]),
                cwd=_strip_windows_extended_prefix(str(row["cwd"] or "")),
                source=source,
                thread_source=thread_source,
                agent_path=agent_path,
                rollout_path=_strip_windows_extended_prefix(str(row["rollout_path"] or "")),
                updated_at=int(row["updated_at"] or 0),
                updated_at_ms=int(row["updated_at_ms"] or 0),
                subagent=_is_subagent(source, thread_source, agent_path),
            )
        )
    return integrity, threads


def _strip_windows_extended_prefix(value: str) -> str:
    return value[4:] if value.startswith("\\\\?\\") else value


def _read_session_index(path: Path) -> tuple[dict[str, dict[str, object]], list[str]]:
    records: dict[str, dict[str, object]] = {}
    warnings: list[str] = []
    if not path.is_file():
        return records, [f"Session index is missing: {path}"]
    with path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
                records[str(record["id"])] = record
            except (json.JSONDecodeError, KeyError, TypeError) as exc:
                warnings.append(f"Invalid session index line {line_number}: {exc}")
    return records, warnings


def _load_global_state(path: Path) -> tuple[dict[str, object], list[str]]:
    if not path.is_file():
        return {}, [f"Global state is missing: {path}"]
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {}, [f"Cannot parse global state: {exc}"]
    if not isinstance(value, dict):
        return {}, ["Global state root is not an object"]
    return value, []


def _project_roots(state: dict[str, object]) -> list[str]:
    projects = state.get("local-projects", {})
    if not isinstance(projects, dict):
        return []
    roots: list[str] = []
    for project in projects.values():
        if not isinstance(project, dict):
            continue
        for root in project.get("rootPaths", []):
            roots.append(_normal_path(str(root)))
    return roots


def _normal_path(value: str) -> str:
    return os.path.normcase(os.path.normpath(_strip_windows_extended_prefix(value.strip())))


def diagnose(paths: CodexPaths) -> Diagnosis:
    integrity, threads = load_threads(paths)
    if integrity != "ok":
        return Diagnosis(
            codex_home=str(paths.home),
            database=str(paths.database),
            database_integrity=integrity,
            active_provider="unknown",
            root_thread_count=0,
            archived_thread_count=0,
            provider_counts={},
            active_provider_mismatch_count=0,
            active_provider_mismatches=[],
            session_index_count=0,
            missing_from_session_index=[],
            extra_in_session_index=[],
            existing_unregistered_cwds=[],
            warnings=["Database integrity check failed; no repair is allowed."],
        )

    provider = active_provider(paths)
    root_threads = [thread for thread in threads if not thread.subagent]
    counts: dict[str, int] = {}
    for thread in root_threads:
        counts[thread.provider] = counts.get(thread.provider, 0) + 1

    mismatches = [thread for thread in root_threads if not thread.archived and thread.provider != provider]
    index, index_warnings = _read_session_index(paths.session_index)
    root_ids = {thread.id for thread in root_threads}
    state, state_warnings = _load_global_state(paths.global_state)
    registered = _project_roots(state)
    unregistered: set[str] = set()
    for thread in root_threads:
        if not thread.cwd or not Path(thread.cwd).is_dir():
            continue
        normal_cwd = _normal_path(thread.cwd)
        if not any(normal_cwd == root or normal_cwd.startswith(root.rstrip(os.sep) + os.sep) for root in registered):
            unregistered.add(thread.cwd)

    mismatch_rows = [
        {
            "id": thread.id,
            "title": thread.title,
            "provider": thread.provider,
            "cwd": thread.cwd,
        }
        for thread in sorted(mismatches, key=lambda item: (item.provider, item.title.casefold()))
    ]
    return Diagnosis(
        codex_home=str(paths.home),
        database=str(paths.database),
        database_integrity=integrity,
        active_provider=provider,
        root_thread_count=len(root_threads),
        archived_thread_count=sum(1 for thread in root_threads if thread.archived),
        provider_counts=dict(sorted(counts.items())),
        active_provider_mismatch_count=len(mismatches),
        active_provider_mismatches=mismatch_rows,
        session_index_count=len(index),
        missing_from_session_index=sorted(root_ids - set(index)),
        extra_in_session_index=sorted(set(index) - root_ids),
        existing_unregistered_cwds=sorted(unregistered, key=str.casefold),
        warnings=index_warnings + state_warnings,
    )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _safe_copy(source: Path, destination: Path) -> None:
    if not source.exists():
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    if source.is_dir():
        shutil.copytree(source, destination)
    else:
        shutil.copy2(source, destination)


def _new_backup_directory(paths: CodexPaths, operation: str) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    suffix = uuid.uuid4().hex[:8]
    directory = paths.backup_root / f"{operation}-{stamp}-{suffix}"
    directory.mkdir(parents=True, exist_ok=False)
    return directory


def _sqlite_online_backup(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    src = _connect_readonly(source)
    dst = sqlite3.connect(destination)
    try:
        src.backup(dst)
        integrity = str(dst.execute("PRAGMA integrity_check").fetchone()[0])
        if integrity != "ok":
            raise RepairError(f"Backup database integrity check failed: {integrity}")
    finally:
        dst.close()
        src.close()


def create_backup(
    paths: CodexPaths,
    operation: str,
    affected_threads: Iterable[ThreadRecord] = (),
    full_sessions: bool = False,
) -> Path:
    backup = _new_backup_directory(paths, operation)
    _sqlite_online_backup(paths.database, backup / paths.database.name)
    _safe_copy(paths.config, backup / "config.toml")
    _safe_copy(paths.global_state, backup / paths.global_state.name)
    _safe_copy(paths.session_index, backup / "session_index.jsonl")

    if full_sessions:
        _safe_copy(paths.sessions, backup / "sessions")
        _safe_copy(paths.archived_sessions, backup / "archived_sessions")
    else:
        allowed_root = paths.home.resolve()
        for thread in affected_threads:
            if not thread.rollout_path:
                continue
            rollout = Path(thread.rollout_path)
            try:
                rollout.resolve().relative_to(allowed_root)
            except (OSError, ValueError):
                continue
            if rollout.is_file():
                _safe_copy(rollout, backup / "sessions" / rollout.name)

    files = [path for path in backup.rglob("*") if path.is_file()]
    manifest = {
        "status": "backup-created",
        "operation": operation,
        "created_at": datetime.now(tz=timezone.utc).isoformat(),
        "codex_home": str(paths.home),
        "database": str(paths.database),
        "files": {str(path.relative_to(backup)): _sha256(path) for path in files},
    }
    _atomic_write_json(backup / "backup-manifest.json", manifest)
    return backup


def _atomic_write_text(path: Path, text: str) -> None:
    temp = path.with_name(path.name + ".codex-repair-tmp")
    path.parent.mkdir(parents=True, exist_ok=True)
    with temp.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)


def _atomic_write_json(path: Path, value: object) -> None:
    _atomic_write_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def normalize_provider(
    paths: CodexPaths,
    source_provider: str,
    target_provider: str,
    include_archived: bool = False,
) -> RepairResult:
    source_provider = source_provider.strip()
    target_provider = target_provider.strip()
    if not source_provider or not target_provider or source_provider == target_provider:
        raise RepairError("Source and target providers must be non-empty and different")

    integrity, threads = load_threads(paths)
    if integrity != "ok":
        raise RepairError(f"Database integrity check failed: {integrity}")
    candidates = [
        thread
        for thread in threads
        if not thread.subagent
        and thread.provider == source_provider
        and (include_archived or not thread.archived)
    ]
    if not candidates:
        raise RepairError(f"No matching top-level tasks use provider {source_provider!r}")

    backup = create_backup(paths, "provider-normalization", candidates, full_sessions=False)
    connection = sqlite3.connect(paths.database, timeout=30)
    connection.execute("PRAGMA busy_timeout=30000")
    try:
        connection.execute("BEGIN IMMEDIATE")
        changed = 0
        for thread in candidates:
            cursor = connection.execute(
                "UPDATE threads SET model_provider=? WHERE id=? AND model_provider=?",
                (target_provider, thread.id, source_provider),
            )
            if cursor.rowcount != 1:
                raise RepairError(f"Concurrent change detected for task {thread.id}")
            changed += 1
        post_integrity = str(connection.execute("PRAGMA integrity_check").fetchone()[0])
        if post_integrity != "ok":
            raise RepairError(f"Post-write database integrity check failed: {post_integrity}")
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

    result = RepairResult(
        operation="normalize-provider",
        changed_count=changed,
        backup_directory=str(backup),
        details={
            "source_provider": source_provider,
            "target_provider": target_provider,
            "include_archived": include_archived,
            "thread_ids": [thread.id for thread in candidates],
            "titles": [thread.title for thread in candidates],
            "database_integrity": "ok",
        },
    )
    _atomic_write_json(backup / "repair-manifest.json", result.to_dict())
    return result


def codex_desktop_running() -> bool:
    if os.name != "nt":
        return False
    command = (
        "$items = @(Get-Process -ErrorAction SilentlyContinue | Where-Object { "
        "$_.Path -like '*\\OpenAI.Codex_*' }); "
        "if ($items.Count -gt 0) { exit 0 } else { exit 1 }"
    )
    completed = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return completed.returncode == 0


def _thread_updated_iso(thread: ThreadRecord) -> str:
    if thread.updated_at_ms:
        timestamp = thread.updated_at_ms / 1000
    else:
        timestamp = thread.updated_at
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _rebuild_session_index(paths: CodexPaths, root_threads: list[ThreadRecord]) -> None:
    existing, _ = _read_session_index(paths.session_index)
    lines: list[str] = []
    for thread in sorted(root_threads, key=lambda item: (item.updated_at_ms or item.updated_at * 1000, item.id)):
        existing_name = str(existing.get(thread.id, {}).get("thread_name") or "").strip()
        name = existing_name or thread.title or "Untitled task"
        name = " ".join(name.split())
        if len(name) > 120:
            name = name[:119] + "…"
        record = {"id": thread.id, "thread_name": name, "updated_at": _thread_updated_iso(thread)}
        lines.append(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
    _atomic_write_text(paths.session_index, "\n".join(lines) + "\n")
    verified, warnings = _read_session_index(paths.session_index)
    if warnings or len(verified) != len(root_threads):
        raise RepairError(f"Rebuilt session index validation failed: {warnings}")


def _project_id(root: str) -> str:
    return "local-" + hashlib.sha256(root.encode("utf-8")).hexdigest()[:32]


def _repair_projects(
    paths: CodexPaths,
    root_threads: list[ThreadRecord],
    register_existing_cwds: bool,
) -> dict[str, int]:
    state, warnings = _load_global_state(paths.global_state)
    if warnings:
        raise RepairError("; ".join(warnings))
    projects = state.setdefault("local-projects", {})
    if not isinstance(projects, dict):
        raise RepairError("local-projects is not an object")

    saved_roots = state.setdefault("electron-saved-workspace-roots", [])
    project_order = state.setdefault("project-order", [])
    if not isinstance(saved_roots, list) or not isinstance(project_order, list):
        raise RepairError("Project root or ordering state is invalid")

    added_projects = 0
    if register_existing_cwds:
        known = _project_roots(state)
        for thread in root_threads:
            if not thread.cwd or not Path(thread.cwd).is_dir():
                continue
            cwd_normal = _normal_path(thread.cwd)
            if any(cwd_normal == root or cwd_normal.startswith(root.rstrip(os.sep) + os.sep) for root in known):
                continue
            project_id = _project_id(thread.cwd)
            if project_id not in projects:
                now_ms = int(datetime.now(tz=timezone.utc).timestamp() * 1000)
                projects[project_id] = {
                    "id": project_id,
                    "name": Path(thread.cwd).name or thread.cwd,
                    "rootPaths": [thread.cwd],
                    "createdAt": now_ms,
                    "updatedAt": now_ms,
                }
                added_projects += 1
            if thread.cwd not in saved_roots:
                saved_roots.append(thread.cwd)
            if project_id not in project_order:
                project_order.append(project_id)
            known.append(cwd_normal)

    roots_with_ids: list[tuple[str, str, str]] = []
    for project_id, project in projects.items():
        if not isinstance(project, dict):
            continue
        for root in project.get("rootPaths", []):
            roots_with_ids.append((_normal_path(str(root)), str(project_id), str(root)))

    hints = state.setdefault("thread-workspace-root-hints", {})
    assignments = state.setdefault("thread-project-assignments", {})
    if not isinstance(hints, dict) or not isinstance(assignments, dict):
        raise RepairError("Thread project mapping state is invalid")

    assigned = 0
    for thread in root_threads:
        if not thread.cwd:
            continue
        normal_cwd = _normal_path(thread.cwd)
        matches = [
            item
            for item in roots_with_ids
            if normal_cwd == item[0] or normal_cwd.startswith(item[0].rstrip(os.sep) + os.sep)
        ]
        if not matches:
            continue
        _, project_id, original_root = max(matches, key=lambda item: len(item[0]))
        hints[thread.id] = original_root
        assignments[thread.id] = {
            "projectKind": "local",
            "projectId": project_id,
            "pendingCoreUpdate": False,
        }
        assigned += 1

    electron = state.setdefault("electron-persisted-atom-state", {})
    if isinstance(electron, dict):
        preferences = electron.setdefault("flat-project-sidebar-preferences-v1", {})
        if isinstance(preferences, dict):
            preferences.update({"chatSortMode": "recent", "initialized": True, "mode": "project", "projectSortMode": "recent"})
        electron["sidebar-project-list-expanded-v1"] = True

    _atomic_write_json(paths.global_state, state)
    verified, verify_warnings = _load_global_state(paths.global_state)
    if verify_warnings or not isinstance(verified.get("thread-project-assignments"), dict):
        raise RepairError("Global state post-write validation failed")
    return {"assigned_threads": assigned, "added_projects": added_projects}


def rebuild_index_and_projects(
    paths: CodexPaths,
    repair_projects: bool = True,
    register_existing_cwds: bool = False,
    allow_running_for_tests: bool = False,
) -> RepairResult:
    if not allow_running_for_tests and codex_desktop_running():
        raise RepairError("Codex desktop is still running. Fully exit it before advanced repair.")
    integrity, threads = load_threads(paths)
    if integrity != "ok":
        raise RepairError(f"Database integrity check failed: {integrity}")
    root_threads = [thread for thread in threads if not thread.subagent]
    if not root_threads:
        raise RepairError("No top-level tasks were found")

    backup = create_backup(paths, "index-project-repair", root_threads, full_sessions=True)
    _rebuild_session_index(paths, root_threads)
    project_details = {"assigned_threads": 0, "added_projects": 0}
    if repair_projects:
        project_details = _repair_projects(paths, root_threads, register_existing_cwds)

    result = RepairResult(
        operation="rebuild-index-and-projects",
        changed_count=len(root_threads),
        backup_directory=str(backup),
        details={
            "root_thread_count": len(root_threads),
            "archived_thread_count": sum(1 for thread in root_threads if thread.archived),
            "database_integrity": "ok",
            "repair_projects": repair_projects,
            "register_existing_cwds": register_existing_cwds,
            **project_details,
        },
    )
    _atomic_write_json(backup / "repair-manifest.json", result.to_dict())
    return result


def format_diagnosis(report: Diagnosis) -> str:
    lines = [
        f"Codex directory: {report.codex_home}",
        f"State database: {report.database}",
        f"Database integrity: {report.database_integrity}",
        f"Active provider: {report.active_provider}",
        f"Top-level tasks: {report.root_thread_count} (archived: {report.archived_thread_count})",
        "Provider counts: " + (", ".join(f"{key}={value}" for key, value in report.provider_counts.items()) or "none"),
        f"Active, non-archived tasks on another provider: {report.active_provider_mismatch_count}",
        f"Session index rows: {report.session_index_count}",
        f"Missing from session index: {len(report.missing_from_session_index)}",
        f"Extra session index rows: {len(report.extra_in_session_index)}",
        f"Existing unregistered working directories: {len(report.existing_unregistered_cwds)}",
    ]
    if report.active_provider_mismatches:
        lines.append("\nProvider mismatch tasks:")
        for item in report.active_provider_mismatches:
            lines.append(f"- [{item['provider']}] {item['title']} ({item['id']})")
    if report.existing_unregistered_cwds:
        lines.append("\nUnregistered directories:")
        lines.extend(f"- {path}" for path in report.existing_unregistered_cwds)
    if report.warnings:
        lines.append("\nWarnings:")
        lines.extend(f"- {warning}" for warning in report.warnings)
    return "\n".join(lines)

