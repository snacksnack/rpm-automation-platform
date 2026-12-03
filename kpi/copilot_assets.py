"""Bootstrap the Program Copilot's Datadog objects (RC1-715).

`kpi.datadog_sync` is a backup and a review surface, deliberately without a
create verb — "create objects once via API, then pull" has so far meant API
calls in session scratchpads that are gone. This module is that create step
kept: the service's dashboard, two monitors, availability SLO, and two
synthetics tests are declared here as payload builders, and

    python -m kpi.copilot_assets plan     # what exists, what would be created
    python -m kpi.copilot_assets apply    # create what is missing, once

`apply` is idempotent by name: an object whose exact name (or dashboard
title) already exists in the account is skipped, never duplicated and never
overwritten — after the first apply, the exported JSON under `datadog/` is
the record of the object and edits go through `datadog_sync push`, same as
everything else hand-built. The one bounded exception is the pair of secure
synthetics variables holding the Cloudflare Access service-token credentials:
when `CF_ACCESS_CLIENT_ID` / `CF_ACCESS_CLIENT_SECRET` are in the
environment, `apply` (re)writes the variables' values and sets the
authenticated health test live, because a secure variable's value cannot be
read back to compare. Without them, the variables are created with an `UNSET`
placeholder, the health test is created `paused`, and `apply` says so —
the edge-up test and everything metric-backed goes live regardless.

Secrets: the service-token values pass from the environment to the Datadog
API in-process. They are never printed, never written to a file, and the test
payloads reference the variables by `{{ NAME }}`, so the exported JSON stays
free of credentials.

Thresholds, SLO semantics, and the outcome vocabulary are documented in
`docs/delivery/program-copilot-datadog.md`; the emission these queries read
is the agent repo's RC1-714 (`ml_app:program-copilot`, outcome one of
`narrated` / `fallback_ai_error` / `fallback_validator_rejected`).
"""

from __future__ import annotations

import argparse
import os
from typing import Any

import httpx

from kpi.datadog_sync import client

HOST = "https://copilot.hihelloreid.com"
SERVICE = "program-copilot"
ML_APP = "program-copilot"

#: Environment names the Access service-token credentials arrive under —
#: the same pair `scripts/seed.py` in the agent repo reads — and the secure
#: synthetics global variables carrying them, in the same order. Parallel
#: tuples indexed by position, never zipped with the values: CodeQL's tuple
#: tracking is imprecise enough to taint a *name* destructured next to a
#: credential and then flag printing the name (RC1-359's lesson, re-learned
#: on PR #131).
ACCESS_ENV_NAMES = ("CF_ACCESS_CLIENT_ID", "CF_ACCESS_CLIENT_SECRET")
SYNTHETIC_VARIABLE_NAMES = (
    "PROGRAM_COPILOT_ACCESS_CLIENT_ID",
    "PROGRAM_COPILOT_ACCESS_CLIENT_SECRET",
)
PLACEHOLDER = "UNSET"

#: The Access login origin the edge test's redirect must point at. Anchored:
#: a `contains cloudflareaccess.com` would also match that string anywhere
#: in an attacker-chosen URL (py/incomplete-url-substring-sanitization).
ACCESS_LOGIN_PATTERN = r"^https://hihelloreid\.cloudflareaccess\.com/"

EDGE_TEST = "Program Copilot edge up — copilot.hihelloreid.com (RC1-715)"
HEALTH_TEST = "Program Copilot health — UI + /api/health through Access (RC1-715)"
SPEND_MONITOR = "Program Copilot LLM spend — daily (RC1-715)"
FALLBACK_MONITOR = "Program Copilot narration fallbacks — by outcome (RC1-715)"
SLO_NAME = "Program Copilot availability"
DASHBOARD_TITLE = "Program Copilot — service"

#: Spend ceiling, dollars per trailing day. The two-turn live sample from
#: RC1-714's verification cost $0.00173 (4,468 in / 188 out at the published
#: Workers AI unit prices), ~$0.00087 a turn; warn at ~290 turns/day, alert
#: at ~1,150 — an order of magnitude past any plausible reviewer traffic.
SPEND_WARN_USD = 0.25
SPEND_ALERT_USD = 1.0

#: Narration fallbacks per outcome per trailing day. One is worth a look
#: (warning above 0); a handful is a real failure or regression (alert).
FALLBACK_WARN = 0
FALLBACK_ALERT = 5

ALERT_HANDLE = "@hire.reid.collins@gmail.com"


# ---------------------------------------------------------------- payloads


def variable_payload(name: str, value: str) -> dict[str, Any]:
    """A secure synthetics global variable. `secure: True` means Datadog
    never returns the value again — which is the point, and why apply
    rewrites rather than compares when the environment carries the real one."""
    return {
        "name": name,
        "description": (
            "Cloudflare Access service-token credential for the Program Copilot "
            "synthetics (RC1-715). Value is set from the environment by "
            "`python -m kpi.copilot_assets apply`, never committed."
        ),
        "tags": ["service:program-copilot", "rc1:715"],
        "value": {"secure": True, "value": value},
    }


def edge_test_payload() -> dict[str, Any]:
    """Anonymous reachability: the edge answers and Access is still in front.

    An unauthenticated GET of the app root must come back 302 to the
    hihelloreid.cloudflareaccess.com login with zero app bytes — exactly what
    RC1-717's live verification saw. A 200 here would mean the Access layer
    is gone, so this test guards the protection as much as the uptime; it
    needs no credentials, so it goes live immediately and backs the
    availability SLO.
    """
    return {
        "name": EDGE_TEST,
        "type": "api",
        "subtype": "http",
        "config": {
            # No follow_redirects: the API rejects the property here, and an
            # API test does not follow redirects by default — which is what
            # the 302 assertion needs.
            "request": {
                "method": "GET",
                "url": f"{HOST}/",
                "timeout": 30,
            },
            "assertions": [
                {"type": "statusCode", "operator": "is", "target": 302},
                {
                    "type": "header",
                    "property": "location",
                    "operator": "matches",
                    "target": ACCESS_LOGIN_PATTERN,
                },
            ],
        },
        "locations": ["aws:us-east-1"],
        "options": {
            "tick_every": 900,
            "min_location_failed": 1,
            "monitor_priority": 4,
            "retry": {"count": 2, "interval": 30000},
        },
        "message": (
            "Program Copilot edge check failed — an anonymous GET of "
            f"{HOST}/ should 302 to the hihelloreid.cloudflareaccess.com "
            "login with zero app bytes (RC1-717's verified posture). A "
            "timeout or 5xx means the edge or DNS is down; a 200 means "
            "Cloudflare Access is no longer protecting the app, which is "
            "worse. Serves as the availability SLO's monitor.\n\n"
            f"{ALERT_HANDLE}"
        ),
        "tags": [
            f"service:{SERVICE}",
            "generated:rc1-715",
            "purpose:availability",
        ],
        "status": "live",
    }


def health_test_payload(
    var_ids: dict[str, str], *, live: bool
) -> dict[str, Any]:
    """Authenticated health: the UI shell and /api/health through Access.

    A multistep API test that presents the Access service token (secure
    global variables, by reference) and asserts the Worker itself answers:
    the root serves the dashboard shell and /api/health reports `ok: true`
    (a shape both the deployed Worker and the RC1-714 health report share).
    Created paused until the credentials exist in the account; application
    protections are untouched — the test authenticates like any other
    non-browser client, through the edge.
    """
    headers = {
        "CF-Access-Client-Id": "{{ " + SYNTHETIC_VARIABLE_NAMES[0] + " }}",
        "CF-Access-Client-Secret": "{{ " + SYNTHETIC_VARIABLE_NAMES[1] + " }}",
    }
    return {
        "name": HEALTH_TEST,
        "type": "api",
        "subtype": "multi",
        "config": {
            "configVariables": [
                {"type": "global", "name": name, "id": var_ids[name]}
                for name in SYNTHETIC_VARIABLE_NAMES
            ],
            "steps": [
                {
                    "name": "UI shell answers through Access",
                    "subtype": "http",
                    "request": {
                        "method": "GET",
                        "url": f"{HOST}/",
                        "timeout": 30,
                        "headers": dict(headers),
                    },
                    "assertions": [
                        {"type": "statusCode", "operator": "is", "target": 200},
                        {
                            "type": "header",
                            "property": "content-type",
                            "operator": "contains",
                            "target": "text/html",
                        },
                    ],
                    "allowFailure": False,
                    "isCritical": True,
                },
                {
                    "name": "/api/health reports ok",
                    "subtype": "http",
                    "request": {
                        "method": "GET",
                        "url": f"{HOST}/api/health",
                        "timeout": 30,
                        "headers": dict(headers),
                    },
                    "assertions": [
                        {"type": "statusCode", "operator": "is", "target": 200},
                        {
                            "type": "body",
                            "operator": "validatesJSONPath",
                            "target": {
                                "jsonPath": "$.ok",
                                "operator": "is",
                                "targetValue": "true",
                            },
                        },
                    ],
                    "allowFailure": False,
                    "isCritical": True,
                },
            ],
        },
        "locations": ["aws:us-east-1"],
        "options": {
            "tick_every": 900,
            "min_location_failed": 1,
            "monitor_priority": 4,
            "retry": {"count": 2, "interval": 30000},
        },
        "message": (
            "Program Copilot authenticated health check failed — the Access "
            "service token no longer gets a non-browser client through the "
            f"edge, or the Worker behind {HOST} is unhealthy (/api/health "
            "`ok` is the Durable Object stats RPC and the UI asset fetch "
            "together, RC1-714).\n\n"
            f"{ALERT_HANDLE}"
        ),
        "tags": [
            f"service:{SERVICE}",
            "generated:rc1-715",
            "purpose:health",
        ],
        "status": "live" if live else "paused",
    }


def slo_payload(edge_monitor_id: int) -> dict[str, Any]:
    """Availability over the edge-up synthetics monitor, 99% / 30 days.

    Semantics: "available" = the production hostname answers and Cloudflare
    Access is intact (the 302-to-login posture). It deliberately does not yet
    include Worker health — the authenticated test starts paused until its
    credentials exist, and a paused monitor would poison the window; when it
    goes live, add its monitor id here (one line in datadog/slos/, push).
    99%/30d is a conservative floor (~7.2h budget) for a free-plan Worker
    with no redundancy claim; ratchet from a full window of data, as the
    estate's other availability SLOs did.
    """
    return {
        "name": SLO_NAME,
        "type": "monitor",
        "monitor_ids": [edge_monitor_id],
        "thresholds": [{"timeframe": "30d", "target": 99.0}],
        "tags": [f"service:{SERVICE}", "rc1:715", "kind:availability"],
        "description": (
            "Share of time the Program Copilot edge answers at "
            "copilot.hihelloreid.com with Cloudflare Access still in front "
            "(the anonymous 302-to-login check, every 15 min from "
            "aws:us-east-1). Worker-level health joins when the "
            "authenticated synthetic goes live (RC1-715). 99%/30d is a "
            "conservative floor to be ratcheted from a full window."
        ),
    }


def spend_monitor_payload() -> dict[str, Any]:
    """Daily LLM spend ceiling for the one ml_app, in dollars.

    The metric is nanodollars (the RC1-349 lesson); the query divides by 1e9
    so thresholds read in dollars. No env filter on purpose: local-dev turns
    (env:dev) bill the same Workers AI account as production, so the
    guardrail counts them.
    """
    return {
        "name": SPEND_MONITOR,
        "type": "query alert",
        "query": (
            f"sum(last_1d):sum:ml_obs.span.llm.total.cost{{ml_app:{ML_APP}}}"
            f".as_count() / 1000000000 > {SPEND_ALERT_USD}"
        ),
        "message": (
            "{{#is_alert}}Program Copilot LLM spend in the trailing 24h is "
            f"over ${SPEND_ALERT_USD} — ~1,150 narrated turns at the "
            "measured $0.00087/turn, an order of magnitude past any "
            "plausible reviewer traffic. Suspect a loop or abuse."
            "{{/is_alert}}\n"
            "{{#is_warning}}Program Copilot LLM spend in the trailing 24h "
            f"is over ${SPEND_WARN_USD} — ~290 turns; worth a glance, not a "
            "page.{{/is_warning}}\n\n"
            "Cost here is the emission's own estimate at the published "
            "Workers AI unit prices (ADR-005 in the agent repo); the AI "
            "Gateway log is the billing ground truth. The metric is "
            "nanodollars; the query divides by 1e9 so the thresholds read "
            "in dollars. env:dev is deliberately included — local dev bills "
            "the same Workers AI account. Triage on the service dashboard: "
            "volume spike (turn count up, cost/turn flat) vs price change "
            "(cost/turn up: prompt growth or a model swap).\n\n"
            f"{ALERT_HANDLE}"
        ),
        "tags": [
            "rc1:715",
            f"service:{SERVICE}",
            "fleet:llm-obs",
            "generated:manual",
        ],
        "priority": 4,
        "options": {
            "thresholds": {
                "critical": SPEND_ALERT_USD,
                "warning": SPEND_WARN_USD,
            },
            "include_tags": False,
            "notify_audit": False,
            "notify_no_data": False,
            "renotify_interval": 0,
        },
    }


def fallback_monitor_payload() -> dict[str, Any]:
    """Narration fallbacks per trailing day, multi-alert by outcome.

    The RC1-714 emission stamps every AI-attempted turn with exactly one
    outcome, so `-outcome:narrated` is the failure population and `by
    outcome` keeps the two failure kinds distinct in the alert itself:
    `fallback_ai_error` means the Workers AI call failed (model or gateway
    availability); `fallback_validator_rejected` means the model answered
    but the explanation validator refused the text (a quality regression —
    and the tokens were still billed, so the spend monitor sees them).
    Deterministic-only turns emit nothing and sit in neither count.
    """
    return {
        "name": FALLBACK_MONITOR,
        "type": "llm-observability alert",
        "query": (
            f'llm-observability("ml_app:{ML_APP} @meta.span.kind:workflow '
            '-outcome:narrated").index("*").rollup("count").by("outcome")'
            f'.last("1d") > {FALLBACK_ALERT}'
        ),
        "message": (
            "{{#is_alert}}More than "
            f"{FALLBACK_ALERT} Program Copilot turns fell back to "
            "deterministic-only answers in the trailing day for outcome "
            "{{outcome.name}}.{{/is_alert}}\n"
            "{{#is_warning}}A Program Copilot turn fell back "
            "(outcome {{outcome.name}}) — one is worth a look at this "
            "traffic level.{{/is_warning}}\n\n"
            "outcome:fallback_ai_error = the Workers AI call failed — "
            "model or AI Gateway availability; check the gateway log.\n"
            "outcome:fallback_validator_rejected = the model answered but "
            "the explanation validator refused the text — a quality "
            "regression, and the tokens were billed (usage rides on the "
            "span, so the spend monitor still sees it).\n\n"
            "Users are not down either way: every turn still answered with "
            "the deterministic facts (ADR-005 / RC1-726 in the agent "
            "repo).\n\n"
            f"{ALERT_HANDLE}"
        ),
        "tags": [
            "rc1:715",
            f"service:{SERVICE}",
            "fleet:llm-obs",
            "generated:manual",
        ],
        "priority": 4,
        "options": {
            "thresholds": {
                "critical": FALLBACK_ALERT,
                "warning": FALLBACK_WARN,
            },
            "groupby_simple_monitor": False,
            "include_tags": False,
            "notify_audit": False,
            "notify_no_data": False,
            "on_missing_data": "default",
            "renotify_interval": 0,
        },
    }


def _metric_ts(title: str, query: str, display: str = "line") -> dict[str, Any]:
    return {
        "definition": {
            "title": title,
            "type": "timeseries",
            "requests": [
                {
                    "response_format": "timeseries",
                    "display_type": display,
                    "formulas": [{"formula": "query1"}],
                    "queries": [
                        {"data_source": "metrics", "name": "query1", "query": query}
                    ],
                }
            ],
        }
    }


def _outcome_event_query(name: str, search: str, group: bool = False) -> dict[str, Any]:
    q: dict[str, Any] = {
        "data_source": "llm_observability",
        "name": name,
        "compute": {"aggregation": "count"},
        "search": {"query": search},
    }
    if group:
        q["group_by"] = [
            {
                "facet": "outcome",
                "limit": 10,
                "sort": {"aggregation": "count", "order": "desc"},
            }
        ]
    return q


def _outcome_count(title: str, outcome: str) -> dict[str, Any]:
    return {
        "definition": {
            "title": title,
            "type": "query_value",
            "autoscale": True,
            "precision": 0,
            "requests": [
                {
                    "response_format": "scalar",
                    "formulas": [{"formula": "query1"}],
                    "queries": [
                        _outcome_event_query(
                            "query1",
                            f"ml_app:{ML_APP} @meta.span.kind:workflow "
                            f"outcome:{outcome}",
                        )
                    ],
                }
            ],
        }
    }


def dashboard_payload(slo_id: str) -> dict[str, Any]:
    """The service pane: availability, traffic and outcomes, spend, latency.

    Every query reads what the RC1-714 emission actually ships — `ml_obs.*`
    metrics for volume/tokens/cost/duration (custom tags such as `outcome`
    do not propagate to those metrics, verified live 2026-12-03), and
    LLM Observability event queries wherever the outcome split matters.
    """
    cost = f"sum:ml_obs.span.llm.total.cost{{ml_app:{ML_APP}}}.as_count()"
    calls = f"sum:ml_obs.span{{ml_app:{ML_APP},span_kind:llm}}.as_count()"
    outcomes_note = (
        "**Outcomes** (one per AI-attempted turn, RC1-714): `narrated` — "
        "model explanation passed validation; `fallback_ai_error` — the "
        "Workers AI call failed, deterministic facts answered alone (model/"
        "gateway availability); `fallback_validator_rejected` — the model "
        "answered but the validator refused the text (quality regression; "
        "tokens still billed, so usage rides on the span). Deterministic-"
        "only turns (refusals, clarifications, no citations) emit nothing. "
        "`env:prod` appears once the deployed Worker gets its DD_API_KEY "
        "secret (owner-gated); `env:dev` is local development, which bills "
        "the same Workers AI account."
    )
    widgets: list[dict[str, Any]] = [
        {
            "definition": {
                "type": "note",
                "content": (
                    "# Program Copilot — service\n\n"
                    "Grounded program-status copilot on Cloudflare Workers "
                    "(Python), deployed at copilot.hihelloreid.com behind "
                    "Okta OIDC + Cloudflare Access. Emission: one LLM Obs "
                    "trace per Workers AI call, metadata-only by allowlist "
                    "(`ml_app:program-copilot`, agent repo RC1-714/ADR-005). "
                    "Assets as code: tpm-automation-platform RC1-715.\n\n"
                    + outcomes_note
                ),
                "background_color": "white",
                "font_size": "14",
                "text_align": "left",
            }
        },
        {
            "definition": {
                "title": "Availability",
                "type": "group",
                "layout_type": "ordered",
                "widgets": [
                    {
                        "definition": {
                            "title": "Availability SLO — 99% / 30d",
                            "type": "slo",
                            "slo_id": slo_id,
                            "view_type": "detail",
                            "time_windows": ["30d"],
                            "show_error_budget": True,
                            "view_mode": "overall",
                        }
                    },
                    {
                        "definition": {
                            "type": "note",
                            "content": (
                                "Backed by the anonymous **edge-up** "
                                "synthetic (302-to-Access-login every 15 "
                                "min — a 200 would mean the protection is "
                                "gone). The **authenticated health** "
                                "synthetic (UI + /api/health via the Access "
                                "service token) joins the SLO once its "
                                "secure variables carry real credentials."
                            ),
                            "background_color": "gray",
                            "font_size": "14",
                            "text_align": "left",
                        }
                    },
                ],
            }
        },
        {
            "definition": {
                "title": "Traffic & outcomes",
                "type": "group",
                "layout_type": "ordered",
                "widgets": [
                    _metric_ts(
                        "Chat turns with an AI call, by env",
                        f"sum:ml_obs.trace{{ml_app:{ML_APP}}} by {{env}}.as_count()",
                        display="bars",
                    ),
                    {
                        "definition": {
                            "title": "Turn outcomes over time",
                            "type": "timeseries",
                            "requests": [
                                {
                                    "response_format": "timeseries",
                                    "display_type": "bars",
                                    "formulas": [{"formula": "query1"}],
                                    "queries": [
                                        _outcome_event_query(
                                            "query1",
                                            f"ml_app:{ML_APP} "
                                            "@meta.span.kind:workflow",
                                            group=True,
                                        )
                                    ],
                                }
                            ],
                        }
                    },
                    _outcome_count("Narrated turns", "narrated"),
                    _outcome_count(
                        "Model failures (fallback_ai_error)", "fallback_ai_error"
                    ),
                    _outcome_count(
                        "Validator fallbacks (fallback_validator_rejected)",
                        "fallback_validator_rejected",
                    ),
                ],
            }
        },
        {
            "definition": {
                "title": "Spend & tokens",
                "type": "group",
                "layout_type": "ordered",
                "widgets": [
                    {
                        "definition": {
                            "title": "Estimated spend ($, window)",
                            "type": "query_value",
                            "autoscale": False,
                            "precision": 4,
                            "requests": [
                                {
                                    "response_format": "scalar",
                                    "formulas": [
                                        {"formula": "query1 / 1000000000"}
                                    ],
                                    "queries": [
                                        {
                                            "data_source": "metrics",
                                            "name": "query1",
                                            "query": cost,
                                            "aggregator": "sum",
                                        }
                                    ],
                                }
                            ],
                        }
                    },
                    {
                        "definition": {
                            "title": "Avg cost per AI call ($)",
                            "type": "query_value",
                            "autoscale": False,
                            "precision": 5,
                            "requests": [
                                {
                                    "response_format": "scalar",
                                    "formulas": [
                                        {
                                            "formula": (
                                                "query1 / 1000000000 / "
                                                "clamp_min(query2, 1)"
                                            )
                                        }
                                    ],
                                    "queries": [
                                        {
                                            "data_source": "metrics",
                                            "name": "query1",
                                            "query": cost,
                                            "aggregator": "sum",
                                        },
                                        {
                                            "data_source": "metrics",
                                            "name": "query2",
                                            "query": calls,
                                            "aggregator": "sum",
                                        },
                                    ],
                                }
                            ],
                        }
                    },
                    _metric_ts(
                        "Estimated spend over time by env (nanodollars)",
                        f"sum:ml_obs.span.llm.total.cost{{ml_app:{ML_APP}}}"
                        " by {env}.as_count()",
                        display="bars",
                    ),
                    _metric_ts(
                        "Input tokens by env",
                        f"sum:ml_obs.span.llm.input.tokens{{ml_app:{ML_APP}}}"
                        " by {env}.as_count()",
                        display="bars",
                    ),
                    _metric_ts(
                        "Output tokens by env",
                        f"sum:ml_obs.span.llm.output.tokens{{ml_app:{ML_APP}}}"
                        " by {env}.as_count()",
                        display="bars",
                    ),
                ],
            }
        },
        {
            "definition": {
                "title": "Latency",
                "type": "group",
                "layout_type": "ordered",
                "widgets": [
                    _metric_ts(
                        "Span duration by kind (s) — avg",
                        f"avg:ml_obs.span.duration{{ml_app:{ML_APP}}}"
                        " by {span_kind}",
                    ),
                    _metric_ts(
                        "Span duration by kind (s) — max",
                        f"max:ml_obs.span.duration{{ml_app:{ML_APP}}}"
                        " by {span_kind}",
                    ),
                ],
            }
        },
    ]
    return {
        "title": DASHBOARD_TITLE,
        "description": (
            "Program Copilot service pane (RC1-715): availability, turn "
            "outcomes, LLM spend and latency over the RC1-714 emission. "
            "Exported to tpm-automation-platform datadog/dashboards/."
        ),
        "layout_type": "ordered",
        "widgets": widgets,
    }


# ------------------------------------------------------------------- apply


def _existing(http: httpx.Client) -> dict[str, Any]:
    """Everything apply needs to know about the account, read once."""
    variables = {
        v["name"]: v["id"]
        for v in http.get("/api/v1/synthetics/variables").json().get("variables", [])
    }
    tests = {
        t["name"]: t
        for t in http.get("/api/v1/synthetics/tests").json().get("tests", [])
    }
    monitors = {
        m["name"]: m["id"]
        for m in http.get(
            "/api/v1/monitor", params={"monitor_tags": "rc1:715", "page_size": 100}
        ).json()
    }
    slos = {
        s["name"]: s["id"]
        for s in http.get(
            "/api/v1/slo", params={"query": SLO_NAME, "limit": 100}
        ).json()["data"]
    }
    dashboards = {
        d["title"]: d["id"]
        for d in http.get("/api/v1/dashboard").json().get("dashboards", [])
    }
    return {
        "variables": variables,
        "tests": tests,
        "monitors": monitors,
        "slos": slos,
        "dashboards": dashboards,
    }


def _post(http: httpx.Client, path: str, payload: dict) -> dict:
    resp = http.post(path, json=payload)
    if resp.is_error:
        raise SystemExit(f"POST {path} failed {resp.status_code}: {resp.text[:400]}")
    return resp.json()


def run(cmd: str, env: dict[str, str] | None = None) -> list[str]:
    """plan: report; apply: create what is missing. Returns report lines."""
    env = os.environ if env is None else env
    # Values indexed by variable name through dict lookups only; the names
    # never share a tuple with a value, so the printed report lines carry
    # provenance-clean names (see ACCESS_ENV_NAMES).
    supplied = {
        SYNTHETIC_VARIABLE_NAMES[i]: env.get(ACCESS_ENV_NAMES[i]) for i in range(2)
    }
    have_creds = all(supplied.values())
    lines: list[str] = []
    apply = cmd == "apply"

    with client() as http:
        state = _existing(http)

        # 1. Secure variables for the Access service token.
        var_ids: dict[str, str] = {}
        for name in SYNTHETIC_VARIABLE_NAMES:
            value = supplied[name]
            if name in state["variables"]:
                var_ids[name] = state["variables"][name]
                if have_creds:
                    lines.append(f"update  variable {name} (value from env)")
                    if apply:
                        http.put(
                            f"/api/v1/synthetics/variables/{var_ids[name]}",
                            json=variable_payload(name, value),
                        ).raise_for_status()
                else:
                    lines.append(f"  keep  variable {name} (no credentials in env)")
            else:
                src = "env" if have_creds else f"placeholder {PLACEHOLDER!r}"
                lines.append(f"create  variable {name} (secure, value from {src})")
                if apply:
                    created = _post(
                        http,
                        "/api/v1/synthetics/variables",
                        variable_payload(name, value or PLACEHOLDER),
                    )
                    var_ids[name] = created["id"]

        # 2. Synthetics.
        if EDGE_TEST in state["tests"]:
            edge_id = state["tests"][EDGE_TEST]["public_id"]
            lines.append(f"  keep  synthetic {EDGE_TEST!r} ({edge_id})")
        else:
            lines.append(f"create  synthetic {EDGE_TEST!r} (live)")
            if apply:
                edge_id = _post(
                    http, "/api/v1/synthetics/tests/api", edge_test_payload()
                )["public_id"]

        if HEALTH_TEST in state["tests"]:
            health = state["tests"][HEALTH_TEST]
            lines.append(
                f"  keep  synthetic {HEALTH_TEST!r} ({health['public_id']}, "
                f"{health.get('status')})"
            )
            if have_creds and health.get("status") == "paused":
                lines.append("   set  synthetic status live (credentials now present)")
                if apply:
                    http.put(
                        f"/api/v1/synthetics/tests/{health['public_id']}/status",
                        json={"new_status": "live"},
                    ).raise_for_status()
        else:
            status = "live" if have_creds else "paused until credentials are set"
            lines.append(f"create  synthetic {HEALTH_TEST!r} ({status})")
            if apply:
                _post(
                    http,
                    "/api/v1/synthetics/tests/api",
                    health_test_payload(var_ids, live=have_creds),
                )

        # 3. SLO over the edge test's own monitor.
        if SLO_NAME in state["slos"]:
            slo_id = state["slos"][SLO_NAME]
            lines.append(f"  keep  slo {SLO_NAME!r} ({slo_id})")
        elif apply:
            monitor_id = http.get(f"/api/v1/synthetics/tests/{edge_id}").json()[
                "monitor_id"
            ]
            slo_id = _post(http, "/api/v1/slo", slo_payload(monitor_id))["data"][0][
                "id"
            ]
            lines.append(f"create  slo {SLO_NAME!r} ({slo_id})")
        else:
            slo_id = "<created with apply>"
            lines.append(f"create  slo {SLO_NAME!r} (on the edge test's monitor)")

        # 4. Monitors.
        for payload in (spend_monitor_payload(), fallback_monitor_payload()):
            if payload["name"] in state["monitors"]:
                lines.append(
                    f"  keep  monitor {payload['name']!r} "
                    f"({state['monitors'][payload['name']]})"
                )
            else:
                lines.append(f"create  monitor {payload['name']!r}")
                if apply:
                    created = _post(http, "/api/v1/monitor", payload)
                    lines.append(f"        -> id {created['id']}")

        # 5. Dashboard, last: its SLO widget needs the SLO id.
        if DASHBOARD_TITLE in state["dashboards"]:
            lines.append(
                f"  keep  dashboard {DASHBOARD_TITLE!r} "
                f"({state['dashboards'][DASHBOARD_TITLE]})"
            )
        else:
            lines.append(f"create  dashboard {DASHBOARD_TITLE!r}")
            if apply:
                created = _post(http, "/api/v1/dashboard", dashboard_payload(slo_id))
                lines.append(f"        -> id {created['id']}")

    if apply:
        lines.append(
            "next: add the new ids to datadog/manifest.json, "
            "`python -m kpi.datadog_sync pull`, commit — the exported JSON "
            "is the record from here on."
        )
        if not have_creds:
            lines.append(
                f"note: {SYNTHETIC_VARIABLE_NAMES[0]}/{SYNTHETIC_VARIABLE_NAMES[1]} "
                "hold placeholders and the health test is paused. Re-run apply "
                f"with {ACCESS_ENV_NAMES[0]} and {ACCESS_ENV_NAMES[1]} exported "
                "to set them and go live."
            )
    return lines


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m kpi.copilot_assets",
        description=(
            "Bootstrap the Program Copilot Datadog objects (RC1-715): plan "
            "shows what exists and what is missing, apply creates the missing "
            "ones once — idempotent by name, never an overwrite. After apply, "
            "the exported JSON under datadog/ is the record."
        ),
    )
    ap.add_argument("cmd", choices=["plan", "apply"])
    args = ap.parse_args(argv)
    for line in run(args.cmd):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
