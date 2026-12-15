# x-trade-executor

## Bruno

- `bruno/` contains the manual GUI collection.
- `bruno/e2e/` contains the E2E scenarios, which run with the CLI only.

Environments use Bruno's native `.bru` format. The Bruno CLI cannot read YAML environments.
Only the `*.bru.example` templates are committed. Copy them to create your local environments,
which are gitignored:

```bash
cp bruno/environments/dev.bru.example bruno/environments/dev.bru
cp bruno/e2e/environments/e2e.bru.example bruno/e2e/environments/e2e.bru
```

To run the E2E scenarios against a service running on `localhost:8003`:

```bash
cd bruno/e2e
bru run --env e2e
```
