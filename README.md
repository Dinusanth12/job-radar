# job-radar

[![ci](https://github.com/Dinusanth12/job-radar/actions/workflows/ci.yml/badge.svg)](https://github.com/Dinusanth12/job-radar/actions/workflows/ci.yml)
[![radar](https://github.com/Dinusanth12/job-radar/actions/workflows/radar.yml/badge.svg)](https://github.com/Dinusanth12/job-radar/actions/workflows/radar.yml)

Watches the career pages of the companies you care about, plus the big community internship lists on GitHub, and tells you the moment a matching job goes up. It runs on GitHub Actions every six hours, so it keeps working when your laptop is off, and it costs nothing.

**[See the current list: JOBS.md](JOBS.md)** · [RSS feed](feed.xml)

## What it does

1. Reads each company's public job board. Greenhouse, Lever and Ashby publish these for career pages, and most tech and trading firms use one of the three.
2. Reads the newest version of community lists such as [SimplifyJobs/Summer2027-Internships](https://github.com/SimplifyJobs/Summer2027-Internships) on every run. You get their updates within hours, with your own filters, history and alerts on top, and no fork to keep in sync.
3. Keeps the postings whose title, location and exclusions match your search in [radar.toml](radar.toml).
4. Writes [JOBS.md](JOBS.md) with every open match, the ones first seen this week on top, plus an RSS feed.
5. Remembers what it has already seen, so each posting is announced once, and notes when a posting comes down.
6. Optionally pushes new matches to your phone through [ntfy](https://ntfy.sh).

## Use it for your own search

1. Fork this repository.
2. Edit [radar.toml](radar.toml): your keywords, the words to skip, the locations you want, and the companies to watch.
3. Delete `data/seen.json`, `JOBS.md` and `feed.xml` so your first run starts fresh.
4. In the Actions tab, enable workflows, then run **radar** once by hand.

For phone alerts, install the ntfy app, subscribe to a topic name only you know, and add that name as a repository secret called `NTFY_TOPIC`.

### Keep your copy up to date

Your copy can pull improvements from this repository every Monday without touching your search:

1. Put your search in `radar.local.toml` instead of `radar.toml` (same format; it wins when present). Set `dir` under `[output]` if you want your results in their own folder.
2. Add a repository variable `UPSTREAM_REPO` with the value `Dinusanth12/job-radar`.

The **sync** workflow then copies the newest code, runs the tests, and only keeps the update if they pass. Your config, results and workflow files are never overwritten. A private copy works the same way, which keeps your search private.

### Adding a community list

Any GitHub repo whose README has a table with Company, Role and Location columns works:

```toml
[[list]]
name = "Summer 2027 internships (vanshb03)"
repo = "vanshb03/Summer2027-Internships"
```

A newly added list or company records what is already there without announcing it, so alerts only cover postings that appear after you add it. When a board and a list both carry the same role, the board's direct link is kept. Titles carrying a symbol in `skip_marks` (for example the lists' mark for "requires U.S. citizenship") are dropped.

### Finding a company's board name

Open the company's careers page and look at where the job links go:

| Link looks like | ats | board |
|---|---|---|
| `boards.greenhouse.io/acme` or `job-boards.greenhouse.io/acme` | greenhouse | acme |
| `jobs.lever.co/acme` | lever | acme |
| `jobs.ashbyhq.com/acme` | ashby | acme |

## Run it on your computer

Python 3.11 or newer, nothing to install.

```
python radar.py --dry-run     # show what matches, change nothing
python radar.py               # update JOBS.md, feed.xml and data/seen.json
python -m pytest -q           # run the tests (needs pytest)
```

## How matching works

- A keyword must appear in the title as a whole word. `intern` matches "Intern" and "Interns" but not "Internal Audit".
- Any word in `exclude` drops the posting, so "Senior" or "Manager" roles never show up.
- A location matches if it contains any entry in `locations`. An empty list accepts everywhere.

## Good to know

- The first run records every current match as a starting point and announces nothing. Alerts begin on the second run.
- A board that fails to load is listed at the bottom of JOBS.md and never marks its postings as closed.
- It asks each board once per run, four times a day, which is lighter than one person refreshing a careers page.
- GitHub pauses scheduled workflows in repositories with no activity for 60 days. The results commit counts as activity, but if a quiet stretch pauses it, re-enable it in the Actions tab.

## License

MIT
