#!/usr/bin/env python3
"""
52-week high/low crossings -> Discord.

Alerts when a watchlist ticker closes beyond its own 52-week extreme. Silent
otherwise, which is most days.

WHY HYSTERESIS IS THE WHOLE DESIGN
A naive rule — "close above the prior 252-day high" — fires every session while
a stock grinds in one direction, and several of these do. Measured over 297
sessions of real bars, a naive rule produced 253 alerts across eleven tickers;
IREN alone accounted for 38 highs and DRK for 32 lows.

Alerting daily on the same move is not a signal, it is a stock ticker. So an
alert ARMS only once the price has returned to the middle of its range
(REARM_LOW..REARM_HIGH). The same measurement put that at 55 alerts — 78%
quieter, roughly one a week across the whole watchlist.

WHAT A CROSSING IS AND IS NOT
It is a closing price beyond the extreme of the prior 252 sessions. It is not
an intraday touch, and it is not adjusted for anything except splits and
dividends, which Alpaca handles via adjustment=all.

EVERY CLOSE IS GRADED ONCE, IN ORDER
Scheduled runs arrive up to hours late, so the newest daily bar can belong to
a session still trading: runs on 2026-12-02 and 2026-12-15 graded mid-session
prices as closes. completed() drops today's bar until the close is available,
and ungraded() then hands over every session since the last one recorded, so
the day a late run missed is graded by the next one, as its own run would have.

Note what these companies actually do: single-session moves of +112% (DRK),
+94% (SLNH) and +84% (NUAI) all occur inside the measured window, none of them
at a split date. A 52-week high here is a lower bar than it would be for an
ordinary equity, and the hysteresis is what keeps it meaningful.

THREE REASONS A TICKER IS ABSENT, NOT ONE
A company listed six weeks ago, a company whose feed failed, and a company that
has reported for years and returned three bars today are different findings.
They were one line — "No data this run" — which reads as a fault for all three.
See classify(). The distinction survives in the post, not only the log: a
reader looking at an absent ticker is asking the same question this component
answers correctly for every ticker it does report, where a window shorter than
WINDOW carries a `~`.

Companion to daily_recap.py, which shows position in the 52-week range as a
column every day. This fires only on the boundary, and to a different channel.
Both now mark a short window with `~` and name the tickers, so the claim that
the two cannot disagree about what "52 weeks" means holds for the missing case
as well as the present one — they previously agreed on the window and
disagreed on what to do when it was not there.

They still differ in one deliberate place: this component SKIPS a ticker below
MIN_BARS, because a crossing measured against 37 sessions is not a 52-week
crossing, while the recap keeps the row, because close, change and volume do
not depend on how much history sits behind them. Only its 52w column is
caveated.
"""

import json
import os
import sys
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
try:
    from zoneinfo import ZoneInfo
    EASTERN = ZoneInfo("America/New_York")
except Exception:
    # No tzdata: assume EST. In summer that waits an hour too long, where
    # assuming EDT would grade an open session as closed all winter.
    EASTERN = timezone(timedelta(hours=-5))

import requests

import watchlist
from first_run import (backfill_note, backfilled, baseline_by_cik,
                       held_by_cik, migrate_tickers, prune_unmeasured,
                       summary)
from webhook_post import send

# ------------------------------------------------------------------ CONFIG

# Trading sessions in the lookback. Matches daily_recap.py's `closes[-252:]`
# so the two cannot disagree about what "52 weeks" means.
WINDOW = 252

# Calendar days of bars to request. 430 comfortably covers 252 sessions plus
# weekends and holidays — measured, not assumed: every ticker came back with
# 297 bars, WYFI with 247 as a 2025 listing.
FETCH_DAYS = 430

# After an alert, suppress further alerts in that direction until the price has
# returned inside this band of its range. This is the noise control; see the
# module docstring for the measured effect.
REARM_LOW, REARM_HIGH = 25.0, 75.0

# Below this many bars a ticker has no usable window and is skipped entirely
# rather than compared against a few weeks of history.
MIN_BARS = 60

# Sessions a ticker's newest bar may trail the rest of the roster before ops is
# told. Measured over 95 saved states, 2026-08-05 to 2026-12-21: no live ticker
# ever trailed by even one, and ANY trailed by 65 after it became DRK. Any
# value from 1 up fires on exactly that one episode; 3 also rides out a short
# trading halt.
STALE_SESSIONS = 3

# Most sessions one run will catch up on, per ticker, newest kept. One trading
# week. Bounded because a crossing is news: a ticker whose symbol is repaired
# after three months would otherwise announce months of old closes at once,
# and enough of them would overflow the embed and fail on every retry. The
# longest gap in 96 saved states, 2026-07-31 to 2026-12-21, was two sessions.
CATCHUP_SESSIONS = 5

STATE_FILE = Path(os.environ.get("CROSSINGS_STATE", "crossings_state.json"))

# ----------------------------------------------------------------- RUNTIME

# Alerts channel, falling back to market data. A crossing is an event, which is
# why it does not ride along in the recap's daily table.
WEBHOOK_URL = (os.environ.get("WEBHOOK_URL_ALERTS", "").strip()
               or os.environ.get("WEBHOOK_URL_MARKET", "").strip())
OPS_WEBHOOK_URL = os.environ.get("WEBHOOK_URL_OPS", "").strip()
ALPACA_KEY_ID = os.environ.get("ALPACA_KEY_ID", "").strip()
ALPACA_SECRET = os.environ.get("ALPACA_SECRET_KEY", "").strip()
DRY_RUN = os.environ.get("DRY_RUN", "").strip().lower() in ("1", "true", "yes")

ALPACA_BARS = "https://data.alpaca.markets/v2/stocks/bars"
ALPACA_FEED = "sip"
ALPACA_DELAY_MINUTES = 20
SESSION_CLOSE = dtime(16, 0)   # Eastern. An early close only waits longer.

GREEN, RED, GREY = 0x3FB950, 0xF85149, 0x5A6672


# ------------------------------------------------------------------- STATE


def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except json.JSONDecodeError:
            pass
    return {}


def save_state(state):
    """Written whole or not at all: the workflow persists after a failed run."""
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True))
    tmp.replace(STATE_FILE)


def save_stale_record(state):
    """After a failed crossings post, keep only what ops was already told.

    The stale-price notice went out before the crossings post, so losing its
    record would repeat it every run. Everything else stays as it is on disk,
    which is what makes the next run grade and post the same sessions again.
    """
    disk, told = load_state(), state.get("stale", {})
    if disk.get("stale", {}) == told:
        return
    disk["stale"] = told
    save_state(disk)


# ------------------------------------------------------------------- FETCH


def fetch(symbols):
    """{symbol: [(date, close)]} oldest first, or None if the feed is refused."""
    out, token, pages = {}, None, 0
    now = datetime.now(timezone.utc)
    start = (now - timedelta(days=FETCH_DAYS)).date().isoformat()
    end = (now - timedelta(minutes=ALPACA_DELAY_MINUTES)).isoformat(
        timespec="seconds").replace("+00:00", "Z")
    while pages < 6:
        params = {"symbols": ",".join(symbols), "timeframe": "1Day",
                  "start": start, "end": end, "limit": 10000,
                  "feed": ALPACA_FEED, "adjustment": "all"}
        if token:
            params["page_token"] = token
        try:
            r = requests.get(ALPACA_BARS, params=params, timeout=(10, 30),
                             headers={"APCA-API-KEY-ID": ALPACA_KEY_ID,
                                      "APCA-API-SECRET-KEY": ALPACA_SECRET})
        except requests.RequestException as e:
            print(f"  Alpaca request failed: {type(e).__name__}")
            return None
        if r.status_code != 200:
            print(f"  Alpaca: HTTP {r.status_code} {r.text[:160]}")
            return None
        data = r.json()
        for sym, rows in (data.get("bars") or {}).items():
            out.setdefault(sym, []).extend(rows)
        token = data.get("next_page_token")
        pages += 1
        if not token:
            break

    series = {}
    for sym, rows in out.items():
        parsed = []
        for b in rows:
            try:
                parsed.append((
                    datetime.fromisoformat(b["t"].replace("Z", "+00:00")).date(),
                    float(b["c"])))
            except (KeyError, ValueError, TypeError):
                continue
        series[sym] = sorted(parsed)
    return series


# ---------------------------------------------------------------- ANALYSIS


def completed(series, now):
    """`series` without bars from a session whose close is not available yet.

    A daily bar for an open session looks exactly like a finished one. The
    feed is asked for data up to ALPACA_DELAY_MINUTES ago, so today's bar is
    not a close until that long after 16:00 Eastern. `now` must be taken
    BEFORE the fetch, or a fetch at 16:19 could be judged at 16:20.
    """
    at = (now - timedelta(minutes=ALPACA_DELAY_MINUTES)).astimezone(EASTERN)
    today = now.astimezone(EASTERN).date()
    closed = at.date() == today and at.time() >= SESSION_CLOSE
    return {sym: [r for r in rows if r[0] < today or (closed and r[0] == today)]
            for sym, rows in series.items()}


def ungraded(rows, last_seen):
    """(indexes into rows still to grade, oldest first; how many were dropped).

    With no recorded session only the newest close is graded: anything older
    predates the watch, and announcing it would assert an event nobody saw.
    """
    if not last_seen:
        return [len(rows) - 1], 0
    todo = [i for i, (d, _) in enumerate(rows) if d.isoformat() > last_seen]
    kept = todo[-CATCHUP_SESSIONS:]
    return kept, len(todo) - len(kept)


def measured_tickers(tickers, young, missing):
    """Tickers this run actually assessed — the ones that reached setdefault.

    The survivors are the roster minus the young and the unusable. `young` is
    [(ticker, bars)], `missing` is a flat list. main() also takes out the
    tickers with no close for the newest session, which are not graded either.

    A ticker below MIN_BARS is the case that matters, and it is not a fault:
    the component has simply not seen enough of it to say anything. Recording
    it as established anyway is what would let SPCX arrive armed on the run it
    finally clears the floor.
    """
    return set(tickers) - {t for t, _ in young} - set(missing)


def initial_flags(ticker, newly_watched, crossed):
    """The armed flags a ticker gets the first time it is stored.

    A NEWLY WATCHED TICKER IS DISARMED IN THE DIRECTION IT IS ALREADY
    CROSSING, and only that one. A company added while sitting above its
    52-week high did not cross anything while we were watching — the crossing
    predates the watch, so announcing it asserts an event that did not happen.

    DISARMING BOTH DIRECTIONS WOULD BE WORSE THAN THE BUG IT FIXES, and an
    earlier version of this did. Re-arming needs `REARM_LOW <= pos <=
    REARM_HIGH`, so a ticker added at 85% of its range — crossing nothing,
    suppressing nothing, logging nothing — would have `armed_hi` False and
    never recover it until the price fell back to 75%. A genuine breakout the
    next day, observed start to finish, would be silently dropped: the exact
    direction of failure this whole rule exists to avoid, reached without any
    unusual conditions.
    """
    if ticker not in newly_watched:
        return {"armed_hi": True, "armed_lo": True}
    return {"armed_hi": crossed != "H", "armed_lo": crossed != "L"}


def classify(ticker, rows, state):
    """Why a ticker produced no reading: 'ok', 'young', 'regressed' or 'nodata'.

    THESE ARE THREE DIFFERENT MEASUREMENTS AND WERE ONE LABEL. A company
    listed six weeks ago and a company whose price feed failed both used to
    appear as "No data this run", which reads as a fault in both cases. One of
    them is not a fault — it is a fact about the company, and the same kind of
    fact this component already reports for every ticker it does cover, where
    a window shorter than WINDOW gets a `~`. Below MIN_BARS the grading simply
    stopped and the ticker fell off the edge.

    'young' vs 'regressed' is the part that has to be right in the general
    case rather than for whichever company happens to be new today. Bar count
    alone cannot separate them: three bars looks identical whether the company
    listed on Tuesday or the feed returned a stub. STATE separates them. A
    ticker only gets an entry here once it has been assessed successfully, so
    an entry means it HAS had enough history — and a ticker that once had 300
    sessions and now has 3 has not become young. That is a source failure
    wearing a young company's shape, and it is reported as one.

    Returns (verdict, bars). `bars` is the count actually received, so the log
    and the post can state the measurement rather than assert an absence.
    """
    bars = len(rows)
    if bars == 0:
        return "nodata", 0
    if bars >= MIN_BARS:
        return "ok", bars
    # Seen before with a usable window, and now too short. Not youth.
    if state.get(ticker, {}).get("last_seen"):
        return "regressed", bars
    return "young", bars


def sessions_behind(ticker, series, state):
    """(sessions its newest bar trails the roster by, date of that bar).

    NOT "DID ANY BARS COME BACK". Alpaca went on returning ANY's history after
    it became DRK, so a three-month-old close passed every check here and
    printed as that night's. Only the DATE of the newest bar shows it.

    The roster's own bars are the calendar, so a market holiday is not a lag.
    The cost is that a feed frozen for every ticker at once is invisible here.

    With no bars at all, the last date this component stored stands in. With
    neither, every session counts and the date is None.
    """
    rows = series.get(ticker) or []
    if rows:
        last = rows[-1][0]
    else:
        seen = state.get(ticker, {}).get("last_seen")
        last = date.fromisoformat(seen) if seen else None
    calendar = {d for bars in series.values() for d, _ in bars}
    return sum(1 for d in calendar if last is None or d > last), last


def stale_changes(tickers, series, state):
    """(newly stale, recovered) against the record in state["stale"].

    [(ticker, sessions, last date)] and [ticker]. ONCE PER EPISODE: a ticker
    already in the record is not raised again until it has recovered.
    """
    told = state.get("stale", {})
    raised, recovered = [], []
    for ticker in sorted(tickers):
        behind, last = sessions_behind(ticker, series, state)
        if behind >= STALE_SESSIONS:
            if ticker not in told:
                raised.append((ticker, behind, last))
        elif ticker in told and behind == 0:
            recovered.append(ticker)
    return raised, recovered


def stale_notice(raised, recovered, names):
    """The ops message, or "" when nothing changed."""
    lines = []
    for ticker, behind, last in raised:
        since = f"last {last.isoformat()}" if last else "none ever received"
        lines.append(f"⚠️ **{ticker}** ({names[ticker]}): no new price for "
                     f"{behind} sessions, {since}")
    if raised:
        lines.append("Usually a ticker change, a halt or a delisting. If the "
                     "ticker changed, update `watchlist.py`. Until then the "
                     "recap, crossings, volume spikes and digest have no "
                     "current price for it.")
    for ticker in recovered:
        lines.append(f"✅ **{ticker}** ({names[ticker]}): prices are back")
    return "\n".join(lines)


def check_stale(tickers, series, state):
    """Tell ops about a ticker whose prices stopped, and when they return.

    Recorded only once the notice is delivered, so a failed webhook retries on
    the next run rather than going quiet.
    """
    raised, recovered = stale_changes(tickers, series, state)
    # ALWAYS a line: a check that prints only when it fires reads the same as
    # one that never ran.
    print(f"\n  price freshness: {len(tickers)} ticker(s) checked, "
          f"{len(raised)} newly stale, {len(recovered)} recovered, "
          f"{len(state.get('stale', {}))} already reported")
    text = stale_notice(raised, recovered, watchlist.names())
    if not text:
        return
    print(text)
    if DRY_RUN:
        print("  price freshness: dry run, not posted.")
        return
    if not OPS_WEBHOOK_URL:
        print("  price freshness: WEBHOOK_URL_OPS is not set, not posted.")
        return
    if not post({"content": text[:2000]}, OPS_WEBHOOK_URL):
        return
    record = state.setdefault("stale", {})
    for ticker, _, last in raised:
        record[ticker] = last.isoformat() if last else None
    for ticker in recovered:
        record.pop(ticker)


def assess(rows):
    """Where the last close in `rows` sits against the prior WINDOW sessions.

    The window EXCLUDES that session, or its close would be compared against
    itself and no crossing could ever be detected.
    """
    today, close = rows[-1]
    prior = rows[-(WINDOW + 1):-1]
    if len(prior) < MIN_BARS - 1:
        return None
    closes = [c for _, c in prior]
    hi, lo = max(closes), min(closes)
    rng = hi - lo

    # How many sessions back the prior extreme was set — a breakout of a
    # months-old high reads differently from one set last week.
    # closes[-1] is the session BEFORE the one graded, so it is 1 back, not 0.
    hi_ago = len(closes) - max(range(len(closes)), key=lambda i: closes[i])
    lo_ago = len(closes) - min(range(len(closes)), key=lambda i: closes[i])

    return {
        "date": today, "close": close, "hi": hi, "lo": lo,
        "pos": ((close - lo) / rng * 100) if rng else 50.0,
        "crossed": "H" if close > hi else ("L" if close < lo else None),
        "margin": ((close - hi) / hi * 100) if close > hi else
                  (((close - lo) / lo * 100) if close < lo else 0.0),
        "ago": hi_ago if close > hi else lo_ago,
        "bars": len(prior) + 1,
        "short": len(prior) + 1 < WINDOW,
    }


# ------------------------------------------------------------------ FORMAT


def build_table(rows):
    """Kept to 24 characters. See the output-width note in the README."""
    out = [f"{'':<5}{'Close':>7}{'':>2}{'Mgn':>7}{'Ago':>5}", "-" * 26]
    for r in rows:
        m = r["m"]
        mark = "~" if m["short"] else " "
        out.append(f"{r['ticker']:<5}{m['close']:>7.2f}{m['crossed']:>2}"
                   f"{m['margin']:>+6.1f}%{m['ago']:>4}{mark}")
    return "\n".join(out)


def build_embed(rows, missing, young=(), behind=(), skipped=None):
    highs = [r for r in rows if r["m"]["crossed"] == "H"]
    lows = [r for r in rows if r["m"]["crossed"] == "L"]
    lines = [f"```\n{build_table(rows)}\n```"]

    for r in rows:
        m = r["m"]
        if m["crossed"] == "H":
            lines.append(f"**{r['ticker']}** closed {m['close']:.2f} on "
                         f"{m['date'].isoformat()}, above its 52-week "
                         f"high of {m['hi']:.2f} set {m['ago']} session(s) "
                         f"earlier")
        else:
            lines.append(f"**{r['ticker']}** closed {m['close']:.2f} on "
                         f"{m['date'].isoformat()}, below its 52-week "
                         f"low of {m['lo']:.2f} set {m['ago']} session(s) "
                         f"earlier")

    # The first close kept is only where the catch-up bound falls, so without
    # this a months-old move reads as having started that day.
    for ticker in sorted({r["ticker"] for r in rows} & set(skipped or {})):
        n, since = skipped[ticker]
        lines.append(f"**{ticker}**: {n} earlier session(s) after {since} "
                     f"were not graded")

    short = [r["ticker"] for r in rows if r["m"]["short"]]
    if short:
        lines.append(f"`~` under {WINDOW} sessions of history, so the window is "
                     f"shorter than 52 weeks: {', '.join(short)}")
    # Stated as a count against the floor, not as an absence. "SPCX 37/60" is a
    # measurement a reader can act on — it says the ticker is fine and roughly
    # when it starts reporting. "No data this run" said neither.
    if young:
        lines.append(
            "Too little history to assess, and not an error — "
            + ", ".join(f"**{t}** {n}/{MIN_BARS} sessions"
                        for t, n in sorted(young))
            + ".")
    if missing:
        lines.append(f"No data this run: {', '.join(sorted(missing))}")
    if behind:
        lines.append("Not graded, no close for the newest session: "
                     + ", ".join(f"**{t}** last {d.isoformat()}"
                                 for t, d in sorted(behind)))

    lines.append(
        f"_Closing prices, split-adjusted. Re-arms only once a ticker returns "
        f"to {REARM_LOW:.0f}–{REARM_HIGH:.0f}% of its range, so a stock grinding "
        f"to new extremes alerts once, not daily._")

    if highs and lows:
        colour = GREY
    elif highs:
        colour = GREEN
    else:
        colour = RED
    return {
        "title": "52-week crossings",
        "description": "\n".join(lines),
        "color": colour,
        "footer": {"text": f"Alpaca {ALPACA_FEED} · {len(highs)} high(s), "
                           f"{len(lows)} low(s) · {WINDOW}-session window"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


def post(payload, url):
    try:
        r = send(url, json=payload, timeout=25)
    except requests.RequestException as e:
        print(f"webhook failed: {type(e).__name__}")
        return False
    if r.status_code >= 300:
        print(f"webhook returned {r.status_code}: {r.text[:200]}")
        return False
    return True


# -------------------------------------------------------------------- MAIN


def main():
    if DRY_RUN:
        print("DRY RUN — nothing posted, state not saved.\n")
    elif not WEBHOOK_URL:
        sys.exit("No webhook set (WEBHOOK_URL_ALERTS or WEBHOOK_URL_MARKET).")
    if not (ALPACA_KEY_ID and ALPACA_SECRET):
        sys.exit("ALPACA_KEY_ID and ALPACA_SECRET_KEY must both be set.")

    for problem in watchlist.validate():
        print(f"WARNING: watchlist.py — {problem}")

    tickers = watchlist.tickers()
    print(f"Fetching {FETCH_DAYS} days of bars for {len(tickers)} tickers...")
    now = datetime.now(timezone.utc)
    series = fetch(tickers)
    if series is None:
        sys.exit("No data from Alpaca. Not posting.")
    series = completed(series, now)
    # The roster's own bars are the calendar, as in sessions_behind().
    newest = max((rows[-1][0] for rows in series.values() if rows), default=None)
    print(f"Newest completed session: {newest}")

    state = load_state()
    for old, new in migrate_tickers(state, watchlist.alt_by_ticker()):
        print(f"  symbol migration: {old} state moved to {new}")
    migrate_tickers(state.get("stale", {}), watchlist.alt_by_ticker())
    first_run = not STATE_FILE.exists()
    # Consulted below when a ticker's armed flags are created for the first
    # time. `first_run` covers a cold start; this covers a company added to a
    # roster the component has been watching for months, which is the shape
    # that cost holder_events 86 posts on 2026-08-14.
    backfill = backfilled(state)
    newly_watched = set(baseline_by_cik(state, watchlist.ciks()))
    if backfill:
        print("\n" + backfill_note("crossings", len(tickers)))
    # The summary moved BELOW the loop: it now names only tickers this run
    # actually measured, and that set does not exist yet here.
    crossed, missing, young, rearmed, behind = [], [], [], [], []
    skipped = {}

    for ticker in sorted(tickers):
        rows = series.get(ticker, [])
        verdict, bars = classify(ticker, rows, state)
        if verdict == "young":
            print(f"  {ticker}: {bars} of {MIN_BARS} session(s) — too little "
                  f"history yet, not an error")
            young.append((ticker, bars))
            continue
        if verdict == "regressed":
            print(f"  {ticker}: {bars} bar(s), but it has reported before — "
                  f"treating as a source failure, not a young listing")
            missing.append(ticker)
            continue
        if verdict == "nodata":
            print(f"  {ticker}: no bars returned")
            missing.append(ticker)
            continue
        if rows[-1][0] < newest:
            # A 52-week window sliding past a frozen price moves its position
            # with no trade behind it, so neither the crossing nor the re-arm
            # would be real. If the bar is only late, the next run catches up.
            print(f"  {ticker}: newest close is {rows[-1][0]}, not graded")
            behind.append((ticker, rows[-1][0]))
            continue
        m = assess(rows)
        if not m:
            # Unreachable while assess() and classify() share MIN_BARS, and
            # kept so they cannot drift apart silently.
            print(f"  {ticker}: {bars} bar(s) but assess() declined — "
                  f"MIN_BARS disagrees between classify() and assess()")
            missing.append(ticker)
            continue

        # A newly watched company starts from its own flags even if an entry is
        # already under its ticker: that entry is another registrant's, and its
        # armed flags would announce a crossing from before the watch.
        if ticker in newly_watched:
            state.pop(ticker, None)
        st = state.setdefault(ticker,
                              initial_flags(ticker, newly_watched, m["crossed"]))
        # A company this component has only now started watching gets the
        # newest close and no catch-up, whatever an entry left under its
        # ticker says: the older sessions predate the watch.
        todo, dropped = ungraded(
            rows, None if ticker in newly_watched else st.get("last_seen"))
        if dropped:
            print(f"  {ticker}: {dropped} session(s) after {st['last_seen']} "
                  f"NOT graded, over the {CATCHUP_SESSIONS}-session catch-up")
            skipped[ticker] = (dropped, st["last_seen"])
        if not todo:
            print(f"  {ticker}: {m['close']:>8.2f}  {m['pos']:>5.1f}% of range  "
                  f"already graded {st['last_seen']}")

        for i in todo:
            m = assess(rows[:i + 1])
            if not m:
                continue
            # Re-arm first: a ticker that has come back through the middle of
            # its range is eligible again, including on the session it crosses.
            if REARM_LOW <= m["pos"] <= REARM_HIGH:
                if (not (st["armed_hi"] and st["armed_lo"])
                        and ticker not in rearmed):
                    rearmed.append(ticker)
                st["armed_hi"] = st["armed_lo"] = True

            fires = False
            if m["crossed"] == "H" and st["armed_hi"]:
                fires, st["armed_hi"] = True, False
            elif m["crossed"] == "L" and st["armed_lo"]:
                fires, st["armed_lo"] = True, False

            flag = m["crossed"] or "-"
            note = "ALERT" if fires else ("suppressed" if m["crossed"] else "")
            print(f"  {ticker}: {m['date']} {m['close']:>8.2f}  "
                  f"{m['pos']:>5.1f}% of range  {flag}  {note}")
            if fires:
                crossed.append({"ticker": ticker, "m": m})
            st["last_seen"] = m["date"].isoformat()

    # A TICKER THIS RUN DID NOT MEASURE IS NOT ESTABLISHED, and here that is
    # not hypothetical: SPCX was recorded on 2026-08-14 while sitting at 46 of
    # MIN_BARS=60 sessions, so on the run it clears the floor `setdefault`
    # would have created it ARMED — `initial_flags` disarms only a ticker in
    # `newly_watched`, and SPCX was no longer in it. It would have announced a
    # 52-week crossing that predates the watch, which is the one assertion
    # this component must never make.
    measured = (measured_tickers(tickers, young, missing)
                - {t for t, _ in behind})
    cik_of = {t: c for t, (c, _) in watchlist.ciks().items()}
    # A ticker with armed flags has been assessed before, so a run where its
    # bars fail to arrive must not un-establish it.
    has_state = held_by_cik(state, watchlist.ciks(), watchlist.alt_by_ticker())
    deferred = prune_unmeasured(state, {cik_of[t] for t in measured if t in cik_of},
                                set(cik_of.values()), has_state)
    if deferred:
        by_cik = {c: t for t, c in cik_of.items()}
        bars = dict(young)
        names = [by_cik.get(c, c) for c in deferred]
        # TWO MEASUREMENTS, TWO LINES. `deferred` mixes tickers below the
        # floor with tickers whose bars did not arrive, and CLAUDE.md is
        # explicit that those must never share a label. An earlier version
        # printed both in the sessions unit with '?' standing in for the
        # count, which gives a source failure the shape of a young listing
        # and fakes the very number that makes the young line benign.
        short = [t for t in names if t in bars]
        failed = [t for t in names if t not in bars]
        if short:
            print(f"\n  first-run record DEFERRED (too little history): "
                  + ", ".join(f"{t} {bars[t]}/{MIN_BARS} sessions"
                              for t in sorted(short)))
        if failed:
            print(f"\n  first-run record DEFERRED (no usable data): "
                  + ", ".join(sorted(failed)))
    newly_watched &= measured
    if newly_watched:
        print()
        print(summary("crossings", sorted(newly_watched)))

    if rearmed:
        print(f"\n  re-armed (back inside {REARM_LOW:.0f}–{REARM_HIGH:.0f}%): "
              f"{', '.join(rearmed)}")
    if young:
        print(f"\n  too little history (under {MIN_BARS} sessions): "
              + ", ".join(f"{t} at {n}" for t, n in young))
    if missing:
        # Unlike dilution.py or comment_letters.py, a missing ticker does not
        # invert the meaning of this post. Those assert something about every
        # company; this one says "these crossed", which stays true. So it is
        # named and the run continues.
        print(f"  no usable data: {', '.join(missing)}")
    if behind:
        print("  not graded, no close for the newest session: "
              + ", ".join(f"{t} last {d}" for t, d in behind))

    check_stale(tickers, series, state)

    crossed.sort(key=lambda r: (r["m"]["date"], r["m"]["crossed"],
                                -abs(r["m"]["margin"])))

    print()
    if not crossed:
        print("No crossings." + ("  (no state file — first run)" if first_run else ""))
        if DRY_RUN:
            print("\nDry run: nothing crossed, so a post would have nothing "
                  "to show.")
        else:
            save_state(state)
        return 0

    print(build_table(crossed))
    embed = build_embed(crossed, missing, young, behind, skipped)

    if DRY_RUN:
        print(f"\nDry run: would post {len(crossed)} crossing(s). "
              f"State not saved.")
        return 0

    if not post({"embeds": [embed]}, WEBHOOK_URL):
        save_stale_record(state)
        print("Post failed. Nothing graded was saved, will retry next run.")
        return 1

    save_state(state)
    # Not len(state): it also carries the `companies` and `stale` records.
    print(f"\nState written: {STATE_FILE.name} "
          f"({sum(1 for k in state if k not in ('companies', 'stale'))} tickers)")
    print(f"Posted {len(crossed)} crossing(s).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
