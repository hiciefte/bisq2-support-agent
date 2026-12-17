# Deployment workflow

`scripts/update.sh` is the release entrypoint. Its selective controller uses the
checked-in plan, host, recovery and journal implementations. The legacy updater
path remains available; it is not an implementation of the controller's durable
continuation contract.

The controller has a local execution and validation path. A prepared plan, an offline test, or
a completed journal does not establish production readiness or authorize a
release. Before production use, complete the disposable Linux rehearsal and
operational review described below. Matrix activation retains a separate scope.

## Prepare and inspect

Use a local repository containing the exact previous and candidate commits.
Supply full 40-character commit IDs, a future UTC deadline, the exact affected
service set (`api`, `web`, or `api,web`), and the configured host-profile name.

```bash
scripts/update.sh plan \
  --repository /path/to/repository \
  --previous "$PREVIOUS_COMMIT" \
  --commit "$CANDIDATE_COMMIT" \
  --services api,web \
  --profile production \
  --deadline "$DEPLOYMENT_DEADLINE_UTC" \
  --operation /path/to/private/operations/release-001

scripts/update.sh status \
  --operation /path/to/private/operations/release-001
```

Planning reads committed local Git objects. It does not fetch, build, connect to
a host, load secrets or modify the source/index/runtime. The requested operation
parent must already exist. Plan creation rejects traversal and symlink paths,
exclusively creates a private operation directory and `plan.json`, and syncs the
record and both directory entries before success. Partial creation is retained
on failure and cannot be overwritten. Inside the source checkout, outputs are
restricted to ignored `.agent-artifacts/` or `failed_updates/` directories.

The planner accepts a conservative subset of selective API/web source changes.
The production web image recipe (`docker/web/Dockerfile`) selects a web rebuild,
including for a runtime-package security update. Other Docker recipes remain
outside this capability.
The four API ingestion modules `download_bisq2_media_wiki.py`,
`process_wiki_dump.py`, `wiki_text.py`, and `wiki_atomic.py` under
`api/app/scripts/` also select an API rebuild. This is an exact source-path
exception. For the switch to published documentation, the planner and host
also accept the precise old and new non-executable Git blobs of the weekly
update wrapper. Other wrapper edits, mode changes, additions, deletions and
index/recovery tools remain refused. Classifying these files does not run ingestion, promote wiki
files, rebuild an index, or authorize a data change. Existing channel-policy,
approval, backup and rollback requirements still apply; the controller does not
support preserving an active Matrix staff pilot during a release.
By default it refuses operational scripts, migrations, runtime data, catalogues,
Compose, unknown paths and mismatched services. The explicit capabilities below
admit only their individually bound exceptions. Dependency
changes can be planned; live compatibility still requires the reviewed release
checks. Unknown changes are not guessed into a deployment capability.

Ordinary plans use `deployment-plan-v2`. The source commit/tree pins and exact phase
sequence include source publication after postchange restore verification.
Existing v1 plans remain readable for status but cannot authorize effects;
prepare and approve a new v2 plan rather than modifying an old journal.

### Releases that update the deployment tooling

For a reviewed release that also changes the controller, add
`--include-deployment-tooling` to the `plan` command. This creates a
`deployment-plan-v3` with the distinct
`selective-api-web-with-tooling-v1` capability. Its `tooling_sha256` map names
every changed file in the fixed `DEPLOYMENT_TOOLING` allowlist in
`scripts/lib/deployment_protocol.py`, with hashes derived from the candidate's
committed Git blobs. Only these deployment entrypoints and libraries are
supported; the option does not admit arbitrary scripts or remove paths from the
source diff. Deleted tooling files and symlinks are refused.

The host independently derives the complete changed tooling set and hashes
before effects and again when verifying source publication. Missing, extra or
wrong pins refuse the release. A v3 plan requires a `deployment-approval-v3`
record with an identical `tooling_sha256` map; an ordinary v2 approval cannot
authorize it. Review the complete tooling diff before granting that capability.
Existing plans and attempted operations must never be upgraded in place.

For the wiki alert correction, tooling-v3 also recognizes the exact reviewed
Git transitions of the two public monitoring files, the rule test and its
validator. The API and Matrix relay must run the new API image. At source
publication the controller verifies the rules and dashboard bytes as read by
their respective services. It restores public read access to these files if
the private release umask produced mode 0600. It validates the Prometheus
configuration, reloads it once, and checks for a newer successful reload.
Grafana reads its provisioned dashboard on its normal polling interval.

### Preserve an already-applied Bisq2 heap repair

The separate `--preserve-bisq2-heap-repair` option creates a
`deployment-plan-v4` with `selective-api-web-preserved-heap-v1`. It carries only
the fixed change from the former 1 GiB JVM heap to the reviewed 2 GiB heap and
exit-on-OOM configuration. The complete Compose, Bisq2 Dockerfile and example
environment blobs are pinned in the plan and matching `deployment-approval-v4`.
Any other edit in those files is refused. The option can be combined with
`--include-deployment-tooling`; its tooling pins remain separately explicit.

Before any effect, the installation must contain exactly the unstaged Compose
repair already equal to the candidate blob, with an otherwise unchanged index
and clean source tree. The existing Bisq2 node must already run the repaired
options, 4 GiB container limit and `always` restart policy. Normal plans continue
to refuse dirty source and all Compose changes. This capability does not apply
the runtime repair, rebuild or recreate Bisq2, modify its volume, or authorize
other operational/configuration changes.

Only after both backup/restore chains and the API/web checks succeed, the
journaled `publish_source` phase adopts that exact Compose blob into the index
and fast-forwards the source. It does not reset, stash or rewrite the existing
Compose file. The effective Compose configuration and all unrelated container
identities remain equal to the captured baseline. Its receipt explicitly proves
heap-source reconciliation. A failure after index adoption remains an attempted
publication requiring read-only reconciliation; it is never a fresh attempt or
permission to stage other files. Preserve the original dirty-patch evidence.

This mode still requires a real API or web source change. Tooling-only releases
are not supported. For a tooling and web dependency release with no API source
change, select only `web`: API tests do not select an API restart, and the plan
contains no API smoke calls. All backup, restore, scheduler preservation,
deadline, recovery and once-only execution rules remain unchanged.

For first use, stage the entire exact candidate as a clean, separate checkout
and bind it in the protected profile. The fixed bootstrap can execute its
hash-checked helpers before that revision is installed. The controller publishes
the source only after postchange restore verification. Do not copy helpers into
the live installation, advance its source manually, filter its diff or repeat
the historical pre-quality-gate transition to bypass commissioning.

### Publish reviewed retention monitoring without recreation

`--include-retention-monitoring` selects `deployment-plan-v5` and
`selective-api-web-with-monitoring-v1`. Its matching approval explicitly pins
all four fixed monitoring files: scheduler heartbeat, Prometheus alert rules,
their rule test fixture, and the offline monitoring validator. It does not admit
other monitoring/configuration paths. Tooling and already-applied heap repair
remain separate pin maps and optional flags.

For the reviewed Python runner compatibility repair only,
`--include-python-runner-pins` additionally binds the complete two workflow
blobs. The planner and host require exactly three `ubuntu-latest` to
`ubuntu-24.04` runner replacements in the named Python jobs, including the fixed
explanatory comment. Every other byte must match the previous commit. Model,
permission, step and other workflow changes remain refused.

Preflight requires the original scheduler to be unpaused, fresh heartbeat
telemetry, exact host-to-container bind sources and bytes, and valid candidate
rules checked by the existing Prometheus `promtool`. It records the heartbeat
inode/ownership/mode and successful Prometheus reload timestamp. Candidate and
loaded rule expressions are compared using that same installed PromQL formatter;
the experimental CLI flag enables formatting only, not server features.

The canonical backups stop and start Prometheus without replacing its container.
After each successful capture, the controller records a separate process/reload
checkpoint joined to that capture intent and canonical receipt. It requires the
same container/configuration/mount identity and the zero restart count produced by
Docker's explicit start, including when the prior automatic restart count was
nonzero. The checkpoint binds the exact raw receipt hash accepted by capture,
not merely an equivalent parsed record. Process startup and successful
configuration load must fall inside the owner's directly sampled capture call
window. The initial baseline remains immutable. Later process checks and publication use the latest verified checkpoint; a later unexpected
process restart or publication-time reload drift is refused. A slow initial
configuration load after the accepted capture return remains unproved and fails
closed, requiring reconciliation; it does not authorize a backup retry or a broader
restart exception. An exclusive intent precedes the capture; a separate exclusive
completion record joins that intent, the accepted receipt hash and wall/monotonic
clock samples immediately around the capture call. Monotonic elapsed time must fit
the measured wall-clock sampling envelope; this adds no timing grace to the allowed
process/reload window. Filesystem mtimes are checked for later tampering, not used
as clock authority, so coarse filesystem timestamps cannot move the window.

Inside the existing journaled `publish_source` phase, with the scheduler paused,
the controller writes the pinned heartbeat bytes in place, fsyncs, verifies the
actual mounted bytes, and adopts only that blob into the index. The subsequent
fast-forward preserves the single-file bind inode. During publication, Prometheus
keeps its latest verified container and process: configuration validation precedes
one HUP, followed by bounded observations requiring a newer successful reload
and the exact loaded rule expressions. A partial write, index adoption or uncertain HUP is an attempted
phase requiring reconciliation, never permission to retry.

After its one ordinary scheduler resume, the controller waits for the existing
cron to publish a fresh heartbeat with valid six-job hold proof. It never invokes
the heartbeat or held jobs directly. A resumed old invocation can produce one
legacy-format sample; that is not acceptance, and observation continues within
the original timeout. Partial or contradictory new hold fields fail. Acceptance
also requires Prometheus to consume that new sample, evaluate the hold recording
rule afterward, and clear the four held-job missing/stale alerts. Stored sample
times come from `timestamp(...)`, not instant-query evaluation times.

Publish/resume receipts carry explicit monitoring proofs. Failure to observe the
normal resumed heartbeat is a failed resume phase even if the scheduler has
already returned to its original running state; preserve the recorded attempt
and reconcile without replay. The six held jobs, scheduler command/crontab,
Prometheus runtime configuration, and unrelated services remain preserved.

### Publish the fixed Staff watchdog source and alert

`--include-staff-pilot-monitoring` selects `deployment-plan-v6` and
`deployment-approval-v6`, kind `selective-api-web-with-staff-monitoring-v1`.
This capability requires an API source change and exactly pins the two Staff
watchdog Python files, `docker/prometheus/alert_rules.yml`, and
`docker/prometheus/tests/staff_pilot_watchdog.test.yml`. The shared alert file
must preserve every prior byte and append only the reviewed
`staff_pilot_watchdog` group. A fixed digest identifies that exact addition;
other appended rules or modified expressions require a separately reviewed
capability change. Existing v1–v5 capabilities do not admit these files.

A separate `preserved_retention_sha256` map binds unchanged heartbeat,
privacy-retention rule test, and monitoring-validator bytes in both revisions.
Changed controller files require `--include-deployment-tooling` and its existing
exact pin map. Combining this capability with retention publication, carried
heap repair or runner substitutions is refused. It adds no generic script or
configuration exception.

The host repeats the source comparison and approval checks before effects.
Publication uses the existing journal, backups/restores, exact image-consumer
approval (including the relay when it shares the API image), smoke and quality
gates. It retains the monitoring baseline, canonical backup process/reload
proofs, one validated Prometheus HUP and ordinary heartbeat observation described
above. Unlike v5 it never writes the unchanged heartbeat: its bytes and original
bind inode remain preserved. The actual loaded rules must include the preserved
privacy rules and the exact Staff expression, critical/monitoring labels and
two-minute duration. Missing loaded coverage fails publication, with no retry.

This publishes source and alert rules only. It neither installs nor arms host
units or the expectation metric, binds a pilot descriptor, enables generation,
or grants conversation reads. Follow the separately reviewed
[Staff watchdog lifecycle](staff-pilot-watchdog.md) for installation acceptance,
absolute cutoff, cap, health and finalization. A source-publication receipt is
not a commissioning or pilot-activation receipt.

## Staff quality tools and inactive spend pass-throughs

For the initial Staff-quality release from the Staff release branch, use
`--include-staff-quality-tools` with `--include-deployment-tooling` when the
controller also changes. This creates plan/approval version 7. It admits exactly:

- `api/app/scripts/replay_staff_context.py`,
  `api/app/scripts/replay_staff_context_continuation.py`, and
  `api/app/scripts/summarize_staff_context.py`, each a regular non-executable
  source file whose complete candidate bytes are pinned; deployment never runs them.
- The four `MATRIX_CONTEXT_TRIAL_{BUDGET_USD,DAILY_BUDGET_USD,INPUT_USD_PER_MILLION,OUTPUT_USD_PER_MILLION}`
  API environment pass-throughs with empty defaults in Compose, and the exact
  corresponding explanatory block and empty assignments in `.env.example`.
- Optionally, the exact PR #277 change to `.github/workflows/ci.yml` that adds
  the Staff rollout success/refusal CI rehearsals. Planner and host verify
  regular file mode and the reviewed SHA256 of both versions.

The plan and approval carry the same exact five-file `staff_quality_sha256` map.
The host revalidates each source blob and the exact before/after configuration
edit. No other operational utility, Compose change, environment default, source
mode or deletion is admitted. This capability cannot combine with the existing
heap, monitoring, Staff-monitoring or runner capabilities. API source is required;
web changes still require an explicit API-plus-web service selection.

This is a source-only rollout. Existing protected `.env` bytes, disabled channels,
monetary settings, identities, data and other services remain preserved. Before
runtime work the host requires each new budget/rate variable to be absent or a
literal empty `NAME=` assignment (an optional trailing comment is accepted).
Nonempty, quoted, exported, duplicate or ambiguous assignments are refused before
an effect. Runtime API variables must also be absent or empty. The four new empty
API entries in the resolved Compose configuration are the only configuration
comparison exception; every other field remains exact. Container replacement may
likewise differ only by the complete four-entry empty API bundle. Before the source fast-forward, the host resolves the candidate Compose file
with the installed project directory, protected environment and preserved override.
A configuration mismatch refuses publication while the installed source still
points to the previous commit. The post-publication check remains a guard against
concurrent drift. Failure keeps the scheduler held. Inspect the durable phase
intent and failed `publish_source.result.json` alongside the configuration.
There is no success receipt for a failed phase. Recovery requires separate
review. Do not retry `publish_source` or resume the scheduler automatically.
Source publication proves `staff_quality_config_preserved=true`; it neither writes
protected settings nor creates a trial descriptor or enables generation.

Data-preservation normalization permits only the API's additive
`staff_context_verdicts TEXT NOT NULL DEFAULT '[]'` column appended to
`escalations`, with every row still exactly `[]`. Existing column names and all
previous Matrix escalation row values remain compared; this is not a digest of
all non-Matrix escalation rows. Reviewed empty additions are allowed, but removal
of a table or column present at the baseline is refused. Newly created verdict,
proposed-answer and spend ledgers must be empty, so actual new work is not hidden
by the migration exception. Version 7 also compares normalized table definitions
and every non-internal index, trigger and view, preserving existing constraints.
Older plans retain their original file hashes, selected history-row hashes and
counts; they do not provide this schema comparison or full database byte equality.

The existing empty answer-event ledger may also gain only the nullable
`reply_to_event_id TEXT` column. Existing rows remain unknown; no historical
reply-to association is inferred. Nonempty ledgers still refuse this source-only
rollout. The three reviewed ledger tables are checked separately for matching
SQL tokens, emptiness and forward-only presence. For other preserved catalog
objects the host compares SQL byte for byte, including quoted identifier spaces
and comment boundaries, after removing only the validated verdict-column addition.

The existing build and switch still use the preserved installed configuration.
A later separately reviewed trial binding may configure the approved total/day
budgets and conservative model-price ceilings. Do not use this capability or a
successful source receipt as that authority.

For a spend-bound Staff pilot the cutoff is application-only. The application
checks the bound end time before reserving spend and before posting a note.
The operator must monitor the spend ledger against both limits ($60 per trial
and $10 per UTC day for the proposed pilot), including unresolved reservations,
and track the fixed UTC end time. At that time verify that new spending and
posts have stopped and carry out the approved shutdown and closeout. The running
application also attempts to disable the Matrix generation policy at expiry.
Verify that change and the separate Matrix sync shutdown explicitly. The
historical count-bound host watchdog does not enforce a monetary pilot's cutoff.

Preserve the separate main/wiki and Staff release lineages and choose the exact
installed baseline before preparing a plan.

The independent release review must be followed by the actual final-head CI,
protected exact-commit/model quality result, disposable Linux rehearsal, physical
consumer approval, both backup/restore gates, once-only smoke and runtime
preservation checks. The v7 fixture scenarios are `staff_quality_success` and
`staff_quality_config_refusal`; their external boundaries remain synthetic.

## Protected profile and explicit approval

`scripts/lib/deployment_protocol.py` is the shared producer/consumer contract.
Its private `deployment-profile-v1` record binds:

- A fixed SSH alias or explicit local rehearsal mode, with an absolute host
  Python reference. There are no user-supplied command strings or hooks.
- Exact installation, staged candidate, operation parent and Compose project;
  the canonical Compose filename, quality remote and loopback HTTP readiness
  endpoint. The candidate tools checkout is separate from the installation.
- A server ciphertext export directory and public encryption-recipient file
  reference; an operator-local private destination, verifier tools checkout and
  identity-file reference. The server does not read the operator's key file.
  The local operation's recovery directories must be beneath that destination.
- The verifier's Docker executable and hash, socket, immutable tooling/API/Qdrant
  image IDs, container UID/GID, and the fixed host/recovery helper hashes. Container
  identity is explicit because the Docker VM's socket ownership can differ from
  the host user; local files and key references must remain operator-owned.
- Bounded phase and readiness timeouts. Profiles do not contain configuration,
  credential or key contents, arbitrary environment overrides, or image tags.

The external `deployment-approval-v2` record (v3 for the explicit tooling
capability above) binds canonical plan/profile
SHA-256 hashes, the exact ordered phase scope, operator, approval time and UTC
deadline. It explicitly allows the standard and live-MCP smoke calls for an API
release, data-compatible availability rollback, and private disabled channels.
Web-only releases have no model-smoke scope. Empty, broad, mismatched or expired
approvals cannot authorize effects. Creating or validating a record does not
supply the human authorization required by the release policy.

The approval also names the physical `image_consumers` for each selected service.
An API release must include `matrix-alert-relay` when it is present because both
consume the API image. The controller checks this scope against the existing
topology before effects; it never adds a consumer to an existing approval. The
API and relay switch together and each must pass readiness. A known failed
switch restores both to their original image together; unrelated services remain
unchanged. A deployment without the relay can explicitly bind only `api`.
Version-1 approvals do not authorize this expanded contract. Prepare a new
version-2 approval, or version 3 for the tooling capability, for a new operation;
never rewrite an attempted journal.

Both the client and host check the current approval window before effects.
Read-only status and reconciliation remain available after expiry. Completion
of an already-started effect can be recorded after the deadline; expiry never
permits a new effect or a replay.

## Apply, continue and reconcile

After the separate exact-release approval and required acceptance evidence:

```bash
scripts/update.sh apply \
  --operation /path/to/private/operations/release-001 \
  --profile /path/to/private/host-profile.json \
  --approval /path/to/private/release-approval.json

scripts/update.sh continue --operation /path/to/private/operations/release-001
scripts/update.sh reconcile --operation /path/to/private/operations/release-001
```

Apply snapshots the exact protected profile and approval. Continue consumes that
binding and runs only a proven unattempted phase following a successful prefix.
Reconcile is read-only: it reads host status and receipts without mutating the
journal or replaying an effect. Status is entirely offline. A missing outcome,
failed effect or conflicting receipt requires investigation; another invocation
is not a retry authorization.

If all phases succeeded but the final transport reply was lost, `continue` can
recover completion only when both local completion records are absent. It reads
the already-saved host reply through the reconciliation transport, validates its
receipt bindings, and publishes local records exclusively. It does not rerun
finalization, runtime probes or effects, and reports the original verification
time. A partial or malformed local record, or a missing saved host reply, still
requires read-only investigation.

A fixed dependency-free bootstrap verifies the host helper hashes before loading
repository code. It transports the same checked-in source for every release;
only protected path and hash metadata varies. The fixed transport opens one
persistent host owner, which holds the existing
production lifecycle lock while the local client receives and restore-verifies
ciphertext. Host operation identity derives from the plan hash, so copying the
same approved plan into another client directory does not create a fresh host
attempt namespace. A global active-operation marker under the canonical recovery
directory also blocks a different plan or legacy lifecycle command after an
interrupted operation. It is retired only after fresh completion verification.
The client journal and host exclusive effect receipts retain
uncertainty across connection loss. The transport accepts fixed operations, not
arbitrary shell commands from profiles.

The supported sequence is:

1. Verify the exact source, quality gate, fresh identities and preserved state;
   build immutable images while current services remain available.
2. For an expected monitoring interruption, see [planned release pauses](scheduler-heartbeat.md#planned-release-pauses).
   Pause the same scheduler only if this operation owns that change. Capture an
   encrypted prechange backup, promptly resume its writers and verify API routing,
   then transfer ciphertext and verify a full isolated restore before switching
   services.
3. Switch only selected API/web services to the recorded image IDs; verify actual
   readiness and proxy routing. Run each authorized API smoke once.
4. Capture, transfer and fully restore-verify the postchange backup. Publish the
   pinned source and restore the scheduler's original pause state, preserving
   its process and held-job configuration.

After each canonical capture resumes its writers, the controller validates the
existing Nginx configuration and reloads it once to refresh upstream addresses.
A writer can receive a different Docker address while keeping its container ID.
The controller requires direct API readiness and the expected API build through
`/api/health` before publishing the backup phase receipt. Route observations may
repeat within the phase's remaining readiness budget while Nginx workers drain;
the capture and reload are never retried. The Nginx container, configuration and
master process remain preserved; workers may change during reload.

The selected-service switch and its one permitted availability restoration also
reload Nginx once after direct service readiness. API `/api/health` and web `/`
observations then wait within the existing readiness and phase deadlines for the
expected build. A stale build, unavailable upstream or malformed API response
can be observed again while workers change; the switch and reload are not
retried. A route that never exposes the expected build fails the phase and keeps
the scheduler held. Preflight and final verification remain strict single route
observations without reload or convergence waits.

API routing is checked again before releasing the scheduler and during final
completion, including web-only releases that retain the original API image and
build. These last checks do not reload Nginx or call a model. A failed route check
cannot produce a successful completion; a failed post-capture check retains the
capture evidence and scheduler hold for reconciliation.

Success receipts bind plan/profile/intent and the fresh baseline hashes. Their
phase-specific payloads carry immutable identities and required preservation,
readiness and recovery proofs. Both producer and consumer use the same strict
validator. Unknown keys, incomplete recovery, another baseline or source,
wrong verifier image, partial service sets and false preservation flags refuse
success. Completion additionally joins the saved fresh host verification and its hash;
phase counts alone cannot claim completion. Raw diagnostics remain private; public-facing errors use closed codes.

## Shared operational invariants

Backup verifies each quiesced writer's immutable Docker identity before and
after its one resume attempt. A zero Compose exit is insufficient: the same
container must be running, unpaused, not restarting, with a positive PID.
Application readiness is a separate check. Identity hashes preserve all Config
and mount content while ignoring object-key and outer mount-list ordering.

Service replacement compares unique environment names and values without relying
on Docker's list order; duplicate or malformed entries refuse the switch. The
existing build-ID allowance is separate. Compose builder metadata may differ only
when the saved build evidence proves it belongs to the exact candidate image.
These replacement rules do not relax existing-container identity hashes.

The exact `com.docker.compose.version` label may change between two present
numeric `major.minor.patch` strings. Compose uses this label for its build/run
tool version, independently of the service's runtime settings
([Compose label definition](https://github.com/docker/compose/blob/v2.40.1/pkg/api/labels.go#L49-L63)).
Changes involving missing or malformed version labels are refused; this exception
does not admit other label changes, environment changes or new runtime configuration. Image,
build provenance and existing-container identity checks remain in force.

Replacement comparisons also tolerate two Docker inspection representations:
present `Dns`, `DnsOptions` and `DnsSearch` values may change between `null` and
`[]`, and `MaskedPaths` may reorder the exact same absolute path strings.
Missing fields, nonempty DNS order/values, changes to mask entries or multiplicity,
and every other HostConfig field remain material. No stored snapshot is rewritten.
Docker selects DNS overrides only for nonempty lists, so both empty forms inherit
the same daemon settings ([Moby sandbox configuration](https://github.com/moby/moby/blob/v28.5.1/daemon/container_operations.go#L64-L77)).
The mask comparison follows the OCI requirement that each listed absolute path
is hidden, retaining the same entries and multiplicity ([OCI masked paths](https://github.com/opencontainers/runtime-spec/blob/v1.2.1/config-linux.md#masked-paths)).
`MaskedPaths: null` and `MaskedPaths: []` are deliberately different: Docker
supplies default masks only for `null` ([Moby container creation](https://github.com/moby/moby/blob/v28.5.1/daemon/create_unix.go#L32-L39)).

Failed captures, partial ciphertext and diagnostics remain available for
reconciliation. They are not successful backups. Cleanup errors propagate; an
uncertain writer resume is not retried by an exit trap. Full Docker configuration
can contain secrets and stays private, outside the archive payload.

On Linux, backup and update share the canonical lifecycle lock. A backup may
borrow an inherited descriptor only after checking its inode and actual
exclusive lock. It never unlocks its parent. The controller and its bound
borrowed backups can inventory an already-paused scheduler; its original pause
is preserved, not claimed or resumed. Ordinary callers and other paused services
retain the refusal. Scheduler pause ownership differs from lock
ownership; neither permits recreation or execution of held jobs.

## Acceptance before production

The complete path requires a disposable Linux rehearsal through the real
entrypoints and receipt consumers. Prove interruption handling before/after
effects, no replay of uncertain smokes/captures/switches, retained backups after
downstream failure, actual restore and cleanup, unchanged unrelated identity
and data, bounded availability recovery and the same scheduler with held jobs.
Measure downtime. Helper tests and synthetic receipts do not prove these live
properties or replace an exact-head independent review.

The exact-commit quality gate, report review, production authorization and
recovery requirements in [the production transition runbook](production-gate-transition.md)
remain required. Deployment does not enable Matrix or establish natural answer
quality. No task-generated adapters or approval materializers are needed to
operate the fixed protocol; historical operation evidence remains preserved.

For a known failed service switch, the controller may restore availability once
using the recorded old immutable image, only while its authority, exact topology
and data-compatibility conditions still hold. The failed rollout, scheduler hold
and active-operation marker remain visible. An uncertain switch or any started
smoke refuses automatic availability restoration. It never restores application
data or rewinds a database as part of this source-only recovery.

The installed Python interpreter, SSH trust configuration and operator-local
controller are trusted deployment tooling. A profile is a protected configuration
record, not executable policy supplied by an application or model response.
