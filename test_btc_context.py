#!/usr/bin/env python3
"""Tests for the bitcoin embed's colour. No network."""

import sys

import btc_context as bc

PASS, FAIL = "PASS", "FAIL"
results = []


def check(name, ok, detail=""):
    results.append((PASS if ok else FAIL, name))
    print(f"  [{PASS if ok else FAIL}] {name}" + (f" - {detail}" if detail else ""))


def main():
    unknown = bc.build_embed({"btc": 100.0, "btc_24h": None})
    # Mutation: restore `UP if (chg or 0) >= 0 else DOWN`.
    check("an unknown 24h change is neutral", unknown["color"] == bc.FLAT)
    check("and prints no percentage",
          unknown["fields"][0]["value"] == "$100")
    check("a rise is still green",
          bc.build_embed({"btc": 110.0, "btc_24h": 100.0})["color"] == bc.UP)
    check("a fall is still red",
          bc.build_embed({"btc": 90.0, "btc_24h": 100.0})["color"] == bc.DOWN)

    bad = sum(1 for r, _ in results if r == FAIL)
    print(f"\n{len(results) - bad}/{len(results)} checks passed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
