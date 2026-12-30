# Repository guidance

- Preserve the backup-first and fail-closed behavior.
- Never add code that reads or copies `auth.json`.
- Treat Codex SQLite and global-state schemas as unstable internal formats.
- Any new mutation must have a read-only diagnostic, an automatic backup, strict preconditions, and post-write validation.
- Tests must use temporary synthetic Codex homes. Never use a developer's real `%USERPROFILE%\.codex` in automated tests.
- Keep runtime dependencies at zero when practical; PyInstaller is a build-only dependency.

