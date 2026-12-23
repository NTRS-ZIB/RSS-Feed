#!/usr/bin/env python3
"""Tests for volume_spike's series, peaks and choice of session. No network.

WHY THIS EXISTS NOW. `volume_spike.py` had no suite at all, and on 2026-08-26
it started losing alerts. `ratio_for` divides today's cumulative volume by the
baseline's cumulative volume THROUGH THE CURRENT WALL-CLOCK HOUR, so the
denominator grows as the day advances whether or not the stock keeps trading:

    a stock reading R at hour h reads 1 + (R-1) * S(h)/S(h') at a later h'

Nothing re-evaluated a past hour, so when
GitHub stopped delivering this workflow's morning fires the readings for those
hours were never taken. Measured: the first look of a session moved from 09:09
ET (19 of 19 sessions) to 12:49 ET (16 of 16), on distributions that do not
overlap, and two sessions were first looked at after the close.

The fixtures below are the shape that costs an alert: a burst in one hour
followed by ordinary trading. Under the old code a 4.9x at 10:00 read 3.0x by
noon and 2.2x by the close; the tier that reaches Discord depended on when
GitHub felt like delivering a fire.

EVERY CHECK HERE HAS BEEN WATCHED TO FAIL under a named one-line change to
volume_spike.py. The sweep is in backup/local/reviews/.
"""

import contextlib
import io
import json
import os
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# Refuses to load without them, and fetches nothing at import.
os.environ.setdefault("ALPACA_KEY_ID", "offline-suite")
os.environ.setdefault("ALPACA_SECRET_KEY", "offline-suite")

import volume_spike as vs

PASS, FAIL = "PASS", "FAIL"
results = []


def check(name, ok, detail=""):
    results.append((PASS if ok else FAIL, name))
    print(f"  [{PASS if ok else FAIL}] {name}" + (f" - {detail}" if detail else ""))


# A burst at 10:00 on an otherwise ordinary day. 5,000 shares pre-market at
# 04:00, so the extended-hours asymmetry below has something to bite on.
BURST = {4: 5_000.0, 9: 40_000.0, 10: 300_000.0, 11: 20_000.0, 12: 20_000.0}
# Twelve flat baseline sessions: MIN_BASELINE_BARS is 10, so the slot baseline
# is thick enough for the normalised branch to engage from hour 10.
FLAT = [{9: 40_000.0, 10: 30_000.0, 11: 30_000.0, 12: 30_000.0}
        for _ in range(12)]
FULL = [130_000.0] * 12


def metrics(series, hour, volume=None, close=100.0, prev=100.0):
    return {"volume": volume if volume is not None else series[-1][1],
            "hour": hour, "series": series, "close": close, "prev_close": prev}


# A Monday, the Tuesday after it, and the twelve weekdays before both.
MON, TUE = date(2026, 12, 21), date(2026, 12, 22)
HISTORY = [d for d in (date(2026, 12, 3) + timedelta(n) for n in range(18))
           if d.weekday() < 5]
MIDNIGHT = datetime(2026, 12, 22, 0, 47, tzinfo=vs.EASTERN)
NOON = datetime(2026, 12, 22, 12, 30, tzinfo=vs.EASTERN)
FRIDAY = {"date": "2026-12-18", "alerted": {"MARA": 3.0}}


def alpaca(days, closes=None):
    """{ET date: {ET hour: volume}} as the rows Alpaca serves."""
    out = []
    for day in sorted(days):
        for hour, volume in sorted(days[day].items()):
            ts = datetime(day.year, day.month, day.day, hour,
                          tzinfo=vs.EASTERN).astimezone(timezone.utc)
            out.append({"t": ts.strftime("%Y-%m-%dT%H:%M:%SZ"), "v": volume,
                        "c": (closes or {}).get(day, 100.0)})
    return out


def with_history(days):
    return dict(zip(HISTORY, FLAT)) | days


def run_main(days, dry=False, delivered=(True, True), now=NOON, state=FRIDAY,
             pages=None):
    """main() over one ticker with the API, clock and webhook stubbed.

    Returns (state after, embeds sent, log, exit message or None).
    """
    path = Path(tempfile.mkdtemp()) / "spike_state.json"
    path.write_text(json.dumps(state))
    answers = list(delivered)
    pages = iter(pages or [{"bars": {"ABTC": alpaca(with_history(days))}}])
    posts = []

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    def post(embed):
        posts.append(embed)
        return answers.pop(0)

    fakes = {
        "KEY_ID": "k", "SECRET": "s", "WEBHOOK_URL": "hook",
        "DRY_RUN": dry, "STATE_FILE": path, "datetime": Clock,
        "api": lambda _path, _params: next(pages), "post": post,
    }
    kept = {k: getattr(vs, k) for k in fakes}
    for k, v in fakes.items():
        setattr(vs, k, v)
    log, stop = io.StringIO(), None
    try:
        with contextlib.redirect_stdout(log):
            vs.main()
    except SystemExit as e:
        stop = str(e.code)
    finally:
        for k, v in kept.items():
            setattr(vs, k, v)
    return json.loads(path.read_text()), posts, log.getvalue(), stop


def words(embed):
    """Everything in the post a reader takes as prose."""
    return " ".join([embed["title"], embed["description"],
                     embed["footer"]["text"]])


def main():
    print("CUMULATIVE_THROUGH IS NOT ELAPSED_THROUGH")
    # Mutation: `if h <= hour` -> `if vs.SESSION_OPEN.hour <= h <= hour`, i.e.
    # make cumulative_through a copy of elapsed_through. The numerator has
    # always counted pre-market volume (daily_totals sums every bar of the
    # day) while the slot baseline counts only 09:00 onward. Collapsing the
    # two would quietly change the live ratio for every ticker that trades
    # pre-market.
    day = {4: 5_000.0, 9: 40_000.0, 10: 10_000.0}
    check("cumulative_through counts the pre-market hour",
          vs.cumulative_through(day, 10) == 55_000.0,
          f"got {vs.cumulative_through(day, 10):,.0f}")
    check("elapsed_through does not",
          vs.elapsed_through(day, 10) == 50_000.0,
          f"got {vs.elapsed_through(day, 10):,.0f}")

    print("\nTHE SERIES REPRODUCES THE LIVE READING")
    # Mutation: `cumulative_through(today_slots, hour)` -> `elapsed_through(...)`.
    # THE REGRESSION GUARANTEE. The last entry must equal what daily_totals
    # computes for today, or wiring the series in moved a published number
    # while claiming to recover past ones.
    s = vs.session_series(BURST, FLAT, FULL, 12)
    check("the last entry equals today's full volume",
          s[-1][1] == sum(BURST.values()),
          f"{s[-1][1]:,.0f} vs {sum(BURST.values()):,.0f}")
    live_ratio, live_basis = vs.ratio_for(
        sum(BURST.values()), 12,
        [v for v in (vs.elapsed_through(d, 12) for d in FLAT) if v > 0], FULL)
    check("and the last ratio equals ratio_for at that hour",
          abs(s[-1][2] - live_ratio) < 1e-9 and s[-1][3] == live_basis,
          f"series {s[-1][2]:.4f} vs ratio_for {live_ratio:.4f}")

    print("\nTHE DECAY THE BACKFILL EXISTS FOR")
    # Mutation: the whole series loop replaced by a single entry at upto_hour.
    by_hour = {h: r for h, _v, r, _b in s}
    # THROUGH .get(), NOT [], and that is not defensive style. Removing the
    # backfill leaves one entry, and subscripting a missing hour raises
    # KeyError — which takes the suite down instead of failing the check, and
    # a mutation that crashes the harness has shown nothing. The sweep
    # reported exactly that before this was changed.
    check("the series covers every elapsed hour, not just the last",
          {9, 10, 11, 12} <= set(by_hour), f"got hours {sorted(by_hour)}")
    check("THE RATIO DECAYS ACROSS THE SESSION",
          by_hour.get(10, 0) > by_hour.get(11, 0) > by_hour.get(12, 0),
          "  ".join(f"{h}:00 {by_hour[h]:.2f}x" for h in sorted(by_hour)))
    check("the peak hour crosses a tier the last hour does not",
          vs.tier_for(by_hour.get(10, 0)) == 3.0
          and vs.tier_for(by_hour.get(12, 0)) == 1.5,
          f"peak tier {vs.tier_for(by_hour.get(10, 0))}, "
          f"late tier {vs.tier_for(by_hour.get(12, 0))}")

    print("\nTHE NORMALISE GATE STILL HOLDS")
    # Mutation: drop `hour >= NORMALISE_FROM_HOUR` from ratio_for. Hour 09 is
    # one venue's opening sixty minutes; BKKT read 16.8x on 35,588 shares
    # there and was not a spike. Backfilling must not reach behind that gate.
    basis = {h: b for h, _v, _r, b in s}
    check("hours below NORMALISE_FROM_HOUR stay on the full-session basis",
          basis.get(9) == "full-session", f"got {basis.get(9)}")
    check("hours at or above it normalise",
          basis.get(10) == basis.get(12) == "normalised",
          f"got {basis.get(10)}, {basis.get(12)}")

    # Mutation: drop `len(slot_base) >= MIN_BASELINE_BARS`.
    thin = vs.session_series(BURST, FLAT[:3], FULL, 12)
    check("a slot baseline under MIN_BASELINE_BARS falls back",
          {b for _h, _v, _r, b in thin} == {"full-session"},
          f"got {sorted({b for _h, _v, _r, b in thin})}")

    print("\nFLOORS ARE APPLIED PER HOUR, NOT AGAINST THE DAY'S TOTAL")
    # Mutation: in peak_reading, test `m["volume"]` instead of the hour's own
    # `volume`. A morning ratio measured on 5,000 shares must not be qualified
    # by an afternoon that later traded 500,000.
    # THE EARLY HOUR MUST WIN ON RATIO, or the check passes for the wrong
    # reason. The first fixture here gave 10:00 a LOWER ratio than 11:00, so
    # 11:00 was the peak whether the floor was applied per hour or not, and the
    # sweep reported the mutation as not reddened. 10:00 now reads 4.55x on
    # 5,000 shares against 11:00's 3.01x on 605,000.
    tiny_then_busy = {9: 1_000.0, 10: 4_000.0, 11: 600_000.0}
    base = [{9: 1_000.0, 10: 100.0, 11: 200_000.0} for _ in range(12)]
    ss = vs.session_series(tiny_then_busy, base, [201_100.0] * 12, 11)
    # [0] would IndexError when the hour is absent, which is what removing
    # the backfill does — a crash, not a failure, and a crash shows nothing.
    early = next(((h, v, r) for h, v, r, _b in ss if h == 10), (None, 0, 0))
    check("the 10:00 reading is the day's HIGHEST ratio on a tiny volume",
          early[1] < vs.MIN_ALERT_VOLUME
          and early[2] == max(r for _h, _v, r, _b in ss),
          f"{early[1]:,.0f} shares at {early[2]:.2f}x")
    best = vs.peak_reading(metrics(ss, 11))
    check("SO IT IS NOT THE PEAK, despite the highest ratio of the day",
          best is not None and best[0] != 10,
          f"peak hour {best[0] if best else None}")

    # Mutation: drop the `basis == "normalised"` floor from peak_reading.
    # BETWEEN THE TWO FLOORS, which is the only band where the normalised one
    # does any work: 30,000 shares clears MIN_ALERT_VOLUME (25,000) and fails
    # MIN_NORMALISED_VOLUME (46,880) at 3.0x on a normalised basis. The first
    # fixture used 300 shares, which the first floor already rejected, so
    # deleting the second changed nothing and the sweep said so.
    between = vs.session_series({9: 10_000.0, 10: 20_000.0},
                                [{9: 5_000.0, 10: 5_000.0} for _ in range(12)],
                                [20_000.0] * 12, 10)
    at_ten = next(((v, r, b) for h, v, r, b in between if h == 10),
                  (0, 0, "absent"))
    check("the fixture sits between the two volume floors",
          vs.MIN_ALERT_VOLUME <= at_ten[0] < vs.MIN_NORMALISED_VOLUME
          and at_ten[2] == "normalised" and at_ten[1] >= vs.TIERS[0],
          f"{at_ten[0]:,.0f} shares at {at_ten[1]:.1f}x, {at_ten[2]}")
    check("a normalised reading under MIN_NORMALISED_VOLUME is not a peak",
          vs.peak_reading(metrics(between, 10)) is None,
          f"got {vs.peak_reading(metrics(between, 10))}")

    print("\nPEAK SELECTION")
    # Mutation: `ratio > best[2]` -> `ratio >= best[2]`. A tie must go to the
    # earlier hour: the question is when the move started.
    # A GENUINE TIE HAS TO BE CONSTRUCTED, and the first attempt was not one.
    # The baseline is flat, so S(10) = 70,000 and S(11) = 100,000; a tie needs
    # today to trade exactly proportionally between the two hours, which is
    # 210,000 by 10:00 and 300,000 by 11:00. Feeding a quiet hour instead just
    # decays the ratio and tests nothing about ties.
    tied = vs.session_series({9: 40_000.0, 10: 170_000.0, 11: 90_000.0},
                             FLAT, FULL, 11)
    same = [r for _h, _v, r, _b in tied]
    # Both guarded against a one-entry series: removing the backfill leaves one
    # hour, and same[-2] would IndexError while peak_reading(...)[0] would
    # subscript None. Either is a crash, and a crash shows nothing.
    check("the fixture really does tie, to the digit",
          len(same) >= 2 and abs(same[-1] - same[-2]) < 1e-9,
          "  ".join(f"{h}:00 {r:.6f}x" for h, _v, r, _b in tied))
    tied_peak = vs.peak_reading(metrics(tied, 11))
    check("a tied ratio keeps the EARLIER hour",
          tied_peak is not None and tied_peak[0] == 10,
          f"peak hour {tied_peak[0] if tied_peak else None}")

    print("\nEVALUATE ALERTS AT THE PEAK, NOT THE DECAYED READING")
    # Mutation: `best = peak_reading(m)` -> use ratio_for at m["hour"].
    state = {"date": "never", "alerted": {}}
    alerts = vs.evaluate({"ABTC": metrics(s, 12, close=12.0, prev=10.0)}, state,
                         TUE)
    check("ONE ALERT, AT THE PEAK TIER", len(alerts) == 1
          and alerts[0]["tier"] == 3.0,
          f"got {[(a['tier'], round(a['ratio'], 2)) for a in alerts]}")
    check("it carries the hour the peak was read at",
          alerts[0]["peak_hour"] == 10 and alerts[0]["read_hour"] == 12)
    check("and the volume of that hour, not the day's",
          alerts[0]["volume"] == vs.cumulative_through(BURST, 10),
          f"got {alerts[0]['volume']:,.0f}")

    # Mutation: delete the `state["alerted"].get(symbol, 0) >= tier` guard.
    again = vs.evaluate({"ABTC": metrics(s, 12, close=12.0, prev=10.0)}, state,
                         TUE)
    check("a second run at the same peak posts nothing", again == [],
          f"got {len(again)} alert(s)")

    # Mutation: `state["alerted"][symbol] = tier` -> `= 0`.
    check("the ratchet recorded the peak tier", state["alerted"] == {"ABTC": 3.0},
          f"got {state['alerted']}")

    print("\nTHE POST SAYS WHICH ROWS ARE RECOVERED")
    # Mutation: `mark = "*" if ... else " "` -> always " ".
    embed = vs.build_embed(alerts)
    block = embed["fields"][0]["value"]
    rows = [r for r in block.split("\n") if r and not r.startswith("```")]
    check("the recovered row is marked", rows and "*" in rows[0], rows[0] if rows else "")
    check("EVERY ROW IS AT OR UNDER 28 CHARACTERS",
          all(len(r) <= 28 for r in rows),
          f"widths {[len(r) for r in rows]}")
    # Mutation: `recovered = ""` unconditionally.
    check("the footer states the hour the peak was read at",
          "10:00 ET" in embed["footer"]["text"],
          embed["footer"]["text"][-60:])

    # Mutation: `a.get("peak_hour") != a.get("read_hour")` -> `!= None`.
    live = dict(alerts[0], peak_hour=12, read_hour=12)
    embed2 = vs.build_embed([live])
    rows2 = [r for r in embed2["fields"][0]["value"].split("\n")
             if r and not r.startswith("```")]
    check("A LIVE ROW IS NOT MARKED", rows2 and "*" not in rows2[0],
          rows2[0] if rows2 else "")
    check("and its footer carries no recovery note",
          "peak read at" not in embed2["footer"]["text"])

    print("\nWHAT A RUN SAVES")
    quiet = {TUE: {9: 40_000.0, 10: 30_000.0}}
    busy = {TUE: BURST}
    fired = {"date": "2026-12-22", "alerted": {"ABTC": 3.0}}
    # Mutation: `if DRY_RUN:` in the quiet branch -> `if False:`. This is the
    # bug: the workflow commits the file, so a dry run published the reset.
    state, posts, _log, _stop = run_main(quiet, dry=True)
    check("A QUIET DRY RUN SAVES NOTHING", (state, posts) == (FRIDAY, []))
    # Mutation: the same line -> `if True:`.
    state, posts, _log, _stop = run_main(quiet)
    check("a quiet live run saves the new session's reset",
          state == {"date": "2026-12-22", "alerted": {}} and posts == [],
          f"got {state}")
    # Mutation: the alert branch's `if DRY_RUN:` -> `if False:`.
    state, posts, _log, _stop = run_main({MON: BURST, TUE: BURST}, dry=True)
    check("a dry run with alerts on two sessions neither saves nor posts",
          (state, posts) == (FRIDAY, []))
    # Mutation: delete save_state(state) after a successful post.
    state, posts, _log, _stop = run_main(busy)
    check("a live run with an alert posts and saves its tier",
          state == fired and len(posts) == 1, f"got {state}")
    # Mutation: `if not post(embed):` -> `if not post(embed) and False:`.
    state, posts, _log, stop = run_main(busy, delivered=(False,))
    check("a failed post saves nothing and exits, so the next run retries",
          state == FRIDAY and len(posts) == 1 and stop is not None,
          f"got {state}, exit {stop}")

    print("\nA RUN AFTER MIDNIGHT EVALUATES THE SESSION THAT CLOSED")
    # Mutation: sessions_to_evaluate returns [datetime.now(EASTERN).date()].
    state, posts, log, _stop = run_main({MON: BURST}, now=MIDNIGHT)
    check("the finished session is alerted and recorded under its own date",
          len(posts) == 1
          and state == {"date": "2026-12-21", "alerted": {"ABTC": 3.0}},
          f"{len(posts)} post(s), {state}")
    said = words(posts[0]) if posts else ""
    # Mutation: `finished = False` in build_embed.
    check("THE POST NAMES ITS SESSION in the title and the footer",
          said.count("Mon 21 Dec 2026") == 3, said)
    check("and claims no reading taken now",
          posts and "not now" not in said and "% through" not in said
          and "00:47" not in said and "timestamp" not in posts[0], said)
    check("its recovered row says which hour that day",
          "10:00 ET that day" in said, said)
    block = posts[0]["fields"][0]["value"].split("\n") if posts else ["x" * 99]
    check("its rows are at or under 28 characters",
          all(len(r) <= 28 for r in block), f"{[len(r) for r in block]}")
    # Mutation: `if finished and ratio ==` -> `if False and ratio ==`.
    # The strongest hour is the session's last, so nothing is recovered.
    _state, posts, _log, _stop = run_main(
        {MON: {9: 40_000.0, 10: 30_000.0, 11: 30_000.0, 12: 400_000.0}},
        now=MIDNIGHT)
    check("a peak that is the whole-session reading is not marked",
          len(posts) == 1 and "*" not in posts[0]["fields"][0]["value"]
          and "* ratio" not in posts[0]["footer"]["text"])
    # Mutation: append "lower by the close" to the finished-session note.
    # A half day whose strongest hour IS the close, then a thin name whose
    # later, higher hours sit under their volume floor.
    for name, day, base in (
            ("half day", {9: 40e3, 10: 30e3, 11: 30e3, 12: 200e3},
             {9: 40e3, 10: 30e3, 11: 30e3, 12: 30e3, 15: 200e3}),
            ("thin name", {9: 31e3, 10: 5e3, 15: 10e3},
             {9: 5e3, 10: 5e3, 15: 10e3})):
        held = {MON: day, **{d: base for d in HISTORY}}
        _state, posts, _log, _stop = run_main(held, now=MIDNIGHT)
        foot = posts[0]["footer"]["text"] if posts else ""
        check(f"{name}: a marked row states its hour and nothing about after it",
              "* ratio as of " in foot and foot.endswith("ET that day"), foot)

    print("\nA FINISHED SESSION IS READ WHOLE, AGAINST ITS OWN PAST")
    rows = {"ABTC": alpaca(with_history({MON: BURST, TUE: BURST}),
                           {HISTORY[-1]: 10.0, MON: 12.0, TUE: 99.0})}
    with contextlib.redirect_stdout(io.StringIO()):
        built, _ex = vs.build_metrics(rows, MON, MIDNIGHT)
    m = built.get("ABTC", {})
    # Mutation: `END_OF_DAY if finished else now.hour` -> `now.hour`.
    check("every hour is read, not the hours up to the clock",
          (m.get("series") or [(0, 0)])[-1][:2] == (23, sum(BURST.values())),
          f"got {(m.get('series') or [None])[-1]}")
    # Mutation: `if d < session)` -> `if d != session)`.
    check("the baseline is only the sessions before it",
          m.get("base") == 130_000.0 and m.get("sessions") == 12,
          f"base {m.get('base')}, {m.get('sessions')} sessions")
    check("the close and previous close are its own",
          (m.get("prev_close"), m.get("close")) == (10.0, 12.0),
          f"got {m.get('prev_close')}, {m.get('close')}")

    print("\nA PART-WATCHED SESSION IS FINISHED OFF, THEN TODAY")
    both = {MON: BURST, TUE: BURST}
    partial = {"date": "2026-12-21", "alerted": {"ABTC": 1.5}}
    # Mutation: `MAX_SESSIONS = 2` -> `= 1`.
    state, posts, _log, _stop = run_main(both, state=partial)
    check("one post per session, the older first",
          len(posts) == 2 and "Mon 21 Dec" in posts[0]["title"]
          and posts[1]["title"] == "Unusual volume",
          f"{[p['title'] for p in posts]}")
    check("and the state ends on today", state == fired, f"got {state}")
    # Mutation: `if state.get("date") != session.isoformat():` -> `if True:`.
    _state, posts, _log, _stop = run_main(
        both, state={"date": "2026-12-21", "alerted": {"ABTC": 3.0}})
    check("TIERS ALREADY ALERTED FOR THE OLDER SESSION STAY QUIET, and do not "
          "carry into today",
          [p["title"] for p in posts] == ["Unusual volume"],
          f"{[p['title'] for p in posts]}")
    # Mutation: delete save_state(state) after a successful post.
    state, posts, _log, stop = run_main(both, state=partial,
                                        delivered=(True, False))
    check("SECOND POST FAILS: the first session's tiers are saved, not today's",
          state == {"date": "2026-12-21", "alerted": {"ABTC": 3.0}}
          and len(posts) == 2 and stop is not None, f"got {state}")
    # Mutation: the failed-post `sys.exit(` -> `return bool(`.
    state, posts, _log, stop = run_main(both, state=partial,
                                        delivered=(False, True))
    check("FIRST POST FAILS: today is not saved over the session still owed",
          state == partial and len(posts) == 1 and stop is not None,
          f"got {state}, {len(posts)} post(s)")

    print("\nWHICH SESSIONS")
    # Mutation: `return seen[-1:]` -> `return seen[-2:]`.
    for blank in ({"date": "", "alerted": {}}, {"date": "never", "alerted": {}}):
        _state, posts, _log, _stop = run_main(both, state=blank)
        check(f"date {blank['date']!r} evaluates only the newest session",
              [p["title"] for p in posts] == ["Unusual volume"],
              f"{[p['title'] for p in posts]}")
    # Mutation: `if d >= last]` -> `if True]`.
    ahead = {"date": "2026-12-22", "alerted": {"ABTC": 1.5}}
    state, posts, log, stop = run_main({MON: BURST}, now=MIDNIGHT, state=ahead)
    check("THE DATE NEVER MOVES BACKWARDS", state == ahead and posts == [],
          f"got {state}, {len(posts)} post(s)")
    # Mutation: `if not evaluated:` -> `if False:`.
    check("and that run says nothing was evaluated, not that nothing fired",
          "Nothing evaluated" in log and "Nothing above threshold" not in log
          and stop is None)
    # Mutation: `for d in due[:-MAX_SESSIONS]:` -> `for d in []:`.
    _state, _posts, log, _stop = run_main(both)
    check("a session too old to evaluate is named in the log",
          "Fri 18 Dec 2026: older than" in log)

    print("\nTHE BAR FETCH")
    page = {"bars": {"ABTC": alpaca(with_history(busy))}}
    more = dict(page, next_page_token="t")
    # Mutation: the bar fetch's `sys.exit(...)` -> `break`.
    state, posts, log, stop = run_main(busy, pages=[more, None])
    check("A PAGE FAILING PARTWAY FAILS THE PASS, posting and saving nothing",
          stop is not None and "page 2" in stop
          and (state, posts) == (FRIDAY, []), f"exit {stop}, {state}")
    check("and does not blame the page limit", "WARNING" not in log)
    limit, vs.MAX_PAGES = vs.MAX_PAGES, 2
    try:
        # Mutation: `if token:` after the loop -> `if pages >= MAX_PAGES:`.
        _state, _posts, log, _stop = run_main(busy, pages=[more, page])
        check("a last page landing exactly on the limit does not warn",
              "WARNING" not in log)
        # Mutation: the same line -> `if False:`.
        _state, _posts, log, _stop = run_main(busy, pages=[more, more])
        check("more data past the limit does", "2-page limit" in log)
    finally:
        vs.MAX_PAGES = limit

    bad = sum(1 for r, _ in results if r == FAIL)
    print(f"\n{len(results) - bad}/{len(results)} checks passed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
