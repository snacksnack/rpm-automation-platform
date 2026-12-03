"""The Program Copilot bootstrap — offline, no network (RC1-715).

What is worth pinning here:

- **The queries read what the emission actually ships.** Every metric query
  is scoped to `ml_app:program-copilot`; the spend query divides the
  nanodollar cost metric by 1e9 (the RC1-349 lesson); the fallback monitor
  splits by `outcome`, the one field that separates a model failure from a
  validator rejection — custom tags do not propagate to the `ml_obs.*`
  metrics, so that split must come from LLM Observability event queries.
- **No credential can reach a payload.** The synthetics reference the two
  secure variables by `{{ NAME }}`; the only place a real value travels is
  the variable payload itself, built from the environment at apply time.
- **plan reads, apply creates once.** plan performs no POST/PUT; apply on an
  empty account creates everything; apply on a full account creates nothing.
"""

from __future__ import annotations

import json

import httpx

from kpi import copilot_assets as ca


def test_spend_monitor_scopes_the_ml_app_and_divides_nanodollars():
    payload = ca.spend_monitor_payload()
    assert payload["type"] == "query alert"
    assert "ml_obs.span.llm.total.cost{ml_app:program-copilot}" in payload["query"]
    assert "/ 1000000000" in payload["query"]
    assert payload["options"]["thresholds"] == {
        "critical": ca.SPEND_ALERT_USD,
        "warning": ca.SPEND_WARN_USD,
    }
    assert "service:program-copilot" in payload["tags"]


def test_fallback_monitor_splits_model_failures_from_validator_rejections():
    payload = ca.fallback_monitor_payload()
    assert payload["type"] == "llm-observability alert"
    assert "ml_app:program-copilot" in payload["query"]
    assert "-outcome:narrated" in payload["query"]
    assert '.by("outcome")' in payload["query"]
    # The message must name both failure kinds — they mean different things.
    assert "fallback_ai_error" in payload["message"]
    assert "fallback_validator_rejected" in payload["message"]
    assert "service:program-copilot" in payload["tags"]


def test_edge_test_asserts_the_access_posture_not_just_uptime():
    payload = ca.edge_test_payload()
    # Redirects must not be followed, or the 302 assertion can never match;
    # omitted because the create API rejects the property and no-follow is
    # the default.
    assert "follow_redirects" not in payload["config"]["request"]
    kinds = {(a["type"], a.get("operator")) for a in payload["config"]["assertions"]}
    assert ("statusCode", "is") in kinds
    header_asserts = [
        a for a in payload["config"]["assertions"] if a["type"] == "header"
    ]
    # Anchored regex, not a substring: `contains cloudflareaccess.com` would
    # also match that string anywhere in an attacker-chosen redirect.
    assert [(a["operator"], a["target"]) for a in header_asserts] == [
        ("matches", ca.ACCESS_LOGIN_PATTERN)
    ]
    assert ca.ACCESS_LOGIN_PATTERN.startswith("^https://")
    assert payload["status"] == "live"


def test_health_test_references_secure_variables_never_values():
    payload = ca.health_test_payload(
        dict(zip(ca.SYNTHETIC_VARIABLE_NAMES, ("vid", "vsec"), strict=True)), live=False
    )
    text = json.dumps(payload)
    assert "{{ PROGRAM_COPILOT_ACCESS_CLIENT_ID }}" in text
    assert "{{ PROGRAM_COPILOT_ACCESS_CLIENT_SECRET }}" in text
    assert payload["status"] == "paused"
    names = {v["name"] for v in payload["config"]["configVariables"]}
    assert names == set(ca.SYNTHETIC_VARIABLE_NAMES)
    steps = payload["config"]["steps"]
    assert [s["request"]["url"] for s in steps] == [
        "https://copilot.hihelloreid.com/",
        "https://copilot.hihelloreid.com/api/health",
    ]
    # Both the deployed Worker and the RC1-714 health report carry $.ok.
    health_asserts = steps[1]["assertions"]
    assert any(
        a.get("target", {}).get("jsonPath") == "$.ok"
        for a in health_asserts
        if isinstance(a.get("target"), dict)
    )


def test_slo_is_monitor_backed_and_tagged_for_the_scorecard():
    payload = ca.slo_payload(12345)
    assert payload["type"] == "monitor"
    assert payload["monitor_ids"] == [12345]
    assert "service:program-copilot" in payload["tags"]
    assert payload["thresholds"] == [{"timeframe": "30d", "target": 99.0}]


def test_dashboard_queries_stay_inside_the_ml_app():
    payload = ca.dashboard_payload("abc-slo-id")
    text = json.dumps(payload)
    assert payload["title"] == ca.DASHBOARD_TITLE
    assert '"slo_id": "abc-slo-id"' in json.dumps(payload, indent=1).replace("\n", "")
    # Every metrics query is scoped; none reads the whole fleet.
    queries = []

    def walk(node):
        if isinstance(node, dict):
            if node.get("data_source") == "metrics":
                queries.append(node["query"])
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(payload)
    assert queries, "the dashboard must carry metric queries"
    assert all("ml_app:program-copilot" in q for q in queries)
    # The outcome split rides on event queries, where the tag is searchable.
    assert '"data_source": "llm_observability"' in json.dumps(payload, indent=1)
    assert "fallback_validator_rejected" in text and "fallback_ai_error" in text


class _Recorder(httpx.MockTransport):
    """MockTransport that records every mutating request."""

    def __init__(self, existing: bool):
        self.mutations: list[tuple[str, str]] = []
        self.existing = existing
        super().__init__(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method in ("POST", "PUT"):
            self.mutations.append((request.method, path))
            if path == "/api/v1/synthetics/tests/api":
                return httpx.Response(200, json={"public_id": "new-edge-id"})
            if path == "/api/v1/synthetics/variables":
                return httpx.Response(200, json={"id": "new-var-id"})
            if path == "/api/v1/slo":
                return httpx.Response(200, json={"data": [{"id": "new-slo-id"}]})
            if path == "/api/v1/monitor":
                return httpx.Response(200, json={"id": 999})
            if path == "/api/v1/dashboard":
                return httpx.Response(200, json={"id": "new-dash-id"})
            return httpx.Response(200, json={})
        if path == "/api/v1/synthetics/variables":
            variables = (
                [
                    {"name": name, "id": f"v{i + 1}"}
                    for i, name in enumerate(ca.SYNTHETIC_VARIABLE_NAMES)
                ]
                if self.existing
                else []
            )
            return httpx.Response(200, json={"variables": variables})
        if path == "/api/v1/synthetics/tests":
            tests = (
                [
                    {"name": ca.EDGE_TEST, "public_id": "e1", "status": "live"},
                    {"name": ca.HEALTH_TEST, "public_id": "h1", "status": "paused"},
                ]
                if self.existing
                else []
            )
            return httpx.Response(200, json={"tests": tests})
        if path == "/api/v1/monitor":
            monitors = (
                [
                    {"name": ca.SPEND_MONITOR, "id": 1},
                    {"name": ca.FALLBACK_MONITOR, "id": 2},
                ]
                if self.existing
                else []
            )
            return httpx.Response(200, json=monitors)
        if path == "/api/v1/slo":
            slos = [{"name": ca.SLO_NAME, "id": "s1"}] if self.existing else []
            return httpx.Response(200, json={"data": slos})
        if path == "/api/v1/dashboard":
            dashboards = (
                [{"title": ca.DASHBOARD_TITLE, "id": "d1"}] if self.existing else []
            )
            return httpx.Response(200, json={"dashboards": dashboards})
        if path.startswith("/api/v1/synthetics/tests/"):
            return httpx.Response(200, json={"monitor_id": 777})
        raise AssertionError(f"unexpected GET {path}")


def _patched_client(monkeypatch, transport):
    monkeypatch.setattr(
        ca, "client", lambda: httpx.Client(base_url="https://dd.test", transport=transport)
    )


def test_plan_never_mutates_even_on_an_empty_account(monkeypatch):
    transport = _Recorder(existing=False)
    _patched_client(monkeypatch, transport)
    lines = ca.run("plan", env={})
    assert transport.mutations == []
    assert sum(1 for line in lines if line.startswith("create")) == 8


def test_apply_creates_everything_once_without_credentials(monkeypatch):
    transport = _Recorder(existing=False)
    _patched_client(monkeypatch, transport)
    lines = ca.run("apply", env={})
    posts = [p for m, p in transport.mutations if m == "POST"]
    assert posts == [
        "/api/v1/synthetics/variables",
        "/api/v1/synthetics/variables",
        "/api/v1/synthetics/tests/api",
        "/api/v1/synthetics/tests/api",
        "/api/v1/slo",
        "/api/v1/monitor",
        "/api/v1/monitor",
        "/api/v1/dashboard",
    ]
    assert not any(m == "PUT" for m, _ in transport.mutations)
    assert any("paused until credentials" in line for line in lines)


def test_apply_is_idempotent_when_everything_exists(monkeypatch):
    transport = _Recorder(existing=True)
    _patched_client(monkeypatch, transport)
    lines = ca.run("apply", env={})
    assert transport.mutations == []
    assert all(not line.startswith("create") for line in lines)


def test_apply_with_credentials_updates_variables_and_unpauses(monkeypatch):
    transport = _Recorder(existing=True)
    _patched_client(monkeypatch, transport)
    env = dict(zip(ca.ACCESS_ENV_NAMES, ("real-id", "real-value"), strict=True))
    ca.run("apply", env=env)
    assert ("PUT", "/api/v1/synthetics/variables/v1") in transport.mutations
    assert ("PUT", "/api/v1/synthetics/variables/v2") in transport.mutations
    assert ("PUT", "/api/v1/synthetics/tests/h1/status") in transport.mutations
    # Creds flow only into the variable payloads, never into a test payload.
    assert len(transport.mutations) == 3
