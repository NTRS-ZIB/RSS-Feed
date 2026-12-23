#!/usr/bin/env python3
"""Tests for the daily recap: which session it posts, and how it shows a ticker
with no new price. No network.

Runs main() with the fetches and the webhook replaced, and reads the message
that would have been posted. The old ticker's bars are made as tempting as
possible: its last session has the biggest move and the biggest volume on the
list, so any path that still treats it as current shows it at the top.

The clock is replaced too, because which session is posted depends on it. The
`--sweep` argument applies a named one-line change to the module per guard and
asserts each one turns a check red.
"""

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import daily_recap as dr
from matplotlib.figure import Figure

PASS, FAIL = "PASS", "FAIL"
results = []


def check(name, ok, detail=""):
    results.append((PASS if ok else FAIL, name))
    print(f"  [{PASS if ok else FAIL}] {name}" + (f" - {detail}" if detail else ""))


# A Friday. The clock defaults to the following Saturday, so a run never reads
# as a session in progress unless it asks to.
LAST = date(2026, 9, 25)
PREV = LAST - timedelta(days=1)
AFTER = datetime(2026, 9, 26, 12, 0, tzinfo=dr.EASTERN)


def bars(n, end, close, prev, vol):
    """n daily bars ending on `end`, quiet until the last one."""
    rows = [(end - timedelta(days=n - 1 - i), prev, 1e6) for i in range(n)]
    rows[-1] = (end, close, vol)
    return rows


def clock(at):
    """A datetime class whose now() is always `at`."""
    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return at.astimezone(tz)
    return Fixed


def et(day, hour, minute):
    return datetime(day.year, day.month, day.day, hour, minute,
                    tzinfo=dr.EASTERN)


def recap(series, at=AFTER, scheduled=False, dry=False, recorded=None,
          post_ok=True):
    """main() over `series` at a given moment, with an optional stored record.

    `recorded` is the raw text of the state file, or None for no file.
    """
    out = SimpleNamespace(sent=[], charted=[], asked=[], sessions=[], log="",
                          state=None)
    state = Path(tempfile.mkdtemp()) / "recap_state.json"
    if recorded is not None:
        state.write_text(recorded)
    fakes = {
        "TICKERS": list(series),
        "ALPACA_KEY_ID": "k", "ALPACA_SECRET": "s",
        "WEBHOOK_URL": "hook", "DRY_RUN": dry,
        "SCHEDULED": scheduled, "STATE_FILE": state, "datetime": clock(at),
        "CHART_FILE": os.path.join(tempfile.mkdtemp(), "recap.png"),
        "fetch_alpaca_all": lambda symbols: series,
        "fetch_intraday": lambda symbols, session: (
            out.asked.extend(symbols) or out.sessions.append(session) or {}),
        "build_chart": lambda stats: out.charted.extend(
            s["label"] for s in stats) or b"png",
        "post": lambda text, png: out.sent.append(text) or post_ok,
    }
    kept = {k: getattr(dr, k) for k in fakes}
    for k, v in fakes.items():
        setattr(dr, k, v)
    log = io.StringIO()
    try:
        with contextlib.redirect_stdout(log):
            dr.main()
    except SystemExit as e:
        out.log = f"exit: {e}\n"
    except Exception as e:      # reported by the checks, not by a traceback
        out.log = f"raised {type(e).__name__}\n"
    finally:
        for k, v in kept.items():
            setattr(dr, k, v)
    out.log += log.getvalue()
    if state.exists():
        out.state = state.read_text()
    return out


def run(series):
    """main() over `series`. Returns (message, charted labels, asked labels)."""
    r = recap(series)
    return r.sent[0], r.charted, r.asked


def head(r):
    """First line of the one message posted, or "" if nothing was."""
    return r.sent[0].split("\n")[0] if len(r.sent) == 1 else ""


def saved(r):
    try:
        return json.loads(r.state)["last_close"]
    except (TypeError, ValueError):
        return None


def record(day):
    return json.dumps({"last_close": day.isoformat()})


def intraday_window(session, at):
    """(start, end) asked of the provider for one session's chart."""
    asked = []

    def get(url, params=None, **kw):
        asked.append((params["start"], params["end"]))
        return SimpleNamespace(status_code=200, json=lambda: {"bars": {}})

    kept = dr.requests, dr.datetime
    dr.requests = SimpleNamespace(get=get, RequestException=OSError)
    dr.datetime = clock(at)
    try:
        dr.fetch_intraday(["MARA"], session)
    finally:
        dr.requests, dr.datetime = kept
    return asked[0] if asked else None


def caption(day, with_bars, n=2):
    """The caption build_chart() draws for a session on `day`."""
    seen, real = [], Figure.suptitle
    stats = [dict(dr.summarise(f"T{i}", bars(5, day, 11.0, 10.0, 1e6)),
                  intraday=[10.0, 10.5, 11.0] if i < with_bars else None)
             for i in range(n)]
    Figure.suptitle = lambda self, t, **kw: seen.append(t) or real(self, t, **kw)
    try:
        dr.build_chart(stats)
    finally:
        Figure.suptitle = real
    return seen[0]


def row(text, label):
    return next((l for l in text.split("\n") if l.startswith(label)), "")


def session_checks(fresh):
    # LAST's bar is today's in all of these, and it is a partial one.
    late = et(LAST, 11, 55)

    print("\nA SCHEDULED RUN LANDING IN THE NEXT SESSION")
    r = recap(fresh, late, scheduled=True)
    check("posts the last completed close", head(r) == "Close Thu 24 Sep",
          head(r))
    check("today's partial price appears nowhere", "37.00" not in r.sent[0])
    check("records the close it posted, not today",
          saved(r) == PREV.isoformat(), str(saved(r)))
    check("charts the session it reports", r.sessions == [PREV],
          str(r.sessions))
    r = recap(dict(fresh, NEW=[(LAST, 5.0, 1e6)]), late, scheduled=True)
    check("a ticker whose only bar is today's is new, not a failed fetch",
          "NEW 0bar" in r.sent[0] and "no data" not in r.sent[0], r.sent[0])

    print("\nWHEN THE SESSION IS COMPLETE")
    r = recap(fresh, et(LAST, 16, 4), scheduled=True)
    check("16:04 ET still counts as in progress",
          head(r) == "Close Thu 24 Sep", head(r))
    r = recap(fresh, et(LAST, 16, 20), scheduled=True)
    check("16:20 ET does not", head(r) == "Close Fri 25 Sep", head(r))
    check("and that close is recorded", saved(r) == LAST.isoformat())

    print("\nA CLOSE ALREADY POSTED")
    r = recap(fresh, scheduled=True, recorded=record(LAST))
    check("a scheduled run posts nothing", r.sent == [])
    check("charts nothing", r.charted == [])
    check("and logs why", "2026-09-25 is already posted" in r.log, r.log)
    r = recap(fresh, late, scheduled=True, recorded=record(LAST))
    check("nor does one whose newest close is older than the record",
          r.sent == [])
    r = recap(fresh, scheduled=True, recorded=record(PREV))
    check("a newer close is posted", head(r) == "Close Fri 25 Sep", head(r))
    r = recap(fresh, recorded=record(LAST))
    check("a manual run may repost", head(r) == "Close Fri 25 Sep", head(r))
    later = LAST + timedelta(days=3)
    r = recap(fresh, recorded=record(later))
    check("a manual repost of an older close keeps the newer record",
          saved(r) == later.isoformat(), str(saved(r)))
    for label, bad in (("empty", ""), ("wrong shape", "[]"),
                       ("bad date", '{"last_close": "soon"}')):
        r = recap(fresh, scheduled=True, recorded=bad)
        check(f"an unreadable record posts ({label})",
              head(r) == "Close Fri 25 Sep" and saved(r) == LAST.isoformat(),
              r.log[:80])

    print("\nWHAT COUNTS AS POSTED")
    r = recap(fresh, late)
    check("a manual run mid-session shows it as INTRADAY",
          head(r) == "INTRADAY Fri 25 Sep", head(r))
    check("and records nothing", r.state is None, str(r.state))
    r = recap(fresh, dry=True)
    check("a dry run posts and records nothing",
          r.sent == [] and r.state is None, str(r.state))
    r = recap(fresh, scheduled=True, post_ok=False)
    check("a failed post records nothing",
          r.state is None and "Post failed" in r.log, str(r.state))


def chart_checks(fresh):
    print("\nTHE CHART'S SESSION")
    got = intraday_window(PREV, et(LAST, 11, 55))
    check("an earlier session is asked for open to close",
          got == ("2026-09-24T13:30:00Z", "2026-09-24T19:59:59Z"), str(got))
    got = intraday_window(LAST, et(LAST, 11, 55))
    check("one in progress stops short of the restricted window",
          got == ("2026-09-25T13:30:00Z", "2026-09-25T15:35:00Z"), str(got))
    full, part = caption(PREV, 2), caption(PREV, 1)
    check("the caption dates the session",
          full.startswith("Thu 24 Sep session  09:30"), full)
    check("and still does when some panels fall back",
          part.startswith("Thu 24 Sep session (1/2)"), part)


def width_checks():
    print("\nEVERY LINE FITS A PHONE")
    # Every header note at once, each with more names than fit on one line,
    # both mid-session and after the close.
    many = {f"TK{i:02}": bars(100, LAST, 11.0, 10.0, 9e6) for i in range(9)}
    many.update({f"OLD{i}": bars(100, PREV, 11.0, 10.0, 1e6)
                 for i in range(6)})
    many.update({f"NEW{i}": [(LAST, 5.0, 1e6)] for i in range(4)})
    many.update({f"BAD{i}": [] for i in range(6)})
    for label, at in (("mid-session", et(LAST, 11, 55)), ("closed", AFTER)):
        text = recap(many, at).sent[0]
        long = [l for l in text.split("\n") if len(l) > 28]
        check(f"{label}", long == [], str(long))
        names = text.split("\nvia ")[0]
        check(f"{label}: no name is lost in the wrapping",
              all(t in names for t in many), names)


def workflow_checks():
    """An env var the workflow does not map reads as empty, with no error."""
    print("\nTHE WORKFLOW")
    here = Path(__file__).resolve().parent
    source = Path(dr.__file__).read_text(encoding="utf-8")
    flow = (here / ".github/workflows/recap.yml").read_text(encoding="utf-8")
    read = set(re.findall(r'environ\.get\("(\w+)"', source))
    absent = sorted(n for n in read if f"          {n}: " not in flow)
    check("maps every variable the module reads", read and not absent,
          str(absent))
    # Each of these broken puts back a fault this suite would otherwise miss.
    check("only the cron is scheduled",
          "SCHEDULED: ${{ github.event_name == 'schedule' }}\n" in flow)
    persist = flow.split("- name: Persist state")[1].split("- name:")[0]
    check("a dry run never persists",
          "\n        if: ${{ !inputs.dry_run }}\n" in persist)
    check("the job may push", "\n  contents: write" in flow)
    fetches = re.findall(r"^ *(.*git fetch .*)$", flow, re.M)
    check("a failed fetch is handled, not fatal", len(fetches) == 2
          and all(f.startswith("if ! git fetch") for f in fetches), str(fetches))
    check("commits the file the module writes",
          f"git add {dr.STATE_FILE}\n" in flow, str(dr.STATE_FILE))


# (name, text in daily_recap.py, replacement). One line each.
MUTATIONS = [
    ("scheduled keeps today's bar", "if not (SCHEDULED and r[0] == in_progress)",
     "if True"),
    ("manual drops today's bar", "if not (SCHEDULED and r[0] == in_progress)",
     "if r[0] != in_progress"),
    ("session ends at 16:00", "+ timedelta(minutes=ALPACA_DELAY_MINUTES)\n    return",
     "+ timedelta(0)\n    return"),
    ("16:20 itself is in progress", "if now < complete", "if now <= complete"),
    ("dropped bar reads as no data", "        elif rows:", "        elif done:"),
    ("no skip", "if posted and latest <= posted", "if False"),
    ("any record skips", "if posted and latest <= posted", "if posted"),
    ("skip only on equality", "latest <= posted", "latest == posted"),
    ("manual runs skip too", "    if SCHEDULED:\n", "    if True:\n"),
    ("skip is not explained", '{posted} is already "', '{posted} "'),
    ("record moves back", "max(day, last_posted() or day)", "day"),
    ("unreadable JSON raises", "except (ValueError, KeyError, TypeError) as",
     "except (KeyError, TypeError) as"),
    ("wrong shape raises", "except (ValueError, KeyError, TypeError) as",
     "except (ValueError, KeyError) as"),
    ("INTRADAY is recorded", "        if not partial:\n            record",
     "        if True:\n            record"),
    ("nothing is recorded", "            record_posted(latest)",
     "            pass"),
    ("dry run records", "    if DRY_RUN:\n        print(f\"Dry run complete",
     "    if DRY_RUN:\n        record_posted(latest)\n"
     "        print(f\"Dry run complete"),
    ("failed post records", "    if post(text, png):",
     "    record_posted(latest)\n    if post(text, png):"),
    ("chart asks for today", "for s in current], latest)",
     "for s in current], datetime.now(EASTERN).date())"),
    ("chart window ignores the session",
     "datetime.combine(session, open_hour", "datetime.combine(now, open_hour"),
    ("chart runs past the close", "end = min(", "end = max("),
    ("after-hours bar included", "- timedelta(seconds=1)", "- timedelta(0)"),
    ("caption says today", """f"{stats[0]['date']:%a %d %b} session\"""",
     '"today\'s session"'),
    ("notes do not wrap", "> LINE_WIDTH", "> 999"),
    ("wrapping drops a name", 'lines.append(f"  {item}")', "pass"),
    ("long intraday note", "open, figures are partial",
     "session open, figures are partial"),
    ("env var renamed", 'environ.get("SCHEDULED"', 'environ.get("IS_CRON"'),
    ("state file renamed", 'Path("recap_state.json")', 'Path("recap.json")'),
]


# The same, for recap.yml.
FLOW_MUTATIONS = [
    ("nothing is scheduled", "event_name == 'schedule'", "event_name == 'cron'"),
    ("dry runs persist", "if: ${{ !inputs.dry_run }}", "if: always()"),
    ("cannot push", "contents: write", "contents: read"),
    ("persist fetch is fatal", """            if ! git fetch -q origin "$GITHUB_REF_NAME"; then""",
     """            git fetch -q origin "$GITHUB_REF_NAME"\n            if false; then"""),
]


def sweep():
    """Apply each mutation to a copy and require a FAILED CHECK, not a crash."""
    here = Path(__file__).resolve().parent
    source = (here / "daily_recap.py").read_text(encoding="utf-8")
    suite = Path(__file__).read_text(encoding="utf-8")
    recap_yml = (here / ".github/workflows/recap.yml").read_text(encoding="utf-8")
    silent = 0
    jobs = ([(m, source) for m in MUTATIONS]
            + [(m, recap_yml) for m in FLOW_MUTATIONS])
    for (name, old, new), target in jobs:
        module, yml = source, recap_yml
        if target is source:
            module = source.replace(old, new)
        else:
            yml = recap_yml.replace(old, new)
        if target.count(old) != 1:
            verdict, detail = "NOT APPLIED", f"{target.count(old)} matches"
        else:
            # A fresh directory each time, so no cached bytecode is reused.
            tmp = Path(tempfile.mkdtemp())
            (tmp / "daily_recap.py").write_text(module, encoding="utf-8")
            (tmp / "test_daily_recap.py").write_text(suite, encoding="utf-8")
            for local in ("watchlist.py", "webhook_post.py"):
                (tmp / local).write_bytes((here / local).read_bytes())
            flow = tmp / ".github" / "workflows"
            flow.mkdir(parents=True)
            (flow / "recap.yml").write_text(yml, encoding="utf-8")
            r = subprocess.run(
                [sys.executable, "-X", "utf8", "test_daily_recap.py"],
                cwd=tmp, capture_output=True, text=True, encoding="utf-8")
            red = re.findall(r"\[FAIL\] (.+)", r.stdout)
            finished = "checks passed" in r.stdout
            verdict = "red" if red and finished else (
                "CRASHED" if not finished else "SILENT")
            detail = red[0][:70] if red else r.stderr.strip()[-120:]
        silent += verdict != "red"
        print(f"  [{verdict}] {name} - {detail}")
    print(f"\n{len(jobs)} mutations, {silent} not caught")
    return 1 if silent else 0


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
          "~ 52w over <252 sessions:\n  ANY\n" in text)
    check("it is charted", "ANY" in charted)

    session_checks(fresh)
    chart_checks(fresh)
    width_checks()
    workflow_checks()

    bad = sum(1 for r, _ in results if r == FAIL)
    print(f"\n{len(results) - bad}/{len(results)} checks passed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(sweep() if "--sweep" in sys.argv else main())
