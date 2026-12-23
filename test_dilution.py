#!/usr/bin/env python3
"""Tests for dilution. Standalone, no network: `requests` is a stub without a
get(), and sec_get() and post() are replaced, so nothing can be sent.

The VIP figures are the real ones from EDGAR. Its 10-Q filed 2026-11-16 was the
first to tag the cover count, and the balance-sheet tag it had used until then
went from 18,019,743 (30 Jun) to 35,646,778 (30 Sep) in the same filing.
"""

import contextlib
import io
import json
import sys
import tempfile
import types
from datetime import date, timedelta
from pathlib import Path

_requests = types.ModuleType("requests")
_requests.RequestException = type("RequestException", (Exception,), {})
sys.modules["requests"] = _requests

import dilution as d

results = []
DEI = "dei/EntityCommonStockSharesOutstanding"
GAAP = "us-gaap/CommonStockSharesOutstanding"
VIP_DEI = [("2026-11-11", 35902110, "2026-11-16")]
VIP_GAAP = [("2025-09-30", 15679417, "2025-11-13"),
            ("2026-06-30", 18019743, "2026-08-14"),
            ("2026-09-30", 35646778, "2026-11-16")]


def check(name, ok, detail=""):
    ok = bool(ok)
    results.append(ok)
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" ({detail})" if detail else ""))


def serve(by_concept):
    """sec_get() over {concept path: [(end, val, filed)]}, one company."""
    def get(url):
        for path, rows in by_concept.items():
            if url.endswith(path + ".json"):
                return {"units": {"shares": [
                    {"end": e, "val": v, "filed": f, "form": "10-Q"}
                    for e, v, f in rows]}}
        return None
    return get


def row(ticker, series, switch=None):
    m = d.summarise([(date.fromisoformat(a), v, "10-Q") for a, v in series])
    m["switch"] = switch
    return {"ticker": ticker, "m": m}


def text(rows, changed=()):
    return d.build_embed(rows, list(changed), 0)["description"]


def run(state, get):
    """main() on one company. Returns (exit code, state after, posts, log)."""
    posts, log = [], io.StringIO()
    with tempfile.TemporaryDirectory() as tmp:
        d.STATE_FILE = Path(tmp) / "s.json"
        d.STATE_FILE.write_text(json.dumps(state))
        d.sec_get, d.WEBHOOK_URL, d.DRY_RUN, d.REQUEST_GAP = get, "stub", False, 0
        d.post = lambda e: posts.append(e) or True
        d.watchlist = types.SimpleNamespace(
            ciks=lambda: {"VIP": ("0001844971", "Vulcan")},
            tickers=lambda: ["VIP"], validate=lambda: [],
            alt_by_ticker=lambda: {"VIP": ["GREE"]})
        with contextlib.redirect_stdout(log):
            code = d.main()
        return code, json.loads(d.STATE_FILE.read_text()), posts, log.getvalue()


def main():
    print("A CHANGE OF TAG KEEPS BOTH FIGURES")
    d.sec_get = serve({DEI: VIP_DEI, GAAP: VIP_GAAP})
    check("the count before VIP's switch is the last one filed before it",
          d.tag_switch("1", "dei:EntityCommonStockSharesOutstanding")
          == (date(2026, 6, 30), 18019743),
          "35.6M was filed with the new tag, so it is not what came before")
    d.sec_get = serve({DEI: VIP_DEI, GAAP: VIP_GAAP[2:]})
    check("one filing carrying both tags is not a switch",
          d.tag_switch("1", "dei:EntityCommonStockSharesOutstanding") is None)

    up = text([row("VIP", [("2026-11-11", 35902110)],
                   (date(2026, 6, 30), 18019743))])
    check("the post names both figures with full dates",
          "18.0M (30 Jun 2026) → 35.9M (11 Nov 2026), +99%" in up, up)
    check("a rise is not called dilution", "dilution" not in up.lower())
    check("a switched company is not also called short of history",
          "`~` " not in up)
    down = text([row("VIP", [("2026-11-11", 3_000_000)],
                     (date(2026, 6, 30), 30_000_000))])
    check("a split-sized fall across tags says reverse split",
          "a reverse split or the tag, not a buyback" in down)

    established = {"VIP": {"shares": 18019743, "date": "2026-06-30"},
                   "companies": {"0001844971": "2026-08-17"}}
    both = serve({DEI: VIP_DEI, GAAP: VIP_GAAP})
    code, after, posts, _ = run(established, both)
    check("main() posts the switch with both figures", code == 0 and len(posts) == 1
          and "18.0M (30 Jun 2026)" in posts[0]["description"])
    check("the footer names who changed",
          posts and posts[0]["footer"]["text"].endswith("changed: VIP"))
    code, _, posts, _ = run(after, both)
    check("the next run, with nothing new, posts nothing",
          code == 0 and posts == [])

    print("\nWHY 1yr IS MISSING")
    bkkt = row("BKKT", [("2021-11-30", 57164266), ("2026-03-11", 30562096),
                        ("2026-10-30", 45126712)])
    young = row("WYFI", [("2026-05-01", 100), ("2026-08-09", 101)])
    t = text([bkkt, young])
    check("a company with counts since 2021 is not called young",
          "none 365 to 550 days before the latest: BKKT" in t
          and "BKKT 1" not in t, t)
    check("a young one gives its days against the year", "WYFI 100/365 days" in t)

    print("\nOLD COUNTS CARRY THEIR DATE")
    today = date.today()
    old, new = today - timedelta(days=200), today - timedelta(days=150)
    t = text([row("BTDR", [(old.isoformat(), 5)]), row("MARA", [(new.isoformat(), 5)])])
    line = next((x for x in t.split("\n") if x.startswith("Count more")), "")
    check("a count over two quarters old is named with its full date",
          f"BTDR {old:%d %b %Y}" in line, line)
    check("one 150 days old, an ordinary November to March gap, is not",
          line and "MARA" not in line)
    t = text([row("BTDR", [("2024-12-31", 193_000_000), ("2025-12-31", 235_552_084)])])
    check("a callout carries the year", "(as of 31 Dec 2025)" in t, t)

    print("\nNOTHING READABLE IS A FAULT")
    # An empty record, so that a save would show: main() has filled it by then.
    before = {**established, "companies": {}}
    code, after, posts, log = run(before, lambda url: None)
    check("every request answering 404 fails", code == 1, log[-90:].strip())
    check("and saves and posts nothing", after == before and not posts)

    print(f"\n{sum(results)}/{len(results)} checks passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
