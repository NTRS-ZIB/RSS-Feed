#!/usr/bin/env python3
"""Tests for ftd_monitor's file check and its CUSIP memory. Standalone, no
network: `requests` is a stub, and the index, the session and post() are
replaced.

The filler and the three non-data lines copy a real file: 57,115 data lines in
2026-11b, one header and two trailers.
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import types
import zipfile

_requests = types.ModuleType("requests")
_requests.RequestException = type("RequestException", (Exception,), {})
sys.modules["requests"] = _requests

import ftd_monitor as f

results = []
PINS = f.PINNED_BY_TICKER
NEW, OLD = PINS["HUT"][:2]              # 44812J104, 44812T102
MARA = PINS["MARA"][0]


def check(name, ok, detail=""):
    ok = bool(ok)
    results.append(ok)
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" ({detail})" if detail else ""))


def fails_file(entries, filler=12_000, sep="|", junk=0):
    lines = ["SETTLEMENT DATE|CUSIP|SYMBOL|QUANTITY (FAILS)|DESCRIPTION|PRICE"]
    lines += [f"20261201|000000000|QQQQQ{sep}100{sep}FILLER{sep}1.00"] * filler
    lines += [f"{d}|{c}|{s}|{q}|NAME|1.00" for d, c, s, q in entries]
    lines += ["garbage"] * junk
    lines += ["Trailer record count 1", "Trailer total quantity of shares 1"]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("cnsfails.txt", "\n".join(lines))
    return buf.getvalue()


class Session:
    def __init__(self, files):
        self.files = files

    def get(self, url, timeout=None):
        return types.SimpleNamespace(content=self.files[url],
                                     raise_for_status=lambda: None)


def run(files, last_cusip=None, last_period="202611b", replay=0):
    """main() over {period: bytes}. Returns (code, state after, posts, log)."""
    posts, log = [], io.StringIO()
    state = {"last_period": last_period, "cusips": {}, "history": {
        "HUT": {p: {"peak": 1000, "days": 1, "peak_date": "20261101"}
                for p in ("202610a", "202610b", "202611a", "202611b")}}}
    if last_cusip is not None:
        state["last_cusip"] = last_cusip
    f.fetch_index = lambda s: sorted(((p, p) for p in files), reverse=True)
    f.session = lambda: Session(files)
    f.post = lambda e: posts.append(e) or True
    f.WEBHOOK, f.REQUEST_GAP, f.REPLAY, f.DRY_RUN = "stub", 0, replay, bool(replay)
    with tempfile.TemporaryDirectory() as tmp:
        f.STATE_FILE = os.path.join(tmp, "s.json")
        with open(f.STATE_FILE, "w") as fh:
            json.dump(state, fh)
        with contextlib.redirect_stdout(log):
            code = f.main()
        with open(f.STATE_FILE) as fh:
            return code, json.load(fh), posts, log.getvalue()


def main():
    print("A FILE THAT IS NOT A FAILS FILE")
    hut = [("20261202", NEW, "HUT", 900)]
    code, after, posts, log = run({"202612a": fails_file(hut)})
    check("a normal file is posted and marked done",
          code == 0 and len(posts) == 1 and after["last_period"] == "202612a", log[-120:])
    for name, data in (
            ("too few data lines", fails_file(hut, filler=500)),
            ("more than 1% of lines rejected", fails_file(hut, junk=200)),
            ("no roster ticker anywhere", fails_file([])),
            ("a roster quantity in another number format",
             fails_file(hut + [("20261202", MARA, "MARA", "450,000")]))):
        code, after, posts, log = run({"202612a": data})
        check(f"{name}: fails, posts nothing, saves nothing",
              code == 1 and not posts and after["last_period"] == "202611b",
              next((x for x in log.split("\n") if "usable" in x), "no message"))
    week = [("20261202", MARA, "MARA", 900)] * 150
    code, after, posts, log = run(
        {"202612a": fails_file(week + [("20261203", MARA, "MARA", ".")])})
    check("one unreadable quantity in 151 is logged and does not block the file",
          code == 0 and len(posts) == 1 and "1 unparsable" in log, log[-120:])

    print("\nA SPLIT BETWEEN TWO FILES")
    split = {"202612a": fails_file([("20261202", NEW, "HUT", 900)])}
    code, after, posts, log = run(split, {"HUT": OLD})
    check("a CUSIP changed since the stored one is on the post",
          posts and "New CUSIP, usually a reverse split: HUT." in posts[0]["description"])
    check("and in the log", "HUT appears under 2 CUSIPs" in log)
    check("and is stored, so it is said once", after["last_cusip"] == {"HUT": NEW})
    for name, stored in (("with nothing stored", None),
                         ("when the CUSIP is unchanged", {"HUT": NEW})):
        code, after, posts, log = run(split, stored)
        check(f"no notice {name}", posts and "New CUSIP" not in posts[0]["description"]
              and "CUSIPs:" not in log)
        if stored is None:
            check("but the CUSIP is now held", after.get("last_cusip") == {"HUT": NEW})

    last = {"HUT": NEW}
    moved = f.track_cusips(last, {"HUT": [("20261203", 5, OLD)]})
    check("fails draining off a retired pin are not a split",
          moved == {} and last == {"HUT": NEW})
    unpinned = "44812J999"
    last, said = {"HUT": NEW}, []
    for date, cusip in (("20261203", unpinned), ("20261217", NEW),
                        ("20270104", unpinned)):
        said.append(f.track_cusips(last, {"HUT": [(date, 5, cusip)]}))
    check("nor when the new CUSIP is not pinned yet: said once, and kept",
          said == [{"HUT": (NEW, unpinned)}, {}, {}] and last == {"HUT": unpinned},
          said)
    refused = next(iter(f.REFUSED_CUSIPS))
    spcx = PINS["SPCX"][0]
    last = {"SPCX": refused}
    moved = f.track_cusips(last, {"SPCX": [("20261203", 5, spcx)]})
    check("a stored CUSIP since REFUSED is replaced without a notice",
          moved == {} and last == {"SPCX": spcx})
    last = {}
    f.track_cusips(last, {"HUT": [("20261203", 5, NEW), ("20261201", 9, OLD)]})
    check("the newest row decides, not the last in the file", last == {"HUT": NEW})

    code, after, posts, log = run(
        {"202612a": fails_file([("20261202", NEW, "HUT", 900)])}, {"HUT": OLD}, replay=1)
    check("a replay is not compared with the live CUSIP", "CUSIPs:" not in log)

    kept = f.STATE_FILE
    with tempfile.TemporaryDirectory() as tmp:
        f.STATE_FILE = os.path.join(tmp, "s.json")
        with open(f.STATE_FILE, "w") as fh:
            json.dump({"last_cusip": {"ANY": PINS["DRK"][1]}}, fh)
        with contextlib.redirect_stdout(io.StringIO()):
            s = f.load_state()
    f.STATE_FILE = kept
    check("the memory follows a rename", s["last_cusip"] == {"DRK": PINS["DRK"][1]})

    print(f"\n{sum(results)}/{len(results)} checks passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
