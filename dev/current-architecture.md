# Current Architecture

Hypernote is a notebook-first layer over Jupyter shared documents.

## Topology

```text
Agent or Human
    ↕
CLI / SDK / JupyterLab
    ↕
Hypernote HTTP handlers + execution orchestration
    ↕
Jupyter shared document + kernel/session primitives
```

## Current design

- The SDK is the public semantic center.
- The CLI is a thin shell over the SDK.
- `setup serve` is the CLI bootstrap path for starting a local Hypernote-enabled
  JupyterLab server. It rejects non-loopback bind addresses and leaves Jupyter's
  token authentication and XSRF protection enabled. CLI commands discover a
  generated token only from the matching local Jupyter runtime entry.
- Notebook reads and writes must go through the shared-document path.
- Execution must resolve cell source from the same document model the UI sees.
- Servers launched by `setup serve` use Jupyter's temporary RTC collaboration journal;
  the `.ipynb` file is the durable notebook artifact. A tab from before a server restart
  must reload (see [Tabs that outlive the server](#tabs-that-outlive-the-server)).
- JupyterLab is the supported integration environment. Opening a Lab tab is optional,
  but Hypernote still runs through the Hypernote-enabled JupyterLab server and shared
  document path.

## Important consequences

- a newly inserted cell must be immediately executable
- open-tab and closed-tab behavior must match
- opening a notebook mid-run must show prior output and continue streaming
- persisted `.ipynb` output must converge with the live shared document
- unsaved shared-document state is not recovered through a project-local RTC database
- runtime creation must resolve the desired kernel from an explicit override, otherwise the
  notebook metadata kernelspec, otherwise `python3`
- Hypernote must not silently reuse a live runtime if the notebook now targets a different kernel
- a runtime is collected when it has no active job and its kernel has been unused
  for the idle limit, whoever used it last; an attached client does not count,
  because no client reports that it left
- starts and stops of one notebook's runtime hold one lock, and so does opening its
  shared document (the same lock Jupyter's websocket handler takes), so
  simultaneous first requests share one kernel and one document
- Jupyter drops a shared document a minute after its last tab closes, but not while
  nbmodel has an unfinished run for it, whoever started it, or a save is unfinished;
  the drop is retried, so the document is still released once the run ends. Jupyter
  counts only tabs, so a running cell would go on writing to a document nobody reads,
  and a queued one would find none. `document_cleanup.py` counts runs in nbmodel's
  `ExecutionStack.put`, which every notebook run goes through, and refuses the drop
  in `delete_room`, which Jupyter calls under the room's lock. Hypernote takes the
  same lock to open a document, so no run can start in between
- queued jobs remain strongly owned by the execution orchestrator until they
  finish, and extension shutdown drains them before runtime cleanup
- interrupt and stdin require an existing live runtime; control operations do
  not create replacement kernels
- a job ends when its kernel does: a crash, a restart or a shutdown fails the
  running job, writes a `KernelDied` error output to its cell and releases the
  notebook's queue
- a job an interrupt ended is `interrupted`; interrupts and stdin replies are
  recorded as already done, and do not push jobs out of the ledger's history
- only code cells carry `outputs` and `execution_count`, and only they run: other
  ids are refused with HTTP 400 before a job is queued, and nbmodel's worker is
  never handed one, because it would drop the request without a result
- a notebook older than nbformat 4.5 is upgraded in the shared document when it is
  opened, with cell ids made from the cells' text; the file changes with the first
  edit or run
- a cell id names one cell: inserts and new notebooks that repeat an id are
  refused with HTTP 409
- an edit resolves every cell it names before it changes the document
- a write to an existing cell (`PATCH`, `DELETE`, `move`, `clear-outputs`) passes one
  check, `_writable_cell_index` in `execution_orchestrator.py`: the cell's text must hash
  to what the writer knows. That is the hash the request names, in `If-Match` or as
  `expected_source_hash` in its body, or else what the ledger recorded that its actor last
  read or wrote. An actor with no record may only write to an empty cell. The check first
  takes in a change to the file, and nothing is awaited between it and the change. A new
  endpoint that changes a cell must pass a `WriteGuard` to it
- the named hash wins over the ledger, because two agents may share an actor id, and then
  the ledger holds the last read of either. A cell's `ETag` is that hash. It covers the
  text alone, so it never answers `If-None-Match` with a 304. After a write it is the hash
  of the text the writer knows, not of what someone typed since. An `If-Match` that names
  no single text (`*`, a weak tag, a list) is a 400
- a read is what a client showed, not what it fetched, so a bare `GET` counts for nothing:
  clients up to 0.7.0 send one right before each write. `peek=0` makes a `GET` count, and
  the SDK and CLI report what they showed to `POST .../reads`. A read counts only when the
  shown text is exactly the cell's: a clipped preview, or one with its lines joined, may
  hide someone's text
- the ledger keeps the 10,000 most recently used reads, and drops those of a deleted cell.
  A dropped read only means that the cell must be read again. Reads survive
  `evict_notebook`, so an agent can restart the kernel and then fix its own cell
- an accepted replace or clear rewrites the cell in place. Swapping it for a new one
  would drop keystrokes that are still on their way from an open tab

## Tabs that outlive the server

Yjs merges two copies of a document by their edit history. A server that restarts with a
temporary journal reads the notebook from its file into a new history, so a tab that
still holds the old one shares nothing with it, and merging the two keeps the cells of
both: 5 cells become 10.

jupyter-server-ydoc 2.3 lists the sessions of earlier servers in
`.jupyter/collaboration_sessions.json` under the root folder and lets their tabs
reconnect, which is right only while the history is kept as well. So
`reject_tabs_whose_history_is_gone` (`collaboration_sessions.py`) keeps no list when the
journal ends with the server: a temporary one or an in-memory SQLite one. An old tab is
then an unknown session, which Jupyter closes before it merges anything, and JupyterLab
asks to reload it. Versions before 2.3 did this for every old tab.

- Keeping the journal in the project would also keep the history, but the project folder
  must hold no collaboration database, and the `.ipynb` file is the durable artifact.
- The list is neither read nor written, rather than deleted when the server starts. A
  later server with a project journal then does not find a session whose history was
  temporary, and the sessions of an earlier one stay listed.
- It is set up in the extension's `initialize_settings`, before the server listens,
  because an open tab reconnects the moment it can. It applies to `setup serve` and to
  any other JupyterLab start that loads the extension.
- A server whose journal is in the project keeps Jupyter's behavior: the tab reconnects
  without a reload.

## Bounded observation path

The Shared Document and Notebook File retain raw outputs. Compact observation
does not transport those outputs and truncate them afterward:

1. `GET .../cells?view=summary&max_chars=N` reads current Shared Document state.
2. The server replaces each raw output with a bounded text preview, MIME keys,
   per-MIME character counts, and exact source/output hashes.
3. SDK `status()`, `snapshot()`, and non-full `diff()` consume that summary.
   Snapshot/diff comparison uses the exact hashes, so changes beyond the preview
   boundary remain visible.
4. Explicit `status(full=True)`, MIME reads, image export, and CLI
   `--full-output` retain the raw path.

The CLI adds a separate last-resort stdout guard. JSON over 2 MiB is written to
the disposable workspace `tmp/` directory with owner-only file permissions, and
stdout receives a pointer envelope. Global `--no-output-limit` is the explicit
escape hatch.

Pure preview and MIME-size shaping lives in `hypernote.observation`, shared by
the server and SDK. The CLI does not own a parallel summary contract.

## Output trust

An HTML output can run scripts in the page with the viewer's rights, and an `.ipynb`
file can come from anyone. So JupyterLab strips iframes and scripts from an output,
and hides widgets and JavaScript, unless its cell is trusted. Jupyter decides that in
two places:

- Its notary (`nbformat.sign.NotebookNotary`) signs a notebook on save if every code
  cell is trusted or has only plain output. When the file is loaded, that signature
  alone sets `metadata.trusted` on all its code cells; what the file itself says about
  trust is ignored.
- Running a cell trusts it, because the code already ran with the person's rights and
  the output is no longer the file's.

nbmodel 0.1.2 replaces JupyterLab's executor and leaves out the second part
([datalayer/jupyter-server-nbmodel#91](https://github.com/datalayer/jupyter-server-nbmodel/issues/91)).
Its cells then keep the notebook from being signed too. Hypernote adds it back in two
halves:

1. `trust_executed_cells` (`output_trust.py`) wraps nbmodel's `_get_ycell`, which its
   worker calls for the cell it is about to run, whoever asked for the run. In one
   transaction it drops the cell's old outputs and sets `metadata.trusted`. If trust
   came first, an open tab would run a script saved in the file just before the run
   replaces it.
2. JupyterLab reads `metadata.trusted` only when it builds a cell, so a tab that is
   already open would not notice. The `labextension/` plugin trusts an open cell when
   the shared document does and the cell has no output, which is how that transaction
   leaves it.

The plugin never touches a cell that has output. Changing the trust of such a cell makes
JupyterLab write its outputs back to the shared document, over newer ones, and twice
when two tabs do it. So a tab that was offline while a cell ran shows its output
stripped until the page is reloaded.

A file can also change outside Jupyter while its notebook is open. Its signature no
longer matches, so its cells load untrusted, but an open tab would show the new outputs
with the trust the cell had. `trust_executed_cells` therefore also wraps
`YNotebook._update_cell`: a cell that loses its trust is replaced in the shared document
instead of updated, and the tab builds it again as untrusted.

A cell that is running is not replaced. nbmodel writes to the same shared cell from
`execution_state` `running` until `idle`, and a write to one that was replaced raises, so
the job never ends and the next one never starts. Such a cell takes its source and
metadata from the file, but keeps its type, outputs, count and trust, so an output that
someone wrote to the file meanwhile is dropped.

`execution_state` alone doesn't prove a run. A file can claim it, and a cell keeps it when
its kernel goes away during a run that JupyterLab started. So this notebook's cell must
also have an unfinished run in nbmodel's queue, as `document_cleanup.py` counts them, and
the trust that its run gave it. Any other cell takes the file's outputs, untrusted.

Nothing else becomes trusted. A saved output that did not run here stays stripped, and
while one is left the notary does not sign the notebook. Reopened from its file, such a
notebook is untrusted as a whole, the cells that did run included, until each cell with
a rich output has run or the person chooses Trust Notebook.

`labextension/` is plain JavaScript with no build step. `remoteEntry.js` is the module
federation container that JupyterLab loads (`init` and `get`), and the wheel installs
the folder under `share/jupyter/labextensions/hypernote`. That is a copy, also in an
editable install, so run `uv sync --extra dev --reinstall-package hypernote` after you
change it.

## Concurrent-actor model: subshells + route overrides

The product invariant is that JupyterLab and Hypernote can both drive the
same notebook through one shared kernel session. Achieving this with native
JupyterLab requires three coordinated mechanisms inside Hypernote.

### 1. Subshell-routed execute (so late-open works)

Hypernote routes its `execute_request` messages through an [ipykernel
subshell](https://jupyter.org/enhancement-proposals/91-kernel-subshells/kernel-subshells.html).
A subshell is a separate handler thread on the kernel side; the kernel's
main shell stays free to answer `kernel_info_request` from any client (e.g.
a JupyterLab tab loading the same notebook), so Lab's notebook UI can
finish its init handshake and render cells while a Hypernote-driven cell
is still executing.

The same holds the other way: a run does not wait for code that a direct client
runs on the main shell. `connect_client` asks for `kernel_info` on the control
channel too, on a connection of its own, and opens the channels of nbmodel's new
client only once the kernel answers: the kernel drops an `input()` question sent
to a channel that is still connecting. Once the channels run, nbmodel's worker may
be reading a Lab cell's replies from them, so nothing else reads them.

A cell run from Lab needs the same wait. Lab posts it straight to nbmodel, whose
worker opens a new client's channels and sends the cell in one step. The kernel drops
what it prints before the output channel has connected, and nbmodel waits for ever
when the message that ends the run is among it. So `connect_before_first_run` wraps
`ExecutionStack._get_client`, which every nbmodel client comes from: a client's
`execute_interactive` calls `connect_client` first. This covers the first run on a
new kernel, after a restart and after an idle stop, and the cells queued behind it.

- Each client has one connect task, which a Hypernote run and the Lab cells wait for
  together. Only its success means connected. Running channels do not: an answer to
  an `input()` from before a restart opens some of them on a new client.
- A Hypernote job stops waiting after 30 seconds. The task goes on, and a Lab cell
  waits for as long as the kernel process lives, as it did before, so a slow kernel
  still runs it.
- The client takes its kernel's current ports just before it connects, because a
  kernel that dies early restarts on new ones.
- When the task fails because the kernel is gone, it evicts the client like a
  restart does, so the next cell gets a new client and worker. A restart cancels the
  task, and whoever waits for it gets an error.
- A gateway's client is left alone: nbmodel waits for its websocket itself.

### 2. Subshell-aware interrupt (so the Stop button works)

ipykernel 7.2's `interrupt_request` ignores the JEP 91 `subshell_id` and
sends process-wide SIGINT, which only reaches the kernel's main thread —
not the subshell. Hypernote's extension overrides the
`POST /api/kernels/{id}/interrupt` route, and Hypernote's own notebook
interrupt endpoint takes the same path, `ExecutionOrchestrator.interrupt_kernel`.
It always does both halves, so it never has to guess who is running:

1. The normal kernel interrupt stops the main shell, where a Lab console, VS
   Code or any other direct client runs its code. ipykernel ignores SIGINT
   while the main shell is idle.
2. If Hypernote has a subshell on that kernel, the code in
   `_INTERRUPT_SUPPORT` stops the cell running there, whether Hypernote started
   it or a person ran a notebook cell from Lab, which nbmodel sends through the
   same client. It raises `KeyboardInterrupt` through
   `PyThreadState_SetAsyncExc` while the cell's code runs, and cancels the task
   of a cell that is suspended in a top-level `await`.

IPython only handles a `KeyboardInterrupt` that is raised inside `run_code`.
One that lands later, while the cell is ending or the subshell is idle, ends the
subshell's event loop, and every later Hypernote run hangs. So
`_INTERRUPT_SUPPORT` wraps `run_code` on subshell threads: a cell does not leave
it while an interrupt is on its way, and one that has not landed by then is
dropped.

The interrupt travels on a second subshell that Hypernote keeps for this. On the
main shell it would wait behind the code running there, or be dropped when that
code's error aborts the main shell's queue. Hypernote waits for it to finish
before it answers the Stop, so a Stop never reaches a cell that is sent after it.

A cell inside a long C call without a Python yield point (a request with no
timeout, one long `time.sleep`) stops only when that call returns.

Hypernote's notebook interrupt endpoint first requires the runtime room already
owned by that notebook. It never calls runtime creation, so interrupting a
never-opened notebook returns an error instead of launching a kernel to stop it.

### 3. Cleanup when the kernel process goes away (so subsequent runs work)

nbmodel's worker waits on the kernel's sockets with no deadline, so its result
never arrives once the process is gone. Each way to lose a kernel reaches
`cleanup_after_restart`, and `ExecutionOrchestrator._poll_request` ends the job:

- **Crash with autorestart (the default).** The autorestarter callback, which
  every nbmodel client gets when it is created, evicts the state. The next queued
  job waits for the new process before it builds a client, because a kernel that
  dies early restarts on new ports.
- **Restart from Lab.** The route override below evicts the state.
- **Shutdown, or too many failed restarts.** The kernel leaves the kernel
  manager, and `release_stopped_kernels` evicts the state at that moment. It wraps
  `remove_kernel`, which Jupyter calls for every one of these: a Hypernote stop, the
  kernel and session `DELETE` routes, the idle culler, the server's own shutdown and a
  kernel that died too often. nbmodel closes a client only when it is asked to, so
  without this each stopped kernel leaves a ZMQ context, its threads and its sockets,
  which go on reconnecting to ports that a later kernel may get. A gateway's manager
  can also drop a kernel without `remove_kernel`; such a client is evicted when the
  next client is made.
- **Crash without autorestart.** The poll loop gives up once the process has
  been dead for 10 seconds, long enough not to mistake a restart for a death.

The state belongs to everyone who uses the kernel, so only a kernel that is gone
evicts it, and only once. A job that gives up on a slow kernel, or finds its request
already evicted by a crash or a restart, leaves it alone: Lab cells may be waiting
in it.

Explicit restart via `POST /api/kernels/{id}/restart` does NOT fire the
autorestarter callbacks, so Hypernote's `subshell_id` cache and nbmodel's
`AsyncKernelClient` cache both go stale unless something cleans them up.
Hypernote's extension also overrides the restart route. After the kernel
restart succeeds, `cleanup_after_restart` cancels nbmodel's worker task,
stops channels on the cached client, and evicts the per-kernel entries
from nbmodel's caches. The next execute builds a fresh client, and through the
orchestrator a fresh subshell, against the new kernel process. Both route
overrides are installed when the server starts, not with the first Hypernote
request, because a person may use only Lab.

See [src/hypernote/server/subshell.py](../src/hypernote/server/subshell.py)
and [src/hypernote/server/handlers.py](../src/hypernote/server/handlers.py)
for the implementations. Browser regression tests in
[tests/test_browser_regression.py](../tests/test_browser_regression.py)
prove late-open, Stop and Restart over a real JupyterLab page;
[tests/test_live_server.py](../tests/test_live_server.py) covers crashes and
shutdowns.

Subshells require ipykernel 7+ (IPython kernels). Other kernels fall back
to the main shell, which means late-open during a long-running cell will
block the Lab UI for those kernels and the subshell-targeted interrupt
becomes a no-op (the route override falls through to SIGINT, which works
on the main shell).
