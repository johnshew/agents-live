---
title: Changelog
description: Reverse-chronological log of significant Agents Live changes
ms.date: 2026-12-21
ms.topic: reference
---

Reverse-chronological log of significant changes, newest first. The
changelog starts at the initial public release; earlier development
history is retained in the source repository.

## Unreleased

## 6.9.7 - 2026-12-26

- fix: retry transient Windows lock-file sharing violations and verify live watcher trees before stopping duplicate watchers. ([#702](https://github.com/johnshew/agents-live/issues/702))
  Cleanup of run-lock, budget, handoff, and watcher PID index files retries
  transient `WinError 32` sharing violations instead of crashing active
  watchers, and convergence rechecks live watcher trees before issuing a
  duplicate-watcher stop.

## 6.9.6 - 2026-12-20

- fix: pass an explicit stable working directory to detached watcher and observer processes and to generation maintenance so Windows generation activation and rollback do not fail with `WinError 32` while watchers are running. ([#696](https://github.com/johnshew/agents-live/issues/696))
- fix: accept Windows Task Scheduler readback with a non-UTC offset when it represents the registered start time. ([#692](https://github.com/johnshew/agents-live/issues/692))
- fix: keep `doctor` healthy when only component update checks fail, skip upstream prereleases, and recognize provider CLI build revisions. ([#691](https://github.com/johnshew/agents-live/issues/691))
- fix: make `agents-live init` exit non-zero with repair guidance when shared `config.toml` is unreadable. ([#681](https://github.com/johnshew/agents-live/issues/681))
  Init no longer prints the success next steps in this case.
- fix: verify that one-shot `agents-live run` stops local descendant processes on timeout or external cancellation. ([#683](https://github.com/johnshew/agents-live/issues/683))
  Windows uses Job Objects and POSIX uses process groups. `run --json` reports
  the teardown outcome, and `status --json` reports whether verification is available.
- fix: narrow the tools allowed by the Claude provider in write mode. ([#622](https://github.com/johnshew/agents-live/issues/622))
- fix: detect unregistered started triggers in `doctor` and `status`. ([#656](https://github.com/johnshew/agents-live/issues/656))
- fix: recognize POSIX watcher processes launched through Python. ([#671](https://github.com/johnshew/agents-live/issues/671))
- fix: render clickable Markdown issue links in generated release notes. ([#646](https://github.com/johnshew/agents-live/issues/646))
- feat: manage shared Host Settings from `agents-live config`, the dashboard, or first-run `init`. ([#668](https://github.com/johnshew/agents-live/issues/668))
  Settings live in shared `config.toml`. Runtime and provider CLI updates apply
  only while idle. The dashboard checks `Host` and `Origin` on its local loopback interface.

## 6.9.5 - 2026-11-27

### 6.9.5 (Unreleased)

- fix: prevent false Windows watcher startup timeouts and keep watcher stop events valid for schema checks.
  The observer now waits up to 30 seconds for startup, matching the health
  `starting` grace period, instead of 5 seconds; this avoids false timeouts on
  cold starts after reboot or version activation. When a watcher stops without a
  matching session, including during version switches or rollbacks, its
  `watcher.jsonl` event now records `"agent": "watcher"` rather than an empty
  agent name, so it passes `agents-live logs --check-schema`.
- fix: restore Windows clock tasks that registered successfully but never launched. ([#630](https://github.com/johnshew/agents-live/issues/630))
  Convert today's first local scheduled minute to an explicit UTC `Z` boundary
  and repeat at the schedule's natural interval. Regular schedules use one daily
  trigger; irregular lists use exact arithmetic runs without extra minute wakes.
  Repetition ends at the last intended occurrence, avoiding duplicate launches
  at the next daily anchor. Expressions requiring more than 48 triggers are
  rejected with a clear schedule error before replacing any existing task.
  Record the host UTC offset at registration so automatic maintenance re-registers
  clock tasks once after an offset change. Doctor reports stale offsets as drift.
  Windows packaged readiness now requires actual timestamp actions from isolated
  `PT9M` and `PT12H` triggers, with enough registration lead time and a next-day
  anchor to reject duplicate launches, not just plausible XML or next-run estimates.
  It reports registration and launch times and deletes its probe tasks and folder.
- fix: keep log queries and the dashboard Filters menu working with current DuckDB and NiceGUI releases.
  DuckDB 2.0.1 requires the `tzdata` package to resolve the `UTC` session time
  zone on Windows, so `agents-live logs` failed there and the dashboard's
  log-backed views could fail the same way; the log query and dashboard scripts
  now declare `tzdata`. NiceGUI 4 positions menus with native CSS anchoring,
  which exposed an invalid placement on the dashboard Filters menu: it could
  open below the visible window, so its State, Owner and Runtime filters could
  not be reached. The menu now uses Quasar's space-separated placement and
  opens under the Filters button. The packaged dashboard readiness gate now
  waits for the repository selector to refresh after an unregister instead of
  sampling it once, which intermittently failed on every NiceGUI version.
- fix: run clock schedules on the local wall clock on every platform, so the native trigger and the due check always agree. ([#609](https://github.com/johnshew/agents-live/issues/609))
  The crontab line is the schedule itself, and each run checks whether the
  schedule is due against current local time. Windows converts local schedule
  anchors to explicit UTC boundaries and maintenance repairs them after a host
  offset change, as described in #630 above. Schedules restricted by day,
  weekday or month wake daily on Windows and are filtered by that due check,
  the same rule every host uses. A crontab that sets `CRON_TZ` or `TZ` would
  make cron and the due check read different clocks, so adding an agent clock
  entry to it fails with an explanation and `doctor` reports the line. A day
  or weekday field that starts with `*`, such as `*/1`, is a wildcard as in
  cron, so `0 0 */1 * MON` runs on Mondays only. `doctor` fails a registered
  trigger that has a stale registration offset, is disabled, skips days or
  otherwise differs from the computed one, and `status` schedule diagnostics no longer
  report an exact match then. A run due within the hour around a daylight
  saving or time zone change can be missed or run twice. Windows can also miss
  runs until the next maintenance pass repairs the anchors.
- docs: state in `--help` that `logs --sql` queries the `log` view and cannot be combined with filter flags such as `--since`, and that `status --json` reports the resolved runtime version, channel and commit.
  The generated command reference also now lists the `versions` command and
  the `run --timeout`, `run --no-retry`, `transcript --attempt`,
  `transcript --attempts` and `upgrade --candidate` flags it had omitted.
- fix: keep a Copilot answer sent as commentary in the message that completes the task. ([#616](https://github.com/johnshew/agents-live/issues/616))
  Some models send their final JSON in a `commentary` message that also calls
  `task_complete`. The parser ignored all commentary and fell back to the
  prose completion summary, so structured-output runs failed with no JSON
  extracted. Commentary that completes the task is now a candidate answer;
  other commentary remains excluded as progress narration.
- perf: keep the dashboard and `status` responsive on hosts with long run history. ([#601](https://github.com/johnshew/agents-live/issues/601), [#602](https://github.com/johnshew/agents-live/issues/602), [#603](https://github.com/johnshew/agents-live/issues/603))
  The dashboard renders agent rows before run history is collected and labels
  history as loading until it arrives. History and host-service collection
  run in a separate worker process, so log parsing no longer stalls sorting,
  filtering, scrolling or refresh. Run and cost summaries are cached per log
  file, so an append reparses only the changed file. Agent definitions parse
  with libyaml when it is available. `status` avoids duplicate failure-streak
  work, and Windows schedule diagnostics parse each expression once. The
  readiness runner clears an inherited Ctrl+C ignore setting, so its Windows
  shutdown check tests real interrupt handling.
- fix: keep the repository Unregister confirmation open while the dashboard refreshes.
  The confirmation was built inside the refreshable settings panel, so a
  background refresh could remove it before it was answered. It now belongs
  to the page and is removed once answered, and the Refresh button keeps
  keyboard focus while data is collected.
- feat: record agent start and stop as administrative events. ([#591](https://github.com/johnshew/agents-live/issues/591))
  `start`, `start --all` and `stop` write one `agent-start` or `agent-stop`
  event per affected agent with its name, identifier, repository, previous and
  new started state, outcome and redacted command. Refusals and failed
  convergence carry an error category. `logs --agent` and `logs timeline`
  surface these events for the named agent. Dry runs record nothing.
- fix: keep source test runs out of the real host state directory. ([#590](https://github.com/johnshew/agents-live/issues/590))
  The test harness redirects the host state home to a session temporary
  directory for every test process and its children, so uninstall, ownership,
  doctor and maintenance tests no longer append admin events, lock records or
  run locks to live operational history. A guard blocks and reports any test
  write under the real host state home.
- fix: reuse prepared candidates after later instruction-only source advances. (#578)
  Deployment accepts an ancestor candidate when package inputs are unchanged,
  retaining its exact bytes and recording the newer tooling identity separately.
- feat: expose lock holds, clock timing, runtime identity and watcher exit evidence in diagnostics. ([#582](https://github.com/johnshew/agents-live/issues/582))
  Every successful cross-process acquisition records wait and hold measurements
  with operation and run identity. Idle pause checks read atomic owner state
  without acquiring a lock or generating synthetic acquisition records.
  Clock queries show planned versus actual starts and inferred missed or skipped
  fires within retained schedule intent. Projection runs only for requested clock
  views; dashboard windows bound calendar candidates while preserving DST gaps/folds.
  SQL and dashboard timing reports expose max/p95 measurements; events retain
  their producing runtime version and generation across activation.
  Detached watcher exits retain exit code, bounded stderr tail and stop reason;
  Windows handoff observers escape the retiring watcher's job while owning the
  replacement tree, and old boot tasks migrate to the supervised route.
  Maintenance repairs alive processes whose actual watch loop has stopped
  progressing, while protecting active agent runs.

## 6.9.4 - 2026-10-09

- fix: activate new versions without waiting for in-flight agent runs. (#574)
  Old runs keep their immutable generation and shared per-agent locks.
  Busy watcher trees also finish their in-process dispatch before retirement
  and handoff; idle watchers still stop before activation.
  Watcher handoff and convergence recheck ownership before spawning, and
  maintenance repairs duplicate watchers without terminating active runs.
  Maintenance and mutation gates still exclude activation; removal and collection
  protect generations used by live processes and refuse unverifiable inventory.
- fix: allow instruction-only changes when deploying a requalified retained candidate. (#572)
  Package, metadata and installer changes still require a new RC, with offending
  paths named in both requalification and provider-readiness recovery refusals.
- fix: keep dashboard readiness from blocking a noisy server on undrained output.
- fix: keep slow maintenance planning outside the runtime launch gate. (#565)
  Inventory, rendering and drift detection no longer exclude agent launches.
  Maintenance revalidates a persisted commit epoch and intent tokens before
  applying changes, recomputing stale plans outside the gate with bounded clean
  deferral. Start/stop keep full gating; activation and partial commits invalidate
  stale plans. Existing contention waits and holder attribution are preserved.
- fix: check wheel-upgrade plugin compatibility with the candidate runtime. (#560)
  Source plugins are checked in the exact wheel environment before selection,
  so candidate loader fixes can unblock upgrades. Candidate rejection messages
  are preserved; failed, timed-out or malformed probes refuse selection without
  weakening existing state checks or activation rollback.
- fix: retry transient Windows skill payload replacement failures safely. (#561)
  Directory swaps share a bounded backoff budget and restore the previous
  complete payload on promotion failure, with staging cleanup. Persistent
  errors name the affected path and likely open handle or active agent run,
  and recommend waiting for active runs to finish before retrying.
- fix: keep dashboard repository changes and refreshes responsive on slow hosts.
  Plugin validation and inventory scans run outside the websocket loop, so
  registration and refresh no longer force reconnects or lose settings rows.
  Readiness isolates installation state and verifies slow-plugin continuity.
- fix: reuse identical source plugins across registered repositories. (#556)
  Same-name, byte-identical declarations share one imported module without
  upgrade preflight errors or registration warnings. Conflicting plugin or
  provider names identify the repositories and source files; doctor reports
  each declaration's health and execution refuses ambiguous registrations.
- fix: identify extra and missing watchers when local deployment refuses a baseline.
  Diagnostics name each watcher's repository and identifier without changing
  the existing refusal condition.
- fix: keep oversized pipeline telemetry from rejecting a valid bounded result. (#530)
  Diagnostic streams drain into bounded prefix/tail capture with original byte
  counts. Complete Claude envelopes retain available usage separately; oversized
  envelopes and non-pipeline output still fail explicitly.
- fix: enforce remaining execution budgets and reject writes from expired attempts. (#531)
  Provider probes and transcript persistence consume the same deadline as model
  work. Each retry gets fresh credentials and prepared inputs, so queued or
  late puts cannot contaminate another attempt or its postprocessor snapshot.
- fix: keep the pipeline bridge usable after an individual request times out. (#547)
  Failed calls return MCP tool errors and later calls reconnect without closing
  stdio. Postprocessors receive an explicit absent-result marker; acknowledged
  timeout ambiguity requires idempotent retries rather than assumed rollback.
- fix: wait boundedly and attribute maintenance launch-gate contention. (#549)
  Maintenance waits up to 60 seconds, records the observed holder, and defers
  once with a 30-second retry on expiry without replacing the health beacon.
  Collection and retention no longer hold the launch gate.
- fix: exclude scheduled and manual agent runs from watcher inventory. (#538)
  Local deployment and uninstall check the watcher command role before using
  agent metadata. Real watcher identity, legacy arguments and launcher/child
  deduplication remain supported; active-work and ownership guards are unchanged.
- fix: prevent lifecycle dry-run previews from registering repositories. (#550)
  Unregistered targets fail before project plugins load and leave registry
  bytes and registration events unchanged. Cross-repository previews check the
  resolved target rather than registering the caller's directory.
- fix: publish exact developer-approved RCs without stable functional retesting.
  Stable preparation retains the approved source and artifacts, while
  finalization and publication verify identity rather than activating a runtime
  or requiring another provider probe or stable acceptance receipt.
- fix: audit final release exports and bind approval only after source validation.
  Final packaging and tagged-source publication run the export/privacy audit.
  Unapproved runtime or publication-workflow changes identify offending paths;
  rejected source checks do not seal an approval record.
- fix: requalify immutable release candidates with committed readiness evidence.
  Explicit recovery retains validator provenance, runs all gates against the
  unchanged artifacts, and rejects runtime drift before local activation.
- fix: tolerate slower dashboard readiness responses and bound failure diagnostics.
  Packaged validation no longer rejects a healthy local API solely because it
  exceeds a two-second request timeout, or waits indefinitely for a running
  dashboard's output after startup failure. Full dashboard checks remain required.
- feat: optionally process the final attempt's partial store after provider failure. (#540)
  Opt-in postprocessing reserves a bounded allowance, exposes success, timeout
  or error outcomes and result presence, and cannot turn a failed run successful.
- feat: allow lower-only per-run timeouts and expose the absolute execution deadline. (#542)
  `run --timeout` cannot raise the configured budget; `--no-retry` disables
  timeout and empty-output retries. Processors receive the deadline in their
  environment and pipeline agents can read frozen `/run/deadline`.
- docs: align remaining release guidance and test terminology with numbered RCs.
  Dashboard plans distinguish historical release scope from current RC and
  final-package acceptance. Historical records and development-version coverage
  remain intact.
- chore: route outstanding runtime fixes through the new 6.9.4 development cycle.
  Published cycles retain approvals and historical attempts without advertising
  another RC. Reports separate partial 6.9.3 delivery from planned 6.9.4 work.
  Consumed RC1 and readiness-failed RC2 retain their source and artifact
  identities; #556 and #538 remain in scope and changed source uses 6.9.4rc3.

## 6.9.3 - 2026-10-04

- fix: separate provider diagnostic volume from completion and pipeline-result limits.
  Valid small results no longer fail because the provider emits a large event
  stream. Diagnostic capture is independently bounded and reports incomplete
  retention explicitly; oversized business results still fail before processing.
- fix: bound retries by one execution deadline and isolate each pipeline attempt.
  Timeout and empty retry counts are explicit metadata, including zero-retry
  diagnostics. Attempts restart from prepared inputs instead of inheriting
  partial output. Owned process groups and Windows Job Objects terminate
  descendants even after their parent exits, with separate cleanup timings.
- fix: retain earlier-attempt and unfinished-run transcript diagnostics.
  Transcript queries select one attempt or all attempts, inspect bounded active
  snapshots, preserve available usage and result evidence, and distinguish
  missing artifacts from content-free pruning markers during marker retention.
- chore: replace the bake channel with concurrent numbered release cycles.
  Local activation reuses canonical candidate bytes and restores dashboards
  and watchers. Reports include all open work and retained candidate evidence;
  exact-source approval and independent final-package acceptance remain required.
  Business requirements and primary-source release guidance document the process.
- fix: preserve due clock launches during maintenance contention. (#528)
  Scheduled firings wait up to 60 seconds for activation exclusion, retain
  their original due minute, and recheck started state and definitions before
  acquiring the per-agent run lock. Deadline exhaustion is a visible failure,
  not a healthy skip. Real interprocess and native Windows clock regressions
  verify one processor execution after concurrent maintenance releases.

## 6.9.2 - 2026-09-19

- fix: separate numbered RC acceptance from final stable release attempts. (#511)
  Immutable attempt records retain builds, rejection decisions, and source-bound
  acceptance across retries. Final stable bytes require independent acceptance
  before explicit tagging and exact-asset publication. Reports distinguish local
  attempt states from public availability; manual PyPI dispatch rejects RC tags.
  Legacy unpublished tag migration preserves the original annotated object and
  artifacts. Same-version retries require supported restoration and inactive
  version removal, never replacement of sealed installed bytes.
- fix: finish fresh Windows bootstrap without a shell restart. (#517)
  Newly installed uv is resolved as an executable command. Empty legacy tool
  inventories no longer abort Windows PowerShell 5.1 after activation, while
  failed inventory and cleanup commands still report their exit codes.
- fix: scope Windows provider health failures to locally started agents. (#518)
  Other-host assignments do not require local provider CLIs. Stopped local
  agents report on-demand launch readiness without failing runtime health;
  unavailable ownership remains a hard failure.
- fix: identify numbered release candidates instead of displaying an unknown channel.
  Version and structured runtime output report `candidate` for RC packages;
  installed-version listings distinguish local release candidates and retain
  explicit rejected status.
- fix: preserve remaining same-day Windows calendar repetitions. (#509)
  Registration retains an active period's original anchor without shifting
  cron phase, interval, bounded windows, or catch-up policy. Calendar periods
  with no remaining occurrence advance normally.
- fix: display configured dashboard model and effort independently of stale telemetry.
  Single and aggregate rows show next-run settings; tooltips distinguish the
  last reported model and provider defaults. Late interrupts after server
  shutdown no longer interrupt UI finalizers.
- fix: query mixed accounting shapes across current and archived logs.
  Usage, attributes, and attempts are normalized before JSONL and Parquet file
  union so historical list-shaped records coexist with newer object-shaped
  accounting without losing available measurements.
- fix: support local numbered RC deployment without publishing a release.
  Candidate wheels and source identities are retained per version across failed
  readiness retries. Local deployment selects the RC beside existing versions
  and verifies repository state and dashboard restoration. Reusing a number
  with changed source or wheel bytes is refused; final stable acceptance and
  publication remain separate gates.
- fix: block legacy release commands when a cycle adopts numbered release candidates.
  Release reports distinguish the stable target, next RC, and historical rejected
  attempts without relabeling package bytes or claiming unavailable evidence.
  Explicit attempt commands enforce the numbered lifecycle; local RC testing
  cannot replace acceptance of the final stable artifacts.
- fix: prevent Windows doctor crashes when provider probes emit non-ASCII output.
  Version probes decode stdout and stderr independently of the system locale,
  tolerating malformed diagnostic bytes without losing captured output or
  raising reader-thread exceptions. Failed exits and invalid required versions
  still report unhealthy providers.
- fix: record successful processor early finishes without discarding completed work.
  The existing skip control still omits the model and later processors, but
  successful preprocessor work now completes as success rather than skipped.
  Logs expose the early-finish reason and a full work record beyond the bounded
  terminal summary, retaining output and diagnostics alongside the control
  message. Failures still override skip; pre-execution gates remain skipped.
- fix: retain run timings and provider usage across retries and failures. (#502)
  Existing log queries expose monotonic run, phase, and attempt durations.
  Failed calls, rejected output, postprocessor failures, and cleanup failures
  retain available usage. Complete retry counters are counted once; incomplete
  totals remain unknown with per-attempt evidence preserved. Copilot cumulative
  token checkpoints retain disjoint counters, and invalid native numbers stay
  unknown. Version-probe rejection no longer reports a model invocation.

## 6.9.1 - 2026-09-07

- fix: safely restart started agents when activating a runtime version. (#491)
  Activation refuses in-flight work, pauses and retires owned watchers, switches
  the selected runtime, and restores started intent across registered repositories.
  Failed activation restores the previous selection and convergence.
- fix: preserve cron semantics with minimal Windows scheduler triggers. (#488)
  Existing schedules use one exact or lowest-frequency covering trigger with
  dispatch-time dueness checks. Status includes schedule translation diagnostics.
- fix: retire watchers when their runtime version is no longer selected. (#490)
  Watchers compare their running version directory with the active selection,
  including transitions from a bake to a stable release.
- fix: recover interrupted release preparation without bypassing validation. (#481)
  Preparation can resume after candidate commit failures, reusing only an exact
  valid receipt or rerunning all gates. Artifact replacement retains prior
  evidence, and recovery refuses remote or conflicting tags.
- fix: recognize completed release cycles in channel reports. (#485)
  Published versions no longer receive candidate preparation or republication
  instructions. Reports direct subsequent work to separately configured later
  bake cycles without claiming to verify PyPI or proxy availability.
- fix: validate release receipts from linked worktrees. (#480)
  Preparation, acceptance, and resumable checkpoints identify preserved
  artifacts by canonical absolute paths, including Git storage outside the
  checkout. Manifest and publication consumers retain exact file hashes, and
  missing artifacts report their location instead of raising a path error.
  Older relative-path receipts remain stale and require fresh evidence.
- chore: isolate portable tests from native scheduler and watcher mutation.
  Temporary test hosts restore runtime adapters and paths, and native scheduler
  roundtrips require explicit opt-in.
- chore: stabilize partial CI reruns and dashboard repository readiness.
  Consumers reuse the producer's exact wheel artifact across rerun attempts,
  and browser checks wait for the complete repository selector contents.
- chore: qualify reusable source validation by exact inputs and environment.
  The development validation runner records local evidence, release reports offer
  structured JSON routing, and the import gate rejects duplicate definitions.
- docs: simplify curl-based install commands.
  The README, packaged guidance, installer bootstrap, and generated release
  notes now use the conventional `curl -fsSL` form.

## 6.9.0 - 2026-09-07

- fix: accept slow healthy dashboard responses during installed candidate validation.
  Readiness requests use the remaining startup deadline instead of repeatedly
  abandoning valid inventory responses after two seconds.
  Browser acceptance searches the virtualized inventory and uses the current
  health controls; cost checks also honor their enclosing request deadlines.
- fix: replace stale Windows scheduled executables during generation convergence. (#473)
  Scheduled agents, maintenance, and watchers compare their effective action
  and working directory with the selected generation instead of retaining
  an old executable whenever the subscription key is unchanged.
  Native Windows console launchers and their Python children share a
  fingerprint, avoiding false watcher degradation and restart churn.
- fix: preserve native Claude subscription authentication in isolated print mode.
  Explicit configuration, instruction, hook, memory, connector, and IDE
  discovery controls replace bare mode without extracting credentials or
  silently selecting API-key billing. Authentication failures receive a
  specific category, and explicit effort overrides inherited effort values.
  Dispatch and doctor require Claude Code 2.1.263 or newer. Version probes
  fail closed before prompt delivery and consume the agent timeout budget.
- fix: wait for the newly requested dashboard readiness action. (#463)
  Aggregate checks exclude completion IDs from earlier scenarios before
  accepting Run success, preventing stale evidence from racing the next
  mode's seeded failure assertion.
- fix: retain Copilot answers sent in the same message as task completion.
  When no separate answer exists, completion parsing keeps the message content
  instead of replacing valid JSON with the prose task summary. Explicit final
  answers and separately emitted answers retain priority.
- fix: keep local deployment failures actionable and browser checks focus-safe.
  Failed streamed commands report their exit status without masking it with an
  output-handling error. Keyboard readiness checks wait for filter dialogs to
  close before focusing the inventory splitter.
- fix: retain model transcripts and submitted proposals when postprocessing fails. (#468)
  Failed runs keep their model telemetry and exact postprocessor input before
  postprocessing starts. Full transcript JSON includes recorded pipeline results
  while summary output omits proposal content; disabled recording stays disabled.
- fix: restore dashboard model values and move aggregate attention into Activity.
  Inventory shows reported or configured models, with an explicit default for
  unspecified models, while handlers show a dash. Aggregate attention no longer
  occupies a separate inventory banner; per-agent health indicators remain.
- fix: reuse deployment preparation evidence across worktrees.
  Validated wheels and receipts live in shared Git storage and include Python
  identity. Release guidance reuses passing checks for unchanged inputs instead
  of repeating suites at handoffs; changed artifacts still require validation.
- fix: accept the documented version-classification arguments.
  CLI validation consumes positional values in order, so `versions classify`
  validates the status instead of mistaking the version for it. Missing and
  invalid statuses still fail without changing the recorded classification.
- fix: show dashboard loading immediately and keep foreground shutdown quiet.
  Initial inventory and history collection runs off the UI thread after saved
  preferences are restored, without a duplicate scan. Startup announces one
  URL, Ctrl+C requests cooperative shutdown, and unused inventory-selection
  checkboxes are removed while per-row actions remain available.
- fix: restore Windows dashboards without persistent console windows.
  Local deployment uses the native hidden-process policy, cleans up failed
  or interrupted startup, and waits for the launcher to exit after shutdown.
- fix: expose installed versions with truthful release labels and readable dates.
  The public command is `versions`, without a `generations` alias. Listings
  distinguish bake releases, explicitly recorded local release candidates,
  rejected candidates, and artifact sources. Human validation dates use the
  local timezone; JSON uses UTC and the `versions`, `version`, `channel`,
  `status`, and `source` fields. Successful selections are recorded in the
  administrative timeline without modifying immutable version files.
- fix: restore dashboards whose healthy API response takes more than two seconds.
  Local deployment lets readiness requests use the remaining startup deadline
  instead of repeatedly abandoning responses before they can finish.
- fix: keep dashboard inventory compact and stable while filtering and refreshing. (#461)
  One shared scroll region contains compact virtualized rows. Responsive search,
  visible grouping, removable filters, and one sort order preserve view state
  through refresh and reload without rebuilding tables or simulating clicks.
  Repository ownership loss retains an explicit stale snapshot.
- fix: report partial plugin failures without blocking healthy components.
  Providers and ownership registries attach independently, but doctor and
  upgrade preflight still report every failed component. Provider wrappers
  must implement the complete contract explicitly; registration never infers
  delegate methods that could bypass the wrapper's own restrictions.
- docs: simplify curl-based install commands.
  The README, packaged guidance, installer bootstrap, and generated release
  notes now use the conventional `curl -fsSL` form.
- fix: enable workspace-confined Codex writes on native Windows.
  Codex selects its supported unelevated Windows sandbox and receives the
  repository root explicitly, allowing in-workspace changes while writes
  outside the repository remain denied.
- fix: keep actions working in virtualized dashboard tables.
  Run, Start, Stop, and Claim controls use scoped event handlers and preserve
  repository-qualified targets and disabled reasons. Queued action completion
  refreshes and logs to the initiating tab, with page registrations released
  on teardown.
- feat: add OpenAI Codex as a self-contained provider. (#447)
  Codex supports plan and workspace-confined write runs, explicit models and
  reasoning effort, native output schemas, selected stdio and HTTP MCP servers,
  JSONL usage and transcript normalization, stable failures, isolated
  configuration, credential-safe MCP environment indirection, and
  provider-owned installation and CLI help probes. Pipeline mode, tool
  allow-lists, and a separate turn limit remain rejected or unsupported where
  the CLI cannot prove the required boundary.
- fix: deliver Copilot prompts off the command line. (#374)
  Copilot now receives resolved prompts through stdin while retaining its
  machine-readable unattended mode. A 50 KB seam test and an opt-in 60 KB live
  conformance test keep bulk prompts out of argv and remove the native Windows
  command-line ceiling; signed-in native Windows conformance remains a required
  6.9 candidate-acceptance check.
- feat: make one dashboard the operational view for every registered repository. (#422, #423, #424, #455)
  Repository groups, health, activity, and eligible actions now share one
  coherent snapshot. Full-screen settings preserve the current investigation,
  unavailable data remains explicit, and filters, layout, and
  activity position survive refresh and reconnect while rendering stays bounded
  as repositories and agents grow.
- fix: enforce provider execution options consistently.
  Claude pipeline runs reject caller-supplied tools outside the pipeline, and
  Copilot runs pass their selected effort level to the CLI.
- fix: make release installs immediately usable by command name.
  Linux and WSL expose stable `agents-live` and `al` links through
  `~/.local/bin`, refuse unrelated occupants without partially creating links,
  and explain when a new shell is required. Windows adds the stable command to
  the current PowerShell process as well as the persistent user `PATH`.
- feat: make a provider integration self-contained. (#446)
  A provider now declares its CLI probe and installation guidance, the modes,
  models, efforts, and MCP transports it supports, the run-scoped files and
  environment its CLI needs, and how to read its failures and transcripts.
  Dispatch materializes and removes those files under the run scratch
  directory, so a provider stays pure. Unattended setup, pipeline MCP
  rendering, doctor probing, and transcript rendering no longer branch on a
  provider name, and a source-directory plugin can complete a run without a
  package change. Unsupported mode, model, effort, and transport combinations
  now fail before a process starts.

## 6.8.0 - 2026-09-04

- fix: load declared source plugins in the dashboard process.
  Registry-owned agents retain their ownership state and lifecycle actions in
  normal, all-repository, and development dashboards.
- feat: make versioned release installers select their own exact version.
  Linux, WSL, and Windows users can run the installer from a release-specific
  URL without repeating the version as an argument. Release notes include both
  platform commands, and the scripts still install uv when it is missing and
  verify the release asset before activation.
- feat: load repository plugins directly from source.
  Plugin declarations now point to a repository-local `.py` module or package
  directory exposing `PROVIDER`, `PROVIDERS`, or `OWNERSHIP_REGISTRY`. Replace
  wheel paths and remove or update wheel-file checksums before upgrading.
- fix: let fresh WSL bootstraps activate before repository initialization. (#443)
  Host liveness commands no longer require a project root, so a verified
  generation can stage its Windows heartbeat before `agents-live init`.
- fix: make managed skill refresh transactional. (#442)
  A failed replacement restores the complete previous payload instead of
  leaving tracked files deleted, while repository-authored files remain
  present across a successful refresh.
- feat: manage installed generations through the public CLI. (#441)
  Operators can list and activate retained versions, remove a chosen inactive
  version, or collect older inactive versions while preserving the active,
  held, and rollback generations.
- feat: make immutable generations the only supported installation owner. (#334)
  `agents-live upgrade` now builds and synchronously activates a complete
  side-by-side generation. The uv-owned in-place upgrade, deferred Windows
  handoff, quiescence protocol, and receipt-driven convergence are retired;
  uv remains the generation environment builder and package transport.

## 6.7.0 - 2026-09-04

- fix: hand watchers off to a newly activated generation.
  A watcher decided whether it was current by reading its own
  distribution metadata. A uv upgrade rewrote the environment underneath
  it, so that answer moved; a generation is immutable, so it never did,
  and every watcher kept running the version it started with while the
  upgrade reported success. Watchers now compare against the
  installation's active generation.

- fix: accept a synchronous self-managed candidate on Windows.
  Candidate acceptance waited for the durable helper result that only a
  uv-managed upgrade produces, so the generation model this release ships
  could not be accepted by its own release tooling.

- fix: stop a throwaway install root from changing the user's PATH.
  The bootstrap readiness gate installs into a temporary directory and already
  asked for PATH to be left alone, but nothing honored the request. On POSIX a
  redirected `HOME` contained the profile write; the Windows environment lives
  in the registry, which no environment variable redirects, so each successful
  run left a permanent PATH entry pointing at a deleted temporary directory.
- fix: reach the stable command from every host integration.
  The WSL heartbeat task and `windows-heartbeat.sh` both named a
  `~/.local/bin` shim that a uv installation created and a generation
  installation never does, so a self-managed install left the five-minute task
  pointing at a path that did not exist. Both now prefer the stable `current`
  command and fall back to the shim.
- fix: put the installed command on PATH for interactive shells.
  POSIX exposure wrote only `~/.profile`, which reaches neither a zsh user nor
  a non-login bash shell, so an installation could succeed and the command
  still not be found. Both bootstrap scripts now also say how to reach it in
  the current shell.
- fix: give a contested-ownership refusal a way out.
  `upgrade` and `uninstall` both declined while two installations could answer
  to `agents-live`, and `uninstall` is the command that would clear it. The
  refusal now names the stable executable that owns the installation, and
  `uninstall --owner` resolves the ambiguity.
- refactor: reduce the bootstrap to authenticated transport.
  The Windows and POSIX scripts built the version directory themselves and the
  package sealed what they had built, so the installation layout, the staging
  convention, and the promotion step lived in three places in two languages.
  Both scripts now hand the verified wheel to its own `install-release`, which
  builds, validates, seals, and activates through the one code path every
  install uses. An interrupted build is recognized by its missing validation
  record instead of a directory-name prefix, which also removes the promotion
  rename and its Windows retry loop.
- fix: sweep the owned tree when uninstalling a self-managed installation.
  Uninstall asked uv where the tool lived, which answers about an installation
  that is not there, so watchers kept running and scheduled triggers kept
  firing at a removed command until an operator cleaned them up by hand.
- fix: expose the stable command before retiring a migrated uv installation.
  A failed migration could otherwise leave a host with no `agents-live`
  command at all, because retiring uv is irreversible and PATH exposure is
  not.
- docs: add the published-bake release and exact-version installation runbook.
  Contributor and Windows guidance now distinguishes GitHub prereleases from
  stable PyPI publication and covers URI-encoded tags, authenticated bootstrap,
  uv migration, watcher convergence, and stale activated-shell PATH snapshots.
- fix: accept GitHub's encoded asset URLs for commit-qualified bake versions.
  Bootstrap provenance still requires the exact configured repository, tag,
  filename, size, and digest after decoding URL path characters such as `+`.
- fix: retain self-managed generation identity through POSIX interpreter links.
  Bootstrap finalization and installation health checks recognize a virtual
  environment whose Python executable links to the host interpreter.
- fix: make GitHub bake releases explicitly installable without publishing them to PyPI.
  Exact prerelease versions pass the same release-metadata and artifact-digest
  checks as stable versions, while latest-version resolution remains stable-only
  and the package publication workflow ignores prerelease events.
- feat: install verified releases through first-party Windows and POSIX bootstraps. (#395)
  Exact or latest-stable assets are authenticated against GitHub release
  metadata, installed as immutable versions, activated through one stable
  `current` directory link, and accepted from clean Windows and Linux roots
  without resolving Agents Live through a configured package index. Existing
  uv installs migrate under explicit ownership rules; upgrade, doctor, and
  uninstall now honor the self-managed generation layout. Full PEP 440
  versions, including commit-suffixed bakes, coexist in the version store;
  registered-repository plugins are installed before a generation is sealed,
  and selecting one converges host integrations through that version.
- feat: preview the complete processor run context without executing it. (#379)
  `agents-live context` renders the selected agent's resolved environment and
  processor inputs as text or JSON so definitions can be checked before a run.
- feat: enforce declared structured output schemas through Claude. (#376)
  Claude receives the resolved JSON schema natively and returns its
  `structured_output`; all providers retain local validation and categorize
  schema rejection consistently.
- feat: retrieve provider-neutral run transcripts from managed storage. (#405)
  `agents-live logs transcript` selects by run or agent, normalizes Claude and
  Copilot envelopes, reports exact transcript state, supports bounded summaries
  and batch filters, and confines raw reads to managed run paths.
- fix: preserve the verified Copilot prompt transport contract. (#374)
  Copilot remains on the non-interactive `-p` path because its current CLI
  enters the interactive interface when the prompt is supplied only on stdin.
- fix: deploy local bake artifacts from the configured bake branch. (#426)
  Local deployment now stamps only the archived build copy with a
  commit-qualified development version, preserving tracked stable versions
  while making the installed bake channel and source commit explicit. Release
  checks parse and verify that full development identity after installation.
- feat: preflight live candidate prerequisites before release preparation. (#426)
  Release operators can check selected agents, browser launch, managed-dashboard
  state, repository health, ownership, watcher residency, and watched paths
  before spending time on build and packaging gates.
- perf: reuse one declared development environment across release test suites. (#426)
  DuckDB remains outside runtime dependencies while local and CI test commands
  avoid resolving separate ad hoc environments for each suite.
- perf: parallelize source suites and exact-wheel readiness in CI. (#426)
  Stable Linux and Windows checks now aggregate independent source, build, and
  packaged-dashboard jobs while both hosts verify and run one Linux-built wheel.
- fix: reject release evidence from a different execution identity. (#426)
  Preparation and installed-candidate receipts now bind platform, Python
  version, Test workflow digest, candidate commit, artifact digests, and the
  exact gate list before publication can reuse them.
- fix: stop current managed dashboards before local bake replacement. (#426)
  Local deployment recognizes both URL-bearing and legacy dashboard list rows,
  preserving each repository and port while releasing the installed runtime.

## 6.6.0 - 2026-08-30

- fix: require watcher residency only on the runtime that owns the agent.
  Status now reports resolved ownership in JSON, and candidate acceptance
  excludes remotely assigned started watchers while failing closed when
  ownership cannot be resolved.
- fix: preserve terminal evidence for deferred Windows upgrades.
  Transcript setup and cleanup failures now report a numeric failed result
  instead of leaving the handoff permanently marked as started.
- feat: operate agents directly from the all-repositories dashboard. (#421)
  Run, Start, Stop, and Claim now retain and revalidate the selected repository
  and canonical agent before invoking the repository-qualified CLI action.
- fix: restore the dashboard agent inventory and log to the first viewport. (#419)
  Host services and repository administration now open in a settings drawer,
  leaving independently bounded inventory and log regions visible together.
- fix: keep the Windows dashboard serving after an abortive client disconnect. (#401)
  The dashboard uses asyncio's selector server loop on native Windows instead
  of the Proactor accept path that can stop accepting new connections.
- feat: expose the installed runtime channel in version and status output.
  Stable versions identify the `release` channel; development artifacts
  identify the `bake` channel and include commit metadata when available.
- fix: refuse reuse or activation of a damaged existing release generation. (#402)
  Matching provenance is no longer enough: the installed interpreter, package,
  and CLI are revalidated while the previously active pointer stays unchanged.
- fix: count each Windows watcher launcher and child as one logical local-deployment watcher. (#400)
  Upgrade and uninstall retain physical process identities, while deployment
  compares repository-agent identities with the all-repository baseline.
- fix: retain malformed owned definitions in client skill roots. (#403)
  An unterminated or otherwise malformed frontmatter prefix that declares
  `agents-live.*` metadata is reported as broken, protecting active artifacts;
  malformed foreign skills remain ignored.
- fix: resolve persisted Windows triggers through the generation-local launcher.
  Task Scheduler rendering and legacy migration prefer the launcher beside the
  active interpreter instead of a different installation found on `PATH`.
- fix: isolate doctor repair tests from configured host and installation state. (#404)
  The focused fixture and complete seam suite now exercise the same repository,
  ownership, platform, and health state on development and clean CI hosts.
- fix: preserve local UTC offsets in Windows task boundaries. (#397)
  Daily, weekly, monthly, and interval schedules fire at their declared local
  cron time instead of the corresponding UTC wall time.
- fix: keep malformed client-skill ownership detection and stop warnings precise.
  Only frontmatter `agents-live.*` keys claim a broken definition, while staged
  cross-repository collision warnings also reach `stop`.
- fix: isolate unattended provider sessions from implicit repository configuration. (#375)
  Claude and Copilot no longer load undeclared hooks, workspace MCP servers,
  extensions, or project instructions during unattended runs.
- fix: record Windows watcher lifecycle and degradation events. (#393)
  Durable startup, firing, overflow, queue-drop, bounded-rescan, and terminal
  failure records make silent watcher loss diagnosable.
- feat: add a cross-platform lock command for handlers, processors, and plugins. (#406)
  `agents-live lock PATH -- COMMAND` uses `LockFileEx` on Windows and `flock` on
  POSIX, supports bounded waiting, and never truncates the locked inode.
- feat: build, validate, verify, and atomically activate runtime generations. (#334, #395)
  Generation staging now verifies official GitHub release bytes, records
  provenance, preserves executable environments, and prints the native CLI path;
  the existing uv-managed upgrade path remains unchanged during the bake.
- feat: rotate and retain framework logs and run artifacts during maintenance. (#259)
  Logs remain queryable through archives while expired transcripts, pipeline
  journals, and processor channels are removed without touching active runs.
- feat: require explicit opt-in for shared ownership. (#365)
  Projects remain local-only until `ownership enable` validates the backend;
  transfer operations, doctor, status, and the dashboard expose that boundary.
- feat: manage repositories and host services from grouped dashboard views. (#229)
  The dashboard can register, unregister, and select repositories, group and sort
  aggregate rows, and inspect or repair automatic maintenance.
- feat: install `al` as a package-owned shorthand for `agents-live`. (#368)
  Artifact gates verify both entry points and confirm uv refuses to replace an
  unrelated existing `al` executable on Windows and POSIX.
- feat: establish the generation-deployment ownership and recovery foundation. (#334, #369)
  Versioned paths, an atomic data pointer, upgrade-owner detection, lifecycle
  planning, recovery semantics, and `doctor` visibility are now explicit.
- feat: search standard client skill roots for executable definitions. (#388)
  Discovery covers `Agents/`, `.claude/skills/`, `.github/skills/`, and
  `.agents/skills/`, while metadata filtering keeps guidance-only skills hidden.
- feat: resolve agent names across registered repositories. (#388)
  `run`, `start`, `stop`, and `status` use unique fallback matches and report
  qualified choices for ambiguity without changing explicit or persisted routes.
- chore: update GitHub workflows to Node.js 24 actions. (#364)
  The uv cache now keys from `pyproject.toml` while preserving checkout refs,
  fetch depth, job names, and release-tag resolution.

## 6.5.0 - 2026-08-22

- fix: retain managed dashboard identity during candidate acceptance.
  The operational gate now reads the PID from the public dashboard list's
  `PORT URL PID` columns, preserving identity-safe cleanup after browser checks.
- fix: recognize v2 watcher processes during candidate acceptance.
  Resident watcher checks now use the canonical metadata envelope without
  requiring launcher-role arguments removed by the unified runtime contract.
- fix: keep ownership registries scoped to their repositories.
  Multi-repository doctor, status, transfer, and dashboard operations now read
  and write each registry through its selected project instead of reusing
  another repository's ownership state.
- fix: keep Windows process management behind the hidden host launch policy.
  Watcher discovery and termination no longer start visible utility consoles,
  and detached children on every host now use the shared process-creation seam.
- fix: keep repository-scoped doctor checks within the selected project.
  Plain `doctor` and scoped repair no longer inspect unrelated registered
  repositories or wait on their ownership backends; `--all-repos` retains the
  aggregate behavior.
- fix: recognize v2 watcher metadata during candidate acceptance.
  The live acceptance preflight now resolves resident watcher identities from
  canonical metadata targets, while preserving markerless legacy discovery.
- fix: recognize resident watchers after route-scoped metadata is added.
  Upgrade acceptance, stop/start recovery, and host health now identify the
  watcher by the canonical target in its v2 envelope instead of mistaking the
  intervening `--metadata` option for the agent name.
- fix: make scheduled automation self-identifying and maintenance runs observable.
  Native schedules and watchers now carry one strictly validated metadata envelope,
  so the five-minute maintenance pass reaches the CLI instead of failing on drifted
  hidden flags. Correlated maintenance events record every outcome, and dashboard
  and quick-doctor health become stale after one hour without a refresh.
- fix: detached Windows watchers no longer open a visible terminal.
  Watchers now receive a private hidden console that their descendants can
  inherit, instead of asking Windows for a detached process that the default
  console host may draw on the desktop.
- fix: query every repository log when no specific file is named. (#377)
  Bare, `--agent`, and positional `agents-live logs` queries now read the
  per-agent records the runtime writes instead of targeting a nonexistent
  repository-wide filename.
- fix: allow `doctor --repair --dry-run` to preview convergence.
  The CLI accepts the documented repair-preview combination while keeping
  quick health checks exclusive with full diagnostics and repair modes.
- fix: preserve prepared release artifacts outside the mutable build directory.
  Preparation copies the receipt-bound wheel and source distribution into
  Git-local release storage, so later diagnostic builds cannot overwrite the
  bytes accepted through installed-tool and browser validation.
- fix: require resident watcher processes before candidate replacement.
  Acceptance now rejects started intent with no matching `watch-loop` process
  before browser setup or upgrade, naming the public stop/start recovery.
- docs: clarify UTC issue windows and foreground dashboard readiness.
  Agent guidance uses lower-bounded GitHub issue searches and treats dashboard
  API availability, not server-process exit, as the readiness signal.
- feat: show clickable dashboard URLs and select the next available port. (#367)
  `agents-live dashboard list` includes a loopback URL for every recorded
  dashboard, startup announces the selected URL, and `--port next` scans from
  8231 without changing fixed-port conflict behavior.
- feat: implement the schema-2 processor contract.
  A definition declaring `agents-live.schema-version: "2"` selects it. Run context, invocation
  options, and the control, log, and output channels reach a processor in the
  environment; `AGENTS_LIVE_CONTROL` replaces the version 1 convention of
  ending a run by printing `{"skip": true}`, which version 2 no longer reads.
  A pipeline post-processor now receives the `agents-live.result-path`
  snapshot on stdin. Version 1 definitions keep their existing behavior
  unchanged until it is removed in 7.0.
- feat: pass invocation instructions and options to a single run.
  `agents-live run <name> -p TEXT` and `--prompt-file PATH` add instructions
  for the model without editing the definition, and `-o NAME` or
  `-o NAME=VALUE` reaches every processor as `AGENTS_LIVE_OPTIONS`. Neither is
  recorded into an installed trigger, so an ad hoc run cannot change what a
  schedule does.
- change: make the definition body lead the agent prompt.
  A watch run's `Files changed:` listing previously preceded it and now follows it, ahead of
  the labeled invocation instructions and pre-processor context. Every agent
  that receives changed paths sees a differently ordered prompt.
- change: reject change sets too large for a processor environment.
  The run fails before anything is spawned, naming the count and the limit. Trimming the
  list would let a processor skip work it was never told about. Instructions
  and options are bounded the same way, where they are supplied, so nothing
  an invocation carries ever arrives silently shortened.
- change: keep upgrade help focused on complete upgrades and local candidates.
  `agents-live upgrade` remains the normal runtime-and-payload workflow and
  `--from` remains available for an accepted local artifact. Phase controls used
  by the replacement continuation remain accepted but are no longer presented
  as operator modes.
- fix: send the Claude prompt on stdin instead of the command line.
  A prompt passed as an argument was the one handoff bounded by the host's 32767
  character command line on Windows.
- docs: specify the processor contract as a filter.
  `processors.md` states what a pre- or post-processor receives and returns: the definition names the
  program and Agents Live adds no arguments, stdin carries data and nothing
  else, the value leaves on stdout unparsed, and control, structured logs, and
  invocation options each have their own handle in the environment. Processors
  come in three classes, from one that knows nothing about Agents Live to one
  that speaks to the pipeline MCP. Execution mode now constrains only the
  model, so a processor receives the same thing everywhere.

## 6.4.1 - 2026-08-17

- fix: publish the exact artifacts that passed installed-candidate acceptance.
  GitHub Actions still verifies the tagged source on Windows and Linux, then
  checks and publishes the release-attached wheel and source distribution
  instead of requiring independent cross-platform builds to be byte-identical.

## 6.4.0 - 2026-08-17

- fix: run deferred Windows upgrades from an isolated helper environment.
  The continuation interpreter now lives outside the uv tool directory it
  replaces instead of allowing uv to reuse the active installed environment.
- fix: prevent plugin convergence from rewriting an active Windows tool environment. (#354)
  Validation remains read-only, while any mutating convergence refuses before
  receipt parsing or uv execution and names the external-runtime recovery path.
- fix: explain cached quick-health degradation with stable categories and remedies. (#355)
  Fresh failed or unknown smoketest verdicts and repeated agent failures no
  longer trigger an expensive refresh or collapse into `refresh-failed`.
- fix: use compact local timezone abbreviations on every dashboard log event. (#356)
  Top-level startup, refresh, queued, started, completed, and failed messages
  share one timestamp formatter, while continuation payloads remain indented.
- fix: diagnose Windows provider shims through the executable resolver dispatch uses. (#246)
  Doctor reports refused Claude or Copilot shims for declared providers and
  points to the native WinGet package instead of an unusable npm path.
- fix: surface PowerShell completion activation during native Windows init. (#244)
  Init prints the generated script path and exact `$PROFILE` dot-source line
  without editing the operator's shell profile.
- feat: expose one declared PipelineMcp result through `run --json`. (#357)
  Pipeline definitions can name an absolute result path; published, missing,
  and JSON `null` values remain distinct without changing run success or exit.
- feat: escalate consecutive terminal agent failures through existing health surfaces. (#123, #358)
  A fixed three-failure threshold degrades automatic maintenance, status shows
  the canonical agent's streak, success resets it, and skipped runs are ignored.
- docs: make native Windows installation and first-run guidance accurate. (#243)
  The current uv-tool workflow uses native provider installers, handles stale
  shell PATH state explicitly, and documents completion activation without
  promising the deferred side-by-side installation architecture.

## 6.3.8 - 2026-08-16

- fix: build release artifacts only from tracked source.
  Candidate preparation now overlays validated version files onto an immutable
  Git snapshot, preventing ignored local files from changing source archives or
  failing exact-hash publication after a tag is published.

## 6.3.7 - 2026-08-16

- fix: make focused local deployment resolve its runtime dependencies.
  The standalone PEP 723 script now starts outside an editable project
  environment instead of failing before deployment on its first package import.
- chore: reuse verified evidence across release phases.
  Preparation records immutable gate and artifact receipts on an isolated
  candidate branch, acceptance preflights and resumes from verified replacement,
  paid provider validation runs last, and publish reuses exact-SHA CI artifacts
  without duplicate `main` or publish-job gate runs. A focused local deployment
  workflow applies the same evidence-invalidation model to merged `main`, while
  reusing release-owned state and Windows handoff checks and preserving managed
  dashboards around installation.

## 6.3.6 - 2026-08-16

- fix: preserve structured Copilot answers when JSON events omit their phase. (#335)
  The parser retains the last phase-less answer while excluding explicitly
  non-final messages and `task_complete` control continuations. Legacy final
  answers keep precedence, and provider usage remains attached to the result.
- fix: decode current and historical candidate cost usage encodings.
  Cost verification rejects malformed, non-positive, and non-finite values.
- fix: drive candidate dashboard Start controls by accessible name.
  Browser acceptance now exercises both initially started and initially stopped
  agents without serializing the apostrophe-bearing label as an invalid selector.
- fix: wait for candidate dashboard health refresh before Run.
  Browser acceptance now waits for a persistent final-health marker after the
  table refresh, so the next action cannot race a replacing row or depend on a
  transient notification.
- fix: require full installed candidate acceptance before publication.
  A prepared local tag cannot be pushed until its exact wheel has upgraded the
  uv-managed consumer tool and passed live CLI, browser dashboard, semantic
  health, plugin cost, log-correlation, lifecycle restoration, and process
  cleanup checks. The acceptance receipt is bound to the commit, annotated tag
  object, and wheel digest, revoked before every retry, and revalidated after
  release gates.

## 6.3.5 - 2026-08-14

- fix: quiesce and restore installed-tool watchers during Windows upgrades. (#324)
  Started intent remains unchanged while watchers finish active dispatches and
  exit at idle boundaries. The replacement runtime restores them through
  ordinary convergence, while dashboards remain explicit blockers and every
  upgrade phase shares one correlation ID.
- docs: consolidate current architecture and operations guidance.
  Obsolete historical pages and duplicate status material were removed, with
  maintained Windows, WSL, lifecycle, and release guidance linked from the
  remaining repository and shipped documentation.

## 6.3.4 - 2026-08-14

- fix: refresh dashboard health through modern automatic maintenance. (#325)
  A successful rerun replaces a stale failing smoketest verdict, while a
  current failure records a degraded beacon through the same canonical writer.
- chore: retire the obsolete legacy execution cluster.
  Upgrade, uninstall, watcher discovery, launcher resolution, and 5.x trigger
  conversion now use current lifecycle and runtime ports. Explicit 5.x artifact
  migration remains supported without retaining the old execution engine.

## 6.3.3 - 2026-08-14

- fix: refuse package-index downgrades before upgrade mutation. (#320)
  An explicitly configured uv mirror must fresh-resolve at least the installed
  stable version, or the newer stable release already found by the update
  check. Failure stops upgrade before any mutation or deferred handoff.
- fix: let stale watchers hand off after a runtime upgrade. (#204)
  A watcher finishes any active dispatch, stops its change source, and
  immediately relaunches its marked subscription through the current runtime;
  an idle watcher checks within 60 seconds.
- fix: diagnose dependency failures after Python processor crashes. (#254)
  A failed PEP 723 processor is never rerun; dispatch fresh-resolves only its
  dependency graph and records whether resolution failed or an import/API
  incompatibility remains.
- fix: restore isolated, schema-checked Copilot-family pipeline runs. (#317)
  The standalone stdio bridge no longer shadows the MCP SDK, fenced `put`
  blocks seed frozen run-scoped schemas again, and Copilot exposes only the
  pipeline tools plus its inert completion control. Post-processed runs retain
  provider usage and transcript metadata, and a real subprocess handshake now
  guards the bridge on Windows and Ubuntu.
- docs: add complete mediated Markdown-polisher examples and clarify local operational boundaries. (#116, #215, #234)
  Runnable plan and pipeline variants enforce the changed-file set before
  writing. The command and diagnostics guides describe uninstall refusal and
  deferred Windows completion, while the dashboard endpoint records why its
  unauthenticated inventory requires a loopback-only bind.

## 6.3.2 - 2026-08-13

- fix: let a state write wait out a Windows hold on its destination.
  Every durable file this tool keeps goes through one atomic write, whose
  concluding rename succeeds on POSIX no matter who holds the target open.
  Windows refuses while any process holds it without share-delete, which a
  plain read omits, so one command reading a state file made another's write
  fail outright, as do antivirus and indexer scans of a freshly written file.
  The rename now waits briefly for the holder to let go and still reports a
  destination that never frees.

## 6.3.1 - 2026-08-13

- fix: stop sending provider CLIs an `--mcp` flag they never accepted. (#296)
  Neither `copilot` nor `claude` has ever had a bare `--mcp` option, so every
  agent declaring `agents-live.mcps` outside pipeline mode was rejected at
  startup before the agent ran. Server definitions already reach both CLIs
  through their config-file flags, which is the mechanism pipeline mode has
  always used. The fifth cross-module invariant now probes each installed
  CLI's own help text and fails on any flag a provider emits that the CLI
  does not accept, so a fake runner can no longer enshrine an argument the
  real command rejects.

## 6.3.0 - 2026-08-13

- fix: report an oversized prompt as an oversized prompt.
  POSIX allows a command line into the megabytes, so a definition that grew
  past 32767 characters ran there for months and failed on Windows as
  `WinError 206`, "the filename or extension is too long" - naming the one
  thing that was not wrong. The shared spawn seam now measures the command
  line first and reports how far over the limit it is, so the guard covers
  plugin providers too.
- test: hold cross-module invariants that a single suite cannot see. (#184)
  Four agreements now execute rather than being restated in prose: an outer
  timeout must outlive the work it bounds, every provider that reports spend
  must produce it under the key the dashboard reads and must ask for a
  machine-readable stream to derive it from, and none may capture output
  through a pseudo-terminal that exists only on POSIX. Each was demonstrated
  to fail when its guarded fact was broken.
- feat: add a quick automatic-maintenance health check. (#309)
  `doctor --quick` returns cached host health as JSON, refreshes stale or
  missing health through the existing maintenance operation, and fails when no
  current record is written.
- fix: stop a foreground dashboard quietly on Ctrl+C. (#249)
  Ctrl+C is the documented way to stop it, so it is the ordinary exit path,
  but an unguarded server call ended the run in a traceback that read like a
  crash.
- fix: keep log commands readable on a legacy Windows console.
  `logs` and `logs timeline` print agent output verbatim, so a single emoji in a
  transcript ended the command in a `UnicodeEncodeError` traceback. The
  dispatcher reconfigured only its own streams, which never reached the
  subcommands it runs as subprocesses; it now exports the UTF-8 setting they
  inherit.
- fix: read Copilot run cost from its machine-readable stream.
  The CLI prints its cost footer only to an interactive terminal, which Windows
  cannot allocate, so runs there recorded no spend at all. Runs now request the
  JSON stream, which reports the same figures on every host and needs no
  pseudo-terminal to wrap them.
- fix: keep dashboard history and refresh responsive.
  A read-only refresh pulled the ownership registry over the network and
  reparsed every log on each pass, and history recorded under an agent's former
  display name never reached its row.
- fix: bound a deferred Windows upgrade helper's wait on a busy environment.
  A live helper is what tells the handoff its slot is in use, so one process
  that never exits refused every later upgrade as already queued.

## 6.2.0 - 2026-08-12

- fix: reject concurrent worktree and index changes throughout release preparation. (#227)
  Release commits and tags are created only when the exact validated file bytes
  survive every gate, staging, and commit boundary.
- fix: report unresolved Git index entries before automated agents run. (#253)
  `doctor` fails health checks when a registered repository has unmerged paths
  without exposing their names in diagnostics.
- fix: manage deferred Windows upgrade and uninstall helpers through the runtime supervisor. (#293)
  Durable handoffs persist full process references, reject recycled process IDs,
  and share the supported host process contract.
- fix: resolve project-defined MCP servers without weakening pipeline isolation. (#296)
  Plan and write agents can use servers declared in `.vscode/mcp.json` or
  `.mcp.json`; generated provider configuration is scoped to one dispatch and
  removed afterward.
- fix: give processors a stable identity, log destination, and strict diagnostics. (#287)
  Handlers receive the canonical agent identifier and supported JSONL path,
  while schema checks now report malformed live and archived records
  consistently.
- fix: exclude plaintext diagnostic logs from torn-event warnings.
  `doctor` no longer counts valid dashboard transcripts or process stderr as
  unreadable structured records.
- fix: distinguish dashboard port conflicts from dashboards this host can stop.
  Recovery guidance no longer implies that `dashboard stop` can release an
  unrelated or unrecorded listener.
- feat: normalize provider list-cost telemetry and document model selection. (#300)
  Claude and Copilot runs retain comparable list-price equivalents without
  presenting them as invoice charges, and the shipped skill includes current
  model-selection guidance.
- feat: keep the managed Agents Live skill payload out of target repository changes. (#301)
  Install and refresh generate a payload-local ignore file without hiding
  sibling skills or mutating the Git index.

## 6.1.1 - 2026-08-12

- fix: hand a post-processor the extracted value, not the text around it.
  A provider wraps its answer in prose and a session footer, and the processor
  is the reason the value was extracted at all; it was being given all 24,637
  bytes and failing on the first one.
- fix: record a run under its canonical identifier however it was invoked.
  `run --name <display name>` wrote a second log file that identifier-keyed
  readers never found, hiding manual runs from the dashboard's history, cost,
  and health columns and letting the older file decide a row's colour.

## 6.1.0 - 2026-08-12

- feat: move an agent between runtimes from the CLI again. (#289)
  `start --transfer-here` claims an agent and starts it here;
  `start --transfer-to` assigns it to another runtime and withdraws its
  triggers. Ownership could previously only be claimed toward the host running
  the dashboard, while the documentation still named flags 6.0 had removed.
- feat: record the AI credits and tokens a run reported. (#294)
  The provider prints them in its session footer and they were discarded, so
  both cost columns had never shown a number. The dashboard reports credits
  rather than a currency nothing measures.
- fix: write each log record in a single append. (#290)
  Concurrent writers could previously interleave halves of a record. `doctor`
  reports records already lost that way; every reader skips them, which is why
  the loss went unnoticed.
- fix: pin a pending Windows upgrade to the process holding its pid. (#292)
  A reused pid read as an upgrade in flight and refused every later upgrade.
  Adds `process_start_time` on both hosts.
- fix: read agent output past a provider's session footer.
  An agent that produced valid JSON and exited zero was recorded as a parse
  error once the CLI began printing a footer after the answer.
- fix: resolve the CLI a dashboard action launches. (#288)
  Actions ran an interpreter that cannot import the package.
- fix: read run history once per refresh instead of once per row.
  A repository with 21 agents and 50 MB of history took 7.8s per refresh and
  dropped the browser websocket. A row is also coloured by its newest run
  rather than by the last record read.
- fix: answer log queries from the repository, not one file.
  `logs --errors` missed failures in per-agent logs, and every reader now
  resolves a relative `--since` window the same way, so
  `logs timeline --since 30m` no longer reports nothing.
- test: restore behavioral coverage and gate the built dashboard. (#279)
  Covers ownership, trigger stores, plugin declarations, provider selection,
  and damaged logs, and a release gate now starts the built wheel's dashboard
  and asserts its rows and action availability.

## 6.0.6 - 2026-08-11

- fix: honor shell processor shebangs on POSIX hosts. (#283)
  Executable `.sh` processors now run through their declared interpreter, and
  non-executable processors fail with a clear validation error.
- fix: skip malformed timeline records without timestamps. (#284)
  Valid neighboring events remain queryable when a schema-5 log contains a
  damaged record.
- fix: accept dashboard project arguments and bind refresh timers safely. (#285)
  `agents-live dashboard PROJECT` reuses repository selection, and disconnected
  clients can no longer crash a delayed refresh.

## 6.0.5 - 2026-08-10

- fix: make native Windows self-upgrades observable and single-flight.
  One correlated helper now owns each installed environment, records a bounded
  transcript and terminal outcome, recovers after parent exit, and refuses a
  second queued upgrade. (#281)
- fix: refuse incompatible definitions and plugins before runtime replacement.
  Upgrade validates registered projects, wheel integrity, retired entry-point
  groups, and current entry points against the candidate runtime before uv can
  mutate the installed tool.
- fix: keep the dashboard usable when registry ownership cannot load.
  Ownership failures now produce a CLI-owned read model with unavailable owner
  state and disabled Start, Stop, and Claim actions instead of a traceback.
- docs: document the approved uv package source for Microsoft-managed hosts.
  Native Windows and WSL use separate user-level configuration, and operators
  verify an exact release before forcing an install from a proxy that may lag.
  A local-wheel procedure isolates core validation from dependency retrieval,
  5.x definition migration, and private-plugin compatibility.

## 6.0.4 - 2026-08-10

- fix: lifecycle collection applies ownership mode per registered repository. (#275)
  Local repositories remain local while registry-managed repositories filter
  subscriptions through the ownership backend, regardless of the selected
  default repository.
- fix: dashboard Start, Stop, and Stop-all actions follow started state. (#276)
  Started local agents can now be stopped and cannot be started again; stopped
  local agents expose the inverse actions.
- fix: unknown `agents-live.*` metadata is visible without blocking execution. (#260)
  `status --json` carries the unknown keys and `doctor` explains that they may
  be misspelled or require a newer runtime.
- fix: release-note diagnostics distinguish unassociated pull requests from missing changelog entries. (#277)
  Curated entries whose wording differs from their pull request title no
  longer produce a false claim that no changelog entry exists.

## 6.0.3 - 2026-08-09

- fix: `agents-live dashboard --dev` starts its reload worker.
  The NiceGUI child process now enters the dashboard main routine when Python
  launches it as `__mp_main__`, allowing the development server to bind.

## 6.0.2 - 2026-08-09

- fix: `agents-live dashboard` starts from the installed package again.
  The dashboard now loads structured-log queries from their 6.0 observability
  package instead of importing the retired top-level `qlog` module.

## 6.0.1 - 2026-08-09

- fix: plugin convergence targets the uv tool environment even from an active virtualenv. (#262)
  Upgrade resolves the installed tool environment before replacing the runtime
  and uses its receipt when restoring declared plugins. A missing receipt now
  names the searched environment and recommends leaving a shadowing virtualenv.
- fix: retired plugin registration failures no longer crash `upgrade`. (#270)
  Compatibility discovery now catches both entry-point import failures and
  exceptions raised by a returned 5.x registration callable, preserving the
  command needed to install the replacement plugin.
- fix: POSIX watcher reboot entries stay below cron command-length limits. (#267)
  The durable command loads its watch expression from the definition and keeps
  the encoded artifact marker only in the ownership comment. Immediate watcher
  starts still receive the canonical expression and process fingerprint.
- fix: automatic maintenance refreshes the documented host health beacon again. (#268)
  `agents-live internal maintain` now runs 6.0 lifecycle convergence and
  atomically writes `health.ok` with current repository, watcher, and schedule
  counts. Failed checks and dry-runs do not refresh the beacon.
- fix: a missing ownership plugin reports the required entry point instead of crashing.
  An isolated wheel or incomplete multi-host install now fails closed with an
  actionable `agents_live.ownership` diagnostic rather than a `NameError`.
- fix: migration preserves exact-file watches instead of converting them to directory globs. (#265)
  Existing directories and paths with a trailing separator still become
  recursive watches, explicit globs remain unchanged, and an absent ambiguous
  path stays exact rather than silently becoming a pattern that cannot match.
- fix: `doctor --repair` reports post-repair host health and exits accordingly. (#266)
  A successful WSL liveness repair no longer prints the stale pre-repair error
  or requires a second invocation to return success. Dry-run continues to
  report current health because it does not change the host.
- fix: a 5.x plugin no longer crashes the CLI, and is refused before installation. (#263)
  A distribution still declaring the retired `agents_live.agents` group was
  installed by convergence, because the group was only checked when validating
  what was already installed. Loading it then failed at import time inside the
  legacy adapters and took the whole process with it, including `upgrade`,
  which is the command that would have replaced it. It also stayed pending
  forever, so every convergence reinstalled it. A declared wheel is now read
  before installing and refused with the declaration to update, and an
  entry point that will not load is reported and skipped rather than raised.
  Reached by upgrading a host whose checkout had not yet synced the commit
  that bumps the plugin declaration.
- fix: a partly converted repository records what it adopted. (#261)
  Started state was withheld from any repository holding a definition that
  did not parse, which was too broad: convergence still adopted the legacy
  triggers it could map and installed their subscriptions, so the host ran
  agents that `status` reported as stopped. Only an adoption that found
  nothing at all is now withheld, which is the case that would otherwise
  spend the one chance to adopt.

## 6.0.0 - 2026-08-09

- feat!: definitions are conforming Agent Skills with namespaced execution metadata. (#255)
  This release is a major refactoring of the package and an alignment of the
  definition format with Agent Skills. A definition is
  `Agents/<name>/SKILL.md`, or `<name>.md` in a configured discovery root, and
  it is a valid Agent Skill that other tools can read. Execution policy is
  quoted `agents-live.*` metadata under schema version 1, so what Agents Live
  adds sits in its own namespace rather than in fields of its own invention.
  Every definition gets a path-derived canonical identifier, so two roots may
  hold the same name.

  BREAKING CHANGE: the runtime contains no old-format loader. Run
  `agents-live migrate` once per repository to convert 5.x definitions;
  `handler` is retired in favour of `agents-live.post-processor`, whose
  failures report `post_processor_crash`. The public `heartbeat` command is
  removed and WSL liveness is converged automatically. The canonical watch
  expression changes every watcher fingerprint, so each started watcher
  restarts once after the upgrade.
- refactor: the package is organised around a runtime port and an agent port.
  Immutable primitive records cross each seam, one convergence path owns host
  state, and `dispatch.py` is the single handoff. Command handlers live under
  `cli/`, host implementations under `runtime/hosts/`, durable intent under
  `state/`, observability under `obs/`, and one-major-cycle 5.x migration
  code under `legacy/`.
- fix: adoption survives an upgrade that happens before the migration.
  A 5.x host has no started state, so 6.0 adopts one: it maps each installed
  legacy trigger to the canonical identifier of the definition it names. That
  happens once, and only definitions that parse can be mapped. Upgrading the
  tool before converting the definitions meant the first convergence saw a
  repository where nothing parsed, initialised started state to the empty set,
  and spent the adoption on nothing; every agent then had to be started again
  by hand after migrating. Started state is no longer initialised from a
  repository whose definitions did not all load, unless the caller asked for a
  specific change. (#261)
- fix: migration reaches definitions in configured `agent_directories` roots. (#257)
  6.0 ships no old-format loader, so `agents-live migrate` is the only way to
  convert a repository. It scanned `Agents/` alone, leaving definitions in
  configured roots unrunnable after an upgrade that reported success. A scan
  now covers every discovery root and skips files that already carry
  `agents-live.` metadata, so it reports what is left rather than re-reporting
  what is done. The migration documentation also covers upgrading a machine
  that is already running agents: either half may lead, because a 5.x runtime
  holding converted definitions abstains rather than pruning, and a repository
  declaring plugins is easiest converted first. (#261)
- feat: a definition written for a later release asks for an upgrade instead of failing as invalid.
  A repository is often synced to a host before the tool on it is upgraded. A
  definition declaring a schema version above the one the running release
  implements is now refused with `runtime_outdated`, naming the installed
  version and the upgrade command, and its trigger is preserved so the agent
  resumes once the tool is upgraded. An unrecognised `agents-live.` key is no
  longer fatal: keys are only added for additive capabilities, so an older
  runtime honours the rest of the definition and runs it. `status --json` gains
  the definition path and its execution policy, so a caller no longer has to
  parse frontmatter to learn how an agent runs.
- fix: one unreadable definition no longer removes a repository's automation.
  Discovery stopped at the first failure, so collection reported the whole
  repository as empty and convergence withdrew every trigger and watcher it
  owned, on the five-minute maintenance schedule and without being asked. A
  parse failure is now isolated and reported by `status` and `doctor`. A
  repository that will not resolve, and a started definition that will not
  parse, keep the artifacts they already own until they resolve again or are
  stopped.
- fix: `agents-live logs timeline` starts again.
  It failed on an import before reading a single argument, which took away one
  of the two commands the diagnostics guidance tells you to use.
- fix: `agents-live migrate` converts the definitions it was refusing.
  `allow-tools` was rejected as an unknown field although the converter
  already handled it, every error now names the file it came from, and the
  refusals for `owner` and for a runtime carrying arguments explain what to
  do instead.
- fix: `agents-live run --json` reports the run outcome.
  Machine consumers received the agent's text with no status or failure
  category, so a skip and a crash looked alike.
- fix: `agents-live stop` works once a definition file has been deleted.
  That is when withdrawing its automation matters most.
- fix: `agents-live start` reports what it could not start.
  A definition that declares no schedule or watch is called out instead of
  reported as started, and `--all` exits nonzero when it skipped anything.
- fix: a run lock that cannot be read is abandoned after a day.
  An unreadable lock named no owner to wait for and blocked that agent
  permanently.
- fix: a scheduled run records what its processors produced.
  A scheduled invocation is quiet and its streams are redirected away, so a
  pre- or post-processor's output and warnings went nowhere at all: the run
  event carried only success or failure. The durable record now carries the
  output and any diagnostics, bounded, so `agents-live logs` shows what
  happened. Structured emission from a processor remains unavailable and is
  tracked by issue #105.
- fix: migration rewrites a definition in place instead of relocating its processors.
  `agents-live migrate` converted every definition into a `<name>/SKILL.md`
  bundle and copied its processors into it. That silently broke any 5.x
  processor deriving the repository root from its own location, left the
  originals behind to drift from the copies, and split helpers that several
  definitions deliberately shared. The default is now a frontmatter-only
  rewrite: the definition and its processors stay where they are, and only
  the reference spelling changes. `--bundle` performs the old conversion for
  a definition that should become a self-contained skill.
- fix: provider plugins are discovered again, and a 5.x plugin says so.
  Plugin validation accepted the retired `agents_live.agents` group while
  provider discovery read `agents_live.providers`, so a plugin declaring
  either one was rejected outright or accepted and then never loaded, which
  surfaced much later as an unknown provider at dispatch. Each seam now owns
  its group name and validation reads those, and a distribution still
  declaring the retired group is refused with the group to port it to.
- docs: state what the 5.x migrator cannot convert, and what to do instead.
  `owner`, `env`, and a `runtime` carrying arguments stop a conversion rather
  than being guessed at. Until now the refusal messages were the only place
  any of that was said.
- fix: native Windows upgrades preserve co-installed plugins across the external handoff. (#251)
  The continuation reads the upgraded tool's receipt instead of its temporary
  environment, so declared plugins and their ownership backends are restored.

## 5.5.2 - 2026-07-30

- fix: native Windows upgrades no longer destroy the installation they run from. (#248)
  An installed command now exits before an external uv environment rebuilds
  the tool, so Windows cannot leave the environment without its packages when
  the running interpreter prevents removal of the executable directory.

## 5.5.1 - 2026-07-30

- fix: `smoketest` runs on a host that has one agent CLI rather than a particular one.
  It defaulted to `claude` and failed outright where only Copilot was
  installed, which also made the release gate unrunnable there. It now picks
  the first runtime the host can actually launch, preferring `copilot`, and
  `--runtime` still names one explicitly. Launchability is decided by the same
  pinning that dispatch uses, so a name answered only by a Windows shim counts
  as absent rather than present.

## 5.5.0 - 2026-07-30

- fix: native Windows Copilot runs resolve the installed CLI and decode its output reliably. (#238, #241)
  Executable pinning continues past refused PowerShell and batch shims to the
  first native executable on PATH. Captured subprocess output is decoded UTF-8
  through one host-runtime member instead of the platform locale, which on
  Windows was the ANSI code page and made successful steps report failure.
  PowerShell is told to write UTF-8 rather than assumed to: it emits the
  console OEM code page into a pipe, so a non-ASCII path in the WSL heartbeat
  or in an enumerated command line was corrupted before anything decoded it.
- fix: timed-out framework smoketests leave maintenance and the next run usable. (#232)
  Recovery cannot block on output handles a detached descendant inherited, and
  it reports the last stage reached before the timeout. Smoketest fixtures are
  also never adopted by host maintenance: the sweep used to try to restart a
  fixture watcher a killed run left behind, and a failed restart suppressed the
  next smoketest, which is what would have cleaned the residue up.
- fix: Copilot pipeline mode keeps its independently resolved MCP bridge compatible. (#240)
  The bridge now shares the package's MCP 1.x constraint and starts in a fresh
  uv script environment instead of failing behind an agent timeout.
- fix: shipped handler examples run on every supported host. (#239)
  A dependency-free Python `write-files` template replaces the Bash and jq
  default, while Windows documentation states that shell handlers remain a
  POSIX-only capability.
- refactor: the crontab is a trigger store beside Task Scheduler, not a special case.
  Crontab mechanics moved out of `headless` into a `crontasks` module that
  answers the same questions as `wintasks` with the same signatures, so the
  scheduling dispatch point chooses a store once instead of branching on the
  platform in every operation. No trigger changes form.
- feat: native Windows installs generate PowerShell completion. (#233)
  It sits alongside the Windows-local Bash and Zsh files. Linux and WSL
  continue to install only Bash and Zsh completion in their own XDG data
  home. Neither runtime probes or writes the other runtime's files.
- fix: an upgrade refuses rather than half-rebuilding an installation in use. (#231)
  Windows will not let uv replace a file another process holds open, and uv
  discovers that only part way through rebuilding the tool environment, which
  removed a plugin and left the runtime on the previous version. The upgrade
  now names the watchers and dashboards running out of the installation and
  changes nothing until they stop.

## 5.4.2 - 2026-07-29

- fix: native dashboards no longer reject their own loopback server. (#228)
  NiceGUI re-executes the dashboard script to build the root page after its
  server starts. That page execution now skips launch-only port checks and
  registry writes, preventing the false conflict and its shutdown traceback.
  The framework smoketest now requests the rendered root page as well as the
  agent API so this script-mode path stays covered.

## 5.4.1 - 2026-07-29

- fix: detached update checks no longer lock the invoking directory. (#224)
  Interactive commands can start a background PyPI version check. On Windows,
  that child inherited the project as its working directory and could briefly
  prevent a temporary or disposable project from being removed after the
  command finished. The host-scoped check now runs from the user home.
- fix: release publication runs the canonical gates with complete dependencies. (#218)
  The publish workflow now delegates its audit, suite, and build commands to
  the release tool instead of maintaining a second copy that can drift. This
  prevents a tagged release from passing locally but failing before PyPI when
  a test dependency is added to only one workflow.
- fix: legacy Windows clock tasks repair themselves before over-firing. (#194)
  A task written before scheduled invocations carried `--scheduled` could
  bypass both the dueness check and the duplicate-fire claim, turning every
  coarse Task Scheduler wake into an agent run. The first ambiguous invocation
  now rewrites that task and skips once. A manual command explains the repair
  and can be repeated immediately; quiet scheduled invocations remain silent.
- fix: wheel metadata explicitly declares every packaged runtime asset. (#214)
  The skill payload and Windows heartbeat script no longer reach the wheel
  only as a side effect of being tracked by Git. The obsolete line-ending rule
  for the removed Windows Script Host launcher is also gone.
- fix: `uninstall` removes the tool without stranding host state. (#219)
  Three things outlived it. A running watcher holds the executables uv
  has to delete, so the removal failed on Windows, and it failed after
  the heartbeat, the check-and-repair loop, and the completions were
  already gone. Per-agent triggers were never withdrawn at all, so every
  scheduled task and crontab entry kept firing on schedule at an
  executable that was no longer there. And the uninstalling command is
  itself running out of the environment being deleted. Uninstall now
  stops its own watchers first and refuses to remove anything if one
  survives, so a failure leaves a working installation to retry from; it
  sweeps the triggers host-wide across every project, which is the only
  way to reach entries pinned to a project that has since been deleted;
  and on Windows it hands the final removal to a helper that waits for
  both this process and its launcher to exit. Throughout, a watcher or a
  trigger is claimed only when it runs out of the installation being
  removed: anything aimed at a source checkout still works afterwards
  and is left alone.

## 5.4.0 - 2026-07-28

- fix: a credential on a command line no longer reaches `admin.log`.
  (#212) Every administrative event records the invoking argv, so a
  state change traces back to the cron entry, CLI invocation, or agent
  that caused it. It was recorded verbatim, which meant a token or
  password given as an argument was written to a host log in plaintext
  and printed back by `agents-live logs` on demand. The value after a
  credential flag, and the value half of a `--flag=value` form, are
  replaced with a placeholder; the flag stays, because the shape of the
  invocation is the diagnostic and the value never was.
- fix: a spawned agent is judged by its status, not by how long it ran.
  (#211) The dispatcher waited a second and a half and reported any
  child that had already finished as having died, whatever its status,
  which its caller reads as a failed dispatch. The runs most likely to
  finish inside that window finish on purpose: a pre-processor that
  returns skip, an agent this host does not own. So whether a dispatch
  counted as successful came down to a race between the host's speed
  and a sleep, passing on a slow machine and failing on a fast one.
  Only a non-zero status is a failure now. The log handle opened for
  the child is also closed in the parent, where it had been leaking for
  the life of the caller.
- fix: the export-clean gate reads path names, not just file contents.
  (#213) It scanned the inside of known text files, so a personal path
  in a name shipped whatever the file held; two files named for
  absolute temp paths once survived several releases that way. It also
  could not see a WSL home reached from Windows, because that form is
  backslash-separated and the pattern was written for POSIX, and its
  exclusions compared forward-slashed patterns against a backslashed
  path, so the runtime log and data directories were skipped on POSIX
  only.
- fix: a scheduled agent that declines a fire says why. (#187)
  A native trigger can be coarser than the expression it came from, so
  the dispatcher checks each fire and declines the ones that are not
  firing times. The decline reached the structured log and nothing
  else, so running a scheduled agent by hand outside its firing minute
  printed nothing and exited 0, which reads as a completed run. The
  line is subject to `--quiet`, which every persisted scheduled
  invocation carries, so cron mail and Task Scheduler see what they saw
  before.
- perf: the Windows process table is read without PowerShell. (#168)
  Every question about whether a watcher is running comes back to this
  one read: `status`, the dashboard, the health loop, `stop`, the
  orphan sweep, and an upgrade naming what it left behind. Asking CIM
  for it meant starting PowerShell, which cost seconds and, after #165
  made the read happen once per pass rather than once per agent, was
  most of what a dashboard page build spent its time on. The pids now
  come from a process snapshot and the arguments from `ntdll` directly.
  Measured on a host running about 260 processes: 35ms against 1.3s
  warm, and against 3.0s when PowerShell is cold. The two readers were
  compared live on the same host: 260 processes seen by both, with
  identical text for every one of them, and the same answer for which
  processes are ours. The direct read
  also recovers command lines CIM reports as null. `ntdll` is not a
  contract and the interface is Windows 8.1 and later, so the CIM read
  stands as the fallback whenever the direct one is unavailable.
- fix: the pipeline server is built before its start timeout begins.
  (#207) The five-second budget was meant to cover binding a socket, but
  the work it actually enclosed was importing uvicorn and the mcp SDK
  inside the server thread, over a second warm and much more on a first
  run reading those packages off disk for the first time, which is where
  a cold start ran out of budget and failed once in the smoke test.
  Worse, a failure while building the app was not caught: the thread
  died, nothing signalled readiness, and the caller waited out the full
  timeout and reported what read like a bind failure, so a missing SDK
  and a slow machine were indistinguishable. Construction now happens on
  the calling thread, where an import error raises itself, and the
  timeout covers only the bind.
- fix: the mcp dependency is held below 2.0. (#205)
  That release removes `mcp.server.fastmcp`, which the pipeline server
  is written against, and the dependency carried no upper bound, so any
  new install resolved it and pipeline mode failed at import. The suite
  went from green to three errors within the hour with no change on
  this side, which is the signal a user would have got on a fresh
  install. The bound is lifted by the port to the 2.x server API, not
  before.
- fix: an upgrade names the watchers it left on the old version. (#188)
  Replacing the runtime does not stop the processes already running it:
  a running process has its code loaded and keeps executing it, on
  POSIX because the replaced file keeps its inode for as long as a
  process holds it, and on Windows because the executable a process is
  running cannot be replaced at all while it runs. Either way every
  watcher that was running kept the old release while the upgrade
  reported success. The upgrade now reads the process table before it
  installs and, once the install lands, names each watcher still alive
  by agent, pid, and project, with the restart to run in each project.
  The count and the agent names go on its admin event, because the
  symptom turns up days later and to someone else. Restarting them is
  left to the operator: an upgrade should not interrupt work
  mid-dispatch on its own.
- fix: the code that moved this tool's executables aside is gone. (#190)
  It renamed a locked executable so uv could write the name while the
  running process carried on from the renamed file. Measured against a
  real installation, a uv trampoline refuses the rename as well as the
  write, whether it is the launcher on PATH held by the running command
  or the tool-environment copy held by a watcher, so the mechanism had
  no working case on the platform it existed for. #189 had already
  stopped depending on it. What made the suite miss this is worth
  saying: every test of it mocked the lock check, so the mechanism was
  proved against a host that does not exist.
- fix: the log readers no longer resolve a project root while they load.
  (#202) `qlog.py` and `timeline.py` did it at import, so running either
  directly outside a project raised a traceback from the import
  statement rather than the sentence the command had ready, and the
  smoke suite could only import them from inside a project. Each path is
  now resolved by the function that needs it. An invariant in the suite
  asserts no module resolves a root as it loads, which is the same
  defect fixed in the smoketest in the previous release and guarded
  three different ways across the tree.
- fix: piped log output is now plain ASCII. (#186)
  The query tool drew its table with box characters, and a Windows
  console decodes a captured pipe at its own codepage, so the
  sanctioned way to read runtime state turned to noise exactly when the
  reader was a program. A terminal still gets the drawn table; anything
  else gets column rules, one row per line, and a row count. `--format`
  says so, and names csv and jsonl as the forms to parse.
- fix: an agent timeout records the elapsed time and attempt count.
  (#183) The error carried the configured limit, which is what the
  operator already knew; the elapsed time and the attempt count, which
  distinguish a slow link from a wedged one, were not written down at
  all. Both are on every retry warning, on the terminal error, and on
  the agent phase of a successful run, and the exception carries them
  for a caller that has to explain itself.
- fix: the smoketest says when it stopped at a host limit. (#185)
  An agent that exhausted its retries failed the run with the same
  shape as a broken contract, so a link that was merely slow read as a
  defect in the tool. The verdict names the limit, carries the attempt
  count and the timeout it hit, and records a category that the health
  check reports alongside the reason.
- feat: a capability probe that refuses or drags is logged. (#183)
  Every host-mutating command asks the pre-dispatch gate whether the
  host can do what it is about to be told to do, and until now the
  answer left no trace, so a slow probe looked like a slow command. A
  refusal and any probe over five seconds are recorded with the
  capability, the operation that needed it, how long it took, and why
  it said no. A fast pass stays silent, because a row per invocation
  would bury the interesting one.
- fix: a refused task query fails fast instead of walking the store.
  (#191) Probing the scheduler asked for the tool's own folder and,
  when that came back empty-handed, fell back to querying every task on
  the host, which on a managed host is a two-minute wait for an answer
  already known. The fallback now runs only for the one reply that
  warrants it - the folder is not registered yet - and any other
  refusal is reported as it is read, with a timeout on each query so a
  wedged scheduler stops the probe rather than the command.
- fix: the smoketest reports a missing project root in its own words.
  (#184) The module resolved the root while being imported, so running
  it outside a project raised a traceback before the command could say
  what was wrong. The lock path it needed the root for is resolved when
  the lock is taken.
- refactor: platform knowledge lives in the modules that own it.
  (#191, #184) Windows details had leaked outward: the task folder was
  spelled in two places that had to agree, the watcher prerequisite
  check reasoned about the host inline rather than asking the
  pre-dispatch gate, and the diagnostics read English out of exception
  messages to decide what a host was missing. Each is now a question
  answered by the module that owns the mechanism, so a change to one
  lands in one file. The smoke suite gained an invariants category that
  asserts the arrangement holds - which modules may name a platform,
  that the task folder is spelled once, that every capability a command
  declares can be probed, that the diagnostics describe every mechanism
  a host may dispatch with, and that the release gate smoketests the
  checkout being released - so drift fails the suite instead of
  surviving to a host.
- feat: a running dashboard can be listed and stopped from the CLI.
  (#198) A dashboard outlives the command that launched it, so a port
  stays held by a server the operator no longer knows about. The port
  guard added in 5.3.0 says the port is taken; until now nothing said
  what took it, and recovery meant hunting through the process table by
  hand. Every dashboard now records its port and pid before it serves
  and drops the entry when it exits, which gives `agents-live dashboard
  list` and `agents-live dashboard stop --port P | --all` something to
  act on, and lets the conflict message point at them. The registry
  describes only dashboards this host started: a listener that is a
  relay to another host, or one from an earlier release, answers the
  port probe and is absent from the registry, and the messages say so
  rather than reporting a missing entry. A subcommand's declared root
  kind is now what the pre-dispatch gate reads, so `dashboard list`
  reports on this host from anywhere while `dashboard` still resolves a
  project. Every other subcommand in the spec already declared the same
  kind as its parent, so nothing else changes.

## 5.3.0 - 2026-07-27

- fix: a host-mutating command no longer acts on an unnamed project.
  (#192) Root resolution learned to fall back to the sole registered
  repository so the dashboard had something to show, but it answers for
  every command, not only the read-only ones. "Exactly one repository is
  registered" is the state of every host that has run `repos add` once,
  so `start`, `stop`, `delete` and `migrate` run from an unrelated
  directory silently targeted that project, writing cron entries or
  scheduled tasks into it without ever naming it. The fallback is now
  opt-in and reaches only the read-only commands it was added for: the
  dashboard, `status`, `logs` and `timeline`. Everything else fails
  loudly again, as it did before, and a command added later inherits
  that answer by default. A sole registered repository that has since
  been moved or deleted also no longer turns a missing root into a
  failure about an alias the caller never mentioned.

- fix: the smoketest cleans up after an installed tool.
  (#193) It found the agent runs it had started by looking for
  `run.py` on the command line, which only the flat checkout
  dispatches; an installed package runs the pinned CLI shim with a
  `run` subcommand and no script path anywhere on the line. Cleanup
  therefore matched nothing for every user of the released package,
  reporting success while leaving the fixture's runs behind. Both
  invocation forms are now recognized.

- fix: the export-clean audit checks every drive letter.
  (#195) The personal-path pattern was pinned to `C:\Users\...`, so a
  checkout on any other drive, which is ordinary on a Windows
  development host, could carry a personal path into a release and
  still pass the gate.

- feat: `upgrade --from PATH` installs a local build. (#179)
  Until now the runtime could only be upgraded from PyPI, so the
  installed-tool leg of the testing boundary could not be exercised
  without publishing first. The command now takes the source to install
  from, a project directory or a built artifact, and runs it through
  the same path as a published upgrade, with the payload refresh,
  plugin convergence, and completion update that follow any upgrade.
  It cannot be combined with `--skills-only`, which installs no
  runtime. `--force` on its own lets uv serve a cached build of the
  same directory, which would install the previous source while
  reporting success; the local path therefore asks for the package
  itself to be rebuilt, scoped so that dependencies stay cached rather
  than turning the install into a full re-download.

- fix: an upgrade no longer fails over a launcher it could not replace.
  (#179) Windows holds a lock on a running executable, and a uv
  trampoline refuses to be renamed as well as written, so the launcher
  cannot be moved out of the way while anything is running it. That
  includes any watcher on the host and the upgrade command itself,
  which reaches the runtime through the very launcher being replaced,
  making this the ordinary outcome rather than a rare one. uv builds
  the environment first and publishes launchers last, so what actually
  happened in these runs was a complete upgrade reported as a failure,
  leaving the install state needing a hand check. The upgrade and
  convergence paths now check whether uv rewrote the environment's
  launcher before it stopped, which places the failure at the final
  step and proves everything before it finished, and treat that case as
  the upgrade it was. The launcher is compared against its own recorded
  timestamp rather than against the clock, because a file's stamp comes
  from the coarse system clock while the clock reading does not, and a
  launcher written in the same tick could otherwise pass for one uv
  never touched. The check is confined to Windows and to that
  evidence, so an install that stopped earlier, or failed anywhere
  else, still fails. A note says the launcher was kept, since it
  carries no version and commands run the new runtime either way,
  while uv's own record of the tool stays on the previous install until
  an upgrade runs with nothing holding the launcher.

- fix: the Windows release gate no longer fails on a healthy host.
  Two budgets in the smoketest path were set below the work they wait
  for. The scheduler preflight asked schtasks to walk the whole machine
  task tree, about 2000 lines, measured between 4 and 26 seconds on one
  host, against a 10 second limit; it now queries the folder this tool
  registers into, the form the rest of the code already used, and falls
  back to the root walk with room to finish only when that folder does
  not exist yet. The smoketest also waited 90 seconds for an agent
  result, but an agent call gets its own timeout on each attempt and is
  retried once, so a run that succeeds only on the retry can take both
  budgets. On a high-latency link that is the ordinary case, and the
  gate failed work the framework went on to finish. Both waits now
  derive from the retry-inclusive worst case rather than restating a
  smaller number.

- fix: the dashboard refuses a port something else is already on. (#174, #175)
  NiceGUI prints its readiness line before uvicorn attempts the bind, so
  a start that could not work announced success and then failed with a
  bare errno. Worse on Windows, where a second listener may bind an
  address another process is serving unless that process asked for
  exclusive use: two servers coexisted, the first one took every
  connection, and the new dashboard sat unreachable while reporting no
  problem. The port is now settled before anything is announced, by
  talking to it as well as binding it, and a conflict is refused through
  the standard error envelope as `port_unavailable`.

- fix: the dashboard finds its project and names what it shows. (#173)
  Started outside a project with a single repository registered but no
  default selected, the dashboard rendered a complete page whose agent
  table was empty, with no message and no error, and setting a default
  made every agent appear. `init` always initializes the host-global
  workspace, so root resolution reached that empty workspace and stopped
  there. Resolution now falls back to the sole registered repository
  before the global workspace, and when several are registered without a
  default it fails naming the commands that select one. The header shows
  the project the view is scoped to beside the host label, the
  `--all-repos` view shows the host too, and a host where nothing
  resolves gets that explanation in place of an empty table.

- fix: the dashboard Failing filter ignores agents from another host. (#176)
  The health flag excluded agents whose state was `inactive`, a value no
  code path produces, so the guard was inert and an old error from a run
  on the owning host marked an agent as failing in this host's view. It
  now excludes `stopped`, the state of an agent with no trigger
  registered here, and keeps flagging `unknown`, where the scheduler
  could not be read.

- fix: the framework smoketest brings its own handlers. (#171)
  It set its agents' post-processor to the project's own
  `write-files.sh`, so the gate assumed a project that happened to have
  that handler and a host with both bash and `jq`. A fresh project or a
  Windows host failed on the fixture rather than on the framework. The
  gate now writes its own ephemeral handlers in Python, each carrying a
  PEP 723 header so `uv` provisions the interpreter and nothing depends
  on what `python` means in a cron or watcher context.

- fix: a run someone asks for is no longer discarded as not due. (#172)
  Whether a run came from the clock was inferred from whether the agent
  had a schedule, so `agents-live run <name>` on a scheduled agent was
  treated as a clock fire and refused by the Windows dueness gate,
  reporting success while doing nothing. A run now says how it was
  invoked: persisted schedule entries pass `--scheduled` and only those
  are checked for dueness. On a crontab host the gate was always open,
  so nothing there changes but the recorded trigger. Existing entries
  predate the flag. Until a Windows task is rewritten it fires without
  `--scheduled` and the dueness check is skipped, so the agent runs on
  every trigger the Task Scheduler delivers; that same check is what
  claims a minute, so a repeated fire is no longer suppressed either.
  Those runs report success and spend tokens, which is why they are
  worth correcting rather than waiting out. Correction is not automatic:
  a task is rewritten when its agent next converges, which needs the
  maintenance loop installed. To correct a host deterministically, run
  `agents-live upgrade`, which converges the persisted entries of every
  registered project. Updating the runtime by itself, with `uv tool
  upgrade agents-live`, rewrites nothing. A crontab line is corrected by
  re-activating the agent.

- fix: the smoketest refuses a project it was not asked to act on.
  It targeted whatever root resolved, so on a host with a configured
  default it created, activated, ran, and deleted agents inside a real
  project and dispatched an agent runtime there, without ever naming
  it. A root reached through the configured default or the host-global
  workspace is now refused; `--repo`, the environment variable, or a
  marker at or above the working directory still work.

- fix: the framework smoketest runs on a Task Scheduler host. (#171)
  It stopped at the first Windows-absent primitive every time, so the
  release gate could only be run from WSL and Windows regressions
  reached releases unchallenged. Four assumptions are gone: `SIGHUP` is
  registered only where it exists, process discovery and teardown go
  through the host-neutral `hostruntime` helpers instead of reading
  `/proc`, the `inotifywait` preflight is skipped on a host that watches
  in process, and the post-processor check compares paths in a
  normalized form rather than asserting a POSIX-shaped string.

- fix: an underscore-named agent can register a Windows task. (#171)
  Ephemeral agents are named `_name` so they match the `Agents/_*`
  ignore patterns, but the task-name rule required an alphanumeric first
  character and refused every one of them. A leading dot or dash is
  still refused: one hides the task, the other reads as an option.

- feat: the smoketest reads the dashboard's agent list over HTTP.
  The dashboard is where several recent defects lived and nothing
  exercised it outside a browser. A new step starts it against the
  project under test and reads the new `/api/agents` endpoint, which
  returns the same row model the table binds to. One assertion now
  covers the dashboard binding a port, resolving the intended project,
  and enumerating its agents.

## 5.2.0 - 2026-07-26

- fix: convergence no longer fails on the executable it is running from.
  (#162)
  Windows holds a mandatory lock on a running image, so `uv tool install
  --force` could not rewrite `agents-live.exe` while the convergence was
  itself started through it, and the install ended with "Failed to
  install entrypoint ... os error 32". Retrying re-entered through the
  same executable and failed the same way, so a plugin declaration could
  not be applied from a Windows host at all. A locked image can still be
  renamed: the entry points uv recorded in its own receipt are moved
  aside for the install and put back if the install writes nothing, which
  is the move `uv self update` makes to replace itself. Only a locked
  file is moved, and nothing is moved on POSIX.

- fix: enumerating agents asks the host once instead of once per agent.
  (#165)
  Reading whether an agent is active asked questions that answer for the
  whole machine: the process table, which costs about two seconds on
  Windows because it is a PowerShell CIM query, and the folder of
  registered tasks, which cost three `schtasks` subprocesses per agent
  whether or not the agent had a task. Those reads were taken once per
  agent, the state word and the per-trigger detail each took their own,
  and the dashboard built its rows three times per render. With thirteen
  agents the dashboard never finished a page: the build blocked the event
  loop long enough for the browser connection to be dropped and retried,
  indefinitely. Host-wide reads are now taken once per enumeration pass,
  the task folder listing decides which task definitions are worth
  reading, and the state word is derived from the reading already taken.
  The registered XML still decides ownership wherever ownership is
  asserted. Measured on a thirteen-agent project, a status sweep went
  from 32s to 2.2s and the dashboard from never finishing to interactive
  in 2.3s.

- feat: administrative operations are logged, not just agent runs. (#164)
  Logging recorded what agents did and nothing about how the host was
  changed, so a plugin install, an ownership transfer, a schedule teardown,
  or a version move left no trace anywhere and `agents-live logs` had
  nothing to show. Every module that mutates host state now writes to a
  host-scoped `admin.log` next to the health-check loop's own log, which
  `logs` and `logs timeline` already union in. Administrative events are
  not agents: they carry `scope: "host"` and the pseudo-agent name `admin`,
  so readers that group by `agent_name` keep working while a query can
  still separate administration from agent activity. Each event records the
  invoking command and whether a terminal was attached, so an operation
  traces back to a cron entry, a CLI invocation, or an agent. Writing is
  best-effort and never fails the operation it records.

- fix: plugin convergence no longer upgrades the tool as a side effect.
  (#163) The uv receipt records `agents-live` as a bare name, so the
  `uv tool install --force` that convergence runs resolved to whatever was
  newest on PyPI. Since registration converges, `repos add` and
  `repos default` could move a host to a new version as a side effect of
  registering a directory, silently and with nothing recorded. Convergence
  now pins the primary requirement to the running version; `upgrade`, which
  resolves a new release on purpose, is the only caller that opts out and
  so remains the way to change versions.

- chore: a release can be cut from a Windows checkout. (#169)
  The release script compared the files git reported as changed, which git
  always names with forward slashes, against paths built with the platform
  separator, so the version bump looked like it had touched an unexpected
  file set and preparation aborted on Windows every time.

## 5.1.0 - 2026-07-26

- feat: `repos add` registers a repository from the CLI. (#159)
  The subcommand and its implementation shipped in every release so far,
  but the command spec listed only `list`, `default`, and `remove`, so the
  front end rejected the name a user reaches for first and answered with
  alternatives that did not obviously include registration. Registration
  was still reachable through `init --repo` and through `repos default`,
  which registers a path it does not recognize.

- fix: registering a repository installs the plugins it declares. (#160)
  `init --repo` has always registered and converged in one step, while
  `repos add` and `repos default` stopped after writing the registry
  entry. A registry-mode repository registered that way had no ownership
  backend, and `status` did not say so: it rendered every agent's owner as
  `-`, which reads as "nobody owns this" rather than "this host cannot
  tell". On a newly set-up host that is the reading that invites claiming
  agents another machine already owns. Registration now converges, and
  `status` reports ownership as unavailable when the declared registry has
  no backend.

## 5.0.1 - 2026-07-26

- fix: the dashboard no longer crashes on an agent owned elsewhere. (#157)
  Building the agent table read a `host` name that only existed inside the
  page builder, so every launch raised `NameError` as soon as one agent was
  owned by another runtime. Ownership became a `hostname/runtime/uuid`
  triple in 5.0.0 and no pre-5.0.0 owner value matches, which makes every
  agent foreign until it is claimed: the dashboard failed for exactly the
  upgrade it is needed to recover from. The Claim and Activate tips are
  the only readers of that name, and both are reached only on the branch
  no test covered. `pyflakes` reports an undefined name in milliseconds,
  so the suite now fails on one anywhere in the package.

- docs: release notes carry one reconciled list instead of two. (#155)
  The body concatenated a curated list built from the changelog with
  GitHub's generated pull-request list, so most changes were stated twice,
  once by issue and once by pull request, and neither list was a superset:
  a pull request that landed without a changelog entry appeared only in
  the generated half. The notes are now built in full from the changelog
  entries joined to the pull requests merged since the previous tag, and
  `--generate-notes` is no longer used. A `BREAKING CHANGE:` paragraph is
  lifted into an `Action required` section ahead of the list rather than
  left a link away, which is the part of a major release a reader most
  needs. Rows are annotated `(PR #N fixes #M)`, because GitHub autolinks
  issues and pull requests identically and a bare number cannot be told
  apart. `--notes <tag>` previews the rebuilt body for a release that is
  already published and applies it with `--yes`.

## 5.0.0 - 2026-07-26

- fix: the last registered repository can be removed. (#144)
  `repos remove` refused to drop a repository while it was the default,
  which is right whenever another entry could inherit the role and a dead
  end when it is the only one: `repos default` had no other candidate to
  accept, so the registry could not be emptied through the CLI at all.
  That is exactly the state a first `init --repo` leaves behind, so
  anyone who tried the tool once and changed their mind had to hand-edit
  the config. Removing the last repository now clears the default and
  leaves an empty registry.
- fix!: two WSL distros on one machine are no longer the same owner. (#148)
  A distro's hostname defaults to the Windows computer name, so ownership
  gave both distros the same value and each would answer to the other's
  agents. An owner is now `hostname/runtime/uuid`, where the runtime is
  `windows` or the distro name. Matching reads only the uuid and display
  reads only the hostname and runtime, so a machine or distro rename
  changes how a row reads and never who owns it, and `status` and the
  dashboard show `hostname/runtime` instead of a 32-character hex string.
  `doctor` scopes its agent-CLI warnings through the same matcher, so it
  still checks only the tools this runtime's own agents need.
  BREAKING CHANGE: an owner value that cannot be reduced to a uuid is
  treated as another runtime's, which is what makes the model durable
  against a truncated write, a bad merge, or a hand edit - but it also
  covers every entry written before this release. Those agents stop
  running and shed their local cron and watcher triggers at the next
  health sweep until they are claimed. Claim each one on the machine that
  should own it with `agents-live start <agent> --transfer-here`. An agent
  with no registry entry at all is unclaimed rather than foreign and keeps
  running, so local-mode repositories are unaffected.
- feat: `start --transfer-here` claims an agent for this runtime. (#148)
  `--transfer-to` needs a full `hostname/runtime/uuid` identity, which is
  only obtainable by copying it out of `agent-owners.json`. That is
  reasonable for assigning an agent to a machine you are not on, and
  unusable for the common case of claiming one where you are standing.
  Both flags change the registry only; activation stays a separate step on
  the owning machine.
- docs: the project now carries an explicit MIT license. (#147)
  The repository had no `LICENSE` file and the package declared no license
  metadata, which left a published tool defaulting to all rights reserved.
  The wheel and sdist now carry the license expression and the license
  file. The README install instructions are also split per platform, so
  Windows and WSL no longer read as footnotes to an apt line.

## 4.0.0 - 2026-07-25

- fix!: the WSL heartbeat no longer runs on VBScript. (#137)
  Its scheduled task launched `wscript.exe` on a packaged script that
  asked Windows to hide a console it had just created - a scripting host
  Windows 11 is removing, and a hiding technique the default terminal
  application can override. The task now runs `wslg.exe`, the windowless
  launcher WSL itself ships, which is given no console to begin with.
  BREAKING CHANGE: the retired script lived inside the tool environment,
  so upgrading the package in place leaves the old task pointing at a file
  that is gone; it then fails every five minutes and stops holding WSL
  open. Python packaging runs no code on install or uninstall, so neither
  version can correct this unaided. Remove the old task with the version
  that registered it, then reinstall: `agents-live uninstall
  --retain-state`, `uv tool install agents-live`, `agents-live init`.
  After an in-place upgrade, `agents-live init` alone re-registers the
  task, and `doctor` names the stale action until it does.
- feat: `init` registers the Windows heartbeat on WSL. (#137)
  Keeping WSL alive is part of initializing host support, not a step to
  remember afterwards: without it, scheduled agents only run while a WSL
  session happens to be open. A host that cannot reach Task Scheduler is
  reported with the command that repairs it, and the rest of init still
  succeeds.
- test: the suite runs on native Windows, and CI keeps it that way. (#119)
  Every push and pull request now runs the tests on Windows as well as
  Linux. Getting there fixed four defects the Windows host exposed: a
  repo-relative path came back spelled with backslashes, which broke the
  cache key it doubles as; the guard that keeps an agent directory inside
  the repository let through `/tmp/agents` and `C:agents`, neither of which
  Windows counts as absolute; a running watcher was not recognised as
  belonging to its own repository when its command line used forward
  slashes; and a health sweep read the host's real crontab, which does not
  exist there. New tests cover the two ways a lifecycle operation ends up
  aimed at the wrong thing - a reused process id, and one repository
  reached under a second name through a junction.
- fix: writing a config file no longer fails on native Windows. (#119)
  Every write that restricts the file's permissions went through a call
  Windows only grew in 3.13, so under Python 3.12 registering a repository,
  or anything else
  that touches the config, raised an `AttributeError` there - and the
  cleanup behind it left the half-written temporary file in place, because
  Windows will not remove a file that is still open.
- fix: a console window no longer flashes on every native Windows spawn. (#139)
  Starting a watcher, a cron loop, or the maintenance loop opened a window
  that closed again a moment later. The spawn asked for no window and for a
  detached process, and Windows ignores the first request whenever the
  second is made, so every detached child came up owning a fresh console
  with a window for the console host to draw. The child now gets a console
  of its own that is never drawn, which its own descendants inherit.
- feat: harden the failure paths under native Windows. (#136)
  A file-change storm can no longer grow without limit: the watcher's event
  queue is bounded, and past the bound it falls back to the same single
  bounded rescan an overflowed kernel buffer already used. One dispatch
  carries a bounded number of file names, and says in the log how many it
  left out. Registering a scheduled task now verifies that the store kept
  the command and the schedule it was given, so an interrupted or partly
  applied update fails where it happened instead of surfacing later as a
  task that gets rewritten by every maintenance pass. An agent's tasks are
  registered before any are removed, so an interruption leaves an extra
  trigger rather than none. `doctor` states the limit that comes with
  running as you: nothing scheduled runs while nobody is signed in.
- feat: complete the lifecycle commands on native Windows. (#126)
  `doctor`, `upgrade`, `migrate`, and `uninstall` now speak to the store the
  host actually keeps schedules in, rather than assuming crontab. Doctor
  checks that this host can schedule and can watch, naming the mechanism it
  uses and offering a fix that works there, and reports scheduled tasks that
  name an agent or a project directory that is gone. The tool's own
  check-and-repair loop installs as a scheduled task, so upgrades no longer
  fail looking for `crontab`, and an upgrade that re-homes the pinned
  executable rewrites the tasks that referenced the old one. Agents no longer
  open a console window when they run: a scheduled task starts them through a
  windowless launcher, and the ownership check still verifies the command
  that finally runs. Linux and WSL behavior is unchanged.
- fix: a command asked for JSON prints only the document. (#126)
  `migrate` printed its human narration ahead of the JSON, so anything
  parsing it - `doctor --repair` among them - saw a stream it could not
  read. The narration says what the plan already carries; run the command
  without `--json` to see it.
- feat: watch a directory on native Windows. (#126)
  A watcher agent now dispatches on file changes there, using the Windows
  directory-change notification API in place of `inotifywait`. Creations,
  edits, renames, and deletions all reach the same debounce, cascade guard,
  and fire-rate breaker the Linux watcher uses, and a batch of changes still
  becomes one run. If the system drops changes under load, the watcher lists
  the watched directories once, within a fixed limit, rather than losing
  them. Keeping the watcher alive across a logon is a scheduled task
  alongside the agent's own, and preflight now asks the host whether it can
  watch rather than looking for a Linux tool. Linux and WSL behavior is
  unchanged.
- feat: accept every schedule on native Windows. (#126)
  Schedules that do not map exactly onto a Task Scheduler trigger now
  register as a repetition that covers every minute they can name, and each
  fire is checked against the expression before it becomes a run, so an
  agent runs when its schedule says and no more often. Calendar schedules
  register as daily, weekly, or monthly triggers. `@reboot` registers as a
  logon trigger in a task of its own, since a startup trigger needs
  elevation. Linux and WSL behavior is unchanged.
- feat: schedule an agent with Task Scheduler on native Windows. (#126)
  Activation registers one task per agent, named for the agent and its
  repository so two checkouts never collide, and verifies the task it wrote
  before replacing or removing it. Schedules that translate exactly are
  registered and the rest are refused with a clear message until dueness
  checking lands. One module now chooses between crontab and Task Scheduler,
  so activation, status, stop, and the smoke test no longer name a
  mechanism. Linux and WSL behavior is unchanged.
- feat: give a runtime its own ownership identity. (#126)
  Ownership decisions now match against a runtime identity rather than the
  hostname, which stays as a display label, for hosts where the machine
  name cannot provide one. Linux and WSL keep the hostname
  as that identity and are unchanged; a native Windows runtime generates
  `windows:<uuid>` once into the user state home, which on Windows is now
  the local application-data directory rather than the XDG path.
- feat: run an agent in the foreground on native Windows. (#126)
  Agent invocations get the host environment a Windows process needs, the
  executable is pinned before launch rather than resolved by name, the
  terminal path is skipped where the CLI does not need one, handlers that
  need a shell are refused where there is none, and console output no longer
  fails on a legacy code page. Linux and WSL behavior is unchanged.
- refactor: move process control onto the host-runtime seam. (#126)
  Locking, detached spawning, liveness, and termination now live behind that
  seam. Locks are file locks on every platform, and stopping a process now
  stops the tree it started rather than a POSIX process group alone. Linux
  and WSL behavior is unchanged.
- refactor: extract the host-runtime seam. (#120)
  Triggers are described by a spec and rendered into crontab lines in one
  place, watcher policy decides batches without a live event source, and
  runtime identity is answered once. Linux and WSL behavior is unchanged; the
  package also imports on hosts without `fcntl`.
- fix: keep console output ASCII-only. (#121)
  The pre-release audit summary, qlog traceback header, timeline separator,
  and smoketest step labels no longer require a UTF-8 capable console.
- feat: install and maintain user shell completions automatically. (#117)
  Init and runtime upgrades write XDG-aware Bash and Zsh scripts; explicit
  update, current-session sourcing, shell prerequisites, and uninstall cleanup
  remain available through the completion command and CLI reference.

## 3.0.0 - 2026-07-22

- fix: render nested command help from the selected subcommand. (#112)
  `logs timeline --help` now lists only timeline arguments, documents its
  ISO-8601 time filter, and rejects unrelated parent log-query options.
- feat!: simplify startup around explicit agent file paths. (#114)
  Bare `init` bootstraps host support, `init --repo` enrolls an optional default
  workspace, and direct `run` or `start` paths need no registration. Maintenance
  and trigger migration are automatic; `doctor --repair --dry-run` previews
  concrete repairs instead of exposing public `health-check` or `migrate`
  commands, and `repos add` is retired in favor of `init --repo`.

## 2.2.0 - 2026-07-21

- fix: migrate legacy runtime state during ordinary upgrades. (#90)
  Each refreshed project moves in-tree logs and watch hashes into the XDG state
  home with retry-safe collision handling before its skill payload is updated.
- fix: tolerate unavailable plugin wheels until installation is required. (#91)
  Healthy installed plugins no longer block activation after an artifact is
  removed, and repository registration survives plugin diagnostics while
  preserving metadata, identity, and checksum checks at installation time.
- feat: improve dashboard coordination, diagnostics, and agent reporting. (#104)
  Dashboard actions run through a visible FIFO queue; structured error summaries,
  model details, filters, cost totals, and bounded table and log scrolling keep
  operational status usable as the agent list grows.

## 2.1.3 - 2026-07-20

- fix: isolate framework smoketest watcher validation to the current run. (#106)
  Watcher checks reject stale or incomplete log output, ignore generated index
  noise, and reset persisted content hashes so consecutive runs still dispatch.
- docs: clarify post-publish verification and artifact inspection.
  Release checks distinguish PyPI JSON publication from Simple API propagation,
  avoid interactive workflow watchers in automation, and identify the generic
  `Agents/` fixtures intentionally included in the source distribution.

## 2.1.2 - 2026-07-20

- fix: preserve UTC instants across qlog display and filtering. (#99, #100)
  Canonical writers remain RFC 3339 UTC with `Z`; qlog normalizes aware and
  legacy naive timestamps to UTC, keeps `--since` and `--until` independently
  optional, and rejects invalid bounds without an internal traceback.

## 2.1.1 - 2026-07-19

- fix: complete universal CLI help and shell-completion coverage. (#95)
  Every command now lists and completes `--json`, `-h`, `--help`, and `help`;
  top-level and help-target completion follows the full finite public grammar,
  enforced by behavioral Bash and generated Zsh conformance tests.
- fix: reject incomplete first-line summaries before release preparation. (#63)
  Release preview and publication require each changelog bullet's first line
  to end as a standalone sentence.

## 2.1.0 - 2026-07-19

- fix: apply positional agent filters to combined log views. (#89)
  `logs <name> --all` and `logs timeline <name> --all` no longer silently
  ignore the positional name when reading the log union.
- fix: reject non-jsonl explicit formats in JSON log mode.
  `--json logs` returns a usage error instead of an empty-but-ok records
  envelope when `--format` is not jsonl.
- fix: keep `start --all` running when the ownership registry is unavailable.
  Registry failure is per-agent abstention rather than a mid-batch abort, so
  health sweeps degrade instead of erroring.
- fix: prevent dashboard actions from hanging on hidden ownership prompts.
  Dashboard children run with stdin closed, and ownership takeover requires an
  interactive stdout.
- fix: write spawned-agent stderr logs to the user-level state home.
  Logs no longer enter the project tree, so transitional state migration
  converges and synced repositories stay clean.
- fix: append colliding legacy logs during state migration.
  Newline-guarded appends preserve the destination file under live appenders.
- fix: write the health beacon atomically and degrade empty registry sweeps.
  A sweep with no registered repositories reports `degraded` with a warning
  instead of reporting healthy.
- fix: pin release gates to the checkout repository. (#85)
  `AGENTS_LIVE_REPO` prevents gates from falling through to the registry-default
  repository.
- feat: make CLI help available around commands and generate the full public command surface. (#93)
  Completion help includes persistent Bash and Zsh installation commands,
  and upgrades report the installed agents-live version before running.
- docs: repair stale skill documentation references and host setup steps.
  Remove references to the retired scripts tree and `release` verb, fix dead
  cross-links, and add the missing `repos add` step to the host workflow.

## 2.0.2 - 2026-07-19

- fix: stop crashing watchers on their first file-change dispatch.
  The dispatch logger rendered its run-capture paths repo-relative, but
  captures moved to the user-level state home in 2.0.0, so the watcher
  process died with a ValueError on its first dispatch and dropped
  events until the hourly health-check pass restarted it. Capture paths
  are now logged absolute.
- docs: retire stale references to the pre-package flow. (#75, #76, #77, #78)
  overview.md points at GitHub issues and the logs commands instead of
  retired files; the commands.md release section documents the
  definitive-repo gates and guarded workflow; the WSL runbook's timeline
  example uses --last; the Windows heartbeat guide warns that a bare
  tool install drops declared plugin wheels and names the convergence
  paths.

## 2.0.1 - 2026-07-19

- fix: keep the health-check sweep's stdout contract pure JSON when in-process work prints.
  The first pass on a host that prunes retired agent entries no longer
  fails with "sweep emitted non-JSON output"; pruning notices are
  forwarded to stderr and the loop's log instead.

## 2.0.0 - 2026-07-19

- fix: organize GitHub release notes into curated, generated, and reference sections.
  New publications and retries show `Curated Summary` first, GitHub's pull
  request list next, and changelog plus version-range links last.
- feat!: ship the check-and-repair loop as the built-in `agents-live health-check` command.
  The loop no longer depends on a consumer-project agent: it self-installs
  its `@reboot` + hourly crontab entries, converges declared plugin wheels
  into the tool environment, sweeps every registered repository (crontab
  convergence, orphan and registry pruning, ownership enforcement, dead
  watcher restarts), gates the framework smoketest on a content
  fingerprint, and writes the host health beacon. An unavailable ownership
  backend now degrades the beacon and abstains instead of aborting the
  pass. Doctor gains a "health-check loop installed" check and its repair
  hints target the built-in; the dashboard health panel and button use it
  too. `uninstall` removes the loop's entries; `upgrade` converges them
  but never installs - a host opts in by running the command once.
  BREAKING CHANGE: the per-project health-check agent pattern is retired;
  delete such agents and run `agents-live health-check` once per host.
- feat!: move machine-local runtime state to the user-level XDG state home.
  Logs, run artifacts, beacons, watch hashes, and the smoketest lock now
  live under `$XDG_STATE_HOME/agents-live/` (default
  `~/.local/state/agents-live/`), host-level plus one directory per
  repository, so project trees no longer carry machine state that could
  sync or export, and the tool works with no initialized project.
  `Agents/` keeps only git-tracked content and the git-synced ownership
  registry `Agents/data/agent-owners.json`; `init` no longer creates
  `Agents/logs/`. `agents-live logs --all` unions the repository's logs
  with the host-level logs.
  BREAKING CHANGE: `agents-live migrate` (run by every hourly health-check
  pass) moves legacy in-tree state to the new locations; tooling that read
  `Agents/logs/` or `Agents/data/health.ok` directly must switch to
  `agents-live logs` or the state-home paths.
- chore: require reviewable commits and pre-PR branch history checks.
  Plans stay outside git, unshared branches drop empty or superseded commits,
  and synchronization avoids incidental merges from `origin/main`.

## 1.0.0 - 2026-07-19

- fix: emit typed JSON envelopes for usage errors, structured failures, and log records. (#65)
  Under `--json`, argparse usage errors no longer exit with empty output,
  doctor's structured failure payloads pass through untouched, programming
  errors keep their tracebacks, and `logs` renders one stable envelope for
  zero, one, or many rows. The spec gate also accepts `--flag=value` and
  attached short values such as `-n20`.
- fix: keep agent discovery working when a declared plugin wheel is absent from disk. (#66)
  A fresh clone without gitignored build artifacts no longer breaks `status`,
  `run`, `start`, or cron-fired runs; plugin installation still requires the
  wheel and verifies its integrity.
- fix: suppress the interactive ownership-takeover prompt in JSON mode. (#69)
  A machine caller can no longer hang forever on a prompt hidden by captured
  output; consent is given with `start <name> --yes`.
- fix: accept Vixie cron name fields such as `MON-FRI` and `JAN-DEC` in agent schedules. (#68)
- fix: run framework smoketest status checks through the supported JSON environment contract. (#67)
- fix: list every agent name in generated shell completions instead of only the last. (#70)
- fix: stop requiring a literal versioned docs link in the CLI during release preparation.
  The CLI derives its documentation links from the package version at runtime,
  so the release tool rewrites only real version surfaces.
- fix: enforce major release bumps for conventional breaking markers. (#62)
  Release previews recognize `type!:` and scoped `type(scope)!:` entries, plus
  `BREAKING CHANGE:` footers.
- fix: publish one-line changelog summaries in GitHub release notes. (#63)
  Supporting detail remains in the tagged changelog linked from each release;
  GitHub's generated pull request list and compare link follow the summaries.
- fix: refresh release metadata once during `doctor --all-repos`. (#31)
  Child repository checks no longer repeat the same network request.
- fix: reject rootless dashboard access to repository-scoped paths. (#30)
  The all-repositories dashboard no longer carries CWD-relative sentinel paths
  that could write runtime data outside a resolved project.
- fix: pass smoketest changed paths through the supported JSON-array contract. (#41)
  Dispatch uses run's `--changed-files` argument instead of a nonexistent
  singular flag.
- fix: support explicit ownership takeover with `start <name> --yes`. (#47)
  Interactive targeted starts prompt, while non-interactive starts still
  refuse takeover without consent.
- fix: resolve repository aliases in subprocess-dispatched log commands. (#48)
  `logs` and `logs timeline` work with a registered alias or default repository,
  not only an explicit `--repo`, environment override, or local marker.
- fix: preserve co-installed plugin requirements during runtime upgrades.
  `agents-live upgrade` no longer removes plugin wheels recorded in the uv tool
  receipt.
- feat!: unify machine-readable output under position-independent `--json`. (#42)
  Repository lists, migration plans, upgrades, log timelines, and smoketest
  verdicts use typed JSON envelopes. The duplicate `teardown` and `prereqs`
  verbs are removed; use `stop` and `doctor`.
- feat: let projects declare committed plugin wheels with optional SHA-256 pins. (#34)
  `init`, `start`, and `upgrade` converge declarations into the host-global
  tool environment; `doctor` reports missing or broken providers, and
  `repos add` remains read-only.
- feat: adopt moved-project trigger entries with `migrate --adopt <old-root>`. (#32)
  Adoption rejects live roots, matches agents and roots token-exactly, preserves
  unrelated crontab entries, and supports dry-run planning.
- feat: scan shipped text for locally configured machine names during audits. (#29)
  A gitignored local file supplies literal names without committing personal
  host information.
- feat: attach wheel and source distribution artifacts to GitHub releases.
  The trusted-publishing workflow builds once, uploads both artifacts to the
  release, and publishes those same files to PyPI.
- feat: register an existing repository through `repos default <path>`.
  An unregistered path is added before it becomes the fallback repository.
- feat: drive CLI policy and generated interfaces from one command spec. (#36, #37, #38, #73)
  The declarative grammar controls dispatch, cross-command contracts, help,
  the published EBNF grammar, and the command and flag table. Validation
  constraints, JSON dispatch policy, the dashboard verb map, and the
  completion scripts' agent-name verbs are likewise declared on or derived
  from the spec.
- feat: generate bash and zsh completion scripts with `agents-live completions`. (#39)
  Completion includes agent-name suggestions for lifecycle commands.
- feat: move watcher process and reboot plumbing to a hidden namespace. (#43)
  `agents-live migrate` rewrites persisted legacy watcher lines to the
  canonical `internal` invocation.
- feat: run the release audit and unit suite on every pull request and push. (#40)
  The required release gates now run automatically on `main` and PR branches.
- docs: standardize starter-agent instructions on `.claude/agents/`. (#5)
  Existing `Agents/` definitions remain discoverable, while new definitions use
  the native directory shared by Claude Code, Copilot CLI, and VS Code.
- docs: align shipped Markdown with the repository punctuation rules. (#33)
- chore: gate release preparation and publication on the framework smoketest. (#72)
  `tools/release.py` runs `agents-live smoketest` alongside the unit suite and
  the pre-release audit during both `--prepare` and `--publish`.
- chore: require isolated worktrees and a standard implementation loop.
  Branch work no longer changes the shared primary checkout used by concurrent
  sessions.
- chore: normalize historical GitHub release titles and delete merged branches.
  Release metadata now follows one title convention, and merged PR head branches
  are removed automatically.

## 0.3.1 - 2026-07-18

- fix: register the Windows heartbeat task through the packaged
  `run-hidden.vbs` wrapper (`wscript.exe`), so the five-minute cadence
  no longer flashes a visible console window. `doctor` flags direct
  `wsl.exe` registrations and recommends re-running
  `agents-live heartbeat install`, which replaces the action in place.

## 0.3.0 - 2026-07-18

- fix: refuse to modify the crontab when it cannot be read. A transient
  read failure during activation previously installed a fresh table
  containing only the new entries, silently wiping the user's personal
  cron jobs and every other project's triggers.
- fix: stop managing a global crontab `PATH=` line. Each persisted
  agents-live entry now carries its own inline `PATH`, so user-authored
  and other projects' `PATH=` lines are never deleted or overwritten.
- fix: validate agent `schedule:` frontmatter as strict cron syntax
  (five fields or an `@keyword`), so a crafted schedule can no longer
  smuggle shell commands or extra lines into the installed crontab.
- fix: enforce the documented repository-relative contract for
  `watchPath` and pre/post-processors; paths that resolve outside the
  repository root (including via `..` or symlinks) are rejected, so an
  agent definition cannot watch external data or execute code outside
  the project.
- fix: freeze host-seeded pipeline MCP paths. The agent-facing `put`
  can no longer rebind a seeded `$schema` (or supply a forward-declared
  schema document) and thereby validate its own output against a
  schema of its choosing.
- fix: parse `.vscode/mcp.json` as real JSONC - inline and block
  comments and trailing commas now load correctly - and fail closed
  with a typed error on any malformed or non-object document instead
  of silently running agents without their MCP server definitions.
- fix: scope watcher process matching to the current repository, so
  same-named watchers in different projects are no longer cross-reported
  or cross-killed by `stop`, `status`, or orphan pruning.
- fix: recognize packaged-shim cron lines during agent enumeration, so
  orphan pruning and runtime listings see cron-scheduled agents on
  packaged installs again (previously only flat-layout `run.py` lines
  qualified).
- fix: surface crontab entries pinned to a moved or deleted project
  root in `doctor` (repo-scoped matching can never remove them), treat
  an unreadable crontab as a skipped check rather than a passing one,
  and report a fresh user's missing crontab as an empty table instead
  of a restricted sandbox in `status`.
- fix: keep the legacy Windows heartbeat wrapper doing the actual
  keep-alive work (systemd poke and beacon write) before attempting
  migration, and treat a failed migration as a warning; hosts with
  PowerShell interop disabled no longer stop heart-beating entirely.
- fix: refuse `heartbeat install --distro` for a distro other than the
  current one (the beacon verification reads the current distro's
  filesystem, so cross-distro installs always failed half-applied), and
  skip the doctor heartbeat check instead of failing it in sessions
  without `WSL_DISTRO_NAME` (sshd, cron, systemd).
- fix: make `agents-live uninstall` usable on non-WSL hosts by skipping
  the Windows heartbeat cleanup there instead of failing before the uv
  tool could be removed.
- fix: stage skill-payload installs and refreshes so an interrupted
  copy can neither destroy an existing payload nor leave a partial one
  that reports itself current.
- fix: announce an available release once per release instead of after
  every hourly background check, and read `--version` from the same
  version source the update check and doctor use.
- fix: accept `--version` in any position among the global flags, exit
  cleanly on Ctrl-C during `logs` and `dashboard`, and map a
  signal-killed delegated command to the conventional 128+signal exit
  status.
- fix: resolve status LAST OK / LAST ERR columns from the selected
  project's log directory instead of the caller's working directory,
  and from each child repository in `--all-repos` views.
- fix: a registered repository name passed to `--repo` now always
  selects the registry entry, never a same-named directory under the
  caller's current directory; registry mutations are serialized by a
  lock so concurrent `repos` commands cannot drop each other's writes;
  a child repository that fails to launch becomes that repository's
  error row instead of aborting the whole `--all-repos` aggregate.
- fix: run `--all-repos` child collection concurrently, refresh the
  read-only all-repos dashboard periodically instead of freezing at
  process start, and route its child processes through the installed
  CLI shim where the package is not importable.
- fix: harden `upgrade` for minimal-PATH contexts (uv and the freshly
  installed shim are found via the same search paths cron uses) and
  report an invalid `AGENTS_LIVE_REPO` as what it is instead of a
  registry error.
- fix: print the "using default repo" notice for `run`, which executes
  an agent and previously targeted the configured default silently.
- fix: make release readiness explicit by integrating changelog maintenance,
  enforcing the minimum semantic version bump implied by release notes, using
  portable artifact inspection, and verifying the exact published PyPI version.
- feat: drop the user-facing repository alias; `repos add <path>` registers a
  repository under its directory name, and `repos default` / `repos remove`
  accept either the path or that name.
- feat: make `agents-live upgrade` reinstall the latest uv-managed runtime
  without requiring project context, then refresh managed skill payloads from
  the newly installed CLI across the current and registered repositories;
  explicit `--repo`, `--runtime-only`, and `--skills-only` options constrain
  the workflow.
- chore: run the pre-release audit inside the PyPI publish workflow so a
  manually dispatched tag can never publish an unaudited artifact, and
  teach the audit to catch tilde-form personal paths (the shipped docs
  now use a generic `<target-project>` placeholder).

## 0.2.0 - 2026-07-18

- feat: add an XDG user repository registry with aliases, a safe last-resort
  default, documented selection precedence, and absolute-path persistence.
- feat: add isolated, partial-failure-tolerant `status --all-repos` and
  `doctor --all-repos` views plus a read-only dashboard repository selector.
- fix: reject absolute or escaping `agent_directories`, including symlink
  escapes, so within-repository discovery cannot become cross-repository access.
- fix: scope schedule, watcher, migration, and health-check crontab matching
  to the current repository, so projects sharing a user crontab cannot
  cross-report, remove, rewrite, or reject one another's entries.
- fix: honor `--json` before or after `doctor`; both forms now emit the same
  machine-readable result.
- fix: bare `agents-live logs timeline` now shows the last 50 events across
  all agents, and malformed or pre-v5 rows are skipped with a warning rather
  than aborting valid neighboring events.
- fix: `doctor` outside an initialized project now runs the host readiness
  checks instead of refusing to run; project-level checks are reported as
  skipped until `agents-live init` creates the project config.
- feat: promote the WSL Windows heartbeat to distro-level host
  infrastructure. `agents-live heartbeat install --distro <name>` registers
  one Task Scheduler task per distro that invokes the stable uv CLI shim
  and writes the beacon under the user state directory, with no project or
  checkout binding, so a single heartbeat serves every project in the
  distro. Doctor verifies the distro-scoped task and recommends migration
  for legacy checkout-, site-packages-, or project-pinned registrations,
  and `agents-live heartbeat uninstall` removes the task.
- feat: add best-effort PyPI update notifications for interactive CLI use.
  Ordinary commands refresh a shared cache in the background when it is one
  hour old and display each available stable release once; `doctor` always
  performs a fresh check and reports its status. Network, cache, and metadata
  failures never block the requested command, and agents-live never updates
  itself.
- feat: add `agents-live upgrade` as the explicit post-package-upgrade
  workflow for refreshing a project's managed skill payload. Doctor now
  recommends it when package and payload versions differ; `init` keeps its
  existing refresh behavior for compatibility.
- feat: add an `agents-live --version` flag that reports the installed
  package version.

## 0.1.6 - 2026-07-18

- fix: the framework smoketest executed lifecycle modules as script
  files (`sys.executable .../status.py` and friends), which dies in a
  packaged install on their relative imports - the last flat-invocation
  holdout, surfaced by a freshly flipped packaged host's first health
  check failing at "3/13 verify status". All twelve call sites now share a
  layout-aware argv helper: `-m agents_live.<module>` packaged, the
  sibling script file flat. A vestigial flat-era `sys.path` insert
  before the spawn-module step is removed.

## 0.1.5 - 2026-07-18

Packaged dashboard and Windows heartbeat fixes, plus guarded release
automation and a source-to-PyPI testing runbook.

- fix: `dashboard` crashed on launch in a packaged install
  (`ImportError: attempted relative import with no known parent
  package`): it still imported its siblings as flat top-level modules.
  It now branches on layout - packaged, imports go through the
  `agents_live` package; flat, the classic sys.path form. Its action
  buttons had the same latent bug (`uv run <script>` on module files
  whose relative imports need the package); packaged they now re-enter
  through the CLI shim with an explicit `--repo`, the same branch
  spawn takes.
- fix: `windows-heartbeat.sh` derived the repo root by walking up from
  its own location, which only holds in the flat checkout; from
  site-packages the beacon and log landed silently in the uv tool
  directory while Task Scheduler reported success. The repo root can
  now be passed as the first argument; packaged Task Scheduler
  registrations must pin it (`... -- bash <script> <repo>`).
- fix: doctor's "Windows heartbeat configured" check pinned the
  flat-checkout script paths, so it false-PASSed a doomed flat
  registration after migration and flagged correct packaged ones. It
  now expects the scripts installed beside the package - following the
  layout: flat, site-packages, or editable - and requires the repo to
  be pinned in the task action.
- build: `tools/release.py` now previews, prepares, and publishes a
  semantic release through guarded phases. It synchronizes every
  version surface, runs the audit/tests/build, creates an annotated
  tag, leaves target artifacts available for inspection, pushes the
  commit and tag atomically, and safely retries GitHub release creation.
- docs: the contributor testing runbook separates editable source,
  isolated wheel, and installed PyPI validation. It also documents
  update detection, skill-payload refresh, and recovery from an
  editable user-level tool installation.

## 0.1.4 - 2026-07-18

Pre-flip fixes for packaged installs (#1, #6).

- fix: `init` refreshes an existing skill payload when its VERSION
  differs from the vendored payload's, instead of returning early and
  leaving it stale (which made doctor's "rerun agents-live init after
  upgrading" hint a no-op). A refresh replaces only the payload items
  (SKILL.md, VERSION, docs, templates); anything else in the directory
  is left alone. (#1)
- fix: `spawn.spawn_agent` resolved run.py at the flat-checkout
  `.claude/skills/agents-live/scripts/` path and silently skipped in a
  packaged install. It now branches like the rest of the runtime:
  packaged execution re-enters through the CLI shim with an explicit
  `--repo`; the flat form is unchanged. The module stays stdlib-only at
  import time for standalone sys.path consumers. (#6)

## 0.1.3 - 2026-07-18

Packaged watcher fixes (found by greenfield validation of a
`uv tool install` deployment; the flat-checkout layout was unaffected).

- fix: `start` on a watcher agent in a packaged install spawned the
  watch loop via the flat-checkout `uv run --script activate.py` form,
  which dies instantly on the package's relative imports. The packaged
  form now re-enters through the CLI shim
  (`agents-live --repo <root> start --watch-loop <name>`), mirroring
  the existing `@reboot` respawn invocation.
- fix: watcher dispatch reuses `run_invocation()` instead of a
  hardcoded `uv run --script run.py` argv, so dispatch works in both
  layouts.
- fix: the watcher process matchers behind `status`, `stop`, and
  `doctor` required `activate.py` in the argv, so packaged watch loops
  showed as stopped and could not be stopped. A shared discriminator
  now also matches the CLI shim by exact basename.

## 0.1.2 - 2026-07-18

Documentation corrections; no code changes.

- docs: the release README is sourced from a maintained file next to
  SKILL.md (distilled from the overview: positioning, a live-agent
  frontmatter example, the plan/pipeline/write ladder, footprint, and
  honest limits) instead of a heredoc in the release assembler.
- docs: the README and overview state that the `/agents-live` skill is
  optional support for the CLI -- every flow it drives is an ordinary
  `agents-live` command, and the CLI is fully usable without it.
- docs: overview title simplified to "Agents Live Overview".

## 0.1.1 - 2026-07-18

Documentation corrections; no code changes.

- docs: adapters are described as they ship -- `claude` and `copilot`
  built in, with additional adapters (e.g. `agency` variants) registered
  by installed plugins rather than advertised as included.
- docs: multi-machine ownership is documented as local-only by default;
  registry mode is explicitly marked as requiring a plugin-provided
  ownership backend.
- docs: cron line examples show the installed `agents-live` entry-point
  form that activation actually writes; the source-checkout script form
  is retained as a secondary note.
- docs: diagnostics is generic -- deployment-specific agent inventories
  and examples moved out of the distributed docs.

## 0.1.0 - 2026-07-18

Initial public release.

- doctor: new check "intended watchers are running" - flags watchers with
  an @reboot line but no live process. Previously doctor passed vacuously
  when zero watchers were running (the coverage check only tests
  running-without-line, not line-without-running).
- docs: commands.md check 14 uses `pgrep -x inotifywait`; the old
  `-f "inotifywait.*"` pattern self-matched its invoking shell and
  reported a watcher when none was running.
- doctor: agent-CLI notes now distinguish agents owned by this
  host from unclaimed agents (no registry entry, no frontmatter
  `owner:`) - previously both were reported as "owned by this host".
