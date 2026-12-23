"""
Shared: one Discord webhook POST, retried briefly when it is safe to.

On 2026-12-23 at 01:22 UTC Discord answered a single POST with 503 "upstream
connect error" and that day's bitcoin post was lost. The components that keep
no state never get a second chance at a post, so the retry has to be here.

WHAT IS RETRIED: 429, 502, 503, 504, and a connection that was never made.

WHAT IS NOT: a read timeout, or a connection dropped after the request was
written. Discord may already have delivered the message, and a duplicate is
worse than the caller's own handling of a failure. A permanent 4xx is not
retried either, because it will not change.

AFTER ONE POST HAS USED UP ITS RETRIES, every later post in the same process
gets a single attempt. holder_events posts one message per event and saves its
state after the last of them, so retrying each through a slow outage could
outlast the job and post the delivered ones again on the next run.

The last response or exception goes back to the caller exactly as requests
would give it, so each post() keeps its own return value and log lines.
"""

import time

import requests
from urllib3.exceptions import NewConnectionError

RETRY_STATUS = (429, 502, 503, 504)

# Seconds before the second and third attempts. Their number is the retry
# limit.
WAITS = (2, 8)

# Longest a 429 may hold the run, whatever retry_after asks for.
MAX_WAIT = 10

# No attempt starts later than this many seconds after the first one did. A
# connect timeout applies to each of the host's addresses in turn, so counting
# attempts alone would not bound the time: crossings has five minutes in all.
BUDGET = 30

# Set once a post has used up its retries. Never cleared: every component is a
# short process, volume_spike included, whose poll loop is in its workflow.
gave_up = False


def never_sent(e):
    """Whether this exception proves the request did not leave the machine.

    requests raises the same ConnectionError for a refused connection and for
    one dropped while waiting for the reply. Only the cause tells them apart.
    """
    if isinstance(e, requests.ConnectTimeout):
        return True
    cause = e.args[0] if e.args else None
    return isinstance(getattr(cause, "reason", None), NewConnectionError)


def retry_after(r, default):
    """Seconds a 429 asks for, from the body or else the header, capped."""
    try:
        asked = r.json()["retry_after"]
    except (ValueError, KeyError, TypeError):
        asked = r.headers.get("Retry-After")
    try:
        return min(max(float(asked), 0), MAX_WAIT)
    except (TypeError, ValueError):
        return default


def send(url, **kwargs):
    """requests.post(url, **kwargs), with the retries described above.

    `files` must hold bytes rather than an open file, which a first attempt
    would leave at its end.
    """
    global gave_up
    started = time.monotonic()
    for wait in (() if gave_up else WAITS) + (None,):
        r = error = None
        try:
            r = requests.post(url, **kwargs)
        except requests.RequestException as e:
            if not never_sent(e):
                raise
            error, why = e, type(e).__name__
        else:
            if r.status_code not in RETRY_STATUS:
                return r
            why = f"HTTP {r.status_code}"
            if r.status_code == 429 and wait is not None:
                wait = retry_after(r, wait)
        if wait is None or time.monotonic() - started + wait > BUDGET:
            gave_up = True
            if error:
                raise error
            return r
        # Never the URL: it holds the webhook's token.
        print(f"  webhook {why}, retrying in {wait:g}s")
        time.sleep(wait)
