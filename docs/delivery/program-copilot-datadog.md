# Program Copilot — Datadog assets as code (RC1-715)

The Program Copilot (agent repo `cloudflare_tpm_agent`, deployed at
copilot.hihelloreid.com) got its observability surface in this repo on
2026-12-03: a catalog entity, a service dashboard, two monitors, an
availability SLO, and two synthetics tests, all created once by
`python -m kpi.copilot_assets apply` and exported into `datadog/` the same
day. The emission these read is the agent repo's RC1-714: one metadata-only
LLM Observability trace per Workers AI call under `ml_app:program-copilot`,
with `outcome:` one of `narrated`, `fallback_ai_error`,
`fallback_validator_rejected`.

## The objects

| Object | Id | State at merge |
| --- | --- | --- |
| Catalog entity | `program-copilot` | pushed, `catalog_sync diff` clean |
| Dashboard "Program Copilot — service" | `wgr-zwn-pd4` | live, reading data |
| Edge-up synthetic | `s6f-zwf-pku` (monitor 351022177) | live, passing |
| Authenticated health synthetic | `tah-jfy-hf7` (monitor 351022180) | live, passing (activated 2026-12-03) |
| Availability SLO | `ede75d8782175f35bebc2f402301ffed` | live, 100%, over both synthetics |
| LLM spend monitor | 351022183 | live |
| Narration fallback monitor | 351022184 | live |

## The create verb, this once

`datadog_sync` is a backup, not a provisioner, and the estate's earlier
hand-built objects were created by API calls in scratchpads that are gone.
`kpi/copilot_assets.py` keeps the create step this time: `plan` reads the
account and says what is missing, `apply` creates exactly that — idempotent
by name, never an overwrite, verified live (a second apply reported eight
`keep` lines and made zero calls that change anything). After the first
apply the exported JSON under `datadog/` is the record, same as every other
hand-built object; the module is not a second source of truth, it is the
recorded bootstrap.

## Queries read what the emission actually ships

Verified against the account before anything was created (2026-12-03, the
RC1-714 live-verification spans, `env:dev`):

- `ml_obs.trace`, `ml_obs.span.llm.{input,output,total}.tokens`,
  `ml_obs.span.duration` and `ml_obs.span.llm.total.cost` all exist for
  `ml_app:program-copilot`. The cost metric is **nanodollars** and equals
  the emission's own `estimated_cost_usd` (4,468 in / 188 out gave
  1,732,687 nd = the span metric's $0.00173269 at the published Workers AI
  prices), so queries divide by 1e9 — the RC1-349 lesson.
- Custom tags (`outcome`, `error_type`, `request_id`) do **not** propagate
  to the `ml_obs.*` metrics (`by {outcome}` returns `outcome:N/A`). The
  outcome split therefore rides on LLM Observability **event** queries,
  where `outcome:...` is a searchable tag — confirmed via the scalar API
  (`group_by outcome` returned `narrated: 2`).

## Model failures vs validator fallbacks

The fallback monitor (351022184, type `llm-observability alert`) counts
workflow spans with `-outcome:narrated` per trailing day, **multi-alert by
`outcome`**, so the two failure kinds alert separately and the notification
names which fired:

- `fallback_ai_error` — the Workers AI call failed; a model or AI Gateway
  availability problem.
- `fallback_validator_rejected` — the model answered but the explanation
  validator refused the text; a quality regression, and the tokens were
  billed (usage rides on the span, so the spend monitor still counts it).

Users get a deterministic answer either way; neither outcome is an outage.
Thresholds: warning above 0 (one fallback is worth a look at this traffic
level), alert above 5 per outcome per day.

## Spend monitor thresholds

351022183 alerts on
`sum(last_1d):sum:ml_obs.span.llm.total.cost{ml_app:program-copilot}.as_count() / 1e9`:
warn $0.25 / alert $1.00 per trailing day. Derivation: the two-turn live
sample cost $0.00173 (~$0.00087/turn), so warn ≈ 290 turns/day and alert ≈
1,150 — an order of magnitude past plausible reviewer traffic on a demo
app. No `env:` filter on purpose: local-dev turns bill the same Workers AI
account.

## SLO semantics

`Program Copilot availability` (99%/30d, monitor-based on the edge-up
synthetic's monitor, tagged `service:program-copilot` so the scorecard's
Has-an-SLO rule passes on merit): **available = the production hostname
answers and Cloudflare Access is intact.** The test asserts the anonymous
302-to-Access-login posture — a 200 would mean the protection is gone, so
the check guards the auth layer as much as uptime. It initially excluded Worker
health (a paused monitor would poison the window); the owner supplied the
service-token credentials on 2026-12-03, the health test went live and
passed its first triggered run (both steps, all assertions), and monitor
351022180 joined `monitor_ids` the same day — available now also means
the Worker answers `/api/health` with `ok: true` through Access. 99%/30d (~7.2h budget) is a
conservative floor to ratchet from a full window, as the estate's other
availability SLOs did.

## The paused synthetic and its credentials

The authenticated health test (`tah-jfy-hf7`) presents a Cloudflare Access
**service token** via two secure synthetics variables
(`PROGRAM_COPILOT_ACCESS_CLIENT_ID` / `_SECRET`) and asserts the UI shell
answers 200 text/html and `/api/health` reports `$.ok: true` (a shape both
the deployed Worker and the RC1-714 health report share). Application
protections are untouched: the test goes through the edge like any other
non-browser client (the same path `seed.py` uses).

The service-token secret exists only with the owner (Access shows it once;
it is in no file on this machine), so apply created the variables with an
`UNSET` placeholder and the test **paused** — explicitly parked, not
failing. The owner activated it on 2026-12-03 with exactly this command:

```
CF_ACCESS_CLIENT_ID=… CF_ACCESS_CLIENT_SECRET=… \
  uv run python -m kpi.copilot_assets apply
```

which rewrites the two secure variables from the environment (their values
never touch a file or the terminal) and flips the test live; the status
flip was pulled and committed, and monitor 351022180 added to the SLO.

## Verification: mocked vs live

**Mocked (pytest, offline):** `tests/test_kpi_copilot_assets.py` — the
query pins above (ml_app scope, /1e9, `by("outcome")`), credentials only
ever reaching variable payloads (tests reference `{{ NAME }}`), plan
performing zero mutations, apply creating everything once on an empty
account and nothing on a full one, and the creds-present path updating
variables and unpausing.

**Live (2026-12-03):**

- API key/app key validated against org **RGC** (`/api/v1/validate`,
  `/api/v2/current_user`) without printing either.
- Anonymous `curl` of the production host confirmed the 302 posture the
  edge test asserts, before creation.
- A triggered run of `s6f-zwf-pku` passed both assertions (302; location
  contains `cloudflareaccess.com`) in 61 ms.
- The dashboard renders live data: Narrated turns 2 (the RC1-714
  verification spans), both fallback counters honestly empty, token/cost/
  latency widgets populated from `env:dev`. `env:prod` stays empty until
  the owner deploys the RC1-714 Worker and sets its `DD_API_KEY` secret —
  the deployed Worker predates the emission, so **no production spans can
  exist yet**; the production-data evidence here is the synthetic +
  SLO, which do run against production.
- `datadog_sync diff` clean at 67 objects; `catalog_sync diff` clean at 12
  entities; scorecard pushed, program-copilot scored on all ten rules.

## Scorecard: six green, four honest reds

program-copilot passes owner, repo link, lifecycle+tier, dashboard link,
Has an SLO, and Has a monitor on merit. The four reds are real gaps, kept
red on purpose (the ratchet rule): no DORA deploy events (deploys are
owner-run `wrangler deploy`, declared `deploy:manual` +
`gap:no-deploy-events` on the entity), no scanner telemetry (the RC1-359
collector does not enroll the private repo), and no test/coverage events
(the agent repo's CI does not report to Test Optimization). Each needs its
own ticket if the service outlives the assignment.

## CI Visibility toggle

Per-repo and UI-only (the RC1-634 lesson). The Datadog GitHub App covers
`cloudflare_tpm_agent`; the owner flipped the toggle on 2026-12-03 ($0 —
billing is per committer and the account already has its one). Events flow
only for runs after the flip, so a green CI run was re-run to prove the
pipe; confirmed with a pipeline-events search on
`@git.repository.name:snacksnack/cloudflare_tpm_agent` (owner-qualified).
The CI pipeline fingerprint read from that event
(`b_ldUeVafwJX`) now rides on the entity with the repo codeLocation.
