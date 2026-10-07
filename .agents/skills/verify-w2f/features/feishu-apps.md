# Administrator-managed Feishu applications

Use after cloud app credentials, owner checks, permission preflight, app lifecycle or sender credential changes. Requires the parent skill's Python 3.12, Docker and dedicated Chromium cache. No real Feishu/WeChat account is used.

```sh
.venv-cloud/bin/python .agents/skills/verify-w2f/scripts/apps.py
```

This executable helper launches a fresh owned HTTPS/Postgres stack and private Feishu HTTP fixture, health-checks before driving, and cleans in `finally`. On a failure it records a failed verdict, retains redacted service diagnostics, repeats doctor and tears down the owned resources. Interrupted runs use `control.py cleanup RUN`. Inspect `apps.json`, `apps-ui-actions.json`, `apps-ui.aria.txt`, `apps-ui.png`, `app-preflight.json`, `apps-binding-impact.json` and `cleanup.json`; evidence stays after runtime and credentials disappear. A pass requires the application drive and final dashboard to both succeed.

## User behavior and entry points

`/admin/apps` selects a trial user; `/admin/users/{user_id}/apps` lists and registers that user's apps. The detail page updates the same App ID's credential/display name, checks authentication, robot capability and a bounded group-list permission, and shows related bindings, pending/unknown counts, enable/disable/remove controls and an operation-history link. App ID cannot be edited. The forms share JSON API business transitions, same-origin/CSRF protection and administrator authentication. JSON APIs are rooted at `/api/admin/users/{user_id}/apps`, with owner-scoped detail, `credentials`, `check`, `state` and `bindings` routes.

Queries expose only `secret_configured`, never plaintext or ciphertext. Save uses encrypted database storage; ordinary queries, device sessions, logs and audit omit secrets. A separate versioned additive schema preserves the core/enrollment/delivery namespaces. App ID ownership is globally stable, including removed records. Updating/activating uses the current configuration revision; stale actions are rejected. Remove clears the credential and retains metadata, audit, related bindings, archives and delivery jobs.

Preflight obtains a fresh selected-app tenant token, reads `/open-apis/bot/v3/info`, then at most one result from `/open-apis/im/v1/chats?page_size=1` when the app is active. Authentication rejection/unavailability, missing robot capability, tenant installation/activation/license state, missing permissions and an empty successful group list differ. [Feishu's bot-info definition](https://open.feishu.cn/document/client-docs/bot-v3/obtain-bot-info.md) defines `activate_status` as tenant application state; an inactive app still has a robot. Raw remote errors and token/Secret never enter reports. Successful group discovery does not prove target-group sending/readback or user contact authorization; target delivery remains `not_checked`.

Sender credential lookup revalidates managed ownership, state and user authorization before any cache hit. Managed records override legacy secret files, including removed/disabled apps. Existing unregistered file-managed apps retain compatibility. A per-application PostgreSQL lock spans actual sending and receipt persistence; administrator credential/lifecycle transitions wait for in-flight sends before completing. App disable blocks subsequent sends while collection/archive continue; app enable respects the existing binding delivery switch and unknown-receipt pause.

## Proof boundaries

The real browser creates/checks/rotates/disables/enables/removes an app and rejects missing CSRF, pairing actions with independent HTTPS reads. Input attributes/values are redacted before screenshots/HTML/ARIA. API proof checks persistence across database/service recreation, same-request creation, stale revisions, immutable identity, cross-user reads/actions, every documented tenant activation state, authentication unavailability, malformed token/profile/list responses and distinct preflight results, including a remote error containing a synthetic Secret that must not escape.

The actual installed sender container, client and ordered fixture reader upload/deliver text using a managed credential. The same sender process survives disable, local intake while disabled and credential rotation; external auth-request logs prove it uses the new Secret rather than its previous cache. A held response proves disable waits for the receipt. An externally committed dropped response plus bounded clock substitution enters `unknown_expired`; app re-enable/remove must preserve jobs/parts/pause and send nothing further. Related bindings and archives remain queryable. A real backup dump is inspected privately for absence of plaintext credentials; only that verdict is retained.

The private Feishu fixture acknowledges configuration through its own HTTP control endpoint, invoked only inside its owned container. This prevents host/guest file-cache delay from masquerading as product authentication failure. Runtime configuration still stays private and is removed at cleanup. This proves simulated wire behavior, not actual granted permissions of a production app or a real Feishu recipient.
