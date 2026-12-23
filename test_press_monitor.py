#!/usr/bin/env python3
"""Tests for press_monitor's pure functions. Standalone, no network.

feedparser is stubbed below because it is absent from a plain working copy.
That is safe ONLY because feedparser is touched solely by parse_feed, which
none of the functions tested here calls. If a test ever needs a
feed-parsing function, REMOVE THE STUB rather than extending it: a stub
that grows is a stub that starts hiding things.

THE ONE THAT MATTERS: prefix matching does not bridge a form-type rename.
The SEC renamed SC 13D to SCHEDULE 13D and 117 filings went unposted,
because "SCHEDULE 13D".startswith("SC 13D") is False and nothing said so.
drift_candidates exists to catch the next rename, and the checks below are
what stop it quietly ceasing to.
"""

import contextlib
import io
import json
import pathlib
import re
import subprocess
import sys
import tempfile
import time
import types

sys.modules.setdefault("feedparser", types.ModuleType("feedparser"))

import press_monitor as pm

PASS, FAIL = "PASS", "FAIL"
OUT = sys.stdout      # check() must be seen from inside a captured block too
results = []


def check(name, ok, detail=""):
    results.append((PASS if ok else FAIL, name))
    print(f"  [{PASS if ok else FAIL}] {name}" + (f" — {detail}" if detail else ""),
          file=OUT)


def health_run(state, feed_ok):
    """report_feed_health with stdout captured and no webhook configured.

    OPS_WEBHOOK_URL is blanked rather than trusted to be unset, so these
    checks cannot post to a real channel from a machine that has it in the
    environment.
    """
    buf = io.StringIO()
    saved = pm.OPS_WEBHOOK_URL
    pm.OPS_WEBHOOK_URL = ""
    try:
        with contextlib.redirect_stdout(buf):
            pm.report_feed_health(state, feed_ok)
    finally:
        pm.OPS_WEBHOOK_URL = saved
    return buf.getvalue()


def feed_item(ticker, raw, published, title="T"):
    """One item the way collect_ir returns it: built bare, then keyed."""
    return pm.key_by_company([{
        "uid": raw, "ticker": ticker, "source": f"{ticker} IR",
        "title": title, "link": "", "published": published,
        "is_edgar": False}])[0]


class Reply:
    """What a stubbed requests call answers with."""

    def __init__(self, status, body=None, text=""):
        self.status_code, self._body, self.text = status, body, text

    def json(self):
        if self._body is None:
            raise ValueError("no JSON")
        return self._body


@contextlib.contextmanager
def scripted(replies, **attrs):
    """pm with requests answering from `replies` and every sleep skipped.

    Each reply is a Reply or an exception to raise, and the last one repeats.
    Yields a namespace: `calls` counts requests, `log` holds stdout + stderr.
    """
    seen = types.SimpleNamespace(calls=0, sent=[], slept=[], log=io.StringIO())

    def answer(*args, **kw):
        reply = replies[min(seen.calls, len(replies) - 1)]
        seen.calls += 1
        seen.sent.append(kw.get("json"))
        if isinstance(reply, Exception):
            raise reply
        return reply

    fake = types.SimpleNamespace(
        get=answer, post=answer,
        **{n: getattr(pm.requests, n) for n in (
            "RequestException", "ReadTimeout", "ConnectionError")})
    clock = types.SimpleNamespace(
        sleep=seen.slept.append, time=time.time, strptime=time.strptime)
    attrs = {"requests": fake, "time": clock, **attrs}
    saved = {k: getattr(pm, k) for k in attrs}
    try:
        for k, v in attrs.items():
            setattr(pm, k, v)
        with contextlib.redirect_stdout(seen.log), \
                contextlib.redirect_stderr(seen.log):
            yield seen
    finally:
        for k, v in saved.items():
            setattr(pm, k, v)


GLXY_CARD = """<li class="post-list2__item grid__item {cls} newsroom">
  <a class="card2__link" href="{href}"><figure></figure>
  <p class="card2__eyebrow">{when}</p><h3 class="card2__title">{title}</h3></a>
  </li>"""


def galaxy_items(cards, feed=()):
    """collect_ir() over a stubbed newsroom page and GLXY feed.

    `cards` is (class, href, published, title); an empty `feed` is a refusal.
    """
    page = "".join(GLXY_CARD.format(
        cls=c, href=h, title=t,
        when=time.strftime("%B %d, %Y", time.gmtime(p)))
        for c, h, p, t in cards)
    none = lambda: []
    stubs = {
        "requests": types.SimpleNamespace(
            RequestException=pm.requests.RequestException,
            get=lambda *a, **k: types.SimpleNamespace(status_code=200,
                                                      text=page)),
        "scrape_hut8": none, "read_dgxx": none, "read_abtc": none,
        "IR_FEEDS": {"GLXY": "https://investor.galaxy.com/f"},
        "parse_feed": lambda url: (pm.FeedRead(list(feed), 200) if feed
                                   else pm.FeedRead([], 403)),
    }
    saved = {k: getattr(pm, k) for k in stubs}
    try:
        for k, v in stubs.items():
            setattr(pm, k, v)
        with contextlib.redirect_stdout(io.StringIO()):
            items, last.feed_ok = pm.collect_ir()
            return items
    finally:
        for k, v in saved.items():
            setattr(pm, k, v)


def edgar_items(filings):
    """collect_all() over {ticker: [index row]}, with no request made."""
    saved = pm.company_filings
    by_cik = {str(n): rows for n, rows in enumerate(filings.values(), 1)}
    pm.company_filings = by_cik.get
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            return pm.collect_all({t: (str(n), t) for n, t in
                                   enumerate(filings, 1)})
    finally:
        pm.company_filings = saved


# What the last full_run() did beyond its return value: `ops` notices sent,
# `log` printed, `exit` status (None when main() returned normally).
last = types.SimpleNamespace(ops=[], log="", exit=None, feed_ok={})


def full_run(state, ir_items, result=pm.SENT, edgar=([], [], {}), feed_ok=None,
             ops_up=True, proxy=None):
    """pm.main() with every fetch, post and second file stubbed.

    Returns (titles posted, the state it saved); the rest is in `last`.
    `result` is what post() returns, or a function of the item. requests is
    replaced with something that raises, so a path nobody stubbed fails here
    instead of reaching a real webhook.
    """
    posted = []
    last.ops, last.exit = [], None
    log = io.StringIO()

    class NoNetwork:
        RequestException = pm.requests.RequestException

        def __getattr__(self, name):
            raise AssertionError(f"requests.{name} reached from a test")

    def fake_post(item, webhook, color=None):
        posted.append(item["title"])
        return result(item) if callable(result) else result

    def fake_ops(text):
        last.ops.append(text)
        return ops_up

    with tempfile.TemporaryDirectory() as d:
        path = pathlib.Path(d) / "state.json"
        path.write_text(json.dumps(state))
        stubs = {
            "STATE_FILE": path, "DRY_RUN": False,
            "WEBHOOK_URL": "stub",
            "INSIDER_WEBHOOK_URL": "stub" if edgar[1] else "",
            "OPS_WEBHOOK_URL": "", "SEC_USER_AGENT": "stub",
            "requests": NoNetwork(), "post": fake_post,
            "collect_all": lambda resolved: (list(edgar[0]), list(edgar[1]),
                                             dict(edgar[2])),
            "collect_ir": lambda: (ir_items, dict(feed_ok or {})),
            "_ops_notice": fake_ops,
            "keep_proxy": lambda item: proxy,
            "record_disclosed_dates": lambda items, uids: None,
        }
        saved = {k: getattr(pm, k) for k in stubs}
        try:
            for k, v in stubs.items():
                setattr(pm, k, v)
            with contextlib.redirect_stdout(log), \
                    contextlib.redirect_stderr(log):
                try:
                    pm.main()
                except SystemExit as e:
                    last.exit = e.code
            last.log = log.getvalue()
            return posted, json.loads(path.read_text())
        finally:
            for k, v in saved.items():
                setattr(pm, k, v)


def notices(state, feed_ok, unseen=(), now=None, up=True):
    """(ops notices, log) from one report_feed_health call.

    `up` is whether Discord took them."""
    sent, buf = [], io.StringIO()
    saved = pm._ops_notice
    pm._ops_notice = lambda text: sent.append(text) or up
    try:
        with contextlib.redirect_stdout(buf):
            pm.report_feed_health(state, feed_ok, unseen, now)
    finally:
        pm._ops_notice = saved
    return sent, buf.getvalue()


def source_health_checks(now, hour, day, stored):
    print("\nTHE SITE READERS ARE CHECKED LIKE THE FEEDS")
    readers = {"scrape_hut8": [], "read_dgxx": [], "read_abtc": [],
               "scrape_galaxy": [{"uid": "g", "ticker": "GLXY", "title": "G",
                                  "link": "", "published": now}]}
    with scripted([Reply(500)], IR_FEEDS={},
                  **{k: (lambda v=v: v) for k, v in readers.items()}):
        got, feed_ok = pm.collect_ir()
    # Mutation: `feed_ok[label] = bool(got)` removed, or `= True`.
    check("A DARK SITE READER REACHES THE HEALTH CHECK",
          feed_ok == {"HUT site": False, "GLXY site": True,
                      "DGXX site": False, "ABTC site": False}, str(feed_ok))
    check("its items say which source they were read from",
          [i["read_from"] for i in got] == ["GLXY site"])

    # The first pass after the deploy, against the records the feeds have.
    state = {"feeds": {"BGDE": {"fails": 341, "alerted": True}}}
    dark = {"BGDE": False, "DGXX site": False, "HUT site": False}
    first, _ = notices(state, dark)
    check("the first run with the new counters raises nothing", first == [])
    # Mutation: `dark.append(label)` also calls `_ops_notice(label)`.
    second, _ = notices(state, dark)
    check("SOURCES GOING DARK TOGETHER SHARE ONE NOTICE",
          len(second) == 1 and "DGXX site, HUT site" in second[0]
          and "BGDE" not in second[0], str(second))
    # Mutation: `and not rec["alerted"]` dropped.
    check("and it is said once per episode", notices(state, dark)[0] == [])

    # Mutation: `if feed_ok and IR_FEEDS` -> `if feed_ok`.
    saved, pm.IR_FEEDS = pm.IR_FEEDS, {}
    try:
        notices(state, {"HUT site": False})
    finally:
        pm.IR_FEEDS = saved
    check("no configured feeds at all still prunes nothing",
          "BGDE" in state["feeds"])

    print("\nROWS THAT ARRIVE AND DO NOT SURVIVE")
    untitled = [{"documentId": str(n), "_id": str(n), "date": "2026-12-01"}
                for n in range(25)]
    # Mutation: `if not items:` -> `if False:` in read_dgxx.
    with scripted([Reply(200, {"data": untitled})]) as run:
        got = pm.read_dgxx()
    check("DGXX rows with no title are a parse failure",
          got == [] and "PARSE FAILURE" in run.log.getvalue())
    # Mutation: `if len(items) < ABTC_FLOOR` -> `if False`.
    rows = [dict(r, title="T") if n < 3 else r
            for n, r in enumerate(untitled)]
    with scripted([Reply(200, {"result": rows})]) as run:
        got = pm.read_abtc()
    check("ABTC's floor applies to finished items",
          got == [] and "PARSE FAILURE" in run.log.getvalue(),
          "3 of 25 had a title, the floor is 5")
    with scripted([Reply(200, {"result": [dict(r, title="T")
                                          for r in untitled]})]):
        check("a healthy ABTC answer still passes",
              len(pm.read_abtc()) == 25)

    print("\nWHAT A RETURNING SOURCE LOST IS NAMED")
    began = now - 25 * day
    records = {"feeds": {"IREN": {"fails": 682, "alerted": True,
                                  "since": began}}}

    def iren(raw, age, title):
        return dict(feed_item("IREN", raw, now - age * day, title),
                    read_from="IREN")

    releases = [iren("1", 60, "evicted long ago"), iren("2", 20, "posted"),
                iren("3", 12, "Q3 date announcement"), iren("4", 1, "recent")]
    # Bare "2" in seen is how a release posted before the changeover to
    # TICKER:id looks.
    posts, _s = full_run(
        stored(["2"], feed_ids_keyed_from=now, **records), releases,
        feed_ok={"IREN": True})
    told = "\n".join(last.ops)
    when = time.strftime("%Y-%m-%d", time.gmtime(now - 12 * day))
    # Mutation: `head += (` -> `_ = (`, or `unseen` dropped from the call.
    check("A MISSED RELEASE IS NAMED WITH TICKER, DATE AND TITLE",
          len(last.ops) == 1
          and f"- IREN {when} Q3 date announcement" in told, told)
    check("the log names it too",
          "missed while dark" in last.log
          and f"IREN {when} Q3 date announcement" in last.log)
    # Mutation: pass `items + insider_items` instead of `fresh + ...`.
    check("A RELEASE ALREADY POSTED UNDER ITS BARE ID IS NOT LISTED",
          "posted" not in told.replace("NOT posted", ""), told)
    # Mutation: `floor = since - ...` -> `floor = 1`.
    check("one that was already too old before the outage is not listed",
          "evicted" not in told)
    # Mutation: `and not within_age(i, now)` dropped.
    check("a recent one posts and is not called lost",
          posts == ["recent"] and "recent" not in told)

    # The seven feeds dark at the deploy have no start on record.
    sent, _ = notices({"feeds": {"IREN": {"fails": 9, "alerted": True}}},
                      {"IREN": True}, releases[2:3], now)
    check("with no recorded start the item is listed and that is said",
          "Q3 date" in sent[0] and "before its start was recorded" in sent[0])
    sent, _ = notices({"feeds": {"IREN": {"fails": 9, "alerted": True,
                                          "since": now - day}}},
                      {"IREN": True}, [], now)
    check("a recovery that lost nothing claims no loss",
          len(sent) == 1 and "NOT posted" not in sent[0], str(sent))

    print("\nA NOTICE DISCORD DID NOT TAKE")
    state, down = {}, {"IREN": False}
    notices(state, down, now=now - 20 * day)
    tries = [len(notices(state, down, now=now, up=up)[0])
             for up in (False, True, True)]
    # Mutation: `if _ops_notice("\\n".join(lines)):` -> also `or True`.
    check("AN OUTAGE NOTICE IS TRIED UNTIL IT ARRIVES", tries == [1, 1, 0],
          str(tries))
    # Mutation: `if not rec["fails"]:` before `since` -> `if True:`.
    check("the outage still starts at its first failed read",
          state["feeds"]["IREN"].get("since") == int(now - 20 * day))
    first, _ = notices(state, {"IREN": True}, releases[2:3], now, up=False)
    # Mutation: `rec.pop("since", None)` -> `pass`.
    check("and recovery clears the start",
          "since" not in state["feeds"]["IREN"])
    second, _ = notices(state, {"IREN": True}, [], now)
    third, _ = notices(state, {"IREN": True}, [], now)
    # Mutation: `state["ops_pending"] = pending` -> `pass`.
    check("A RECOVERY NOTICE IS KEPT, WITH ITS LIST, UNTIL IT ARRIVES",
          first == second and "Q3 date" in second[0] and third == []
          and "ops_pending" not in state, str((second, third)))
    state = {"ops_pending": ["a", "b", "c"], "feeds": {
        "IREN": {"fails": 9, "alerted": True}}}
    notices(state, {"IREN": True}, [], now, up=False)
    # Mutation: `[-3:]` removed.
    kept = state.get("ops_pending", [])
    check("only the last few are kept", len(kept) == 3 and kept[0] == "b")
    state = {"feeds": {"IREN": {"fails": 9, "alerted": False}}}
    sent, _ = notices(state, {"IREN": True}, releases[2:3], now)
    # Mutation: `if rec["fails"] >= FEED_FAIL_ALERT:` -> `if rec["alerted"]:`.
    check("an outage ops never heard of still has its losses named",
          len(sent) == 1 and "Q3 date" in sent[0], str(sent))

    ir = "https://investor.galaxy.com/news-releases/detail/9555"
    lost = galaxy_items([], [{"id": "9555", "title": "Helios", "link": ir,
                              "published_parsed": time.gmtime(now - 10 * day)}])
    # Mutation: `"read_from": label,` removed from collect_ir's feed item.
    check("a real feed item names the feed it was read from",
          [i.get("read_from") for i in lost] == ["GLXY"])
    sent, _ = notices({"feeds": {"GLXY": {"fails": 9, "alerted": True}}},
                      {"GLXY": True}, lost, now)
    # Mutation: `i.get("read_from") == "GLXY"` -> `False`.
    check("a missed Galaxy release is not flatly called unposted",
          len(sent) == 1 and "may have posted from its newsroom" in sent[0],
          str(sent))
    today = time.strftime("%Y-%m-%d", time.gmtime(now))
    got = edgar_items({"MARA": [{"form": f, "accession": f, "filed": today,
                                 "items": "", "description": ""}
                                for f in ("10-Q", "4")]})
    # Mutation: `"read_from": label,` removed from collect_all's base.
    check("and a filing the EDGAR label it was read under",
          [i.get("read_from") for i in got[0] + got[1]] == ["MARA EDGAR"] * 2
          and list(got[2]) == ["MARA EDGAR"])

    # Mutation: `if len(text) <= NOTICE_LIMIT` -> `if True`.
    many = [iren(str(n), 10, "A long release title " * 6) for n in range(60)]
    text = pm.bounded_notice("head", many)
    shown = text.count("\n- ")
    check("a long list stays inside Discord's limit and counts the rest",
          len(text) <= 2000 and 5 < shown < 60
          and text.endswith(f"...and {60 - shown} more."),
          f"{len(text)} characters, {shown} shown")

    # Mutation: the `allowed_mentions` entry removed.
    with scripted([Reply(204)], OPS_WEBHOOK_URL="stub", DRY_RUN=False) as run:
        ok = pm._ops_notice("@everyone")
    check("a title in an ops notice cannot ping anyone",
          ok and run.sent[0].get("allowed_mentions") == {"parse": []})
    with scripted([pm.requests.ConnectionError()], OPS_WEBHOOK_URL="stub",
                  DRY_RUN=False):
        check("an ops notice that fails is reported, not raised",
              pm._ops_notice("x") is False)

    print("\nEDGAR NOT ANSWERING IS NOT A COMPANY WITH NO FILINGS")
    # Mutation: the HTTP print in the (429, 503) branch removed.
    with scripted([Reply(503)]) as run:
        got = pm.company_filings("0000000001")
    check("a 503 is a failed read, printed with its status",
          got is None and "HTTP 503" in run.log.getvalue(),
          run.log.getvalue().strip()[:60])
    # Mutation: `return None` in company_filings -> `return []`.
    with scripted([pm.requests.ConnectionError()]):
        check("so is a network failure",
              pm.company_filings("0000000001") is None)
    empty = {"filings": {"recent": {"form": []}}}
    with scripted([Reply(200, empty)]):
        check("an answer listing nothing is an empty list",
              pm.company_filings("0000000001") == [])
    with scripted([Reply(429), Reply(429), Reply(200, empty)]) as run:
        _p, _i, read_ok = pm.collect_all({"MARA": ("0000000001", "M"),
                                          "CLSK": ("0000000002", "C")})
    # Mutation: `read_ok[label] = filings is not None` -> `= True`.
    check("each company is reported read or not read",
          read_ok == {"MARA EDGAR": False, "CLSK EDGAR": True}, str(read_ok))
    check("and the two have different log lines",
          "MARA: READ FAILED" in run.log.getvalue()
          and "CLSK: no filings returned" in run.log.getvalue())

    companies = {f"C{n}": (str(n), "N") for n in range(22)}
    with scripted([pm.requests.ReadTimeout()]) as run:
        _p, _i, read_ok = pm.collect_all(companies)
    waited = 20 * run.calls + sum(run.slept)
    # Mutation: `if down >= EDGAR_STOP:\n            read_ok` -> `if False:`.
    check("A HANGING EDGAR LEAVES TIME IN THE PASS TO SAY SO",
          waited < 200, f"{waited}s of a 780s pass")
    # Mutation: `read_ok[label] = False\n            continue` -> `continue`.
    check("and the companies not asked count as unread",
          len(read_ok) == 22 and not any(read_ok.values()))
    state = stored([])
    ops = []
    for _pass in range(3):
        _p, state = full_run(state, [], edgar=([], [], read_ok))
        ops.append(len(last.ops))
    # Mutation: `{**feed_ok, **edgar_ok}` -> `feed_ok`.
    check("AND THE OUTAGE REACHES OPS THROUGH main() ON THE SECOND PASS",
          ops == [0, 1, 0], str(ops))
    # Two unread, one answering, repeated: never three in a row.
    bad, good = pm.requests.ConnectionError(), Reply(
        200, {"filings": {"recent": {"form": []}}})
    with scripted([bad] * 4 + [good] + [bad] * 4 + [good]):
        _p, _i, read_ok = pm.collect_all(dict(list(companies.items())[:6]))
    # Mutation: `down = 0 if read_ok[label] else down + 1` -> `down += 1`.
    check("one answer keeps the sweep going",
          list(read_ok.values()) == [False, False, True] * 2, str(read_ok))

    state, all_dark = {}, {f"C{n} EDGAR": False for n in range(22)}
    check("one failed pass is a blip", notices(state, all_dark)[0] == [])
    sent, _ = notices(state, all_dark)
    # Mutation: `if any(feed_ok[k] for k in companies):` -> `if True:`.
    check("A TOTAL OUTAGE IS ONE NOTICE AND DOES NOT LIST EVERYONE",
          len(sent) == 1 and "any of the 22 companies" in sent[0]
          and "C1" not in sent[0], str(sent))
    check("said once", notices(state, all_dark)[0] == [])
    # EDGAR goes down halfway through a sweep.
    state = {}
    notices(state, {k: n < 11 for n, k in enumerate(all_dark)})
    told = [notices(state, all_dark)[0] for _pass in range(3)]
    # Mutation: `dark += companies` -> `pass`.
    check("AN OUTAGE THAT STARTED MID-SWEEP IS ALSO ONE NOTICE",
          [len(t) for t in told] == [1, 0, 0]
          and "any of the 22 companies" in told[0][0], str(told))
    state = {}
    notices(state, {"MARA EDGAR": False, "CLSK EDGAR": True})
    sent, _ = notices(state, {"MARA EDGAR": False, "CLSK EDGAR": True})
    check("a partial outage names the company",
          len(sent) == 1 and "now for MARA." in sent[0], str(sent))

    print("\nA PROXY THAT WAS NOT READ IS NOT A PROXY THAT PROPOSES NOTHING")
    item = {"ticker": "DGXX", "cik": "0000000001", "accession": "1-26-1",
            "primary": "a.htm"}
    # Mutation: `return None` under `if r.status_code != 200` -> `return False`.
    with scripted([Reply(503)]) as run:
        check("A 503 IS UNREAD, WITH ITS STATUS",
              pm.keep_proxy(dict(item)) is None
              and "HTTP 503" in run.log.getvalue())
    with scripted([pm.requests.ReadTimeout()]):
        check("so is a timeout", pm.keep_proxy(dict(item)) is None)
    with scripted([Reply(200, text="<html></html>")]):
        check("so is an empty document", pm.keep_proxy(dict(item)) is None)
    # An empty name used to build the URL of the filing's directory, whose
    # listing answers 200 and proposes nothing.
    # Mutation: `if p and not p.lower()` -> `if not p.lower()`.
    with scripted([Reply(200, text="Index of /Archives")]):
        check("so is a filing naming no document",
              pm.keep_proxy(dict(item, primary="")) is None)
    with scripted([Reply(200, text="<p>Elect two directors.</p>")]):
        check("a proxy read and proposing nothing is False",
              pm.keep_proxy(dict(item)) is False)
    with scripted([Reply(200, text="<p>To increase the number of authorized "
                                   "shares of common stock.</p>")]):
        check("a proxy proposing a rise is True",
              pm.keep_proxy(dict(item)) is True)

    def proxy_item(age):
        acc = "0000000001-26-000001"
        return {**item, "uid": pm.filing_uid(acc), "accession": acc,
                "form": "DEF 14A", "source": "Digi (DGXX)", "link": "u",
                "title": "Proxy statement", "published": now - age * day,
                "is_edgar": True, "read_from": "DGXX EDGAR"}

    uid = proxy_item(1)["uid"]
    # Mutation: `for i in failed + unread` -> `for i in failed`, or
    # `if failed or unread` -> `if failed`.
    _p, state = full_run(stored([]), [], edgar=([proxy_item(1)], [], {}), proxy=None)
    check("AN UNREAD PROXY IS LEFT OUT OF STATE FOR THE NEXT RUN",
          uid not in state["seen"] and "COULD NOT BE READ" in last.log
          and "proposes no" not in last.log)
    _p, after = full_run(state, [], edgar=([proxy_item(8)], [], {}), proxy=None)
    check("and the age limit ends the retries",
          uid in after["seen"] and "COULD NOT BE READ" not in last.log)
    _p, state = full_run(stored([]), [], edgar=([proxy_item(1)], [], {}), proxy=False)
    check("one that was read and proposes nothing is done with",
          uid in state["seen"] and "proposes no" in last.log)


def unsent_checks(now, hour, stored):
    print("\nONE POST TO DISCORD")
    item = {"title": "T", "link": "u", "source": "S"}

    def post(*replies):
        with scripted(replies) as run:
            result = pm.post(item, "https://discord.com/x")
        return result, run

    never = pm.webhook_post.NewConnectionError(None, "refused")
    gone = pm.requests.ConnectionError(types.SimpleNamespace(reason=never))
    result, run = post(Reply(503), Reply(204))
    # Mutation: `if r.status_code >= 500:` -> `if False:`.
    check("a 5xx is retried", (result, run.calls) == (pm.SENT, 2))
    result, run = post(gone, Reply(204))
    # Mutation: `continue` in the ConnectionError arm -> `return UNAVAILABLE`.
    check("a failed connection is retried", (result, run.calls) == (pm.SENT, 2))
    result, run = post(gone)
    # Mutation: POST_TRIES = 3 -> 30.
    check("the retries are few and take seconds",
          result == pm.UNAVAILABLE and run.calls == 3
          and sum(run.slept) <= 10, f"{run.calls} tries, slept {run.slept}")
    result, run = post(pm.requests.ReadTimeout(), Reply(204))
    # Mutation: `return UNCONFIRMED` in that arm -> `continue`.
    check("A READ TIMEOUT IS NOT RETRIED",
          (result, run.calls) == (pm.UNCONFIRMED, 1),
          "Discord may have posted it")
    # Mutation: `if not webhook_post.never_sent(e):` -> `if False:`.
    result, run = post(pm.requests.ConnectionError("Connection aborted."),
                       Reply(204))
    check("NOR IS A CONNECTION DROPPED AFTER THE POST WENT OUT",
          (result, run.calls) == (pm.UNCONFIRMED, 1))
    fresh = {"uid": "MARA:u1", "ticker": "MARA", "title": "Unsure", "link": "l",
             "source": "MARA", "published": now - hour, "read_from": "MARA"}
    # Mutation: `state["ops_pending"] = (...)` -> `pass`; `kept or` removed.
    _p, state = full_run(stored([]), [fresh], result=pm.UNCONFIRMED,
                         ops_up=False)
    posted, state = full_run(state, [fresh])
    named = [t for t in last.ops if "Unsure" in t]
    _p, state = full_run(state, [fresh])
    check("AN UNCONFIRMED ITEM IS NAMED WHEN OPS CAN HEAR IT, ONCE",
          posted == [] and len(named) == 1 and "ops_pending" not in state
          and not any("Unsure" in t for t in last.ops), str(last.ops))
    result, run = post(Reply(429, {"retry_after": 1}), Reply(204))
    check("a 429 still waits as told and retries",
          (result, run.calls, run.slept[0]) == (pm.SENT, 2, 1.5))
    result, run = post(Reply(429, {"retry_after": 1}))
    # Mutation: `limited = True` removed.
    check("and only once", (result, run.calls) == (pm.UNAVAILABLE, 2))
    result, run = post(Reply(404))
    check("a refusal is final", (result, run.calls) == (pm.REJECTED, 1))

    print("\nPOSTS THAT DO NOT GO OUT")
    established = stored([])

    def release(n, ticker="MARA"):
        return feed_item(ticker, f"r{n}", now - hour - n, f"release {n}")

    three = [release(n) for n in range(3)]
    _p, state = full_run(established, three, result=pm.REJECTED)
    # Mutation: the `sys.exit(EXIT_NOTHING_SENT)` line removed.
    check("NOTHING SENT AT ALL FAILS THE RUN, AFTER SAVING STATE",
          last.exit == pm.EXIT_NOTHING_SENT and "companies" in state
          and state["seen"] == [], f"exit {last.exit}")
    # Mutation: `if new and _ops_notice(` -> `if False and _ops_notice(`.
    check("and ops is told which items",
          len(last.ops) == 1 and "3 item(s) could not be posted" in last.ops[0]
          and "release 2" in last.ops[0], str(last.ops))
    # Mutation: `if i["uid"] not in before` dropped from `new`.
    _p, state = full_run(state, three, result=pm.REJECTED)
    check("the next pass retries them without a second notice",
          len(_p) == 3 and last.ops == [])
    _p, state = full_run(state, three)
    # Mutation: `state.pop("unsent_told", None)` -> `pass`.
    check("once they go out the record is cleared",
          last.exit is None and "unsent_told" not in state
          and len(state["seen"]) == 3)

    # Mutation: `if report_unsent(...)` saving again -> dropped, or
    # `return told != before` -> `return False`.
    _p, state = full_run(established, three, result=pm.UNAVAILABLE,
                         ops_up=False)
    check("a notice that did not arrive is not counted as told",
          "unsent_told" not in state and last.exit == pm.EXIT_NOTHING_SENT)

    # The source misses a pass while its item waits.
    _p, state = full_run(established, three[:1], result=pm.REJECTED)
    _p, state = full_run(state, [])
    _p, state = full_run(state, three[:1], result=pm.REJECTED)
    # Mutation: `for u in before if u not in done` -> `for u in before if u in
    # {i["uid"] for i in failed}`.
    check("A SOURCE MISSING A PASS DOES NOT REPEAT THE NOTICE",
          last.ops == [], str(last.ops))

    # The insider channel, whose results are added to the press ones.
    form4 = {"uid": "f4", "accession": "a4", "form": "4", "ticker": "MARA",
             "title": "Form 4", "source": "S", "link": "u",
             "published": now - hour, "is_edgar": True}
    known = stored([], insider_forms={f: "2026-07-01"
                                      for f in pm.INSIDER_ALLOWED_FORMS})
    insider = ([], [form4], {})
    _p, state = full_run(known, [], edgar=insider, result=pm.UNAVAILABLE)
    # Mutation: `failed += failed_i` -> `pass`.
    check("A FAILED INSIDER POST IS RETRIED",
          "f4" not in state["seen"]
          and full_run(state, [], edgar=insider)[0] == ["Form 4"])
    # Mutation: `sent += sent_i` -> `pass`.
    full_run(known, three[:1], edgar=insider, result=lambda i: (
        pm.SENT if i["title"] == "Form 4" else pm.REJECTED))
    check("an insider post alone counts as something sent", last.exit is None,
          f"exit {last.exit}")
    _p, state = full_run(known, [], edgar=insider, result=pm.UNCONFIRMED)
    # Mutation: `unconfirmed += unconfirmed_i` -> `pass`.
    check("an unconfirmed insider post is not retried, and ops is asked",
          "f4" in state["seen"] and len(last.ops) == 1
          and "Form 4" in last.ops[0], str(last.ops))
    # Mutation: the final line's wording -> "State is saved; retried".
    check("AND THE LOG DOES NOT PROMISE A RETRY OF IT",
          last.exit == pm.EXIT_NOTHING_SENT
          and "CONFIRMED NO POST" in last.log
          and "will retry" not in last.log)

    # Mutation: `if not sent and (...)` -> `if failed`.
    _p, state = full_run(established, three, result=lambda i: (
        pm.REJECTED if i["title"] == "release 1" else pm.SENT))
    check("one refused item does not fail a run that posted others",
          last.exit is None and len(last.ops) == 1
          and state.get("unsent_told") == ["MARA:r1"]
          and sorted(state["seen"]) == ["MARA:r0", "MARA:r2"], str(state["seen"]))

    # Mutation: `elif result == UNCONFIRMED` -> `elif False`.
    _p, state = full_run(established, three, result=lambda i: (
        pm.UNCONFIRMED if i["title"] == "release 1" else pm.SENT))
    check("A POST THAT MAY HAVE GONE OUT IS NOT SENT AGAIN NEXT RUN EITHER",
          "MARA:r1" in state["seen"])
    check("and ops is asked to look for it",
          len(last.ops) == 1 and "may not have been posted" in last.ops[0]
          and "release 1" in last.ops[0], str(last.ops))

    ten = [release(n) for n in range(10)]
    # Mutation: `if down >= OUTAGE_STOP` -> `if False`.
    posts, state = full_run(established, ten, result=pm.UNCONFIRMED)
    check("A HANGING DISCORD STOPS THE BATCH AND THE REST GO BACK",
          len(posts) == 3 and len(state["seen"]) == 3,
          f"{len(posts)} tried, {len(state['seen'])} recorded")
    # Mutation: `if result in (UNAVAILABLE, UNCONFIRMED) else 0` ->
    # `if result != SENT else 0`.
    posts, _s = full_run(established, ten, result=pm.REJECTED)
    check("refused items do not block the ones behind them",
          len(posts) == 10)
    _p, _s = full_run(established, [])
    check("a run with nothing to post is a success", last.exit is None)


def workflow_checks():
    """The two shell parts of monitor.yml that depend on this module.

    Run for real under bash with git, sleep, timeout and python replaced by
    functions, because reading the YAML would only show what it says.
    """
    print("\nMONITOR.YML")
    text = pathlib.Path(__file__).with_name(".github").joinpath(
        "workflows", "monitor.yml").read_text(encoding="utf-8")

    def bash(script, *args):
        # From stdin and not a file: a Windows path means nothing to bash.
        done = subprocess.run(["bash", "-s", "--", *args],
                              input=script.encode("utf-8"),
                              capture_output=True, timeout=60)
        return done.returncode, (done.stdout + done.stderr).decode(
            "utf-8", "replace")

    persist = re.search(r"^ {10}persist_state\(\) \{\n.*?^ {10}\}\n", text,
                        re.S | re.M).group(0)
    # Fetch fails $1 times. The temp directory is this shell's own.
    stubs = """
        RUNNER_TEMP=$(mktemp -d); trap 'rm -rf "$RUNNER_TEMP"' EXIT
        cd "$RUNNER_TEMP"; mkdir w; cd w; echo x > state.json
        GITHUB_REF_NAME=main; fetches=0; bad=$1
        sleep() { :; }
        timeout() { shift; "$@"; }
        git() {
          case "$1" in
            status) echo " M state.json" ;;
            fetch) fetches=$((fetches + 1)); (( fetches > bad )) ;;
            push) echo "PUSHED after $fetches fetches" ;;
          esac
        }
    """
    # Mutation in monitor.yml: `continue` after "Fetch failed" -> `return 1`.
    code, out = bash(stubs + persist + "\npersist_state\n", "2")
    check("A FAILED FETCH IS RETRIED, NOT FATAL",
          code == 0 and "PUSHED after 3 fetches" in out, out.strip()[-60:])
    code, out = bash(stubs + persist + "\npersist_state\n", "99")
    check("and a fetch that never works still ends in failure",
          code == 1 and "Could not persist" in out)

    loop = text[text.index("          BUDGET_MIN=165"):]
    stubs = """
        set -e
        POLL=false; rc_wanted=$1
        refresh_state() { :; }
        persist_state() { echo PERSISTED; }
        timeout() { return $rc_wanted; }
    """
    # Mutation in monitor.yml: `rc != 0 && rc != 3` -> `rc != 0`.
    code, out = bash(stubs + loop, str(pm.EXIT_NOTHING_SENT))
    check("NOTHING SENT: STATE IS PERSISTED AND THE RUN IS RED",
          code == 1 and "PERSISTED" in out, f"exit {code}")
    # Mutation in monitor.yml: the message -> "the items are retried".
    check("and it does not promise that every item is retried",
          "no post confirmed" in out and "items are retried" not in out)
    code, out = bash(stubs + loop, "1")
    check("a crash still persists nothing",
          code == 1 and "PERSISTED" not in out)
    code, out = bash(stubs + loop, "0")
    check("a good pass persists and is green",
          code == 0 and "PERSISTED" in out)


def main():
    print("FORM MATCHING")
    check("a prefix matches its amendment",
          pm.form_matches("8-K/A", ["8-K"]))
    check("a prefix does not match an unrelated form",
          not pm.form_matches("DEF 14A", ["8-K"]))
    # THE 117-FILING INCIDENT, as a property of the module rather than of
    # Python. An earlier draft asserted not "SCHEDULE 13D".startswith(
    # "SC 13D"), which is true of the language and could not fail whatever
    # press_monitor did. This calls the real function, so it fails if anyone
    # makes form_matches fuzzy or substring-based to "fix" renames.
    check("PREFIX MATCHING DOES NOT BRIDGE A RENAME",
          not pm.form_matches("SCHEDULE 13D", ["SC 13D"]),
          "the rename the prefix could not follow, asked of the module")

    check("form_core strips the amendment suffix and spacing",
          pm.form_core("SC 13D/A") == "SC13D", pm.form_core("SC 13D/A"))
    check("form_core is case-insensitive",
          pm.form_core("sc 13d") == "SC13D")

    print("\nDRIFT DETECTION")
    # Both spellings are tracked today, so nothing should be flagged.
    check("a tracked form is not flagged as drift",
          pm.drift_candidates({"SCHEDULE 13D"}) == [])
    check("an unrelated form is not flagged",
          pm.drift_candidates({"DEF 14A"}) == [])
    # "10-K405" starts with "10-K", a tracked prefix in FORM_TYPES, so
    # form_matches short-circuits it at press_monitor.py:626 before
    # DRIFT_IGNORE is ever consulted. "10KSB" has no dash, so it matches no
    # FORM_TYPES prefix and only DRIFT_IGNORE keeps it quiet.
    check("an obsolete form in DRIFT_IGNORE is not flagged",
          pm.drift_candidates({"10KSB"}) == [],
          "a warning that always fires is one nobody reads")

    # The incident itself: with the new spelling untracked, the old one must
    # still recognise it, WITHOUT anyone having told it the new name.
    original = pm.FORM_TYPES[:]
    try:
        pm.FORM_TYPES = [f for f in original if f != "SCHEDULE 13D"]
        check("an untracked rename IS flagged against its old spelling",
              pm.drift_candidates({"SCHEDULE 13D"}) == [("SCHEDULE 13D", "SC 13D")],
              "this is the guard that would have caught the 2024 rename")
    finally:
        pm.FORM_TYPES = original
    check("FORM_TYPES is restored after the drift check",
          pm.FORM_TYPES == original)

    # A known limit, pinned so it is a decision rather than a surprise. The
    # docstring says a match fires when one core contains the other "or vice
    # versa", but the code tests only `stem in core`. Measured: with only the
    # NEW spelling tracked, a seen OLD spelling is NOT flagged.
    original = pm.FORM_TYPES[:]
    try:
        pm.FORM_TYPES = [f for f in original if f != "SC 13D"]
        check("the detector is ASYMMETRIC, and this pins which way",
              pm.drift_candidates({"SC 13D"}) == [],
              "docstring says 'or vice versa'; the code checks one direction")
    finally:
        pm.FORM_TYPES = original

    print("\nPER-HOST HEADERS")
    # HOST_HEADERS HAS BEEN EMPTY SINCE 2026-09-09, so no real key can
    # exercise the lookup and a synthetic one is used instead. This is the
    # only thing keeping headers_for's case-folding and path-independence
    # honest: an empty dict matches nothing, and a mechanism that matches
    # nothing looks exactly like one whose matches never occur.
    probe_host = "override.example"
    sentinel = {"User-Agent": "sentinel"}
    pm.HOST_HEADERS[probe_host] = sentinel
    try:
        check("a host in HOST_HEADERS gets its override",
              pm.headers_for("https://override.example/rss") is sentinel)
        check("the netloc lookup is case-insensitive",
              pm.headers_for("https://OVERRIDE.Example/x") is sentinel,
              "a casing miss silently reverts the host to the shared default")
        check("a path does not affect the lookup",
              pm.headers_for("https://override.example/") is sentinel)
    finally:
        del pm.HOST_HEADERS[probe_host]
    check("any other host gets IR_HEADERS",
          pm.headers_for("https://ir.mara.com/feed") is pm.IR_HEADERS)
    check("HOST_HEADERS IS EMPTY, so every host shares one header set",
          pm.HOST_HEADERS == {},
          "GlobeNewswire's override went when the default became its own UA")

    # THE DEFAULT MUST NOT GO BACK TO A BROWSER STRING. It was Chrome/126
    # until 2026-09-09, by which time it had aged into a signature that eight
    # of nineteen hosts stalled on, with no commit to blame. A pinned browser
    # version is a claim with an expiry date and no alarm on it, so this fails
    # if a future block is "fixed" by pinning a newer one.
    check("THE DEFAULT USER-AGENT IS NOT A BROWSER STRING",
          "Mozilla/" not in pm.IR_AGENT and "Chrome/" not in pm.IR_AGENT,
          "a pinned browser version decays; an identifying one does not")
    check("the default User-Agent identifies the tool and a contact",
          "InfraMonitor" in pm.IR_AGENT and "github.com" in pm.IR_AGENT)

    print("\nSTALENESS")
    import io as _io, time as _time, contextlib as _ctx

    def staleness_log(times, **kw):
        """check_staleness RETURNS None ON EVERY PATH; it logs and returns.

        So asserting on its return value cannot discriminate: `is None` is
        true whether the horizon fired, the history was too short, or the
        collapse was deleted. An earlier draft of this suite did exactly
        that, and a mutation removing the same-day collapse passed it. The
        log is the only observable, so the log is what these check.
        """
        buf = _io.StringIO()
        with _ctx.redirect_stdout(buf):
            pm.check_staleness("T", times, **kw)
        return buf.getvalue()

    now = _time.time()
    day = 86400

    # Three releases in one morning are ONE publication event. Measured on
    # real data: HUT's median gap reads 5.5d uncollapsed and 18d collapsed,
    # so this is what makes the horizon mean anything.
    check("same-day items collapse to ONE publication day",
          "1 publication day(s)" in staleness_log(
              [now - 1, now - 2, now - 3, now - 4, now - 5]),
          "uncollapsed these five would read as five days of history")
    check("genuinely distinct days are counted as distinct",
          "2 publication day(s)" in staleness_log([now - day, now - 2 * day]))

    # Below STALE_MIN_DAYS it reports a COUNT rather than warning. Too little
    # history and a dead source are different measurements.
    check("too little history says so rather than warning",
          "insufficient history" in staleness_log([now - day, now - 2 * day]))

    check("a fresh source logs NOTHING",
          staleness_log([now - i * day for i in range(10)]) == "",
          "silence is the healthy signal; a warning here would be noise")

    # Ten daily items whose newest is a year old: median gap 1d, so the
    # horizon is the 60d floor rather than 6x1d, and age is ~365d.
    dead = staleness_log([now - 365 * day - i * day for i in range(10)])
    check("a source dead a year is called STALE", "STALE" in dead, dead[:60])
    check("the log names the term that actually set the horizon",
          "60d floor" in dead,
          "a warning that cannot explain its threshold invites dismissal")

    check("no timestamps at all logs nothing", staleness_log([]) == "")
    check("all-zero timestamps are treated as no timestamps",
          staleness_log([0, 0]) == "")

    print("\nCROSS-HOST SUPPRESSION")
    base = _time.time()

    def item(title, when):
        return {"title": title, "published": when, "uid": title}

    Q1_2021 = "Galaxy Digital Announces First Quarter 2021 Financial Results"
    Q1_2022 = "Galaxy Digital Announces First Quarter 2022 Financial Results"

    # An exact repeat inside the window is a genuine duplicate.
    kept = pm.suppress_cross_host([item(Q1_2022, base)],
                                  [item(Q1_2022, base - 3600)], "T")
    check("an exact title inside the window is suppressed", kept == [])

    # THE ONE THAT MATTERS. These two scored 0.984 similarity across 23,771
    # measured pairs. Any threshold below 1.000 suppresses one as a duplicate
    # of the other, silently, once a quarter, on the highest-value item the
    # channel carries.
    kept = pm.suppress_cross_host([item(Q1_2022, base)],
                                  [item(Q1_2021, base - 3600)], "T")
    check("A 0.984-SIMILAR TITLE IS NOT SUPPRESSED", len(kept) == 1,
          "no similarity threshold may creep in here")

    # The window is what makes exact matching safe by construction.
    old = base - (pm.CROSS_HOST_DAYS + 1) * 86400
    kept = pm.suppress_cross_host([item(Q1_2022, base)],
                                  [item(Q1_2022, old)], "T")
    check("an exact title outside the window is not suppressed", len(kept) == 1)

    # A failed scrape must not read as a successful match against nothing.
    # Comparing against an empty list would ALSO return every feed item
    # unsuppressed even with the early-return removed, since nothing in an
    # empty index can match, so the return value alone cannot tell "skipped
    # the comparison" apart from "ran the comparison and it found nothing".
    # The SKIPPED log line at press_monitor.py:1551 is the only observable
    # that distinguishes them, so that is what this checks, using the same
    # stdout-capture technique as staleness_log above.
    feed = [item(Q1_2022, base), item(Q1_2021, base)]
    buf = _io.StringIO()
    with _ctx.redirect_stdout(buf):
        empty_result = pm.suppress_cross_host(feed, [], "T")
    check("an empty newsroom suppresses nothing at all",
          empty_result == feed,
          "the bias is to post twice, never to suppress")
    check("an empty newsroom SKIPS the comparison, logged as such",
          "SKIPPED" in buf.getvalue(),
          "disabling the early return still returns every item unsuppressed; "
          "only the log line proves the comparison itself was skipped")

    # A missing timestamp on either side cannot satisfy the window.
    kept = pm.suppress_cross_host([item(Q1_2022, 0)],
                                  [item(Q1_2022, base)], "T")
    check("a feed item with no timestamp is not suppressed", len(kept) == 1)
    kept = pm.suppress_cross_host([item(Q1_2022, base)],
                                  [item(Q1_2022, 0)], "T")
    check("a newsroom item with no timestamp suppresses nothing", len(kept) == 1)

    print("\nTITLE NORMALISATION")
    check("punctuation and case do not change a normalised title",
          pm.norm_title("Q1 2026 Results!") == pm.norm_title("q1 2026 results"))
    check("an HTML entity is stripped",
          "amp" not in pm.norm_title("Smith &amp; Co Results"))
    check("two different titles do not normalise equal",
          pm.norm_title(Q1_2021) != pm.norm_title(Q1_2022),
          "this is what stops the year being normalised away")

    print("\nALWAYS-POST ITEMS")
    check("a matching code posts whatever its position",
          pm.always_post_items({"form": "8-K", "items": "9.01,4.02"}))
    check("a matching code posts when listed first",
          pm.always_post_items({"form": "8-K", "items": "4.02,9.01"}))
    check("an unrelated item set does not post",
          not pm.always_post_items({"form": "8-K", "items": "7.01"}))
    check("a non-8-K form is never considered",
          not pm.always_post_items({"form": "10-Q", "items": "4.02"}))
    check("a missing items field is safe",
          not pm.always_post_items({"form": "8-K"}))
    check("unregistered equity sales post",
          pm.always_post_items({"form": "8-K", "items": "3.02,9.01"}),
          "3.02 added 2026-09-09; dilution arriving without an announcement")
    check("a material agreement posts",
          pm.always_post_items({"form": "8-K", "items": "1.01,9.01"}),
          "1.01 added 2026-09-09; the Sphere 3D filing that prompted it")

    print("\nUNANNOUNCED IS A NARROWER CLAIM THAN ALWAYS-POST")
    # The regression this exists to stop. Adding an ORDINARY business item to
    # ALWAYS_POST_ITEMS is safe for posting and unsafe for the amber colour:
    # 138 of 275 real 3.02 filings on this roster also carry 2.02, 7.01 or
    # 8.01, and amber asserts the company kept quiet about something it
    # announced. Setting item["unannounced"] = True unconditionally, which is
    # what the code did until 2026-09-09, turns this check red.
    check("AN ANNOUNCED ALWAYS-POST FILING IS NOT CALLED UNANNOUNCED",
          pm.always_post_items({"form": "8-K", "items": "3.02,7.01,9.01"})
          and not pm.posts_unannounced({"form": "8-K", "items": "3.02,7.01,9.01"}),
          "posts, but blue: 7.01 means there was a release")
    check("a silent always-post filing is still called unannounced",
          pm.posts_unannounced({"form": "8-K", "items": "3.02,9.01"}))
    check("a restatement with no release is unannounced",
          pm.posts_unannounced({"form": "8-K", "items": "4.02"}),
          "the original case the amber colour was built for")
    check("a filing with no always-post item is not unannounced",
          not pm.posts_unannounced({"form": "8-K", "items": "7.01,9.01"}))

    print("\nPRESS RELEASE DETECTION")
    check("a press-release item code passes",
          pm.carries_press_release("8-K", "2.02,9.01"))
    check("an unrelated item code does not",
          not pm.carries_press_release("8-K", "5.02"))
    # Non-empty items, so only the 6-K exemption at press_monitor.py:657 can
    # produce True; an empty-items fixture would hit the fail-open branch at
    # :659 instead and pass whether or not the exemption exists.
    check("a 6-K is never filtered, having no item numbers",
          pm.carries_press_release("6-K", "5.02"))
    # 1,986 of 1,986 real 8-Ks carry item codes, so this branch has never
    # once executed in production. A fixture can exercise what real data
    # never has, which is the cheapest insurance against someone deleting
    # it as dead code.
    check("AN 8-K WITH NO ITEM CODES FAILS OPEN",
          pm.carries_press_release("8-K", ""),
          "a branch real data has never reached; do not simplify it away")

    print("\nFORM LABELS AND TITLES")
    # "NT " and "NT 10-K" are the one prefix pair among the keys.
    # Mutation: `key=len, reverse=True` -> `key=len`.
    check("a late-notice form gets its specific label",
          "annual report" in pm.form_label("NT 10-K"), pm.form_label("NT 10-K"))
    # Mutation: delete the `"NT ": ` entry.
    check("a foreign filer's late notice says it is one",
          "LATE FILING NOTICE" in pm.form_label("NT 20-F"))
    # Mutations: delete each entry in turn.
    check("both spellings of 13D carry the same label",
          pm.form_label("SCHEDULE 13D") == pm.form_label("SC 13D") != "")
    check("both spellings of 13G carry the passive label",
          pm.form_label("SCHEDULE 13G/A") == pm.form_label("SC 13G/A")
          == "Passive stake disclosure (amended)")
    # Mutation: `label.replace(' (>5%)', '')` -> `label`.
    check("ONLY AN ORIGINAL 13D/G SAYS OVER 5%",
          [">5%" in pm.form_label(f) for f in (
              "SCHEDULE 13D", "SCHEDULE 13G", "SCHEDULE 13D/A", "SC 13G/A")]
          == [True, True, False, False], "most 13G/As report less")
    check("S-1 is labelled", pm.form_label("S-1/A") != "")
    check("S-3 is labelled", "Shelf" in pm.form_label("S-3ASR"))
    # So a form added to FORM_TYPES cannot arrive unlabelled.
    # Mutation: delete any one FORM_LABELS entry above.
    check("every tracked form has a label",
          [f for f in pm.FORM_TYPES if not pm.form_label(f)] == [],
          str([f for f in pm.FORM_TYPES if not pm.form_label(f)]))
    check("an amendment is labelled as one",
          pm.form_label("10-Q/A").endswith("(amended)"))
    # Was DEF 14A until proxies became tracked. A check that names an
    # "unknown" form has to be updated when that form stops being unknown,
    # which is the check doing its job rather than a nuisance.
    check("an unknown form has no label", pm.form_label("SC 13E3") == "")

    check("8-K item labels beat the SEC document label",
          pm.filing_title("8-K", "2.02", "8-K") == pm.ITEM_LABELS["2.02"])
    check("a generic item yields to a meaningful one",
          pm.filing_title("8-K", "9.01,2.02", "8-K") == pm.ITEM_LABELS["2.02"],
          "9.01 is in GENERIC_ITEMS and says nothing on its own")
    check("a generic item alone is still used rather than nothing",
          pm.filing_title("8-K", "9.01", "8-K") == pm.ITEM_LABELS["9.01"])
    check("a repeated label appears once",
          pm.filing_title("8-K", "2.02,2.02", "8-K").count(
              pm.ITEM_LABELS["2.02"]) == 1)
    check("an amended 8-K title says so",
          pm.filing_title("8-K/A", "2.02", "8-K").endswith("(amended)"))
    check("with no items it falls back to the form label",
          pm.filing_title("10-Q", "", "") == pm.form_label("10-Q"))
    # BOTH form_label and description present, or the fallback order is
    # untestable: the two existing checks around this one each leave one term
    # empty, so swapping press_monitor.py:698 to "description or form_label(...)"
    # would survive either alone. form_label("10-Q") is "Quarterly report",
    # which differs from the description "10-Q" here, so only the real order
    # (form_label first) satisfies this.
    check("the form label wins over the description when both are present",
          pm.filing_title("10-Q", "", "10-Q") == pm.form_label("10-Q"))
    check("with no label it falls back to the description",
          pm.filing_title("SC 13E3", "", "Going private") == "Going private")
    check("with nothing at all it names the form",
          pm.filing_title("SC 13E3", "", "") == "SC 13E3 filing")

    print("\nFILING TIMESTAMPS")
    # filingDate is a DATE ONLY. Reading it alone puts publication at 00:00
    # UTC and discards a mean of 17.7 hours across 122 measured filings,
    # 10.5% of the MAX_AGE_DAYS window, because 48% of filings land between
    # 20:00 and 23:00 UTC.
    noon = pm.filed_time("2026-08-12", "2026-08-12T12:00:00Z")
    midnight = pm.filed_time("2026-08-12")
    check("acceptanceDateTime is preferred over the date", noon > midnight)
    check("the acceptance stamp is read as UTC, not Eastern",
          noon - midnight == 12 * 3600,
          "the field ends in Z and IS UTC; CLAUDE.md records the two "
          "confirmations that wrongly said otherwise")
    check("a malformed acceptance stamp falls back to the date",
          pm.filed_time("2026-08-12", "not-a-timestamp") == midnight)
    check("a malformed date returns 0 rather than raising",
          pm.filed_time("not-a-date") == 0)

    print("\nIDENTIFIERS AND FEED HELPERS")
    check("filing_uid keeps the Atom-era format",
          pm.filing_uid("0001193125-26-000123")
          == "urn:tag:sec.gov,2008:accession-number=0001193125-26-000123",
          "changing this makes every historical filing look new")
    url = pm.filing_url("1507605", "0001193125-26-000123")
    check("filing_url carries the accession dashed and undashed",
          "000119312526000123" in url and "0001193125-26-000123" in url, url)

    check("no keywords configured passes everything",
          pm.passes_keywords({"title": "anything at all"})
          if not pm.KEYWORDS else True,
          "KEYWORDS is empty in this repo, so this is the live path")

    # KEYWORDS is empty in production, so the match/no-match arms below are
    # otherwise unreachable and `return True` in their place would still pass
    # the whole suite. Monkeypatched, in the idiom already used above for
    # FORM_TYPES, so the two real arms of the spec get exercised at all.
    original_keywords = pm.KEYWORDS
    try:
        pm.KEYWORDS = ["dividend"]
        check("a matching keyword passes, case-insensitively",
              pm.passes_keywords({"title": "Special DIVIDEND Announced"}))
        check("an unrelated title does not pass",
              not pm.passes_keywords({"title": "Quarterly Results"}))
    finally:
        pm.KEYWORDS = original_keywords

    # BOTH keys present, or the check cannot test preference at all. A
    # fixture carrying only one key returns the same epoch whatever order
    # the function reads them in, so reversing the preference would not
    # fail it. The two dates differ by a day so the answer is unambiguous.
    check("entry_time PREFERS published_parsed over updated_parsed",
          pm.entry_time({"published_parsed": (2026, 8, 12, 0, 0, 0, 0, 0, 0),
                         "updated_parsed": (2026, 8, 11, 0, 0, 0, 0, 0, 0)})
          == 1786492800,
          "reversing the preference returns the 11th, one day earlier")
    check("entry_time falls through when published_parsed is absent",
          pm.entry_time({"updated_parsed": (2026, 8, 12, 0, 0, 0, 0, 0, 0)})
          == 1786492800)
    check("entry_time returns 0 when nothing is usable",
          pm.entry_time({}) == 0,
          "that 0 becomes a released of None, which the body-date rule refuses")

    # TWO tags, or "first" is untestable for the same reason. A single-tag
    # fixture proves only that a term is read and stripped.
    check("entry_form takes the FIRST tag's term, and strips it",
          pm.entry_form({"tags": [{"term": " 8-K "}, {"term": "4"}]}) == "8-K",
          "taking the last would return 4")
    check("entry_form skips a tag whose term is empty",
          pm.entry_form({"tags": [{"term": ""}, {"term": "4"}]}) == "4",
          "the `if term:` guard, which a single-tag fixture cannot reach")
    check("entry_form uses the fallback when there are no tags",
          pm.entry_form({}, "6-K") == "6-K")

    print("\nBASELINE SUPPRESSION FOR A NEW COMPANY")
    # Adding a ticker must produce NO backdated posts AT ALL. Not "none older
    # than MAX_AGE_DAYS", none. An item six days old is unseen and inside the
    # window, and on 2026-08-05 exactly that posted a handful of backdated
    # items. The record lives in state["baselined"], NOT in "seen": seen is
    # capped at 1000 and actively evicting, and a uid carries no company, so
    # "has this company any ids in seen" cannot be asked of the file at all.
    old_item = {"uid": "o", "ticker": "NEW", "published": 1,
                "title": "Old", "form": "8-K"}
    new_item = {"uid": "r", "ticker": "NEW", "published": 2,
                "title": "Recent", "form": "8-K"}
    est_item = {"uid": "e", "ticker": "MARA", "published": 3,
                "title": "Established", "form": "8-K"}
    every = [old_item, new_item, est_item]

    # `watchlist.ciks()`: {ticker: (cik, name)}. The roster is passed whole
    # because the RECORD IS KEYED BY CIK — see the rename check below.
    ROSTER = {"NEW": ("0009999", "New Co"), "MARA": ("0001507605", "Mara")}

    # An ABSENT key is the backfill run: every roster company has been posting
    # for weeks, so all are recorded and nothing is suppressed.
    state = {}
    new_co, sup = pm.baseline_companies(state, ROSTER, every,
                                        today="2026-08-13")
    check("an absent companies key suppresses nothing",
          (new_co, sup) == ([], []),
          "first run under the rule; everyone is established by definition")
    check("the backfill records the whole roster BY CIK",
          set(state["companies"]) == {"0009999", "0001507605"},
          "so a later run can tell a genuinely new company from these")

    # A company missing from a PRESENT dict is the new one.
    state = {"companies": {"0001507605": "2026-08-01"}}
    new_co, sup = pm.baseline_companies(state, ROSTER, every,
                                        today="2026-08-13")
    check("a company absent from a present dict is new", new_co == ["NEW"])
    check("EVERY item from a new company is suppressed, whatever its age",
          {i["uid"] for i in sup} == {"o", "r"},
          "not only the aged ones; a six-day-old item posted on 2026-08-05")
    check("an established company's item is untouched",
          "e" not in {i["uid"] for i in sup})
    check("the new company is recorded, so it is new only once",
          state["companies"]["0009999"] == "2026-08-13")

    state = {"companies": {"0001507605": "2026-08-01", "0009999": "2026-08-10"}}
    check("a roster with no new companies suppresses nothing",
          pm.baseline_companies(state, ROSTER, every,
                                today="2026-08-13") == ([], []))

    # THE REASON THE KEY MOVED. Items are marked seen by the caller BEFORE
    # this runs, so anything suppressed here can never come back. Under a
    # ticker key a rename read as a brand-new company and lost a run of its
    # real filings permanently; six of nineteen have renamed in eighteen
    # months.
    state = {"companies": {"0001507605": "2026-08-01"}}
    renamed = {"MARAX": ("0001507605", "Mara Holdings")}
    check("a RENAMED company is not new, so its filings still post",
          pm.baseline_companies(state, renamed, every,
                                today="2026-08-13") == ([], []))

    # The pre-migration record. Left behind it would sit in state.json for
    # ever, and a reader would have two dicts claiming to answer the same
    # question. Dropped in code because a state file is an output.
    state = {"baselined": {"MARA": "2026-08-01"}}
    pm.baseline_companies(state, ROSTER, every, today="2026-08-13")
    check("the superseded ticker-keyed record is dropped",
          "baselined" not in state,
          "and its absence makes this the backfill, which suppresses nothing")

    print("\nWHAT COUNTS AS NEW, AND AS RECENT")
    # These three were nested inside main() until 2026-08-13 and so could not
    # be reached by any test, though all three decide what posts.

    legacy = ("https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany"
              "&CIK=0001507605&type=8-K&accession-number=0001507605-26-000042")
    check("an accession is read out of a legacy uid",
          pm.seen_accessions([legacy]) == {"0001507605-26-000042"},
          "the half of the rename guard that reads OLD state")
    # A uid with no accession segment must contribute NOTHING. Without the
    # filter, rsplit returns the whole uid and a bare feed id lands in the
    # set of accessions, where it can never match but is not obviously wrong.
    check("a uid carrying no accession contributes nothing",
          pm.seen_accessions([legacy, "https://ir.example.com/2026/q2"])
          == {"0001507605-26-000042"},
          "an IR feed id is not an accession")
    # An empty-input check was written here and removed: seen_accessions([])
    # is empty under every mutation of the function, so it could not fail.

    seen = {"uid-a"}
    accs = {"0001507605-26-000042"}
    check("an item whose uid was seen is not unseen",
          not pm.is_unseen({"uid": "uid-a"}, seen, accs))
    # THE POINT OF THE SECOND IDENTIFIER. A new uid for a filing already
    # posted is what a change of uid format looks like, and matching on the
    # accession is what stops that reposting the entire history at once.
    check("A NEW UID FOR AN ALREADY-SEEN ACCESSION IS NOT UNSEEN",
          not pm.is_unseen(
              {"uid": "reshaped-uid", "accession": "0001507605-26-000042"},
              seen, accs),
          "the flood this guard exists to prevent")
    check("an item new by both identifiers is unseen",
          pm.is_unseen({"uid": "uid-b", "accession": "0001507605-26-000099"},
                       seen, accs))
    check("an item with an empty uid is never unseen",
          not pm.is_unseen({"uid": "", "accession": "0001507605-26-000099"},
                           seen, accs),
          "it could not be recorded, so it would post every run forever")
    check("an item with no accession key at all is unseen",
          pm.is_unseen({"uid": "uid-c"}, seen, accs),
          "IR feed items have no accession and must not be filtered by one")

    now = 1_700_000_000.0
    day = 86400
    check("an item published now is within the window",
          pm.within_age({"published": now}, now))
    check("an item older than MAX_AGE_DAYS is not",
          not pm.within_age({"published": now - (pm.MAX_AGE_DAYS + 1) * day},
                            now))
    check("an item exactly on the boundary is within",
          pm.within_age({"published": now - pm.MAX_AGE_DAYS * day}, now),
          "the floor is inclusive")
    # Documented rather than endorsed: an unparseable feed timestamp becomes
    # 0 in entry_time, which reads here as 1970 and silently drops a real
    # item. Changing that is a separate decision; this pins what it does now.
    check("an item with NO timestamp is dropped, not kept",
          not pm.within_age({"title": "no published key"}, now),
          "0 reads as 1970, against this component's post-twice bias")

    print("\nUNDATED ITEMS")
    # Measured 2026-08-13: 0 of 223 items across all twenty IR sources. So
    # these checks guard a path that live data does not currently reach, which
    # is exactly why fixtures are the only way to hold it.
    dated = {"ticker": "MARA", "published": now}
    no_key = {"ticker": "DGXX"}
    zero = {"ticker": "DGXX", "published": 0}
    check("an item with a timestamp is not counted",
          pm.undated_items([dated]) == {})
    # Both shapes reach the same place: entry_time RETURNS 0 rather than
    # omitting the key, while a scraper may never set one.
    check("a MISSING published key counts",
          pm.undated_items([no_key]) == {"DGXX": 1})
    check("a published of literally 0 counts",
          pm.undated_items([zero]) == {"DGXX": 1},
          "entry_time returns 0; the key is present and falsy")
    check("counts aggregate per ticker",
          pm.undated_items([zero, no_key, dated, {"ticker": "HUT"}])
          == {"DGXX": 2, "HUT": 1},
          "every item from one source is that source's format having changed")
    check("an undated item with no ticker is still counted",
          pm.undated_items([{"published": 0}]) == {"?": 1},
          "an unattributable loss is still a loss")

    check("no undated items yields no notice",
          pm.undated_notice({}) == "",
          "silence is the healthy signal")
    # The line itself is never echoed into a detail: it carries the same
    # warning emoji as the other ops notices, and printing that to a cp1252
    # console raises, which would take the whole suite down rather than fail
    # one check.
    line = pm.undated_notice({"DGXX": 2, "HUT": 1})
    check("the notice carries the TOTAL", "3 item(s)" in line,
          "2 + 1, summed rather than restated")
    check("the notice names every source and its count",
          "DGXX 2" in line and "HUT 1" in line,
          "the shape of the loss is the diagnosis, not the total")
    check("the notice says the items cannot return",
          "cannot return" in line,
          "they are marked seen before the age floor drops them")

    print("\nFORM 144: A PROPOSED SALE")
    # Measured 2026-08-13 (probe_form_144.py): 338 filings across the roster,
    # median 2 days ahead of the Form 4 that follows, and one filer who files
    # 144s and NO Form 4 under any CIK, so the channel cannot see him at all
    # without this.
    check("144 is carried on the insider channel",
          "144" in pm.INSIDER_ALLOWED_FORMS and "144/A" in pm.INSIDER_ALLOWED_FORMS)
    check("144 has a label of its own",
          pm.form_label("144") == "Proposed insider sale")
    # An earlier check here asserted that INSIDER_ALLOWED_FORMS contains no
    # "14A" or "1445". It was removed: it inspected the constant rather than
    # any behaviour, so no change to the module could break it. What the set
    # is actually for is exact membership, which collect_all applies over the
    # network and no fixture here can reach.
    check("an amended 144 keeps the label and is marked amended",
          pm.form_label("144/A") == "Proposed insider sale (amended)")

    # THE XSL TRAP. primaryDocument points at the rendered view; parsing that
    # as XML fails in a way that reads as the filing not being structured.
    check("the stylesheet segment is stripped from the source url",
          pm.form_144_source("0001144879", "0001950047-26-007614",
                             "xslFORM144X01/primary_doc.xml")
          == "https://www.sec.gov/Archives/edgar/data/1144879/"
             "000195004726007614/primary_doc.xml",
          "parsing the rendered view reads as 'not structured after all'")
    check("a primary document that is not xml yields no url",
          pm.form_144_source("0001144879", "0001950047-26-007614",
                             "form144.htm") == "",
          "better no fetch than a fetch that cannot parse")
    check("a missing primary document yields no url",
          pm.form_144_source("0001144879", "0001950047-26-007614", "") == "")

    xml144 = """<?xml version="1.0"?>
    <edgarSubmission>
      <headerData><filerInfo><filer><filerCredentials>
        <cik>0001166816</cik></filerCredentials></filer></filerInfo></headerData>
      <formData>
        <issuerInfo>
          <issuerName>APPLIED DIGITAL CORPORATION</issuerName>
          <nameOfPersonForWhoseAccountTheSecuritiesAreToBeSold>RICHARD N NOTTENBURG</nameOfPersonForWhoseAccountTheSecuritiesAreToBeSold>
          <relationshipsToIssuer><relationshipToIssuer>Director</relationshipToIssuer></relationshipsToIssuer>
        </issuerInfo>
        <securitiesInformation>
          <brokerOrMarketmakerDetails><name>Morgan Stanley</name></brokerOrMarketmakerDetails>
          <noOfUnitsSold>75000</noOfUnitsSold>
          <aggregateMarketValue>2336107.50</aggregateMarketValue>
          <noOfUnitsOutstanding>291469000</noOfUnitsOutstanding>
          <approxSaleDate>08/04/2026</approxSaleDate>
        </securitiesInformation>
      </formData>
    </edgarSubmission>"""
    got = pm.parse_144(xml144)
    # THE SELLER IS NESTED INSIDE issuerInfo, AND THE BROKER HAS A FIELD
    # LITERALLY CALLED name. A tolerant extractor written for the probe
    # returned "Morgan Stanley" here and reported a clean, wrong zero.
    check("the SELLER is read, not the broker",
          got.get("seller") == "RICHARD N NOTTENBURG", got.get("seller"))
    check("the relationship to the issuer is read",
          got.get("relationship") == "Director")
    check("the size and the float are both read",
          (got.get("shares"), got.get("outstanding")) == ("75000", "291469000"))
    check("malformed xml yields no details rather than raising",
          pm.parse_144("<edgarSubmission><formData>") == {})
    check("empty input yields no details", pm.parse_144("") == {})

    line = pm.sale_title(got)
    check("the title names the seller and their relationship",
          "Richard N Nottenburg (Director)" in line, line[:60])
    check("the title carries the share count", "75,000 sh" in line)
    check("the title carries the value in millions", "$2.34M" in line)
    # A bare share count invites a baseline from intuition, and this roster's
    # share counts run from tens of millions to billions.
    check("THE TITLE CARRIES THE FRACTION OF SHARES OUTSTANDING",
          "0.026% of shares out" in line, line)
    check("a sale under a million is shown in dollars, not millions",
          "$40,000" in pm.sale_title({"seller": "X", "shares": "1000",
                                      "value": "40000"}))
    check("no seller means no title, so the plain one is kept",
          pm.sale_title({"shares": "1000"}) == "",
          "an intent to sell is worth posting even without the detail")
    check("missing numbers drop their phrase rather than the title",
          pm.sale_title({"seller": "Jane Roe"}) == "Proposed sale — Jane Roe")
    check("an unparsable number is dropped, not printed raw",
          pm.sale_title({"seller": "Jane Roe", "shares": "n/a"})
          == "Proposed sale — Jane Roe")
    check("a zero float does not divide",
          pm.sale_title({"seller": "Jane Roe", "shares": "10",
                         "outstanding": "0"}) == "Proposed sale — Jane Roe: 10 sh")

    # RIOT 0001415889-23-009032, filed 2023-06-01, read off EDGAR on
    # 2026-12-22 and cut to the elements read here. One sale, two brokers.
    def notice(*blocks):
        return ("<edgarSubmission><formData><issuerInfo>"
                "<nameOfPersonForWhoseAccountTheSecuritiesAreToBeSold>J Roe"
                "</nameOfPersonForWhoseAccountTheSecuritiesAreToBeSold>"
                "</issuerInfo>" + "".join(
                    "<securitiesInformation>"
                    f"<securitiesClassTitle>{c}</securitiesClassTitle>"
                    f"<noOfUnitsSold>{n}</noOfUnitsSold>"
                    f"<aggregateMarketValue>{v}</aggregateMarketValue>"
                    f"<noOfUnitsOutstanding>{o}</noOfUnitsOutstanding>"
                    "</securitiesInformation>" for c, n, v, o in blocks)
                + "</formData></edgarSubmission>")

    def titled(*blocks):
        return pm.sale_title(pm.parse_144(notice(*blocks)))

    two = titled(("Common Stock", "258196", "3103515.92", "3333268"),
                 ("Common Stock", "16500", "199125.8", "3316768"))
    # Mutation: `if len(blocks) > 1:` -> `if len(blocks) > 9:`.
    check("A SALE SPLIT ACROSS TWO BROKERS IS ADDED UP",
          "274,696 sh" in two and "$3.30M" in two, two)
    check("and the title says it was filed in blocks", "in 2 blocks" in two)
    # Mutation: `if len(stated) == 1 else None` -> `if stated else None`.
    check("two different share counts give no percentage",
          "%" not in two, two)
    same = titled(("Common", "100", "10", "1000"), ("Common", "300", "30", "1000"))
    # Mutation: `out["outstanding"] = stated.pop()[1] if` -> `None if`.
    check("one shared count still gives the percentage of the total",
          "40.000% of shares out" in same, same)
    # Mutation: `r.get("securitiesClassTitle"), ` -> ``.
    classes = titled(("Class A", "100", "10", "1000"),
                     ("Class B", "300", "30", "1000"))
    check("two share classes give no percentage", "%" not in classes, classes)
    # Mutation: `None if None in numbers else sum(numbers)`
    #        -> `sum(x or 0 for x in numbers)`.
    gap = titled(("Common", "100", "10", "1000"), ("Common", "", "30", "1000"))
    check("a block with no share count leaves the total out",
          " sh" not in gap and "$40" in gap and "2 blocks" in gap, gap)
    # Mutation: `if len(blocks) > 1:` -> `if blocks:`.
    check("a single block says nothing about blocks", "block" not in line, line)

    print("\nPROXY: A PROPOSAL TO RAISE THE SHARE CEILING")
    # The strings below are REAL, from the proxies named, via
    # probe_proxy_shares.py run 31730368424. Invented proposal text would
    # prove the rule can match text written to be matched.
    real = {
        "BKKT": "To approve an amendment of the Company's Certificate of "
                "Incorporation to increase the number of authorized shares of "
                "Class A Common Stock.",
        "CIFR": "CHARTER AMENDMENT PROPOSAL - INCREASE IN AUTHORIZED SHARES "
                "Purpose of the Charter Amendment We are asking you to adopt "
                "an amendment",
        "APLD": "the best interests of the Company and our stockholders to "
                "amend the Articles to increase the number of authorized "
                "shares of common stock.",
    }
    for ticker, text in sorted(real.items()):
        check(f"a real {ticker} proposal is recognised",
              bool(pm.proposes_increase(text)))

    # THE ONE THAT WOULD HAVE POSTED WRONGLY. A reverse split does not raise
    # the ceiling; it lowers the issued count so the unissued headroom rises
    # relatively. This exact sentence matched the rule before the effect
    # filter existed.
    bgde = ("to issue, the proposed Reverse Stock Split Amendment would "
            "result in a relative increase in the number of authorized and "
            "unissued shares of our Common Stock.")
    check("A REVERSE SPLIT IS NOT A PROPOSAL TO RAISE THE CEILING",
          pm.proposes_increase(bgde) is None,
          "the relative increase is an effect of the issued count falling")
    # Same effect, opposite word order, from a different company. Before the
    # filter, one of these matched and one did not, which is why the rule was
    # never really seven of eight.
    slnh = ("An additional effect of a Reverse Stock Split would be to "
            "increase the relative amount of authorized but unissued shares "
            "of common stock")
    # A PIN RATHER THAN A TEST OF THE FILTER, and worth saying so. This
    # phrasing is rejected because PROPOSES_INCREASE never matches it, not
    # because INCREASE_IS_AN_EFFECT catches it: "authorized but unissued
    # shares" is neither "authorized shares" nor "number of authorized".
    # Breaking it takes two changes at once — widening the phrase list AND
    # dropping the effect filter — which was measured rather than assumed.
    # It earns its place by guarding against exactly that widening.
    check("the same effect in the other word order is also rejected",
          pm.proposes_increase(slnh) is None)

    # Real near-misses the rule must keep rejecting, from the same run.
    for name, text in [
        ("an increase in DIRECTORS is not an increase in shares",
         "Newly created directorships resulting from any increase in our "
         "authorized number of directors or any vacancies in our Board"),
        ("an equity plan increase is not a charter amendment",
         "2021 Equity Incentive Plan to increase the number of shares of "
         "Class A common stock authorized for issuance under the 2021 Plan"),
        ("a constitutional power to alter capital is not a proposal",
         "increase, reduce or eliminate the maximum number of shares that "
         "the Company is authorized to issue"),
    ]:
        check(name, pm.proposes_increase(text) is None)

    # A proxy proposing BOTH is common, and the real proposal must survive
    # the reverse-split discussion sitting elsewhere in the same document.
    both = bgde + (" x" * 300) + " " + real["APLD"]
    check("a proposal survives a reverse split elsewhere in the document",
          bool(pm.proposes_increase(both)),
          "every candidate is tested, not just the first")

    sized = ("to increase the number of authorized shares of common stock "
             "from 500,000,000 to 1,000,000,000.")
    check("the title carries the from and to when the proxy states them",
          pm.proxy_title(sized)
          == "Proposes raising authorized shares: 500,000,000 -> 1,000,000,000",
          pm.proxy_title(sized))
    check("the title still posts when no pair is stated",
          pm.proxy_title(real["BKKT"]) == "Proposes raising authorized shares")
    # "" is what stops a proxy posting at all, so it is load-bearing.
    check("A PROXY THAT PROPOSES NOTHING GETS NO TITLE",
          pm.proxy_title("We are authorized to issue 900,000,000 shares.") == "",
          "26 of 28 proxies mention authorized shares; 7 propose a rise")
    check("no body at all yields no title", pm.proxy_title("") == "")

    check("the proxy forms are tracked",
          pm.form_matches("DEF 14A", pm.FORM_TYPES)
          and pm.form_matches("PRE 14A", pm.FORM_TYPES))
    # DEFA14A is soliciting material — a vote reminder or a slide deck. It is
    # not the statement, and the fourth character is what keeps it out.
    check("SOLICITING MATERIAL IS NOT SWEPT IN WITH THE PROXY",
          not pm.form_matches("DEFA14A", pm.FORM_TYPES),
          "DEFA14A does not start with 'DEF 14A'")

    print("\nFEED HEALTH RECORDS FOR A RETIRED FEED")
    # DRK was suspended on 2026-09-10 holding 212 fails with `alerted` set.
    # The summary line reads every STORED record rather than only the ones
    # checked, so without a prune it printed `failing: {'DRK': 212}` on every
    # run for good, about a feed nobody was asking for any more.
    state = {"feeds": {"DRK": {"fails": 212, "alerted": True},
                       "MARA": {"fails": 0, "alerted": False}}}
    log = health_run(state, {"MARA": True})
    check("A SUSPENDED FEED'S RECORD IS DROPPED",
          "DRK" not in state["feeds"],
          "otherwise `failing: {'DRK': 212}` prints on every run for ever")
    check("the drop is announced rather than silent",
          "dropped the stored record for DRK" in log)
    check("the summary stops naming it",
          "failing" not in log)
    check("a still-configured feed keeps its record",
          "MARA" in state["feeds"],
          "a prune that took everything would lose real alert state")

    # THE SAFETY PROPERTY, and the reason this is not the first_run prune trap.
    # collect_ir puts every configured feed in feed_ok either way, False when
    # the read failed, so BROKEN is present rather than absent and cannot be
    # read as RETIRED. Pruning on "not measured this run" is what lost real
    # events there.
    state = {"feeds": {"BGDE": {"fails": 3, "alerted": True}}}
    health_run(state, {"BGDE": False})
    check("A FEED THAT FAILED THIS RUN IS NOT PRUNED",
          "BGDE" in state["feeds"] and state["feeds"]["BGDE"]["fails"] == 4,
          "it is in feed_ok as False, and its counter must keep climbing")

    # An IR_FEEDS that failed to build is a config error, not twenty-two
    # retirements, and must not wipe every counter and alert flag at once.
    state = {"feeds": {"MARA": {"fails": 1, "alerted": False}}}
    health_run(state, {})
    check("an empty feed set prunes nothing",
          "MARA" in state["feeds"])

    # The stuck flag is the other half. `alerted` stays True on a record
    # nothing touches, so without the prune the day the feed comes back it
    # posts a recovery notice counting runs that never fetched anything.
    state = {"feeds": {"DRK": {"fails": 212, "alerted": True}}}
    health_run(state, {"MARA": True})                    # suspended
    log = health_run(state, {"MARA": True, "DRK": True})  # restored later
    check("A RESTORED FEED CLAIMS NO RECOVERY IT DID NOT HAVE",
          "answering again" not in log
          and state["feeds"]["DRK"] == {"fails": 0, "alerted": False},
          "212 of those runs never asked the host for anything")

    print("\nA REFUSED FEED IS NOT A MISSING ONE")
    # Mutation: `if read.status in REFUSED` -> `if False`, restoring the single
    # sentence this replaced.
    #
    # THE DEFECT THIS EXISTS FOR RAN FOR THREE WEEKS. parse_feed printed
    # "HTTP 403" and then returned the same empty list it returns for a dead
    # URL, so the caller concluded "NO FEED - needs a scraper or manual URL"
    # for BGDE on 610 consecutive passes. The feed was live and correct the
    # whole time and held the release that went unposted. Acting on that line
    # means hunting a replacement URL; the investigation that eventually
    # happened did exactly that, for an hour, before reading the feed in a
    # browser and finding it fine.
    refused = pm.feed_verdict(pm.FeedRead([], 403))
    check("a 403 is reported as REFUSED", refused.startswith("REFUSED"),
          refused[:58])
    check("AND SAYS RE-PINNING WILL NOT HELP",
          "re-pinning it changes nothing" in refused,
          "naming the wrong remedy is what cost three weeks")

    # Mutation: drop 401/429/451, leaving only 403 in REFUSED.
    for code in (401, 429, 451):
        v = pm.feed_verdict(pm.FeedRead([], code))
        check(f"HTTP {code} is a refusal too", v.startswith("REFUSED"), v[:38])

    # Mutation: `if read.status == 200` -> `if False`. A feed that answers and
    # serves nothing is the DGXX shape: alive, parseable, empty. That needs a
    # different look than a URL which does not resolve.
    empty = pm.feed_verdict(pm.FeedRead([], 200))
    check("a 200 with no entries is reported as EMPTY",
          empty.startswith("EMPTY"), empty[:48])
    check("and is not confused with a refusal",
          "REFUSED" not in empty and "scraper" not in empty)

    # Mutation: drop the status from the fallback message.
    for status in ("fetch", "parse", 500):
        v = pm.feed_verdict(pm.FeedRead([], status))
        check(f"{status!r} still reads as NO FEED, carrying its reason",
              v.startswith("NO FEED") and str(status) in v, v[:44])

    print("\nPARSE_FEED REPORTS WHY, NOT JUST WHETHER")

    # Mutation: `FeedRead([], r.status_code ...)` -> `FeedRead([], 200)`.
    class Resp:
        def __init__(self, code, content=b""):
            self.status_code, self.content = code, content

    real_get = pm.requests.get
    try:
        pm.requests.get = lambda *a, **k: Resp(403)
        r = pm.parse_feed("https://example.invalid/f")
        check("A REFUSAL CARRIES ITS STATUS OUT OF parse_feed",
              r.entries == [] and r.status == 403, f"got {r!r}")

        pm.requests.get = lambda *a, **k: Resp(500)
        check("so does a server error",
              pm.parse_feed("https://example.invalid/f").status == 500)

        def boom(*a, **k):
            raise pm.requests.RequestException("down")

        pm.requests.get = boom
        r = pm.parse_feed("https://example.invalid/f")
        check("a transport failure reports 'fetch', not a status code",
              r.status == "fetch", f"got {r.status!r}")
    finally:
        pm.requests.get = real_get

    # Mutation: make REFUSED empty. It is the only place the do-not-re-fetch
    # decision is encoded, and discovery would otherwise hit a host that has
    # just said no, doubling the request rate against it.
    check("REFUSED names the statuses discovery must not retry",
          403 in pm.REFUSED and 200 not in pm.REFUSED,
          f"REFUSED = {pm.REFUSED}")

    print("\nFEED IDS BELONG TO ONE COMPANY")
    # THE INCIDENT. BTDR's 9446 was recorded on 2026-08-10, and Vulcan's own
    # 9446, published days later, was then taken for already posted.
    # Mutation: `item["uid"] = f"{ticker}:{raw}"` -> `item["uid"] = raw`.
    now = time.time()
    hour, day = 3600, 86400
    btdr = feed_item("BTDR", "9446", now)
    vip = feed_item("VIP", "9446", now)
    check("ONE COMPANY'S ID DOES NOT HIDE ANOTHER'S RELEASE",
          pm.is_unseen(vip, {btdr["uid"]}, set(), 0), vip["uid"])
    # Mutation: `item["uid"] in seen_uids` -> `False` in is_unseen.
    check("the same company's id still counts as seen",
          not pm.is_unseen(feed_item("BTDR", "9446", now), {btdr["uid"]},
                           set(), 0))
    # Mutation: `if not raw:` -> `if False:`.
    check("an item with no id does not become BKKT:None",
          not pm.is_unseen(feed_item("BKKT", None, now), set(), set(), 0),
          "it could not be told from any other item with no id")
    # Mutation: `alternates.get(ticker, [])` -> `[]`.
    check("A RENAME DOES NOT REPOST THE LAST WEEK",
          not pm.is_unseen(feed_item("DRK", "9446", now), {"ANY:9446"},
                           set(), 0),
          "DRK was ANY until 2026-09-16; the old symbol is in alt_symbols")

    # Every reader leaves collect_ir keyed, feeds and scrapers alike.
    # Mutation: `key_by_company(items + scraped)`
    #        -> `key_by_company(items) + scraped`.
    names = ("scrape_hut8", "scrape_galaxy", "read_dgxx", "read_abtc",
             "parse_feed", "IR_FEEDS")
    saved = {n: getattr(pm, n) for n in names}

    def raw_item(ticker, uid):
        return {"uid": uid, "ticker": ticker, "title": uid,
                "link": uid, "published": now}

    try:
        pm.scrape_hut8 = lambda: [raw_item("HUT", "https://h/1")]
        pm.scrape_galaxy = lambda: [raw_item("GLXY", "https://g/1")]
        pm.read_dgxx = lambda: [raw_item("DGXX", "dgxx:1")]
        pm.read_abtc = lambda: [raw_item("ABTC", "abtc:1")]
        pm.parse_feed = lambda url: pm.FeedRead([{"id": "9446"}], 200)
        pm.IR_FEEDS = {"BTDR": "https://b/f", "VIP": "https://v/f"}
        with contextlib.redirect_stdout(io.StringIO()):
            got, _ok = pm.collect_ir()
    finally:
        for n, v in saved.items():
            setattr(pm, n, v)
    check("collect_ir keys every feed and every site reader",
          sorted(i["uid"] for i in got) == [
              "ABTC:abtc:1", "BTDR:9446", "DGXX:dgxx:1", "GLXY:https://g/1",
              "HUT:https://h/1", "VIP:9446"], str([i["uid"] for i in got]))

    print("\nTHE CHANGEOVER FROM BARE IDS")
    cut = now - 2 * day
    # Mutation: `< keyed_from` -> `< 0`.
    check("a bare id still covers what was published before the changeover",
          not pm.is_unseen(feed_item("VIP", "9651", cut - hour), {"9651"},
                           set(), cut),
          "ignoring them would repost a week of releases at once")
    # Mutation: `< keyed_from` -> `< float("inf")`.
    check("A BARE ID DOES NOT COVER WHAT WAS PUBLISHED AFTER IT",
          pm.is_unseen(feed_item("VIP", "9651", cut + hour), {"9651"},
                       set(), cut),
          "it can only be another company's")
    # Mutation: `(item.get("published") or 0) < keyed_from`
    #        -> `0 < (item.get("published") or 0) < keyed_from`.
    check("a dateless item matching a bare id stays seen",
          not pm.is_unseen(feed_item("VIP", "9651", 0), {"9651"}, set(), cut),
          "it could not post anyway, and would raise the ops notice again")

    print("\nTHE SAME, THROUGH A WHOLE RUN")
    established = {c: "2026-07-01" for c, _ in pm.EXTRA_CIKS.values()}

    def stored(seen, **extra):
        return {"seen": list(seen), "initialized": True,
                "companies": established,
                "forms": {f: "2026-07-01" for f in pm.FORM_TYPES}, **extra}

    # The first run under the new keys, over a list holding only bare ids.
    # Mutation: `[i for i in items if is_unseen(i, seen, accessions,
    # keyed_from)]` loses its `keyed_from`.
    posts, state = full_run(stored(["9446", "9651"]), [
        feed_item("VIP", "9651", now - day, "already posted"),
        feed_item("VIP", "9700", now - hour, "new")])
    check("THE CHANGEOVER RUN REPOSTS NOTHING", posts == ["new"], str(posts))
    check("a new release is recorded under its company",
          "VIP:9700" in state["seen"] and "9700" not in state["seen"])
    # Mutation: the rekey loop's `if item["uid"] and ...` -> `if False and`.
    check("a release known by its bare id is recorded under its key too",
          state["seen"].count("VIP:9651") == 1, str(state["seen"]))
    # Mutation: `state.setdefault("feed_ids_keyed_from", int(time.time()))`
    #        -> `state["feed_ids_keyed_from"] = int(time.time())`.
    kept = state["feed_ids_keyed_from"] - day
    _posts, later = full_run(dict(state, feed_ids_keyed_from=kept), [])
    check("the changeover moment is recorded once and then kept",
          later["feed_ids_keyed_from"] == kept,
          "moving it every run would honour bare ids for good")

    # Edited after the changeover, on a feed that restamps edits.
    # Same mutation as the rekey check above.
    posts, _s = full_run(dict(state, feed_ids_keyed_from=now - 2 * hour),
                         [feed_item("VIP", "9651", now - hour, "edited")])
    check("an edited, restamped release is not reposted", posts == [],
          str(posts))

    # A feed refused since before the changeover answers again three weeks on.
    # Mutation: `< keyed_from` -> `< float("inf")`, or the age floor removed.
    posts, _s = full_run(
        stored(["9446", "9651"], feed_ids_keyed_from=now - 21 * day), [
            feed_item("VIP", "9651", now - 40 * day, "posted before outage"),
            feed_item("VIP", "9655", now - 15 * day, "missed, too old"),
            feed_item("VIP", "9446", now - day, "new, BTDR's old number")])
    check("A RETURNING FEED POSTS ONLY WHAT IS NEW AND RECENT",
          posts == ["new, BTDR's old number"], str(posts))

    # Mutation: `if u not in lost]` -> `]` where failures are un-marked.
    _posts, state = full_run(stored([]), [
        feed_item("VIP", "9700", now - hour, "refused by Discord")],
        result=pm.UNAVAILABLE)
    check("a failed post is un-marked under its company key",
          "VIP:9700" not in state["seen"], "so the next run retries it")

    print("\nGALAXY RELEASES LINKED FROM ITS NEWSROOM")
    ir = "https://investor.galaxy.com/news-releases/detail/"
    www = ("newsroom-announcements", "/newsroom/a", now - 60 * day, "An old one")
    own = ("newsroom-media", ir + "helios?utm=x", now - day, "Helios &amp; ERCOT")
    page = [www, own,
            ("newsroom-media", "https://www.example.com/x", now - day, "Theirs"),
            ("newsroom-our-stories", ir + "story", now - day, "A story")]
    got = galaxy_items(page)
    # Mutations: `and not ir_card:` -> `:`; `ir_card = ("newsroom-media" in
    # cls` -> `ir_card = (True`; `== GLXY_IR_HOST)` -> `!= "")`.
    check("ONLY GALAXY'S OWN HOST IS KEPT FROM THE MEDIA CARDS",
          sorted(i["title"] for i in got) == ["An old one", "Helios & ERCOT"],
          str([i["title"] for i in got]))
    posts, after = full_run(stored([]), got)
    # Mutation: `now - MAX_AGE_DAYS * 86400` -> `0`.
    check("the first run posts the recent card and no backlog",
          posts == ["Helios & ERCOT"], str(posts))
    check("a second pass posts nothing",
          full_run(after, galaxy_items(page))[0] == [])
    old = galaxy_items([www, own[:2] + (now - 9 * day, "Nine days old")])
    check("a card older than the age floor is recorded and not posted",
          full_run(stored([]), old)[0] == [])
    # Mutation: `cards = suppress_cross_host(cards, items, "GLXY IR cards")`
    #        -> `cards = cards`.
    both = galaxy_items([("newsroom-announcements", "/newsroom/h", now - day,
                          "Helios &amp; ERCOT"), own])
    check("a release with an announcement and a card arrives once",
          len(both) == 1, str([i["uid"] for i in both]))
    # Mutation: `return cards` -> `return []` after the parse failure.
    check("cards survive a page whose announcements vanished",
          len(galaxy_items([own])) == 1)
    # Mutation: `announced if got is glxy_newsroom else got` -> `got`.
    check("AND THE PAGE STILL COUNTS AS DARK",
          last.feed_ok == {"HUT site": False, "GLXY site": False,
                           "DGXX site": False, "ABTC site": False,
                           "GLXY": False}, str(last.feed_ok))
    # Mutation: `except ValueError:` in join_link -> `except KeyError:`.
    bad = [("newsroom-media", "https://[bad/x", now - day, "Broken card"),
           ("newsroom-announcements", "https://[bad/y", now - day, "Broken")]
    try:
        titles = [i["title"] for i in galaxy_items([www] + bad)]
    except ValueError as e:
        titles = repr(e)
    check("A MALFORMED LINK COSTS ITS OWN CARD AND NOTHING ELSE",
          titles == ["An old one"], str(titles))

    def feed_entry(link=ir + "helios/", title="Helios & ERCOT", when=now - day):
        return {"id": "9800", "title": title, "link": link,
                "published_parsed": time.gmtime(when)}

    # Mutation: `scraped = [i for i in scraped if not i.get("ir_card")]`
    #        -> `scraped = scraped`.
    healthy = galaxy_items(page, [feed_entry()])
    check("the cards stand down when the feed answers",
          sorted(i["uid"] for i in healthy)
          == ["GLXY:9800", "GLXY:https://www.galaxy.com/newsroom/a"],
          str([i["uid"] for i in healthy]))
    # Mutation: the `item.get("twins", ())` test in is_unseen -> `()`.
    posts, _s = full_run(after, healthy)
    check("A RETURNING FEED DOES NOT REPOST WHAT A CARD POSTED",
          posts == [], str(posts))
    # Card gone from the page and retitled, so only the link can match.
    # Mutation: `twins = [link_key(item["link"])]` -> `twins = []`.
    posts, _s = full_run(after, galaxy_items(
        [www], [feed_entry(title="Retitled")]))
    check("nor when the card has left the page", posts == [], str(posts))

    # Every order in which two copies can be read, with no link in common.
    # Mutations: `for when in (item["published"], item["published"] + 86400)`
    # -> `for when in ()`; `mark_twins(glxy_newsroom)` -> `pass`;
    # `mark_twins(batch)` -> `pass`.
    ann = ("newsroom-announcements", "/newsroom/h", now - day,
           "Helios &amp; ERCOT")
    node = feed_entry(link="https://investor.galaxy.com/node/9800")
    for name, first, second in (
            ("announcement and card, then card", ([www, ann, own],),
             ([www, own],)),
            ("announcement and card, then card alone", ([ann, own],), ([own],)),
            ("announcement, then card", ([www, ann],), ([www, own],)),
            ("card, then announcement", ([www, own],), ([www, own, ann],)),
            ("feed and announcement, then card", ([www, ann], [node]),
             ([www, own],)),
            ("announcement, then feed", ([www, ann],), ([www], [node])),
            ("card, then feed", ([www, own],), ([www], [node])),
            ("feed, then card", ([www], [node]), ([www, own],)),
            ("feed, then announcement", ([www], [node]), ([www, ann],))):
        one, state = full_run(stored([]), galaxy_items(*first))
        two, _s = full_run(state, galaxy_items(*second))
        check(f"POSTS ONCE: {name}", (one, two) == (["Helios & ERCOT"], []),
              f"{one} then {two}")

    # Mutation: `item["published"] + 86400` -> `item["published"]`.
    _p, state = full_run(stored([]), galaxy_items([www, own]))
    posts, _s = full_run(state, galaxy_items([www], [dict(
        node, published_parsed=time.gmtime(now))]))
    check("a day apart is still one release", posts == [], str(posts))
    # Mutation: `twins.append(f"{day} {title}")` -> `twins.append(title)`.
    posts, _s = full_run(state, galaxy_items([www], [dict(
        node, published_parsed=time.gmtime(now + 5 * day))]))
    check("the same title days later is another release",
          posts == ["Helios & ERCOT"], str(posts))
    # Mutation: `return ""` in link_key's ValueError arm -> `raise`.
    try:
        got_bad = galaxy_items([www], [feed_entry(link="https://[bad/x")])
        twins = [t for i in got_bad for t in i["twins"]]
    except ValueError as e:
        got_bad, twins = [], [repr(e)]
    check("a malformed feed link does not raise and is nobody's twin",
          len(got_bad) == 2 and "GLXY:" not in twins, str(twins))
    # Posted from the feed, which is then refused again.
    # Mutation: the twins loop's `if uid not in seen:` -> `if False:`.
    posts, fed = full_run(stored([]), healthy)
    check("the feed copy posts when the feed carries it first",
          posts == ["Helios & ERCOT"], str(posts))
    posts, _s = full_run(fed, got)
    check("A NEW REFUSAL DOES NOT REPOST WHAT THE FEED POSTED", posts == [],
          str(posts))
    # Mutation: `(i["uid"], *i.get("twins", ()))` -> `(i["uid"],)`.
    _posts, unsent = full_run(stored([]), healthy, result=pm.UNAVAILABLE)
    check("a failed feed post is retried despite its twin",
          full_run(unsent, healthy)[0] == ["Helios & ERCOT"])

    print("\nOTHER LINKS READ OFF A PAGE")
    hut = ('<a href="{}/news-insights/press-releases/x"><p class="date">Dec 1, '
           '2026</p><p class="title">{}</p></a>')
    with scripted([Reply(200, text=hut.format("https://[bad", "Bad")
                         + hut.format("", "Good"))]):
        try:
            titles = [i["title"] for i in pm.scrape_hut8()]
        except ValueError as e:
            titles = repr(e)
    # Mutation: `join_link(HUT_PAGE,` -> `urljoin(HUT_PAGE,`.
    check("HUT's reader survives one", titles == ["Good"], str(titles))
    with scripted([Reply(200, text='<link type="application/rss+xml" '
                                   'href="https://[bad/x">')]):
        try:
            found = pm.discover_feed("https://example.com")
        except ValueError as e:
            found = repr(e)
    # Mutation: `join_link(page_url,` -> `urljoin(page_url,`.
    check("so does feed discovery", found is None, str(found))
    # Mutation: `except ValueError:` in headers_for -> `except KeyError:`.
    try:
        got_headers = pm.headers_for("https://[bad/x")
    except ValueError as e:
        got_headers = repr(e)
    check("and choosing headers for one", got_headers is pm.IR_HEADERS)

    print("\nONE FILING LISTED UNDER TWO COMPANIES")
    today = time.strftime("%Y-%m-%d", time.gmtime(now))

    def row(form, number, accession="0000950170-25-114068"):
        return {"form": form, "accession": accession, "filed": today,
                "accepted": "", "items": "", "description": "",
                "file_number": number}

    # The two real pairs, with the file numbers EDGAR gives each side.
    stake = edgar_items({"HUT": [row("SCHEDULE 13D", "")],
                         "ABTC": [row("SCHEDULE 13D", "005-91050")]})
    posts, state = full_run(stored([]), [], edgar=stake)
    # Mutation: `fresh = one_per_filing(fresh)` -> `fresh = fresh`.
    check("A STAKE FILING UNDER BOTH COMPANIES POSTS ONCE", len(posts) == 1,
          str(posts))
    # Mutation: `item.get("subject") and not prior.get("subject")` -> `False`.
    kept = pm.one_per_filing(stake[0])
    check("the copy kept is the company it is about",
          [i["ticker"] for i in kept] == ["ABTC"], str(kept))
    check("and the filing is recorded, so the other copy cannot follow",
          full_run(state, [], edgar=stake)[0] == [])
    # Mutation: the holder-form title suffix -> `if False and`.
    check("the filer's own copy does not read as a stake in the filer",
          [i["title"] for i in stake[0]]
          == ["Activist stake disclosure (>5%), in another company",
              "Activist stake disclosure (>5%)"],
          str([i["title"] for i in stake[0]]))
    # On Section 16 forms EDGAR numbers the filer's side instead.
    # Mutations: `("3", "4", "5")` -> `()`;
    # `insider_fresh = one_per_filing(insider_fresh)` -> `... = insider_fresh`.
    form3 = edgar_items({"HUT": [row("3", "001-39096")],
                         "ABTC": [row("3", "")]})
    check("a Form 3 is kept for the issuer, not the holder",
          [i["ticker"] for i in pm.one_per_filing(form3[1])] == ["ABTC"])
    posts, _s = full_run(
        stored([], insider_forms={f: "2026-07-01"
                                  for f in pm.INSIDER_ALLOWED_FORMS}),
        [], edgar=form3)
    check("an insider filing under both companies posts once",
          len(posts) == 1, str(posts))
    # ABTC added today: its copy is suppressed, HUT's still posts, as before.
    # Mutation: move the two one_per_filing() calls above baseline_companies().
    abtc = pm.EXTRA_CIKS["ABTC"][0].zfill(10)
    newly = {c: d for c, d in established.items() if c.zfill(10) != abtc}
    posts, _s = full_run(dict(stored([]), companies=newly), [], edgar=stake)
    check("A COMPANY ADDED TODAY DOES NOT TAKE THE OTHER'S FILING WITH IT",
          posts == ["Activist stake disclosure (>5%), in another company"],
          str(posts))

    # The index field itself has to reach collect_all.
    # Mutation: `"file_number": file_numbers[i]` -> `"file_number": ""[i:]`.
    saved = pm.sec_get_json
    pm.sec_get_json = lambda *a, **k: {"filings": {"recent": {
        "form": ["8-K"], "accessionNumber": ["1"], "filingDate": [today],
        "fileNumber": ["001-1"]}}}
    try:
        check("company_filings carries the file number",
              pm.company_filings("1")[0]["file_number"] == "001-1")
    finally:
        pm.sec_get_json = saved

    source_health_checks(now, hour, day, stored)
    unsent_checks(now, hour, stored)
    workflow_checks()

    bad = sum(1 for r, _ in results if r == FAIL)
    print(f"\n{len(results) - bad}/{len(results)} checks passed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
