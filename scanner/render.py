"""Render the self-contained static HTML dashboard from web/ template assets."""
from __future__ import annotations

import json
from typing import Any

from . import config


def load_dashboard_template() -> str:
    """Assemble web/index.template.html with inlined web/styles.css and web/app.js."""
    html = (config.WEB_DIR / "index.template.html").read_text(encoding="utf-8")
    css = (config.WEB_DIR / "styles.css").read_text(encoding="utf-8").rstrip("\n")
    js = (config.WEB_DIR / "app.js").read_text(encoding="utf-8").rstrip("\n")
    return html.replace("/*__INLINE_CSS__*/", css).replace("/*__INLINE_JS__*/", js)


def build_html(payload: dict[str, Any]) -> str:
    """Inject compact JSON payload into the 7-page dark-mode static HTML template."""
    data_json = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).replace("</", "<\\/")
    return load_dashboard_template().replace("__SIGNAL_DATA_JSON__", data_json)
