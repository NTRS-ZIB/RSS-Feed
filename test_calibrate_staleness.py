#!/usr/bin/env python3
"""Tests for calibrate_staleness and the other tools that call parse_feed.

Standalone, no network: every reader and feed is stubbed.

THE ONE THAT MATTERS: with no control measured, no multiple may read OK. A
control feed that fails to load cannot be missed, so the verdict used to pass
exactly when there was nothing behind it.
"""

import contextlib
import inspect
import io
import re
import sys
import time
import types

sys.modules.setdefault("feedparser", types.ModuleType("feedparser"))

import calibrate_staleness as cs
import press_monitor as pm
import probe_candidates as pc
import probe_undated_items as pu

PASS, FAIL = "PASS", "FAIL"
results = []
DAY = 86400


def check(name, ok, detail=""):
    results.append((PASS if ok else FAIL, name))
    print(f"  [{PASS if ok else FAIL}] {name}" + (f" - {detail}" if detail else ""))


READERS = sorted(set(re.findall(r"\b((?:scrape|read)_\w+)\(\)",
                                inspect.getsource(pm.collect_ir))))


@contextlib.contextmanager
def stubbed(control_answers=True):
    """Every source publishing each ten days. Yields the readers called."""
    now, called = time.time(), []
    live = [now - d * DAY for d in (5, 15, 25, 35, 45)]
    dead = [now - d * DAY for d in (400, 410, 420, 430, 440)]

    def entries(times):
        return [{"title": "T", "link": "l", "published_parsed": time.gmtime(t)}
                for t in times]

    def parse_feed(url):
        if url in cs.KNOWN_DEAD.values():
            return (pm.FeedRead(entries(dead), 200) if control_answers
                    else pm.FeedRead([], 403))
        return pm.FeedRead(entries(live), 200)

    def reader(name):
        def read():
            called.append(name)
            return [{"published": t, "ticker": name, "title": "T"} for t in live]
        return read

    stubs = {"parse_feed": parse_feed, "IR_FEEDS": {"AAA": "https://a/f"},
             "discover_feed": lambda url: None,
             **{n: reader(n) for n in READERS}}
    saved = {k: getattr(pm, k) for k in stubs}
    try:
        for k, v in stubs.items():
            setattr(pm, k, v)
        yield called
    finally:
        for k, v in saved.items():
            setattr(pm, k, v)


def quiet(fn):
    """(result, stdout), or (the exception, stdout)."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        try:
            out = fn()
        except Exception as e:                         # noqa: BLE001
            out = e
    return out, buf.getvalue()


def main():
    print("THE TWO-PART RESULT OF parse_feed")
    with stubbed():
        # Mutation: either `.entries` removed from gather().
        rows, _ = quiet(cs.gather)
        check("gather reads the entries, for feeds and for the control",
              isinstance(rows, list)
              and {"AAA", *cs.KNOWN_DEAD} <= {r[0] for r in rows}
              and all(len(r[2]) == 5 for r in rows), str(rows)[:90])
        # Mutation: `.entries` removed from sweep_feeds().
        swept, _ = quiet(pu.sweep_feeds)
        check("probe_undated_items reads the entries",
              isinstance(swept, tuple) and swept[0][0][2] == 5, str(swept)[:90])
        # Mutation: the first `.entries` removed from feeds().
        saved, pc.FEED_CANDIDATES = pc.FEED_CANDIDATES, {"AAA": ["https://a/f"]}
        gap, pc.GAP = pc.GAP, 0
        got, out = quiet(pc.feeds)
        check("probe_candidates counts entries, not the parts of the result",
              not isinstance(got, Exception) and "  5 entries" in out,
              repr(got))
        # Mutation: the second `.entries` removed from feeds().
        answer = pm.parse_feed
        pm.parse_feed = lambda url: (answer(url) if url == "https://a/feed"
                                     else pm.FeedRead([], 200))
        pm.discover_feed = lambda url: "https://a/feed"
        got, out = quiet(pc.feeds)
        check("and does so for a discovered feed",
              not isinstance(got, Exception) and "  5 entries" in out,
              repr(got))
        pc.FEED_CANDIDATES, pc.GAP = saved, gap

    print("\nCOVERAGE")
    # Mutation: delete any row of calibrate_staleness.READERS.
    with stubbed() as called:
        quiet(cs.gather)
        check("EVERY READER collect_ir CALLS IS MEASURED",
              len(READERS) >= 4 and sorted(called) == READERS,
              f"{sorted(called)} against {READERS}")
    with stubbed() as called:
        quiet(pu.sweep_scraped)
        check("and probe_undated_items sweeps the same ones",
              sorted(called) == READERS, str(sorted(called)))

    print("\nVERDICTS")
    with stubbed():
        _, out = quiet(cs.main)
        check("a multiple between the live sources and the control is OK",
              re.search(r"x6 +OK", out) is not None)
        check("nothing is called unmeasured when all of it answered",
              "MEASURED" not in out)
    with stubbed(control_answers=False):
        _, out = quiet(cs.main)
        # Mutation: `if live and dead else "?"` -> `if live else "?"`.
        check("NO CONTROL MEASURED MEANS NO OK",
              re.search(r"x\d+ +OK", out) is None and "x6   ?" in out)
        # Mutation: `if dead \` in `shown` -> `if True \`.
        check("and the control is not reported as caught",
              "controls missed: none" not in out
              and "controls missed: not measured" in out)
        # Mutation: `if absent:` -> `if False:`.
        check("the source that did not answer is named",
              "NOT MEASURED" in out and "DEAD-dgxx-gnw" in
              out.split("NOT MEASURED", 1)[-1].split("\n")[0])
    row = (5, 5, 10, 90, 9.0)
    # Mutation: `if fp or missed:` -> `if missed:`.
    check("a live source that fires makes the multiple too tight",
          cs.judge(6, [("A", row)], [("D", (5, 5, 10, 400, 40.0))])
          == ("no", ["A"], []))
    # Mutation: `if fp or missed:` -> `if fp:`.
    check("a control that does not fire makes it too loose",
          cs.judge(12, [("A", row)], [("D", row)]) == ("no", [], ["D"]))

    bad = sum(1 for r, _ in results if r == FAIL)
    print(f"\n{len(results) - bad}/{len(results)} checks passed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
