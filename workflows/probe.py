"""A ⟳ step's watch: a cheap read-only command the step's agent sets (crew tool `watch`) and Crew runs every
WATCH_EVERY minutes instead of waking the agent. The agent wakes only when the output matches `done` (the goal) or
`fail` (something to fix, such as a failed CI run), or, with no `fail` set, when the output changes. A PR that takes two
days to merge costs a few turns, not one every half hour. Watch runs don't count as the step's checks; the watch lasts
as long as those checks would (checks × every minutes), then the agent gets a last look."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import threading
import time

# Crew runs these unattended, outside the agent's permission rules: read-only subcommands only.
READS = {
    "gh": (("pr", "view"), ("pr", "checks"), ("pr", "list"), ("pr", "status"), ("run", "view"), ("run", "list"), ("api",)),
    "az": (("pipelines", "runs", "list"), ("pipelines", "runs", "show"), ("pipelines", "build", "list"),
           ("pipelines", "build", "show"), ("repos", "pr", "show"), ("repos", "pr", "list"), ("boards", "work-item", "show")),
    "git": (("log",), ("ls-remote",), ("rev-parse",), ("merge-base",)),
}
WRITE_FLAGS = {"-X", "--method", "-f", "-F", "--field", "--raw-field", "--input"}  # gh api writes with these
AZ_UNSAFE = re.compile(r'[%^&|<>"!`\x00-\x1f]')  # az is a .cmd file on Windows: cmd.exe would read these
OPS = set(";&|<>")  # shell operators: refused only outside quotes, since a jq filter's | is just an argument
OUT_MAX, TIMEOUT = 1500, 60
ERRS = 3  # a watch command failing this many runs in a row wakes its agent: it can't tell done from fail
WATCH_EVERY = 2  # minutes between watch runs: cheap, no model, so CI results arrive quickly


def parse(cmd: str) -> tuple[str | None, list[str]]:
    """(error, argv) for a watch command; no shell, so no pipes: use gh's --jq or az's --query to trim the output."""
    cmd = " ".join(str(cmd or "").split())
    if not cmd:
        return "give a command", []
    try:
        argv = shlex.split(cmd)
        lex = shlex.shlex(cmd, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        bare = [w for w in lex if w and set(w) <= OPS]
    except ValueError as e:
        return f"cannot read the command: {e}", []
    if bare:
        return "one command, no pipes or redirects outside quotes: trim with gh --jq or az --query", []
    tool, rest = argv[0], argv[1:]
    words = [w for w in rest if not w.startswith("-")]
    if tool not in READS or not any(tuple(words[:len(p)]) == p for p in READS[tool]):
        return "read-only commands only: " + "; ".join(f"{t} {' '.join(p)}" for t, ps in READS.items() for p in ps), []
    if WRITE_FLAGS & {w.split("=")[0] for w in rest}:
        return "gh api is read-only here: no -X/--method/-f/-F/--input", []
    if tool == "az" and any(AZ_UNSAFE.search(a) for a in rest):
        return "az runs through cmd.exe on Windows: no quotes or % ^ & | < > ! in its arguments", []
    return None, argv


def run(argv: list[str], cwd) -> tuple[str, bool]:
    """(output, ok). A failing command's error text is its output: it still wakes the agent when it changes."""
    exe = shutil.which(argv[0])
    if not exe:
        return f"{argv[0]} not found", False
    try:
        try:  # the wheel's package, or a clone run as python server.py
            from ..triggers.azure import argv as az_argv
        except ImportError:
            from triggers.azure import argv as az_argv
        r = subprocess.run(az_argv(exe, argv[1:]) if argv[0] == "az" else [exe, *argv[1:]], cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=TIMEOUT, stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0)
    except subprocess.TimeoutExpired:
        return f"timed out after {TIMEOUT} s", False
    except OSError as e:
        return f"could not start: {e}", False
    out = (r.stdout if not r.returncode else (r.stderr or r.stdout)).strip()
    return out[:OUT_MAX * 4], not r.returncode


SEEN_MAX = 300  # failing items a watch remembers


def items(out: str) -> list[str]:
    """A watch's output as separate items, so a new failure is told from one already seen whatever else changed
    around it: the string values of JSON output (gh --jq, az -o json), else its lines."""
    try:
        data = json.loads(out)
    except ValueError:
        return [x.strip() for x in out.splitlines() if x.strip()]
    found, todo = [], [data]
    while todo:
        x = todo.pop()
        if isinstance(x, dict):
            todo += list(x.values())
        elif isinstance(x, list):
            todo += x
        elif x is not None:
            found.append(str(x))
    return found


def digest(out: str) -> str:
    return hashlib.sha1(out.encode("utf-8", "replace")).hexdigest()


def order_clash(rx: str, out: str) -> str | None:
    """Why pattern rx can never match out, when it names JSON keys ("status": … "result": …) in an order out doesn't
    have them in. az and gh print the keys of a --query object alphabetically, whatever order the query names them."""
    keys = list(dict.fromkeys(re.findall(r'"(\w+)"\s*:', rx or "")))
    if len(keys) < 2:
        return None
    pos = [out.find(f'"{k}"') for k in keys]
    if min(pos) < 0 or pos == sorted(pos):
        return None
    have = [k for _, k in sorted(zip(pos, keys))]
    return (f"it expects the keys in the order {', '.join(keys)}, but the output has {', '.join(have)} (az and gh "
            "print them alphabetically). Match each one on its own, e.g. (?=[\\s\\S]*\"status\": \"completed\")"
            "(?=[\\s\\S]*\"result\": \"succeeded\")")


def set_watch(crew, p: dict) -> dict:
    """Crew tool `watch`: the running agent puts a command on its ⟳ step; an empty command removes it."""
    src = crew._src(p)  # the lane that called
    t = crew._task(src["task"]) if src and src.get("task") else None
    if not t and src and src["status"] == "running":  # a turn you started on its waiting step: a message, Address review
        t = next((x for x in (crew._task(src.get("addressing")), crew._task(src.get("last_task")))
                  if x and x["col"] in ("backlog", "doing") and x.get("who") == src["name"] and x.get("wait")), None)
    if not t or t["col"] not in ("doing", "backlog") or not crew._until_step(t):
        return {"error": "watch works on a ⟳ (check until done) workflow step you are running now"}
    w = t.setdefault("wait", {"checks": 0})
    if not str(p.get("command") or "").strip():
        w.pop("probe", None)
        return {"ok": True, "note": "watch removed: Crew wakes you on the step's schedule again"}
    err, argv = parse(p["command"])
    done, fail = (str(p.get(k) or "").strip()[:200] for k in ("done", "fail"))
    for k, rx in (("done", done), ("fail", fail)):
        if not err and rx:
            try:
                re.compile(rx)
            except re.error as e:
                err = f"{k}: not a regular expression ({e})"
    if err:
        return {"error": err}
    old = w.get("probe") or {}
    w["probe"] = {"cmd": shlex.join(argv), "done": done, "fail": fail, "since": old.get("since") or time.time()}
    for k in ("failed", "failed_items"):  # the failures the agent already saw do not wake it again
        if old.get(k):
            w["probe"][k] = old[k]
    crew._note_pipes(t, w["probe"]["cmd"])
    from . import insights
    insights.bump(crew, "watches")
    crew.event("wait", f"👁 {src['name']} watches #{t['id']}: {w['probe']['cmd'][:120]}", src["name"])
    crew.touch()
    wakes = [x for x in ("matches done" if done else "", "matches fail with a new failure" if fail else "",
                         "" if fail else "changes") if x]
    return {"ok": True, "note": f"Crew runs it every {WATCH_EVERY} min and wakes you only when its output "
                                + " or ".join(wakes) + ". The patterns are searched in the output as printed: az and gh "
                                "print a --query object's keys alphabetically, so don't rely on key order. End your "
                                "turn with a short status."}


def tick(crew) -> None:
    """Start due watches (dispatcher thread, every second). Each runs in its own thread, outside the lock."""
    with crew.lock:
        from . import fixes
        fixes.tick(crew)
        due = [t for t in crew.tasks if (t["col"] == "backlog" or t["col"] == "review" and (t.get("wait") or {}).get("blocked"))
               and (w := t.get("wait") or {}).get("probe")
               and not w.get("wake") and not w.get("fixing") and time.time() - w.get("probing", 0) > TIMEOUT * 2
               and w.get("next", 0) <= time.time() and not t.get("hold")]
        for t in due:
            t["wait"]["probing"] = time.time()  # a stamp, so a restart mid-run cannot leave it stuck
    for t in due:
        threading.Thread(target=_probe, args=(crew, t), daemon=True).start()


def _probe(crew, t: dict) -> None:
    pr = t["wait"]["probe"]
    out, ok = run(shlex.split(pr["cmd"]), crew.project)
    with crew.lock:
        w = t.get("wait") or {}
        w.pop("probing", None)
        parked = t["col"] == "review" and w.get("blocked")
        if w.get("probe") is not pr or t["col"] != "backlog" and not parked or w.get("fixing"):
            return  # replaced or moved while it ran, or handed to a pipeline fix meanwhile
        step = crew._until_step(t)
        if not step:
            return
        h, first = digest(out), "seen" not in pr
        hit = bool(pr["done"] and re.search(pr["done"], out))
        from . import insights
        insights.bump(crew, "watch_checks")  # a check that cost no tokens
        if parked:  # blocked, over to a person: only reaching the goal wakes the agent again
            pr.update(seen=h, ran=time.time(), out=out[:OUT_MAX])
            if hit:
                insights.bump(crew, "watch_wakes")
                w.pop("blocked")
                w.update(wake="done matched", next=0)
                t["col"] = "backlog"
                crew.event("wait", f"👁 #{t['id']}: done matched while blocked · waking {t.get('who') or 'its agent'}", t.get("who"))
            else:
                w["next"] = time.time() + WATCH_EVERY * 60
            crew.touch()
            return
        # Only a failing item it hasn't seen wakes the agent: a failure it already saw doesn't come back because a field
        # next to it changed, and a review repeating what it answered (Copilot's "no new comments") isn't new
        failing = {i for i in items(out) if re.search(pr["fail"], i)} if pr.get("fail") else set()
        if "failed_items" not in pr and pr.get("failed") == h:
            pr["failed_items"] = sorted(failing)  # a watch from before items: what it last woke on counts as seen
        seen = set(pr.get("failed_items") or [])
        failed = bool(failing - seen)
        if failed and first and "failed" not in pr:  # set at the end of the agent's turn: what fails now, it just saw
            pr["failed"], pr["failed_items"], failed = h, sorted(failing)[-SEEN_MAX:], False
        changed = not first and h != pr["seen"] and not pr.get("fail")  # with a fail pattern, progress alone wakes nobody
        over = time.time() - pr.setdefault("since", time.time()) >= step["checks"] * step["every"] * 60
        pr.update(seen=h, ran=time.time(), out=out[:OUT_MAX])
        w["watched"] = w.get("watched", 0) + 1
        if failed:
            pr["failed"], pr["failed_items"] = h, sorted(seen | failing)[-SEEN_MAX:]
        pr["errs"] = 0 if ok or hit or failed else pr.get("errs", 0) + 1
        broken = pr["errs"] == ERRS  # once: the agent fixes its watch, or says why the error is fine
        clash = None if hit or failed or pr.get("clash") else next(
            (f"its {k} pattern can never match: {why}" for k in ("done", "fail") if (why := order_clash(pr.get(k), out))), None)
        if clash:  # once: the agent fixes its pattern (a watch that can't match would only wait out its checks)
            pr["clash"] = clash
        if hit or failed or changed or over or broken or clash:
            w.update(wake=("done matched" if hit else "failed" if failed else "output changed" if changed else
                           "the watch command fails" if broken else clash or "last check"), next=0)
            if over and not hit:
                w["checks"] = max(w.get("checks", 0), step["checks"] - 1)  # this look is the last one, then a person takes over
            insights.bump(crew, "watch_wakes")
            crew.event("wait", f"👁 #{t['id']}: {w['wake']} · waking {t.get('who') or 'its agent'}", t.get("who"))
        else:
            w["next"] = time.time() + WATCH_EVERY * 60
    crew.touch()
