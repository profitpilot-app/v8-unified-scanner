"""Exhaustive SEC 8-K/6-K enumeration via EDGAR (Dec 21, 2026).

Proof-poll gap: the 6:33-6:48 AM CT window check examined 5 filings
and missed KNOP's 6-K; completeness was not proven. This module
enumerates the EDGAR current-filings feed (getcurrent) page by page
for 8-K and 6-K in a time window instead of sampling search results.

Honest limits:
- EDGAR getcurrent returns the most recent ~100 filings per page;
  enumeration walks pages until filings predate the window or a page
  cap is hit. Hitting the cap = incomplete, labeled, never implied
  exhaustive.
- Rate limit: SEC fair access is 10 req/s; we self-limit to ~5/s
  with a declared User-Agent. No key, no spend.
- Filing acceptance timestamps are ET; windows here are epoch.
"""
import asyncio
import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
CT = ZoneInfo("America/Chicago")
FEED = "https://www.sec.gov/cgi-bin/browse-edgar"
USER_AGENT = "v8-unified-scanner alerts-only research dannyinhouston@yahoo.com"
MIN_INTERVAL = 0.2  # ~5 req/s, under SEC 10/s fair-access limit
PAGE_SIZE = 100
MAX_PAGES = 20  # 2,000 filings per form type; cap hit = incomplete

_ENTRY = re.compile(r"<entry>(.*?)</entry>", re.S)
_TITLE = re.compile(r"<title>(.*?)</title>", re.S)
_UPDATED = re.compile(r"<updated>(.*?)</updated>", re.S)
_LINK = re.compile(r'<link[^>]+href="([^"]+)"')
_CIK = re.compile(r"\((\d{7,10})\)")


def parse_feed(xml):
    """Parse one getcurrent Atom page into filing dicts."""
    filings = []
    for entry in _ENTRY.findall(xml or ""):
        title = (_TITLE.search(entry) or [None, ""])[1].strip()
        updated = (_UPDATED.search(entry) or [None, ""])[1].strip()
        link = (_LINK.search(entry) or [None, None])[1]
        try:
            ts = datetime.fromisoformat(
                updated.replace("Z", "+00:00")).timestamp()
        except ValueError:
            continue
        # Title shape: "8-K - COMPANY NAME (0001234567) (Filer)"
        form = title.split(" - ")[0].strip() if " - " in title else ""
        cik = (_CIK.search(title) or [None, None])[1]
        filings.append({"form": form, "title": title, "cik": cik,
                        "accepted_epoch": ts,
                        "accepted_ct": datetime.fromtimestamp(
                            ts, CT).isoformat(),
                        "url": link})
    return filings


async def _get(client, params, pace):
    wait = pace["next"] - time.monotonic()
    if wait > 0:
        await asyncio.sleep(wait)
    pace["next"] = time.monotonic() + MIN_INTERVAL
    response = await client.get(
        FEED, params=params, headers={"User-Agent": USER_AGENT})
    response.raise_for_status()
    return response.text


async def enumerate_filings(client, start_epoch, end_epoch,
                            forms=("8-K", "6-K"), max_pages=MAX_PAGES):
    """All 8-K/6-K accepted in [start, end], or an honest gap label.

    Returns {filings, count_by_form, complete, pages_fetched, gaps}.
    complete=False when a page cap or fetch error stops enumeration
    before the window start is reached.
    """
    pace = {"next": 0.0}
    filings, gaps, pages = [], [], 0
    complete = True
    for form in forms:
        reached_start = False
        for page in range(max_pages):
            params = {"action": "getcurrent", "type": form,
                      "company": "", "dateb": "", "owner": "include",
                      "count": PAGE_SIZE, "start": page * PAGE_SIZE,
                      "output": "atom"}
            try:
                xml = await _get(client, params, pace)
            except Exception as exc:  # labeled gap, never silent
                gaps.append(f"{form} page {page}: {type(exc).__name__}")
                complete = False
                break
            pages += 1
            batch = parse_feed(xml)
            if not batch:
                reached_start = True
                break
            for filing in batch:
                if start_epoch <= filing["accepted_epoch"] <= end_epoch:
                    filings.append(filing)
            if min(f["accepted_epoch"] for f in batch) < start_epoch:
                reached_start = True
                break
        if not reached_start:
            complete = False
            gaps.append(f"{form}: page cap {max_pages} hit before "
                        "window start; enumeration incomplete")
    filings.sort(key=lambda f: f["accepted_epoch"])
    count_by_form = {form: sum(1 for f in filings if f["form"] == form)
                     for form in forms}
    return {"filings": filings, "count": len(filings),
            "count_by_form": count_by_form, "complete": complete,
            "pages_fetched": pages, "gaps": gaps,
            "window_ct": [datetime.fromtimestamp(start_epoch, CT).isoformat(),
                          datetime.fromtimestamp(end_epoch, CT).isoformat()]}
