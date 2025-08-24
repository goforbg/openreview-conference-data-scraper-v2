from flask import Flask, jsonify, request, send_file
from flask_cors import CORS
from datetime import datetime
import io, re, logging, time, uuid, os
from typing import Dict, List, Optional, Iterable

import openreview
import pandas as pd

# =============== Logging setup ===============
LOG_LEVEL = os.getenv("LOGLEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s"
)
log = logging.getLogger("openreview-app")

EMAIL_RE = re.compile(r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b')


# =============== Helper functions ===============
def _take_content_value(g, key: str):
    try:
        c = getattr(g, "content", None)
        if isinstance(c, dict) and key in c and isinstance(c[key], dict):
            return c[key].get("value")
    except Exception:
        pass
    return None


def _looks_like_url(s: Optional[str]) -> bool:
    if not s or not isinstance(s, str):
        return False
    s = s.strip()
    return s.startswith("http://") or s.startswith("https://")


def _is_webfield_blob(s: Optional[str]) -> bool:
    if not s or not isinstance(s, str):
        return False
    # crude but effective: most webfields start with comment or `return { component: 'VenueHomepage' ... }`
    return "Webfield component" in s or "component: 'VenueHomepage'" in s or "return {" in s


class OpenReviewConferenceScraper:
    """
    Scraper over OpenReview API v2 for discovering '/<YEAR>/Conference' groups.
    Supports:
      - 'roots' scan: iterate venue roots from the 'venues' group.
      - 'groups' scan: iterate all groups (paginated) and filter matches.
    """
    def __init__(self, baseurl: str = "https://api2.openreview.net",
                 username: Optional[str] = None, password: Optional[str] = None):
        # API v2 client
        self.client = openreview.api.OpenReviewClient(
            baseurl=baseurl,
            username=username,
            password=password
        )
        self.log = logging.getLogger("openreview-scraper")
        self._venue_roots_cache: Optional[List[str]] = None

    # ---------- Low-level timed calls ----------
    def _get_group_timed(self, gid: str):
        t0 = time.perf_counter()
        try:
            g = self.client.get_group(gid)
            dt = (time.perf_counter() - t0) * 1000.0
            if dt > 1500:
                self.log.warning(f"SLOW get_group {gid} took {dt:.0f} ms")
            else:
                self.log.debug(f"get_group {gid} took {dt:.0f} ms")
            return g, dt, None
        except Exception as e:
            dt = (time.perf_counter() - t0) * 1000.0
            self.log.debug(f"MISS get_group {gid} failed in {dt:.0f} ms: {e}")
            return None, dt, e

    def _get_groups_page(self, prefix: str, limit: int = 500, offset: int = 0):
        if not prefix:
            raise ValueError("prefix is required for API v2 get_groups")
        t0 = time.perf_counter()
        groups = self.client.get_groups(prefix=prefix, limit=limit, offset=offset)
        dt = (time.perf_counter() - t0) * 1000.0
        self.log.info(f"get_groups prefix='{prefix}' limit={limit} offset={offset} -> {len(groups)} in {dt:.0f} ms")
        return groups

    # ---------- Core discovery ----------
    def list_venue_roots(self) -> List[str]:
        """Return venue roots from the canonical 'venues' group."""
        if self._venue_roots_cache is not None:
            return self._venue_roots_cache

        self.log.info("Loading venue roots from 'venues' group…")
        venues_group, _, err = self._get_group_timed("venues")
        if err:
            raise RuntimeError(f"Failed to load 'venues' group: {err}")
        roots = list(getattr(venues_group, "members", []) or [])
        self._venue_roots_cache = roots
        self.log.info(f"Loaded {len(roots)} venue roots")
        return roots

    # ----- Full scan (used by CSV) -----
    def list_conference_groups_for_years(self, years: Iterable[int]) -> List[str]:
        """
        Full scan via roots: for each root and each year, try '<root>/<year>/Conference'.
        Returns only existing group IDs.
        """
        result = []
        roots = self.list_venue_roots()
        self.log.info(f"Scanning ALL roots ({len(roots)}) for years={list(years)}")
        checked, found = 0, 0
        t_start = time.perf_counter()
        for root in roots:
            for year in years:
                gid = f"{root}/{year}/Conference"
                g, _, _ = self._get_group_timed(gid)
                checked += 1
                if g is not None:
                    result.append(gid)
                    found += 1
                if checked % 200 == 0:
                    self.log.info(f"Progress: checked={checked}, found={found}, elapsed={(time.perf_counter()-t_start):.1f}s")
        self.log.info(f"Finished full scan: checked={checked}, found={found}, elapsed={(time.perf_counter()-t_start):.1f}s")
        return result

    def list_conference_groups_by_year(self, year: int) -> List[str]:
        return self.list_conference_groups_for_years([year])

    def list_conference_groups_for_years_chunk(self, years: Iterable[int], offset: int, batch_size: int, verbose: bool = False):
        """Paginated version of list_conference_groups_for_years for the Flask API."""
        roots = self.list_venue_roots()
        total = len(roots)
        start = max(0, int(offset))
        end = min(total, start + max(1, int(batch_size)))

        self.log.info(f"[roots-chunk] years={list(years)} slice=[{start}:{end}) of {total} roots")
        matches: List[str] = []
        slow_calls = 0
        errs = 0
        t0 = time.perf_counter()

        for idx, root in enumerate(roots[start:end], start=start):
            for year in years:
                gid = f"{root}/{year}/Conference"
                g, dt, err = self._get_group_timed(gid)
                if dt > 1500:
                    slow_calls += 1
                if err:
                    errs += 1
                    if verbose:
                        self.log.debug(f"[{idx}] miss {gid} ({dt:.0f} ms): {err}")
                else:
                    matches.append(gid)
                    if verbose:
                        self.log.info(f"[{idx}] hit  {gid} ({dt:.0f} ms)")

            if (idx - start + 1) % 100 == 0:
                done = idx - start + 1
                self.log.info(f"[roots-chunk] progress {done}/{end-start}; hits={len(matches)} slow={slow_calls} errs={errs}")

        elapsed = time.perf_counter() - t0
        self.log.info(f"[roots-chunk] done slice=[{start}:{end}) hits={len(matches)} slow={slow_calls} errs={errs} in {elapsed:.2f}s")

        next_offset = end if end < total else None
        has_more = next_offset is not None
        return {
            "matches": matches,
            "total_roots": total,
            "scanned_range": [start, end],
            "next_offset": next_offset,
            "has_more": has_more,
            "stats": {"slow_calls": slow_calls, "errors": errs, "seconds": elapsed}
        }

    # ----- Paginated over venue roots -----
    def list_conference_groups_by_year_chunk(self, year: int, offset: int, batch_size: int, verbose: bool = False):
        roots = self.list_venue_roots()
        total = len(roots)
        start = max(0, int(offset))
        end = min(total, start + max(1, int(batch_size)))

        self.log.info(f"[roots-chunk] year={year} slice=[{start}:{end}) of {total} roots")
        matches: List[str] = []
        slow_calls = 0
        errs = 0
        t0 = time.perf_counter()

        for idx, root in enumerate(roots[start:end], start=start):
            gid = f"{root}/{year}/Conference"
            g, dt, err = self._get_group_timed(gid)
            if dt > 1500:
                slow_calls += 1
            if err:
                errs += 1
                if verbose:
                    self.log.debug(f"[{idx}] miss {gid} ({dt:.0f} ms): {err}")
            else:
                matches.append(gid)
                if verbose:
                    self.log.info(f"[{idx}] hit  {gid} ({dt:.0f} ms)")
            if (idx - start + 1) % 100 == 0:
                done = idx - start + 1
                self.log.info(f"[roots-chunk] progress {done}/{end-start}; hits={len(matches)} slow={slow_calls} errs={errs}")

        elapsed = time.perf_counter() - t0
        self.log.info(f"[roots-chunk] done slice=[{start}:{end}) hits={len(matches)} slow={slow_calls} errs={errs} in {elapsed:.2f}s")

        next_offset = end if end < total else None
        has_more = next_offset is not None
        return {
            "matches": matches,
            "total_roots": total,
            "scanned_range": [start, end],
            "next_offset": next_offset,
            "has_more": has_more,
            "stats": {"slow_calls": slow_calls, "errors": errs, "seconds": elapsed}
        }

    # ----- Paginated over ALL groups (hits-first) -----
    def find_conferences_by_scanning_groups(self, year: int, prefix: str, offset: int, page_size: int):
        """
        Iterate over groups starting with 'prefix' (required by API v2) and
        return those that end with '/<year>/Conference'.
        """
        groups = self._get_groups_page(prefix=prefix, limit=page_size, offset=offset)
        matches = [g.id for g in groups if g.id.endswith(f"/{year}/Conference")]
        total_in_page = len(groups)
        next_offset = offset + page_size if total_in_page == page_size else None
        return {
            "matches": matches,
            "scanned_range": [offset, offset + total_in_page],
            "next_offset": next_offset,
            "has_more": next_offset is not None,
            "page_size": page_size,
            "returned_groups_in_page": total_in_page,
            "prefix": prefix
        }

    # ---------- Extraction ----------
    @staticmethod
    def _short_name(root: str, displayname: Optional[str]) -> str:
        if displayname and len(displayname) <= 12:
            tok = re.sub(r'[^A-Za-z0-9]', '', displayname).upper()
            if 2 <= len(tok) <= 12:
                return tok
        return (root.split('.')[0]).upper()

    @staticmethod
    def _find_emails(value) -> List[str]:
        if not value:
            return []
        if isinstance(value, list):
            blob = " ".join([str(v) for v in value])
        else:
            blob = str(value)
        return sorted(set(EMAIL_RE.findall(blob)))

    @staticmethod
    def _year_from_group_id(group_id: str) -> Optional[int]:
        m = re.search(r'/(\d{4})/', group_id)
        return int(m.group(1)) if m else None

    def get_conference_metadata(self, conference_group_id: str) -> Dict:
        g, _, err = self._get_group_timed(conference_group_id)
        if err:
            raise err

        root = conference_group_id.split('/')[0]
        # Prefer content.title over displayname over id
        title_from_content = _take_content_value(g, "title")
        displayname = getattr(g, "displayname", None)
        name = title_from_content or displayname or conference_group_id

        # Contacts: prefer content.contact.value; fallback to group.contact
        contact_val = _take_content_value(g, "contact")
        raw_contact = contact_val if contact_val else getattr(g, "contact", None)

        # Emails from contact field(s)
        emails = self._find_emails(raw_contact)

        # Website: prefer content.website.value if it looks like a URL
        website_from_content = _take_content_value(g, "website")
        website = website_from_content if _looks_like_url(website_from_content) else None

        # Fallbacks: instructions sometimes embeds a URL
        if not website:
            instr = _take_content_value(g, "instructions")
            if isinstance(instr, str):
                # try to pull the first URL from instructions blob
                m = re.search(r'(https?://[^\s)"]+)', instr)
                if m:
                    website = m.group(1)

        # Last resort: group.web only if it's an actual URL (avoid webfield JS)
        if not website:
            webfield = getattr(g, "web", None)
            if isinstance(webfield, str) and _looks_like_url(webfield) and not _is_webfield_blob(webfield):
                website = webfield

        year = self._year_from_group_id(conference_group_id)

        return {
            "conference_id": conference_group_id,
            "conference_name": name,
            "conference_short_name": self._short_name(root, name),
            "year": year,
            "website": website,          # now a real URL or None
            "emails": emails             # list[str]
        }

    def get_many(self, conference_group_ids: List[str]) -> pd.DataFrame:
        rows = []
        t0 = time.perf_counter()
        for i, gid in enumerate(conference_group_ids, start=1):
            try:
                rows.append(self.get_conference_metadata(gid))
            except Exception as e:
                self.log.warning(f"Failed {gid}: {e}")
                rows.append({
                    "conference_id": gid,
                    "conference_name": None,
                    "conference_short_name": None,
                    "year": None,
                    "website": None,
                    "emails": []
                })
            if i % 50 == 0:
                self.log.info(f"get_many progress {i}/{len(conference_group_ids)} in {(time.perf_counter()-t0):.1f}s")
        self.log.info(f"get_many finished {len(conference_group_ids)} in {(time.perf_counter()-t0):.1f}s")
        return pd.DataFrame(rows)


# =============== Flask API ===============
app = Flask(__name__)
CORS(app)

scraper = OpenReviewConferenceScraper()


def _reqid() -> str:
    return uuid.uuid4().hex[:8]


@app.get("/health")
def health():
    return jsonify({"status": "ok", "ts": datetime.utcnow().isoformat() + "Z"})


@app.get("/debug/ping")
def ping():
    rid = _reqid()
    log.info(f"[{rid}] /debug/ping")
    try:
        g, dt, err = scraper._get_group_timed("ICLR.cc/2025/Conference")
        return jsonify({
            "status": "ok",
            "checked": "ICLR.cc/2025/Conference",
            "ms": dt,
            "found": err is None
        })
    except Exception as e:
        return jsonify({"status": "error", "error": str(e)}), 500


@app.get("/")
def home():
    return jsonify({
        "message": "OpenReview Conference Scraper API",
        "version": "2.4",
        "endpoints": {
            "/health": "GET - service status",
            "/debug/ping": "GET - quick API reachability",
            "/conferences/year/<year>": "GET - JSON of that year's venues (supports pagination; modes: roots|groups)",
            "/conferences/years?y=2024&y=2025": "GET - JSON for multiple years (roots pagination)",
            "/conference/<path:group_id>": "GET - Single conference by group id",
            "/conferences/year/<year>/csv": "GET - CSV download (full roots scan)",
        },
        "pagination": {
            "params": [
                "mode (roots|groups; default roots)",
                "offset (default 0)",
                "batch_size (roots mode; default 200)",
                "page_size (groups mode; default 500)",
                "debug=1 to log per-root hits/misses in roots mode"
            ],
            "notes": [
                "roots mode iterates venue roots and checks existence; early slices can be 0 hits.",
                "groups mode iterates actual groups and filters '/<year>/Conference'; usually returns hits each page."
            ]
        }
    })


@app.get("/conferences/year/<int:year>")
def by_year(year: int):
    rid = _reqid()
    mode = request.args.get("mode", default="roots")
    offset = request.args.get("offset", default=0, type=int)

    if mode == "groups":
        page_size = request.args.get("page_size", default=500, type=int)
        prefix = request.args.get("prefix", default=None, type=str)
        if not prefix:
            return jsonify({
                "status": "error",
                "message": "mode=groups requires ?prefix=<nonempty>, e.g. A or N or 2"
            }), 400

        log.info(f"[{rid}] /conferences/year/{year}?mode=groups&prefix={prefix}&offset={offset}&page_size={page_size}")
        page = scraper.find_conferences_by_scanning_groups(year, prefix=prefix, offset=offset, page_size=page_size)
        df = scraper.get_many(page["matches"])
        data = df.to_dict(orient="records")
        return jsonify({
            "status": "success",
            "request_id": rid,
            "year": year,
            "mode": "groups",
            "prefix": prefix,
            "total_matches_in_chunk": len(data),
            "data": data,
            "paging": {
                "scanned_range": page["scanned_range"],
                "next_offset": page["next_offset"],
                "has_more": page["has_more"],
                "page_size": page_size,
                "returned_groups_in_page": page["returned_groups_in_page"]
            }
        })


    # default: roots mode
    batch_size = request.args.get("batch_size", default=200, type=int)
    debug_roots = request.args.get("debug", default="0") == "1"
    log.info(f"[{rid}] /conferences/year/{year}?mode=roots&offset={offset}&batch_size={batch_size}&debug={debug_roots}")
    page = scraper.list_conference_groups_by_year_chunk(year, offset, batch_size, verbose=debug_roots)
    df = scraper.get_many(page["matches"])
    data = df.to_dict(orient="records")
    return jsonify({
        "status": "success",
        "request_id": rid,
        "year": year,
        "mode": "roots",
        "total_matches_in_chunk": len(data),
        "data": data,
        "paging": {
            "total_roots": page["total_roots"],
            "scanned_range": page["scanned_range"],
            "next_offset": page["next_offset"],
            "has_more": page["has_more"],
            "batch_size": batch_size,
            "stats": page.get("stats", {})
        }
    })


@app.get("/conferences/years")
def by_years():
    rid = _reqid()
    years = request.args.getlist("y", type=int)
    if not years:
        return jsonify({"status": "error", "message": "Provide one or more ?y=YYYY params"}), 400

    offset = request.args.get("offset", default=0, type=int)
    batch_size = request.args.get("batch_size", default=200, type=int)
    verbose = request.args.get("debug", default="0") == "1"

    log.info(f"[{rid}] /conferences/years?y={years}&offset={offset}&batch_size={batch_size}&debug={verbose}")
    page = scraper.list_conference_groups_for_years_chunk(years, offset, batch_size, verbose=verbose)
    df = scraper.get_many(page["matches"])
    data = df.to_dict(orient="records")
    return jsonify({
        "status": "success",
        "request_id": rid,
        "years": years,
        "total_matches_in_chunk": len(data),
        "data": data,
        "paging": {
            "total_roots": page["total_roots"],
            "scanned_range": page["scanned_range"],
            "next_offset": page["next_offset"],
            "has_more": page["has_more"],
            "batch_size": batch_size,
            "stats": page["stats"],
        }
    })


@app.get("/conference/<path:group_id>")
def one(group_id: str):
    rid = _reqid()
    log.info(f"[{rid}] /conference/{group_id}")
    meta = scraper.get_conference_metadata(group_id)
    return jsonify({"status": "success", "request_id": rid, "data": meta})


@app.get("/conferences/year/<int:year>/csv")
def csv_year(year: int):
    rid = _reqid()
    log.info(f"[{rid}] /conferences/year/{year}/csv (full roots scan)")
    gids = scraper.list_conference_groups_by_year(year)
    if not gids:
        return "No conferences found", 404
    df = scraper.get_many(gids)
    if "emails" in df.columns:
        df["emails"] = df["emails"].apply(lambda xs: "; ".join(xs or []))
    out = io.StringIO()
    df.sort_values(["conference_short_name", "year"]).to_csv(out, index=False)
    out.seek(0)
    return send_file(io.BytesIO(out.getvalue().encode()),
                     mimetype="text/csv",
                     as_attachment=True,
                     download_name=f"openreview_conferences_{year}.csv")


if __name__ == "__main__":
    # For dev: set LOGLEVEL=DEBUG for more noise
    app.run(host="0.0.0.0", port=5000, debug=True)
