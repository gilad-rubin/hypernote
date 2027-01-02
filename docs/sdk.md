# SDK Reference

The SDK is notebook-first.

## Entry point

Connect to an existing or pre-created notebook:

```python
import hypernote

nb = hypernote.connect("path/to/notebook.ipynb")
```

`connect` uses the server at `server=`, else `HYPERNOTE_SERVER`, else
`http://127.0.0.1:8888`, and the token in `token=`, else `HYPERNOTE_TOKEN`. Unlike
the CLI, it does not discover the token that `setup serve` generated.

Use the notebook path your workflow needs. Temporary `tmp/*.ipynb` paths are
useful for examples and tests, but they are not required.

To create a notebook through the SDK as a convenience, pass `create=True`:

```python
nb = hypernote.connect("path/to/notebook.ipynb", create=True)
```

Depending on the live notebook model, `create=True` may add a default blank code
cell. If exact empty state matters, create the notebook with
`uv run hypernote create PATH --empty --brief`, then connect with
`hypernote.connect(PATH)`.

## Main objects

### `Notebook`

- `path`
- `cells`
- `runtime`
- `run(*cell_ids)`
- `run_all()`
- `restart()`
- `interrupt()`
- `snapshot()`
- `status(full=False, full_source=False, max_output_chars=400)`
- `diff(snapshot=..., full=False, full_source=False, max_output_chars=400)`
- `to_dict()` (equivalent to `status(full=True).to_dict()`)

### `CellCollection`

- `nb.cells["id"]`
- iteration
- `insert_code(...)`
- `insert_markdown(...)`

An `id` that the notebook already uses raises `HypernoteError`. To change that
cell, use `nb.cells["id"].replace(...)`.

Notebooks older than nbformat 4.5 have no cell ids. Hypernote opens them as 4.5 and
gives each cell an id made from its text, so reading the notebook again returns the
same ids. Reading leaves the file as it is; the first edit or run saves it as 4.5.

### `CellHandle`

- `id`
- `type`
- `source`
- `outputs`
- `execution_count`
- `replace(...)`
- `move(...)`
- `delete()`
- `clear_outputs()`
- `run()`
- `to_dict()`

`replace`, `delete`, `move` and `clear_outputs` raise `StaleCellError`, and change
nothing, when the cell's text is not what this `actor_id` last read or wrote. Its
`current_source` is the text the cell has now:

```python
cell = nb.cells["step-1"]
draft = cell.source
try:
    cell.replace(draft.replace("x = 1", "x = 2"))
except hypernote.StaleCellError:
    cell.replace(cell.source.replace("x = 1", "x = 2"))
```

`cell.source`, `cell.to_dict()`, `nb.status()` and `nb.diff()` count as reads of the
cells they return. `nb.cells["id"]` alone, iteration, `cell.outputs` and `nb.snapshot()`
do not. A status without `full` or `full_source` clips a long source, and a clipped read
never counts: read `cell.source` first. All four also refuse a cell with text that was
not read in full since the server started.

A notebook handle remembers the text it read, so two handles with the same `actor_id`
can't overwrite each other's edits. To base a write on text from elsewhere, pass
`expected_source_hash=`, which wins over what was read. It is the `source_hash` of a cell
in `nb.status(full_source=True)`, or the `ETag` of `GET .../cells/ID` over HTTP, where it
goes in `If-Match`. Still give scripts that share a notebook their own `actor_id` in
`connect(...)`, so that each edit shows who made it.

Only code cells have outputs and run: `clear_outputs()`, `run()` and `nb.run(id)`
raise `HypernoteError` for a markdown or raw cell.

### `Runtime`

- `status`
- `recoverable`
- `session_id`
- `kernel_id`
- `kernel_name`
- `ensure()`
- `stop()`
- `to_dict()`

`Runtime` reflects live notebook-scoped control-plane state. It is not durable across runtime stop or server restart.
`Runtime.ensure()` reopens against the notebook's current metadata kernelspec.
A runtime stops by itself after an hour in which its kernel ran nothing, also when
`ensure()` or `restart()` opened it, so a script does not have to stop it.
`Runtime.stop()` is idempotent when there is no runtime to stop: on a notebook whose kernel was
never opened it is a pure no-op (returns the runtime without raising). `Notebook.restart()`
therefore works on such a notebook — its stop step no-ops and its subsequent ensure step brings
up the fresh kernel.

### `Job`

- `id`
- `status`
- `cell_ids`
- `wait()`
- `refresh()`
- `send_stdin(...)`
- `to_dict()`

`Job` is a live coordination handle backed by Hypernote's in-memory ledger. It is intended for current execution flow and recent status, not long-term history.
`Job.wait(timeout=...)` raises `ExecutionTimeoutError` with the job id, last known status, and
CLI recovery hints for `job get` and `cat`.
A job that `nb.interrupt()` or JupyterLab's Stop ended has the status
`JobStatus.INTERRUPTED`; one whose cell raised its own error has `JobStatus.FAILED`.

For agent scripts, prefer a bounded wait:

```python
job.wait(timeout=60)
```

## Observation model

- `nb.status()` returns current notebook state
- `nb.status(full=True)` includes full source and outputs
- `nb.status(max_output_chars=2000)` reads up to 2,000 characters of each output, and
  `full_source=True` reads complete source; pass the same limit to the preview helpers
  below, which cannot show more than was read. `0` means no limit
- `snap = nb.snapshot()` captures a diff baseline
- `nb.diff(snapshot=snap)` returns changed cells only

For the smallest human confirmation after a run, prefer `nb.status().summary`.
Use `nb.status(full=True)` only when you need full source/output details.
Default status, snapshot, and non-full diff calls request server-side summaries:
raw outputs are replaced before HTTP serialization, while exact server-computed
source/output hashes preserve change detection beyond the preview boundary.
Rich summaries expose `data_keys` plus `data_sizes` character counts per MIME
type.
`aggregates()` and `compact_dict()` include the snapshot token used by `diff`;
that is useful for tooling but noisier than the summary string.
Preview helpers return structured dictionaries for tools, not raw stdout
strings; for example, `cell.output_preview(full_output=True)` includes fields
such as `text`, `truncated`, and character counts.
`full_output=True` can preserve all text already present in a `CellStatus`, but
it cannot expand a server-side summary back into raw output. Build the status
with `nb.status(full=True)` when the complete payload is required.
The CLI's `--brief` mode uses the same preview helpers so agents still see the
cell result while avoiding bulky raw outputs and hints.

### Summary-first helpers

`NotebookStatus` and `CellStatus` now expose compact observation helpers so the CLI and SDK
consumers can share the same summary/truncation rules instead of re-encoding them in each adapter.

- `status.aggregates()`
  - top-level counts and runtime state for the notebook
- `status.compact_cells(full_source=False, include_outputs=False, full_output=False, failed_only=False, query=None, max_output_chars=400)`
  - filtered, compact cell summaries with source/output previews
- `status.compact_dict(full_source=False, include_outputs=False, full_output=False, failed_only=False, query=None, max_output_chars=400, include_details=False)`
  - notebook aggregates plus compact cells in one payload
- `status.cell(cell_id)`
  - look up a specific `CellStatus` by id
- `CellStatus.from_handle(cell)`
  - build SDK observation state from a live `CellHandle`
- `cell.has_error_output()`
  - whether the cell's outputs include an error
- `cell.source_preview(full=False, limit=...)`
  - truncated or full source preview for one cell
- `cell.output_preview(max_chars=400, full_output=False)`
  - truncated or full output preview for one cell
- `cell.compact_dict(full_source=False, include_outputs=False, full_output=False, max_output_chars=400)`
  - compact source/output view for one cell
- `cell.output_payload(max_chars=400, full_output=False, tail=False)`
  - focused output-only view for one cell, with optional tail preview
- `cell.output_mime_bundles(max_content_chars=None)`
  - raw MIME bundle view of one cell's outputs; the explicit "give me everything" escape hatch
- `cell.mime_bundle_payload(max_content_chars=None)`
  - focused MIME-bundle payload for one cell, mirroring `output_payload`
- `cell.save_image_outputs(directory)`
  - decode and write one cell's image outputs to files, returning the saved paths
- `status.save_image_outputs(directory)`
  - write image outputs from every cell into one directory

These helpers are intended for agent-oriented observation and tooling layers. They preserve
the notebook-first object model while centralizing truncation, error detection, and focused-read
rules in the SDK.

### Rich output access

Text previews stay summary-first, so plots, HTML, and images stored in the
notebook are exposed through two explicit escape hatches:

- `cell.output_mime_bundles()` returns each output as
  `{"output_type", "data", "metadata"}` with the notebook MIME payloads —
  including base64 images — intact. Stream and error outputs are normalized
  into `text/plain` entries with `stream_name` / `ename` / `evalue` metadata.
  Pass `max_content_chars=N` for transport-friendly reads; truncated entries
  gain a `data_truncated` map of original character counts.
- `cell.save_image_outputs(directory)` decodes `image/png` and `image/jpeg`
  base64 payloads to real image bytes, writes `image/svg+xml` as text, and
  returns the written paths so an agent can open the rendered plot directly.

Both require raw outputs: build the status with `nb.status(full=True)` or
`CellStatus.from_handle(cell)`. Statuses built with `full=False` hold
summarized outputs and raise `HypernoteError` from these helpers.

```python
status = nb.status(full=True)
paths = status.cell(cell.id).save_image_outputs("tmp/plots")
bundles = status.cell(cell.id).output_mime_bundles()
```

## Public errors

- `HypernoteError`
- `NotebookNotFoundError`
- `CellNotFoundError`
- `StaleCellError`
- `RuntimeUnavailableError`
- `ExecutionTimeoutError`
- `InputNotExpectedError`
