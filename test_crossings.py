#!/usr/bin/env python3
"""Tests for the crossings price-freshness check. No network.

THE ONE THAT MATTERS: a renamed ticker still returns bars. ANY came back with
249 of them for three months after it became DRK, every one of them old, so a
check for missing data would have stayed green throughout.
"""

import inspect
import sys
from datetime import date, timedelta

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

    bad = sum(1 for r, _ in results if r == FAIL)
    print(f"\n{len(results) - bad}/{len(results)} checks passed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
