# Module Map

## Python package

- [hypernote/sdk.py](/hypernote/sdk.py)
  - public notebook-first SDK
- [hypernote/errors.py](/hypernote/errors.py)
  - public exceptions
- [hypernote/cli/main.py](/hypernote/cli/main.py)
  - agent-first CLI over the SDK
- [hypernote/execution_orchestrator.py](/hypernote/execution_orchestrator.py)
  - shared-document access, job orchestration, execution integration
- [hypernote/runtime_manager.py](/hypernote/runtime_manager.py)
  - notebook runtime lifecycle and room state
- [hypernote/server/handlers.py](/hypernote/server/handlers.py)
  - HTTP handlers
- [hypernote/server/extension.py](/hypernote/server/extension.py)
  - Jupyter server extension wiring
- [hypernote/actor_ledger.py](/hypernote/actor_ledger.py)
  - actor attribution

## Frontend

- [jupyterlab_hypernote/src/client.ts](/jupyterlab_hypernote/src/client.ts)
- [jupyterlab_hypernote/src/status_widget.ts](/jupyterlab_hypernote/src/status_widget.ts)
- [jupyterlab_hypernote/src/index.ts](/jupyterlab_hypernote/src/index.ts)

These files are the JupyterLab-side integration surface, not the source of notebook truth.
