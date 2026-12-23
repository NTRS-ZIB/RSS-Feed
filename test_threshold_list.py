#!/usr/bin/env python3
"""Tests for threshold_list's reading of the host. Standalone, no network:
`requests` is a stub whose get() serves from a dict, and post() is replaced.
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

import threshold_list as t

results = []
HEAD = "Symbol|Security Name|Market Category|Reg SHO Threshold Flag|Rule 3210|Filler\n"
PLACEHOLDER = (200, "\r\n\r\n<!DOCTYPE html PUBLIC>")
TUESDAY = date(2026, 12, 22)


class Today(date):
    @classmethod
    def today(cls):
        return cls(TUESDAY.year, TUESDAY.month, TUESDAY.day)


t.date = Today


def check(name, ok, detail=""):
    ok = bool(ok)
    results.append(ok)
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" ({detail})" if detail else ""))


def listing(*symbols):
    return 200, HEAD + "".join(f"{s}|NAME|Q|Y|N|\n" for s in symbols)


def serve(files):
    """{days back: (status, text) or an exception}; anything else a placeholder."""
    def get(url, headers=None, timeout=None):
        for back, answer in files.items():
            if (TUESDAY - timedelta(days=back)).strftime("%Y%m%d") in url:
                if isinstance(answer, Exception):
                    raise answer
                return types.SimpleNamespace(status_code=answer[0], text=answer[1])
        return types.SimpleNamespace(status_code=200, text=PLACEHOLDER[1])
    _requests.get = get


def run(files, on_list, last_date):
    """main(). Returns (exit message or None, state after, posts)."""
    serve(files)
    posts, code = [], None
    with tempfile.TemporaryDirectory() as tmp:
        t.STATE_FILE = Path(tmp) / "s.json"
        t.STATE_FILE.write_text(json.dumps(
            {"on_list": on_list, "last_date": last_date,
             "companies": {c: "2026-08-15" for c, _ in t.watchlist.ciks().values()}}))
        t.WEBHOOK_URL, t.DRY_RUN = "stub", False
        t.post = lambda e: posts.append(e) or True
        with contextlib.redirect_stdout(io.StringIO()):
            try:
                t.main()
            except SystemExit as e:
                code = str(e)
        return code, json.loads(t.STATE_FILE.read_text()), posts


def main():
    print("AN OLDER LIST IS NEVER COMPARED WITH A NEWER ONE")
    # Monday's file was processed with MARA on it, then stops being served.
    code, after, posts = run({4: listing("ZZZ")}, ["MARA"], "2026-12-21")
    check("a list older than the last one processed posts no REMOVED",
          posts == [], str(code))
    check("and says so, with the state untouched",
          code and "older" in code and after["on_list"] == ["MARA"]
          and after["last_date"] == "2026-12-21")
    code, after, posts = run({1: listing("MARA")}, ["MARA"], "2026-12-21")
    check("the same list again is still read", code is None and posts == [])
    code, after, posts = run({1: listing("ZZZ")}, ["MARA"], "2026-12-18")
    check("a newer list still reports a removal",
          code is None and len(posts) == 1 and after["last_date"] == "2026-12-21")

    print("\nA FAULT IS NOT A HOLIDAY")
    for name, answer in (("HTTP 503", (503, "")),
                         ("a timeout", _requests.RequestException())):
        code, after, posts = run({1: answer, 4: listing("ZZZ")}, [], "2026-12-17")
        check(f"{name} on a past weekday fails instead of falling back",
              code and "due" in code and after["last_date"] == "2026-12-17",
              str(code))
    code, after, _ = run({1: PLACEHOLDER, 4: listing("ZZZ")}, [], "2026-12-17")
    check("a weekday holiday, a 200 placeholder, walks back",
          code is None and after["last_date"] == "2026-12-18")
    code, _, _ = run({0: (503, ""), 1: listing("ZZZ")}, [], "2026-12-18")
    check("a fault on today's file, not due yet, does not stop the run", code is None)
    code, _, _ = run({1: PLACEHOLDER, 2: (503, ""), 4: listing("ZZZ")}, [], "2026-12-17")
    check("nor does one on a weekend", code is None)

    serve({1: listing("MARA"), 4: (503, ""), 5: listing("MARA"), 6: listing("ZZZ")})
    with contextlib.redirect_stdout(io.StringIO()):
        try:
            n = t.count_run("MARA", TUESDAY - timedelta(days=1))
        except t.SourceFault:
            n = "raised"
    check("a fault while counting a run does not stop the post", n == 2, str(n))

    print(f"\n{sum(results)}/{len(results)} checks passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
