# Domain docs

Hypernote is a single-context repository.

## Before exploring

- Read the root `CONTEXT.md` for the canonical domain language.
- Read relevant ADRs under `docs/adr/` if that directory exists.
- Treat files under `docs/prd/` as intent, not evidence of shipped behavior.

Proceed silently when an optional ADR directory does not exist. Create domain
documentation lazily only when a term or durable decision gains real content.

## Vocabulary

Use the terms defined in `CONTEXT.md` in issues, specifications, tests, and code
review. In particular, keep Shared Document, Notebook File, Collaboration
Journal, Hypernote JupyterLab Server, Open Lab Tab, and Agent Automation distinct.

If proposed work conflicts with an ADR, surface that conflict explicitly rather
than silently overriding the decision.
