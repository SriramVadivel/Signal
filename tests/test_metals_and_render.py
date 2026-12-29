from __future__ import annotations

from scanner.metals import sanitize_url
from scanner.render import build_html


def test_sanitize_url():
    assert sanitize_url("https://news.google.com/rss/articles/abc") == "https://news.google.com/rss/articles/abc"
    assert sanitize_url("http://example.com/a") == "http://example.com/a"
    assert sanitize_url("javascript:alert(1)") == ""
    assert sanitize_url("data:text/html,<script>alert(1)</script>") == ""
    assert sanitize_url("/relative/path") == ""
    assert sanitize_url("") == ""


def test_build_html_inlines_assets_and_escapes_script_close():
    payload = {
        "meta": {"title": "</script><script>alert(1)</script>", "timeframes": [], "ind_names": [], "ind_labels": [], "ind_reasons": []},
        "screener": [],
        "backtest": {},
        "universe": [],
    }
    html = build_html(payload)
    assert "__SIGNAL_DATA_JSON__" not in html
    assert "/*__INLINE_CSS__*/" not in html
    assert "/*__INLINE_JS__*/" not in html
    assert "safeUrl" in html
    assert "STATIC FALLBACK" in html
    assert "<\\/script>" in html
    assert 'id="page-silver"' not in html
    assert 'data-page="silver"' not in html
    assert 'id="page-gold"' in html
    assert "Price Basis &amp; Tax Settings" in html
