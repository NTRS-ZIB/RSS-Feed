#!/usr/bin/env python3
"""
Weekly digest — derivation and verdict record. NOTHING IS RENDERED HERE.

This file answers two questions about a week, and it answers them by
RE-DERIVING FROM SOURCE rather than by aggregating the week's Discord posts.

  "what happened"     the summary
  "what did I miss"   the filter, and the more valuable half

WHY IT RE-DERIVES
-----------------
Measured over the run history 2026-07-29 to 2026-08-05: the daily workflows
delivered 3-4 of their 5-6 nominal scheduled fires each, the press monitor 42 of
~102, volume spikes 29 of ~80. `docs/rejected.md` records the same thing as a
rate — GitHub drops 30-45% of scheduled fires on this repo. A digest built from
posts would inherit every one of those gaps and report a quiet monitor as a
quiet week.

Two further reasons, either sufficient on its own:

  * The change-only components post nothing in the interesting case. The
    threshold list, crossings, dilution and comment letters post only on a
    change, so a company sitting on the Reg SHO threshold list all week
    generates ZERO posts while being maximally interesting.
  * Re-deriving decouples the digest from every component's output format. A
    component changing how it renders cannot break this.

THE THREE LAYERS
----------------
    derive  ->  the verdict record  ->  a Discord post
                                    ->  a markdown file

Only the first two exist. The verdict record is not architecture for its own
sake: to say "SLNH, third week running" the digest must know what it concluded
LAST week, and a digest whose only stored output is prose would have to parse
its own prose, which is aggregating posts, one level in. Measured over ten
weeks of real short-volume data, NUAI qualifies in W22, W23, W26 and W28. No
daily post can see that. Neither can a renderer without this record.

CADENCE IS LOAD-BEARING
-----------------------
Every contributor declares a cadence, and PERSISTENCE ELIGIBILITY IS DERIVED
FROM IT rather than remembered by whoever writes the next contributor. A
contributor whose source publishes fortnightly cannot emit a persistence claim
about a week — `mk()` raises rather than trusting the author to recall the rule.
That is the whole reason the field exists.

The rule is mechanical: a measure can carry a persistence claim only if it
produces MORE THAN ONE INDEPENDENT OBSERVATION INSIDE THE WEEK BEING DESCRIBED.

Fails-to-deliver is the case that will tempt you. A half-month file holds ~10
settlement dates, so "failed on 8 of 10" IS a persistence statement — about a
period that ended up to six weeks ago. Attaching it to "this week" is exactly
the *number true about something adjacent to the question* failure in
CLAUDE.md, and nothing would flag it. Its verdicts are keyed by PERIOD.

RUNNING IT
----------
    DIGEST_BACKFILL=10 python -u weekly_digest.py

derives the last N complete ISO weeks and prints the convergence distribution.
Do not run it locally: it needs SEC_USER_AGENT and the Alpaca keys, which exist
only in GitHub Actions. Use the workflow:

    gh workflow run "Weekly digest" -f backfill=10

It posts nothing and commits nothing. There is no rendering to post yet.
"""

import json
import os
import statistics
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
try:
    from zoneinfo import ZoneInfo
    EASTERN = ZoneInfo("America/New_York")
except Exception:
    # No tzdata: assume EST. In summer Saturday then starts an hour late here,
    # where assuming EDT would start it early all winter.
    EASTERN = timezone(timedelta(hours=-5))

import requests

import watchlist
# The 13D/G family list and the docket rule, imported rather than copied.
# This file and build_snapshot each carried their own HOLDER_FORMS, in
# different orders, until 2026-09-10.
from filing_subject import HOLDER_FORMS, on_own_docket

# The 8-K item taxonomy is press_monitor.py's, imported rather than copied.
#
# The digest asks a DIFFERENT question — "was this week material for this
# company" against "should this be posted right now" — but it must not maintain
# a second copy of the ANSWER. ALWAYS_POST_ITEMS carries measurements taken over
# 1,986 filings (4.02 dropped ten times out of ten, 5.02 considered and
# excluded, never add 9.01); a second copy would drift from those the first time
# either file was edited alone. watchlist.py exists because the roster was
# defined eight times in five shapes. This is the same argument, smaller.
#
# The cost is one import of a 1300-line module and its feedparser dependency.
# press_monitor.py has no module-level side effects — it reads env vars into
# constants and exits nowhere — so importing it is safe.
from press_monitor import (ALWAYS_POST_ITEMS, ITEM_LABELS,  # noqa: E402
                           PRESS_RELEASE_ITEMS)

# Identity guards live in the components that own them. ftd_monitor.fetch_period
# carries all three — refused CUSIPs, symbol-handover dates, and the prefix
# learning rule — and re-implementing them here is the single most dangerous
# thing this file could do: a wrong identifier silently attributes another
# security's rows to a company that never had them. See the SPCX case in
# docs/watchlist.md.
import ftd_monitor                                          # noqa: E402
import dilution                                             # noqa: E402
import regsho_volume                                        # noqa: E402
import short_interest                                       # noqa: E402

# ------------------------------------------------------------------ ROSTER --

TICKERS = watchlist.tickers()
CIKS = watchlist.ciks()
ALIASES = watchlist.alt_by_ticker()
CUSIP_PINS = watchlist.cusip_pins()

# ----------------------------------------------------------------- CADENCE --

# What a source's publication rhythm is. The only thing read from this is
# whether a week contains enough independent observations to support a
# persistence claim.
DAILY = "daily"                  # a value per trading session
EVENT = "event"                  # occurs or does not; no rhythm
PER_FILING = "per-filing"        # updates when the company files
TWICE_MONTHLY = "twice-monthly"  # FINRA short interest
HALF_MONTHLY = "half-monthly"    # SEC fails to deliver

# THE MECHANICAL GATE. Only these cadences may carry a persistence claim.
# Everything else raises in mk() rather than relying on the author to remember.
PERSISTENCE_CADENCES = {DAILY}

# --------------------------------------------------------------- VERDICTS --

NOTABLE = "notable"            # this component would flag this ticker this week
ROUTINE = "routine"            # measured, nothing to say — NOT the same as absent
NOT_TESTABLE = "not-testable"  # too little usable data to apply the rule
SOURCE_FAILED = "source-failed"  # the fetch failed; says nothing about the company

# Only NOTABLE counts toward convergence. NOT_TESTABLE and SOURCE_FAILED are
# carried through to the record rather than collapsed into ROUTINE, because
# "we could not tell" and "we looked and there was nothing" are different
# measurements and this repo does not let them share a label.


class DigestError(Exception):
    pass


def mk(contributor, level, figure=None, basis=None, sources=(),
       persistence=None, detail=None):
    """Build one verdict, enforcing the cadence rule.

    `persistence` is a dict describing a claim that spans sessions — e.g.
    {"hits": 4, "of": 5, "direction": "up"}. Supplying one from a contributor
    whose source does not publish daily is a bug, and it is a bug that nothing
    downstream could catch: the claim would read as true and be about a
    fortnight-old measurement. So it raises here, at the point of construction,
    on the contributor's own declared cadence.
    """
    if persistence is not None and contributor["cadence"] not in PERSISTENCE_CADENCES:
        raise DigestError(
            f"{contributor['key']} declares cadence '{contributor['cadence']}' "
            f"and cannot carry a persistence claim about a week. Its source "
            f"produces at most one observation per week. If this is wrong, the "
            f"cadence is wrong — do not remove the check.")
    return {
        "level": level,
        "figure": figure,
        "basis": basis,
        "sources": list(sources),
        "persistence": persistence,
        "detail": detail or {},
    }


# ------------------------------------------------------------------ WEEKS ---


def iso_week_key(d):
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def week_sessions(monday):
    """Monday to Friday. Market holidays fall out naturally — a source simply
    has no row for them, which is the honest representation."""
    return [monday + timedelta(days=i) for i in range(5)]


def eastern_today(now=None):
    """The date in New York, whatever zone the machine is in."""
    return (now or datetime.now(timezone.utc)).astimezone(EASTERN).date()


def recent_weeks(n, today=None):
    """The last n COMPLETE ISO weeks, oldest first.

    Complete means its Friday has passed. A week still running would report a
    three-session persistence measure as a five-session one, which is the same
    class of error as a short baseline reported as a full one.

    PASSED IN NEW YORK, NOT ON THE RUNNER, WHOSE CLOCK IS UTC. This read
    date.today() until 2026-12-22, and Friday's 17:00 UTC run twice started
    after midnight UTC (2026-08-29 00:48, 2026-11-28 00:18). That was Friday
    evening in New York: W35 and W48 were posted without Friday's threshold
    file, and the week file then stopped any later run from redoing them.
    """
    today = today or eastern_today()
    this_monday = today - timedelta(days=today.weekday())
    last_complete_monday = this_monday - timedelta(days=7)
    if today.weekday() >= 5:          # Sat/Sun: this week's Friday has passed
        last_complete_monday = this_monday
    return [last_complete_monday - timedelta(days=7 * i)
            for i in range(n - 1, -1, -1)]


# ----------------------------------------------------------------- SOURCES --

# Every source is fetched ONCE for the whole backfill span and sliced per week.
# That is what makes a ten-week backfill cost about what one week costs: the
# FINRA short-volume call is one POST for the entire span (measured: 2.1s for
# 2,275 rows over 60 days), and the EDGAR submissions payload for a company
# carries a year of filings in one request.

SEC_USER_AGENT = os.environ.get("SEC_USER_AGENT", "").strip()
ALPACA_KEY_ID = os.environ.get("ALPACA_KEY_ID", "").strip()
ALPACA_SECRET = os.environ.get("ALPACA_SECRET_KEY", "").strip()

ALPACA_BARS = "https://data.alpaca.markets/v2/stocks/bars"
ALPACA_FEED = "sip"          # NOT iex. See the feed note in fetch_bars().
FINRA_SHOVOL = ("https://api.finra.org/data/group/otcMarket/name/regShoDaily")
FINRA_SHORTINT = ("https://api.finra.org/data/group/otcMarket/name/"
                  "consolidatedShortInterest")
SUBMISSIONS = "https://data.sec.gov/submissions/CIK{cik}.json"
ARCHIVE = "https://www.sec.gov/Archives/edgar/data/{cik}/{nodash}/{acc}-index.htm"
NASDAQ_TH = ("https://www.nasdaqtrader.com/dynamic/symdir/regsho/"
             "nasdaqth{stamp}.txt")
BROWSERISH = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/126.0.0.0 Safari/537.36"),
    "Accept": "text/plain,*/*;q=0.8",
}


def canonical(symbol):
    """Any symbol a company has traded under -> its current ticker.

    Derived from watchlist.alt_by_ticker(), never hand-maintained. Writing this
    map backwards is how GREE was once attributed to Soluna, merging two
    companies under a plausible number with no error raised anywhere.
    """
    symbol = (symbol or "").upper().strip()
    if symbol in TICKERS:
        return symbol
    for ticker, alts in ALIASES.items():
        if symbol in (a.upper() for a in alts):
            return ticker
    return None


def query_symbols():
    out = list(TICKERS)
    for alts in ALIASES.values():
        out.extend(alts)
    return out


class Source:
    """A fetched source plus how the fetch went.

    `status` is carried into the record so a renderer can never mistake "the
    source failed" for "nothing happened". A file with a silent hole in it is
    the failure mode this whole design exists to avoid, and it is worse in an
    article-source artefact than in a post: a post is read once, a file is
    quoted.
    """

    def __init__(self, key):
        self.key = key
        self.data = None
        self.status = "unfetched"
        self.note = ""
        # What is missing from a source that did answer: [(day or None, text)].
        # A day limits the gap to the week containing it.
        self.gaps = []
        self.seconds = 0.0
        self.requests = 0

    def ok(self):
        return self.status == "ok"

    def settle(self, got):
        """Status after a fetch that returned: failed when nothing usable came
        out of it, partial when something named in `gaps` is missing."""
        self.status = ("failed" if not got
                       else "partial" if self.gaps else "ok")

    def expect(self, got, where="", day=None, young=()):
        """Name the roster tickers `got` has nothing for, except the `young`,
        which were not reported yet."""
        lost = [t for t in TICKERS if not got.get(t) and t not in young]
        if got and lost:
            self.gaps.append((day, f"no rows{where} for {', '.join(lost)}"))

    def summary(self):
        return {"status": self.status, "note": self.note,
                "seconds": round(self.seconds, 1), "requests": self.requests}


# FINRA CAPS EVERY RESPONSE AT 5,000 ROWS AND SAYS NOTHING ABOUT IT. Measured
# 2026-08-05: asking for 20,000, 25,000, 50,000 or 60,000 all return exactly
# 5,000, with HTTP 200 and no marker of any kind. A 60-day window fits inside
# that (2,275 rows) and a 200-day one does not, so this truncates silently at
# exactly the point a backfill gets long enough to be worth running — the
# result would be a baseline built from a fraction of the sessions, reported as
# a full one.
#
# Paginated by `offset`. An offset past the end of the result set returns HTTP
# 400 rather than an empty list, so that is treated as end-of-data ONLY after a
# full page has already come back; a 400 on the first page is a real error.
FINRA_PAGE = 5000
FINRA_MAX_PAGES = 20


def finra_query(url, payload, label):
    """Every row matching `payload`, paginated. (rows, pages, note)."""
    rows, pages = [], 0
    while pages < FINRA_MAX_PAGES:
        body = dict(payload, limit=FINRA_PAGE, offset=pages * FINRA_PAGE)
        r = requests.post(url, json=body, timeout=(10, 90),
                          headers={"Content-Type": "application/json",
                                   "Accept": "application/json"})
        if r.status_code == 400 and pages:
            break                       # offset past the end of the result set
        r.raise_for_status()
        page = r.json()
        pages += 1
        rows.extend(page)
        if len(page) < FINRA_PAGE:
            break
    note = f"{len(rows)} rows in {pages} page(s)"
    if pages >= FINRA_MAX_PAGES:
        # Never a silent cap. If this ever prints, the window is too wide for
        # the page budget and the data behind it is incomplete.
        note += f" — HIT THE {FINRA_MAX_PAGES}-PAGE CEILING, {label} TRUNCATED"
    return rows, pages, note


# Calendar days of history to pull BEFORE the backfill span, so the first week
# in the span has a full trailing baseline rather than an empty one. 60 days
# comfortably covers regsho_volume.BASELINE_DAYS sessions plus weekends and
# holidays — its own LOOKBACK_DAYS is 45 for a 20-session baseline.
SHOVOL_REACHBACK = 60


def fetch_short_volume(span_start):
    """FINRA Reg SHO daily short sale volume for the span and its baseline.

    Rows are read by regsho_volume.parse, which sums a symbol-day across market
    centres. THIS FUNCTION CARRIED ITS OWN COPY of that loop until 2026-12-22,
    and the copy went on adding short exempt volume to short volume, which
    already contains it, after regsho_volume stopped on 2026-09-10. Every
    digest from 2026-W32 to 2026-W51 was built on the inflated ratios. Do not
    inline the arithmetic again.
    """
    src = Source("short_volume")
    t0 = time.time()
    since = (span_start - timedelta(days=SHOVOL_REACHBACK)).isoformat()
    payload = {
        "compareFilters": [{"fieldName": "tradeReportDate",
                            "compareType": "gte", "fieldValue": since}],
        "domainFilters": [{"fieldName":
                           "securitiesInformationProcessorSymbolIdentifier",
                           "values": query_symbols()}],
    }
    try:
        rows, pages, note = finra_query(FINRA_SHOVOL, payload, "short volume")
        src.requests = pages
    except (requests.RequestException, ValueError) as e:
        src.status, src.note = "failed", f"{type(e).__name__}"
        src.seconds = time.time() - t0
        return src

    src.data = series = regsho_volume.parse(rows)
    days = sorted({d for v in series.values() for d in v})
    src.expect(series)
    src.settle(days)
    src.note = (f"{note}, {len(src.data)} tickers, "
                f"{len(days)} sessions {days[0]}..{days[-1]}"
                if days else f"{note}, no sessions parsed")
    src.seconds = time.time() - t0
    return src


def fetch_short_interest(span_start):
    """FINRA consolidated short interest. Anonymous — confirmed 2026-08.

    Every settlement on file comes back whatever the span. `span_start` only
    limits which of them are checked for a missing company.
    """
    src = Source("short_interest")
    t0 = time.time()
    payload = {"compareFilters": [],
               "domainFilters": [{"fieldName": "symbolCode",
                                  "values": query_symbols()}]}
    try:
        rows, pages, note = finra_query(FINRA_SHORTINT, payload,
                                        "short interest")
        src.requests = pages
    except (requests.RequestException, ValueError) as e:
        src.status, src.note = "failed", f"{type(e).__name__}"
        src.seconds = time.time() - t0
        return src

    by_date = defaultdict(dict)
    for row in rows:
        t = canonical(row.get("symbolCode"))
        settled = str(row.get("settlementDate") or "")[:10]
        if not t or not settled:
            continue
        try:
            current = float(row.get("currentShortPositionQuantity"))
        except (TypeError, ValueError):
            continue
        by_date[settled][t] = {
            "current": current,
            "change_pct": row.get("changePercent"),
            "days_to_cover": row.get("daysToCoverQuantity"),
            # Both flags invalidate a change computed against the prior period.
            "revised": str(row.get("revisionFlag") or "").upper() in ("Y", "TRUE", "1"),
            "split": str(row.get("stockSplitFlag") or "").upper() in ("Y", "TRUE", "1"),
        }
    src.data = dict(by_date)
    # Each settlement against the week it publishes in, so a gap is named in
    # that week's digest and no other. A company whose first row comes later
    # was not reported yet; one with no row at all is missing from every one.
    first = {}
    for settled in sorted(by_date):
        for t in by_date[settled]:
            first.setdefault(t, settled)
    for settled, got in sorted(by_date.items()):
        monday = publication_week(settled)
        if monday and monday >= span_start:
            src.expect(got, f" at settlement {settled}", monday,
                       {t for t, d in first.items() if d > settled})
    src.settle(by_date)
    src.note = f"{note}, {len(by_date)} settlement dates"
    src.seconds = time.time() - t0
    return src


def fetch_bars(span_start):
    """Alpaca daily bars, one paginated call for all symbols.

    SIP, not IEX. volume_spike.py uses the IEX feed and daily_recap.py and
    crossings.py use SIP; their volumes are NOT comparable, because IEX is one
    venue and SIP is consolidated. Mixing them in one table would silently
    compare a fraction of a stock's volume against all of another's. The digest
    picks one and states it — this one.
    """
    src = Source("bars")
    t0 = time.time()
    if not (ALPACA_KEY_ID and ALPACA_SECRET):
        src.status = "unavailable"
        src.note = "ALPACA_KEY_ID / ALPACA_SECRET_KEY not set"
        return src

    # Reach back past the span for the trailing baselines the rules need:
    # 252 sessions for a 52-week range, 20 for the volume baseline.
    start = (span_start - timedelta(days=430)).isoformat()
    end = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat(
        timespec="seconds").replace("+00:00", "Z")
    out, token, pages = defaultdict(list), None, 0
    try:
        while pages < 12:
            params = {"symbols": ",".join(TICKERS), "timeframe": "1Day",
                      "start": start, "end": end, "limit": 10000,
                      "feed": ALPACA_FEED, "adjustment": "all"}
            if token:
                params["page_token"] = token
            r = requests.get(ALPACA_BARS, params=params, timeout=(10, 60),
                             headers={"APCA-API-KEY-ID": ALPACA_KEY_ID,
                                      "APCA-API-SECRET-KEY": ALPACA_SECRET})
            src.requests += 1
            r.raise_for_status()
            data = r.json()
            for sym, rows in (data.get("bars") or {}).items():
                out[sym].extend(rows)
            token = data.get("next_page_token")
            pages += 1
            if not token:
                break
    except (requests.RequestException, ValueError) as e:
        src.status, src.note = "failed", f"{type(e).__name__}"
        src.seconds = time.time() - t0
        return src

    series = {}
    for sym, rows in out.items():
        parsed = []
        for b in rows:
            try:
                parsed.append((datetime.fromisoformat(
                    b["t"].replace("Z", "+00:00")).date(),
                    float(b["c"]), float(b.get("v") or 0)))
            except (KeyError, ValueError, TypeError):
                continue
        if parsed:
            series[sym] = sorted(parsed)
    src.data = series
    src.expect(series)
    src.settle(series)
    src.note = (f"{sum(len(v) for v in series.values())} bars, "
                f"{len(series)} tickers, feed={ALPACA_FEED}, {pages} page(s)")
    src.seconds = time.time() - t0
    return src


def fetch_filings():
    """EDGAR submissions, one request per CIK.

    ONE PAYLOAD SERVES TWO CONTRIBUTORS. It carries form, filing date,
    accession, primaryDocDescription, acceptanceDateTime and — the part that
    makes the filings rule possible at all — the 8-K ITEM CODES. Filings and
    holders both come out of this single fetch. build_snapshot.py, press_monitor.py, earnings_calendar.py and
    comment_letters.py each fetch it separately today.
    """
    src = Source("filings")
    t0 = time.time()
    if not SEC_USER_AGENT:
        src.status = "unavailable"
        src.note = ("SEC_USER_AGENT not set. SEC's fair-access filter rejects "
                    "a GitHub noreply address and returns 403 from every "
                    "sec.gov endpoint — it wants a plain name and a contact "
                    "address.")
        return src

    headers = {"User-Agent": SEC_USER_AGENT,
               "Accept-Encoding": "gzip, deflate"}
    out, failed = {}, []
    for ticker, (cik, _name) in sorted(CIKS.items()):
        try:
            r = requests.get(SUBMISSIONS.format(cik=cik), headers=headers,
                             timeout=(10, 45))
            src.requests += 1
            r.raise_for_status()
            data = r.json()
        except (requests.RequestException, ValueError) as e:
            failed.append(f"{ticker}:{type(e).__name__}")
            continue
        recent = (data.get("filings") or {}).get("recent") or {}
        forms = recent.get("form") or []
        rows = []
        for i, form in enumerate(forms):
            def at(key, default=""):
                seq = recent.get(key) or []
                return seq[i] if i < len(seq) else default
            acc = at("accessionNumber")
            filed = at("filingDate")
            if not acc or not filed:
                continue
            rows.append({
                "form": form,
                "filed": filed,
                "accepted": at("acceptanceDateTime"),
                "items": at("items"),
                "description": at("primaryDocDescription"),
                # The 13D/G docket number. Present on a filing about THIS
                # company, absent on one this company filed about somebody
                # else, which is how derive_holders tells them apart without a
                # second request. See filing_subject.on_own_docket.
                "file_no": at("fileNumber"),
                "accession": acc,
                "url": ARCHIVE.format(cik=int(cik),
                                      nodash=acc.replace("-", ""), acc=acc),
            })
        out[ticker] = rows
        time.sleep(0.15)          # stay well under SEC's 10 req/sec ceiling
    src.data = out
    # A partial fetch is reported as a partial fetch. comment_letters.py refuses
    # to post at all on any failure, on the grounds that a company missing from
    # a table reads as "no review" rather than "unknown"; here the same fact is
    # carried per company instead, because the record has room to say so.
    if failed:
        src.gaps.append((None, f"not fetched: {', '.join(failed)}"))
    src.settle(out)
    src.note = (f"{len(out)} issuers, "
                f"{sum(len(v) for v in out.values())} filings"
                + (f"; FAILED {', '.join(failed)}" if failed else ""))
    src.seconds = time.time() - t0
    return src


NO_FILE = "no file"


def name_missing_days(ctx):
    """Put a name to every threshold file that was due and did not arrive.

    THE ROSTER'S OWN SESSIONS ARE THE CALENDAR: every day with a price bar or a
    short-volume row for any company. A weekday in neither, with a session
    after it, was a market holiday and had no file to lose. Both, because
    either can be a day behind for the whole roster. A day past the newest
    session cannot be called either way and says so, which a Friday holiday
    does until the next session exists.
    """
    src = ctx["threshold"]
    unread = (src.data or {}).get("unread") or {}
    traded = {d for rows in (ctx["bars"].data or {}).values() for d, *_ in rows}
    traded |= {date.fromisoformat(d) for days in
               (ctx["short_volume"].data or {}).values() for d in days}
    missing = {}
    for iso, why in sorted(unread.items()):
        day = date.fromisoformat(iso)
        if day in traded:
            missing[iso] = why
        elif not traded or day > max(traded):
            missing[iso] = f"{why}, a holiday not ruled out"
    if not missing:
        return
    src.data["missing"] = missing
    src.gaps += [(date.fromisoformat(iso), f"{iso} ({why})")
                 for iso, why in missing.items()]
    src.settle(src.data["by_day"])
    src.note += "; NOT READ " + ", ".join(
        f"{iso} ({why})" for iso, why in missing.items())


def fetch_threshold(span_start, span_end):
    """Nasdaq Reg SHO threshold files, one per settlement day in the span.

    Nasdaq answers a market holiday and a file it has not published yet with
    the same HTTP 200 placeholder page (measured 2026-12-22), so the header row
    is checked rather than the status code — the same soft-404 shape as Stooq's
    error body. The answer therefore cannot say which of the two a missing day
    is; name_missing_days() does, from the roster's own sessions.
    """
    src = Source("threshold")
    t0 = time.time()
    by_day, flagged_totals, unread = {}, {}, {}
    day = span_start
    while day <= span_end:
        if day.weekday() < 5:
            url = NASDAQ_TH.format(stamp=day.strftime("%Y%m%d"))
            try:
                r = requests.get(url, headers=BROWSERISH, timeout=(10, 30))
                src.requests += 1
            except requests.RequestException as e:
                unread[day.isoformat()] = type(e).__name__
                day += timedelta(days=1)
                continue
            if r.status_code == 200 and "Symbol" in r.text.split("\n", 1)[0]:
                hits, total = {}, 0
                for line in r.text.split("\n")[1:]:
                    parts = line.strip().split("|")
                    if len(parts) < 4 or parts[3].strip().upper() != "Y":
                        continue
                    total += 1
                    t = canonical(parts[0])
                    if t:
                        hits[t] = parts[1].strip()
                by_day[day.isoformat()] = hits
                # The file-wide flagged count is proof the parse worked. This
                # component's normal output is silence, so "nobody on our list"
                # is otherwise indistinguishable from "the layout changed and
                # nobody will ever be on our list again".
                flagged_totals[day.isoformat()] = total
            else:
                unread[day.isoformat()] = (
                    NO_FILE if r.status_code in (200, 404)
                    else f"HTTP {r.status_code}")
            time.sleep(0.1)
        day += timedelta(days=1)
    src.data = {"by_day": by_day, "flagged_totals": flagged_totals,
                "unread": unread}
    src.settle(by_day)
    ever = sorted({t for h in by_day.values() for t in h})
    src.note = (f"{len(by_day)} files, "
                f"median {int(statistics.median(flagged_totals.values()))} "
                f"securities flagged per file, "
                f"roster hits: {', '.join(ever) if ever else 'NONE'}"
                if flagged_totals else "no files parsed")
    src.seconds = time.time() - t0
    return src


def fetch_dilution():
    """Every share count each company has filed, with the date it was filed.

    Via dilution.filed_rows(), so the concept probing stays in the component
    that owns it. The reference series comes too, because derive_dilution puts
    each count through dilution.check_currency().
    """
    src = Source("dilution")
    t0 = time.time()
    if not SEC_USER_AGENT:
        src.status, src.note = "unavailable", "SEC_USER_AGENT not set"
        return src
    out, failed = {}, []
    for ticker, (cik, _name) in sorted(CIKS.items()):
        try:
            rows, concept = dilution.filed_rows(cik)
            reference = (dilution.filed_rows(cik, [dilution.REFERENCE])[0]
                         if rows else [])
            src.requests += 2 if rows else 1
        except Exception as e:                      # noqa: BLE001
            failed.append(f"{ticker}:{type(e).__name__}")
            continue
        out[ticker] = {"rows": rows, "concept": concept,
                       "reference": reference}
        time.sleep(0.2)
    src.data = out
    if failed:
        src.gaps.append((None, f"not fetched: {', '.join(failed)}"))
    src.settle(out)
    src.note = (f"{len(out)} issuers"
                + (f"; FAILED {', '.join(failed)}" if failed else ""))
    src.seconds = time.time() - t0
    return src


def fetch_ftd(periods):
    """SEC fails-to-deliver, newest `periods` half-month files.

    Uses ftd_monitor's own fetch_period(), which carries the three identity
    guards — refused CUSIPs, symbol-handover dates and the prefix learning
    rule. Those exist because SPCX was a SPAC ETF until 2026-04-07 and
    SpaceX from 2026-06-15, and in three of the four columns that is
    indistinguishable from a rename.
    """
    src = Source("ftd")
    t0 = time.time()
    if not SEC_USER_AGENT:
        src.status, src.note = "unavailable", "SEC_USER_AGENT not set"
        return src
    sess = ftd_monitor.session()
    try:
        index = ftd_monitor.fetch_index(sess)
        src.requests += 1
    except Exception as e:                          # noqa: BLE001
        src.status, src.note = "failed", f"index: {type(e).__name__}"
        src.seconds = time.time() - t0
        return src

    cusips = dict(CUSIP_PINS)
    out = {}
    for period, url in index[:periods]:
        try:
            rows, _learned, _skipped, _syms = ftd_monitor.fetch_period(
                sess, url, cusips)
            src.requests += 1
        except Exception as e:                      # noqa: BLE001
            out[period] = {"error": type(e).__name__}
            continue
        out[period] = ftd_monitor.summarise(rows)
        time.sleep(ftd_monitor.REQUEST_GAP)
    src.data = out
    lost = {p: v["error"] for p, v in out.items() if "error" in v}
    src.gaps = [(None, f"period {ftd_monitor.pretty(p)} ({why})")
                for p, why in sorted(lost.items())]
    src.settle(len(out) > len(lost))
    src.note = (f"{len(out) - len(lost)} periods: "
                f"{', '.join(sorted(p for p in out if p not in lost))}"
                + (f"; FAILED {', '.join(sorted(lost))}" if lost else ""))
    src.seconds = time.time() - t0
    return src


# ------------------------------------------------------------- CONTRIBUTORS --

# Each contributor is one function plus one registry entry. Adding a component
# later means adding both and nothing else: the record gains a key, the
# convergence denominator grows by one, and no existing section changes.
#
# `derive(ctx, week, sessions)` returns {ticker: verdict}. Every verdict is
# built through mk(), which is what enforces the cadence rule.

# The floor and the baseline width are regsho_volume.py's, read from it rather
# than restated. The POINTS and DAYS below are the digest's own and deliberately
# differ from its NOTABLE_DELTA_POINTS — a weekly question needs a different
# rule from a daily one, and the measurement for that is in the docstring.
MIN_SHOVOL_VOLUME = regsho_volume.MIN_TOTAL_VOLUME
SHOVOL_BASELINE = regsho_volume.BASELINE_DAYS
SHOVOL_POINTS = 8.0             # calibrated below
SHOVOL_DAYS = 3                 # of five sessions
SHOVOL_MIN_SESSIONS = 3         # fewer than this and the week is not testable


def derive_short_volume(c, ctx, week, sessions):
    """Short volume as a share of reported volume, against each ticker's own
    trailing 20-session average.

    THE RULE IS CALIBRATED, NOT CHOSEN. Measured over 2026-W22 to 2026-W31 of
    real FINRA data, 19 tickers, mean tickers per week:

        any single day |dev| >= 12 pts     9.9   <- the shipped single-day rule
        same-sign |dev| >= 8 pts, 3 of 5   4.4
        that AND |week median| >= 1 SD     3.5   <- this rule

    The first row is the firehose quantified: over half the roster in a typical
    week, which is what a digest keyed on "did the component flag it" would
    inherit.

    RE-MEASURED 2026-12-22, because the original calibration read ratios that
    counted short exempt volume twice. Correcting them left this rule at 35
    ticker-weeks in the same ten weeks, so the 8 points stand. The alternatives
    and the old figures are in docs/weekly-digest.md.

    BOTH CONDITIONS ARE REQUIRED. Points alone let a chronically noisy ticker
    qualify on ordinary noise; dispersion alone lets a very quiet one qualify on
    a move too small to mean anything. The dispersion half also does a second
    job: docs/rejected.md closed the BTC-correlation weekly table because the
    metric moved when its BASELINE moved, not when the companies did. Expressing
    the claim in the ticker's own dispersion is regime-aware by construction,
    and the baseline and its SD are carried into the record so the arithmetic
    can be disagreed with.
    """
    series = ctx["short_volume"].data or {}
    out = {}
    for t in TICKERS:
        s = series.get(t) or {}
        prior_days = sorted(d for d in s if d < sessions[0].isoformat())
        ratios = [s[d][0] / s[d][1] * 100 for d in prior_days[-SHOVOL_BASELINE:]
                  if s[d][1] >= MIN_SHOVOL_VOLUME]
        week_vals = []
        for d in sessions:
            key = d.isoformat()
            if key in s and s[key][1] >= MIN_SHOVOL_VOLUME:
                week_vals.append((key, s[key][0] / s[key][1] * 100))

        if len(ratios) < 10:
            out[t] = mk(c, NOT_TESTABLE,
                        basis=f"baseline {len(ratios)}/{SHOVOL_BASELINE} sessions",
                        detail={"baseline_sessions": len(ratios)})
            continue
        if len(week_vals) < SHOVOL_MIN_SESSIONS:
            # BGDE is the live case: 4/5, 5/5, 2/5 and 1/5 usable sessions over
            # the four measured weeks, having fallen below the volume floor.
            # Not absent, and the source did not fail — there were too few
            # usable sessions to apply the rule. It gets a count, not a label.
            out[t] = mk(c, NOT_TESTABLE,
                        basis=f"{len(week_vals)}/5 sessions above the "
                              f"{MIN_SHOVOL_VOLUME:,}-share volume floor",
                        detail={"usable_sessions": len(week_vals)})
            continue

        avg = sum(ratios) / len(ratios)
        sd = statistics.pstdev(ratios)
        devs = [(d, v - avg) for d, v in week_vals]
        med = statistics.median(x for _, x in devs)
        up = sum(1 for _, x in devs if x >= SHOVOL_POINTS)
        down = sum(1 for _, x in devs if x <= -SHOVOL_POINTS)
        hits, direction = (up, "up") if up >= down else (down, "down")
        persistent = hits >= SHOVOL_DAYS
        dispersed = sd > 0 and abs(med) >= sd

        detail = {
            "week_median_dev": round(med, 1),
            "baseline_mean": round(avg, 1),
            "baseline_sd": round(sd, 1),
            "baseline_sessions": len(ratios),
            "usable_sessions": len(week_vals),
            "sd_multiple": round(abs(med) / sd, 2) if sd else None,
            "daily_dev": [(d, round(x, 1)) for d, x in devs],
        }
        if persistent and dispersed:
            out[t] = mk(c, NOTABLE,
                        figure=f"{med:+.0f}pts vs its own {len(ratios)}-session "
                               f"average of {avg:.0f}%",
                        basis=f"{hits} of {len(devs)} sessions {direction} by "
                              f">={SHOVOL_POINTS:.0f}pts; week median "
                              f"{abs(med) / sd:.1f}x baseline SD",
                        sources=[f"FINRA regShoDaily {sessions[0]}..{sessions[-1]}"],
                        persistence={"hits": hits, "of": len(devs),
                                     "direction": direction},
                        detail=detail)
        else:
            out[t] = mk(c, ROUTINE, figure=f"{med:+.0f}pts", detail=detail)
    return out


def stale_prices(ctx, sessions):
    """{ticker: {"last", "sessions", "of"}} for every company whose newest bar,
    as of this week's end, is behind the roster's newest session.

    NOT "DID ANY BARS COME BACK". Alpaca kept returning ANY's history after it
    became DRK: 2026-W38 printed its three sessions as a full week, and later
    weeks listed it under Silence with nothing measured. crossings.py makes the
    same comparison for its ops notice; this one stops at the week's end, so
    re-deriving an old week gives the same answer.

    A company whose first bar comes after this week is young, not stale.
    """
    bars = ctx["bars"].data or {}
    seen = {t: [d for d, *_ in bars.get(t) or [] if d <= sessions[-1]]
            for t in TICKERS}
    calendar = {d for days in seen.values() for d in days}
    if not calendar:
        return {}
    week = {d for d in calendar if d >= sessions[0]}
    out = {}
    for t, days in seen.items():
        if days and max(days) == max(calendar) or bars.get(t) and not days:
            continue
        out[t] = {"last": max(days).isoformat() if days else None,
                  "sessions": sum(1 for d in days if d in week),
                  "of": len(week)}
    return out


def stale_text(s):
    return (f"no new price since {s['last']}" if s["last"]
            else "no price in the data")


def over_part(s):
    """The suffix for a figure measured over part of a week, or ""."""
    return f" over {s['sessions']} of {s['of']} sessions" if s else ""


PRICE_SD_MULTIPLE = 2.0     # week return against its own trailing dispersion
PRICE_BASELINE_WEEKS = 12


def derive_price(c, ctx, week, sessions):
    """Week return, against this ticker's own trailing weekly-return dispersion.

    Never a bare absolute. A 15% week is unremarkable for half this roster and
    unprecedented for the other half, and a reader given a bare number supplies
    a baseline from intuition.
    """
    bars = (ctx["bars"].data or {})
    stale = stale_prices(ctx, sessions)
    out = {}
    for t in TICKERS:
        rows = bars.get(t) or []
        part = stale.get(t)
        if not rows:
            out[t] = mk(c, NOT_TESTABLE, basis="no bars")
            continue
        inside = [(d, close) for d, close, _ in rows
                  if sessions[0] <= d <= sessions[-1]]
        before = [(d, close) for d, close, _ in rows if d < sessions[0]]
        if not inside or not before:
            out[t] = mk(c, NOT_TESTABLE,
                        basis=stale_text(part) if part and not inside else
                              f"{len(inside)} sessions in week, "
                              f"{len(before)} before it")
            continue
        open_px, close_px = before[-1][1], inside[-1][1]
        ret = (close_px - open_px) / open_px * 100 if open_px else 0.0

        # Trailing weekly returns, built from the same bar series.
        weekly, cursor = [], before
        anchor = sessions[0]
        for i in range(1, PRICE_BASELINE_WEEKS + 1):
            w_start = anchor - timedelta(days=7 * i)
            w_end = w_start + timedelta(days=4)
            seg = [px for d, px in cursor if w_start <= d <= w_end]
            prior = [px for d, px in cursor if d < w_start]
            if seg and prior:
                weekly.append((seg[-1] - prior[-1]) / prior[-1] * 100)
        if len(weekly) < 6:
            out[t] = mk(c, NOT_TESTABLE,
                        figure=f"{ret:+.1f}%{over_part(part)}",
                        basis=f"{len(weekly)}/{PRICE_BASELINE_WEEKS} trailing "
                              f"weeks — too few for a dispersion baseline",
                        detail={"week_return_pct": round(ret, 1),
                                "baseline_weeks": len(weekly)})
            continue
        sd = statistics.pstdev(weekly)
        detail = {"week_return_pct": round(ret, 1),
                  # ABSOLUTES, so the file can say "fell 23% to $4.18" rather
                  # than only the first half. The record carried percentages
                  # and multiples and no levels at all until 2026-08-09, which
                  # made it unusable as article source.
                  "close": round(close_px, 4),
                  "prior_close": round(open_px, 4),
                  "baseline_sd_pct": round(sd, 1),
                  "baseline_weeks": len(weekly),
                  "sd_multiple": round(abs(ret) / sd, 2) if sd else None,
                  "sessions_in_week": len(inside)}
        if sd > 0 and abs(ret) >= PRICE_SD_MULTIPLE * sd:
            out[t] = mk(c, NOTABLE,
                        figure=f"{ret:+.1f}%{over_part(part)}",
                        basis=f"{abs(ret) / sd:.1f}x its own {len(weekly)}-week "
                              f"return SD of {sd:.1f}%",
                        sources=[f"Alpaca {ALPACA_FEED} daily bars"],
                        detail=detail)
        else:
            out[t] = mk(c, ROUTINE, figure=f"{ret:+.1f}%{over_part(part)}",
                        detail=detail)
    return out


VOLUME_MULTIPLE = 2.0
VOLUME_DAYS = 3
VOLUME_BASELINE = 30


def derive_volume(c, ctx, week, sessions):
    """Daily volume against a 30-session trailing MEDIAN, persistence-shaped.

    A median rather than a mean, because one 10x session inside the baseline
    window raises a mean enough to hide the next one.

    Deliberately NOT a reconstruction of volume_spike.py. That component
    compares an hour's volume against the same hour on prior sessions, on the
    IEX feed, so it can escalate a same-day alert through tiers without
    spamming. The weekly fact is available from daily bars, and the intraday
    tier structure answers a question the digest is not asking.
    """
    bars = ctx["bars"].data or {}
    stale = stale_prices(ctx, sessions)
    out = {}
    for t in TICKERS:
        rows = bars.get(t) or []
        part = stale.get(t)
        prior = [v for d, _, v in rows if d < sessions[0]][-VOLUME_BASELINE:]
        inside = [(d, v) for d, _, v in rows
                  if sessions[0] <= d <= sessions[-1]]
        if len(prior) < 10 or not inside:
            out[t] = mk(c, NOT_TESTABLE,
                        basis=stale_text(part) if part and not inside else
                              f"baseline {len(prior)}/{VOLUME_BASELINE} sessions")
            continue
        base = statistics.median(prior)
        if base <= 0:
            out[t] = mk(c, NOT_TESTABLE, basis="zero trailing volume")
            continue
        mult = [(d.isoformat(), v / base) for d, v in inside]
        hits = sum(1 for _, m in mult if m >= VOLUME_MULTIPLE)
        peak = max(m for _, m in mult)
        # `baseline_volume_median`, not `baseline_median`. ftd_monitor's own
        # baseline is a median of half-month fail PEAKS and lands in a detail
        # dict under the second name; a renderer keying on the shorter one
        # matched both and then read a field only one of them has. Detail keys
        # are a shared namespace across contributors even though the dicts are
        # not, so they carry the quantity in the name.
        detail = {"baseline_volume_median": int(base),
                  # Absolutes beside the multiple, same reason as close:
                  # "3.5x its 30-session median" cannot become a sentence
                  # without the median and the peak in shares.
                  "peak_volume": int(max(v for _, v in inside)),
                  "week_volume": int(sum(v for _, v in inside)),
                  "baseline_sessions": len(prior),
                  "peak_multiple": round(peak, 1),
                  "daily_multiple": [(d, round(m, 1)) for d, m in mult]}
        if hits >= VOLUME_DAYS:
            out[t] = mk(c, NOTABLE,
                        figure=f"{peak:.1f}x peak{over_part(part)}",
                        basis=f"{hits} of {len(mult)} sessions at "
                              f">={VOLUME_MULTIPLE:.0f}x its own "
                              f"{len(prior)}-session median volume",
                        sources=[f"Alpaca {ALPACA_FEED} daily bars"],
                        persistence={"hits": hits, "of": len(mult),
                                     "direction": "up"},
                        detail=detail)
        else:
            out[t] = mk(c, ROUTINE,
                        figure=f"{peak:.1f}x peak{over_part(part)}",
                        detail=detail)
    return out


CROSSINGS_WINDOW = 252      # crossings.py's WINDOW
CROSSINGS_MIN_BARS = 60     # crossings.py's MIN_BARS


def derive_crossings(c, ctx, week, sessions):
    """A 52-week high or low touched during the week.

    Skips below MIN_BARS rather than caveating, which is crossings.py's own
    judgement and a real difference in meaning: a crossing measured against 37
    sessions is not a 52-week crossing. daily_recap.py keeps the row and marks
    one column, because close, change and volume are unaffected there.
    """
    bars = ctx["bars"].data or {}
    stale = stale_prices(ctx, sessions)
    out = {}
    for t in TICKERS:
        rows = bars.get(t) or []
        part = stale.get(t)
        before = [(d, px) for d, px, _ in rows if d < sessions[0]]
        inside = [(d, px) for d, px, _ in rows
                  if sessions[0] <= d <= sessions[-1]]
        window = [px for _, px in before[-CROSSINGS_WINDOW:]]
        if len(window) < CROSSINGS_MIN_BARS or not inside:
            out[t] = mk(c, NOT_TESTABLE,
                        basis=stale_text(part) if part and not inside else
                              f"{len(window)}/{CROSSINGS_MIN_BARS} bars "
                              f"minimum for a 52-week window")
            continue
        hi, lo = max(window), min(window)
        highs = [(d.isoformat(), px) for d, px in inside if px > hi]
        lows = [(d.isoformat(), px) for d, px in inside if px < lo]
        detail = {"prior_high": round(hi, 4), "prior_low": round(lo, 4),
                  "window_bars": len(window),
                  "new_highs": highs, "new_lows": lows,
                  "short_window": len(window) < CROSSINGS_WINDOW}
        if highs or lows:
            kind = "52-week high" if highs else "52-week low"
            hit = (highs or lows)[-1]
            out[t] = mk(c, NOTABLE,
                        figure=f"{kind} {hit[1]:.2f} on {hit[0]}",
                        basis=f"against a {len(window)}-bar window"
                              + ("" if len(window) >= CROSSINGS_WINDOW
                                 else " — SHORT of 252, so this is not yet a "
                                      "full 52-week range"),
                        sources=[f"Alpaca {ALPACA_FEED} daily bars"],
                        detail=detail)
        else:
            out[t] = mk(c, ROUTINE, detail=detail)
    return out


# Form families that make a week material, separate from the 8-K item route.
# Prefix matched, EDGAR-style. BOTH 13D spellings: "SCHEDULE 13D" does not
# start with "SC 13D" — the fourth character is H, not a space — and the legacy
# prefix alone silently missed 117 filings across eleven issuers.
FILING_CLASSES = {
    "capital": ["424", "S-1", "S-3"],
    "control": ["SC 13D", "SCHEDULE 13D"],
    "late": ["NT "],
    # Recorded and measured, but NOT part of the headline rule — see below.
    "periodic": ["10-K", "10-Q", "20-F", "40-F"],
    "passive": ["SC 13G", "SCHEDULE 13G"],
}
# The headline rule. `periodic` is excluded because a quarterly report is
# scheduled, expected and would fire for most of the roster inside a two-week
# earnings window — it belongs in the summary, not in a filter. `passive` is
# excluded because 13G is index funds doing their February housekeeping.
MATERIAL_CLASSES = ["capital", "control", "late"]


def form_in(form, prefixes):
    return any(form.startswith(p) for p in prefixes)


def derive_filings(c, ctx, week, sessions):
    """Material filings in the week, by form class or by 8-K item code.

    PRESENCE IS USELESS AND THAT IS MEASURED: 10 of the 14 issuers then in
    snapshot.json had a filing dated inside the week of 2026-07-30, and all ten
    of those had an 8-K. A convergence input that fires for 71% of the roster
    is not a filter.

    So the rule keys on the ITEM CODES, which arrive free in the same payload.
    ALWAYS_POST_ITEMS is press_monitor.py's, imported rather than restated: a
    restatement (4.02) is the filing least likely to carry a press release and
    was dropped ten times out of ten before that set existed.

    Every sub-rule is recorded separately in `detail` whether or not it fires,
    so the backfill can report which one drives the rate rather than the
    headline hiding it.
    """
    filings = ctx["filings"].data or {}
    lo, hi = sessions[0].isoformat(), sessions[-1].isoformat()
    out = {}
    for t in TICKERS:
        rows = filings.get(t)
        if rows is None:
            out[t] = mk(c, SOURCE_FAILED,
                        basis="EDGAR submissions fetch did not return")
            continue
        week_rows = [r for r in rows if lo <= r["filed"] <= hi]
        classes = defaultdict(list)
        always, press = [], []
        for r in week_rows:
            for name, prefixes in FILING_CLASSES.items():
                if form_in(r["form"], prefixes):
                    classes[name].append(r)
            codes = {x.strip() for x in (r["items"] or "").split(",") if x.strip()}
            if codes & ALWAYS_POST_ITEMS:
                always.append((r, sorted(codes & ALWAYS_POST_ITEMS)))
            if codes & PRESS_RELEASE_ITEMS:
                press.append(r)

        detail = {
            "filings_in_week": len(week_rows),
            "by_class": {k: len(v) for k, v in sorted(classes.items())},
            "always_post_items": [
                {"accession": r["accession"], "form": r["form"],
                 "filed": r["filed"], "items": codes,
                 "labels": [ITEM_LABELS.get(x, x) for x in codes],
                 "url": r["url"]}
                for r, codes in always],
            "press_release_items": len(press),
            "forms": sorted({r["form"] for r in week_rows}),
        }
        material = [r for name in MATERIAL_CLASSES for r in classes.get(name, [])]
        if always or material:
            reasons = []
            if always:
                reasons.append(", ".join(
                    ITEM_LABELS.get(x, x) for _, codes in always for x in codes))
            for name in MATERIAL_CLASSES:
                if classes.get(name):
                    reasons.append(f"{len(classes[name])} {name}")
            out[t] = mk(c, NOTABLE,
                        figure="; ".join(reasons),
                        basis=f"{len(week_rows)} filings in the week",
                        sources=[f"{r['form']} {r['accession']} {r['url']}"
                                 for r in ([x for x, _ in always] + material)],
                        detail=detail)
        else:
            out[t] = mk(c, ROUTINE,
                        figure=f"{len(week_rows)} filings",
                        detail=detail)
    return out


# COMMENT LETTERS ARE NOT A CONTRIBUTOR, and were one until 2026-12-22. EDGAR
# stamps an UPLOAD or CORRESP with the day it was SENT and publishes it at
# least 20 business days after the review closes, so no letter dated inside the
# week just ended is ever public yet: the rule fired in backfills and could not
# fire live, while counting as a source that had found nothing. What a live
# check needs is the day a letter first APPEARED. EDGAR does not give it, and
# neither letters_state.json nor digest/*.json records it. A letter the digest
# cannot see is said to be uncovered rather than counted as quiet.
NOT_COVERED = {
    "comment_letters": (
        "the SEC publishes a letter weeks after the date it carries, so a "
        "digest of the week just ended can never see one. The SEC comment "
        "letters post reports them as they appear"),
}


def derive_threshold(c, ctx, week, sessions):
    """Reg SHO threshold list — a security with 13 consecutive settlement days
    of significant fails.

    Natively a persistence measure, and the only contributor whose source
    already counts consecutive days for you.
    """
    data = ctx["threshold"].data or {}
    by_day = data.get("by_day") or {}
    days = [d.isoformat() for d in sessions if d.isoformat() in by_day]
    missing = [d.isoformat() for d in sessions
               if d.isoformat() in (data.get("missing") or {})]
    unread = f"; not read: {', '.join(missing)}" if missing else ""
    out = {}
    if not days:
        for t in TICKERS:
            out[t] = mk(c, SOURCE_FAILED,
                        basis="no threshold file parsed for this week")
        return out
    for t in TICKERS:
        listed = [d for d in days if t in by_day[d]]
        detail = {"files_read": len(days), "days_listed": len(listed),
                  "dates": listed, "days_not_read": missing}
        if listed:
            out[t] = mk(c, NOTABLE,
                        figure=f"on the threshold list {len(listed)} of "
                               f"{len(days)} settlement days{unread}",
                        basis="13 consecutive settlement days of significant "
                              "fails is what puts a security here",
                        sources=[f"nasdaqth{d.replace('-', '')}.txt"
                                 for d in listed],
                        persistence={"hits": len(listed), "of": len(days),
                                     "direction": "listed"},
                        detail=detail)
        else:
            out[t] = mk(c, ROUTINE, detail=detail)
    return out


def count_at(rows, cutoff):
    """The newest share count public on `cutoff`: (as_of, shares, form, filed).

    Newest by as-of date, then by filing date so an amendment supersedes the
    original. A us-gaap row repeats last year's balance in every later filing,
    which is why the newest FILED row is not the same question.
    """
    public = [r for r in rows if r[3] and r[3] <= cutoff]
    return max(public, key=lambda r: (r[0], r[3])) if public else None


def reference_at(rows, cutoff):
    """dilution.reference_series(), as it stood on `cutoff`."""
    best = {}
    for end, val, _form, filed in rows:
        if filed <= cutoff and (end not in best or filed > best[end][1]):
            best[end] = (val, filed)
    return [(date.fromisoformat(e), v) for e, (v, _) in sorted(best.items())]


def derive_dilution(c, ctx, week, sessions):
    """A share count that became public in the week, stepping by more than
    dilution.NOTABLE_STEP_PCT from the newest one public before it.

    PLACED BY THE DATE IT WAS FILED, NOT THE DATE IT IS AS OF. A cover-page
    count is dated days before the 10-Q that carries it, usually in the week
    before. Until 2026-12-22 this went by as-of date, so the count was not on
    EDGAR when its own week was derived and had become the baseline by the
    next: DRK +21.6%, NUAI +31.9%, WYFI +16.6% and BGDE +13.3% were all
    published as routine in 2026-W44 and W45.

    A COUNT dilution.py WITHHOLDS IS NOT TESTABLE HERE EITHER, with its reason.
    The previous count gets the plausibility half alone: GLXY's only count is a
    shell's 100 shares, and a step from it would be hundreds of millions of
    percent. Being old does not disqualify it, because the basis dates it.

    XBRL share counts are NOT split-adjusted, so a decrease steeper than
    dilution.SPLIT_DROP_PCT is treated as a corporate action rather than a
    buyback — DRK, BGDE, BKKT, SLNH and VIP have all reverse-split, and none of
    these companies has the cash for a buyback of that size.
    """
    data = ctx["dilution"].data or {}
    lo = (sessions[0] - timedelta(days=1)).isoformat()
    hi = sessions[-1].isoformat()
    out = {}
    for t in TICKERS:
        entry = data.get(t)
        if entry is None:
            out[t] = mk(c, SOURCE_FAILED, basis="XBRL fetch did not return")
            continue
        rows, concept = entry["rows"], entry["concept"]
        newest, prev = count_at(rows, hi), count_at(rows, lo)
        if newest is None:
            out[t] = mk(c, NOT_TESTABLE,
                        basis=f"no count under {concept} filed by the end of "
                              f"this week"
                              if rows else
                              dilution.UNAVAILABLE_REASONS["untagged"],
                        detail={"concept": concept})
            continue
        withheld = dilution.check_currency(
            [(date.fromisoformat(newest[0]), newest[1])],
            reference_at(entry["reference"], hi))
        if withheld:
            out[t] = mk(c, NOT_TESTABLE,
                        basis=dilution.UNAVAILABLE_REASONS[withheld[0]],
                        detail={"withheld": withheld[1], "concept": concept})
            continue
        if prev is None:
            out[t] = mk(c, NOT_TESTABLE,
                        figure=f"{newest[1]:,.0f} shares",
                        basis=f"first count under {concept}, so no prior count "
                              f"to step from",
                        detail={"concept": concept})
            continue
        if prev[:2] == newest[:2]:
            out[t] = mk(c, ROUTINE,
                        detail={"observations_in_week": 0, "concept": concept,
                                "latest_before": prev})
            continue
        known = reference_at(entry["reference"], lo)
        if known and dilution.check_currency([(known[-1][0], prev[1])], known):
            out[t] = mk(c, NOT_TESTABLE,
                        figure=f"{newest[1]:,.0f} shares",
                        basis=f"the previous count, {prev[1]:,.0f}, is not "
                              f"plausible, so there is nothing to step from",
                        detail={"concept": concept})
            continue
        step = (newest[1] - prev[1]) / prev[1] * 100 if prev[1] else 0.0
        detail = {"observations_in_week": len({r[0] for r in rows
                                               if lo < r[3] <= hi
                                               and r[0] >= prev[0]}),
                  "from": prev, "to": newest, "step_pct": round(step, 1),
                  "concept": concept}
        if step <= -dilution.SPLIT_DROP_PCT:
            out[t] = mk(c, NOTABLE,
                        figure=f"{step:+.0f}% share count",
                        basis="steeper than a plausible buyback — treated as a "
                              "reverse split, not a reduction",
                        detail=detail)
        elif abs(step) >= dilution.NOTABLE_STEP_PCT:
            out[t] = mk(c, NOTABLE,
                        figure=f"{step:+.1f}% to {newest[1]:,.0f} shares",
                        basis=f"filed {newest[3]}, as of {newest[0]}, against "
                              f"{prev[1]:,.0f} as of {prev[0]}",
                        detail=detail)
        else:
            out[t] = mk(c, ROUTINE, figure=f"{step:+.1f}%", detail=detail)
    return out


def period_published_in(period, sessions):
    """Did a half-month fails period become available during this week?

    First half of a month publishes at month end; second half publishes around
    the 15th of the following month. Worst case a settlement date is visible
    about six weeks later.
    """
    year, month, half = int(period[:4]), int(period[4:6]), period[6]
    if half == "a":
        pub = date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)
    else:
        pub = date(year + (month == 12), month % 12 + 1, 15)
    # A NOMINAL PUBLICATION DATE ON A WEEKEND USED TO BE CLAIMED BY NO WEEK AT
    # ALL. `sessions` is Monday to Friday, so a Saturday or Sunday fell in the
    # gap between one week's Friday and the next week's Monday — permanently
    # unsatisfiable rather than late. Measured over 2026 when the test suite
    # found it: 8 of 24 half-month periods, a third of the year. The
    # contributor then landed in "fetched but did not publish", which is the
    # innocuous-looking one of the three states this component separates, and
    # the convergence denominator was short by one for those weeks.
    #
    # Rolled FORWARD to the Monday rather than back to the Friday, so the
    # period is claimed by a week in which the file certainly exists. Rolling
    # back would claim it in a week that ended before the nominal date, which
    # is the worse error: reporting data as available before it was.
    if pub.weekday() >= 5:
        pub += timedelta(days=7 - pub.weekday())
    return sessions[0] <= pub <= sessions[-1]


def period_span(period):
    """(first day, last day) of a half-month fails period."""
    year, month = int(period[:4]), int(period[4:6])
    if period[6] == "a":
        return date(year, month, 1), date(year, month, 15)
    return (date(year, month, 16),
            date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1))


def first_bar(ctx, ticker):
    """The first session this company has a price for, or None if unknown.
    fetch_bars reaches back 430 days, past any fails baseline."""
    rows = ((ctx["bars"].data or {}).get(ticker) if "bars" in ctx else None)
    return rows[0][0] if rows else None


def prior_fails(ctx, ticker, periods):
    """{period: {"peak"}} for the periods this company can be measured in.

    THE SEC LISTS ONLY NON-ZERO BALANCES, so a period read successfully without
    this company is a peak of ZERO, as ftd_monitor.baseline() has it. Dropping
    those hid the case that matters most, a name that never fails suddenly
    failing, and called VIP "3/4 prior periods" on six real ones.

    A period from before the company traded is not a clean one. With no price
    history to say when that was, only periods after its first fail count.
    """
    data = ctx["ftd"].data or {}
    listed = first_bar(ctx, ticker)
    out, failed_before = {}, False
    for p in periods:
        row = data[p].get(ticker)
        if row:
            out[p], failed_before = {"peak": row["peak"]}, True
        elif listed <= period_span(p)[0] if listed else failed_before:
            out[p] = {"peak": 0}
    return out


def derive_ftd(c, ctx, week, sessions):
    """Fails to deliver, keyed by PERIOD rather than by week.

    THE CADENCE FIELD IS DOING REAL WORK HERE. A half-month file holds about ten
    settlement dates, so "failed on eight of ten" is a persistence statement —
    about a period that ended up to six weeks before this week began. mk() will
    raise if this function ever tries to attach a persistence claim, and that is
    the point: the temptation is real and nothing downstream could catch it.
    """
    data = ctx["ftd"].data or {}
    if ftd_failed(ctx, sessions):
        return {t: mk(c, SOURCE_FAILED,
                      basis="the period due this week could not be read")
                for t in TICKERS}
    fresh = [p for p in sorted(data) if period_published_in(p, sessions)]
    out = {}
    if not fresh:
        for t in TICKERS:
            out[t] = mk(c, ROUTINE,
                        basis="no new half-month period published this week",
                        detail={"periods_published": []})
        return out
    period = fresh[-1]
    current = data[period] or {}
    # THE BASELINE IS A FIXED WINDOW, NOT "EVERYTHING FETCHED".
    #
    # This read every prior period in the fetch, which made the verdict depend
    # on how much history the caller happened to pull: ABTC converged in a
    # three-week render that fetched 8 periods and did not in the ten-week
    # backfill that fetched 11, for the same week. A digest whose answer moves
    # with its own fetch window cannot be re-derived, and re-derivability is
    # the whole premise.
    #
    # ftd_monitor.BASELINE_PERIODS is the owner's answer — six periods, three
    # months — and it keeps only that many in its state file for the same
    # reason.
    prior_periods = [p for p in sorted(data) if p < period
                     and "error" not in (data[p] or {})
                     ][-ftd_monitor.BASELINE_PERIODS:]
    for t in TICKERS:
        row = current.get(t)
        prior = prior_fails(ctx, t, prior_periods)
        detail = {"period": period, "peak": (row or {}).get("peak"),
                  "days": (row or {}).get("days"),
                  "baseline_periods": len(prior)}
        if row is None:
            listed = first_bar(ctx, t)
            if listed and listed > period_span(period)[1]:
                out[t] = mk(c, NOT_TESTABLE,
                            basis=f"not trading in period "
                                  f"{ftd_monitor.pretty(period)}",
                            detail=detail)
                continue
            # Absence in this file is a ZERO net balance on every settlement
            # date in the period, not a gap. The SEC lists only non-zero fails.
            out[t] = mk(c, ROUTINE, figure="0 shares",
                        basis=f"absent from period {ftd_monitor.pretty(period)} "
                              f"— zero fails on every settlement date",
                        detail=detail)
            continue
        # THE FLAG IS ftd_monitor's OWN, so a median of zero can still flag
        # here as it does there.
        rule = ftd_monitor.build_rows({t: row}, {"history": {t: prior}},
                                      period)[0]
        if rule["thin"]:
            out[t] = mk(c, NOT_TESTABLE,
                        figure=f"{row['peak']:,.0f} peak",
                        basis=f"{len(prior)}/"
                              f"{ftd_monitor.MIN_FLAG_PERIODS} prior periods "
                              f"— median too narrow to flag against",
                        detail=detail)
            continue
        detail["baseline_median"] = rule["median"]
        if rule["flag"]:
            against = (f"its own median over {len(prior)} prior periods is zero"
                       if rule["unbounded"] else
                       f"{rule['ratio']:.1f}x its own {len(prior)}-period median")
            out[t] = mk(c, NOTABLE,
                        figure=f"{row['peak']:,.0f} peak fails",
                        basis=f"{against}, in period "
                              f"{ftd_monitor.pretty(period)} — settlement dates "
                              f"up to six weeks before this week",
                        sources=[f"SEC CNS fails, period {period}"],
                        detail=detail)
        else:
            out[t] = mk(c, ROUTINE, figure=f"{row['peak']:,.0f} peak",
                        detail=detail)
    return out


# FINRA publishes a short-interest settlement about nine business days later —
# the 2026-07-15 settlement published on 2026-07-27, twelve calendar days.
#
# THIS ASSIGNS EACH SETTLEMENT TO EXACTLY ONE WEEK, and that is the whole point.
# The first version tested whether an 8-to-16-day publication WINDOW overlapped
# the week, which is nine days wide and therefore overlaps two consecutive
# weeks — so one settlement was reported as fresh twice and counted twice
# toward convergence. It showed up as short interest firing 7.3 times a week
# from a source that publishes twice a month, which is the kind of number that
# would have set the threshold wrongly and looked like a finding while doing it.
SHORT_INTEREST_PUBLICATION_LAG = 12


def publication_week(settlement):
    """The Monday of the ISO week a settlement date becomes visible in."""
    try:
        pub = date.fromisoformat(settlement) + timedelta(
            days=SHORT_INTEREST_PUBLICATION_LAG)
    except ValueError:
        return None
    return pub - timedelta(days=pub.weekday())


def derive_short_interest(c, ctx, week, sessions):
    """FINRA consolidated short interest, when a settlement publishes this week.

    A position, not a flow, and about two weeks stale by the time it publishes:
    the 2026-07-15 settlement published on 2026-07-27. It can appear in a
    summary. It can never carry a persistence claim about the week.
    """
    data = ctx["short_interest"].data or {}
    fresh = [s for s in sorted(data) if publication_week(s) == week]
    out = {}
    if not fresh:
        for t in TICKERS:
            out[t] = mk(c, ROUTINE,
                        basis="no settlement published this week",
                        detail={"settlements_published": []})
        return out
    settled = fresh[-1]
    rows = data[settled]
    prior = [d for d in sorted(data) if d < settled]
    for t in TICKERS:
        row = rows.get(t)
        if row is None:
            out[t] = mk(c, ROUTINE,
                        basis=f"not reported for settlement {settled}",
                        detail={"settlement": settled})
            continue
        prev = None
        for d in reversed(prior):
            if t in data[d]:
                prev = (d, data[d][t]["current"])
                break
        change = ((row["current"] - prev[1]) / prev[1] * 100
                  if prev and prev[1] else None)
        detail = {"settlement": settled, "current": row["current"],
                  "previous": prev, "change_pct": round(change, 1) if change
                  is not None else None, "revised": row["revised"],
                  "split": row["split"]}
        if row["revised"] or row["split"]:
            # A change computed across a revision or a split compares two
            # different things.
            out[t] = mk(c, NOT_TESTABLE,
                        figure=f"{row['current']:,.0f} shares short",
                        basis="FINRA flagged this row as revised or split-"
                              "affected, so a change against the prior period "
                              "is not a like-for-like comparison",
                        detail=detail)
        elif (change is not None
                and abs(change) >= short_interest.NOTABLE_CHANGE_PCT):
            out[t] = mk(c, NOTABLE,
                        figure=f"{change:+.0f}% to {row['current']:,.0f} shares",
                        basis=f"settlement {settled}, published ~9 business "
                              f"days later — a position about two weeks stale",
                        sources=[f"FINRA consolidatedShortInterest {settled}"],
                        detail=detail)
        else:
            out[t] = mk(c, ROUTINE, detail=detail)
    return out


# Both spellings, and only these — a 13D/G is the >5% ownership disclosure.
# "SCHEDULE 13D" does not start with "SC 13D"; see press_monitor.FORM_TYPES.


def derive_holders(c, ctx, week, sessions):
    """A >5% holder disclosure filed during the week.

    Reads the submissions payload already fetched for `filings`, so it costs
    nothing extra. It reports that a disclosure happened, not the position —
    holder_events.py parses the XML and posts the arrival, change or exit.

    CADENCE IS `EVENT`, WHICH IS LOAD-BEARING. A holder position is not a daily
    measurement, so mk() refuses any persistence claim about it — "filed on
    three of five sessions" would be meaningless. That refusal is mechanical
    rather than remembered.

    It also never counts holders. 184 distinct reporting-person names on this
    roster collapse to 70 filer groups once co-filing is accounted for, so a
    count would overstate by 83% without a grouping rule. An event needs none.

    ONLY DISCLOSURES ABOUT THIS COMPANY, since 2026-09-10. EDGAR lists a
    Schedule 13D/G under every reporting person's CIK as well as the subject's,
    so a company that files about somebody else appears in its own index. This
    counted those and called them ">5% disclosures" for the ticker they were
    read under. In the week of 2025-04-09 it would have reported a >5%
    disclosure for RIOT when the filing was Riot Platforms' own, about
    Bitfarms; holder_events posted nine such embeds before the same defect was
    found there.

    THE DISTINCTION IS THE DOCKET NUMBER and it needs no extra request, which
    is what makes it usable in a contributor that must not add fetches. See
    filing_subject.on_own_docket for the measurement and for what it does not
    claim.

    An excluded filing is NEVER SILENT. A week whose only 13D/G were this
    company's own reports ROUTINE with the count and the accessions, because
    otherwise it would read exactly like a week with no filings at all, which
    is the failure the exclusion was written to prevent.
    """
    filings = ctx["filings"].data or {}
    lo, hi = sessions[0].isoformat(), sessions[-1].isoformat()
    out = {}
    for t in TICKERS:
        rows = filings.get(t)
        if rows is None:
            out[t] = mk(c, SOURCE_FAILED, basis="EDGAR submissions fetch failed")
            continue
        week = [r for r in rows
                if r["form"].startswith(HOLDER_FORMS) and lo <= r["filed"] <= hi]
        # A 13D/G IN THIS COMPANY'S INDEX IS NOT NECESSARILY ABOUT IT. EDGAR
        # lists one under every reporting person's CIK as well as the
        # subject's, and this line published ">5% disclosure" under the ticker
        # it was read from. In the week of 2025-04-09 that would have said RIOT
        # had a >5% disclosure when the filing was Riot's own, about Bitfarms.
        hits = [r for r in week if on_own_docket(r["file_no"])]
        off = [r for r in week if not on_own_docket(r["file_no"])]
        # NEVER SILENT, in either branch. A week where three filings were all
        # this company's own must not read the same as a quiet week, or the
        # exclusion becomes the thing it was written to prevent.
        aside = (f"; {len(off)} further 13D/G in this company's index were "
                 f"filed BY it about another issuer, so not counted"
                 if off else "")
        if hits:
            initial = [r for r in hits if not r["form"].endswith("/A")]
            out[t] = mk(c, NOTABLE,
                        figure=f"{len(hits)} >5% disclosure"
                               f"{'s' if len(hits) != 1 else ''}"
                               + (f", {len(initial)} initial" if initial else
                                  ", all amendments"),
                        basis="a 13D is filed within days of crossing 5%; a "
                              "13G reports a position periodically and files "
                              "no event date at all" + aside,
                        sources=[r["url"] for r in hits],
                        detail={"count": len(hits),
                                "forms": sorted({r["form"] for r in hits}),
                                "accessions": [r["accession"] for r in hits],
                                "off_docket": len(off)})
        elif off:
            out[t] = mk(c, ROUTINE,
                        basis=f"no >5% disclosure about this company"
                              f"{aside}",
                        detail={"count": 0, "off_docket": len(off),
                                "off_docket_accessions":
                                    [r["accession"] for r in off]})
        else:
            out[t] = mk(c, ROUTINE, detail={"count": 0, "off_docket": 0})
    return out


# THE REGISTRY. One line per contributor. Adding a component means adding its
# derive function and one entry here; every existing section is untouched, the
# record gains a key, and the convergence denominator grows by one.
#
# btc_context.py and grid_context.py are deliberately absent. They have no
# per-company dimension at all — bitcoin network data and ERCOT demand are not
# facts about a company — so they cannot contribute to a per-company
# convergence count. They belong in the file's market section when a renderer
# exists. THIS IS THE DENOMINATOR CORRECTION: thirteen components, but only
# these contribute per-company verdicts, and two of these publish nothing in a
# typical week.
#
# `publishes` answers "could this contributor have said anything about THIS
# week", which is a different question from "did its fetch work". A source that
# publishes twice a month is silent in most weeks not because nothing happened
# but because nothing was published, and counting it in the denominator would
# make convergence look rarer than it is. Only the two gated contributors
# supply one; everything else is always in the denominator.
#
# `failed` answers "did the part of the source THIS week needed fail", for a
# source whose fetch as a whole did not. It takes the contributor out as
# unfetched, which the renderers warn about, not as unpublished, which they
# call normal.
def threshold_failed(ctx, sessions):
    """Was no file read for this week? Files are fetched oldest first, so an
    outage that starts partway loses exactly the week being reported."""
    by_day = (ctx["threshold"].data or {}).get("by_day") or {}
    return not any(d.isoformat() in by_day for d in sessions)


def ftd_failed(ctx, sessions):
    """Was the period due this week one that could not be read? A period
    belongs to exactly one week, so no later digest would pick it up."""
    data = ctx["ftd"].data or {}
    return any("error" in (data[p] or {}) for p in data
               if period_published_in(p, sessions))


def ftd_publishes(ctx, sessions):
    data = ctx["ftd"].data or {}
    return any(period_published_in(p, sessions) for p in data
               if "error" not in (data[p] or {}))


def short_interest_publishes(ctx, sessions):
    return any(publication_week(s) == sessions[0]
               for s in (ctx["short_interest"].data or {}))


CONTRIBUTORS = [
    {"key": "short_volume", "cadence": DAILY, "needs": ["short_volume"],
     "latency": "T+1", "derive": derive_short_volume},
    {"key": "price", "cadence": DAILY, "needs": ["bars"],
     "latency": "same day", "derive": derive_price},
    {"key": "volume", "cadence": DAILY, "needs": ["bars"],
     "latency": "same day", "derive": derive_volume},
    {"key": "crossings", "cadence": DAILY, "needs": ["bars"],
     "latency": "same day", "derive": derive_crossings},
    {"key": "threshold_list", "cadence": DAILY, "needs": ["threshold"],
     "latency": "T+1", "derive": derive_threshold,
     "failed": threshold_failed},
    {"key": "filings", "cadence": EVENT, "needs": ["filings"],
     "latency": "minutes to hours", "derive": derive_filings},
    {"key": "holders", "cadence": EVENT, "needs": ["filings"],
     "latency": "13D within days of the event; 13G periodic, no event date",
     "derive": derive_holders},
    {"key": "dilution", "cadence": PER_FILING, "needs": ["dilution"],
     "latency": "as filed; cover-page counts lag the balance sheet",
     "derive": derive_dilution},
    {"key": "short_interest", "cadence": TWICE_MONTHLY, "needs": ["short_interest"],
     "latency": "~2 weeks", "derive": derive_short_interest,
     "publishes": short_interest_publishes},
    {"key": "ftd", "cadence": HALF_MONTHLY, "needs": ["ftd"],
     "latency": "2 to 6 weeks", "derive": derive_ftd,
     "publishes": ftd_publishes, "failed": ftd_failed},
]


# ------------------------------------------------------------------ RECORD --

# 2 since 2026-12-22: share counts are placed by filing date, comment letters
# are gone, and `gaps`, `stale_prices` and `never_fired` are new.
SCHEMA = 2

# CONTRIBUTORS ARE NOT ALL INDEPENDENT, AND COUNTING THEM AS THOUGH THEY WERE
# INFLATES CONVERGENCE FOR EXACTLY THE WRONG COMPANY.
#
# price, volume and crossings are three readings of ONE Alpaca bar series. A
# stock that jumps 20% on heavy volume through its 52-week high scores three,
# and it has told you one thing. Measured over the 10-week backfill, the
# co-occurrence against what independence would predict:
#
#     price + volume         5.3x        <- one fact
#     crossings + volume     4.0x        <- one fact
#     short_interest + threshold_list  3.3x
#     short_interest + volume          1.8x
#     short_volume + short_interest    1.4x   <- near-independent, kept apart
#     crossings + short_interest       1.0x
#
# Collapsing the bar-series three into one family moved >=3 from 8 ticker-weeks
# to 5, and dropped VIP's week of four to two — a week whose four components
# were crossings, price, volume and filings, three of them the same event.
#
# The short-side measures are NOT collapsed. Short volume is a flow, short
# interest is a position, fails are a settlement failure and the threshold list
# is a regulatory consequence; they run at 1.0-1.8x, which is what genuinely
# different measurements of a related phenomenon look like. Collapsing those
# would throw away the convergence this digest exists to find.
#
# The filter's whole purpose argues the same way: a big price move on heavy
# volume is the thing a reader CANNOT miss. It should not be what pushes a
# company over the line.
SOURCE_FAMILY = {
    "price": "market",
    "volume": "market",
    "crossings": "market",
}

# MEASURED, NOT CHOSEN. Backfill of 10 complete ISO weeks, 2026-W22 to 2026-W31,
# 19 tickers, 190 ticker-weeks, counting distinct source families:
#
#     families:      0     1     2     3
#     ticker-weeks: 93    60    32     5
#     share:       49%   32%   17%    3%
#
# The decay ratio runs 0.65, 0.53, then 0.16 — a real break between 2 and 3,
# unlike the heartbeat in docs/rejected.md whose healthy and broken populations
# overlapped and admitted no threshold at all.
#
# At >=2 the section names 3.7 companies a week, a fifth of the roster, which is
# a second firehose rather than a filter. At >=3 it names 0.5 a week and is
# EMPTY IN SIX OF THE TEN WEEKS. That is the intended behaviour and not a
# failure: a renderer must print "nothing converged this week" rather than
# dropping the section, because absence is a measurement.
# A LARGE MOVE IS ABSOLUTE **AND** RELATIVE, AND THE SECOND HALF IS NOT
# DECORATION. Derived 2026-08-09 over 53 complete weeks, 959 ticker-weeks, on
# this module's own prior-close-to-last-close return.
#
# AN ABSOLUTE THRESHOLD CANNOT WORK AT ANY VALUE. The mean count is fine
# everywhere and every maximum is a firehose:
#
#     >=10%  mean 8.2/wk  max 17      >=18%  mean 3.6/wk  max 14
#     >=15%  mean 4.8/wk  max 16      >=25%  mean 1.7/wk  max  9
#
# Those maxima are SECTOR WEEKS. The five weeks firing >=8 names have a roster
# median |return| of 22.1% against 7.8% overall — when bitcoin moves 30% every
# miner moves with it, and no absolute number separates "this company had
# news" from "everything moved". Raising the bar makes it worse: it empties
# the ordinary weeks while the sector weeks still name three quarters of the
# roster. That is the same firehose the persistence rule was rejected for,
# arriving from the opposite direction.
#
# The ratio to the roster's own median that week is what differs between the
# two cases. At 18% and 2.0x: mean 2.0/wk, max 6 across 53 weeks, fires in 48
# of them, and names five or more in 2.
#
# IT BEHAVES ON WEEKS IT WAS NOT TUNED FOR, which is the reason to trust it.
# 2026-W27 fired 15 of 19 on a plain 15% rule and fires ZERO here — a sector
# week where nothing stood out. 2026-W16 was a bigger sector week, median
# 19.4%, and still surfaces two: BGDE +66.7% and SLNH +59.2% stood out even
# against that.
#
# NOT SPLIT BY DIRECTION. Down moves are 3.6x more common than up in
# 2026-W22..W31 and 1.04x over the full 53 weeks — the ten-week window was a
# falling stretch, and an asymmetric rule built on it would encode a bear
# market into a permanent constant. The sign sits next to the number instead.
LARGE_MOVE_PCT = 18.0
LARGE_MOVE_ROSTER_MULTIPLE = 2.0
LARGE_MOVE_BASIS = ("53 complete weeks, 959 ticker-weeks; >=18% and >=2.0x "
                    "the roster median fires 2.0/wk, max 6")

CONVERGENCE_THRESHOLD = 3
CONVERGENCE_BASIS = ("10 complete ISO weeks, 2026-W22..2026-W31, 190 "
                     "ticker-weeks; >=3 families = 5 ticker-weeks, 0.5/wk")

# The tier below the threshold. Named in the output but never promoted into the
# convergence section: at >=2 it runs 3.7 companies a week, a fifth of the
# roster, which is the firehose the threshold exists to prevent.
SECONDARY_TIER = 2

# RULES KNOWN TO HAVE FIRED IN A WEEK THAT IS NOT IN digest/. A firing cannot
# be undone, so an entry here never goes out of date.
FIRED_BEFORE_THE_RECORD = {
    "threshold_list": "DRK, 2026-W24 to W28, in the first ten-week backfill",
}


def fired(records):
    return {k for r in records for vs in r["verdicts"].values()
            for k, v in vs.items() if v["level"] == NOTABLE}


def never_fired(records, outdir):
    """Contributors with no finding on record anywhere, or None if unknown.

    An empty section from one of these is indistinguishable from a working one,
    which is the same standing trap as a FORM_TYPES entry that has never
    matched, so both renderers name them.

    DERIVED FROM THE COMMITTED WEEKS, not remembered. The constant this
    replaces had to be edited by hand at the first firing, and went on telling
    every reader that dilution had never fired after it fired for three
    companies in 2026-W33. With no committed week to read, nothing is claimed.
    """
    seen, weeks = fired(records), 0
    for name in sorted(os.listdir(outdir)) if os.path.isdir(outdir) else ():
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(outdir, name), encoding="utf-8") as fh:
                seen |= fired(json.load(fh)["weeks"])
            weeks += 1
        except (OSError, ValueError, KeyError) as e:
            print(f"  {name} could not be read for past firings: "
                  f"{type(e).__name__}")
    if not weeks:
        return None
    return sorted({c["key"] for c in CONTRIBUTORS} - seen
                  - set(FIRED_BEFORE_THE_RECORD))


def demonstrate_cadence_guard():
    """Run the cadence guard with and without itself, and print both.

    THIS IS THE GUARD'S JUSTIFICATION AND IT RUNS ON EVERY INVOCATION, because
    a test that has never failed proves nothing. It is cheap, it needs no
    network, and it is the only place the failure it prevents is visible.

    Restores PERSISTENCE_CADENCES before returning; the widened set must not
    leak into the run.
    """
    reg = {c["key"]: c for c in CONTRIBUTORS}
    print("Cadence guard — persistence eligibility derived from cadence, "
          "not remembered:")
    for key in sorted(reg):
        c = reg[key]
        try:
            mk(c, NOTABLE, persistence={"hits": 4, "of": 5, "direction": "up"})
            verdict = "accepts a persistence claim"
        except DigestError:
            verdict = "REFUSES"
        print(f"    {key:<16} {c['cadence']:<14} {verdict}")

    original = set(PERSISTENCE_CADENCES)
    try:
        PERSISTENCE_CADENCES.update({EVENT, PER_FILING, TWICE_MONTHLY,
                                     HALF_MONTHLY})
        leaked = mk(reg["ftd"], NOTABLE,
                    figure="412,000 peak fails",
                    basis="failed on 8 of 10 settlement dates",
                    persistence={"hits": 8, "of": 10, "direction": "up"})
    finally:
        PERSISTENCE_CADENCES.clear()
        PERSISTENCE_CADENCES.update(original)
    print(f"  With the guard removed, ftd accepts {leaked['persistence']} — "
          f"which reads as a claim about this week and is about a period that "
          f"ended up to six weeks earlier. Nothing downstream could catch it.")
    print()


def build_week(ctx, monday):
    """One week's verdict record. No rendering, no thresholds applied to the
    convergence count — the count is recorded and the threshold is set later,
    from the backfill distribution."""
    sessions = week_sessions(monday)
    record = {
        "schema": SCHEMA,
        "week": iso_week_key(monday),
        "monday": monday.isoformat(),
        "friday": sessions[-1].isoformat(),
        "roster": list(TICKERS),
        "contributors": {},
        "sources": {k: s.summary() for k, s in ctx.items()},
        "gaps": {k: texts for k, s in ctx.items() if (texts := [
            text for day, text in s.gaps if day is None or day in sessions])},
        "stale_prices": stale_prices(ctx, sessions),
        "not_covered": dict(NOT_COVERED),
        "never_fired": None,       # needs digest/, so derive_one() fills it
        "verdicts": {},
        "convergence": {},
    }
    counted = []
    for c in CONTRIBUTORS:
        fetched = all(ctx[n].ok() or ctx[n].status == "partial"
                      for n in c["needs"]) \
            and not c.get("failed", lambda *_: False)(ctx, sessions)
        # Two separate reasons a contributor may not be in the denominator, and
        # they are recorded separately because they mean opposite things. A
        # source that FAILED leaves a hole the reader must be told about; a
        # source that simply did not publish this week is behaving normally.
        published = fetched and c.get("publishes", lambda *_: True)(ctx, sessions)
        record["contributors"][c["key"]] = {
            "cadence": c["cadence"],
            "latency": c["latency"],
            "may_claim_persistence": c["cadence"] in PERSISTENCE_CADENCES,
            "fetched": fetched,
            "published_this_week": published,
            "counted_in_denominator": published,
            "sources": c["needs"],
        }
        if not fetched:
            continue
        if published:
            counted.append(c["key"])
        # Derive even when it did not publish: "no new period this week" is a
        # verdict worth recording, and it is what stops a renderer inferring
        # silence from an absent key.
        verdicts = c["derive"](c, ctx, monday, sessions)
        for ticker, v in verdicts.items():
            record["verdicts"].setdefault(ticker, {})[c["key"]] = v

    # LARGE MOVES. Computed here rather than registered as a contributor, and
    # that is the whole design: a large move on heavy volume through a 52-week
    # high is ALREADY three market-family contributors, and SOURCE_FAMILY
    # collapses them precisely so it reads as one family. Adding a
    # `large_move` key would reintroduce the double-count the collapse exists
    # to prevent — the same event would be one family in the grid and two in
    # the arithmetic. So this is a VIEW over verdicts that already exist: no
    # contributor, no family, no effect on `convergence` below.
    #
    # THE ROSTER MEDIAN IS RECORDED, NOT JUST USED. The rule is relative, so a
    # reader cannot reproduce why a name fired without knowing what the rest
    # of the roster did that week. A threshold that lives only in the code is
    # not a threshold a future article can cite.
    week_returns = {}
    for t in TICKERS:
        d = ((record["verdicts"].get(t, {}).get("price") or {})
             .get("detail") or {})
        if d.get("week_return_pct") is not None:
            week_returns[t] = d["week_return_pct"]
    roster_median = (statistics.median(abs(v) for v in week_returns.values())
                     if week_returns else None)
    record["large_moves"] = {
        "threshold_pct": LARGE_MOVE_PCT,
        "roster_multiple": LARGE_MOVE_ROSTER_MULTIPLE,
        "roster_median_abs_return": (round(roster_median, 1)
                                     if roster_median is not None else None),
        "basis": LARGE_MOVE_BASIS,
        "measured": len(week_returns),
        "movers": [],
    }
    if roster_median:
        for t, r in sorted(week_returns.items(), key=lambda kv: -abs(kv[1])):
            if abs(r) >= LARGE_MOVE_PCT and \
                    abs(r) / roster_median >= LARGE_MOVE_ROSTER_MULTIPLE:
                px = ((record["verdicts"][t].get("price") or {})
                      .get("detail") or {})
                vol = ((record["verdicts"][t].get("volume") or {})
                       .get("detail") or {})
                record["large_moves"]["movers"].append({
                    "ticker": t,
                    "return_pct": r,
                    "roster_multiple": round(abs(r) / roster_median, 2),
                    "close": px.get("close"),
                    "prior_close": px.get("prior_close"),
                    "peak_volume_multiple": vol.get("peak_multiple"),
                    "part_week": over_part(record["stale_prices"].get(t)),
                })

    # The convergence count, recorded WITHOUT a threshold applied. The
    # threshold is set from the backfill distribution, not chosen here.
    for t in TICKERS:
        vs = record["verdicts"].get(t, {})
        hits = sorted(k for k, v in vs.items() if v["level"] == NOTABLE)
        families = sorted({SOURCE_FAMILY.get(k, k) for k in hits})
        record["convergence"][t] = {
            # `count` is the family count and is the one to threshold on.
            # `component_count` is kept beside it because the two disagreeing
            # is itself informative — it means the week's evidence came from
            # one source read several ways.
            "count": len(families),
            "families": families,
            "component_count": len(hits),
            "components": hits,
            "converged": len(families) >= CONVERGENCE_THRESHOLD,
            "not_testable": sorted(k for k, v in vs.items()
                                   if v["level"] == NOT_TESTABLE),
            "source_failed": sorted(k for k, v in vs.items()
                                    if v["level"] == SOURCE_FAILED),
        }
    # THE DENOMINATOR CORRECTION. Thirteen components exist; two have no
    # per-company dimension and are not registered here at all; and of those
    # that are, the fortnightly pair publishes nothing in most weeks. A
    # threshold of "three of thirteen" is really three of about seven, and one
    # set against the wrong denominator is wrong in a way that looks
    # conservative.
    record["denominator"] = {
        "components_in_repo": 13,
        "registered": len(CONTRIBUTORS),
        "families": len({SOURCE_FAMILY.get(k, k) for k in counted}),
        "convergence_threshold": CONVERGENCE_THRESHOLD,
        "threshold_basis": CONVERGENCE_BASIS,
        "fetched": sum(1 for v in record["contributors"].values()
                       if v["fetched"]),
        "counted": len(counted),
        "counted_keys": sorted(counted),
        "not_published": sorted(k for k, v in record["contributors"].items()
                                if v["fetched"] and not v["published_this_week"]),
        "not_fetched": sorted(k for k, v in record["contributors"].items()
                              if not v["fetched"]),
    }
    return record


def monday_of(week_key):
    """'2026-W31' -> the Monday of that ISO week."""
    year, week = week_key.upper().split("-W")
    return date.fromisocalendar(int(year), int(week), 1)


def derive_one(week_key, prior_weeks=1):
    """One week's record, plus the records of the weeks before it.

    `prior_weeks` exists because the interesting claims span weeks — "third
    week running" needs last week's verdict, and the renderers read it from
    here rather than reconstructing it. They are re-derived from source on
    every run, live ones included. digest/*.json is read back for one thing
    only, which rules have ever fired: see never_fired().
    """
    monday = monday_of(week_key)
    weeks = [monday - timedelta(days=7 * i)
             for i in range(prior_weeks, -1, -1)]
    span_start, span_end = weeks[0], weeks[-1] + timedelta(days=4)
    ftd_periods = (len(weeks) // 2) + ftd_monitor.BASELINE_PERIODS + 2
    ctx = gather(span_start, span_end, ftd_periods)
    records = [build_week(ctx, m) for m in weeks]
    records[-1]["never_fired"] = never_fired(
        records, os.environ.get("DIGEST_DIR", "digest"))
    return records, ctx


def gather(span_start, span_end, ftd_periods):
    ctx = {}
    print(f"Fetching sources for {span_start} .. {span_end}")
    for name, fn in [
        ("short_volume", lambda: fetch_short_volume(span_start)),
        ("short_interest", lambda: fetch_short_interest(span_start)),
        ("bars", lambda: fetch_bars(span_start)),
        ("filings", fetch_filings),
        ("threshold", lambda: fetch_threshold(span_start, span_end)),
        ("dilution", fetch_dilution),
        ("ftd", lambda: fetch_ftd(ftd_periods)),
    ]:
        src = fn()
        ctx[name] = src
        print(f"  {name:<16} {src.status:<12} {src.seconds:5.1f}s  "
              f"{src.requests:3d} req  {src.note}")
    name_missing_days(ctx)
    for name, src in ctx.items():
        for _day, text in src.gaps:
            print(f"  MISSING from {name}: {text}")
    return ctx


# ---------------------------------------------------------------- BACKFILL --


def report(records, ctx):
    """Print the distributions the threshold has to be set from."""
    print("\n" + "=" * 72)
    print("CONVERGENCE DISTRIBUTION")
    print("=" * 72)
    print(f"{len(records)} weeks, {len(TICKERS)} tickers, "
          f"{len(CONTRIBUTORS)} registered contributors\n")

    counts = defaultdict(int)
    per_week = []
    for rec in records:
        dist = defaultdict(int)
        for t, cv in rec["convergence"].items():
            dist[cv["count"]] += 1
            counts[cv["count"]] += 1
        per_week.append((rec["week"], dist, rec["denominator"]))

    maxn = max(counts) if counts else 0
    print(f"Counting DISTINCT SOURCE FAMILIES, not contributors — "
          f"{', '.join(sorted(set(SOURCE_FAMILY.values())))} collapses "
          f"{', '.join(sorted(SOURCE_FAMILY))}.\n")
    print(f"{'week':<10}{'denom':>6}  " +
          "".join(f"{'=' + str(i):>5}" for i in range(maxn + 1)) +
          f"   names at >={CONVERGENCE_THRESHOLD}")
    for rec, (wk, dist, den) in zip(records, per_week):
        names = sorted(t for t, cv in rec["convergence"].items()
                       if cv["converged"])
        print(f"{wk:<10}{den['families']:>6}  " +
              "".join(f"{dist.get(i, 0):>5}" for i in range(maxn + 1)) +
              "   " + (", ".join(names) if names
                       else "nothing converged this week"))
    total = sum(counts.values())
    print(f"\n{'pooled':<10}{'':>6}  " +
          "".join(f"{counts.get(i, 0):>5}" for i in range(maxn + 1)))
    print(f"{'':<10}{'':>6}  " +
          "".join(f"{counts.get(i, 0) / total * 100:>4.0f}%"
                  for i in range(maxn + 1)) + "   of all ticker-weeks")

    print("\nTicker-weeks naming a company, by threshold:")
    for k in range(1, maxn + 1):
        n = sum(v for i, v in counts.items() if i >= k)
        print(f"  >={k}: {n:4d} ticker-weeks "
              f"({n / len(records):.1f} per week, "
              f"{n / total * 100:.0f}% of the roster-weeks)")

    print("\n" + "=" * 72)
    print("PER-CONTRIBUTOR NOTABLE RATE")
    print("=" * 72)
    print(f"{'contributor':<18}{'cadence':<15}{'persist':<9}"
          f"{'notable':>8}{'/wk':>7}   {'n/testable':>10}{'failed':>8}")
    for c in CONTRIBUTORS:
        n = sum(1 for rec in records for t in TICKERS
                if rec["verdicts"].get(t, {}).get(c["key"], {}).get("level")
                == NOTABLE)
        nt = sum(1 for rec in records for t in TICKERS
                 if rec["verdicts"].get(t, {}).get(c["key"], {}).get("level")
                 == NOT_TESTABLE)
        sf = sum(1 for rec in records for t in TICKERS
                 if rec["verdicts"].get(t, {}).get(c["key"], {}).get("level")
                 == SOURCE_FAILED)
        print(f"{c['key']:<18}{c['cadence']:<15}"
              f"{'yes' if c['cadence'] in PERSISTENCE_CADENCES else 'no':<9}"
              f"{n:>8}{n / len(records):>7.1f}   {nt:>10}{sf:>8}")

    print("\n" + "=" * 72)
    print("FILINGS SUB-RULES — which one drives the rate")
    print("=" * 72)
    subs = defaultdict(int)
    weeks_with = defaultdict(set)
    for rec in records:
        for t in TICKERS:
            d = rec["verdicts"].get(t, {}).get("filings", {}).get("detail") or {}
            if d.get("filings_in_week"):
                subs["any filing (presence)"] += 1
                weeks_with["any filing (presence)"].add((rec["week"], t))
            if d.get("always_post_items"):
                subs["8-K ALWAYS_POST item"] += 1
            if d.get("press_release_items"):
                subs["8-K press-release item"] += 1
            for name, n in (d.get("by_class") or {}).items():
                if n:
                    subs[f"form class: {name}"] += 1
    roster_weeks = len(records) * len(TICKERS)
    for name in sorted(subs, key=lambda k: -subs[k]):
        print(f"  {name:<30}{subs[name]:>5} ticker-weeks "
              f"({subs[name] / roster_weeks * 100:>4.0f}% of roster-weeks, "
              f"{subs[name] / len(records):>4.1f}/wk)")

    print("\n" + "=" * 72)
    print("PERSISTENCE ACROSS WEEKS")
    print("=" * 72)
    runs = defaultdict(list)
    for rec in records:
        for t in TICKERS:
            for c in CONTRIBUTORS:
                v = rec["verdicts"].get(t, {}).get(c["key"], {})
                if v.get("level") == NOTABLE and v.get("persistence"):
                    runs[(t, c["key"])].append(rec["week"])
    multi = {k: v for k, v in runs.items() if len(v) >= 2}
    if multi:
        for (t, key), weeks in sorted(multi.items(), key=lambda kv: -len(kv[1])):
            print(f"  {t:<6}{key:<16}{len(weeks)} weeks: {', '.join(weeks)}")
    else:
        print("  no ticker qualified on a persistence-carrying contributor in "
              "more than one week")

    # DETAIL KEYS ARE A SHARED NAMESPACE even though the dicts are not, and a
    # renderer keys on them. `baseline_median` meant a volume median to one
    # contributor and a fails-peak median to another; a renderer that matched
    # the first then read a field only the second has died on a KeyError, and
    # would have printed a wrong figure had the field happened to exist.
    # Printed so a collision is visible rather than latent.
    print("\n" + "=" * 72)
    print("DETAIL KEYS SHARED BY MORE THAN ONE CONTRIBUTOR")
    print("=" * 72)
    owners = defaultdict(set)
    for rec in records:
        for t in TICKERS:
            for key, v in rec["verdicts"].get(t, {}).items():
                for field in (v.get("detail") or {}):
                    owners[field].add(key)
    shared = {k: v for k, v in owners.items() if len(v) > 1}
    if shared:
        for field, keys in sorted(shared.items()):
            print(f"  {field:<26} {', '.join(sorted(keys))}")
        print("  Shared is fine where the quantity is the same. Where it is "
              "not, rename — the name is all a renderer has.")
    else:
        print("  None.")

    print("\n" + "=" * 72)
    print("CONTRIBUTOR COVERAGE — untested is not the same as working")
    print("=" * 72)
    # Three states, and collapsing any two of them is the error this section
    # exists to prevent. A contributor that never fetched proves nothing about
    # its rule; one that fetched and never fired has an UNTESTED rule; one that
    # fired is exercised. The middle case is the dangerous one, because an
    # empty section from it looks identical to a working one.
    for c in CONTRIBUTORS:
        weeks_counted = sum(1 for rec in records
                            if rec["contributors"][c["key"]]["counted_in_denominator"])
        weeks_fetched = sum(1 for rec in records
                            if rec["contributors"][c["key"]]["fetched"])
        n = sum(1 for rec in records for t in TICKERS
                if rec["verdicts"].get(t, {}).get(c["key"], {}).get("level")
                == NOTABLE)
        if not weeks_fetched:
            print(f"  {c['key']:<18} NOT FETCHED in any week — says nothing "
                  f"about its rule either way.")
        elif n == 0:
            print(f"  {c['key']:<18} UNTESTED — fetched in {weeks_fetched} "
                  f"week(s), counted in {weeks_counted}, and fired for no "
                  f"company in any of them. Its rule has never been exercised "
                  f"against a real occurrence, so an empty section from it "
                  f"cannot yet be read as a working one.")
    th = ctx["threshold"].data or {}
    ever = sorted({t for h in (th.get("by_day") or {}).values() for t in h})
    print(f"\n  threshold_list: {len(th.get('by_day') or {})} daily files read, "
          f"roster companies ever listed: {', '.join(ever) if ever else 'NONE'}")


def main():
    n = int(os.environ.get("DIGEST_BACKFILL", "0") or 0)
    if not n:
        sys.exit("Set DIGEST_BACKFILL=<weeks>. There is no renderer yet — this "
                 "file derives and records, and nothing else.")

    for problem in watchlist.validate():
        print(f"WARNING: watchlist.py — {problem}")

    demonstrate_cadence_guard()
    weeks = recent_weeks(n)
    span_start, span_end = weeks[0], weeks[-1] + timedelta(days=4)
    # Enough half-month periods to cover the span plus MIN_FLAG_PERIODS of
    # baseline behind it.
    # Enough periods to cover the span plus a full BASELINE_PERIODS window
    # behind its first week, so the earliest week's baseline is as wide as the
    # latest's. A backfill whose first weeks rest on a narrower baseline than
    # its last would report a distribution shaped partly by the fetch.
    ftd_periods = (n // 2) + ftd_monitor.BASELINE_PERIODS + 2

    print(f"Backfilling {n} complete ISO weeks: "
          f"{iso_week_key(weeks[0])} .. {iso_week_key(weeks[-1])}\n")
    t0 = time.time()
    ctx = gather(span_start, span_end, ftd_periods)
    fetch_seconds = time.time() - t0

    records = []
    for monday in weeks:
        rec = build_week(ctx, monday)
        records.append(rec)
        named = sorted(t for t, cv in rec["convergence"].items()
                       if cv["converged"])
        print(f"  {rec['week']}  {rec['monday']}..{rec['friday']}  "
              f"denominator {rec['denominator']['families']} families "
              f"({rec['denominator']['counted']}/"
              f"{rec['denominator']['registered']} contributors)  "
              f"converged: {', '.join(named) if named else 'nothing'}")

    out = {
        "schema": SCHEMA,
        "generated": datetime.now(timezone.utc).replace(
            microsecond=0).isoformat(),
        "note": ("Verdict record for the weekly digest. Re-derived from source, "
                 "never aggregated from posted messages. Figures under "
                 "'detail' carry the baseline they are measured against; a "
                 "level of 'not-testable' means the rule could not be applied, "
                 "which is not the same as 'routine'."),
        "backfill_weeks": n,
        "fetch_seconds": round(fetch_seconds, 1),
        "total_requests": sum(s.requests for s in ctx.values()),
        "weeks": records,
    }
    path = os.environ.get("DIGEST_OUT", "digest_backfill.json")
    with open(path, "w") as fh:
        json.dump(out, fh, indent=1, sort_keys=True)

    report(records, ctx)
    print(f"\nFetched in {fetch_seconds:.1f}s, "
          f"{out['total_requests']} requests. Wrote {path} "
          f"({os.path.getsize(path) / 1024:.0f} KB).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
