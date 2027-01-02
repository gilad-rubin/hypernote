# Runtime Model

Jupyter owns the notebook document and kernel primitives. Hypernote owns the control plane around them.

## What Jupyter owns

- notebook persistence
- shared YDoc state
- real-time collaboration journal state
- kernel and session primitives
- notebook rendering in JupyterLab

## What Hypernote owns

- notebook-scoped runtime lifecycle
- job records and waiting/input control
- actor attribution
- SDK and CLI surfaces
- thin HTTP handlers over the shared-document and execution path

Hypernote-owned control-plane state is intentionally ephemeral:

- runtimes are in-memory and notebook-scoped
- job records are for live coordination and recent status, not durable audit history
- cell attribution currently lives in the same in-memory control plane
- stopping a runtime, GC eviction, or restarting the server clears that control-plane state
- what each actor last read of a cell is kept there too, but outlives the runtime: it is
  cleared by a server restart or by deleting the cell, and past 10,000 reads the least
  recently used is dropped

A runtime is stopped after an hour in which its kernel ran nothing, however it was
opened: by a run, `runtime.ensure()`, `restart()` or `hypernote runtime ensure`. A
queued or running job, a cell running for anyone else, and recent activity from any
client all keep it. `live-attached` only says that a client asked for the runtime
through `ensure()`; it does not keep the kernel, and there is nothing to detach.

Notebook contents and outputs still persist because Jupyter owns the `.ipynb` document.

## Collaboration journal

Servers launched by `setup serve` configure Jupyter's real-time collaboration journal as
temporary server-local state. The journal helps the live shared document while
the server is running, but it is not a project artifact, job history, or
attribution store.

Durability begins when the shared document is saved into the `.ipynb` notebook
file. If a server crashes before an unsaved live change reaches the `.ipynb`,
Hypernote does not promise to recover that change from a persistent
collaboration database.

## Kernel selection

Runtime creation resolves the desired kernel in this order:

1. explicit kernel override from the caller
2. notebook metadata `kernelspec.name`
3. `"python3"`

If a runtime is already live and the notebook later points at a different kernelspec,
Hypernote rejects silent reuse. Stop or restart the runtime to pick up the new kernel.

## Invariants

- notebook edits and execution must use one logical document truth
- a write never replaces or removes cell text that its writer has not read
- a notebook has at most one Hypernote runtime: starts and stops of the same notebook wait for each other
- open or closed JupyterLab tabs must not change correctness
- opening a notebook mid-execution should show already-produced output immediately
- late-open should continue streaming without restarting or duplicating execution
- JupyterLab's Stop button must terminate a Hypernote-driven cell
- JupyterLab's Restart must leave the kernel ready to run new cells
- clients must not treat job history or attribution as durable across runtime stop or server restart

## Concurrent kernel access

Hypernote and JupyterLab share one notebook session and one kernel.
Hypernote-driven cells run in a per-kernel subshell so they do not block
the kernel's main shell — that is what lets a JupyterLab tab opened
mid-run answer its own `kernel_info_request` and render the notebook UI
while a cell is still executing. See `dev/current-architecture.md` for
the full mechanism.

Native JupyterLab toolbar/keyboard actions are wired transparently:

- **Stop / interrupt** — Hypernote's extension overrides
  `POST /api/kernels/{id}/interrupt`. Stop ends every cell running on the
  kernel, on the main shell and in Hypernote's subshell, whoever started it.
  `hypernote interrupt` does the same. A Hypernote job it stops ends as
  `interrupted`.
- **Restart** — Hypernote's extension overrides
  `POST /api/kernels/{id}/restart`. After the kernel process restarts the
  override evicts nbmodel's stale kernel client + worker and clears the
  cached subshell id. The next execute rebuilds against the fresh kernel.
- **Crash or shutdown** — the running job ends as `failed`, its cell gets a
  `KernelDied` error output, and the next queued job runs on the restarted
  kernel. Variables from before the crash are gone.
- **Server restart** — a tab that was open says "Session expired" and offers to reload.
  Reload shows the notebook as it was last saved; what was typed while the server was
  down is not in it.
- **Run a notebook cell from Lab** — nbmodel's Lab extension sends the cell to
  the server, which runs it through the same per-kernel queue as Hypernote's
  cells. It waits for the cell before it, and after Hypernote's first run it
  runs in the subshell too.
- **Run code from another client** — a Lab console, VS Code or any client that
  talks to the kernel directly uses the main shell, so its code runs
  concurrently with Hypernote's. Because they share `globals()`, take care if
  agent and human manipulate the same variables simultaneously.

Subshells are a kernel-side feature (ipykernel 7+, JEP 91). For non-IPython
kernels Hypernote falls back to the main shell; late-open during a
long-running cell will block the JupyterLab UI for those kernels and the
subshell-targeted interrupt is a no-op (the route override falls through
to SIGINT).

## Runtime states

The public SDK exposes `RuntimeStatus` as a stable enum-backed status surface. Clients should use that instead of inferring state from ad hoc HTTP payloads.
