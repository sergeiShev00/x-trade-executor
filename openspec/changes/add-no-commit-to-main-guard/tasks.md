## 1. Guard

- [x] 1.1 Add `no-commit-to-branch` (`pre-commit/pre-commit-hooks` v6.0.0, `--branch main`) to `.pre-commit-config.yaml`; keep `ruff`, `ruff-format`, `pytest`.
- [x] 1.2 Set `minimum_pre_commit_version: "3.2.0"`.

## 2. Repo hygiene

- [x] 2.1 Add `.claude/settings.local.json` to `.gitignore`; untrack it with `git rm --cached` (kept on disk).

## 3. Verification

- [x] 3.1 `pre-commit validate-config` passes.
- [x] 3.2 `pre-commit run no-commit-to-branch --all-files` passes on the feature branch.

## 4. Tests / Bruno

- [x] 4.1 Tests: N/A (tooling-only change; the existing suite runs in the pre-commit hook).
- [x] 4.2 Bruno collection: N/A (no endpoint changes).
- [x] 4.3 Bruno E2E: N/A (no endpoint changes).
