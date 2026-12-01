from __future__ import annotations

import json
from importlib import resources

from jinja2 import Environment, select_autoescape

from reconciler.services.reconciliation import ReconciliationReport

_env = Environment(autoescape=select_autoescape(default=True, default_for_string=True))


def render_json(report: ReconciliationReport) -> str:
    return json.dumps(report.to_dict(), indent=2, sort_keys=True)


def render_html(report: ReconciliationReport) -> str:
    template_source = (
        resources.files("reconciler").joinpath("templates/report.html").read_text(encoding="utf-8")
    )
    template = _env.from_string(template_source)
    return template.render(report=report.to_dict())
