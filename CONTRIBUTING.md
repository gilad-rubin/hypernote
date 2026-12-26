# Contributing

This page is for changing Hypernote itself. To use it in your project, start with
the [README](README.md).

## Set up

From a clone of this repository, install the development tier:

```bash
uv sync --extra dev
```

It adds the lint, type-check, test, and browser-validation tools to the default
install.

## Verify a change

```bash
uv run ruff check src/hypernote tests
uv run pyright
uv run python -m pytest -q
```

[Testing and Verification](dev/testing-and-verification.md) covers the live-server
and browser tests, which check shared-document behavior.

## Contributor discipline

- shared behavior should have one owner, usually the SDK for agent-facing observation rules
- command and payload variants should preserve one contract unless a difference is explicit and documented
- adapters should normalize valid upstream shape differences at the boundary
- tests should cover invariants across variants, not only the main workflow

## Contributor docs

- [Agent Contributor Guide](dev/agent-contributor.md)
- [Development Docs](dev/README.md)
- [Browser Regression Spec](docs/browser-regression-spec.md)
- [Release Process](dev/release.md)
