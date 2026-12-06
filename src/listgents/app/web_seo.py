"""Search and answer-engine files: sitemap.xml, robots.txt, llms.txt, and the landing page's
structured data (JSON-LD).

Only public marketing pages are listed or indexable. Everything behind sign-in, webhooks and dev
tools is disallowed in robots.txt and carries a noindex tag (see base.html).

When the landing page changes in a way search engines should notice, bump SITE_UPDATED.
"""

from __future__ import annotations

import json
from xml.sax.saxutils import escape

from fastapi import FastAPI
from fastapi.responses import PlainTextResponse, Response

from listgents.app import account as acct

SITE_UPDATED = "2026-12-04"  # last meaningful change to the landing page
DEMO_UPLOADED = "2026-12-04T09:00:00-08:00"  # full date-time with timezone, as Google asks

TAGLINE = "Your AI listing coordinator"
SUMMARY = ("Listgents is an AI listing coordinator for real estate agents. It requests quotes from the agent's "
           "own vendors, reads their replies, books the ones that keep the go-live date, follows up with "
           "vendors who go quiet and keeps the seller updated. The agent approves what goes out.")

# One source for the FAQ: the landing page shows `html`, search engines read `text`.
FAQS = [
    {"q": "Does Listgents replace my transaction coordinator?",
     "text": "No. Listgents handles the prep before a home lists: quotes, vendor scheduling, follow-ups and seller "
             "updates. Your transaction coordinator keeps the contract side, with a lot less vendor wrangling "
             "landing on their desk."},
    {"q": "Do I have to use your vendors?",
     "text": "No. Listgents works with your own vendors. Upload your list, mark your favorites, and Listgents asks "
             "them first."},
    {"q": "Will anything go out without me knowing?",
     "text": "Only what your rules allow. By default you approve every message. Once you're comfortable, you can let "
             "Listgents book quotes under a limit you set, and everything it does shows up in your morning summary."},
    {"q": "How do vendors and sellers hear from Listgents?",
     "text": "By email and text, in your name, with your signature. Vendors reply the way they always do, and "
             "Listgents reads the replies for you."},
    {"q": "What does it cost?",
     "text": "Your first listing is free, with no card needed. After that it's $199 per listing, one time, with a "
             "full refund if you ask within 7 days."},
    {"q": "What happens to my data?",
     "text": "It's yours. We never sell it, and you can download it or delete your account anytime. See our Privacy "
             "Policy.",
     "html": "It's yours. We never sell it, and you can download it or delete your account anytime. See our "
             "<a href=\"/privacy\">Privacy Policy</a>."},
]
for f in FAQS:
    f.setdefault("html", f["text"])

PUBLIC_PAGES = [  # (path, changefreq, priority, lastmod)
    ("/", "weekly", "1.0", SITE_UPDATED),
    ("/terms", "yearly", "0.3", acct.TERMS_VERSION),
    ("/privacy", "yearly", "0.3", acct.TERMS_VERSION),
]

PRIVATE_PREFIXES = ["/listings", "/listing", "/inbox", "/inquiry", "/actions", "/account", "/settings",
                    "/onboarding", "/vendors", "/rules", "/briefing", "/costs", "/checklist", "/task",
                    "/m/", "/auth", "/login", "/logout", "/pilot", "/webhooks", "/dev", "/api", "/lang/"]

AI_CRAWLERS = ["GPTBot", "OAI-SearchBot", "ChatGPT-User", "ClaudeBot", "Claude-SearchBot", "PerplexityBot",
               "Google-Extended", "Applebot-Extended", "Bingbot"]


def base_url(cfg) -> str:
    return (cfg.app_base_url or "https://listgents.com").rstrip("/")


def structured_data(cfg, demo_videos: list[dict], faqs: list[dict] | None = None, lang: str = "en",
                    path: str = "/") -> str:
    """JSON-LD for the landing page: who we are, what the product is, the FAQ and the demo videos.
    Translated pages pass their own FAQ, language and path."""
    base = base_url(cfg)
    faqs = faqs if faqs is not None else FAQS
    org = {"@type": "Organization", "@id": f"{base}/#org", "name": "Listgents", "url": f"{base}/",
           "logo": f"{base}/static/brand/icon-512.png", "email": cfg.support_email or "support@listgents.com",
           "description": SUMMARY}
    site = {"@type": "WebSite", "@id": f"{base}/#website", "name": "Listgents", "url": f"{base}/",
            "publisher": {"@id": f"{base}/#org"}}
    app = {"@type": "SoftwareApplication", "@id": f"{base}/#app", "name": "Listgents",
           "applicationCategory": "BusinessApplication", "operatingSystem": "Web",
           "description": SUMMARY, "url": f"{base}/", "publisher": {"@id": f"{base}/#org"},
           "audience": {"@type": "BusinessAudience", "audienceType": "Real estate agents"},
           "featureList": ["Vendor quote requests by text and email", "Reads vendor replies for price and dates",
                           "Books vendors that keep the go-live date", "Follow-ups for vendors who go quiet",
                           "Prep schedule built back from the go-live date", "Seller updates and cost summary",
                           "Agent approval rules and spending limits"],
           "offers": {"@type": "Offer", "price": "199", "priceCurrency": "USD",
                      "description": "First listing free, no card needed. Then $199 per listing, one time, "
                                     "refundable within 7 days."}}
    faq = {"@type": "FAQPage", "@id": f"{base}{path}#faq", "inLanguage": lang, "url": f"{base}{path}",
           "mainEntity": [{"@type": "Question", "name": f["q"],
                           "acceptedAnswer": {"@type": "Answer", "text": f["text"]}} for f in faqs]}
    videos = [{"@type": "VideoObject", "name": f"Listgents demo: {v['tab']}", "description": v["title"],
               "thumbnailUrl": base + v["poster"], "contentUrl": base + v["src"], "embedUrl": f"{base}/#demo",
               "uploadDate": DEMO_UPLOADED, "duration": "PT1M", "publisher": {"@id": f"{base}/#org"}}
              for v in demo_videos]
    graph = {"@context": "https://schema.org", "@graph": [org, site, app, faq, *videos]}
    # "</" can't appear inside a <script> block
    return json.dumps(graph, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")


def sitemap_xml(cfg, demo_videos: list[dict]) -> str:
    base = base_url(cfg)
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"'
           ' xmlns:video="http://www.google.com/schemas/sitemap-video/1.1"'
           ' xmlns:image="http://www.google.com/schemas/sitemap-image/1.1"'
           ' xmlns:xhtml="http://www.w3.org/1999/xhtml">']
    from listgents.app import i18n
    langs = [(i18n.BY_CODE[c]["html"], base + i18n.path_for(c)) for c in i18n.CODES]

    def alternates() -> list[str]:  # every language version of the landing page points at all the others
        return [f'    <xhtml:link rel="alternate" hreflang="{hl}" href="{escape(href)}"/>' for hl, href in langs] + \
               [f'    <xhtml:link rel="alternate" hreflang="x-default" href="{escape(base)}/"/>']
    for path, freq, prio, lastmod in PUBLIC_PAGES:
        out.append("  <url>")
        out.append(f"    <loc>{escape(base + path)}</loc>")
        out.append(f"    <lastmod>{lastmod}</lastmod>")
        out.append(f"    <changefreq>{freq}</changefreq>")
        out.append(f"    <priority>{prio}</priority>")
        if path == "/":
            out += alternates()
            for img in ("draft", "quotes", "schedule", "phone"):
                out.append(f"    <image:image><image:loc>{escape(base)}/static/landing/{img}.webp</image:loc></image:image>")
            for v in demo_videos:
                out += ["    <video:video>",
                        f"      <video:thumbnail_loc>{escape(base + v['poster'])}</video:thumbnail_loc>",
                        f"      <video:title>{escape('Listgents demo: ' + v['tab'])}</video:title>",
                        f"      <video:description>{escape(v['title'])}</video:description>",
                        f"      <video:content_loc>{escape(base + v['src'])}</video:content_loc>",
                        "      <video:duration>60</video:duration>",
                        f"      <video:publication_date>{DEMO_UPLOADED}</video:publication_date>",
                        "      <video:family_friendly>yes</video:family_friendly>",
                        "    </video:video>"]
        out.append("  </url>")
    for code in i18n.CODES[1:]:  # the translated landing pages
        out += ["  <url>", f"    <loc>{escape(base + i18n.path_for(code))}</loc>", f"    <lastmod>{SITE_UPDATED}</lastmod>",
                "    <changefreq>weekly</changefreq>", "    <priority>0.8</priority>", *alternates(), "  </url>"]
    out.append("</urlset>")
    return "\n".join(out) + "\n"


def robots_txt(cfg) -> str:
    base = base_url(cfg)
    rules = ["Allow: /", *[f"Disallow: {p}" for p in PRIVATE_PREFIXES], "Allow: /static/"]
    lines = ["# Listgents: public pages are open to search and AI answer engines; the app is not."]
    for bot in AI_CRAWLERS:  # named explicitly so answer engines know they're welcome
        lines += [f"User-agent: {bot}", *rules, ""]
    lines += ["User-agent: *", *rules, "", f"Sitemap: {base}/sitemap.xml", ""]
    return "\n".join(lines)


def llms_txt(cfg, demo_videos: list[dict]) -> str:
    """llms.txt: a plain summary for AI assistants (https://llmstxt.org)."""
    base = base_url(cfg)
    lines = ["# Listgents", "", f"> {SUMMARY}", "",
             "Listgents is for listing agents preparing a home for market: painters, cleaners, handymen, "
             "stagers, photographers, yard crews, inspectors and sign installers. It works with the agent's own "
             "vendors and messages them by text and email in the agent's name.", "",
             "- Who it's for: residential real estate agents and small teams, starting in the San Francisco Bay Area",
             "- What it replaces: the calls and texts of getting quotes, comparing them, booking, and chasing replies",
             "- What it doesn't replace: the transaction coordinator's contract work",
             "- Control: the agent approves every message by default and can allow auto-booking under a set limit",
             "- Price: first listing free (no card needed), then $199 per listing, one time, refundable within 7 days", "",
             "## Pages", "",
             f"- [Home and demo videos]({base}/): what Listgents does, how it works, FAQ, early access",
             *[f"- [Demo video: {v['tab']}]({base}{v['src']}): {v['title']}" for v in demo_videos],
             f"- [Terms of Service]({base}/terms)",
             f"- [Privacy Policy]({base}/privacy)", "",
             "## FAQ", ""]
    for f in FAQS:
        lines += [f"### {f['q']}", "", f["text"], ""]
    lines += ["## Contact", "", f"- Email: {cfg.support_email or 'support@listgents.com'}",
              "- Book a 15-minute call: https://calendly.com/jsitu-ca/30min", ""]
    return "\n".join(lines)


def mount(app: FastAPI, *, cfg, demo_videos: list[dict]) -> None:
    cache = {"Cache-Control": "public, max-age=3600"}

    @app.get("/sitemap.xml", include_in_schema=False)
    def sitemap():
        return Response(sitemap_xml(cfg, demo_videos), media_type="application/xml", headers=cache)

    @app.get("/robots.txt", include_in_schema=False)
    def robots():
        return PlainTextResponse(robots_txt(cfg), headers=cache)

    @app.get("/llms.txt", include_in_schema=False)
    def llms():
        return PlainTextResponse(llms_txt(cfg, demo_videos), headers=cache)
