from __future__ import annotations

import argparse
import json
import sqlite3
import sys

from .core import (
    RepairError,
    diagnose,
    discover_paths,
    format_diagnosis,
    normalize_provider,
    rebuild_index_and_projects,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Backup-first Codex desktop thread recovery")
    parser.add_argument("--codex-home", help="Codex data directory (default: CODEX_HOME or ~/.codex)")
    parser.add_argument("--backup-root", help="Directory for repair backups")
    subparsers = parser.add_subparsers(dest="command", required=True)

    diagnose_parser = subparsers.add_parser("diagnose", help="Run read-only diagnostics")
    diagnose_parser.add_argument("--json", action="store_true", help="Print JSON")

    provider_parser = subparsers.add_parser("normalize-provider", help="Normalize task provider metadata")
    provider_parser.add_argument("--source", required=True, help="Existing provider id")
    provider_parser.add_argument("--target", required=True, help="Target provider id")
    provider_parser.add_argument("--include-archived", action="store_true")
    provider_parser.add_argument("--yes", action="store_true", help="Confirm the repair")

    rebuild_parser = subparsers.add_parser("rebuild-index", help="Rebuild the session index and project mappings")
    rebuild_parser.add_argument("--repair-projects", action="store_true", help="Repair mappings for registered projects")
    rebuild_parser.add_argument("--register-existing-cwds", action="store_true", help="Register existing task working directories as projects")
    rebuild_parser.add_argument("--yes", action="store_true", help="Confirm the repair")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        paths = discover_paths(args.codex_home, args.backup_root)
        if args.command == "diagnose":
            report = diagnose(paths)
            print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2) if args.json else format_diagnosis(report))
            return 0 if report.database_integrity == "ok" else 2

        if not args.yes:
            raise RepairError("Mutation requires --yes after reviewing diagnose output")
        if args.command == "normalize-provider":
            result = normalize_provider(paths, args.source, args.target, args.include_archived)
        elif args.command == "rebuild-index":
            result = rebuild_index_and_projects(
                paths,
                repair_projects=args.repair_projects,
                register_existing_cwds=args.register_existing_cwds,
            )
        else:
            parser.error("Unknown command")
            return 2
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
        return 0
    except (RepairError, OSError, sqlite3.Error) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
