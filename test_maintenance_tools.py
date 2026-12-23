#!/usr/bin/env python3
"""Tests for the hand-run audits: identifiers, 8-K items, metric regime.

Standalone, no network: every fetch is stubbed. These tools post nothing, so
their printed verdict is the whole product, and each check here is about a
verdict that claimed more than was measured.
"""

import contextlib
import io
import re
import sys
import types
from datetime import date, datetime, timedelta, timezone

sys.modules.setdefault("feedparser", types.ModuleType("feedparser"))
sys.modules.setdefault("requests", types.ModuleType("requests"))

import audit_8k_items as items
import audit_identifiers as ids
import check_metric_regime as regime
import watchlist

PASS, FAIL = "PASS", "FAIL"
results = []


def check(name, ok, detail=""):
    results.append((PASS if ok else FAIL, name))
    print(f"  [{PASS if ok else FAIL}] {name}" + (f" - {detail}" if detail else ""))


def run(main):
    """(everything printed, return value) of a tool's main()."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = main()
    return out.getvalue(), rc


# ------------------------------------------------------- identifier audit

PINNED, OWNER = next(iter(watchlist.cusip_pins().items()))
PERIODS = [("202611a", "c"), ("202610b", "b"), ("202610a", "a")]


def identifiers(broken=(), symbol=OWNER):
    def rows_of(sess, url):
        yield "20261015", PINNED, symbol
        if url in broken:       # part way through, as a truncated zip would
            raise OSError("timed out")

    ids.session = lambda: None
    ids.fetch_index = lambda sess: PERIODS
    ids.rows_of = rows_of
    ids.REQUEST_GAP = 0
    text, rc = run(ids.main)
    return text.split("VERDICT")[1], rc


def test_identifiers():
    print("\nIDENTIFIER AUDIT")
    text, rc = identifiers()
    check("a full read is an all-clear",
          "Read 3 of 3 periods" in text and "Nothing unrecorded" in text
          and rc == 0, f"exit {rc}")
    text, rc = identifiers(broken="b")
    check("a failed period is counted and named",
          "Read 2 of 3 periods" in text and "NOT READ: 202610b" in text)
    check("a failed period withholds the all-clear",
          "Nothing unrecorded" not in text and "complete" not in text)
    check("a failed period exits non-zero", rc == 1, f"exit {rc}")
    text, rc = identifiers(broken="b", symbol="ZZZZ")
    check("what the readable periods found still prints", "ZZZZ" in text)
    check("and that run exits non-zero too", rc == 1, f"exit {rc}")


# ------------------------------------------------------------- 8-K audit

def test_items():
    print("\n8-K ITEM AUDIT")
    whole = items.months_since(date(2025, 1, 1), date(2026, 1, 1))
    check("a year is twelve months", abs(whole - 12) < 0.05, f"{whole:.2f}")
    part = items.months_since(date(2025, 1, 1), date(2026, 12, 22))
    check("a part month counts as a fraction", abs(part - 23.7) < 0.05,
          f"{part:.2f}")

    # 60 rescued filings and 60 of an excluded item, today, so both rates are
    # 60 over the window's real length.
    today = datetime.now(timezone.utc).date()
    want = f"~{60 / items.months_since(items.SINCE, today):.1f}/month"
    items.SEC_USER_AGENT = "stub"
    items.filings = lambda: ([("MARA", today.isoformat(), "8-K", {"4.02"})] * 60
                             + [("MARA", today.isoformat(), "8-K", {"5.02"})] * 60)
    text, _ = run(items.main)
    rescued = next(l for l in text.splitlines() if "since 2025   :" in l)
    excluded = next(l for l in text.splitlines() if "posts since 2025" in l)
    check("the rescued rate divides by the window's length", want in rescued,
          rescued.strip())
    check("the excluded-item rate does too", want in excluded, excluded.strip())


# ---------------------------------------------------------- metric regime

def closes(days, seed):
    """`days` daily closes ending 2026-12-18, wobbling enough to correlate."""
    end, px, out = date(2026, 12, 18), 100.0, {}
    for i in range(days):
        px *= 1 + ((i * seed) % 7 - 3) / 100
        out[end - timedelta(days=days - 1 - i)] = px
    return out


def metric(crypto=True):
    regime.ALPACA_KEY_ID = regime.ALPACA_SECRET = "stub"
    regime.SUBJECTS = ["FULL", "EDGE", "YOUNG", "GONE"]
    regime.fetch_crypto = lambda s: {"BTC/USD": closes(300, 3)} if crypto else None
    regime.fetch_equities = lambda s: {
        "QQQ": closes(300, 5), "FULL": closes(300, 4),
        "EDGE": closes(regime.MIN_DAYS, 2),
        "YOUNG": closes(regime.MIN_DAYS - 1, 2)}
    return run(regime.main)[0]


def test_regime():
    print("\nMETRIC REGIME")
    text = metric()
    head = text.split("1. REALISED")[0]
    check("the header has a denominator", "2 of 4 companies" in head)
    check("a short history is named with its count",
          "Too few aligned days: YOUNG 184/185." in head)
    check("an absent company is named apart from it",
          "Not returned by the source: GONE." in head)
    check("later sections count only measured companies",
          re.search(r"clearing noise: BTC \d of 2 ", text) is not None)
    check("two references print no warning", "REFERENCE MISSING" not in text)
    text = metric(crypto=False)
    check("a missing reference is named, with what it costs",
          "REFERENCE MISSING: BTC." in text and "section 4 is skipped" in text
          and "4. DERIVED" not in text)


def main():
    test_identifiers()
    test_items()
    test_regime()
    bad = [n for s, n in results if s == FAIL]
    print(f"\n{len(results) - len(bad)} of {len(results)} checks passed")
    for n in bad:
        print(f"  FAILED: {n}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
