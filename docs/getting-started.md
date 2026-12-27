# Getting Started

## Install

Add Hypernote to the project that owns the notebooks, so that kernels and
notebook paths line up with it. The project needs a `pyproject.toml` and Python
3.11 through 3.13:

```bash
uv add --dev hypernote
```

The default install includes the JupyterLab integration stack Hypernote needs:
JupyterLab, shared-document support, server-side notebook execution, and the
Hypernote server extension.

Run every command on this page from that project's root. To change Hypernote
itself, see [Contributing](../CONTRIBUTING.md).

## Server prerequisite

Hypernote CLI and SDK talk to a running Hypernote-enabled JupyterLab server.
They do not start a server for normal commands.

Check first:

```bash
uv run hypernote setup doctor
```

For headless CLI/SDK work, `hypernote_api: ok`, `jupyter_server_nbmodel: ok`,
`jupyter_server_ydoc: ok`, and `jobs_endpoint: true` mean the server is usable.
`default_kernel` may be a kernelspec name such as `python` or a Python path.
`jupyter_collaboration` or `jupyter_docprovider` showing `missing` is not by
itself a blocker for headless execution.

If no Hypernote API is reachable, bootstrap the server:

```bash
# quiet automation form; omit --no-browser if you want setup to open JupyterLab
mkdir -p tmp
uv run hypernote setup serve --no-browser > tmp/hypernote-serve.log 2>&1 &
for _ in 1 2 3 4 5 6 7 8 9 10; do
  uv run hypernote setup doctor | grep -q '"hypernote_api"[[:space:]]*:[[:space:]]*"ok"' && break
  sleep 0.5
done
uv run hypernote setup doctor
```

Omit `--no-browser` when you want setup to open JupyterLab immediately. If an
agent starts a long-running server, redirect logs to `tmp/*.log` and surface only
the URL or a real startup failure.

`setup serve` is a local-only bootstrap command. It accepts loopback hosts such
as `127.0.0.1`, `localhost`, and `::1`; it rejects LAN and public bind addresses.
Jupyter generates an authentication token and the Hypernote CLI discovers it
from the matching local server automatically; `--token` remains available for
an explicitly configured server.
Run Hypernote behind a separately designed authenticated service rather than
using `setup serve` when remote access is required.

Servers launched by `setup serve` configure Jupyter's real-time collaboration journal as
temporary server-local state. Saved notebook contents and outputs still persist
in the `.ipynb`; unsaved live collaboration changes are not recovered through a
project-local database after a server crash.

## CLI happy path

Assuming `setup doctor` shows a usable server:

```bash
notebook_path="tmp/demo-$(date +%Y%m%d-%H%M%S).ipynb"
uv run hypernote create "$notebook_path" --empty --brief
uv run hypernote ix "$notebook_path" -s 'value = 20 + 22; print(value)' --brief
uv run hypernote status "$notebook_path" --brief
```

Use the path the user or workflow actually needs. The `tmp/demo-...` path is a
safe disposable default for examples, tests, and agent smoke checks.
`--brief` preserves cell `output_preview` while dropping hints, snapshot tokens,
and bulky raw payloads.

For agent smoke tests where the server should stay quiet, redirect server logs
and keep the run to setup, create, execute:

```bash
uv run hypernote setup doctor
# only if the Hypernote API is unreachable and quiet headless setup is desired:
mkdir -p tmp
uv run hypernote setup serve --no-browser > tmp/hypernote-serve.log 2>&1 &
for _ in 1 2 3 4 5 6 7 8 9 10; do
  uv run hypernote setup doctor | grep -q '"hypernote_api"[[:space:]]*:[[:space:]]*"ok"' && break
  sleep 0.5
done
uv run hypernote setup doctor
notebook_path="tmp/demo-$(date +%Y%m%d-%H%M%S).ipynb"
uv run hypernote create "$notebook_path" --empty --brief
uv run hypernote ix "$notebook_path" -s 'value = 20 + 22; print(value)' --brief
```

Then open `<server-from-setup-doctor>/lab/tree/<notebook-path>` if a browser
handoff is needed.
URL-encode path segments that contain spaces or special URL characters. Simple
workspace-relative paths such as `tmp/demo.ipynb` can be used directly.

Use:

- `ix` when you want to insert and run new code
- `exec` when you want to run existing cells by id
- `edit` when you want to change notebook structure without running it

For non-trivial multi-line cells, pipe source through stdin instead of forcing it
through `-s` shell quoting. Use this path for loops, long-running cells,
f-strings, nested quotes, and any source that is easy for the shell to corrupt:

```bash
cat <<'EOF' | uv run hypernote ix "$notebook_path" --brief
values = [13, 21, 34]
print(sum(values))
EOF
```

Batch mode is for known-good sequences. For exploratory work, keep using the
iterative `ix -> focused output read -> ix` loop; only switch to
`ix --cells-file` after the cells no longer need intermediate decisions.

For a known-good batch after an optional setup/import cell, use this sequence:

1. `create`
2. `ix` the setup/import cell first
3. `ix --cells-file ...` for the remaining cells
4. `cat --output CELL_ID` after failures to inspect the failed output, or
   `cat --no-outputs` when you only need partial notebook structure

`ix --cells-file` inserts and executes sequentially. Known-good setup cells can
live in the cells file too; split setup into its own `ix` when you need to
inspect it before continuing. If a code cell fails or awaits input, later cells
may not exist yet.
Cells-file output can include one compact result for each executed code cell plus
the final aggregate; markdown cells appear in the aggregate. Use `--brief` when
you want one final aggregate with per-cell `output_preview` values. Use batch
mode for known-good sequences rather than exploratory work.

The cells file is a JSON array. Each object supports `source`, optional `type` or
`cell_type` (`code` or `markdown`), and optional `id`. An `id` the notebook already
uses is refused, so to change an existing cell use `edit replace` and then `exec`:

```json
[
  {"id": "setup", "type": "code", "source": "value = 21 * 2\nprint(value)"},
  {"type": "code", "source": "print('batch-ok')"}
]
```

Run it with:

```bash
uv run hypernote ix "$notebook_path" --cells-file tmp/cells.json --brief
```

## SDK happy path

The CLI discovers the token that `setup serve` generated, but the SDK does not:
without one, `connect` fails with `403`. Pass `token=` to `connect`, or set
`HYPERNOTE_TOKEN`. When you export it before `setup serve`, the server, the CLI,
and the SDK all use the same token:

```bash
export HYPERNOTE_TOKEN="$(uv run python -c 'import secrets; print(secrets.token_hex(16))')"
```

For a server that is already running, `uv run jupyter server list` shows its token.

If you want an exactly empty notebook, create it first:

```bash
uv run hypernote create path/to/notebook.ipynb --empty --brief
```

```python
import json
import hypernote

path = "path/to/notebook.ipynb"
nb = hypernote.connect(path)
cell = nb.cells.insert_code("value = 20 + 22\nprint(value)", id="hello")
job = cell.run()
job.wait(timeout=60)

print(nb.status().summary)
print(json.dumps(nb.status().cell(cell.id).output_preview(full_output=True)))
```

`connect(..., create=True)` uses Jupyter's notebook creation path, which may add
a default blank code cell. If an exact empty notebook matters, create it first
with `uv run hypernote create PATH --empty`, then connect with
`hypernote.connect(PATH)`.

## Older notebooks

Notebooks older than nbformat 4.5 have no cell ids. Hypernote opens them as 4.5 and
gives each cell an id, so `status` shows ids you can pass to `exec` and `edit`.
Reading leaves the file as it is; the first edit or run saves it as 4.5.

## Key guarantee

Hypernote uses one logical notebook truth. A notebook may be:

- not currently open in a Lab tab
- already open in JupyterLab
- opened mid-execution

The notebook state, execution state, and outputs should still agree.

## Lifecycle expectation

- notebook contents and outputs persist in the `.ipynb` because Jupyter owns the document
- Jupyter's collaboration journal is temporary server-local state for servers launched by `setup serve`
- runtime state, jobs, and cell attribution are ephemeral Hypernote control-plane state
- stopping a runtime or restarting the server clears that control-plane state
- runtime creation resolves the requested kernel first, otherwise notebook metadata
  `kernelspec.name`, otherwise `python3`
- if notebook metadata changes after a runtime is already live, stop or restart the runtime
  to pick up the new kernelspec
