# Hypernote

- **JupyterLab-first** - Hypernote is a thin execution control plane for a Hypernote-enabled JupyterLab server.
- **One notebook truth** - notebook edits, execution, and late-open JupyterLab views all operate on the same logical document.
- **Agent-first surface** - the Python SDK is primary, and the CLI is a thin shell over it.
- **Ephemeral control plane** - Jupyter owns durable `.ipynb` contents and outputs; Hypernote owns in-memory runtimes, jobs, and attribution.
- **Temporary collaboration journal** - `setup serve` keeps Jupyter RTC updates in server-local temp storage, not repo-root databases.

## Quick start

Run these commands in your own project, the one whose code and packages the
notebooks should use. It needs Python 3.11 through 3.13 and a `pyproject.toml`.
In an empty folder, make one first:

```bash
uv init --python 3.13
```

Install Hypernote as a development dependency:

```bash
uv add --dev "hypernote>=0.6.0" "jupyter-server-nbmodel==0.1.1a4"
```

Hypernote 0.6.0 requires that exact prerelease of `jupyter-server-nbmodel`; without
naming it, `uv` before 0.12 skips prereleases and installs the older Hypernote 0.5.0.

This also installs what Hypernote runs on: JupyterLab, shared-document support,
and server-side notebook execution.

Start the server in the background and wait until it answers:

```bash
mkdir -p tmp
uv run hypernote setup serve --no-browser > tmp/hypernote-serve.log 2>&1 &
for _ in 1 2 3 4 5 6 7 8 9 10; do
  uv run hypernote setup doctor | grep -q '"hypernote_api"[[:space:]]*:[[:space:]]*"ok"' && break
  sleep 0.5
done
uv run hypernote setup doctor
```

The last command reports a usable server:

```json
{
  "server": "http://127.0.0.1:8888",
  "hypernote_api": "ok",
  "jupyter_server_nbmodel": "ok",
  "jupyter_server_ydoc": "ok",
  "jobs_endpoint": true,
  "jupyterlab": "ok",
  "jupyter_collaboration": "missing",
  "jupyter_docprovider": "missing",
  "default_kernel": "python"
}
```

The two `missing` lines do not stop you from running notebooks from the CLI or SDK.

Create a notebook, run a cell in it, and read its state:

```bash
uv run hypernote create tmp/demo.ipynb --empty --brief
uv run hypernote ix tmp/demo.ipynb -s 'value = 20 + 22; print(value)' --brief
uv run hypernote status tmp/demo.ipynb --brief
```

Each command prints one line of JSON. `ix` inserts the cell, runs it, and returns
its output. Formatted for reading, with ids that will differ in your run:

```json
{
  "command": "ix",
  "path": "tmp/demo.ipynb",
  "status": "succeeded",
  "job_id": "02f251dab2eb",
  "cell_ids": ["1b694672a32d"],
  "cells": [
    {
      "id": "1b694672a32d",
      "type": "code",
      "execution_count": 1,
      "output_count": 1,
      "has_error_output": false,
      "output_preview": "42"
    }
  ]
}
```

`status` then reports `"executed_cells":1` and `"failed_cells":0`. The notebook is a
normal `.ipynb` file at `tmp/demo.ipynb`; use any path in your project instead.

The Python SDK opens the same notebook. Save this as `sdk_demo.py`:

```python
import hypernote

nb = hypernote.connect("tmp/demo.ipynb")
print(nb.status().summary)
```

Unlike the CLI, the SDK does not find the server's token by itself. Copy it from the
URL that `uv run jupyter server list` prints, then run the file with it:

```bash
HYPERNOTE_TOKEN="<token>" uv run python sdk_demo.py
```

- If `setup doctor` already reports `"hypernote_api": "ok"` before you start,
  a server is running and you can skip `setup serve`.
- If the server does not start, the reason is in `tmp/hypernote-serve.log`.
- To open JupyterLab in your browser, leave out `--no-browser`.
- With `ix`, `--brief` keeps each cell's `output_preview` and leaves out hints, snapshot
  tokens, and raw output payloads.

`setup serve` is local-only: it accepts loopback hosts such as `127.0.0.1`,
`localhost`, and `::1`, and rejects LAN or public bind addresses. Jupyter
generates an authentication token, and later Hypernote CLI commands find it when
`--server` points at that server.

## What you get

- a notebook-first Python SDK and an agent-first CLI over it
- a Jupyter server extension for execution and runtime control
- a JupyterLab that stays usable while Hypernote runs cells
- one kernel per notebook, stopped after an hour in which it ran nothing
- job polling and `input()` round-trips without an open Lab tab

## Mental model

Jupyter owns:

- notebook persistence
- shared YDoc document state
- temporary collaboration journal state for live RTC updates
- kernel and session primitives
- notebook rendering in JupyterLab

Hypernote owns:

- runtime lifecycle around a notebook
- job coordination and stdin round-trips
- actor attribution
- SDK, CLI, and thin REST handlers

## Documentation

- [Getting Started](https://github.com/gilad-rubin/hypernote/blob/master/docs/getting-started.md)
- [CLI Reference](https://github.com/gilad-rubin/hypernote/blob/master/docs/cli.md)
- [SDK Reference](https://github.com/gilad-rubin/hypernote/blob/master/docs/sdk.md)
- [Runtime Model](https://github.com/gilad-rubin/hypernote/blob/master/docs/runtime-model.md)

Agents that only need to create, run, recover, or open notebooks can stop after
the first three pages.

To change Hypernote itself, see [Contributing](https://github.com/gilad-rubin/hypernote/blob/master/CONTRIBUTING.md).
