import sys
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import radar  # noqa: E402

GH = {"jobs": [
    {"id": 1, "title": "Software Engineer Intern", "location": {"name": "New York"}, "absolute_url": "https://x/1", "updated_at": "2026-12-01T10:00:00-05:00"},
    {"id": 2, "title": "Senior Software Engineer", "location": {"name": "New York"}, "absolute_url": "https://x/2"},
    {"id": 3, "title": "Internal Audit Analyst", "location": {"name": "Toronto"}, "absolute_url": "https://x/3"},
    {"id": 4, "title": "Quant Interns | Summer", "location": {"name": "London"}, "absolute_url": "https://x/4"},
]}
LEVER = [{"id": "abc", "text": "Trading Intern", "hostedUrl": "https://l/abc", "createdAt": 1765000000000,
          "categories": {"location": "Chicago"}},
         {"id": "def", "text": "Developer Co-op", "hostedUrl": "https://l/def", "categories": {"allLocations": ["Toronto", "Remote"]}}]
ASHBY = {"jobs": [
    {"id": "u1", "title": "SWE Intern", "location": "New York", "secondaryLocations": [{"location": "Remote"}], "isRemote": True,
     "jobUrl": "https://a/u1", "publishedAt": "2026-11-30T00:00:00Z"},
    {"id": "u2", "title": "Hidden Intern", "location": "New York", "isListed": False, "jobUrl": "https://a/u2"},
]}

SEARCH = radar.Search(["intern", "co-op"], ["senior"], ["new york", "toronto", "chicago", "remote"])


def test_readers_normalise_each_board_shape():
    gh = radar.read_greenhouse("acme", GH)
    assert gh[0] == {"id": "greenhouse:acme:1", "title": "Software Engineer Intern", "location": "New York",
                     "url": "https://x/1", "posted": "2026-12-01"}
    lv = radar.read_lever("acme", LEVER)
    assert lv[0]["location"] == "Chicago" and lv[0]["posted"].startswith("2025-12")
    assert lv[1]["location"] == "Toronto, Remote" and lv[1]["posted"] == ""
    ab = radar.read_ashby("acme", ASHBY)
    assert len(ab) == 1, "unlisted postings are skipped"
    assert ab[0]["location"] == "New York / Remote", "duplicate locations are merged"


def test_matching_uses_whole_words_and_exclusions():
    jobs = radar.read_greenhouse("acme", GH)
    kept = [j["title"] for j in jobs if SEARCH.matches(j)]
    assert kept == ["Software Engineer Intern"]          # senior excluded, Internal is not intern, London not wanted
    assert radar.Search(["intern"]).matches({"title": "Quant Interns", "location": "Anywhere"})
    assert radar.Search(["co-op"]).matches({"title": "Developer Co-op", "location": ""})
    assert not radar.Search(["co-op"]).matches({"title": "Developer Co-operative Lead", "location": ""})


def fake_fetch(boards):
    def fetch(c):
        if boards.get(c["board"]) == "boom":
            raise radar.urllib.error.URLError("down")
        return boards[c["board"]]
    return fetch


def test_first_run_records_a_baseline_without_announcing():
    seen = {}
    companies = [{"name": "Acme", "ats": "greenhouse", "board": "acme"}]
    res = radar.scan(SEARCH, companies, seen, "2026-12-19", fake_fetch({"acme": radar.read_greenhouse("acme", GH)}))
    assert res["first_run"] and res["new"] == [] and len(res["open"]) == 1
    assert seen["greenhouse:acme:1"]["first_seen"] == "2026-12-19"


def test_new_postings_and_closed_postings():
    companies = [{"name": "Acme", "ats": "greenhouse", "board": "acme"}]
    seen = {}
    radar.scan(SEARCH, companies, seen, "2026-12-18", fake_fetch({"acme": radar.read_greenhouse("acme", GH)}))
    later = {"jobs": [{"id": 9, "title": "Data Intern", "location": {"name": "Toronto"}, "absolute_url": "https://x/9"}]}
    res = radar.scan(SEARCH, companies, seen, "2026-12-19", fake_fetch({"acme": radar.read_greenhouse("acme", later)}))
    assert [r["title"] for r in res["new"]] == ["Data Intern"]
    assert seen["greenhouse:acme:1"]["open"] is False and seen["greenhouse:acme:1"]["closed"] == "2026-12-19"


def test_a_failed_board_never_closes_its_postings():
    companies = [{"name": "Acme", "ats": "greenhouse", "board": "acme"}]
    seen = {}
    radar.scan(SEARCH, companies, seen, "2026-12-18", fake_fetch({"acme": radar.read_greenhouse("acme", GH)}))
    res = radar.scan(SEARCH, companies, seen, "2026-12-19", fake_fetch({"acme": "boom"}))
    assert res["failed"][0]["company"] == "Acme"
    assert seen["greenhouse:acme:1"]["open"] is True


def test_outputs_render_and_escape():
    seen = {}
    companies = [{"name": "Pipe | Co", "ats": "ashby", "board": "p"}]
    radar.scan(SEARCH, companies, seen, "2026-12-10", fake_fetch({"p": []}))   # empty baseline run
    res = radar.scan(SEARCH, companies, seen, "2026-12-19", fake_fetch({"p": radar.read_ashby("p", ASHBY)}))
    md = radar.render_markdown(res, "2026-12-19 06:00 UTC", "2026-12-19")
    assert "Pipe \\| Co" in md and "## New in the last 7 days" in md
    rss = radar.render_rss(seen, "Sat, 19 Dec 2026 06:00:00 +0000", "https://example.com")
    items = ET.fromstring(rss.split("\n", 1)[1]).findall("./channel/item")
    assert len(items) == 1 and items[0].find("title").text == "Pipe | Co: SWE Intern"


def test_bundled_config_loads():
    search, companies, out = radar.load_config(Path(radar.ROOT / "radar.toml"))
    assert companies and all(c["ats"] in radar.READERS for c in companies)
    assert out["link"].startswith("https://")
