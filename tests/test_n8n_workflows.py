"""Structural checks for the n8n exports in n8n/: valid graphs, no secrets, real API routes.

The workflows were also imported into and executed on a pinned n8n container (see n8n/README.md);
these tests keep the exports honest without needing n8n.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from reconciler.reporting import CURRENCY_SYMBOLS, THREE_DECIMAL_CURRENCIES, ZERO_DECIMAL_CURRENCIES
from tests.test_audit_checklist import _template_block

pytest.importorskip("fastapi")

from reconciler.api.main import create_app  # noqa: E402
from reconciler.config import Settings  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
N8N_DIR = ROOT / "n8n"
EXPECTED_FILES = {"reconciliation-alert.json", "fulfillment-ready.json"}
BASE_URL_EXPR = "={{ $('Settings').first().json.reconcilerBaseUrl.replace(/\\/+$/, '') }}"
TRIGGERS = {"n8n-nodes-base.scheduleTrigger"}
PLACEHOLDER_DOMAIN = "example.com"  # RFC 2606, never a real instance
ALLOWED_URL_HOSTS = {"dashboard.stripe.com", "reconciler.example.com"}
SECRET_PATTERNS = [
    r"\b[sr]k_(live|test)_\w+",  # Stripe secret / restricted keys
    r"\bwhsec_\w+",  # Stripe webhook secrets
    r"\bxox[abposr]-[\w-]+",  # Slack tokens
    r"hooks\.slack\.com",  # Slack incoming webhook URLs
    r"Bearer\s+[A-Za-z0-9._~+/=-]{8,}",  # hard-coded bearer tokens
    r"\"(password|apiKey|api_key|accessToken|token|secret)\"\s*:",
    r"\b(localhost|127\.0\.0\.1|0\.0\.0\.0)\b",
    r"\b(10|192\.168|172\.(1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}",
    r"\bn8n\.cloud\b|app\.n8n\.io",
]


def _load(name: str) -> dict[str, Any]:
    return json.loads((N8N_DIR / name).read_text(encoding="utf-8"))


def _nodes(wf: dict[str, Any], type_: str) -> list[dict[str, Any]]:
    return [n for n in wf["nodes"] if n["type"] == f"n8n-nodes-base.{type_}"]


def _node(wf: dict[str, Any], name: str) -> dict[str, Any]:
    return next(n for n in wf["nodes"] if n["name"] == name)


def _reachable(wf: dict[str, Any], start: str, output: int | None = None) -> set[str]:
    """Node names reachable from `start` (optionally from one of its outputs only)."""
    seen: set[str] = set()
    outputs = wf["connections"].get(start, {}).get("main", [])
    stack = [
        link["node"]
        for i, links in enumerate(outputs)
        if output is None or i == output
        for link in links
    ]
    while stack:
        name = stack.pop()
        if name in seen:
            continue
        seen.add(name)
        for links in wf["connections"].get(name, {}).get("main", []):
            stack.extend(link["node"] for link in links)
    return seen


def _types(wf: dict[str, Any], names: set[str]) -> set[str]:
    return {n["type"].removeprefix("n8n-nodes-base.") for n in wf["nodes"] if n["name"] in names}


def _walk(value: Any) -> Iterator[tuple[str, Any]]:
    if isinstance(value, dict):
        for key, item in value.items():
            yield key, item
            yield from _walk(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk(item)


@pytest.fixture(params=sorted(EXPECTED_FILES))
def workflow(request: pytest.FixtureRequest) -> dict[str, Any]:
    return _load(request.param)


def test_expected_workflows_exist() -> None:
    assert {p.name for p in N8N_DIR.glob("*.json")} == EXPECTED_FILES


def test_workflow_graph_is_valid(workflow: dict[str, Any]) -> None:
    names = [n["name"] for n in workflow["nodes"]]
    assert workflow["name"] and len(names) == len(set(names))
    assert len({n["id"] for n in workflow["nodes"]}) == len(names)
    assert workflow["active"] is False, "imports must start inactive"
    assert workflow["settings"]["executionOrder"] == "v1"

    targets: set[str] = set()
    for source, outputs in workflow["connections"].items():
        assert source in names
        for links in outputs["main"]:
            for link in links:
                assert link["node"] in names and link["type"] == "main"
                targets.add(link["node"])

    triggers = [n["name"] for n in workflow["nodes"] if n["type"] in TRIGGERS]
    assert len(triggers) == 1
    work = [n for n in names if _node(workflow, n)["type"] != "n8n-nodes-base.stickyNote"]
    assert set(work) - targets == set(triggers), "every node but the trigger needs an input"
    assert set(work) <= _reachable(workflow, triggers[0]) | set(triggers)


def test_no_secrets_credentials_or_private_urls(workflow: dict[str, Any]) -> None:
    text = json.dumps(workflow, ensure_ascii=False)
    for pattern in SECRET_PATTERNS:
        assert not re.search(pattern, text), f"matched {pattern!r}"

    keys = {key for key, _ in _walk(workflow)}
    assert not keys & {"credentials", "instanceId", "staticData", "webhookId"}
    assert not workflow.get("pinData"), "pinned data may hold real payloads"

    for url in re.findall(r"https?://[^\s\"'<>|`)\\]+", text):
        assert urlsplit(url).hostname in ALLOWED_URL_HOSTS, url
    for email in re.findall(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", text):
        assert email.endswith(f"@{PLACEHOLDER_DOMAIN}"), email


def test_settings_node_holds_placeholders_only(workflow: dict[str, Any]) -> None:
    (settings,) = _nodes(workflow, "set")
    assert settings["name"] == "Settings"
    values = {a["name"]: a["value"] for a in settings["parameters"]["assignments"]["assignments"]}
    assert values["reconcilerBaseUrl"] == f"https://reconciler.{PLACEHOLDER_DOMAIN}"
    assert values["slackChannel"].startswith("#")


def _api_routes() -> dict[str, tuple[set[str], set[str]]]:
    app = create_app(
        Settings(
            database_url="postgresql://unused",
            webhook_secrets=("whsec_unused",),
            webhook_tolerance_seconds=300,
            stripe_api_key=None,
            stripe_api_version="2025-03-31.basil",
            admin_api_token="unused",
            reconcile_livemode=True,
        ),
        transaction_factory=lambda: None,  # type: ignore[arg-type,return-value]
    )
    routes = {}
    for route in app.routes:
        dependant = getattr(route, "dependant", None)
        if dependant is None:
            continue
        path = re.sub(r"\{[^}]+\}", "{}", route.path)  # type: ignore[attr-defined]
        routes[path] = (route.methods, {p.name for p in dependant.query_params})  # type: ignore[attr-defined]
    return routes


def test_http_nodes_call_real_reconciler_routes(workflow: dict[str, Any]) -> None:
    routes = _api_routes()
    http_nodes = _nodes(workflow, "httpRequest")
    assert http_nodes
    for node in http_nodes:
        params = node["parameters"]
        assert params["url"].startswith(BASE_URL_EXPR), "base URL must come from Settings"
        path = re.sub(r"\{\{.*?\}\}", "{}", params["url"].removeprefix(BASE_URL_EXPR))
        assert path in routes, f"{node['name']}: {path} is not a FastAPI route"
        methods, query_params = routes[path]
        assert params["method"] in methods
        sent = {p["name"] for p in params.get("queryParameters", {}).get("parameters", [])}
        assert sent <= query_params, f"{node['name']}: unknown query params {sent - query_params}"
        # The admin token lives in an n8n credential, never in a header or the URL.
        assert params["authentication"] == "genericCredentialType"
        assert params["genericAuthType"] == "httpBearerAuth"
        assert not params.get("sendHeaders")


def test_reconciliation_alert_notifies_only_on_findings() -> None:
    wf = _load("reconciliation-alert.json")
    (check,) = _nodes(wf, "if")
    (condition,) = check["parameters"]["conditions"]["conditions"]
    assert condition["leftValue"] == "={{ $json.ok }}"
    assert condition["operator"] == {"type": "boolean", "operation": "false", "singleValue": True}
    assert {"slack", "emailSend"} <= _types(wf, _reachable(wf, check["name"], output=0))
    assert not {"slack", "emailSend"} & _types(wf, _reachable(wf, check["name"], output=1))
    assert _node(wf, "Email report")["parameters"]["options"]["attachments"] == "report"


def test_fulfillment_alerts_on_409_and_other_failures() -> None:
    wf = _load("fulfillment-ready.json")
    mark = _node(wf, "Mark fulfilled")
    assert mark["parameters"]["method"] == "POST"
    response = mark["parameters"]["options"]["response"]["response"]
    assert response == {"fullResponse": True, "neverError": True}, "409 must reach the Switch"

    (switch,) = _nodes(wf, "switch")
    rules = switch["parameters"]["rules"]["values"]
    blocked = next(
        i
        for i, rule in enumerate(rules)
        for c in rule["conditions"]["conditions"]
        if c["operator"]["operation"] == "equals" and c["rightValue"] == 409
    )
    assert switch["parameters"]["options"]["fallbackOutput"] == "extra"
    fallback = len(rules)
    for output in (blocked, fallback):
        assert "slack" in _types(wf, _reachable(wf, switch["name"], output=output))
    assert "slack" not in _types(wf, _reachable(wf, switch["name"], output=0))
    # Handoff happens before the guarded fulfill call (pull model, ROADMAP decision 3).
    assert "Mark fulfilled" in _reachable(wf, "Send to warehouse")


def _code(wf: dict[str, Any], name: str) -> str:
    return _node(wf, name)["parameters"]["jsCode"]


def _js_block(code: str, const: str) -> str:
    return code.split(f"const {const} = ", 1)[1].split(";\n", 1)[0]


def test_alert_copy_matches_report_template() -> None:
    code = _code(_load("reconciliation-alert.json"), "Build alert")
    kind = _template_block("KIND")
    template_titles = dict(
        zip(
            re.findall(r'^ {2}"(\w+)": \{', kind, re.MULTILINE),
            re.findall(r'"title": "([^"]+)"', kind),
            strict=True,
        )
    )
    assert dict(re.findall(r'(\w+): "([^"]+)"', _js_block(code, "TITLE"))) == template_titles

    sev = _template_block("SEV")
    template_sev = {
        key: (label, note)
        for key, label, note in re.findall(
            r'"(\w+)":\s*\{"cls": "[^"]+", "label": "([^"]+)".*?"note": "([^"]+)"', sev, re.DOTALL
        )
    }
    js_sev = {
        key: (label, note)
        for key, label, note in re.findall(
            r'(\w+): \{ label: "([^"]+)", note: "([^"]+)" \}', _js_block(code, "SEVERITY")
        )
    }
    assert js_sev == template_sev


def _js_list(code: str, const: str) -> set[str]:
    return set(re.findall(r'"(\w+)"', _js_block(code, const)))


@pytest.mark.parametrize(
    ("filename", "node"),
    [("reconciliation-alert.json", "Build alert"), ("fulfillment-ready.json", "Build Slack alert")],
)
def test_js_currency_rules_match_python(filename: str, node: str) -> None:
    code = _code(_load(filename), node)
    assert _js_list(code, "ZERO_DECIMAL") == ZERO_DECIMAL_CURRENCIES
    assert _js_list(code, "THREE_DECIMAL") == THREE_DECIMAL_CURRENCIES
    symbols = dict(re.findall(r'(\w+): "([^"]+)"', _js_block(code, "SYMBOL")))
    assert symbols == CURRENCY_SYMBOLS


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js not installed")
def test_js_formatting_matches_python_report() -> None:
    from reconciler.reporting import format_money, format_window

    code = _code(_load("reconciliation-alert.json"), "Build alert")
    helpers = code[code.index("const MONTHS") : code.index("const findings")]
    windows = [
        ("2026-11-30T00:00:00+00:00", "2026-12-01T00:00:00+00:00"),
        ("2026-11-01T00:00:00+00:00", "2026-12-01T00:00:00+00:00"),
        ("2025-12-15T00:00:00+00:00", "2026-01-10T00:00:00+00:00"),
        ("2026-11-01T09:05:00+00:00", "2026-11-02T13:30:00+00:00"),
    ]
    amounts = [(103610, "usd"), (500000, "jpy"), (12345, "kwd"), (12345, "pln"), (-1000, "eur")]
    script = (
        helpers
        + f"\nconsole.log(JSON.stringify([{json.dumps(windows)}.map(([a, b]) => windowText(a, b)),"
        + f" {json.dumps(amounts)}.map(([a, c]) => money(a, c))]));"
    )
    node = shutil.which("node")
    assert node is not None
    # The script is built from this repository's own workflow file, not from outside input.
    result = subprocess.run(  # noqa: S603
        [node, "-e", script], capture_output=True, text=True, check=True, timeout=30
    )
    js_windows, js_amounts = json.loads(result.stdout)
    assert js_windows == [format_window(a, b) for a, b in windows]
    assert js_amounts == [format_money(a, c) for a, c in amounts]


def test_readme_pins_verified_n8n_version() -> None:
    readme = (N8N_DIR / "README.md").read_text(encoding="utf-8")
    assert re.search(r"n8nio/n8n:\d+\.\d+\.\d+\b", readme)
    for name in EXPECTED_FILES:
        assert name in readme


def _run_code_node(code: str, globals_js: str) -> Any:
    node = shutil.which("node")
    assert node is not None
    script = (
        f"{globals_js}\nconst __out = (() => {{\n{code}\n}})();\n"
        "console.log(JSON.stringify(__out));"
    )
    # The script is built from this repository's own workflow file, not from outside input.
    result = subprocess.run(  # noqa: S603
        [node, "-e", script], capture_output=True, text=True, check=True, timeout=30
    )
    return json.loads(result.stdout)


def test_workflows_never_link_to_dashboard_search() -> None:
    for name in EXPECTED_FILES:
        assert "/search" not in (N8N_DIR / name).read_text(encoding="utf-8")


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js not installed")
def test_alert_links_payments_and_shows_session_only_ids_as_text() -> None:
    report = {
        "livemode": False,
        "window_start": "2026-11-30T00:00:00+00:00",
        "window_end": "2026-12-01T00:00:00+00:00",
        "severity_counts": {"critical": 1, "high": 1},
        "at_risk_total": {"usd": 5900},
        "at_risk_by_severity": {"critical": {"usd": 4500}, "high": {"usd": 1400}},
        "transactions_checked": 4,
        "reconciled_transactions": 2,
        "health_percent": 50.0,
        "findings": [
            {
                "kind": "unpaid_in_queue",
                "severity": "critical",
                "checkout_session_id": "cs_test_only",
                "payment_intent_id": None,
                "order_ids": ["o1"],
                "dashboard_url": None,
                "amount_at_risk": 4500,
                "currency": "usd",
            },
            {
                "kind": "missing_order",
                "severity": "high",
                "checkout_session_id": "cs_test_paid",
                "payment_intent_id": "pi_paid",
                "order_ids": [],
                "dashboard_url": "https://dashboard.stripe.com/test/payments/pi_paid",
                "amount_at_risk": 1400,
                "currency": "usd",
            },
        ],
    }
    code = _code(_load("reconciliation-alert.json"), "Build alert")
    (item,) = _run_code_node(
        code, f"const $input = {{ first: () => ({{ json: {json.dumps(report)} }}) }};"
    )
    slack, email = item["json"]["slackText"], item["json"]["emailHtml"]
    assert "<https://dashboard.stripe.com/test/payments/pi_paid|pi_paid>" in slack
    assert "`cs_test_only`" in slack
    assert '<a href="https://dashboard.stripe.com/test/payments/pi_paid">pi_paid</a>' in email
    assert "cs_test_only</td>" in email and 'href="https://dashboard.stripe.com/test/s' not in email


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js not installed")
@pytest.mark.parametrize(
    ("order", "expected"),
    [
        (
            {"livemode": False, "payment_intent_id": "pi_t", "checkout_session_id": "cs_t"},
            "<https://dashboard.stripe.com/test/payments/pi_t|pi_t>",
        ),
        (
            {"livemode": True, "payment_intent_id": "pi_l", "checkout_session_id": "cs_l"},
            "<https://dashboard.stripe.com/payments/pi_l|pi_l>",
        ),
        (
            {"livemode": False, "payment_intent_id": None, "checkout_session_id": "cs_only"},
            "Stripe payment `cs_only`",
        ),
    ],
)
def test_fulfillment_alert_links_payment_in_the_orders_mode(
    order: dict[str, Any], expected: str
) -> None:
    order = {"id": "ord-1", "amount_total": 4500, "currency": "usd", **order}
    response = {"statusCode": 409, "body": {"detail": "Order was refunded"}}
    code = _code(_load("fulfillment-ready.json"), "Build Slack alert")
    out = _run_code_node(
        code,
        f"const $ = () => ({{ item: {{ json: {json.dumps(order)} }} }});\n"
        f"const $input = {{ item: {{ json: {json.dumps(response)} }} }};",
    )
    assert expected in out["json"]["slackText"]
