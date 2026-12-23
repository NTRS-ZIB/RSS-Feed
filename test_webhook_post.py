#!/usr/bin/env python3
"""Tests for the shared webhook POST. Offline: a loopback server at most.

THE ONE THAT MATTERS is telling a connection that was never made from one that
died waiting for the reply. requests raises ConnectionError for both, and
retrying the second posts the message twice. Those checks use real sockets,
because a hand-built exception would only test the author's idea of its shape.

Each check names the change to webhook_post.py that turns it red.
"""

import contextlib
import io
import json
import os
import socket
import sys
import threading
from types import SimpleNamespace

os.environ.setdefault("SEC_USER_AGENT", "ci-test tests@example.invalid")
# A proxy on the machine would sit between these checks and the loopback.
os.environ["NO_PROXY"] = "*"

import requests

import webhook_post as wp

PASS, FAIL = "PASS", "FAIL"
results = []


def check(name, ok, detail=""):
    results.append((PASS if ok else FAIL, name))
    print(f"  [{PASS if ok else FAIL}] {name}" + (f" - {detail}" if detail else ""))


def answer(status, body=None, headers=None):
    r = requests.Response()
    r.status_code = status
    r._content = (json.dumps(body) if body is not None else "").encode()
    r.headers.update(headers or {})
    return r


@contextlib.contextmanager
def stubbed(replies, took=0):
    """Serve `replies` in order, the last one repeating. Sleeps are recorded.

    `took` is how long each attempt appears to last.
    """
    out = SimpleNamespace(calls=[], slept=[], now=0.0, log=io.StringIO())

    def fake_post(url, **kwargs):
        reply = replies[min(len(out.calls), len(replies) - 1)]
        out.calls.append((url, kwargs))
        out.now += took
        if isinstance(reply, Exception):
            raise reply
        return reply

    def fake_sleep(s):
        out.slept.append(s)
        out.now += s

    kept = requests.post, wp.time, wp.gave_up
    requests.post = fake_post
    wp.gave_up = False
    wp.time = SimpleNamespace(sleep=fake_sleep, monotonic=lambda: out.now)
    try:
        with contextlib.redirect_stdout(out.log):
            yield out
    finally:
        requests.post, wp.time, wp.gave_up = kept


def send(replies, took=0):
    with stubbed(replies, took) as out:
        try:
            out.got = wp.send("https://example.invalid/secret-token", json={"a": 1},
                              timeout=25)
        except requests.RequestException as e:
            out.got = e
    return out


def serve(behaviour):
    """A loopback listener. Returns (url, list of requests received, stop)."""
    srv = socket.create_server(("127.0.0.1", 0))
    seen = []

    def loop():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            with c:
                seen.append(c.recv(65536))
                behaviour(c)

    threading.Thread(target=loop, daemon=True).start()
    return f"http://127.0.0.1:{srv.getsockname()[1]}/", seen, srv.close


def real_send(url, timeout):
    """wp.send over real sockets with the waits removed. Counts attempts."""
    calls, real, kept = [], requests.post, (wp.time, wp.gave_up)

    def counting(*a, **k):
        calls.append(1)
        return real(*a, **k)

    requests.post = counting
    wp.time = SimpleNamespace(sleep=lambda s: None, monotonic=lambda: 0)
    wp.gave_up = False
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            got = wp.send(url, json={"a": 1}, timeout=timeout)
    except requests.RequestException as e:
        got = e
    finally:
        requests.post, (wp.time, wp.gave_up) = real, kept
    return got, len(calls)


def main():
    ok = answer(204)

    print("WHAT IS RETRIED")
    # The 2026-12-23 loss. Mutation: WAITS = ().
    out = send([answer(503), ok])
    check("one 503 then success delivers", out.got is ok and len(out.calls) == 2)
    # Mutation: `kwargs.pop("timeout", None)` after the request.
    check("the retry repeats the same request",
          out.calls == [("https://example.invalid/secret-token",
                         {"json": {"a": 1}, "timeout": 25})] * 2)
    check("the log never carries the webhook URL",
          "secret-token" not in out.log.getvalue()
          and "webhook HTTP 503, retrying in 2s" in out.log.getvalue())
    # Mutation: drop any one code from RETRY_STATUS.
    for code in (429, 502, 504):
        check(f"{code} is retried", len(send([answer(code), ok]).calls) == 2)
    # Mutation: add the code to RETRY_STATUS.
    for code in (400, 401, 403, 404, 500):
        out = send([answer(code), ok])
        check(f"{code} is not", len(out.calls) == 1
              and out.got.status_code == code)

    print("\nIT STOPS")
    out = send([answer(503)])
    # Mutation: a fourth attempt, or `return r` dropped to None.
    check("three attempts, then the last response is returned",
          len(out.calls) == 3 and out.got.status_code == 503)
    check("waiting under a minute in all",
          0 < sum(out.slept) <= wp.BUDGET < 60, str(out.slept))
    out = send([requests.ConnectTimeout("x")])
    check("a connection that keeps failing still raises it",
          isinstance(out.got, requests.ConnectTimeout) and len(out.calls) == 3)
    # A connect timeout is per address, so one attempt can outlast the budget.
    # Mutation: drop the BUDGET test.
    out = send([requests.ConnectTimeout("x")], took=29)
    check("no attempt starts once the budget is spent", len(out.calls) == 1)

    def pair(first):
        """Attempts made by a second post, after one that met `first`."""
        with stubbed(first + [answer(503)]) as out:
            wp.send("https://example.invalid/hook")
            before = len(out.calls)
            wp.send("https://example.invalid/hook")
        return len(out.calls) - before

    # Mutation: `gave_up = True` to `gave_up = error is not None`.
    check("after one post gives up, the next gets one attempt",
          pair([]) == 1)
    # Mutation: set gave_up beside the "retrying in" print instead.
    check("a post that a retry saved costs the next one nothing",
          pair([answer(503), ok]) == 3)
    # Mutation: add 404 to the statuses that set gave_up.
    check("nor does a refusal that was never retried",
          pair([answer(404)]) == 3)

    print("\nretry_after")
    # Mutation: `wait = retry_after(r, wait)` removed.
    check("the body's figure is used",
          send([answer(429, {"retry_after": 3.5}), ok]).slept == [3.5])
    # Mutation: read only the body.
    check("else the header's",
          send([answer(429, None, {"Retry-After": "4"}), ok]).slept == [4.0])
    # Mutation: drop min(..., MAX_WAIT).
    check("and it is capped",
          send([answer(429, {"retry_after": 900}), ok]).slept == [wp.MAX_WAIT])
    # Mutation: retry_after's `return default` to `return 0`.
    check("an unreadable one falls back to the default",
          send([answer(429, {"retry_after": "soon"}), ok]).slept == [2]
          and send([answer(429, [1]), ok]).slept == [2])

    print("\nNEVER A DUPLICATE, over real sockets")
    with socket.create_server(("127.0.0.1", 0)) as s:
        dead = f"http://127.0.0.1:{s.getsockname()[1]}/"
    got, n = real_send(dead, 5)
    # Mutation: never_sent returns only the ConnectTimeout test.
    check("a refused connection is retried",
          isinstance(got, requests.ConnectionError) and n == 3, f"{n} attempts")
    url, seen, stop = serve(lambda c: None)
    got, n = real_send(url, 5)
    stop()
    # Mutation: never_sent returns True for any ConnectionError.
    check("one dropped after the request arrived is not",
          isinstance(got, requests.ConnectionError) and n == len(seen) == 1,
          f"{type(got).__name__}, {n} attempts")
    hold = threading.Event()
    url, seen, stop = serve(lambda c: hold.wait(3))
    got, n = real_send(url, 0.5)
    hold.set()
    stop()
    # Mutation: ConnectTimeout -> Timeout in never_sent.
    check("a read timeout is not",
          isinstance(got, requests.ReadTimeout) and n == 1,
          f"{type(got).__name__}, {n} attempts")

    components()

    bad = sum(1 for r, _ in results if r == FAIL)
    print(f"\n{len(results) - bad}/{len(results)} checks passed")
    return 1 if bad else 0


def components():
    """Every component's own post(), through one 503 and then a permanent one."""
    # digest_render reaches feedparser through press_monitor's item labels.
    # Nothing here parses a feed, so a stand-in does where it is absent.
    try:
        import feedparser
    except ImportError:
        sys.modules["feedparser"] = SimpleNamespace()
    import btc_context, comment_letters, crossings, daily_recap, digest_render
    import dilution, earnings_calendar, ftd_monitor, grid_context
    import holder_events, regsho_volume, short_interest, threshold_list
    import volume_spike

    e = {"title": "t", "description": "d"}
    hook = "https://example.invalid/hook"
    calls = {
        btc_context: ("WEBHOOK_URL", lambda m: m.post(e)),
        comment_letters: ("WEBHOOK_URL", lambda m: m.post(e)),
        crossings: ("WEBHOOK_URL", lambda m: m.post({"embeds": [e]}, hook)),
        daily_recap: ("WEBHOOK_URL", lambda m: m.post("table", b"\x89PNG-bytes")),
        digest_render: ("WEBHOOK", lambda m: m.post_embed(e)),
        dilution: ("WEBHOOK_URL", lambda m: m.post(e)),
        earnings_calendar: ("WEBHOOK_URL", lambda m: m.post("table", [], [])),
        ftd_monitor: ("WEBHOOK", lambda m: m.post(e)),
        grid_context: ("WEBHOOK_URL", lambda m: m.post(e)),
        holder_events: ("WEBHOOK", lambda m: m.post(e)),
        regsho_volume: ("WEBHOOK_URL", lambda m: m.post(e)),
        short_interest: ("WEBHOOK_URL", lambda m: m.post(e)),
        threshold_list: ("WEBHOOK_URL", lambda m: m.post(e)),
        volume_spike: ("WEBHOOK_URL", lambda m: m.post(e)),
    }

    def through(m, replies):
        attr, call = calls[m]
        kept = getattr(m, attr)
        setattr(m, attr, hook)
        try:
            with stubbed(replies) as out:
                try:
                    out.got = call(m)
                except requests.RequestException as err:
                    out.got = type(err).__name__
        finally:
            setattr(m, attr, kept)
        return out

    print("\nEVERY COMPONENT")
    for m in calls:
        # Mutation: `send(` back to `requests.post(` in that component.
        out = through(m, [answer(503), answer(204)])
        gone = through(m, [answer(404)])
        # ftd_monitor has always raised here, and its run goes red for it.
        failed = "HTTPError" if m is ftd_monitor else False
        check(f"{m.__name__} survives one 503 and reports a 404",
              out.got is True and len(out.calls) == 2
              and gone.got == failed and len(gone.calls) == 1,
              f"{out.got}/{len(out.calls)} {gone.got}/{len(gone.calls)}")
    check("ftd_monitor still returns False when rate limited throughout",
          through(ftd_monitor, [answer(429)]).got is False)

    # 30 events through 503s that each take 10s. Retrying every one of them took
    # 1200s, the whole of the job's limit, before the state was saved.
    # Mutation: `() if gave_up else WAITS` to `WAITS`.
    kept = holder_events.WEBHOOK
    holder_events.WEBHOOK = hook
    try:
        with stubbed([answer(503)], took=10) as out:
            sent = [holder_events.post(e) for _ in range(30)]
    finally:
        holder_events.WEBHOOK = kept
    check("a long outage does not multiply across holder_events' posts",
          not any(sent) and len(out.calls) == 32 and out.now <= 330,
          f"{len(out.calls)} attempts, {out.now:g}s")

    # Mutation: hand `files` an io.BytesIO instead of the bytes.
    sent = [requests.Request("POST", url, **{k: v for k, v in kw.items()
                                             if k != "timeout"}).prepare().body
            for url, kw in through(daily_recap,
                                   [answer(503), answer(204)]).calls]
    check("the recap's chart and text are both sent again in full",
          len(sent) == 2 and all(b"\x89PNG-bytes" in b and b"payload_json" in b
                                 for b in sent))


if __name__ == "__main__":
    sys.exit(main())
