"""Address suggestions on New listing (Google Places Autocomplete), with a fake Google."""

import json
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent))
from test_listings import make_client  # noqa: E402

from listgents.app import address_search as asr  # noqa: E402
from listgents.app.config import AppConfig  # noqa: E402

PLACE = {
    "formattedAddress": "401 Kitty Hawk Rd, Alameda, CA 94501, USA",
    "location": {"latitude": 37.7465, "longitude": -122.2507},
    "addressComponents": [
        {"longText": "401", "shortText": "401", "types": ["street_number"]},
        {"longText": "Kitty Hawk Road", "shortText": "Kitty Hawk Rd", "types": ["route"]},
        {"longText": "Alameda", "shortText": "Alameda", "types": ["locality", "political"]},
        {"longText": "California", "shortText": "CA", "types": ["administrative_area_level_1", "political"]},
        {"longText": "94501", "shortText": "94501", "types": ["postal_code"]},
    ],
}


class FakeGoogle:
    def __init__(self, status=200):
        self.status, self.calls = status, []
        self.http = httpx.Client(transport=httpx.MockTransport(self.handle))

    def handle(self, req):
        self.calls.append(req)
        assert req.headers["x-goog-api-key"] == "g_test"
        if self.status != 200:
            return httpx.Response(self.status, json={"error": {}})
        if req.url.path == "/v1/places:autocomplete":
            body = json.loads(req.content)
            assert body["includedRegionCodes"] == ["us"]
            return httpx.Response(200, json={"suggestions": [
                {"placePrediction": {"placeId": "ChIJkitty_hawk_401", "text": {"text": "401 Kitty Hawk Rd, Alameda, CA"},
                                     "structuredFormat": {"mainText": {"text": "401 Kitty Hawk Rd"},
                                                          "secondaryText": {"text": "Alameda, CA, USA"}}}},
                {"queryPrediction": {"text": {"text": "not an address"}}}]})
        assert req.headers["x-goog-fieldmask"] == asr.DETAIL_FIELDS
        return httpx.Response(200, json=PLACE)


def search(fake, key="g_test"):
    return asr.AddressSearch(AppConfig(google_places_api_key=key), http=fake.http)


def test_suggest_and_pick_share_one_session():
    fake = FakeGoogle()
    s = search(fake)
    got = s.suggest("r1", "401 kitty", "sess_1234567890")
    assert got == [{"id": "ChIJkitty_hawk_401", "main": "401 Kitty Hawk Rd", "secondary": "Alameda, CA, USA"}]
    assert json.loads(fake.calls[0].content)["sessionToken"] == "sess_1234567890"
    p = s.place("ChIJkitty_hawk_401", "sess_1234567890")
    assert p == {"address": "401 Kitty Hawk Rd", "city": "Alameda", "state": "CA", "zip": "94501",
                 "latitude": 37.7465, "longitude": -122.2507}
    assert fake.calls[1].url.params["sessionToken"] == "sess_1234567890"


def test_short_text_off_and_limits():
    fake = FakeGoogle()
    assert search(fake).suggest("r1", "40") == [] and not fake.calls  # too short to ask Google
    assert search(fake, key="").suggest("r1", "401 Kitty") == []
    s = search(fake)
    s._recent["r1"].extend([__import__("time").monotonic()] * asr.PER_HOUR)
    with pytest.raises(asr.AddressSearchUnavailable, match="Too many"):
        s.suggest("r1", "401 Kitty")
    with pytest.raises(asr.AddressSearchUnavailable):
        search(FakeGoogle(status=403)).suggest("r2", "401 Kitty")
    with pytest.raises(asr.AddressSearchUnavailable):
        s.place("../../etc")


def test_unit_numbers():
    p = asr.parse_place({"addressComponents": [
        {"longText": "12", "types": ["street_number"]}, {"shortText": "Park St", "types": ["route"]},
        {"longText": "4B", "types": ["subpremise"]}, {"longText": "Oakland", "types": ["locality"]}]})
    assert p["address"] == "12 Park St #4B" and p["city"] == "Oakland"


def test_routes_and_form(tmp_path):
    app, c, token = make_client(tmp_path)
    assert 'role="combobox"' not in c.get("/listings/new").text  # no key: plain field
    assert c.get("/listings/address/suggest?q=401+Kitty").json() == {"ok": True, "suggestions": []}
    app.state.cfg.google_places_api_key = "g_test"
    app.state.address_search.http = FakeGoogle().http
    page = c.get("/listings/new").text
    assert 'role="combobox"' in page and 'autocomplete="off"' in page and "addr-list" in page
    d = c.get("/listings/address/suggest?q=401+Kitty&s=sess_1234567890").json()
    assert d["ok"] and d["suggestions"][0]["main"] == "401 Kitty Hawk Rd"
    d = c.get("/listings/address/place?id=ChIJkitty_hawk_401&s=sess_1234567890").json()
    assert d["ok"] and d["place"]["zip"] == "94501"
    c.cookies.clear()
    assert c.get("/listings/address/suggest?q=401+Kitty", follow_redirects=False).status_code in (303, 401)
