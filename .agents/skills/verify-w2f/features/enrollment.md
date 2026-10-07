# Administrator onboarding and one-time device enrollment

Use after administrator user/device/code, registration authorization, client enrollment or admin-schema changes. This is the first business UI slice; it does not cover app secrets, group configuration, heartbeat or installed service lifecycle.

## Run

Use the parent skill's Python 3.12, Docker and dedicated Chromium cache:

```sh
.venv-cloud/bin/python .agents/skills/verify-w2f/scripts/enrollment.py
```

The helper launches an owned real stack, requires doctor, uses administrator JSON APIs and the actual browser forms, and invokes the real `client enroll` with a synthetic ordered reader. It cleans its containers, volumes, image, processes and temporary secrets in `finally`; evidence stays. On interruption, use `control.py cleanup RUN` with its printed directory. A failed drive requires a fresh instance after cleanup.

## Observable behavior

Administrator `/admin/users` opens user creation/list/detail pages. Forms create a user and issue a code. `/api/admin/users/...` provides bounded owner-scoped user/device/code/audit reads and authenticated transitions. Code creation stores a digest and returns its plaintext once; repeated creation request returns the existing record without another secret. A code is valid for 24 hours and can be revoked before consumption.

`client enroll` probes the reader without enabling a stream or importing history, persists a device-owned retry proof, consumes a code once and establishes private upload credentials. Repeating enrollment queries the same registered device. Lost responses preserve the proof and queue. Registered devices may have no binding and wait for administrator configuration; an existing account requires explicit handover rather than new enrollment. Device/user disable blocks later authenticated requests and preserves records.

## Evidence

Require `enrollment.json` to report `passed` and cleanup `cleaned`. Inspect `enrollment-ui-actions.json`, the rendered ARIA/HTML and `enrollment-ui.png`, plus actual client/API trace. Input values, including codes and CSRF tokens, are redacted before capturing browser evidence. Credentials, plaintext codes and retry proofs stay only in private runtime and disappear at teardown. No Feishu or WeChat message is sent.

The coordinator records a pass only after onboarding and the final dashboard both complete. `test_enrollment.py` injects a final browser failure into the coordinator and requires a failed verdict with cleanup; this safety unit does not replace real browser evidence.

Pair browser actions with the real API's persisted results; health alone is not onboarding proof. Source fingerprints include the new driver and actual client/cloud modules. Counts, source identity, final state and cleanup are reportable; fixture secrets are not.

The driver checks competing consumption (one winner), identical retries (same device and one audit), revoked and foreign-owner codes, request-ID conflicts, disabled historical account protection, bounded pagination, administrator/device credential separation, invalid platform input and cross-origin rejection. A TLS proxy commits registration and drops its response; the actual client recovers through its persisted credential without another POST or imported messages. Database/service recreation preserves the registration and audit. A separate real intake fixture races upload with administrator disable, requires every subsequent upload to fail and preserves the local pending queue. Browser proof covers creating, enrolling and disabling a user/device, plus missing-CSRF rejection.

The source already contains historical text before preflight; the CLI must leave streams and pending messages empty. A filesystem failure after durable success reproduces the cleanup interruption; a subsequent real CLI call reconciles the registration and removes the remaining proof, even after the external code file is gone. Only the unlink boundary is substituted for this fault.

Upgrade proof uses pinned M1 persistence code (`61f3ad8cfec54a35508ff1830f937e9974a8e208`) and current migration against a second real PostgreSQL database in the owned fixture volume. The client generates a real event; old `provision`/`ingest` methods create the baseline records, without inserting message rows in the harness. Only the database connection destination is redirected. All six existing core tables and the generation are compared before/after; current registration and old reading must work. `enrollment-migration.json` records the pinned source hash and preserved counts. This persistence-seam proof supplements the independent HTTPS/browser proof; it does not claim an old server was deployed. The final dashboard drive also checks current capabilities and the onboarding link.
