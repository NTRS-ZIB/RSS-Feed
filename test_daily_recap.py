#!/usr/bin/env python3
"""Tests for how the daily recap shows a ticker with no new price. No network.

Runs main() with the fetches and the webhook replaced, and reads the message
that would have been posted. The old ticker's bars are made as tempting as
possible: its last session has the biggest move and the biggest volume on the
list, so any path that still treats it as current shows it at the top.
"""

import contextlib
import io
import os
import sys
import tempfile
from datetime import date, timedelta

import daily_recap as dr

PASS, FAIL = "PASS", "FAIL"
results = []


def check(name, ok, detail=""):
    results.append((PASS if ok else FAIL, name))
    print(f"  [{PASS if ok else FAIL}] {name}" + (f" - {detail}" if detail else ""))


# Fixed and past, so the run never reads as a session in progress.
LAST = date(2026, 9, 25)


def bars(n, end, close, prev, vol):
    """n daily bars ending on `end`, quiet until the last one."""
    rows = [(end - timedelta(days=n - 1 - i), prev, 1e6) for i in range(n)]
    rows[-1] = (end, close, vol)
    return rows


def run(series):
    """main() over `series`. Returns (message, charted labels, asked labels)."""
    sent, charted, asked = [], [], []
    fakes = {
        "TICKERS": list(series),
        "ALPACA_KEY_ID": "k", "ALPACA_SECRET": "s",
        "WEBHOOK_URL": "hook", "DRY_RUN": False,
        "CHART_FILE": os.path.join(tempfile.mkdtemp(), "recap.png"),
        "fetch_alpaca_all": lambda symbols: series,
        "fetch_intraday": lambda symbols: asked.extend(symbols) or {},
        "build_chart": lambda stats: charted.extend(
            s["label"] for s in stats) or b"png",
        "post": lambda text, png: sent.append(text) or True,
    }
    kept = {k: getattr(dr, k) for k in fakes}
    for k, v in fakes.items():
        setattr(dr, k, v)
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            dr.main()
    finally:
        for k, v in kept.items():
            setattr(dr, k, v)
    return sent[0], charted, asked


def row(text, label):
    return next((l for l in text.split("\n") if l.startswith(label)), "")


def main():
    fresh = {"MARA": bars(300, LAST, 11.0, 10.0, 1e6),
             "IREN": bars(300, LAST, 37.0, 38.0, 5e6)}
    old_day = LAST - timedelta(days=9)
    stopped = dict(fresh, ANY=bars(100, old_day, 2.89, 1.0, 9e6))
    text, charted, asked = run(stopped)

    print("\nA TICKER WITH NO NEW PRICE")
    check("its row is a dash and the date of its last close",
          row(text, "ANY") == "ANY       -  last 16 Sep", repr(row(text, "ANY")))
    check("the old price appears nowhere", "2.89" not in text)
    table = text.split("-" * 28 + "\n")[1].split("\n\n")[0].split("\n")
    check("it is listed last", [l[:4].strip() for l in table]
          == ["MARA", "IREN", "ANY"], str(table))
    check("the header names it", "\nno new price: ANY\n" in text)
    check("its old volume is not flagged",
          text.count("ANY") == 2 and "IREN   5.0x" in text)
    check("its short history is not caveated, since no 52w is shown",
          "~" not in text)
    check("it is not charted", charted == ["MARA", "IREN"], str(charted))
    check("no intraday bars are requested for it",
          asked == ["MARA", "IREN"], str(asked))
    check("every table row fits 28 characters",
          all(len(l) <= 28 for l in table))

    print("\nONE SESSION BEHIND IS ENOUGH")
    text, _, _ = run(dict(fresh, ANY=bars(
        100, LAST - timedelta(days=1), 2.89, 1.0, 9e6)))
    check("the dash appears on the first missed session",
          row(text, "ANY") == "ANY       -  last 24 Sep", repr(row(text, "ANY")))

    print("\nWHEN EVERY TICKER IS CURRENT")
    text, charted, _ = run(dict(fresh, ANY=bars(100, LAST, 2.89, 1.0, 9e6)))
    check("the price is shown", " 2.89" in row(text, "ANY"))
    check("the header says nothing", "no new price" not in text)
    check("its short history is caveated",
          "~ 52w over <252 sessions: ANY" in text)
    check("it is charted", "ANY" in charted)

    bad = sum(1 for r, _ in results if r == FAIL)
    print(f"\n{len(results) - bad}/{len(results)} checks passed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
