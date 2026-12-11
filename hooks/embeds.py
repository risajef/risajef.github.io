"""Localized presentation notes for trusted embedded applications."""

import html
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from mkdocs.plugins import get_plugin_logger

log = get_plugin_logger(__name__)
FALLBACK_TEMPLATES = {
    "de": 'Falls die eingebettete Anwendung nicht lädt, öffne <a href="{src}">{title} direkt</a>.',
    "en": 'If the embedded app does not load, open the <a href="{src}">{title} directly</a>.',
}


def add_iframe_fallback(markdown: str, page) -> str:
    meta = getattr(page, "meta", None)
    if meta is None or meta.get("page_type") != "iframe":
        return markdown
    iframe = BeautifulSoup(markdown, "html.parser").find("iframe")
    if iframe is None:
        return markdown
    if not iframe.get("src") or not iframe.get("title"):
        log.warning("Iframe requires src and title on %s", page.file.src_path)
        return markdown
    lang = str(meta.get("lang") or getattr(page.file, "locale", None) or "en").lower().split("-", 1)[0]
    meta["iframe_fallback_note"] = FALLBACK_TEMPLATES.get(lang, FALLBACK_TEMPLATES["en"]).format(
        title=html.escape(str(iframe["title"])), src=html.escape(str(iframe["src"]), quote=True),
    )
    return markdown


def render_finance_dashboard(docs_dir) -> str:
    """Reuse the staged dashboard's markup inside the finance pages."""
    asset_url = "/assets/apps/finanzen-beringen/"
    source = docs_dir / asset_url.lstrip("/") / "index.html"
    markup = BeautifulSoup(source.read_text(encoding="utf-8"), "html.parser")
    dashboard = markup.select_one(".finance-dashboard")
    if dashboard is None:
        raise RuntimeError(f"Missing finance dashboard markup in {source}")
    dashboard["id"] = "finanzmonitor"
    for link in dashboard.select("a[href]"):
        link["href"] = urljoin(asset_url, link["href"])
    return str(dashboard)
