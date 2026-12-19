#!/usr/bin/env python3
"""job-radar: watch company job boards and list the new postings that match you.

Reads the public job-board APIs that Greenhouse, Lever and Ashby publish for their customers' career
pages, plus the newest version of community job lists on GitHub (the big internship tables), keeps the
postings whose title, location and exclusions match the config, and writes:

  JOBS.md         every open match, newest first, with the ones first seen this week on top
  feed.xml        an RSS feed of new matches, for any feed reader
  data/seen.json  what has been seen before, so each posting is announced exactly once

Optional: set NTFY_TOPIC (and NTFY_SERVER) to get a phone push through ntfy when new matches appear.
Standard library only, so it runs on a fresh GitHub Actions runner with nothing to install.
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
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


# ---------------------------------------------------------------- community lists
# A list is a GitHub repo whose README holds a table of postings (Company | Role | Location | Link).
# It is read fresh on every run, so job-radar always works from the list's newest version: a fork
# that never goes stale, with this repo's own search, history and alerts layered on top.

def fetch_text(url: str, timeout: int = 30) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def _text(cell: str) -> str:
    cell = re.sub(r"</?br\s*/?>", ", ", cell, flags=re.I)
    cell = re.sub(r"<summary>.*?</summary>", "", cell, flags=re.I | re.S)
    cell = re.sub(r"<[^>]+>", " ", cell)
    cell = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", cell)
    cell = html.unescape(cell.replace("**", "").replace("__", ""))
    return re.sub(r"\s+", " ", cell).strip(" ,")


def _href(cell: str) -> str:
    m = re.search(r'href="(https?://[^"]+)"', cell) or re.search(r"\]\((https?://[^)\s]+)\)", cell)
    return html.unescape(m.group(1)) if m else ""


def _tables(text: str):
    """Yield (header cells, body rows) for every HTML and markdown table in the text."""
    for t in re.findall(r"<table.*?</table>", text, re.I | re.S):
        rows = [re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", r, re.I | re.S) for r in re.findall(r"<tr[^>]*>(.*?)</tr>", t, re.I | re.S)]
        rows = [r for r in rows if r]
        if rows:
            yield rows[0], rows[1:]
    block = []
    for line in text.splitlines() + [""]:
        if line.lstrip().startswith("|"):
            block.append(line.strip())
            continue
        if len(block) >= 2:
            cells = [[c.strip() for c in row.strip("|").split("|")] for row in block]
            body = [c for c in cells[1:] if not all(re.fullmatch(r":?-{2,}:?", x) for x in c if x)]
            yield cells[0], body
        block = []


COLUMNS = {"company": ("company",), "title": ("role", "position", "title"), "location": ("location",),
           "url": ("application", "link", "apply")}


def _columns(header: list[str]) -> dict | None:
    cols = {}
    for i, h in enumerate(header):
        h = _text(h).lower()
        for key, names in COLUMNS.items():
            if key not in cols and any(n in h for n in names):
                cols[key] = i
                break
    return cols if {"company", "title"} <= cols.keys() else None


def read_list(repo: str, branch: str = "HEAD", path: str = "README.md", text: str | None = None) -> list[dict]:
    text = text if text is not None else fetch_text(f"https://raw.githubusercontent.com/{repo}/{branch}/{path}")
    out, last = [], ""
    for header, rows in _tables(text):
        cols = _columns(header)
        if not cols:
            continue
        for cells in rows:
            if len(cells) <= max(cols.values()):
                continue
            raw = " ".join(cells)
            company = _text(cells[cols["company"]])
            if not company or company.startswith("\u21b3"):      # the arrow means "same company as the row above"
                company = last
            else:
                company = re.sub(r"^[^\w(]+", "", company).strip()
                last = company
            title = _text(cells[cols["title"]])
            if "\U0001f512" in raw or not title or not company:   # a lock marks a closed posting
                continue
            loc = _text(cells[cols["location"]]) if "location" in cols else ""
            url = _href(cells[cols["url"]]) if "url" in cols else _href(raw)
            key = re.sub(r"[^a-z0-9]+", "-", f"{company} {title} {loc}".lower()).strip("-")
            out.append({"id": f"list:{repo}:{key}", "title": title, "location": loc, "url": url, "posted": "", "company": company})
    return out


# ---------------------------------------------------------------- config and matching

@dataclass
class Search:
    keywords: list[str] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)
    locations: list[str] = field(default_factory=list)
    skip_marks: list[str] = field(default_factory=list)   # symbols lists put in titles, e.g. "requires U.S. citizenship"

    def __post_init__(self):
        # Whole words, with an optional plural: "intern" matches "Intern" and "Interns", not "Internal".
        word = lambda w: re.compile(r"(?<![\w-])" + re.escape(w.lower()) + r"s?(?![\w-])")
        self._kw = [word(k) for k in self.keywords]
        self._ex = [word(x) for x in self.exclude]
        self._loc = [l.lower() for l in self.locations]

    def matches(self, job: dict) -> bool:
        title, loc = job["title"].lower(), job["location"].lower()
        if any(m in job["title"] for m in self.skip_marks):
            return False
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
                    [l for l in s.get("locations", [])], [m for m in s.get("skip_marks", [])])
    companies = cfg.get("company", [])
    for c in companies:
        if c.get("ats") not in READERS:
            raise SystemExit(f"{c.get('name')}: ats must be one of {', '.join(READERS)}, got {c.get('ats')!r}")
    lists = cfg.get("list", [])
    for li in lists:
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", li.get("repo", "")):
            raise SystemExit(f"{li.get('name')}: repo must look like owner/name, got {li.get('repo')!r}")
        li["ats"] = "list"
        li.setdefault("name", li["repo"])
    return search, companies + lists, cfg.get("output", {})


def source_prefix(c: dict) -> str:
    return f"list:{c['repo']}:" if c["ats"] == "list" else f"{c['ats']}:{c['board']}:"


def read_source(c: dict) -> list[dict]:
    if c["ats"] == "list":
        return read_list(c["repo"], c.get("branch", "HEAD"), c.get("path", "README.md"))
    return READERS[c["ats"]](c["board"])


# ---------------------------------------------------------------- the scan

def scan(search: Search, companies: list[dict], seen: dict, today: str, fetch=None) -> dict:
    """Pure apart from `fetch`. Returns new, open and failed lists and updates `seen` in place."""
    first_run = not seen
    open_now, new, failed = [], [], []
    taken = set()   # (company, title) already listed this run: a board's own link beats a list's copy
    for c in companies:
        try:
            jobs = fetch(c) if fetch else read_source(c)
        except (urllib.error.URLError, TimeoutError, ValueError, KeyError) as e:
            failed.append({"company": c["name"], "error": str(e)[:120]})
            continue
        prefix = source_prefix(c)
        # A source with nothing recorded yet (first run, or a company or list just added to the config)
        # records a silent baseline, so adding a 2,000-row list never fires 2,000 alerts.
        baseline = not any(k.startswith(prefix) for k in seen)
        live, mine = set(), set()
        for j in jobs:
            if j["id"] in live or not search.matches(j):
                continue
            j = {**j, "company": j.get("company") or c["name"]}
            dup = (j["company"].lower(), j["title"].lower())
            if dup in taken and j["id"] not in seen:   # an earlier source already lists this role
                continue
            mine.add(dup)
            live.add(j["id"])
            rec = seen.get(j["id"])
            if rec is None:
                rec = seen[j["id"]] = {**j, "first_seen": today, "open": True}
                if not baseline:
                    new.append(rec)
            else:
                rec.update({k: j[k] for k in ("title", "location", "url")}, open=True)
                rec.pop("closed", None)
            open_now.append(rec)
        taken |= mine
        # A posting that left a board we read successfully has closed.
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
    # radar.local.toml wins when present: a copy that syncs code from upstream keeps its own search there,
    # in a file upstream never touches, so updates never conflict with it.
    local = ROOT / "radar.local.toml"
    ap.add_argument("--config", default=str(local if local.exists() else ROOT / "radar.toml"))
    ap.add_argument("--dry-run", action="store_true", help="print the matches, write nothing, send nothing")
    ap.add_argument("--no-notify", action="store_true")
    args = ap.parse_args(argv)

    search, companies, out_cfg = load_config(Path(args.config))
    out_dir = (ROOT / out_cfg.get("dir", ".")).resolve()
    seen_path = out_dir / "data" / "seen.json"
    seen = json.loads(seen_path.read_text(encoding="utf-8")) if seen_path.exists() else {}
    now = dt.datetime.now(dt.timezone.utc)
    today = now.date().isoformat()
    res = scan(search, companies, seen, today)

    print(f"{len(companies)} sources, {len(res['open'])} open matches, {len(res['new'])} new, {len(res['failed'])} failed")
    for r in res["new"]:
        print(f"  NEW  {r['company']}: {r['title']} [{r['location']}] {r['url']}")
    for f in res["failed"]:
        print(f"  FAILED  {f['company']}: {f['error']}")
    if args.dry_run:
        for r in res["open"][:40]:
            print(f"  {r['first_seen']}  {r['company']}: {r['title']} [{r['location']}]")
        return 0

    link = out_cfg.get("link", "https://github.com/Dinusanth12/job-radar/blob/main/JOBS.md")
    seen_path.parent.mkdir(parents=True, exist_ok=True)
    seen_path.write_text(json.dumps(seen, indent=1, sort_keys=True), encoding="utf-8")
    (out_dir / "JOBS.md").write_text(render_markdown(res, now.strftime("%Y-%m-%d %H:%M UTC"), today), encoding="utf-8")
    (out_dir / "feed.xml").write_text(render_rss(seen, now.strftime("%a, %d %b %Y %H:%M:%S +0000"), link), encoding="utf-8")

    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if res["new"] and topic and not args.no_notify:
        try:
            notify(res["new"], topic, os.environ.get("NTFY_SERVER", "https://ntfy.sh"), link)
        except (urllib.error.URLError, TimeoutError) as e:
            print(f"  push failed: {e}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
