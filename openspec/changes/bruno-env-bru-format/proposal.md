## Why

Bruno CLI 4.3 cannot read YAML environments, so `bru run --env e2e` fails with the current
`bruno/environments/dev.yml.example` and `bruno/e2e/environments/e2e.yml.example` templates.
The project convention (root `CLAUDE.md`, x-shared-infra templates) is Bruno's native `.bru`
environment format.

## What Changes

- Replace `bruno/environments/dev.yml.example` with `bruno/environments/dev.bru.example`.
- Replace `bruno/e2e/environments/e2e.yml.example` with `bruno/e2e/environments/e2e.bru.example`.
- Both templates use the native `vars { baseUrl: http://localhost:8003 }` format, based on the
  x-shared-infra templates, with the port set to 8003.
- Gitignore the actual `bruno/environments/dev.bru` and `bruno/e2e/environments/e2e.bru`.
- Document the Bruno setup and the E2E run command in `README.md`.

No API, database, messaging or runtime behavior change.

## Impact

| Area | Impact |
|------|--------|
| Bruno GUI / CLI | Copy `*.bru.example` to `*.bru` locally; `bru run --env e2e` works |
| API / DB / RabbitMQ | None |
