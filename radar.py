#!/usr/bin/env python3
"""job-radar: watch company job boards and list the new postings that match you.

Reads the public job-board APIs that Greenhouse, Lever and Ashby publish for their customers' career
pages, keeps the postings whose title, location and exclusions match radar.toml, and writes:

  JOBS.md         every open match, newest first, with the ones first seen this week on top
  feed.xml        an RSS feed of new matches, for any feed reader
  data/seen.json  what has been seen before, so each posting is announced exactly once

Optional: set NTFY_TOPIC (and NTFY_SERVER) to get a phone push through ntfy when new matches appear.
Standard library only, so it runs on a fresh GitHub Actions runner with nothing to install.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parent
UA = "job-radar/1.0 (+https://github.com/Dinusanth12/job-radar)"
NEW_DAYS = 7


# ---------------------------------------------------------------- board readers

def fetch_json(url: str, timeout: int = 30):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def read_greenhouse(board: str, data=None) -> list[dict]:
    data = data if data is not None else fetch_json(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs")
    return [{"id": f"greenhouse:{board}:{j['id']}", "title": j.get("title", "").strip(),
             "location": ((j.get("location") or {}).get("name") or "").strip(),
             "url": j.get("absolute_url", ""), "posted": (j.get("updated_at") or "")[:10]}
            for j in data.get("jobs", [])]


def read_lever(board: str, data=None) -> list[dict]:
    data = data if data is not None else fetch_json(f"https://api.lever.co/v0/postings/{board}?mode=json")
    out = []
    for j in data:
        cats = j.get("categories") or {}
        loc = cats.get("location") or ", ".join(cats.get("allLocations") or [])
        made = j.get("createdAt")
        posted = dt.datetime.fromtimestamp(made / 1000, dt.timezone.utc).date().isoformat() if made else ""
        out.append({"id": f"lever:{board}:{j['id']}", "title": (j.get("text") or "").strip(),
                    "location": (loc or "").strip(), "url": j.get("hostedUrl", ""), "posted": posted})
    return out


def read_ashby(board: str, data=None) -> list[dict]:
    data = data if data is not None else fetch_json(f"https://api.ashbyhq.com/posting-api/job-board/{board}")
    out = []
    for j in data.get("jobs", []):
        if j.get("isListed") is False:
            continue
        locs = [j.get("location") or ""] + [s.get("location", "") for s in (j.get("secondaryLocations") or [])]
        if j.get("isRemote"):
            locs.append("Remote")
        seen, uniq = set(), []
        for loc in locs:
            if loc and loc.lower() not in seen:
                seen.add(loc.lower())
                uniq.append(loc)
        out.append({"id": f"ashby:{board}:{j['id']}", "title": (j.get("title") or "").strip(),
                    "location": " / ".join(uniq), "url": j.get("jobUrl") or j.get("applyUrl") or "",
                    "posted": (j.get("publishedAt") or "")[:10]})
    return out


READERS = {"greenhouse": read_greenhouse, "lever": read_lever, "ashby": read_ashby}


# ---------------------------------------------------------------- config and matching

@dataclass
class Search:
    keywords: list[str] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)
    locations: list[str] = field(default_factory=list)

    def __post_init__(self):
        # Whole words, with an optional plural: "intern" matches "Intern" and "Interns", not "Internal".
        word = lambda w: re.compile(r"(?<![\w-])" + re.escape(w.lower()) + r"s?(?![\w-])")
        self._kw = [word(k) for k in self.keywords]
        self._ex = [word(x) for x in self.exclude]
        self._loc = [l.lower() for l in self.locations]

    def matches(self, job: dict) -> bool:
        title, loc = job["title"].lower(), job["location"].lower()
        if self._kw and not any(p.search(title) for p in self._kw):
            return False
        if any(p.search(title) for p in self._ex):
            return False
        if self._loc and not any(l in loc for l in self._loc):
            return False
        return True


def load_config(path: Path) -> tuple[Search, list[dict], dict]:
    cfg = tomllib.loads(path.read_text(encoding="utf-8"))
    s = cfg.get("search", {})
    search = Search([k for k in s.get("keywords", [])], [x for x in s.get("exclude", [])],
                    [l for l in s.get("locations", [])])
    companies = cfg.get("company", [])
    for c in companies:
        if c.get("ats") not in READERS:
            raise SystemExit(f"{c.get('name')}: ats must be one of {', '.join(READERS)}, got {c.get('ats')!r}")
    return search, companies, cfg.get("output", {})


# ---------------------------------------------------------------- the scan

def scan(search: Search, companies: list[dict], seen: dict, today: str, fetch=None) -> dict:
    """Pure apart from `fetch`. Returns new, open and failed lists and updates `seen` in place."""
    first_run = not seen
    open_now, new, failed = [], [], []
    for c in companies:
        try:
            jobs = fetch(c) if fetch else READERS[c["ats"]](c["board"])
        except (urllib.error.URLError, TimeoutError, ValueError, KeyError) as e:
            failed.append({"company": c["name"], "error": str(e)[:120]})
            continue
        live = set()
        for j in jobs:
            if not search.matches(j):
                continue
            j = {**j, "company": c["name"]}
            live.add(j["id"])
            rec = seen.get(j["id"])
            if rec is None:
                rec = seen[j["id"]] = {**j, "first_seen": today, "open": True}
                if not first_run:
                    new.append(rec)
            else:
                rec.update({k: j[k] for k in ("title", "location", "url")}, open=True)
                rec.pop("closed", None)
            open_now.append(rec)
        # A posting that left a board we read successfully has closed.
        prefix = f"{c['ats']}:{c['board']}:"
        for jid, rec in seen.items():
            if jid.startswith(prefix) and rec.get("open") and jid not in live:
                rec["open"], rec["closed"] = False, today
    open_now.sort(key=lambda r: (r["first_seen"], r["company"], r["title"]), reverse=True)
    return {"open": open_now, "new": new, "failed": failed, "first_run": first_run}


# ---------------------------------------------------------------- outputs

def md_cell(s: str) -> str:
    return (s or "").replace("|", "\\|").replace("\n", " ").strip() or " "


def render_markdown(res: dict, now: str, today: str) -> str:
    cutoff = (dt.date.fromisoformat(today) - dt.timedelta(days=NEW_DAYS)).isoformat()
    recent = [r for r in res["open"] if r["first_seen"] > cutoff]
    older = [r for r in res["open"] if r["first_seen"] <= cutoff]

    def table(rows):
        out = ["| Company | Role | Location | First seen |", "|---|---|---|---|"]
        out += [f"| {md_cell(r['company'])} | [{md_cell(r['title'])}]({r['url']}) | {md_cell(r['location'])} | {r['first_seen']} |"
                for r in rows]
        return "\n".join(out)

    parts = [f"# Job radar\n\nLast checked {now}. **{len(res['open'])}** open postings match, "
             f"**{len(recent)}** first seen in the last {NEW_DAYS} days.\n"]
    if res["first_run"]:
        parts.append("This was the first run, so everything below was recorded as a starting point. "
                     "From the next run on, only new postings are announced.\n")
    parts.append(f"## New in the last {NEW_DAYS} days\n\n" + (table(recent) if recent else "Nothing new this week.") + "\n")
    if older:
        parts.append("## Still open\n\n" + table(older) + "\n")
    if res["failed"]:
        parts.append("## Boards that could not be read this run\n\n" +
                     "\n".join(f"- {f['company']}: {f['error']}" for f in res["failed"]) + "\n")
    return "\n".join(parts)


def render_rss(seen: dict, now_rfc: str, link: str) -> str:
    items = sorted(seen.values(), key=lambda r: r["first_seen"], reverse=True)[:50]
    body = "".join(
        f"<item><title>{escape(r['company'] + ': ' + r['title'])}</title><link>{escape(r['url'])}</link>"
        f"<guid isPermaLink=\"false\">{escape(r['id'])}</guid>"
        f"<description>{escape(r['location'] or 'Location not listed')}</description>"
        f"<pubDate>{escape(rfc822(r['first_seen']))}</pubDate></item>" for r in items)
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<rss version="2.0"><channel>'
            f"<title>Job radar</title><link>{escape(link)}</link>"
            f"<description>New job postings that match my search</description><lastBuildDate>{now_rfc}</lastBuildDate>"
            f"{body}</channel></rss>\n")


def rfc822(day: str) -> str:
    d = dt.datetime.fromisoformat(day).replace(tzinfo=dt.timezone.utc)
    return d.strftime("%a, %d %b %Y 00:00:00 +0000")


def notify(new: list[dict], topic: str, server: str, link: str) -> None:
    lines = [f"{r['company']}: {r['title']} ({r['location'] or 'location not listed'})" for r in new[:10]]
    if len(new) > 10:
        lines.append(f"...and {len(new) - 10} more")
    req = urllib.request.Request(f"{server.rstrip('/')}/{topic}", data="\n".join(lines).encode("utf-8"), method="POST",
                                 headers={"Title": f"{len(new)} new job posting{'s' if len(new) != 1 else ''}",
                                          "Click": link, "Tags": "briefcase", "User-Agent": UA})
    urllib.request.urlopen(req, timeout=20).read()


# ---------------------------------------------------------------- main

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", default=str(ROOT / "radar.toml"))
    ap.add_argument("--dry-run", action="store_true", help="print the matches, write nothing, send nothing")
    ap.add_argument("--no-notify", action="store_true")
    args = ap.parse_args(argv)

    search, companies, out_cfg = load_config(Path(args.config))
    seen_path = ROOT / "data" / "seen.json"
    seen = json.loads(seen_path.read_text(encoding="utf-8")) if seen_path.exists() else {}
    now = dt.datetime.now(dt.timezone.utc)
    today = now.date().isoformat()
    res = scan(search, companies, seen, today)

    print(f"{len(companies)} boards, {len(res['open'])} open matches, {len(res['new'])} new, {len(res['failed'])} failed")
    for r in res["new"]:
        print(f"  NEW  {r['company']}: {r['title']} [{r['location']}] {r['url']}")
    for f in res["failed"]:
        print(f"  FAILED  {f['company']}: {f['error']}")
    if args.dry_run:
        for r in res["open"][:40]:
            print(f"  {r['first_seen']}  {r['company']}: {r['title']} [{r['location']}]")
        return 0

    link = out_cfg.get("link", "https://github.com/Dinusanth12/job-radar/blob/main/JOBS.md")
    seen_path.parent.mkdir(exist_ok=True)
    seen_path.write_text(json.dumps(seen, indent=1, sort_keys=True), encoding="utf-8")
    (ROOT / "JOBS.md").write_text(render_markdown(res, now.strftime("%Y-%m-%d %H:%M UTC"), today), encoding="utf-8")
    (ROOT / "feed.xml").write_text(render_rss(seen, now.strftime("%a, %d %b %Y %H:%M:%S +0000"), link), encoding="utf-8")

    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if res["new"] and topic and not args.no_notify:
        try:
            notify(res["new"], topic, os.environ.get("NTFY_SERVER", "https://ntfy.sh"), link)
        except (urllib.error.URLError, TimeoutError) as e:
            print(f"  push failed: {e}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
