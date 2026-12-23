#!/usr/bin/env python3
"""Tests for the comment letter post. Standalone, no network.

`requests` is stubbed because comment_letters imports it at module scope and
nothing here posts. The first-run rule is covered in test_first_run.py.
"""

import sys
import types
from datetime import date

sys.modules.setdefault("requests", types.ModuleType("requests"))
sys.modules.setdefault("webhook_post", types.SimpleNamespace(send=None))

import comment_letters as cl          # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append(ok)
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}"
          + (f"  ({detail})" if detail else ""))


def row(ticker, count, form):
    acc = "0001839341-26-000123"
    return {"ticker": ticker, "name": ticker, "count": count,
            "latest": date(2026, 9, 30), "earliest": date(2026, 9, 1),
            "last_form": form, "accessions": [],
            "newest_url": cl.FILING_INDEX.format(
                cik=1839341, acc_nodash=acc.replace("-", ""), acc=acc)}


def text(rows):
    return cl.build_embed(rows, 1, date(2026, 6, 25))["description"]


def main():
    print("WHAT AN SEC ROW MEANS")
    out = text([row("AAAA", 1, "UPLOAD"), row("BBBB", 1, "CORRESP"),
                row("CCCC", 3, "CORRESP")])
    # The closing letter of a review is an UPLOAD too.
    check("THE CAPTION SAYS AN SEC LETTER CAN BE THE CLOSING ONE",
          "`SEC` can be the letter that closes the review" in out)
    check("AND NEVER THAT A VISIBLE COMMENT IS STILL OPEN",
          "still open" not in out and "outstanding" not in out,
          "the next line says letters publish after the review completes")
    check("AN SEC ROW WITH ONE LETTER IS LINKED",
          "**AAAA** 1 exchange since" in out,
          "only the letter itself says whether it closed the review")
    check("a company reply below the threshold is not", "**BBBB**" not in out)
    check("a company with several exchanges still is",
          "**CCCC** 3 exchanges since" in out)

    print("\nDISCORD'S LIMIT")
    full = text([row(f"T{n:03}", 10, "UPLOAD") for n in range(40)])
    check("THE POST NEVER OUTGROWS AN EMBED", len(full) <= 4096, len(full))
    check("the newest links are the ones kept, the caption whole",
          "**T000**" in full and "**T039**" not in full
          and full.endswith("never timely._"))
    check("the table stays within 28 characters",
          max(map(len, full.split("```")[1].splitlines())) <= 28)

    bad = results.count(False)
    print(f"\n{len(results) - bad}/{len(results)} checks passed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
