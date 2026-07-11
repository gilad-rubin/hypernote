status: done

# Production readiness guardrails

## Problem Statement

Hypernote currently allows a pathological notebook output to cross every read
boundary intact even when an operator asks only for a compact preview. A large
HTML or text output can therefore consume server memory, HTTP bandwidth, CLI
stdout, and an agent context merely because the operator ran `status --brief`.

Four verified runtime defects also make production execution unsafe: idle
collection can stop a detached runtime while its job is still active, moving a
cell replaces the whole Shared Document, streamed list-form text is re-emitted
cumulatively, and control operations can create a new default runtime when the
original runtime no longer exists.

## Solution

Make compact observation genuinely compact at the Hypernote JupyterLab Server
boundary. Summary reads return bounded output previews, truthful original sizes,
and hashes sufficient for exact snapshot and diff detection without transporting
raw outputs. Full output remains available through explicit full or MIME reads.
That explicit path must also handle long ANSI-decorated text without crashing.

Fix the four runtime defects at their existing ownership seams. Add a final CLI
JSON ceiling that spills an unexpectedly large payload to a disposable file and
returns a small pointer envelope. Operators can explicitly disable that ceiling.

## User Stories

1. As an agent running `status --brief`, I want the server to return bounded output previews, so that a large notebook output cannot fill my context.
2. As an operator running default `status`, I want compact reads to avoid transferring raw outputs, so that observing a notebook remains cheap.
3. As an operator running default `cat`, I want output previews to be bounded before HTTP transport, so that inspecting a notebook is safe by default.
4. As an operator requesting full output, I want the raw notebook output to remain available, so that guardrails do not prevent legitimate inspection.
5. As an operator requesting MIME bundles, I want the raw MIME payload to remain available explicitly, so that rich outputs can still be saved or analyzed.
6. As an agent inspecting a clipped output, I want to see the original character count, so that I can decide whether a focused raw read is appropriate.
7. As an agent inspecting rich output, I want to see the size of each MIME value, so that a large HTML or image payload is visible before I fetch it.
8. As an operator taking a snapshot, I want changes beyond the preview boundary to remain detectable, so that bounded transport does not weaken diff correctness.
9. As an operator diffing a notebook, I want the same exact change detection whether or not raw outputs are requested, so that summary mode is honest.
10. As an operator with a long-running detached job, I want idle collection to leave its runtime alive, so that a one-hour computation is not terminated mid-run.
11. As a person editing in JupyterLab while an agent moves a cell, I want the move to mutate only cell order, so that unrelated concurrent edits are not replaced.
12. As an operator watching list-form stream output, I want only newly appended text emitted each tick, so that output grows linearly rather than quadratically.
13. As an operator interrupting a notebook with no runtime, I want a clear failure, so that interrupt does not launch a kernel merely to stop it.
14. As an operator replying to input after a runtime disappears, I want a clear failure, so that the reply is never sent to a silently created replacement kernel.
15. As an operator with a queued job whose runtime disappears, I want that job to fail against its original runtime, so that it is never rerun silently on `python3`.
16. As a CLI user who accidentally produces an unexpectedly large JSON result, I want the full result written to a disposable file and a small pointer printed, so that stdout remains safe.
17. As a CLI user who intentionally needs an unbounded JSON result, I want an explicit escape hatch, so that the safety policy is not rigid.
18. As an SDK user, I want existing public notebook, status, and cell objects to remain compatible, so that the guardrails do not force an API migration.
19. As an operator running `cat --full-output` on a long rendered cell, I want the complete ANSI-cleaned text instead of a `NameError`, so that the explicit escape hatch actually works.

## Implementation Decisions

- Compact notebook observation will use the existing cells HTTP resource with a
  summary view. Full reads retain the existing raw document path.
- Summary cells will preserve the current cell identity, type, source, order,
  execution count, and metadata fields while replacing raw outputs with bounded
  summaries.
- Each summarized rich output will report character counts per MIME key. Every
  clipped text preview will report its original character count.
- Summary cells will carry server-computed source and output hashes. Snapshot
  and diff logic will prefer those hashes, preserving exact change detection
  when raw payloads are absent. Hashing will stream canonical JSON in bounded
  chunks rather than allocate a second output-sized serialization.
- The SDK remains the public owner of observation behavior. Pure output shaping
  shared with the server will live in one dependency-light observation module;
  the CLI will continue adapting SDK status objects rather than defining a
  second summary contract.
- Default `status`, `cat`, snapshot, and non-full diff reads will use the summary
  view. Explicit full output, raw MIME export, and image saving will use raw
  outputs.
- The CLI JSON ceiling will apply at the common JSON emission seam. Oversized
  payloads will be written beneath the repository's disposable `tmp` directory
  and replaced on stdout by a bounded envelope containing the file path, byte
  count, and preview. A root option will disable the ceiling explicitly.
- Idle collection will treat any runtime with active jobs as non-idle.
- Cell moves will delete and insert only the moved cell through the shared
  document's YCell creation path, then repair position keys. They will not
  replace the full Shared Document or overwrite unrelated cells.
- Stream delta comparison will normalize Jupyter's string and list-of-string
  representations before computing the suffix.
- Execution jobs will retain the runtime selected when queued. Interrupt and
  stdin operations will require an existing live runtime and will never call the
  runtime-creation path.
- The existing create/status summary shape will be unified on SDK aggregates
  while the touched contract is being repaired.

## Testing Decisions

- Tests assert behavior through the highest existing seam that owns it: runtime
  manager lifecycle, Shared Document accessor mutation, execution orchestrator
  control methods, cells HTTP/SDK observation, and CLI output.
- A good test proves externally visible state or payload shape and remains valid
  if private helpers are reorganized.
- Runtime manager tests will prove that an old detached room with an active job
  survives collection while the same room without a job is collected.
- Shared Document tests will prove cell order and position keys change without a
  whole-document replacement.
- Orchestrator tests will prove queued execution, interrupt, and stdin reuse or
  reject the original room without invoking runtime creation.
- SDK and live-server tests will prove bounded summaries, MIME size metadata,
  exact hash-based diff detection, and explicit raw reads.
- CLI tests will prove list-form stream deltas are incremental, default compact
  reads request summary mode, oversized JSON spills, and the explicit escape
  emits the original payload. A long ANSI-decorated output will exercise
  `cat --full-output` beyond the preview threshold.
- Existing tests in the runtime manager, shared notebook accessor, SDK, CLI, and
  live-server suites are the prior art and remain the regression matrix.

## Out of Scope

- Clipping outputs while they are written into the Shared Document or Notebook
  File. That changes notebook persistence semantics and needs a separate design.
- A default execution deadline. Long notebook computations are legitimate; a
  per-job deadline can be designed separately.
- Moving the CLI watch engine into the SDK or decomposing the full CLI and SDK
  files. Those maintainability waves remain valuable but are not prerequisites
  for these production blockers.
- Changing Jupyter's one-gigabyte collaboration websocket limit.
- Durable job history or output storage outside the Notebook File.

## Further Notes

The intended before/after contract is:

- Before: a 200 MB `text/html` output makes `status --brief` transfer roughly
  200 MB before rendering a preview.
- After: the same command transfers a bounded preview plus size and hash
  metadata; `cat --mime ... --full-output` remains the explicit raw path.

This work deliberately separates observation safety from write-time clipping.
The former preserves notebook behavior; the latter would change what Jupyter
persists and therefore deserves an independent decision.
