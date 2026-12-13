# Real text verification (M3 / M4)

Use only for explicitly authorized real cloud/Feishu testing. M3 uses a synthetic reader; M4 uses the chosen Mac reader and only messages after enablement. Default CI continues to use disposable `delivery.py`; this recipe sends real messages.

For an explicitly requested continuous observation period, use [Continuous observation](live-observation.md). That recipe keeps selected delivery enabled during the window and pauses at its end; this single-sample recipe still pauses after each deliver call.

## Preconditions

Pin the tested, deployed full commit. Check the server release status and app/sender health/version; separately confirm the configured gateway/app/db/sender service inventory. The release command does not itself enumerate all four services. Confirm the dedicated user/app/group mapping, bot membership and readback permission. Keep configuration, device tokens, server CA and evidence under this checkout's ignored `.v040-live/`, with directory mode 0700 and JSON mode 0600. An operator installs the app secret on the server for that user; the client never receives it. This driver does not extract or install app secrets.

The private config JSON requires `expected_release`, `ssh_host` (user@host), `ssh_port`, `remote_root`, `url` (HTTPS), `user_id` (UUID), `app_id`, `chat_id`, `reader` (absolute executable), `source_account`, and `source_talker`. Use actual confirmed IDs only in that private file. SSH uses existing pinned host trust; HTTPS uses the dedicated server CA copied over SSH, with full certificate verification. Never substitute a main binding/state or change the CLI's default Profile.

## Health check and maintenance

For an existing prepared state, run `live.py --config PRIVATE_CONFIG --state PRIVATE_STATE doctor` before driving or replaying it, and again after an unexpected failure. Doctor checks the pinned release, app/sender versions, strict public HTTPS readiness, the four running services and the configured target; it retains a private `doctor-*.json` without changing collection or delivery switches. A failed doctor blocks driving that state.

During maintenance, existing successful receipts may be exercised with doctor, replay and recipient-user readback without injecting or sending another message. Report this as an existing-receipt regression; it does not provide new real-WeChat collection evidence. Fresh M4 acceptance still needs the newly sent authorized source text below.

## M3

Invoke `.venv-cloud/bin/python .agents/skills/verify-w2f/scripts/live.py` with `--config .v040-live/config.json --state .v040-live/m3` followed by:

1. `prepare --mode synthetic`: establishes the real client, independent device/binding and target; sending remains disabled.
2. `inject --text 'W2F-M3-<unique marker> 中文 😀'`: queues through the synthetic reader and actual client.
3. `deliver`: checks both running roles and public HTTPS, enables only that binding, uploads one to three pending samples, polls for persisted delivery with a 45-second polling budget plus individually bounded operations, reads each Feishu message back, then pauses the binding even on failure. The process/SSH timeout is bounded per operation; no daemon is installed.
4. `replay --evidence <printed private delivery JSON>`: repeats the original event through HTTPS while paused; asserts cloud jobs, parts and attempts unchanged.
5. Run [Lark CLI recipient readback](recipient-readback.md) on that exact successful delivery JSON using the selected receiving user/Profile. Require `recipient_verified`; it replaces manual text-reception confirmation. `api_verified` alone remains sender API proof.

## M4

Before preparation, check whether main already monitors that source. If so, resolve the overlap with the user: keeping main active also forwards the sample through its old target; pausing and resuming delays that copy because the old cursor catches up. Use a separate source group when test text must stay entirely out of main. Preserve existing controls until the user explicitly chooses a change.

Use a distinct `.v040-live/m4` state with the same private config, `prepare --mode wechat`. Preparation records the real reader's current source boundary; historical messages are not imported. Only after this succeeds ask the user to send a new marked text in the chosen WeChat test group.

Run `collect`, then `deliver` and `replay` as above. Run recipient-user Lark CLI readback on each successful delivery JSON. For recovery, request one more new marked WeChat message, run `collect --offline`, inspect nonempty pending data and the recorded upload failure, then run `deliver` to resume. Offline injection denies network only in that upload subprocess; it changes no system network settings and does not stop the server. Record this precise fault boundary.

## Evidence and stopping

`run.json` records immutable configuration, mode, source baseline and identities. `recipient-verify-*.json` separately records exact user-accessible text receipts; doctor alone is not receipt proof. `status.json`, `offline.json`, `replay.json` and each `delivery-*.json` retain actual local events, versions, cloud parts and readbacks. These are private real-data records and must not enter Git/CI artifacts/issues. Publish only redacted counts/status and source-code versions. Failure records are not successful delivery claims.

Every deliver call must finish with `paused: true`. If SSH fails during final pause, preserve evidence and explicitly pause the exact binding before ending the test. The helper retains the client queue, credentials and evidence for safe resumption; it does not delete cloud records or real group messages. No persistent collector is started. M3/M4 text acceptance requires sender API proof, recipient-user readback, successful replay and stopped test delivery. Previous manual confirmations remain historical acceptance evidence; user API accessibility makes no claim about desktop rendering, notifications or read status.
