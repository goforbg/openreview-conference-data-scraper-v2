# OpenReview Conference Scraper (API v2)

Fast, scriptable API to extract conference metadata from OpenReview using the v2 client.

Discovers venue instances like `ICLR.cc/2025/Conference`

Returns clean fields: `name`, `short_name`, `year`, `website` (URL), `emails` (list)

## Two Discovery Modes

- **roots** — iterate official venue roots (from venues group) and probe `/<YEAR>/Conference`
- **groups** — iterate actual groups by prefix bucket and filter hits (guaranteed hits per page)

Built for automation (n8n/Clay/Make) and bulk exports.

## Table of Contents

- [Quick Start](#quick-start)
- [Why Two Modes?](#why-two-modes)
- [API](#api)
- [Examples](#examples)
- [Fields Returned](#fields-returned)
- [Install / Requirements](#install--requirements)
- [Deployment Notes](#deployment-notes)
- [Troubleshooting](#troubleshooting)
- [FAQ](#faq)
- [License](#license)

## Quick Start

### Clone & Install

```bash
pip install -r requirements.txt
```

### Run Dev Server

```bash
python app.py
# or: LOGLEVEL=DEBUG python app.py
```

### Sanity Checks

```bash
curl http://localhost:5000/health
curl http://localhost:5000/debug/ping
```

### Fetch 2025 (Groups Mode, Prefix "A")

```bash
curl "http://localhost:5000/conferences/year/2025?mode=groups&prefix=A&offset=0&page_size=500"
```

### CSV for Full Year (Roots Scan)

```bash
curl -L "http://localhost:5000/conferences/year/2025/csv" -o openreview_conferences_2025.csv
```

## Why Two Modes?

### Roots Mode
Iterates the canonical venue roots (from venues) and probes `/<YEAR>/Conference`.

**Pros:** canonical, fewer total API results to walk.

**Cons:** many roots won't exist for a given year → early pages can have 0 hits; slower if you want results immediately.

### Groups Mode
Iterates actual groups via `get_groups(prefix=...)` and filters those that end in `/<YEAR>/Conference`.

**Pros:** returns existing groups only → you get hits on page 1. Easy to parallelize by prefix.

**Cons:** API v2 requires a non-empty prefix; you must iterate `0-9`, `A-Z` (and optionally `a-z`).

**Use cases:**
- Use **groups** when you want predictably non-empty pages (best for n8n loops)
- Use **roots** when you want the official sweep (and for the full-year CSV)

## API

### `GET /health`
Service heartbeat.

### `GET /debug/ping`
Quick reachability test against a known group (`ICLR.cc/2025/Conference`). Useful to confirm network / client.

### `GET /conferences/year/<year>`
Get conference metadata for a year.

**Query params:**

| Mode | Parameter | Description | Default |
|------|-----------|-------------|---------|
| Both | `mode` | `roots` (default) \| `groups` | `roots` |
| roots | `offset` | slice offset over venue roots | `0` |
| roots | `batch_size` | number of roots to check this page | `200` |
| roots | `debug` | log hits/misses per root (verbose) | `0` |
| groups | `prefix` | 1+ character bucket (e.g., `A`, `N`, `2`) | **required** |
| groups | `offset` | page offset within this bucket | `0` |
| groups | `page_size` | items per page | `500` |

#### Response (Roots Mode)

```json
{
  "status": "success",
  "request_id": "abcd1234",
  "year": 2025,
  "mode": "roots",
  "total_matches_in_chunk": 7,
  "data": [ /* conference objects */ ],
  "paging": {
    "total_roots": 2918,
    "scanned_range": [0, 200],
    "next_offset": 200,
    "has_more": true,
    "batch_size": 200,
    "stats": {"slow_calls": 3, "errors": 180, "seconds": 5.23}
  }
}
```

#### Response (Groups Mode)

```json
{
  "status": "success",
  "request_id": "abcd1234",
  "year": 2025,
  "mode": "groups",
  "prefix": "A",
  "total_matches_in_chunk": 4,
  "data": [ /* conference objects */ ],
  "paging": {
    "scanned_range": [500, 1000],
    "next_offset": 1000,
    "has_more": true,
    "page_size": 500,
    "returned_groups_in_page": 500
  }
}
```

### `GET /conferences/years?y=2024&y=2025`
Multi-year version (roots pagination). Same pagination params as `mode=roots`.

### `GET /conference/<group_id>`
Fetch a single conference by full group id, e.g.:

```
/conference/ICLR.cc/2025/Conference
```

### `GET /conferences/year/<year>/csv`
Exports a full-year CSV by scanning all venue roots (no pagination on this endpoint).

**Columns:** `conference_id`, `conference_name`, `conference_short_name`, `year`, `website`, `emails`

## Examples

### First 200 Venue Roots for 2026

```bash
GET /conferences/year/2026?mode=roots&offset=0&batch_size=200
```

### Next Slice of Venue Roots

```bash
GET /conferences/year/2026?mode=roots&offset=200&batch_size=200
```

### Groups Mode (Bucket A), First Page

```bash
GET /conferences/year/2025?mode=groups&prefix=A&offset=0&page_size=500
```

### Groups Mode (Bucket A), Next Page

```bash
GET /conferences/year/2025?mode=groups&prefix=A&offset=500&page_size=500
```

**Loop buckets client-side:** iterate prefix over `0-9A-Z` (and `a-z` if you want).

## Fields Returned

Each conference object:

```json
{
  "conference_id": "ICLR.cc/2025/Conference",
  "conference_name": "International Conference on Learning Representations",
  "conference_short_name": "ICLR",
  "year": 2025,
  "website": "https://iclr.cc",
  "emails": ["contact@iclr.cc"]
}
```

### Extraction Rules

| Field | Source | Fallback |
|-------|--------|----------|
| `name` | `content.title.value` → `displayname` → group id | - |
| `short_name` | acronym from name | domain (ICLR.cc → ICLR) |
| `year` | parsed from group id (`/.../<YYYY>/...`) | - |
| `website` | `content.website.value` if URL-like | first URL from `content.instructions.value` → `group.web` if URL |
| `emails` | `content.contact.value` (string/list) or `group.contact` → regex for emails → unique list | - |

## Install / Requirements

**requirements.txt:**
```
flask==3.0.3
flask-cors==4.0.1
openreview-py==1.29.3
pandas==2.2.2
gunicorn==22.0.0
```

Uses API v2: `openreview.api.OpenReviewClient` with `baseurl=https://api2.openreview.net`.

**Auth:** Not required for public reads. If you need private data, pass username and password to the client in `OpenReviewConferenceScraper`.

## Deployment Notes

### Long Requests
If you plan to scan a lot, increase timeouts.

- **gunicorn:** `--timeout 900 --graceful-timeout 900`
- **nginx:** `proxy_read_timeout 900; send_timeout 900;`
- **clients (n8n/Axios/curl):** set high request timeouts

### Concurrency
You can run multiple groups-mode requests in parallel across different prefix buckets.

### Caching
The app caches the venues root list in memory; add disk caching if you run very large scans repeatedly.

## Troubleshooting

### `400 ValidationError: prefix must NOT have fewer than 1 characters`
You called `mode=groups` without a prefix. Add `?prefix=A` (or any 1+ char).

### Zero Results in First Page (Roots Mode)
Normal. Early venue roots may not have that year. Keep paging or use groups mode for hits-first.

### Website Shows Webfield JS
Fixed. We now read `content.website.value` and ignore Webfield blobs. You'll get a valid URL or `null`.

### Hanging / Very Slow
Use groups mode with page sizes like 500, and run multiple buckets in parallel (A, B, C, …). Keep `LOGLEVEL=DEBUG` for visibility.

### Missing Emails/Website
Many venues don't populate those fields. Output will contain `emails: []` or `website: null`. That's correct.

## FAQ

### Do I need an API key?
No. Public group reads are open. For private objects, pass username/password into the client.

### What years are supported?
Any year present in group ids like `…/2024/Conference`, `…/2025/Conference`, etc.

### Can I include workshops/symposia?
Right now we match `/<YEAR>/Conference`. You can extend the filter easily to include `/Symposium`, `/Annual_Meeting`, etc.

### Can you give me a single endpoint that returns everything?
You can call `mode=groups` per prefix (`0-9A-Z`) and merge results. If you want server-side orchestration + polling, add a "start job / poll / download" pattern.

## License

MIT — do whatever you want, no warranty.

---

**Author's note:** If you want me to ship a Dockerfile, a Procfile for Render/Heroku, or an n8n blueprint (HTTP Request → Loop → Merge → Write File), say the word and I'll drop them in.