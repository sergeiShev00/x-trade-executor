## 1. Bruno environments

- [x] 1.1 Replace `bruno/environments/dev.yml.example` with `bruno/environments/dev.bru.example` (`vars { baseUrl: http://localhost:8003 }`).
- [x] 1.2 Replace `bruno/e2e/environments/e2e.yml.example` with `bruno/e2e/environments/e2e.bru.example` (`vars { baseUrl: http://localhost:8003 }`).
- [x] 1.3 Add `bruno/environments/dev.bru` and `bruno/e2e/environments/e2e.bru` to `.gitignore`; create local untracked copies from the templates.

## 2. Docs

- [x] 2.1 Document the Bruno setup (copy templates) and `bru run --env e2e` in `README.md`.

## 3. Verification

- [x] 3.1 `git check-ignore` confirms the local `dev.bru` / `e2e.bru` files are ignored; only `*.bru.example` are tracked.
- [x] 3.2 `bru run --env e2e` in `bruno/e2e` loads the environment (runs green if the service answers on `localhost:8003`).

## 4. Tests / Bruno

- [x] 4.1 Tests: N/A (tooling-only change; the existing suite runs in the pre-commit hook).
- [x] 4.2 Bruno collection: environment templates converted (no request changes).
- [x] 4.3 Bruno E2E: environment template converted; E2E run verified per 3.2.
