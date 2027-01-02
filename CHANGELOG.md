# Changelog

All notable changes to this project will be documented in this file.

## Unreleased

### Changed

- `edit replace`, `edit delete`, `edit move` and `edit clear-outputs`, and the SDK and
  HTTP calls behind them, need the writer to have read a cell that has text, or to have
  written it, since the server started. Before, a cell nobody had read could be
  overwritten unseen.
- A `GET` of a cell, the cells or the document counts as reading them only with `peek=0`.
  Clients up to 0.7.0 never send it, so against this server they can only change cells
  that they wrote themselves or that are empty: upgrade them together with the server.
- `cat --full --human` and `status --full --human` print a cell's source line by line.
  Before, they joined its lines into one.

### Added

- A write can name the text it is based on: `--expected-source-hash` in the four `edit`
  commands, `expected_source_hash=` in the SDK, and `If-Match` over HTTP. It is refused
  when the cell holds any other text, even when agents share an actor id. `cat` and
  `status` print the `source_hash` of each cell they show exactly, a cell's `ETag` is the
  same hash, and the SDK sends it by itself for cells it read.

### Fixed

- An agent can no longer overwrite what someone typed in a cell since the agent last
  read it. Replacing, deleting or moving such a cell, or clearing its outputs, is
  refused with the cell's current text and changes nothing, whoever changed the cell:
  a person in JupyterLab, another agent or an edit to the file. The CLI exits 1, the
  SDK raises `StaleCellError`, and HTTP answers 409 with `current_source` and
  `current_source_hash`.
- An HTTP request whose body is not a JSON object is refused with a 400 and changes
  nothing. Before, a broken body counted as an empty one, so a write could go through
  without the `expected_source_hash` it named. An empty body still means no options.
- Replacing a cell's source or clearing its outputs keeps what a person is typing in
  that cell at the same moment. Before, the whole cell was swapped for a new one.
- A cell run in JupyterLab right after its kernel started or restarted keeps all its
  output. Before, the first lines could be missing, or the cell could show nothing
  and never finish.
- JupyterLab's Restart, and the automatic restart after a crash, free a notebook whose
  cell was running even if Hypernote never ran a cell in it. Before, later cells
  could wait for ever.
- Interactive output, such as an iframe, a script or a widget, shows as soon as its
  cell runs, whoever runs it, and still shows when the notebook is opened again.
  Before, it stayed empty until you chose Trust Notebook. Output saved in a notebook
  file that did not run here stays untrusted.
- A cell keeps all its output when its notebook file changes outside Jupyter while it
  runs. Before, printed output could be lost, and the job and every later one could
  wait for ever.
- Restarting the server no longer doubles the cells of a notebook that is open in a
  browser tab. The tab now says that its session expired and offers to reload, and the
  reloaded notebook is the saved file. What was typed while the server was down is not
  in it.
- A kernel that stops, however it is stopped, no longer leaves its connection open in the
  server. Before, each one left threads and sockets behind, and a server that had
  started many kernels used more and more CPU.

## 0.7.0 - 2026-12-27

### Changed

- Releases publish to PyPI via Trusted Publishing (OIDC) with PEP 740
  attestations; the stored `PYPI_API_TOKEN` secret is no longer used and can
  be deleted. The publish job runs in the `pypi` environment, so a required
  reviewer there becomes a human approval gate for every release.
- The git tag and GitHub release are now created only after PyPI accepts the
  artifacts (previously they were public before the upload ran), and release
  notes come from this changelog instead of auto-generated commit lists. A
  release without a matching changelog section fails before anything is
  published.
- Artifacts are gated before publishing: `twine check --strict`, a manifest
  allowlist, and an isolated wheel install that asserts the exact version and
  the Jupyter server extension entry point.
- The sdist now ships only `src/`, `README.md`, `CHANGELOG.md`, and `LICENSE`; it
  previously included the entire repository (dev notes, docs, CI config,
  agent instruction files).
- A job that `hypernote interrupt`, `nb.interrupt()` or JupyterLab's Stop ended
  has the status `interrupted`; before, it was `failed`. The CLI still exits
  with 1 for both.
- A kernel unused for an hour is stopped however it was opened. Before,
  `runtime.ensure()`, `restart()` and `hypernote runtime ensure` kept it until
  the server stopped.
- Running a markdown or raw cell, or clearing its outputs, is refused with HTTP
  400 (`HypernoteError` in the SDK).
- Hypernote requires `jupyter-server-ydoc` below 2.4, which moved the document
  locks Hypernote now shares with JupyterLab.
- Hypernote requires the stable `jupyter-server-nbmodel` 0.1.2 instead of the
  prerelease 0.1.1a4, so `uv add --dev hypernote` installs the latest Hypernote.
  Before, `uv` could skip 0.6.0 for its prerelease requirement and install 0.5.0.
- Hypernote requires JupyterLab 4.6.1 or later. The JupyterLab extension in
  `jupyter-server-nbmodel` 0.1.2 does not load on older ones, and notebooks do not
  open in the browser without it.
- `nb.status()` and `nb.diff()` take `max_output_chars` and `full_source`, which set
  how much of each cell they read.
- The package ships its MIT license and its type information (`py.typed`), and
  declares the `tornado` and `jupyter-core` dependencies it already used.

### Fixed

- `status` and `cat` show as much output as `--max-output` asks for, and `0` means no
  limit. Before, anything above 400 characters was cut at 400 without `--full-output`.
- `cat --full` shows the complete source. Before, it was cut at 120 characters.
- A cell that is running or queued when the notebook's last JupyterLab tab closes
  keeps its output, whether Hypernote or a person started it. Before, output from
  about a minute after the tab closed was lost, though the job said `succeeded`.
- Hypernote checks its pinned `jupyter-server-nbmodel` when the server starts, as
  0.6.0 meant to; the check was never called. This needs `jupyter-server` 2.16.
- Notebooks older than nbformat 4.5, which have no cell ids, can be read, edited
  and run. Before, `status` and every edit or run of a cell failed. They get ids
  when opened, and the first edit or run saves them as 4.5.
- Requests that start, stop or open the same notebook at the same moment share one
  kernel and one document. Before, simultaneous first runs could start several
  kernels and fail, and simultaneous first edits could be lost.
- Running a markdown or raw cell no longer hangs the job and blocks the notebook's
  queue.
- A run no longer fails when a person's cell keeps the kernel busy for 30 seconds,
  and no longer takes the replies and outputs of a cell a person runs from
  JupyterLab.
- Interrupting a cell that waits for `input()` ends its job. Before, the job stayed
  `awaiting_input`.
- A cell the kernel aborted is no longer reported as `succeeded`.
- Interrupts and stdin replies are recorded as finished, and no longer stay
  `queued` or push older jobs out of the job history.
- Inserted, replaced, moved and created text cells no longer get `outputs` and
  `execution_count`, which made the notebook invalid.
- Moving a cell to a missing target, or relative to itself, no longer deletes
  the cell. The same applies to any move in a notebook older than nbformat 4.5.
- JupyterLab's Stop button and `hypernote interrupt` stop code that a Lab
  console, VS Code or another client runs on a kernel Hypernote has used, and an
  interrupt no longer makes the next Hypernote run hang. A Hypernote cell
  waiting in a top-level `await` can be stopped too.
- A kernel crash, restart or shutdown fails the running job and adds a
  `KernelDied` error output to its cell. Before, a crash or shutdown left the
  job `running` and blocked the notebook's queue.
- Inserting a cell with an id already in use is refused with HTTP 409. Before,
  the old cell was returned and the new source was stored under a random id. A
  cell posted without an id now gets one.
- The PyPI publish-only job disables setup-uv caching, preventing successful
  publications from being reported as failed during empty-cache cleanup.

## 0.6.0 - 2026-07-11

Notebook observation is now bounded before it crosses the server boundary, so
agents can inspect pathological rich output without flooding HTTP, stdout, or
context. Runtime control is stricter about preserving the kernel selected for a
job, and the packaged local server now enforces its loopback-only security
boundary.

### Added

- Compact cells reads now return bounded text previews, per-MIME character
  counts, and exact source/output hashes for snapshot and diff correctness.
- CLI JSON output has a 2 MiB default ceiling: oversized payloads are written
  beneath disposable `tmp/` storage with owner-only permissions, and stdout
  receives a bounded pointer. `--no-output-limit` is the explicit escape hatch.
- Pull requests now run lint and static type checks, Python 3.11-3.13 unit tests,
  live/browser integration, and an installed-wheel smoke test.
- `SKILL.md` includes a source-grounded Superposition-in-notebooks recipe.

### Changed

- Default `status`, `cat`, snapshot, and compact diff reads use server-side
  summaries. Explicit full-output, MIME, and image-saving reads remain raw.
- `setup serve` is explicitly local-only: loopback hosts are accepted, remote
  bind addresses are rejected, and Jupyter's XSRF protection remains enabled.
  Jupyter generates the local authentication token and later Hypernote CLI
  commands discover it from the matching user-private server record.
- Hypernote declares Python 3.11-3.13 support and pins
  `jupyter-server-nbmodel` to the private contract verified by the integration
  suite. Missing required nbmodel internals now fail extension startup.
- CI actions are pinned to immutable revisions with least-privilege workflow
  permissions. Release automation now rejects an unprepared version instead of
  editing and pushing source outside the release PR.

### Fixed

- Idle runtime collection no longer stops a detached runtime with an active
  job.
- Cell moves mutate only the moved shared-document cell rather than replacing
  the complete notebook document.
- List-form Jupyter stream output emits only the newly appended suffix.
- Queued execution and stdin replies reject a disappeared or replacement
  runtime instead of silently creating or rebinding to a kernel.
- The execution orchestrator now owns background job tasks and drains them at
  shutdown, preventing garbage-collected jobs and permanently active runtimes.
- `cat --full-output` no longer raises `NameError` for long ANSI-decorated text.
- `hypernote.__version__` now reflects the installed package metadata instead
  of a stale hard-coded value.
- Summary hashing no longer allocates an output-sized serialized copy of large
  MIME values.

## 0.5.0 - 2026-06-14

Agents can now see rich cell outputs, not just text previews: raw MIME bundles
and decoded images are first-class. Execution commands also became
script-friendly — a failed run now exits nonzero instead of hiding the failure
in JSON — and `restart` works on a notebook whose kernel was never opened.

### Added

- Rich (non-text) cell outputs are now inspectable by agents. The SDK gains
  `CellStatus.output_mime_bundles()` as the raw MIME-bundle escape hatch behind
  the summary-first previews, plus `CellStatus.save_image_outputs(directory)`
  and `NotebookStatus.save_image_outputs(directory)` to decode and write image
  outputs (png, jpeg, svg) to files.
- `hypernote cat` gains `--mime CELL_ID` for raw output MIME bundles (base64
  payloads truncated at `--max-output` unless `--full-output`) and
  `--save-images DIR` to write image outputs to files and report the saved
  paths, so agents can read rendered plots directly.
- `cat` appends a contextual `--save-images` hint when listed cells contain
  image outputs.

### Changed

- Execution commands (`run-all`, `restart-run-all`, `exec`, `ix`, and
  `job await`) now exit `1` when a job ends `failed` or `interrupted`, instead
  of always exiting `0` with pass/fail only in the JSON `job.status`. The JSON
  result is still emitted first; `awaiting_input` and `--no-wait` stay `0`.
  Scripts that relied on these commands always exiting `0` must now check the
  exit code (or read `job get` after `--no-wait`).

### Fixed

- `restart` and `restart-run-all` no longer fail with "Resource not found" on a
  notebook whose runtime was never opened. Stopping a non-existent runtime is
  now treated as an idempotent no-op so a fresh kernel is brought up.

## 0.4.1 - 2026-05-25

Hypernote now has a low-noise operator path for agents: create notebooks,
execute cells, inspect focused outputs, and hand off to JupyterLab without
filling context with server logs, hints, snapshots, or raw notebook payloads.

### Added

- `--brief` output for `create`, `ix`, `exec`, `status`, `cat`, and
  `edit replace`, preserving useful cell output previews while omitting bulky
  command hints, snapshots, raw payloads, and per-cell batch chatter.
- `CellStatus.from_handle(cell)` for SDK-owned cell observation shaping from a
  live `CellHandle`.
- Focused operator guidance for headless notebook setup, execution, recovery,
  batch mode, SDK use, and browser handoff.

### Changed

- `SKILL.md` and `AGENTS.md` now prioritize operator workflows; contributor
  architecture, release, and verification guidance moved to
  `dev/agent-contributor.md`.
- Headless setup recipes now redirect long-running server logs and wait briefly
  for `setup doctor` readiness after backgrounding `setup serve`.
- Deferred VS Code extension artifacts are ignored until that surface is ready
  to ship.

### Fixed

- Stream output previews now normalize list-shaped Jupyter stream text and
  strip ANSI color sequences.
- Brief execution output avoids presenting stale cell outputs as fresh when a
  job was launched with `--no-wait`.
- `ix --brief` and `exec --brief` reject incompatible streaming or human output
  modes before mutating notebook state.

## 0.4.0 - 2026-05-10

Hypernote now treats Jupyter's real-time collaboration journal as temporary
server-local state for `setup serve`, keeping the `.ipynb` notebook file as the
only durable project artifact.

### Changed

- `hypernote setup serve` now configures Jupyter RTC to use temporary
  collaboration journal storage instead of Jupyter's default project-root
  `.jupyter_ystore.db` SQLite database.
- Live-server and browser regression fixtures now launch with the same
  temporary journal policy as `setup serve`, including coverage that notebook
  execution does not create `.jupyter_ystore.db` in the server root.
- Project guidance now distinguishes the durable **Notebook File** from the
  temporary **Collaboration Journal**, and documents the crash-recovery tradeoff
  for unsaved live shared-document changes.

## 0.3.0 - 2026-05-10

Hypernote is now a JupyterLab-first integration: the default install carries the
collaboration/docprovider stack, `setup serve` opens Lab by default, and
`setup doctor` can distinguish API reachability from shared-document and Lab
frontend health.

### Changed

- Hypernote is now packaged and documented as a JupyterLab-first integration:
  the default install includes JupyterLab collaboration support, `setup serve`
  opens Lab by default, `setup doctor` reports the shared-document stack and
  duplicate local servers, and cell-state operations require the shared
  document path instead of falling back to contents-manager edits.

### Notes

- correction: the 0.2.0 headline mentions "an experimental VS Code extension" but the
  `vscode-extension/` work was never committed and did not ship in the 0.2.0 artifact.
  Documentation referring to the VS Code extension has been removed from `README.md`,
  `AGENTS.md`, `SKILL.md`, `docs/README.md`, `dev/README.md`, and `dev/module-map.md`.

## 0.2.0 - 2026-05-07

Native JupyterLab as a first-class concurrent actor: open a notebook
mid-run and see streaming output, click Stop and the cell terminates,
click Restart and the kernel comes back ready. Plus the package now ships
in PyPA src layout and an experimental VS Code extension.

### Added

- subshell-routed kernel execution (JEP 91 / ipykernel 7+): Hypernote sends `execute_request` with a `subshell_id` so the kernel's main shell stays free to answer concurrent clients (e.g. JupyterLab) — opening a notebook mid-run now renders cells immediately and continues to stream output without waiting for the running cell
- subshell-aware `POST /api/kernels/{id}/interrupt` override: JupyterLab's Stop button (and `nb.interrupt()`) now terminates a Hypernote-driven cell, raising `KeyboardInterrupt` in the subshell thread via a main-shell `PyThreadState_SetAsyncExc` injection. Falls back to default SIGINT for non-Hypernote-driven kernels.
- subshell- and nbmodel-aware `POST /api/kernels/{id}/restart` override: JupyterLab's Restart button now leaves the kernel ready to run new cells. Hypernote evicts nbmodel's stale per-kernel client and worker, and clears its cached subshell id, so the next execute rebuilds against the fresh kernel.
- new browser regression tests for Lab Stop and Lab Restart against subshell-routed cells; new real-kernel unit tests for subshell creation, routing, interrupt latency, and restart cleanup.

### Changed

- package layout migrated to `src/hypernote/` (PyPA src layout). `pyproject.toml` now configures `[tool.hatch.build.targets.wheel] packages = ["src/hypernote"]` and `[tool.ruff] src = ["src", "tests"]`. The `hypernote` import name is unchanged — `import hypernote` continues to work.
- release workflow switched from tag-triggered to `workflow_dispatch` — run `gh workflow run release.yml -f version=X.Y.Z` to release

### Notes

- subshell routing requires ipykernel 7+ (IPython kernels). Other kernels fall back to the main shell — late-open during a long-running cell will block the JupyterLab UI for those kernels and the subshell-targeted interrupt becomes a no-op (override falls through to SIGINT, which works on the main shell).
- `PyThreadState_SetAsyncExc`-based interrupt cannot terminate a thread inside a long blocking C call without GIL release (e.g. `requests.get` with no timeout). The `KeyboardInterrupt` only fires once control returns to Python. The interrupt snippet falls back to `os.kill(pid, SIGINT)` internally if the subshell thread cannot be found, so user-visible "Stop did nothing" cases degrade to default SIGINT behavior rather than silent failure.

## 0.1.3 - 2026-04-03

Cross-repo runtime hardening and agent ergonomics.

### Added

- `hypernote setup serve` — bootstraps a Hypernote-enabled Jupyter server with all required extensions
- `hypernote setup doctor --path PATH` — reports notebook kernelspec, live runtime kernel, resolved launcher, and warns on mismatches
- `hypernote create --empty` — removes any default cells Jupyter auto-inserts so notebooks start clean
- batch `ix` output now includes `cells_inserted`, `cells_total`, `cells_remaining`, `halt_reason`, and `last_processed_cell_id` on early halt
- timeout errors now surface job id, last known status, and recovery hints pointing to `job get` and `cat`
- runtime kernel mismatch detection — clear error when a live runtime's kernel doesn't match notebook metadata, with guidance to restart

### Changed

- execution now resolves kernels as: explicit override > notebook metadata `kernelspec.name` > `python3`
- `RuntimeManager.ensure_room()` rejects silent reuse when a live room exists with a different kernel name
- removed all hardcoded local paths from project markdown files — links are now repo-relative
- SKILL.md rewritten: iterative `ix → observe → ix` is the primary workflow, heredoc/stdin documented for multi-line cells, server lifecycle section added, cross-repo setup simplified to `uv add hypernote --dev`

### Notes

- `--cells-file` batch mode is now documented as a convenience for known-good sequences, not the default workflow
- the recommended cross-repo pattern is now: install hypernote in the target repo, not `uv run --with`

## 0.1.1 - 2026-04-02

Patch release focused on release automation hardening.

### Changed

- updated the GitHub release workflow to newer official action majors where available
- replaced the third-party GitHub release action with the `gh` CLI in release automation
- fixed the release workflow to install Playwright browser binaries before running browser tests
- fixed the release workflow to run tests with the `dev` extra installed
- fixed the PyPI publish step to use token-only `uv publish` authentication

### Notes

- package code is unchanged from `0.1.0`
- this release exists to verify and stabilize the automated release path

## 0.1.0 - 2026-04-02

Initial public release.

### Added

- notebook-first Python SDK built around `Notebook`, `CellCollection`, `CellHandle`, `Runtime`, and `Job`
- agent-first CLI with `create`, `ix`, `exec`, `edit`, `run-all`, `restart`, `interrupt`, `status`, `diff`, `cat`, `job`, and `runtime` flows
- Jupyter server extension with narrow Hypernote REST handlers
- notebook-scoped runtime lifecycle with attach, detach, recovery, stop, and GC
- headless execution flow over Jupyter shared documents and `jupyter-server-nbmodel`
- job polling and `input()` round-trip support for long-running or interactive execution
- live-server and browser regression tests for late-open, persistence, and shared-document correctness
- project and developer docs for the runtime model, SDK, CLI, and release workflow

### Changed

- aligned the control plane around an explicitly ephemeral lifecycle
- moved job tracking and cell attribution to an in-memory notebook-scoped ledger
- removed the SQLite dependency and any implied durable job history

### Notes

- Jupyter owns durable notebook contents and outputs in `.ipynb`
- Hypernote owns ephemeral runtime state, jobs, and attribution
