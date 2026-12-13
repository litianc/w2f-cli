# Authorized continuous text observation

Use when the user explicitly asks to keep the real v0.4.0 collection/cloud/Feishu chain running for a bounded period. Sending stays enabled throughout the chosen window and pauses when it ends or fails. This is a separate recipe from single-sample M3/M4 `deliver`. If duration is unspecified, propose two hours and allow a reasonable opportunity to change the duration and group scope.

## Prepare

Use the development checkout, Python 3.12, an existing prepared Mac state and the pinned deployed release. Follow live-text for actual group resolution, main overlap, reader readiness, cloud four-service health/version, exact target app/group and selected recipient user/Profile. Maintain the same existing cloud device for the same account. Operator binding configuration does not insert messages, jobs or receipts: those must enter through the real collector, authenticated HTTPS intake and sender. Inspect existing pending text and unsent cloud jobs before resuming; the driver rejects them at startup.

Save a private JSON plan under ignored `.v040-live/` with exactly `anchor_config`, `anchor_state`, `client_state`, `device_id`, `source_account`, `profile`, `expected_receiver`, and `groups`. The three absolute paths refer to this checkout's prepared private runtime; anchor config/state are the existing live.py state. Each selected group specifies confirmed `name`, `talker`, `stream_id`, `binding_id`. Keep JSON mode 0600 and directories mode 0700. The window records its starting outbox sequence. Collection continues from each existing enablement cursor, so the first pass may catch up messages since enablement; pre-enable history is excluded.

## Drive

```sh
.venv-cloud/bin/python .agents/skills/verify-w2f/scripts/soak.py \
  --plan .v040-live/YOUR_PRIVATE_PLAN.json \
  --state "$PWD/.v040-live/soak-YOUR_SHORT_UNIQUE_ID" \
  --seconds 7200
```

The state must not exist and its path must leave room for the Unix SSH socket. To outlive a terminal, redirect stdout/stderr to private files, retain the exact PID and start a new process session. The prepared anchor state's exclusive lock prevents overlapping operators. This is a temporary observation process, not installed Mac login-service acceptance.

Before resuming, the driver verifies the cloud/source/device/target mapping and arms a root-owned transient systemd deadline timer on the prototype server. The timer pauses only the plan's exact bindings after rechecking owner, source and target; do not start without it. Each run owns its SSH master/socket, timer and report, while using existing cloud storage. A verified final pause cancels only that run's timer. If SSH is lost, leave the guard armed and independently confirm its eventual pause.

One process selects the authorized streams, collects through the real reader and runs the real HTTPS uploader. It uses a 60-second idle interval, a 10-second minimum for backlog continuation and bounded upload-failure backoff. Source rollback, capacity, authorization and recovery conflicts stop for review; transient network failure retains pending data. Relevant source fingerprints are fixed; changing that code stops the observation.

The collection subprocess gets 75 seconds per selected group, capped by the remaining window, rather than sharing a single-group 60-second budget across all groups. Slow readers can make a full cycle longer than the idle interval. A collection timeout retains committed pages, rolls back the interrupted page, records `collection_timeouts`, and backs off before retry; reaching the deadline ends and pauses the window. `last_action` distinguishes collection from upload and cloud controls.

For this text-only window, `collect --defer-unsupported` explicitly persists each unsupported reader row in `deferred_source` before advancing local progress. `client deferred` exposes the original identity/payload; these records are not uploaded, media files are not copied and no receipt is invented. They share the capacity limit with pending text. Default `collect` remains strict. Deferred records have no automatic deletion or current cloud replay path: later media/backfill work must reconcile cloud source ordering. Report them as local unsupported records, never successful archive or delivery.

## Observe and stop

The private `status.json` records PID/deadline, client/cloud versions, fingerprints, last action, per-group local text/pending counts, collection/upload errors, independent cloud job counts, CPU time and native RSS units. `deferred` counts unsupported rows first seen during this window; `deferred_total` includes all retained unsupported rows for that stream. An unexpected sender pause stops further collection/upload and retains its reason in the final report; an expiry pause ends the window normally. Verify command/start time and report age before treating the PID as live. Inspect actual process CPU/memory for idle-cost baselines; no performance threshold is approved by these observations.

Early stop creates `stop.requested` in the exact run and/or sends SIGTERM only after matching its process command and state. Signals terminate an in-flight CLI child and reach final pause. Stop only owned resources. When follow-ups were requested, use a thread heartbeat for status/completion reports; it does not replace the collector or deadline guard.

After final pause, the driver selects at most three sent events per source group, retains original local events and persisted cloud parts, performs sender API readback, then fetches exact receipts as the selected user through recipient.py. Match the receiving identity with `expected_receiver`. Evidence proves bounded sample accessibility; it does not claim every receipt was read back. Zero source activity provides no message-delivery proof. Pending, deferred, failed and unknown events remain visible and retained.

Inspect `phase`, `delivery_paused`, `final_check_error`, per-group counts and `recipient_samples`. `completed` means the window ended, not whole-version acceptance. Final pause/readback failures remain unresolved. Preserve data/evidence; check the owned local process/socket is gone and all selected cloud switches are paused. This recipe closes no installed-service or parent acceptance ticket.
