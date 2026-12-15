## Why

All work must land on `main` through pull requests (decision 2026-12-15). GitHub branch
protection is not available on the free plan for private repos, so the guard has to be local.
Personal Claude Code settings must never be committed (decision 2026-12-15).

## What Changes

- Add the `no-commit-to-branch` hook (`pre-commit/pre-commit-hooks` v6.0.0, `--branch main`)
  to `.pre-commit-config.yaml`, next to the existing `ruff` and `pytest` hooks.
- Set `minimum_pre_commit_version: "3.2.0"` (required by pre-commit-hooks v6; the dev
  dependency provides 4.x).
- Stop tracking `.claude/settings.local.json` (file stays on disk) and add it to `.gitignore`.

No API, database, messaging or runtime behavior change.

## Impact

| Area | Impact |
|------|--------|
| Local git | `git commit` on `main` is rejected once `pre-commit install` has been run |
| API / DB / RabbitMQ | None |
