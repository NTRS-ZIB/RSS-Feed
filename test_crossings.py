#!/usr/bin/env python3
"""Tests for the crossings freshness check and session grading. No network.

THE ONES THAT MATTER. Two scheduled runs graded a price from an open session
as a close, and the real close was then never graded, so the grading checks
run main() itself with the fetch, the clock and the webhook stubbed. And a renamed ticker still returns bars. ANY came back with
249 of them for three months after it became DRK, every one of them old, so a
check for missing data would have stayed green throughout.
"""

import contextlib
import copy
import inspect
import io
import json
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import crossings as cx

PASS, FAIL = "PASS", "FAIL"
results = []


def check(name, ok, detail=""):
    results.append((PASS if ok else FAIL, name))
    print(f"  [{PASS if ok else FAIL}] {name}" + (f" - {detail}" if detail else ""))


DAYS = [date(2026, 9, 1) + timedelta(days=i) for i in range(20)]


def bars(n):
    """Bars for the first n of the twenty sessions."""
    return [(d, 1.0) for d in DAYS[:n]]


def run(series, state, delivered=True, dry=False, url="ops"):
    """check_stale with the webhook captured. Returns the messages sent."""
    sent = []

    def fake(payload, to):
        sent.append((payload["content"], to))
        return delivered

    kept = cx.post, cx.DRY_RUN, cx.OPS_WEBHOOK_URL
    cx.post, cx.DRY_RUN, cx.OPS_WEBHOOK_URL = fake, dry, url
    try:
        cx.check_stale(["DRK", "MARA"], series, state)
    finally:
        cx.post, cx.DRY_RUN, cx.OPS_WEBHOOK_URL = kept
    return sent


# Weekdays ending Tuesday 2026-12-15.
SESSIONS = sorted(d for d in (date(2026, 12, 15) - timedelta(days=i)
                              for i in range(140)) if d.weekday() < 5)
EVENING = datetime(2026, 12, 15, 21, 45, tzinfo=timezone.utc)
MORNING = datetime(2026, 12, 15, 15, 42, tzinfo=timezone.utc)
ROSTER = {"MARA": ("C1", "MARA Holdings"), "DRK": ("C2", "DarkHorse")}


def closes(*last):
    """Sessions ranging 10 to 20, then the given closes on the newest days."""
    rows = [(d, 10.0 + i % 11) for i, d in enumerate(SESSIONS)]
    n = len(rows) - len(last)
    return rows[:n] + [(d, c) for (d, _), c in zip(rows[n:], last)]


def state_at(ago, armed=True, companies=("C1", "C2")):
    """State whose last graded session is `ago` before the newest one."""
    seen = SESSIONS[-1 - ago].isoformat()
    st = {t: {"armed_hi": armed, "armed_lo": armed, "last_seen": seen}
          for t in ROSTER}
    st["companies"] = {c: "2026-08-14" for c in companies}
    return st


def night(series, state, now=EVENING, dry=False, deliver=lambda url: True):
    """One main() run. Returns (exit code, posts, state on disk, log)."""
    posts = []

    def fake_post(payload, url):
        posts.append((url, payload))
        return deliver(url)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    roster = SimpleNamespace(
        validate=lambda: [], tickers=lambda: sorted(ROSTER),
        ciks=lambda: ROSTER, alt_by_ticker=lambda: {},
        names=lambda: {t: n for t, (_, n) in ROSTER.items()})
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "crossings_state.json"
        path.write_text(json.dumps(state))
        stubs = {"post": fake_post, "fetch": lambda t: copy.deepcopy(series),
                 "datetime": Clock, "watchlist": roster, "STATE_FILE": path,
                 "DRY_RUN": dry, "WEBHOOK_URL": "alerts",
                 "OPS_WEBHOOK_URL": "ops", "ALPACA_KEY_ID": "k",
                 "ALPACA_SECRET": "s"}
        kept = {k: getattr(cx, k) for k in stubs}
        log = io.StringIO()
        try:
            for k, v in stubs.items():
                setattr(cx, k, v)
            with contextlib.redirect_stdout(log):
                code = cx.main()
        finally:
            for k, v in kept.items():
                setattr(cx, k, v)
        return code, posts, json.loads(path.read_text()), log.getvalue()


def text(posts):
    return "\n".join(p["embeds"][0]["description"] for u, p in posts
                     if u == "alerts")


def grading():
    d = [x.isoformat() for x in SESSIONS]
    calm = closes(15.0, 15.0, 15.0)

    print("\nONLY A FINISHED SESSION IS A CLOSE")
    one = {"X": [(SESSIONS[-2], 1.0), (SESSIONS[-1], 2.0)]}

    def kept(h, m, day=15):
        at = datetime(2026, 12, day, h, m, tzinfo=timezone.utc)
        return len(cx.completed(one, at)["X"])
    check("today's bar is dropped while the session is open", kept(15, 42) == 1)
    check("and until the data delay after the close has passed",
          kept(21, 19) == 1)
    check("and kept from then on", kept(21, 20) == 2)
    check("after midnight Eastern yesterday's bar is kept", kept(5, 10, 16) == 2)
    msrc = inspect.getsource(cx.main)
    check("the clock is read before the fetch",
          0 <= msrc.find("now = datetime.now(") < msrc.find("fetch(tickers)"))

    # MARA trades at 9 mid-session, below its low, having closed at 15.
    code, posts, disk, _ = night(
        {"MARA": closes(15.0, 9.0), "DRK": calm}, state_at(1), now=MORNING)
    check("a mid-session price posts nothing and spends no flag",
          posts == [] and disk["MARA"] == state_at(1)["MARA"])

    print("\nEVERY SESSION ONCE")
    series = {"MARA": closes(9.0, 15.0), "DRK": calm}
    _, posts, disk, _ = night(series, state_at(2))
    check("a crossing on a session no run graded is still announced",
          "**MARA** closed 9.00 on " + d[-2] in text(posts))
    check("and the newest session is recorded",
          disk["MARA"]["last_seen"] == d[-1])
    check("a later session re-arms it, as its own run would have",
          disk["MARA"]["armed_lo"] is True)
    _, again, after, log = night(series, disk)
    check("a second run the same night changes nothing",
          again == [] and after == disk and "already graded" in log)

    # High, back through the middle, high again: two events, in date order.
    series = {"MARA": closes(21.0, 15.0, 30.0), "DRK": calm}
    _, posts, disk, _ = night(series, state_at(3))
    first = text(posts).find("closed 21.00 on " + d[-3])
    check("two crossings in one catch-up are both posted, oldest first",
          0 <= first < text(posts).find("closed 30.00 on " + d[-1]))
    nightly, st = [], state_at(3)
    for i in (2, 1, 0):
        cut = {t: rows[:len(rows) - i] for t, rows in series.items()}
        _, p, st, _ = night(cut, st)
        nightly += [text([x]) for x in p]
    check("one late run leaves the state three nightly runs would have",
          disk == st and len(nightly) == 2)
    _, posts, _, _ = night({"MARA": closes(21.0, 22.0, 23.0), "DRK": calm},
                           state_at(3))
    check("a grind through the catch-up alerts once",
          text(posts).count("**MARA** closed") == 1)

    # MARA's low is the close one session back, then two back.
    for last, said in (((9.0, 8.0), "low of 9.00 set 1"),
                       ((9.0, 15.0, 8.0), "low of 9.00 set 2"),
                       ((21.0, 22.0), "high of 21.00 set 1")):
        _, posts, _, _ = night({"MARA": closes(*last), "DRK": calm},
                               state_at(1))
        check(f"the count is of sessions back: {said}",
              said + " session(s) earlier" in text(posts))

    n = cx.CATCHUP_SESSIONS
    series = {"MARA": closes(9.0, *[15.0] * n), "DRK": calm}
    _, posts, disk, log = night(series, state_at(n + 4))
    check("a session past the catch-up bound is not announced", posts == [])
    check("and the log counts what was not graded",
          "MARA: 4 session(s) after" in log)
    series = {"MARA": closes(9.0, *[15.0] * (n - 1)), "DRK": calm}
    _, posts, _, _ = night(series, state_at(n + 4))
    check("the oldest session inside the bound is",
          "closed 9.00 on " + d[-n] in text(posts))
    check("and the post says how many before it were not graded",
          f"**MARA**: 4 earlier session(s) after {d[-n - 5]} were not graded"
          in text(posts) and "**DRK**: " not in text(posts))

    print("\nNOTHING FROM BEFORE THE WATCH")
    series = {"MARA": closes(9.0, 15.0), "DRK": calm}
    bare = state_at(2)
    del bare["MARA"]
    _, posts, disk, _ = night(series, bare)
    check("no recorded session means only the newest is graded",
          posts == [] and disk["MARA"]["last_seen"] == d[-1])
    _, posts, _, _ = night(series, state_at(2, companies=("C2",)))
    check("a newly watched company gets no catch-up from an old entry",
          posts == [])
    _, posts, disk, _ = night({"MARA": closes(9.0, 8.0), "DRK": calm},
                              state_at(2, companies=("C2",)))
    check("nor its armed flags, which belong to whoever held the ticker",
          posts == [] and disk["MARA"]["armed_lo"] is False)
    bare = state_at(2, companies=("C2",))
    del bare["MARA"]
    _, posts, disk, _ = night({"MARA": closes(9.0, 8.0), "DRK": calm}, bare)
    check("one added while below its low is disarmed, not announced",
          posts == [] and disk["MARA"]["armed_lo"] is False
          and disk["MARA"]["armed_hi"] is True and "C1" in disk["companies"])

    print("\nA TICKER BEHIND THE ROSTER IS NOT GRADED")
    late = {"MARA": closes(9.0, 15.0)[:-1], "DRK": calm}
    _, posts, disk, log = night(late, state_at(2))
    check("no alert and no state change on an old close",
          posts == [] and disk["MARA"] == state_at(2)["MARA"]
          and "MARA: newest close is " + d[-2] in log)
    _, posts, _, _ = night({"MARA": closes(9.0, 15.0), "DRK": calm}, disk)
    check("the late bar's crossing is posted once the ticker is current",
          "closed 9.00 on " + d[-2] in text(posts))
    _, posts, _, _ = night(
        {"MARA": closes(9.0)[:-1], "DRK": closes(9.0)}, state_at(1))
    check("the post names it with its last close date",
          "newest session: **MARA** last " + d[-2] in text(posts))
    bare = state_at(1, companies=("C2",))
    del bare["MARA"]
    _, _, disk, _ = night(late, bare)
    check("and a new company in that position is not recorded as established",
          "C1" not in disk["companies"] and "MARA" not in disk)

    print("\nA FAILED CROSSINGS POST")
    stopped = {"MARA": calm[:-cx.STALE_SESSIONS], "DRK": closes(9.0)}
    before = state_at(1)
    code, posts, disk, _ = night(stopped, before,
                                 deliver=lambda url: url == "ops")
    check("both channels were tried and the run fails",
          code == 1 and [u for u, _ in posts] == ["ops", "alerts"])
    check("the stale notice is recorded", list(disk.get("stale", {})) == ["MARA"])
    check("and nothing else on disk moved",
          {k: v for k, v in disk.items() if k != "stale"} == before)
    _, posts, disk, _ = night(stopped, disk)
    check("the retry posts the crossing and does not repeat the notice",
          [u for u, _ in posts] == ["alerts"]
          and disk["DRK"]["armed_lo"] is False)
    wf = Path(cx.__file__).with_name(".github") / "workflows" / "crossings.yml"
    step = wf.read_text(encoding="utf-8").split("- name: Persist state")[1]
    check("the workflow persists after a failed run",
          "\n        if: ${{ always() && !inputs.dry_run }}\n" in step)

    print("\nA DRY RUN SAVES NOTHING")
    before = state_at(1)
    _, posts, disk, log = night(stopped, before, dry=True)
    check("no post and no state change",
          posts == [] and disk == before and "ALERT" in log)

    print("\nEVERY TICKER CROSSING AT ONCE FITS IN ONE EMBED")
    m = cx.assess(closes(9.0))
    m.update(close=1234.56, lo=1234.56, ago=251)
    rows = [{"ticker": t, "m": m} for t in cx.watchlist.tickers()]
    size = len(cx.build_embed(rows, [])["description"])
    check("under 4096 characters", size <= 4096, str(size))
    check("table lines at or under 28 characters",
          max(map(len, cx.build_table(rows).split("\n"))) <= 28)


def main():
    full = bars(20)
    stopped = {"MARA": full, "DRK": bars(20 - cx.STALE_SESSIONS)}
    almost = {"MARA": full, "DRK": bars(21 - cx.STALE_SESSIONS)}
    healthy = {"MARA": full, "DRK": full}

    print("\nHOW FAR BEHIND")
    check("old bars still count as behind",
          cx.sessions_behind("DRK", stopped, {})
          == (cx.STALE_SESSIONS, DAYS[19 - cx.STALE_SESSIONS]))
    check("a current ticker is not behind",
          cx.sessions_behind("DRK", healthy, {})[0] == 0)
    gap = [r for r in full if r[0] != DAYS[10]]
    check("a day nobody traded is not a lag",
          cx.sessions_behind("DRK", {"MARA": gap, "DRK": gap[:-1]}, {})[0] == 1)
    check("a session counts once however many tickers traded it",
          cx.sessions_behind("DRK", {"MARA": full, "WULF": full,
                                     "DRK": bars(19)}, {})[0] == 1)
    seen = {"DRK": {"last_seen": DAYS[17].isoformat()}}
    check("no bars at all falls back to the stored date",
          cx.sessions_behind("DRK", {"MARA": full}, seen) == (2, DAYS[17]))
    check("never seen and no bars counts every session",
          cx.sessions_behind("DRK", {"MARA": full}, {}) == (20, None))

    print("\nONCE PER EPISODE")
    check("a ticker never reported stale cannot recover",
          cx.stale_changes(["DRK", "MARA"], healthy, {}) == ([], []))
    state = {}
    check("one session short of the threshold is silent",
          run(almost, state) == [] and not state.get("stale"))
    sent = run(stopped, state)
    check("reaching the threshold posts once, to ops",
          len(sent) == 1 and sent[0][1] == "ops")
    check("the notice names the company, not only the ticker",
          "**DRK** (DarkHorse Technologies)" in sent[0][0]
          and "MARA" not in sent[0][0])
    check("the next night is silent", run(stopped, state) == [])
    check("a ticker still trailing has not recovered",
          run(almost, state) == [] and "DRK" in state["stale"])
    sent = run(healthy, state)
    check("recovery posts once and clears the record",
          len(sent) == 1 and "prices are back" in sent[0][0]
          and state["stale"] == {})
    check("a healthy roster is silent", run(healthy, state) == [])
    check("a second episode is raised again", len(run(stopped, state)) == 1)

    print("\nNOTHING IS RECORDED UNLESS IT WAS DELIVERED")
    state = {}
    run(stopped, state, delivered=False)
    check("a failed webhook retries next run",
          not state.get("stale") and len(run(stopped, state)) == 1)
    state = {}
    check("a dry run neither posts nor records",
          run(stopped, state, dry=True) == [] and not state.get("stale"))
    check("no ops webhook neither posts nor records",
          run(stopped, state, url="") == [] and not state.get("stale"))

    print("\nTHROUGH A ROSTER FIX")
    src = inspect.getsource(cx.main)
    check("the record is renamed with the ticker, so the fix reports recovery",
          'migrate_tickers(state.get("stale", {})' in src)
    at = src.find("check_stale(tickers, series, state)")
    check("main checks before either path that saves state",
          0 <= at < src.find("save_state(state)"))

    print("\nEVERY TICKER AT ONCE STILL FITS IN ONE DISCORD MESSAGE")
    names = cx.watchlist.names()
    text = cx.stale_notice([(t, 100, DAYS[0]) for t in names], [], names)
    check("under 2000 characters", len(text) <= 2000, str(len(text)))

    grading()

    bad = sum(1 for r, _ in results if r == FAIL)
    print(f"\n{len(results) - bad}/{len(results)} checks passed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
