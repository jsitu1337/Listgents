"""The landing page in ten languages: URLs, picking, browser detection, the form, and search-engine links."""

import json
import re
import sys
from pathlib import Path

from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).parent))
from test_landing import make  # noqa: E402

from listgents.app import i18n  # noqa: E402
from listgents.app.db import PilotRequest  # noqa: E402

TEMPLATE = Path(i18n.__file__).parent / "templates" / "landing.html"


def test_every_string_is_translated_in_every_language():
    table = i18n.strings()
    used = {json.loads(m) for m in re.findall(r'_\((".*?(?<!\\)")\)', TEMPLATE.read_text())}
    from listgents.app import web_seo as seo
    from listgents.app.web_landing import DEMO_VIDEOS
    used |= {x for f in seo.FAQS for x in (f["q"], f["text"], f["html"])}
    used |= {x for v in DEMO_VIDEOS for x in (v["tab"], v["title"])}
    used |= {"Add your name.", "Add an email we can reach you at."}
    missing = [(code, s) for s in used for code in i18n.CODES[1:] if not (table.get(s) or {}).get(code)]
    assert not missing, missing[:5]
    for s, tr in table.items():  # links and emphasis survive translation
        for code, t in tr.items():
            assert sorted(re.findall(r"<[^>]+>", s)) == sorted(re.findall(r"<[^>]+>", t)), (code, s)


def test_each_language_has_its_own_page(tmp_path):
    app, c = make(tmp_path)
    for code, name, html_lang, direction in i18n.LANGS[1:]:
        r = c.get(f"/{code}/")
        assert r.status_code == 200, code
        assert f'<html lang="{html_lang}" dir="{direction}">' in r.text
        assert f'<link rel="canonical" href="https://listgents.com/{code}/">' in r.text or \
            f'/{code}/">' in r.text
        assert 'hreflang="x-default"' in r.text and 'hreflang="es"' in r.text and 'hreflang="zh-Hans"' in r.text
        assert "in English" not in r.text or code == "en"
        assert "Get early access" not in r.text, code  # nothing left in English
        assert c.get(f"/{code}", follow_redirects=False).headers["location"] == f"/{code}/"
    es = c.get("/es/").text
    assert "Obtener acceso anticipado" in es and "Tus listados, <em>listos</em> mientras tú vendes." in es
    assert "¿Listgents reemplaza a mi coordinador de transacciones?" in es  # FAQ
    assert '"inLanguage":"es"' in es  # structured data in Spanish too
    assert 'value="es"' in es and 'name="lang"' in es
    assert "están en inglés" in es  # says the app is in English
    assert 'dir="rtl"' in c.get("/ar/").text
    assert "/lang/" in es and "Español" in es and "中文(简体)" in es


def test_picker_remembers_and_browser_language_is_followed(tmp_path):
    app, c = make(tmp_path)
    r = c.get("/", headers={"Accept-Language": "es-MX,es;q=0.9,en;q=0.8"}, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/es/"
    r = c.get("/", headers={"Accept-Language": "fil-PH"}, follow_redirects=False)
    assert r.headers["location"] == "/tl/"
    for header in ("en-US,en;q=0.9", "de-DE", ""):  # English or a language we don't have: stay on /
        assert c.get("/", headers={"Accept-Language": header}, follow_redirects=False).status_code == 200
    r = c.get("/lang/ko", follow_redirects=False)
    assert r.headers["location"] == "/ko/" and "lg_lang=ko" in r.headers["set-cookie"]
    assert c.get("/", follow_redirects=False).headers["location"] == "/ko/"  # the cookie wins
    c.get("/lang/en")
    r = c.get("/", headers={"Accept-Language": "es"}, follow_redirects=False)
    assert r.status_code == 200  # chose English: no more redirect
    assert c.get("/lang/xx", follow_redirects=False).headers["location"] == "/"


def test_form_errors_and_thanks_in_the_visitors_language(tmp_path):
    app, c = make(tmp_path)
    r = c.post("/pilot", data={"lang": "fr", "name": "", "email": "nope"})
    assert "Indiquez votre nom." in r.text and '<html lang="fr"' in r.text
    r = c.post("/pilot", data={"lang": "vi", "name": "Lan", "email": "lan@example.com"}, follow_redirects=False)
    assert r.headers["location"] == "/vi/?sent=1#pilot"
    assert "Cảm ơn, bạn đã có tên trong danh sách." in c.get("/vi/?sent=1").text
    r = c.post("/pilot", data={"lang": "zz", "name": "", "email": ""})
    assert "Add your name." in r.text  # unknown language: English
    with app.state.db.session() as s:
        assert s.scalar(select(PilotRequest)).email == "lan@example.com"


def test_signed_in_agents_skip_translated_pages_too(tmp_path):
    app, c = make(tmp_path)
    from listgents.app.db import Realtor
    with app.state.db.session() as s:
        rid = s.scalar(select(Realtor).where(Realtor.email == "alex@example.com")).id
    c.post("/login/dev", data={"realtor_id": rid})
    assert c.get("/es/", follow_redirects=False).headers["location"] == "/listings"
