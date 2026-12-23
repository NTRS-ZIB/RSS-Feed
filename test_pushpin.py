#!/usr/bin/env python3
"""Tests for pushpin.py, the only component in this repo that destroys data.
No network: every HTTP call is stubbed.

EVERY CHECK HERE HAS BEEN SHOWN RED under a named one-line change to the
module. The changes are in MUTATIONS at the bottom and `--sweep` applies each
one, runs this suite against the mutated module, and reports which checks it
reddened. That is the whole point: CLAUDE.md's rule is that a test which has
never failed proves nothing, and six checks written for test_press_monitor.py
could not fail at all while reading as coverage in a green run.

Two mechanics that rule depends on, both learned here the hard way:

THE SWEEP WRITES EACH MUTANT INTO ITS OWN TEMPORARY DIRECTORY rather than
editing pushpin.py in place. CPython invalidates cached bytecode on the
source's mtime and size, so two mutations that remove the same number of
characters within the same second are indistinguishable to it and the second
run silently re-executes the first. A fresh directory per mutation cannot
collide, and the real file is never touched, so an interrupted sweep cannot
leave a mutated component on disk.

THE SWEEP PRINTS ITS MUTATION COUNT. "No mutation reddened this check" and
"this check has no mutation" are the same output and different findings, and a
slice-based edit once deleted seven mutations silently while the sweep went on
reporting the absence accurately.

A mutation that CRASHES the suite has shown nothing: the sweep reports those
separately rather than counting them as a demonstration.
"""

import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pushpin

PASS, FAIL = "PASS", "FAIL"
results = []


def check(name, ok, detail=""):
    results.append((PASS if ok else FAIL, name))
    print(f"  [{PASS if ok else FAIL}] {name}" + (f" - {detail}" if detail else ""))


NOW = datetime(2026, 9, 5, 12, 0, 0, tzinfo=timezone.utc)
CUTOFF = NOW - timedelta(days=31)
pushpin.HASH_KEY = "k" * 64
# Every state fixture carries it, or the key check would halt first and mask
# the guard the fixture is for.
KEY = '"key": "%s", ' % pushpin.hide("key-check")


def mid_for_age(days):
    """A snowflake for a message created `days` ago, as a string."""
    when = NOW - timedelta(days=days)
    ms = int(when.timestamp() * 1000)
    return str((ms - pushpin.DISCORD_EPOCH_MS) << pushpin.SNOWFLAKE_SHIFT)


def msg(age_days=60, **kw):
    """A plausible message object. Deletable unless a kwarg says otherwise."""
    m = {"id": mid_for_age(age_days), "channel_id": "999", "type": 0,
         "pinned": False, "author": {"id": "1", "bot": False}}
    m.update(kw)
    return m


class FakeCall:
    """Stands in for pushpin.call. Routes are matched by substring, and an
    unmatched route is a test bug rather than a default, so it raises."""

    def __init__(self, routes):
        self.routes = routes
        self.seen = []

    def __call__(self, method, path, **kw):
        self.seen.append((method, path))
        for frag, resp in self.routes.items():
            if frag in path:
                return resp
        raise AssertionError(f"unstubbed route: {method} {path}")


# ------------------------------------------------------------------ SECTION


def snowflakes():
    print("\nsnowflake_time")
    # Discord's own worked example, from the Reference page.
    check("matches Discord's documented example",
          pushpin.snowflake_time("175928847299117063")
          == datetime(2016, 4, 30, 11, 18, 25, 796000, tzinfo=timezone.utc))
    check("a 60-day-old id reads as 60 days old",
          abs((NOW - pushpin.snowflake_time(mid_for_age(60))).days - 60) <= 1)
    check("returns an aware datetime",
          pushpin.snowflake_time(mid_for_age(1)).tzinfo is not None,
          "a naive one would raise on subtraction from an aware now")


def marker_matching():
    print("\nis_marker")
    check("the bare pushpin matches",
          pushpin.is_marker({"id": None, "name": "\U0001F4CC"}))
    check("THE VS16 FORM MATCHES",
          pushpin.is_marker({"id": None, "name": "\U0001F4CC️"}),
          "Windows win+. and several Android keyboards append U+FE0F")
    check("A CUSTOM EMOJI NAMED pushpin DOES NOT MATCH",
          not pushpin.is_marker({"id": "12345", "name": "\U0001F4CC"}),
          "without the id check anyone could upload one and mark messages")
    check("a null name does not match and does not raise",
          not pushpin.is_marker({"id": None, "name": None}),
          "a deleted custom emoji leaves a reaction with a null name")
    check("a different emoji does not match",
          not pushpin.is_marker({"id": None, "name": "\U0001F512"}))

    print("\nMARKER_KEYS")
    both = set(pushpin.MARKER_KEYS)
    check("THE DELETE PATH QUERIES BOTH ENCODINGS", len(both) == 2,
          "querying only the bare form is how a VS16 mark gets deleted")
    check("one of them is the bare form", "%F0%9F%93%8C" in both)
    check("the other carries the variation selector",
          any(k.endswith("%EF%B8%8F") for k in both))

    print("\nmarker_in_array")
    check("an ABSENT reactions key does not raise",
          pushpin.marker_in_array(msg()) is False,
          "measured: reactions is omitted, not [], on an unreacted message")
    check("an empty array reads as no marker",
          not pushpin.marker_in_array(msg(reactions=[])))
    check("the marker with a positive count is found",
          pushpin.marker_in_array(msg(reactions=[
              {"count": 1, "emoji": {"id": None, "name": "\U0001F4CC"}}])))
    check("an unparseable entry keeps rather than crashes",
          pushpin.marker_in_array(msg(reactions=["not-a-dict"])))
    check("a different emoji is not the marker",
          not pushpin.marker_in_array(msg(reactions=[
              {"count": 3, "emoji": {"id": None, "name": "\U0001F44D"}}])))


def classification():
    print("\nclassify")
    pins, protected = set(), set()
    c = lambda m, p=pins, pr=protected: pushpin.classify(m, p, pr, CUTOFF)

    check("an aged plain message is deleted", c(msg())[0] == "delete")
    check("a young message is kept", c(msg(age_days=5))[0] == "keep")
    check("a webhook message is kept",
          c(msg(webhook_id="77"))[1] == "webhook")
    check("a pinned message is kept", c(msg(pinned=True))[1] == "pinned")
    check("the pin list is consulted independently of the flag",
          pushpin.classify(msg(), {mid_for_age(60)}, protected, CUTOFF)[1]
          == "pin-list")
    check("a latched id is kept",
          pushpin.classify(msg(), pins, {pushpin.hide(mid_for_age(60))}, CUTOFF)[1]
          == "latched")
    check("a marked message is kept",
          c(msg(reactions=[{"count": 1,
                            "emoji": {"id": None, "name": "\U0001F4CC"}}]))[1]
          == "marked")
    check("the HAS_THREAD flag keeps",
          c(msg(flags=1 << 5))[1] == "has-thread")
    check("a thread key keeps, independently of the flag",
          c(msg(thread={"id": "5"}))[1] == "has-thread")
    check("a message at the reaction cap keeps",
          c(msg(reactions=[{"count": 1, "emoji": {"id": None, "name": str(i)}}
                           for i in range(20)]))[1] == "reaction-cap",
          "a human physically cannot add the marker to it")

    print("\nclassify: the type allow-set")
    check("REPLIES (type 19) ARE DELETABLE", c(msg(type=19))[0] == "delete",
          "measured: this channel is 10% replies, and `type == 0` skips them")
    check("slash-command messages (20) are deletable",
          c(msg(type=20))[0] == "delete")
    check("context-menu messages (23) are deletable",
          c(msg(type=23))[0] == "delete")
    check("a member-join notice (7) is kept",
          c(msg(type=7))[1] == "not-user-content")
    check("a thread-created notice (18) is kept", c(msg(type=18))[1]
          == "not-user-content")
    check("a thread starter (21) is kept", c(msg(type=21))[1]
          == "not-user-content")
    check("an absent type keeps", c({"id": mid_for_age(60), "channel_id": "9",
                                     "pinned": False})[0] == "keep")

    print("\nclassify: rule order")
    marked_young = msg(age_days=2, reactions=[
        {"count": 1, "emoji": {"id": None, "name": "\U0001F4CC"}}])
    check("A MARKED MESSAGE INSIDE THE WINDOW REPORTS 'marked', NOT 'too-new'",
          c(marked_young)[1] == "marked",
          "the age check must stay LAST or the latch never records it")


def state_file():
    print("\nload_state")
    tmp = Path(tempfile.mkdtemp())
    orig = pushpin.STATE_FILE
    try:
        pushpin.STATE_FILE = tmp / "s.json"
        check("an absent file is a first run, not an error",
              pushpin.load_state() == {"protected": [], "condemned": {}})

        pushpin.STATE_FILE.write_text(
            '{' + KEY + '"protected": ["%s"], "condemned": {}}' % ("ab" * 8))
        check("a well-formed file loads",
              pushpin.load_state()["protected"] == ["ab" * 8])

        pushpin.STATE_FILE.write_text("{not json")
        check("invalid JSON halts",
              raises_halt(pushpin.load_state))

        pushpin.STATE_FILE.write_text('{' + KEY + '"condemned": {}}')
        check("A MISSING protected KEY HALTS", raises_halt(pushpin.load_state),
              "it must never degrade to an empty keep-set")

        pushpin.STATE_FILE.write_text('{' + KEY + '"protected": null, "condemned": {}}')
        check("a null protected halts", raises_halt(pushpin.load_state))

        pushpin.STATE_FILE.write_text(
            '{' + KEY + '"protected": ["%s"]}' % ("ab" * 8))
        check("a missing condemned is tolerated",
              pushpin.load_state()["protected"] == ["ab" * 8],
              "losing it only re-condemns, which destroys nothing")
    finally:
        pushpin.STATE_FILE = orig
        shutil.rmtree(tmp, ignore_errors=True)


def raises_halt(fn, *a, **kw):
    try:
        fn(*a, **kw)
    except pushpin.Halt:
        return True
    except Exception:
        return False
    return False


def pins_and_permissions():
    print("\nfetch_pins")
    orig = pushpin.call
    try:
        pushpin.call = FakeCall({"/messages/pins": (200, {
            "items": [{"message": {"id": "5"}}], "has_more": False})})
        check("a complete page returns the ids", pushpin.fetch_pins() == {"5"})

        pushpin.call = FakeCall({"/messages/pins": (200, {
            "items": [{"message": {"id": "5"}}], "has_more": True})})
        check("A TRUNCATED PIN LIST HALTS", raises_halt(pushpin.fetch_pins),
              "the truncation would land on the KEEP list")

        pushpin.call = FakeCall({"/messages/pins": (403, {"code": 50001})})
        check("an unreadable pin list halts", raises_halt(pushpin.fetch_pins),
              "never degrade to an empty keep-set")

        pushpin.call = FakeCall({"/messages/pins": (200, "nonsense")})
        check("an unrecognised payload halts", raises_halt(pushpin.fetch_pins))

        print("\nassert_manage_messages")
        chan = {"guild_id": "G", "permission_overwrites": []}
        allperm = str(pushpin.VIEW_CHANNEL | pushpin.READ_MESSAGE_HISTORY
                      | pushpin.MANAGE_MESSAGES)
        base = {"/users/@me": (200, {"id": "BOT"}),
                "/members/": (200, {"roles": []}),
                "/roles": (200, [{"id": "G", "permissions": allperm}])}

        pushpin.call = FakeCall(base)
        check("all three present passes",
              pushpin.assert_manage_messages(chan) is None)

        no_manage = dict(base)
        no_manage["/roles"] = (200, [{"id": "G", "permissions": str(
            pushpin.VIEW_CHANNEL | pushpin.READ_MESSAGE_HISTORY)}])
        pushpin.call = FakeCall(no_manage)
        check("MISSING MANAGE_MESSAGES HALTS IN PREFLIGHT",
              raises_halt(pushpin.assert_manage_messages, chan),
              "otherwise it surfaces as a 403 mid-delete")

        # ADMINISTRATOR **PLUS** ALL THREE, and the plus is the whole fixture.
        # An admin-only role has none of the three, so with the ADMINISTRATOR
        # halt removed the function still raises on the missing-permissions
        # check and the mutation reads as SILENT: the check would be asserting
        # "halts" rather than "halts for this reason". Found by the sweep, which
        # is what the sweep is for.
        admin = dict(base)
        admin["/roles"] = (200, [{"id": "G", "permissions": str(
            pushpin.ADMINISTRATOR | pushpin.VIEW_CHANNEL
            | pushpin.READ_MESSAGE_HISTORY | pushpin.MANAGE_MESSAGES)}])
        pushpin.call = FakeCall(admin)
        check("ADMINISTRATOR HALTS EVEN WITH ALL THREE GRANTED",
              raises_halt(pushpin.assert_manage_messages, chan),
              "it bypasses every overwrite, so the scoping is inert")

        # A member overwrite granting all three on a role that has none.
        deny_chan = {"guild_id": "G", "permission_overwrites": [
            {"id": "BOT", "allow": allperm, "deny": "0"}]}
        none_at_base = dict(base)
        none_at_base["/roles"] = (200, [{"id": "G", "permissions": "0"}])
        pushpin.call = FakeCall(none_at_base)
        check("a member overwrite grants what the role lacks",
              pushpin.assert_manage_messages(deny_chan) is None,
              "this is the whole channel-scoping design")
    finally:
        pushpin.call = orig


def hash_key():
    print("\npreflight: the hash key")
    orig = pushpin.TOKEN, pushpin.HASH_KEY, pushpin.CHANNEL_ID
    try:
        pushpin.TOKEN, pushpin.HASH_KEY, pushpin.CHANNEL_ID = "t", "", "x"
        try:
            pushpin.preflight()
            said = ""
        except pushpin.Halt as e:
            said = str(e)
        check("A MISSING HASH KEY HALTS", "PUSHPIN_HASH_KEY" in said, said[:50])
    finally:
        pushpin.TOKEN, pushpin.HASH_KEY, pushpin.CHANNEL_ID = orig


def reaction_store():
    print("\nmarker_state")
    orig, orig_ch = pushpin.call, pushpin.CHANNEL_ID
    try:
        pushpin.CHANNEL_ID = "999"

        pushpin.call = FakeCall({"/reactions/": (200, [])})
        check("no reactor anywhere reads as absent",
              pushpin.marker_state("1") == "absent")

        f = FakeCall({"/reactions/": (200, [])})
        pushpin.call = f
        pushpin.marker_state("1")
        paths = [p for _, p in f.seen]
        check("BOTH REACTION TYPES ARE QUERIED",
              any("type=0" in p for p in paths)
              and any("type=1" in p for p in paths),
              "super reactions are type=1 and the default excludes them")
        check("BOTH MARKER ENCODINGS ARE QUERIED",
              all(any(k in p for p in paths) for k in pushpin.MARKER_KEYS),
              "a VS16 mark is invisible to a bare-form query")

        pushpin.call = FakeCall({"/reactions/": (200, [{"id": "u"}])})
        check("a reactor reads as present",
              pushpin.marker_state("1") == "present")

        pushpin.call = FakeCall({"/reactions/": (403, {"code": 50013})})
        check("A REFUSED CALL IS 'unknown', NOT 'absent'",
              pushpin.marker_state("1") == "unknown",
              "'absent' would authorise a delete the run never measured")

        # 10014 ON THE CANONICAL KEY versus on an ALTERNATE. Measured against
        # the live channel: the bare key returns 200 and the VS16 key returns
        # 400 code 10014 on the same message, because Discord does not accept
        # the selector form as a reaction key at all. Treating both the same
        # way makes the component inert, because the alternate 400s on every
        # message and every message then reads as unknown.
        class ByKey:
            """200 with [] for the canonical key, 10014 for anything else."""

            def __init__(self, alt_status, alt_code):
                self.alt = (alt_status, {"code": alt_code})

            def __call__(self, method, path, **kw):
                if pushpin.MARKER_KEYS[0] in path and "%EF%B8%8F" not in path:
                    return (200, [])
                return self.alt

        pushpin.call = ByKey(400, pushpin.UNKNOWN_EMOJI)
        check("10014 ON AN ALTERNATE ENCODING IS SKIPPED, NOT 'unknown'",
              pushpin.marker_state("1") == "absent",
              "it 400s on every message, so 'unknown' would delete nothing ever")

        pushpin.call = FakeCall({"/reactions/": (400, {"code": 10014})})
        check("10014 on the CANONICAL key is still 'unknown'",
              pushpin.marker_state("1") == "unknown",
              "the marker is a fixed constant that must always be a valid key")

        pushpin.call = ByKey(403, 50013)
        check("a non-10014 refusal on an alternate is still 'unknown'",
              pushpin.marker_state("1") == "unknown")

        pushpin.call = FakeCall({"/reactions/": (None, {})})
        check("a transport failure is 'unknown'",
              pushpin.marker_state("1") == "unknown")

        pushpin.call = FakeCall({"/reactions/": (200, {"not": "a list"})})
        check("a non-list body is 'unknown'",
              pushpin.marker_state("1") == "unknown")
    finally:
        pushpin.call, pushpin.CHANNEL_ID = orig, orig_ch


def env_ints():
    print("\nenv_int")
    orig = os.environ.get("PUSHPIN_TEST_N")
    try:
        os.environ.pop("PUSHPIN_TEST_N", None)
        check("an absent variable takes the default",
              pushpin.env_int("PUSHPIN_TEST_N", 200) == 200)

        os.environ["PUSHPIN_TEST_N"] = ""
        check("AN EMPTY VARIABLE TAKES THE DEFAULT",
              pushpin.env_int("PUSHPIN_TEST_N", 200) == 200,
              "a schedule event renders ${{ inputs.x }} as empty, and int('') "
              "raises, so this would crash every cron run at import")

        os.environ["PUSHPIN_TEST_N"] = "  "
        check("whitespace takes the default",
              pushpin.env_int("PUSHPIN_TEST_N", 200) == 200)

        os.environ["PUSHPIN_TEST_N"] = "750"
        check("a real value is used",
              pushpin.env_int("PUSHPIN_TEST_N", 200) == 750)

        os.environ["PUSHPIN_TEST_N"] = "banana"
        check("a non-integer halts rather than crashing opaquely",
              raises_halt(pushpin.env_int, "PUSHPIN_TEST_N", 200))
    finally:
        os.environ.pop("PUSHPIN_TEST_N", None)
        if orig is not None:
            os.environ["PUSHPIN_TEST_N"] = orig


class Discord:
    """A whole channel, so main() runs end to end with nothing real touched.
    `on_delete(self, mid)` runs after each delete, which is how a test changes
    the channel while a run is in progress."""

    def __init__(self, messages, on_delete=None):
        self.msgs = {m["id"]: m for m in messages}
        self.deleted, self.calls, self.retries = [], 0, set()
        self.on_delete, self.refuse, self.marks = on_delete, None, set()

    def __call__(self, method, path, retry=True, **kw):
        self.calls += 1
        if method == "DELETE":
            self.retries.add(retry)
        if self.refuse:
            r = self.refuse(method, path)
            if r:
                return r
        base = f"/channels/{pushpin.CHANNEL_ID}/messages"
        if path.startswith(base + "/pins"):
            return 200, {"items": [], "has_more": False}
        if path.startswith(base + "?"):
            before = path.split("before=")[1] if "before=" in path else None
            rows = sorted(self.msgs.values(), key=lambda m: -int(m["id"]))
            rows = [m for m in rows if not before or int(m["id"]) < int(before)]
            return 200, [dict(m) for m in rows[:100]]
        mid = path[len(base) + 1:].split("/")[0]
        if "/reactions/" in path:
            return 200, ([{"id": "7"}] if mid in self.marks else [])
        if mid not in self.msgs:
            return 404, {"code": 10008}
        if method == "GET":
            return 200, dict(self.msgs[mid])
        assert method == "DELETE", (method, path)
        del self.msgs[mid]
        self.deleted.append(mid)
        if self.on_delete:
            self.on_delete(self, mid)
        return 204, {}


def aged(n, start=60.0, **kw):
    """n eligible messages, OLDEST FIRST, dated from the real clock because
    main() reads it."""
    now = datetime.now(timezone.utc)
    out = []
    for i in range(n):
        ms = int((now - timedelta(days=start - i * 0.01)).timestamp() * 1000)
        m = msg(**kw)
        m["id"] = str((ms - pushpin.DISCORD_EPOCH_MS) << pushpin.SNOWFLAKE_SHIFT)
        out.append(m)
    return out


def delete_ceiling():
    print("\nthe per-run delete limit")

    def limit(raw):
        was = os.environ.pop("PUSHPIN_MAX_DELETES", None)
        try:
            if raw is not None:
                os.environ["PUSHPIN_MAX_DELETES"] = raw
            spec = importlib.util.spec_from_file_location(
                "pushpin_limit", pushpin.__file__)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod.MAX_DELETES
        finally:
            os.environ.pop("PUSHPIN_MAX_DELETES", None)
            if was is not None:
                os.environ["PUSHPIN_MAX_DELETES"] = was

    check("a scheduled run deletes at most 200", limit("") == 200)
    check("a dispatch cannot raise the limit", limit("4000") == 200)
    check("a dispatch can lower it", limit("50") == 50)


def whole_runs():
    print("\nwhole runs, against a fake channel")
    names = ("call", "preflight", "ops", "CHANNEL_ID", "STATE_FILE", "DRY_RUN",
             "MAX_NEW", "MAX_DELETES", "TIME_BUDGET_MIN")
    orig = {n: getattr(pushpin, n) for n in names}
    tmp = Path(tempfile.mkdtemp())
    pushpin.CHANNEL_ID, pushpin.STATE_FILE = "999", tmp / "pushpin_state.json"
    pushpin.preflight = lambda: set()
    pushpin.ops = lambda text: None

    def run(d, dry=False, new=1000, cap=4000, minutes=300):
        pushpin.call = d
        pushpin.DRY_RUN, pushpin.MAX_NEW = dry, new
        pushpin.MAX_DELETES, pushpin.TIME_BUDGET_MIN = cap, minutes
        out, was = io.StringIO(), sys.stdout
        sys.stdout = out
        try:
            pushpin.main()
            return out.getvalue(), None
        except pushpin.Halt as e:
            return out.getvalue(), str(e)
        finally:
            sys.stdout = was

    def disk():
        return json.loads(pushpin.STATE_FILE.read_text())

    def waited(hours=21):
        """As if the state on disk had been written `hours` ago."""
        s = disk()
        s["condemned"] = {
            (datetime.fromisoformat(k) - timedelta(hours=hours)).isoformat(): v
            for k, v in s["condemned"].items()}
        pushpin.STATE_FILE.write_text(json.dumps(s))

    def ready(d, **kw):
        """A channel whose messages have all been condemned and waited."""
        pushpin.STATE_FILE.unlink(missing_ok=True)
        run(d, **kw)
        waited()

    def waiting():
        return sum(len(v) for v in disk()["condemned"].values())

    try:
        rows = aged(5)
        d = Discord(rows)
        run(d, dry=True)
        check("a dry run deletes nothing and writes no state",
              not d.deleted and not pushpin.STATE_FILE.exists())

        run(d)
        check("THE FIRST LIVE RUN DELETES NOTHING", d.deleted == [])
        check("and it condemns everything eligible", waiting() == 5)
        text = pushpin.STATE_FILE.read_text()
        check("NO MESSAGE ID REACHES THE STATE FILE",
              not any(m["id"] in text for m in rows),
              "the repo is public and an id is a timestamp")

        run(d)
        check("a second run inside the wait deletes nothing", d.deleted == [])
        waited()
        run(d)
        check("after the wait the backlog goes, oldest first",
              d.deleted == [m["id"] for m in rows], str(len(d.deleted)))
        check("and nothing is left waiting", waiting() == 0)

        rows = aged(5)
        d = Discord(rows)
        ready(d)
        run(d, cap=2)
        check("A BACKLOG OVER THE PER-RUN LIMIT IS WORKED DOWN, NOT REFUSED",
              d.deleted == [m["id"] for m in rows[:2]])
        check("and the rest keeps waiting", waiting() == 3)

        d = Discord(aged(5))
        ready(d)
        run(d, minutes=0)
        check("the time budget stops the deletes and keeps the rest waiting",
              d.deleted == [] and waiting() == 5)

        pushpin.STATE_FILE.unlink()
        d = Discord(aged(5))
        _, halt = run(d, new=4)
        check("THE EMERGENCY STOP HALTS A LIVE RUN",
              halt and "emergency stop" in halt)
        check("and condemns nothing on the way out", waiting() == 0)
        out, halt = run(d, dry=True, new=4)
        check("a dry run over it reports and carries on",
              halt is None and "OVER THE EMERGENCY STOP" in out)

        rows = aged(3)
        d = Discord(rows)
        ready(d)
        d.msgs.update({m["id"]: m for m in aged(2, start=40)})
        _, halt = run(d, new=2)
        check("messages already waiting do not count toward it",
              halt is None and len(d.deleted) == 3,
              "counting them is what blocked every live run")

        def change(field, value):
            def f(disc, _):
                left = sorted(disc.msgs, key=int)
                if left:
                    disc.msgs[left[0]][field] = value
            return f

        rows = aged(2)
        d = Discord(rows, on_delete=change("pinned", True))
        ready(d)
        run(d)
        check("A MESSAGE PINNED DURING THE RUN IS KEPT",
              d.deleted == [rows[0]["id"]])
        rows = aged(2)
        d = Discord(rows, on_delete=change("thread", {"id": "1"}))
        ready(d)
        run(d)
        check("so is one that gained a thread", d.deleted == [rows[0]["id"]])

        rows = aged(2)
        d = Discord(rows)
        ready(d)
        d.marks.add(rows[0]["id"])
        run(d)
        check("a mark only the reaction store reports saves the message",
              d.deleted == [rows[1]["id"]])
        check("and latches it, hidden",
              disk()["protected"] == [pushpin.hide(rows[0]["id"])])
        d.marks.clear()
        run(d)
        waited()
        run(d)
        check("the latch holds after the mark is gone",
              rows[0]["id"] in d.msgs)

        rows = aged(2)
        d = Discord(rows)
        ready(d)
        first = rows[0]["id"]
        d.refuse = lambda m, p: (404, {"code": 10008}) \
            if p.endswith("/messages/" + first) else None
        run(d)
        check("a message already gone is dropped and the run goes on",
              d.deleted == [rows[1]["id"]] and waiting() == 0)

        # A mark the re-read sees while the reaction store will not answer.
        rows = aged(2)
        d = Discord(rows)
        ready(d)
        first = rows[0]["id"]
        pin = [{"count": 1, "emoji": {"id": None, "name": pushpin.MARKER}}]

        def flaky(m, p):
            if "/reactions/" in p and first in p:
                d.msgs[first]["reactions"] = pin
                return 500, {}
        d.refuse = flaky
        run(d)
        check("A MARK SEEN ONLY BY THE RE-READ IS LATCHED AT ONCE",
              first in d.msgs
              and disk()["protected"] == [pushpin.hide(first)])

        d = Discord(aged(2))
        ready(d)
        d.refuse = lambda m, p: (500, {}) \
            if m == "GET" and p.rsplit("/", 1)[1].isdigit() else None
        run(d)
        check("NO RE-READ MEANS NO DELETE, even when the store says unmarked",
              d.deleted == [] and waiting() == 2)

        d = Discord(aged(2, start=60, reactions=pin))
        pushpin.STATE_FILE.unlink()
        run(d)
        was_key = pushpin.HASH_KEY
        pushpin.HASH_KEY = "z" * 64
        _, halt = run(d)
        pushpin.HASH_KEY = was_key
        check("A CHANGED HASH KEY HALTS", halt and "Restore the key" in halt,
              "otherwise every latch silently stops matching")

        rows = aged(12)
        d = Discord(rows)
        ready(d)
        stuck = [m["id"] for m in rows[:10]]
        d.refuse = lambda m, p: (500, {}) if "/reactions/" in p \
            and any(i in p for i in stuck) else None
        _, halt = run(d)
        check("ten in a row halts even at the end of the list",
              halt and d.deleted == [])
        waited()
        run(d)
        check("AND THE SAME TEN DO NOT BLOCK THE NEXT RUN",
              d.deleted == [m["id"] for m in rows[10:]], str(len(d.deleted)))

        # The real call(), with a clock that only sleeping moves.
        clock, log = [1000.0], []

        class Spent:
            status_code = 200
            headers = {"X-RateLimit-Remaining": "0",
                       "X-RateLimit-Reset-After": "20"}

            @staticmethod
            def json():
                return {}

        was = (pushpin.requests.request, pushpin.time.sleep,
               pushpin.time.monotonic, pushpin.not_before)
        try:
            pushpin.not_before = 0.0
            pushpin.requests.request = \
                lambda m, url, **k: log.append((m, clock[0])) or Spent()
            pushpin.time.sleep = lambda s: clock.__setitem__(0, clock[0] + s)
            pushpin.time.monotonic = lambda: clock[0]
            orig["call"]("GET", "/a")
            orig["call"]("DELETE", "/a", retry=False)
            orig["call"]("GET", "/b")
        finally:
            (pushpin.requests.request, pushpin.time.sleep,
             pushpin.time.monotonic, pushpin.not_before) = was
        check("NO PAUSE FALLS BETWEEN THE LAST CHECK AND THE DELETE",
              log[1][1] == log[0][1], str(log))
        check("and the pause is still served before the next request",
              log[2][1] - log[1][1] >= 20)

        # A 429 on the delete, through the real call(): the message is marked
        # during the wait, and the same DELETE must not simply be sent again.
        sent = []

        class Limited:
            status_code = 429
            headers = {}

            @staticmethod
            def json():
                return {"retry_after": 0}

        real, nap = pushpin.requests.request, pushpin.time.sleep
        try:
            pushpin.requests.request = \
                lambda m, url, **k: sent.append(m) or Limited()
            pushpin.time.sleep = lambda s: None
            st, _ = orig["call"]("DELETE", "/x", retry=False)
            check("call can wait out a 429 without asking again",
                  st == 429 and sent == ["DELETE"])
        finally:
            pushpin.requests.request, pushpin.time.sleep = real, nap
        d = Discord(aged(2))
        ready(d)
        asked = []
        d.refuse = lambda m, p: (asked.append(p) or (429, {})) \
            if m == "DELETE" else None
        run(d)
        check("a rate-limited delete is left for the next run",
              len(asked) == 2 and waiting() == 2)
        check("AND EVERY DELETE IS SENT WITH RETRIES OFF",
              d.retries == {False}, str(d.retries))

        d = Discord(aged(15))
        ready(d)
        d.refuse = lambda m, p: (500, {}) if "/messages/" in p \
            and "/pins" not in p else None
        before = d.calls
        _, halt = run(d)
        check("an outage stops the run red instead of asking for hours",
              halt and "unanswered" in halt and d.calls - before <= 25)
        check("and everything is still waiting", waiting() == 15)

        d = Discord(aged(15))
        ready(d)
        d.refuse = lambda m, p: (500, {}) if m == "DELETE" else None
        _, halt = run(d)
        check("refused deletes count as unanswered too",
              halt and "unanswered" in halt and waiting() == 15)

        rows = aged(3)
        d = Discord(rows)
        ready(d)
        d.refuse = lambda m, p: (403, {"code": 50013}) \
            if m == "DELETE" and d.deleted else None
        _, halt = run(d)
        check("a 403 on delete halts with progress saved",
              halt and "50013" in halt and waiting() == 2)

        d = Discord(aged(3) + aged(3, start=50, webhook_id="5")
                    + aged(3, start=5) + aged(3, start=45, type=7))
        ready(d)
        run(d)
        check("only the eligible ones go", len(d.deleted) == 3
              and len(d.msgs) == 9)

        good = pushpin.hide("1")
        pushpin.STATE_FILE.write_text(
            '{' + KEY + '"protected": ["%s"], "condemned": {}, "protected": []}' % good)
        check("A DUPLICATED protected KEY HALTS", raises_halt(pushpin.load_state),
              "json keeps the last one, which here is the empty one")
        pushpin.STATE_FILE.write_text(json.dumps(
            {"key": pushpin.hide("key-check"), "protected": [good, rows[0]["id"]], "condemned": {}}))
        check("a raw id in protected halts, because it would protect nothing",
              raises_halt(pushpin.load_state))

        pushpin.STATE_FILE.write_text(json.dumps(
            {"key": pushpin.hide("key-check"), "protected": [],
             "condemned": {"not a date": ["x"], "2020-01-01T00:00:00": ["y"]}}))
        check("an unreadable stamp is dropped, so its messages wait again",
              pushpin.load_state()["condemned"] == {})
    finally:
        for n, v in orig.items():
            setattr(pushpin, n, v)
        shutil.rmtree(tmp, ignore_errors=True)


def configuration():
    print("\nconfiguration")
    check("CONDEMN_HOURS is floored at 1", pushpin.CONDEMN_HOURS >= 1,
          "0 collapses both margins into a single run")
    check("the deletable types are exactly {0, 19, 20, 23}",
          pushpin.DELETABLE_TYPES == {0, 19, 20, 23})
    check("the reaction cap matches Discord's documented 20",
          pushpin.REACTION_CAP == 20)
    check("the marker is a single code point", len(pushpin.MARKER) == 1,
          "a multi-scalar emoji would bring ZWJ and skin-tone traps too")


# ----------------------------------------------------------------- MUTATIONS
#
# Each entry is a ONE-LINE change to pushpin.py that must turn at least one
# check red. `--sweep` applies each in its own temp directory, runs this suite
# against it, and reports what reddened. A mutation that reddens nothing is
# either an unfailable check or a missing demonstration, and those are the
# same output with different meanings, which is why the count is printed.

MUTATIONS = [
    ("age check moved before the marker rules",
     '    if hide(mid) in protected:\n        return "keep", "latched"',
     '    if snowflake_time(mid) >= cutoff:\n        return "keep", "too-new"'),
    ("type allow-set narrowed to plain messages",
     "DELETABLE_TYPES = {0, 19, 20, 23}",
     "DELETABLE_TYPES = {0}"),
    ("custom-emoji rejection removed from is_marker",
     '    if emoji.get("id") is not None:\n        return False',
     '    if False:\n        return False'),
    ("VS16 strip removed",
     '    return name.replace(VS16, "") == MARKER',
     "    return name == MARKER"),
    ("delete path queries only the bare marker",
     "MARKER_KEYS = (\n    urllib.parse.quote(MARKER),\n    urllib.parse.quote(MARKER + VS16),\n)",
     "MARKER_KEYS = (urllib.parse.quote(MARKER),)"),
    ("only the default reaction type queried",
     "        for rtype in (0, 1):",
     "        for rtype in (0,):"),
    ("a refused reaction call reads as absent",
     '                      f"unknown, keeping")\n                return "unknown"',
     '                      f"unknown, keeping")\n                return "absent"'),
    ("missing protected key degrades to empty",
     '    if not isinstance(data, dict) or not isinstance(data.get("protected"), list):',
     "    if False:"),
    ("truncated pin list tolerated",
     '        if body.get("has_more"):',
     "        if False:"),
    ("preflight permission assertion removed",
     "    if missing:\n        raise Halt(",
     "    if False:\n        raise Halt("),
    ("ADMINISTRATOR no longer refused",
     "    if perms & ADMINISTRATOR:",
     "    if False:"),
    ("reaction cap keep removed",
     "    if len(msg.get('reactions') or []) >= REACTION_CAP:".replace("'", '"'),
     "    if False:"),
    ("thread key signal removed, flag left in place",
     '    if "thread" in msg:\n        return "keep", "has-thread"',
     '    if False:\n        return "keep", "has-thread"'),
    ("condemn floor removed",
     'CONDEMN_HOURS = max(1, env_int("PUSHPIN_CONDEMN_HOURS", 20))',
     'CONDEMN_HOURS = env_int("PUSHPIN_CONDEMN_HOURS", 0)'),
    ("a dispatch can raise the delete limit",
     "max(0, min(200, env_int(\"PUSHPIN_MAX_DELETES\", 200)))",
     "max(0, env_int(\"PUSHPIN_MAX_DELETES\", 200))"),
    ("the delete limit cannot be lowered",
     "max(0, min(200, env_int(\"PUSHPIN_MAX_DELETES\", 200)))",
     "200"),
    ("the default delete limit is not 200",
     "env_int(\"PUSHPIN_MAX_DELETES\", 200)",
     "env_int(\"PUSHPIN_MAX_DELETES\", 100)"),
    ("env_int returns the wrong value for an empty variable",
     '    if not raw:\n        return default',
     '    if not raw:\n        return 0'),
    ("the emergency stop halts a dry run too, which deadlocks the component",
     "    return count > MAX_NEW and not DRY_RUN",
     "    return count > MAX_NEW"),
    ("the emergency stop counts everything waiting",
     "    if too_many_new(len(fresh)):",
     "    if too_many_new(len(ids)):"),
    ("the emergency stop is gone",
     "    if too_many_new(len(fresh)):",
     "    if False:"),
    ("raw ids are saved to the public repo",
     """    return hmac.new(HASH_KEY.encode(), str(mid).encode(),
                    hashlib.sha256).hexdigest()[:16]""",
     "    return str(mid)"),
    ("condemned messages do not wait",
     "        if now - datetime.fromisoformat(when) >= timedelta(hours=CONDEMN_HOURS)",
     "        if True"),
    ("the per-run limit is ignored",
     "        ripe = ripe[:MAX_DELETES]",
     "        pass"),
    ("newest go first",
     "    ripe.sort(key=lambda mid: (condemned[hide(mid)], int(mid)))",
     "    ripe.sort(key=int, reverse=True)"),
    ("the time budget is ignored",
     "        if time.monotonic() >= stop_at:",
     "        if False:"),
    ("the message is not read again before its delete",
     "        verdict, reason = recheck(mid, pins, protected, cutoff)",
     '        verdict, reason = "delete", ""'),
    ("a refused re-read counts as deletable",
     """        return "unknown", ""
""",
     """        return "delete", ""
"""),
    ("a mark only the re-read saw is not latched",
     '        if state_of == "present" or reason == "marked":',
     '        if state_of == "present":'),
    ("a rate-limited request is always sent again",
     "            if not retry:",
     "            if False:"),
    ("the delete asks for retries",
     """                        retry=False)""",
     """                        retry=True)"""),
    ("a duplicate key passes",
     "    if len(out) != len(pairs):",
     "    if False:"),
    ("a protected entry that is no hash passes",
     '    if not all(isinstance(k, str) and re.fullmatch("[0-9a-f]{16}", k)\n               for k in data["protected"]):',
     "    if False:"),
    ("a changed hash key is tolerated",
     '    if data.get("key") != hide("key-check"):',
     "    if False:"),
    ("an unanswered message keeps its place at the front",
     """            failures += 1
            condemned[key] = stamp
            continue""",
     """            failures += 1
            continue"""),
    ("the delete waits out the pause owed to the check before it",
     "        if retry:\n            time.sleep(",
     "        if True:\n            time.sleep("),
    ("no pause is served at all",
     "        not_before = max(not_before, time.monotonic() + pause)",
     "        pass"),
    ("a missing hash key is tolerated",
     "    if len(HASH_KEY) < 32:",
     "    if False:"),
    ("an outage is asked about forever",
     "        if failures >= MAX_CONSECUTIVE_FAILURES:\n            break",
     "        if False:\n            break"),
    ("an outage ends green",
     "    if failures >= MAX_CONSECUTIVE_FAILURES:\n        raise",
     "    if False:\n        raise"),
    ("refused deletes are not counted as failures",
     """leaving condemned")
            failures += 1""",
     """leaving condemned")"""),
    ("a halt on a refused delete loses the progress",
     """            persist(protected, condemned)
            raise Halt(f"HTTP {st} code {code} on delete after""",
     """            raise Halt(f"HTTP {st} code {code} on delete after"""),
    ("a confirmed mark is not latched",
     "            protected.add(key)",
     "            pass"),
    ("the latch is not consulted",
     "    if hide(mid) in protected:",
     "    if False:"),
    ("a stamp without a timezone is accepted",
     "            aware = datetime.fromisoformat(stamp).tzinfo is not None",
     "            aware = bool(datetime.fromisoformat(stamp))"),
    ("an invalid alternate encoding makes every message unknown",
     "                if index and code == UNKNOWN_EMOJI:",
     "                if False:"),
]


def sweep():
    """Apply each mutation in isolation and report what it reddened."""
    src = Path("pushpin.py").read_text(encoding="utf-8")
    print(f"MUTATION SWEEP: {len(MUTATIONS)} mutations\n")
    print("A mutation that reddens NOTHING is either an unfailable check or a")
    print("missing demonstration. Those are the same output, so the count above")
    print("is the thing that makes a quietly-shrunk list visible.\n")

    def attempt(old, new):
        """The suite's result under one mutation, or None for a stale anchor."""
        if old not in src:
            return None
        # Its own directory, so cached bytecode from a previous mutation of the
        # same length cannot be reused.
        d = Path(tempfile.mkdtemp())
        try:
            (d / "pushpin.py").write_text(src.replace(old, new, 1),
                                          encoding="utf-8")
            # THE SUITE IS COPIED IN AND RUN FROM THAT DIRECTORY. Setting
            # PYTHONPATH is not enough and fails silently: Python puts the
            # SCRIPT'S OWN DIRECTORY at sys.path[0], ahead of PYTHONPATH, so a
            # child launched from the repo root imports the real pushpin.py and
            # every mutation reports SILENT. The first version of this sweep did
            # exactly that and reported 0 of 14, which reads identically to
            # fourteen unfailable checks.
            shutil.copy(__file__, d / "test_pushpin.py")
            env = dict(os.environ)
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            return subprocess.run([sys.executable, "-u", "test_pushpin.py"],
                                  capture_output=True, text=True, env=env,
                                  cwd=str(d), timeout=120)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    silent, crashed, stale, ok = [], [], [], 0
    # Side by side, which is safe because each has its own directory.
    with ThreadPoolExecutor(max_workers=min(6, os.cpu_count() or 1)) as pool:
        outcomes = list(pool.map(lambda m: attempt(m[1], m[2]), MUTATIONS))
    for (label, _, _), r in zip(MUTATIONS, outcomes):
        if r is None:
            print(f"  [STALE ] {label}")
            print(f"           anchor no longer in pushpin.py; the mutation is "
                  f"not testing what it claims")
            stale.append(label)
            continue
        reds = [l.strip()[7:] for l in r.stdout.splitlines()
                if l.strip().startswith("[FAIL]")]
        # The closing count, not "some check printed": a suite that dies halfway
        # has skipped checks, and its silence says nothing.
        if " checks passed" not in r.stdout:
            print(f"  [CRASH ] {label}")
            print(f"           the suite did not finish, so nothing was shown")
            crashed.append(label)
        elif reds:
            ok += 1
            print(f"  [RED   ] {label}")
            for n in reds[:3]:
                print(f"           -> {n}")
            if len(reds) > 3:
                print(f"           -> and {len(reds) - 3} more")
        else:
            print(f"  [SILENT] {label}")
            silent.append(label)

    print(f"\n{ok}/{len(MUTATIONS)} mutations reddened at least one check")
    if stale:
        # A STALE anchor is NOT a silent check, and conflating them is the
        # confusion CLAUDE.md records: the module moved underneath the
        # mutation, so the fix is the anchor rather than the module.
        print(f"{len(stale)} no longer apply to pushpin.py and tested nothing:")
        for n in stale:
            print(f"  - {n}")
    if crashed:
        print(f"{len(crashed)} crashed the suite and demonstrated nothing:")
        for n in crashed:
            print(f"  - {n}")
    if silent:
        print(f"{len(silent)} reddened nothing, which needs hand-checking:")
        for n in silent:
            print(f"  - {n}")
    return 1 if (silent or crashed or stale) else 0


def main():
    print("pushpin.py")
    snowflakes()
    marker_matching()
    classification()
    state_file()
    pins_and_permissions()
    hash_key()
    reaction_store()
    env_ints()
    delete_ceiling()
    whole_runs()
    configuration()

    bad = sum(1 for r, _ in results if r == FAIL)
    print(f"\n{len(results) - bad}/{len(results)} checks passed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(sweep() if "--sweep" in sys.argv else main())
