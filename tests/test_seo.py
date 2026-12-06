"""Sitemap, robots.txt, llms.txt and structured data for search and answer engines."""

import json
import re
import xml.etree.ElementTree as ET

from fastapi.testclient import TestClient

from listgents.app.config import AppConfig
from listgents.app.web import create_app


def client(tmp_path):
    cfg = AppConfig(database_url=f"sqlite:///{tmp_path}/s.db", app_base_url="https://listgents.com")
    return TestClient(create_app(cfg, start_worker=False))


def test_sitemap_lists_public_pages_and_videos(tmp_path):
    r = client(tmp_path).get("/sitemap.xml")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/xml")
    root = ET.fromstring(r.content)  # well-formed XML
    ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9", "v": "http://www.google.com/schemas/sitemap-video/1.1"}
    locs = [e.text for e in root.findall("s:url/s:loc", ns)]
    langs = [f"https://listgents.com/{c}/" for c in ("es", "zh", "tl", "vi", "ar", "fr", "ko", "ru", "ht")]
    assert locs == ["https://listgents.com/", "https://listgents.com/terms", "https://listgents.com/privacy", *langs]
    alt = root.findall("s:url/{http://www.w3.org/1999/xhtml}link", ns)
    assert len(alt) == 10 * 11 and {"hreflang": "x-default", "href": "https://listgents.com/", "rel": "alternate"} \
        in [a.attrib for a in alt]
    assert len(root.findall("s:url/v:video", ns)) == 2


def test_robots_blocks_the_app_and_points_to_sitemap(tmp_path):
    txt = client(tmp_path).get("/robots.txt").text
    assert "Sitemap: https://listgents.com/sitemap.xml" in txt
    assert "Disallow: /listings" in txt and "Disallow: /webhooks" in txt and "Disallow: /account" in txt
    assert "User-agent: GPTBot" in txt and "User-agent: *" in txt


def test_llms_txt(tmp_path):
    txt = client(tmp_path).get("/llms.txt").text
    assert txt.startswith("# Listgents") and "## FAQ" in txt and "https://listgents.com/terms" in txt


def test_landing_structured_data_matches_visible_faq(tmp_path):
    page = client(tmp_path).get("/").text
    data = json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', page, re.S).group(1))
    types = [n["@type"] for n in data["@graph"]]
    assert {"Organization", "WebSite", "SoftwareApplication", "FAQPage"} <= set(types) and types.count("VideoObject") == 2
    faq = next(n for n in data["@graph"] if n["@type"] == "FAQPage")
    for q in faq["mainEntity"]:
        assert f"<summary>{q['name']}</summary>" in page.replace("&#39;", "'")
    assert '<link rel="canonical" href="https://listgents.com/">' in page and 'og:image' in page


def test_app_pages_are_noindex_and_legal_pages_are_indexable(tmp_path):
    c = client(tmp_path)
    assert 'content="noindex, nofollow"' in c.get("/login").text
    for p in ("/terms", "/privacy"):
        t = c.get(p).text
        assert 'content="index, follow"' in t and f'href="https://listgents.com{p}"' in t
    assert c.get("/static/brand/og-image.png").status_code == 200


def test_video_upload_date_has_time_and_timezone():
    from datetime import datetime

    from listgents.app.web_seo import DEMO_UPLOADED

    d = datetime.fromisoformat(DEMO_UPLOADED)
    assert d.tzinfo is not None and "T" in DEMO_UPLOADED
