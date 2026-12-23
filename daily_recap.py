#!/usr/bin/env python3
"""
Daily post-close recap -> Discord.

Pulls end-of-day OHLCV, builds a performance table and a chart grid, and posts
both to a webhook.

Data source: Twelve Data (free tier, ~800 requests/day; this needs 11).

Not Yahoo/yfinance: Yahoo deprecated its API and discourages scraping, so
anything built on it breaks unpredictably.
Not Stooq: it enforces a low PER-IP daily quota and returns a plain-text
"Exceeded the daily hits limit" body with HTTP 200. GitHub Actions runners
share an Azure IP pool, so that quota is routinely already spent by unrelated
jobs before this one starts. Stooq is kept as a fallback for local runs only.
"""

import csv
import io
import json
import os
import sys
import time
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
try:
    from zoneinfo import ZoneInfo
    EASTERN = ZoneInfo("America/New_York")
except Exception:          # no tzdata: assume EDT
    EASTERN = timezone(timedelta(hours=-4))

import matplotlib
matplotlib.use("Agg")  # headless: no display on the runner
import matplotlib.pyplot as plt
import requests

import watchlist
from webhook_post import send
# ------------------------------------------------------------------ CONFIG

# The watchlist lives in watchlist.py — one record per company, one edit to add
# one. A list: this component uses symbols only.
#
# This previously held a ticker -> Stooq symbol map, which read like a name map
# and was not one. Every value was `ticker.lower() + ".us"` — a transformation,
# not a fact about the company — so it now lives in stooq_symbol() beside the
# fetch that needs it.
TICKERS = watchlist.tickers()

# Volume flagging. Matches the first tier in volume_spike.py so the intraday
# alert and this end-of-day confirmation agree on what "unusual" means.
# Note this figure is CONSOLIDATED (sip), unlike the intraday alerter's IEX
# proxy, so it is the authoritative version of the same signal.
VOLUME_FLAG_TIER = 1.5

# Below this, a consolidated session is too thin for the ratio to mean much.
MIN_FLAG_VOLUME = 50_000

# Chart mode: "intraday" plots the session in the table; "daily" plots
# CHART_DAYS of closes. Intraday requires Alpaca: the fallback providers have
# no usable intraday data, so the chart silently reverts to daily on that path.
CHART_MODE = "intraday"
CHART_INTERVAL = "5Min"
CHART_EXTENDED = False   # True to include 04:00-20:00 ET rather than 09:30-16:00

CHART_DAYS = 60        # trading days shown per sparkline in "daily" mode
VOL_AVG_DAYS = 30      # baseline for the volume comparison

# Sessions behind the `52w` column. Named rather than inlined because
# crossings.py pins its WINDOW to this number and says so — one place to
# change, and a reader can see the two are the same figure.
WINDOW_SESSIONS = 252
GRID_COLS = 2

# Discord mobile wraps a code block past this. A ceiling for every line of the
# message, the header notes included.
LINE_WIDTH = 28

# Panel size in inches, and a ceiling on the overall shape.
#
# Discord caps the HEIGHT of an embedded image, so a tall portrait image is
# displayed narrower — the height limit binds before the width one. Keeping
# the figure near square makes it render at full width in the channel.
# MAX_ASPECT also stops the image degrading if tickers are added later.
PANEL_W = 4.2
PANEL_H = 1.55
MAX_ASPECT = 1.15      # height : width

# ------------------------------------------------------------------ RUNTIME

WEBHOOK_URL = os.environ.get("WEBHOOK_URL_MARKET", "").strip()
# Dry run: build everything, print the table, save the chart, post nothing.
# Lets you validate ticker symbols before creating the webhook.
DRY_RUN = os.environ.get("DRY_RUN", "").strip().lower() in ("1", "true", "yes")
# True on a cron run. Those post completed closes only, each one once. A person
# dispatching the workflow still gets the session in progress, and may repost.
SCHEDULED = os.environ.get("SCHEDULED", "").strip().lower() == "true"
CHART_FILE = "recap.png"
STATE_FILE = Path("recap_state.json")
ALPACA_KEY_ID = os.environ.get("ALPACA_KEY_ID", "").strip()
ALPACA_SECRET = os.environ.get("ALPACA_SECRET_KEY", "").strip()
# Consolidated (all-exchange) data. IEX alone would give a wrong close — it
# sits out the closing auction — and volume a fraction of the real figure.
#
# NOTE: "delayed_sip" is a STREAMING/latest-quote feed name and is rejected by
# the historical bars endpoint with HTTP 400. Historical bars use "sip". Free
# plans are restricted on RECENCY rather than on the feed, so requests ending
# outside the last 15 minutes are generally permitted. Until this long after
# the close the data is still missing the end of the session, so open_session()
# counts the session as open until then.
ALPACA_FEED = "sip"
ALPACA_DELAY_MINUTES = 20
ALPACA_BARS = "https://data.alpaca.markets/v2/stocks/bars"

TWELVEDATA_KEY = os.environ.get("TWELVEDATA_KEY", "").strip()
TWELVEDATA_URL = ("https://api.twelvedata.com/time_series"
                  "?symbol={symbol}&interval=1day&outputsize=300&apikey={key}")
# Free tier allows 8 requests/minute, so pace them.
TWELVEDATA_GAP = 8.0
STOOQ_CSV = "https://stooq.com/q/d/l/?s={symbol}&i=d"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    )
}

UP, DOWN, FLAT = "#3FB950", "#F85149", "#8B949E"


def last_posted():
    """The newest close already posted, or None if there is no usable record.

    None means "post": a repeated table costs less than a missing one.
    """
    try:
        return date.fromisoformat(
            json.loads(STATE_FILE.read_text())["last_close"])
    except FileNotFoundError:
        return None
    except (ValueError, KeyError, TypeError) as e:
        print(f"{STATE_FILE} is unreadable ({type(e).__name__}); ignoring it.")
        return None


def record_posted(day):
    """Record `day` as posted. Never moves the record back to an older close."""
    newest = max(day, last_posted() or day)
    STATE_FILE.write_text(json.dumps({"last_close": newest.isoformat()},
                                     indent=1))


def fetch_alpaca_all(symbols):
    """One call for every ticker. Returns {symbol: [(date, close, volume)]}.

    Returns None (not {}) if the plan can't access the feed, so the caller
    knows to fall back rather than treating it as "no data".
    """
    out, token, pages = {}, None, 0
    now = datetime.now(timezone.utc)
    start = (now - timedelta(days=430)).date().isoformat()
    # Stay clear of the real-time window that free plans can't access.
    end = (now - timedelta(minutes=ALPACA_DELAY_MINUTES)).isoformat(
        timespec="seconds").replace("+00:00", "Z")
    while pages < 6:
        params = {
            "symbols": ",".join(symbols),
            "timeframe": "1Day",
            "start": start,
            "end": end,
            "limit": 10000,
            "feed": ALPACA_FEED,
            "adjustment": "all",
        }
        if token:
            params["page_token"] = token
        try:
            r = requests.get(ALPACA_BARS, params=params, timeout=(10, 30),
                             headers={"APCA-API-KEY-ID": ALPACA_KEY_ID,
                                      "APCA-API-SECRET-KEY": ALPACA_SECRET})
        except requests.RequestException as e:
            print(f"  Alpaca request failed: {type(e).__name__}")
            return None
        if r.status_code in (401, 403):
            print(f"  Alpaca: {ALPACA_FEED} not permitted on this plan "
                  f"(HTTP {r.status_code}) — falling back")
            return None
        if r.status_code != 200:
            print(f"  Alpaca: HTTP {r.status_code} {r.text[:160]} — "
                  f"falling back")
            return None
        data = r.json()
        for symbol, rows in (data.get("bars") or {}).items():
            out.setdefault(symbol, []).extend(rows)
        token = data.get("next_page_token")
        pages += 1
        if not token:
            break

    series = {}
    for symbol, rows in out.items():
        parsed = []
        for b in rows:
            try:
                parsed.append((
                    datetime.fromisoformat(b["t"].replace("Z", "+00:00")).date(),
                    float(b["c"]),
                    float(b.get("v") or 0),
                ))
            except (KeyError, ValueError, TypeError):
                continue
        series[symbol] = sorted(parsed)
    return series


def fetch_twelvedata(symbol):
    """Twelve Data time_series -> [(date, close, volume), ...] oldest first."""
    url = TWELVEDATA_URL.format(symbol=symbol, key=TWELVEDATA_KEY)
    try:
        r = requests.get(url, headers=HEADERS, timeout=(10, 30))
        data = r.json()
    except (requests.RequestException, ValueError) as e:
        print(f"    fetch failed: {type(e).__name__}")
        return []

    if data.get("status") != "ok" or "values" not in data:
        # Surface the provider's own message rather than guessing.
        print(f"    no data: {str(data.get('message', data))[:120]}")
        return []

    rows = []
    for v in data["values"]:
        try:
            rows.append((
                datetime.strptime(v["datetime"][:10], "%Y-%m-%d").date(),
                float(v["close"]),
                float(v.get("volume") or 0),
            ))
        except (ValueError, KeyError, TypeError):
            continue
    return sorted(rows)          # API returns newest first


def fetch_stooq(symbol):
    """Return [(date, close, volume), ...] oldest first, or [] on failure."""
    try:
        r = requests.get(STOOQ_CSV.format(symbol=symbol),
                         headers=HEADERS, timeout=(10, 30))
    except requests.RequestException as e:
        print(f"    fetch failed: {type(e).__name__}")
        return []
    if r.status_code != 200 or not r.text.startswith("Date"):
        # Stooq returns a plain-text error body with HTTP 200 for both unknown
        # symbols and quota exhaustion. Print it — the distinction matters.
        print(f"    no data (HTTP {r.status_code}): {r.text.strip()[:120]!r}")
        return []

    rows = []
    for row in csv.DictReader(io.StringIO(r.text)):
        try:
            rows.append((
                datetime.strptime(row["Date"], "%Y-%m-%d").date(),
                float(row["Close"]),
                float(row["Volume"] or 0),
            ))
        except (ValueError, KeyError):
            continue
    return rows


def stooq_symbol(ticker):
    """Stooq's identifier for a US listing: lowercase ticker plus `.us`.

    A transformation, not a fact about the company, so it belongs here rather
    than in watchlist.py. If a company ever needs an irregular provider symbol,
    that is when it earns a field in the roster.

    Stooq indexes by the symbol in force, and lags renames. If VIP ever returns
    nothing here, try `gree.us` — Stooq may still be filing it under Greenidge.
    This only matters on a local run, since CI reaches Twelve Data first.
    """
    return f"{ticker.lower()}.us"


def fetch_series(symbol):
    """Twelve Data when a key is present, Stooq otherwise."""
    if TWELVEDATA_KEY:
        return fetch_twelvedata(symbol)
    return fetch_stooq(stooq_symbol(symbol))


def fetch_intraday(symbols, session):
    """Bars of one session per symbol, for the day chart. {symbol: [closes]}.

    `session` is the date the table reports, which on a late run is not today.
    """
    now = datetime.now(timezone.utc)
    open_hour = dtime(4, 0) if CHART_EXTENDED else dtime(9, 30)
    close_hour = dtime(20, 0) if CHART_EXTENDED else dtime(16, 0)
    start = datetime.combine(session, open_hour, tzinfo=EASTERN)
    # Bars are stamped with their start and `end` is inclusive, so stop a
    # second short of the close or the first after-hours bar comes too.
    end = min(datetime.combine(session, close_hour, tzinfo=EASTERN)
              - timedelta(seconds=1),
              now - timedelta(minutes=ALPACA_DELAY_MINUTES))
    if end <= start:
        return {}

    out, token, pages = {}, None, 0
    while pages < 6:
        params = {
            "symbols": ",".join(symbols),
            "timeframe": CHART_INTERVAL,
            "start": start.astimezone(timezone.utc).isoformat(
                timespec="seconds").replace("+00:00", "Z"),
            "end": end.astimezone(timezone.utc).isoformat(
                timespec="seconds").replace("+00:00", "Z"),
            "limit": 10000,
            "feed": ALPACA_FEED,
        }
        if token:
            params["page_token"] = token
        try:
            r = requests.get(ALPACA_BARS, params=params, timeout=(10, 30),
                             headers={"APCA-API-KEY-ID": ALPACA_KEY_ID,
                                      "APCA-API-SECRET-KEY": ALPACA_SECRET})
        except requests.RequestException as e:
            print(f"  intraday fetch failed: {type(e).__name__}")
            return out
        if r.status_code != 200:
            print(f"  intraday: HTTP {r.status_code} — chart falls back to daily")
            return out
        data = r.json()
        for symbol, rows in (data.get("bars") or {}).items():
            out.setdefault(symbol, []).extend(
                float(b["c"]) for b in rows if b.get("c") is not None)
        token = data.get("next_page_token")
        pages += 1
        if not token:
            break
    return out


def summarise(label, rows):
    """Reduce a price series to the figures shown in the table.

    The `52w` column is computed over whatever history exists, so a company
    that listed six weeks ago gets a position within a SIX-WEEK range under a
    column labelled 52w. `short` marks that, and the caller names the tickers
    — crossings.py has always marked the same condition with `~`, and its
    docstring claimed the two "cannot disagree about what 52 weeks means".
    They agreed on the window and disagreed on what to do when it was not
    there, which is a harder disagreement to notice than an outright one.

    The two still differ, deliberately: crossings SKIPS a ticker below its
    MIN_BARS floor because a crossing measured against 37 sessions is not a
    52-week crossing, while the recap keeps the row because close, change and
    volume are unaffected — only this one column is caveated.
    """
    if len(rows) < 2:
        return None
    closes = [c for _, c, _ in rows]
    vols = [v for _, _, v in rows]
    last, prev = closes[-1], closes[-2]

    window = closes[-WINDOW_SESSIONS:]          # ~1 trading year
    vol_base = vols[-VOL_AVG_DAYS - 1:-1] or [0]
    avg_vol = sum(vol_base) / len(vol_base)

    return {
        "label": label,
        "date": rows[-1][0],
        "close": last,
        "pct": (last - prev) / prev * 100 if prev else 0.0,
        "vol": vols[-1],
        "vol_x": (vols[-1] / avg_vol) if avg_vol else 0.0,
        "hi": max(window),
        "lo": min(window),
        "bars": len(window),
        "short": len(window) < WINDOW_SESSIONS,
        "series": closes[-CHART_DAYS:],
        "prev_close": prev,
        "intraday": None,          # filled in later when available
    }


def split_current(stats):
    """(rows from the newest session, rows older than it).

    A renamed ticker keeps returning its old bars, so an old close arrives
    looking exactly like tonight's. ANY posted $2.89 every night for three
    months after it became DRK. Only the date tells them apart, so an old row
    is kept out of everything that presents a figure as current: the table's
    numbers, the volume flags and the chart.
    """
    latest = max(s["date"] for s in stats)
    return ([s for s in stats if s["date"] == latest],
            [s for s in stats if s["date"] != latest])


def open_session():
    """Today's date if a bar for today would be incomplete, else None.

    The providers return the current, incomplete session. A partial bar looks
    like a real one except the volume is a fraction of normal, which silently
    corrupts both the % change and the volume ratio.

    ALPACA_DELAY_MINUTES past the close, because the request ends that long
    before now: a run at 16:04 ET headed "Close" was missing the final minutes.
    """
    now = datetime.now(EASTERN)
    complete = datetime.combine(now.date(), dtime(16, 0), tzinfo=EASTERN) \
        + timedelta(minutes=ALPACA_DELAY_MINUTES)
    return now.date() if now < complete else None


def note(head, items):
    """`head` and a comma-separated list, broken between items to fit a phone."""
    lines = [head]
    for i, item in enumerate(items):
        item += "," if i < len(items) - 1 else ""
        if len(lines[-1]) + 1 + len(item) > LINE_WIDTH:
            lines.append(f"  {item}")
        else:
            lines[-1] += f" {item}"
    return "\n".join(lines)


def human_vol(v):
    for div, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if v >= div:
            return f"{v/div:.1f}{suffix}"
    return f"{v:.0f}"


def flagged(stats, partial):
    """Tickers whose completed-session volume was unusual.

    Returns [] for a partial session: today's incomplete volume against a
    full-day average understates every ratio, so flagging would be wrong.
    """
    if partial:
        return []
    return sorted(
        (s for s in stats
         if s["vol_x"] >= VOLUME_FLAG_TIER and s["vol"] >= MIN_FLAG_VOLUME),
        key=lambda s: s["vol_x"], reverse=True)


def build_table(stats, partial=False, old=()):
    """Monospace table, sized for a phone.

    `old` rows go last, with a dash for the close and the date of the last
    real one. The date takes the other columns' space: none of them means
    anything for a session the ticker has no bar for.

    Discord mobile wraps code blocks past ~28 characters. Absolute volume is
    dropped from the grid — the x30d ratio is the actual signal, and the raw
    share count is repeated for flagged names in the footer where it matters.
    """
    hot = {s["label"] for s in flagged(stats, partial)}
    stats = sorted(stats, key=lambda s: s["pct"], reverse=True)
    lines = [f"{'':5}{'Close':>6}{'Chg':>7}{'Vol':>5} {'52w':>3}"]
    lines.append("-" * 28)
    for s in stats:
        span = s["hi"] - s["lo"]
        pos = ((s["close"] - s["lo"]) / span * 100) if span else 0
        mark = "*" if s["label"] in hot else " "
        # `~` sits against the 52w figure rather than the ticker, because that
        # is the only column a short window affects — close, change and volume
        # are unaffected by how much history exists behind them.
        short = "~" if s.get("short") else ""

        # TWO FIELDS DROP THEIR DECIMAL RATHER THAN THEIR WIDTH. A close over
        # 999.99 needs seven characters at 2dp and a ratio over 99.9 needs six
        # at 1dp, and either one pushed the row to 29 once `~` took the last
        # spare character. Both are measured, not hypothetical: the ticker
        # field was never the constraint — `:<5` already pads MARA and VIP to
        # five, so a five-character symbol like GOOGL costs nothing.
        #
        # Precision is given up exactly where it stops mattering. Cents on a
        # four-figure share price and the difference between 123x and 123.4x
        # are not what anyone reads this table for; a wrapped row on mobile
        # costs every column at once.
        close = (f"{s['close']:>6.2f}" if s["close"] < 1000
                 else f"{s['close']:>6.0f}")
        volx = (f"{s['vol_x']:>4.1f}x" if s["vol_x"] < 100
                else f"{min(s['vol_x'], 9999):>4.0f}x")
        lines.append(
            f"{s['label']:<5}{close}{s['pct']:>6.1f}%{volx}{mark}"
            f"{pos:>3.0f}{short}"
        )
    for s in sorted(old, key=lambda s: s["label"]):
        lines.append(f"{s['label']:<5}{'-':>6}  last {s['date']:%d %b}")
    return "\n".join(lines)


def build_chart(stats):
    """Grid of sparklines. Returns PNG bytes.

    In intraday mode each panel is one session with a dashed line at the
    previous close, and the fill sits between the two — so the shaded area
    reads directly as gain or loss on the day. Colour is driven by the same
    figure shown in the title, unlike daily mode where a 60-day direction and
    a one-day percentage could disagree.
    """
    n = len(stats)
    rows = (n + GRID_COLS - 1) // GRID_COLS
    width = GRID_COLS * PANEL_W
    height = min(rows * PANEL_H, width * MAX_ASPECT)
    fig, axes = plt.subplots(rows, GRID_COLS, figsize=(width, height))
    fig.patch.set_facecolor("#0D1117")
    axes = axes.flatten() if n > 1 else [axes]

    intraday_used = 0
    for ax, s in zip(axes, stats):
        series = s.get("intraday") or s["series"]
        is_intraday = bool(s.get("intraday"))
        intraday_used += is_intraday

        if is_intraday:
            # Title and colour now describe the same thing: the day's move.
            colour = UP if s["pct"] >= 0 else DOWN
            baseline = s.get("prev_close") or series[0]
        else:
            colour = UP if series[-1] >= series[0] else DOWN
            baseline = min(series)

        ax.plot(series, color=colour, linewidth=1.4)
        ax.fill_between(range(len(series)), series, baseline,
                        color=colour, alpha=0.12)

        if is_intraday and s.get("prev_close"):
            ax.axhline(s["prev_close"], color=FLAT, linewidth=0.8,
                       linestyle=(0, (4, 3)), alpha=0.7)
            # Keep the previous close on screen even on a big gap.
            lo = min(min(series), s["prev_close"])
            hi = max(max(series), s["prev_close"])
            pad = (hi - lo) * 0.08 or hi * 0.01
            ax.set_ylim(lo - pad, hi + pad)

        ax.set_title(f"{s['label']}  {s['pct']:+.1f}%",
                     color="#E6EDF3", fontsize=11, pad=4)
        ax.set_facecolor("#0D1117")
        for spine in ax.spines.values():
            spine.set_visible(False)
        ax.tick_params(left=False, bottom=False,
                       labelleft=False, labelbottom=False)

    for ax in axes[n:]:
        ax.set_visible(False)

    # Dated, not "today's": a late run charts an earlier session.
    session = f"{stats[0]['date']:%a %d %b} session"
    if intraday_used == n and n:
        window = "04:00-20:00 ET" if CHART_EXTENDED else "09:30-16:00 ET"
        caption = f"{session}  {window}   - - -  previous close"
    elif intraday_used:
        caption = f"{session} ({intraday_used}/{n}); rest {CHART_DAYS}-day close"
    else:
        caption = f"{CHART_DAYS}-day close"
    fig.suptitle(caption, color=FLAT, fontsize=10, y=0.995)

    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=130, facecolor=fig.get_facecolor())
    plt.close(fig)
    return buf.getvalue()


def post(text, png):
    """Discord webhook, multipart so the chart embeds inline."""
    payload = {"content": f"```\n{text}\n```"}
    try:
        r = send(
            WEBHOOK_URL,
            data={"payload_json": json.dumps(payload)},
            files={"file": ("recap.png", png, "image/png")},
            timeout=30,
        )
    except requests.RequestException as e:
        print(f"webhook failed: {type(e).__name__}")
        return False
    if r.status_code >= 300:
        print(f"webhook returned {r.status_code}: {r.text[:200]}")
        return False
    return True


def main():
    if DRY_RUN:
        print("DRY RUN — nothing will be posted.\n")
    elif not WEBHOOK_URL:
        sys.exit("WEBHOOK_URL_MARKET is not set.")

    # `missing` and `thin` were one list. A ticker whose fetch returned
    # nothing and one that listed yesterday both printed as "no data", which
    # reads as a fault for a company that is simply new. summarise() declines
    # below two bars either way, so the bar count is what separates them.
    stats, missing, thin = [], [], []
    alpaca, source = None, "unknown"
    # Read once, before the fetch, so every ticker gets the same answer.
    in_progress = open_session()

    def record(label, rows):
        """Bank a summary, or file the failure under why it failed."""
        # A cron run delayed into the next session would otherwise post that
        # day's partial figures, and the close it was for would never appear.
        done = [r for r in rows if not (SCHEDULED and r[0] == in_progress)]
        summary = summarise(label, done)
        if summary:
            stats.append(summary)
        elif rows:
            thin.append((label, len(done)))
        else:
            missing.append(label)

    if ALPACA_KEY_ID and ALPACA_SECRET:
        print(f"Trying Alpaca ({ALPACA_FEED})...")
        alpaca = fetch_alpaca_all(list(TICKERS))

    if alpaca:
        # One request for everything; no per-minute pacing needed.
        source = f"Alpaca {ALPACA_FEED}"
        print(f"Source: {source} — {len(alpaca)} symbol(s)\n")
        for label in TICKERS:
            record(label, alpaca.get(label, []))
    else:
        source = "Twelve Data" if TWELVEDATA_KEY else "Stooq"
        if ALPACA_KEY_ID:
            print(f"Falling back to {source}.\n")
        else:
            print(f"Source: {source}\n")
        if source == "Twelve Data":
            print("  NOTE: Twelve Data's free tier lags intraday. Observed "
                  "2026-07-30: it reported IREN at 7.6M shares while "
                  "consolidated volume was 46.0M. Treat same-day volume and "
                  "x30d as unreliable from this source.\n")
        for i, label in enumerate(TICKERS):
            if TWELVEDATA_KEY and i:
                time.sleep(TWELVEDATA_GAP)   # 8 req/min free-tier ceiling
            print(f"  {label}...")
            record(label, fetch_series(label))

    if not stats:
        sys.exit("No data for any ticker; not posting.")

    # Stooq publishes EOD bars with a lag. Report the date actually shown
    # rather than implying the numbers are from today.
    current, old = split_current(stats)
    latest = current[0]["date"]

    if SCHEDULED:
        posted = last_posted()
        if posted and latest <= posted:
            print(f"Newest completed close is {latest}; {posted} is already "
                  f"posted. Nothing to post.")
            return

    partial = latest == in_progress
    if partial:
        header = (f"INTRADAY {latest:%a %d %b}\n"
                  f"open, figures are partial")
    else:
        header = f"Close {latest:%a %d %b}"
    if missing:
        header += "\n" + note("no data:", missing)
    if thin:
        header += "\n" + note("too new to summarise:",
                              [f"{t} {n}bar" for t, n in sorted(thin)])
    short = sorted(s["label"] for s in current if s.get("short"))
    if short:
        # Named, not just marked. The `~` says which row is caveated; this
        # says what the caveat is, and both are needed — the same pairing
        # crossings.py uses for the identical condition.
        header += "\n" + note(f"~ 52w over <{WINDOW_SESSIONS} sessions:",
                              short)
    if old:
        header += "\n" + note("no new price:",
                              sorted(s["label"] for s in old))

    header += f"\nvia {source}"
    text = header + "\n\n" + build_table(current, partial, old)

    hot = flagged(current, partial)
    if hot:
        text += "\n\n* unusual volume"
        for s in hot:
            text += f"\n  {s['label']:<5}{s['vol_x']:>5.1f}x {human_vol(s['vol'])}"
    elif not partial:
        text += "\n\nNo unusual volume."
    text += "\n\nVol = x30d avg\n52w = % of range"
    print(f"\n{text}\n")

    if CHART_MODE == "intraday" and alpaca:
        bars = fetch_intraday([s["label"] for s in current], latest)
        for s in current:
            got = bars.get(s["label"]) or []
            if len(got) >= 3:          # too few points to be a meaningful line
                s["intraday"] = got
        have = sum(1 for s in current if s["intraday"])
        print(f"Intraday chart data: {have}/{len(current)} ticker(s)")

    png = build_chart(current)
    with open(CHART_FILE, "wb") as fh:
        fh.write(png)
    print(f"Chart written to {CHART_FILE} ({len(png)/1024:.0f}KB).")

    if DRY_RUN:
        print(f"Dry run complete: {len(stats)} ticker(s) resolved, "
              f"{len(old)} without a new price, {len(missing)} failed, {len(thin)} too new. "
              f"Download the artifact to see the chart.")
        return

    if post(text, png):
        print(f"Posted recap for {len(stats)} ticker(s).")
        if not partial:
            record_posted(latest)
    else:
        sys.exit("Post failed.")


if __name__ == "__main__":
    main()
