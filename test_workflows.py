#!/usr/bin/env python3
"""A persist loop must survive one failed `git fetch`. Reads files only.

Every state-saving workflow retries a rejected push five times, and for a long
time the fetch at the top of that loop was bare. Under `bash -e` it ended the
step on the first network fault, after the post had gone out, so the next run
posted the same thing again. In a function called from `if !` the same mistake
is spelled `|| return 1`.

Mutation: put the bare `git fetch` back in any one workflow.
"""

import re
import sys
from pathlib import Path

WORKFLOWS = Path(__file__).parent / ".github" / "workflows"

# These two loops are being fixed on other branches. Once both have merged,
# empty this set: nothing about either workflow makes the guard unnecessary.
EXEMPT = {"monitor.yml", "digest.yml"}

GUARD = re.compile(r"if ! git fetch\b[^|&;]*; then$")

PASS, FAIL = "PASS", "FAIL"
results = []


def check(name, ok, detail=""):
    results.append((PASS if ok else FAIL, name))
    print(f"  [{PASS if ok else FAIL}] {name}" + (f" - {detail}" if detail else ""))


def block(lines, start, end):
    """The lines after `start` up to `end` at the same indent."""
    indent = re.match(r" *", lines[start])[0]
    for i in range(start + 1, len(lines)):
        if lines[i] == indent + end:
            return lines[start + 1:i]
    return lines[start + 1:]


def persist_loops(text):
    """The body of each `for` loop that pushes."""
    lines = text.splitlines()
    bodies = [block(lines, i, "done") for i, l in enumerate(lines)
              if re.match(r" *for .*; do$", l)]
    return [b for b in bodies if any("git push" in l for l in b)]


def unguarded(body):
    """Each fetch in a loop body whose failure does not reach the next pass."""
    bad = []
    for i, l in enumerate(body):
        if l.lstrip().startswith("#") or "git fetch" not in l:
            continue
        inner = [x.strip() for x in block(body, i, "fi")]
        if not (GUARD.match(l.strip()) and inner and inner[-1] == "continue"
                and any(x.startswith("sleep ") for x in inner)
                and not any(re.search(r"\b(exit|return|break)\b", x)
                            for x in inner)):
            bad.append(l.strip())
    return bad


def main():
    print("THE SCAN CAN SEE THE FAULT")
    loop = ("  for attempt in 1 2 3; do\n%s\n    if git push; then\n"
            "      exit 0\n    fi\n  done\n")
    good = ("    if ! git fetch -q origin x; then\n      sleep 3\n"
            "      continue\n    fi")
    for name, fetch, want in (
            ("a guarded fetch passes", good, 0),
            ("a bare one is caught", "    git fetch -q origin x", 1),
            ("so is `|| return 1`", "    git fetch -q origin x || return 1", 1),
            ("so is a guard that gives up",
             good.replace("continue", "exit 1"), 1),
            ("so is one that does not wait",
             good.replace("      sleep 3\n", ""), 1)):
        found = [unguarded(b) for b in persist_loops(loop % fetch)]
        check(name, len(found) == 1 and len(found[0]) == want, str(found))

    print("\nEVERY WORKFLOW THAT PUSHES")
    scanned = 0
    for path in sorted(WORKFLOWS.glob("*.yml")):
        text = path.read_text(encoding="utf-8")
        code = [l for l in text.splitlines() if not l.lstrip().startswith("#")]
        if not any("git push" in l for l in code):
            continue
        loops = persist_loops(text)
        bad = [f for b in loops for f in unguarded(b)]
        if path.name in EXEMPT:
            print(f"  [----] {path.name} is exempt"
                  + ("" if bad else ", and no longer needs to be"))
            continue
        scanned += 1
        # A push outside any loop this can parse would otherwise pass unread.
        pushes = sum("git push" in l for l in code)
        inside = sum("git push" in l for b in loops for l in b)
        check(f"{path.name} retries a failed fetch",
              inside == pushes and not bad
              and all(any("git fetch" in l for l in b) for b in loops),
              "; ".join(bad))
    check("the scan found workflows to read", scanned > 0, str(scanned))

    bad = sum(1 for r, _ in results if r == FAIL)
    print(f"\n{len(results) - bad}/{len(results)} checks passed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
