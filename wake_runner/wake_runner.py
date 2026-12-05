#!/usr/bin/env python3
"""wake_runner: run each scheduled the SEO agent tool, log it, and write WAKE.json only when the SEO agent should look.

  wake_runner.py run <tool> [-- extra args]   run one job now (what the scheduler calls)
  wake_runner.py due [--now ISO]              list jobs due this minute (debug)
  wake_runner.py daemon                       userspace scheduler (this box has no cron); one instance via flock
  wake_runner.py ensure                       start the daemon in the background if it is not running (no-op otherwise)
  wake_runner.py status                       daemon state, last run and exit code per tool, WAKE.json summary
  wake_runner.py crontab                      print a standard crontab (for a box that has real cron)
  wake_runner.py ack [--all | EVENT_ID]       mark WAKE.json events handled (they stay in the file, flagged acked)
Global: --jobs FILE  --runs-dir DIR (tests use these).

Logs: _runs/<tool>/<date>.log (appended, one block per run).  State: _runs/state.json.
WAKE.json (rewritten atomically, only when a wake happens): {"updated","pending":N,"events":[{id,ts,tool,reason,exit,
  last_line,log,acked}]}. Reasons: "exit_10" (tool asked for a wake) or "repeated_exit_2" (exit 2 on 2 runs in a row;
  re-wakes again every 4th straight failure). Exit 1/timeouts count like exit 2. Tool crashes are never silent.
Exit code of `run`: 0 silent, 10 woke, 2 tool failed (not yet repeated: no wake file write).
"""
from __future__ import annotations
import argparse, fcntl, json, os, subprocess, sys, time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
TOOLS = HERE.parent
PT = ZoneInfo("America/Los_Angeles")
VENV_PY = os.environ.get("SEO_PY", sys.executable)  # interpreter that has the Google client libs
CATCHUP_HOURS = 20          # on daemon start, run a job missed within this window (box pauses overnight)


# ---------- helpers
def now(): return datetime.now(PT)
def atomic_write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp{os.getpid()}")
    tmp.write_text(text, encoding="utf-8"); os.replace(tmp, path)
def rj(path: Path, default):
    try: return json.loads(path.read_text(encoding="utf-8"))
    except Exception: return default


class Ctx:
    def __init__(self, jobs_file: Path, runs_dir: Path):
        self.jobs_file, self.runs = jobs_file, runs_dir
        self.runs.mkdir(parents=True, exist_ok=True)
        self.state_f, self.wake_f = self.runs / "state.json", self.runs / "WAKE.json"
    def jobs(self): return {j["name"]: j for j in rj(self.jobs_file, {}).get("jobs", [])}
    def state(self): return rj(self.state_f, {"tools": {}})
    def save_state(self, s): atomic_write(self.state_f, json.dumps(s, indent=1, sort_keys=True))


# ---------- cron expression
def _field(expr: str, lo: int, hi: int, dow=False) -> set:
    out = set()
    for part in expr.split(","):
        step = 1
        if "/" in part: part, st = part.split("/"); step = int(st)
        if part in ("*", ""): a, b = lo, hi
        elif "-" in part: a, b = map(int, part.split("-"))
        else: a = b = int(part)
        out |= set(range(a, b + 1, step))
    if dow: out = {0 if v == 7 else v for v in out}
    return out

def cron_match(expr: str, t: datetime) -> bool:
    mi, hr, dom, mo, dw = expr.split()
    cdow = (t.weekday() + 1) % 7   # cron: Sunday=0
    dom_star, dow_star = dom == "*", dw == "*"
    dm, wm = t.day in _field(dom, 1, 31), cdow in _field(dw, 0, 7, True)
    day_ok = (dm and wm) if (dom_star or dow_star) else (dm or wm)   # standard cron OR semantics when both restricted
    return t.minute in _field(mi, 0, 59) and t.hour in _field(hr, 0, 23) and t.month in _field(mo, 1, 12) and day_ok

def last_scheduled(expr: str, t: datetime, hours: int):
    """Most recent minute <= t (within `hours`) matching expr, else None."""
    cur = t.replace(second=0, microsecond=0)
    for _ in range(hours * 60):
        if cron_match(expr, cur): return cur
        cur -= timedelta(minutes=1)
    return None


def next_scheduled(expr: str, t: datetime, days: int = 40):
    cur = t.replace(second=0, microsecond=0) + timedelta(minutes=1)
    for _ in range(days * 1440):
        if cron_match(expr, cur): return cur
        cur += timedelta(minutes=1)
    return None


# ---------- run one job
def build_cmd(job, extra):
    py = VENV_PY if job.get("py") == "venv" else sys.executable
    script = job["script"]
    script = script if os.path.isabs(script) else str(TOOLS / script)
    return [py, script] + list(job.get("args", [])) + list(extra)

def run_job(ctx: Ctx, name: str, extra=()) -> int:
    jobs = ctx.jobs()
    if name not in jobs:
        print(f"ERROR: unknown tool {name!r}; known: {', '.join(jobs)}", file=sys.stderr); return 2
    job = jobs[name]; t0 = now(); cmd = build_cmd(job, extra)
    logd = ctx.runs / name; logd.mkdir(parents=True, exist_ok=True)
    log = logd / f"{t0.date()}.log"
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=job.get("timeout_s", 1800), cwd=str(Path(cmd[1]).parent))
        code, out, err = p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired as e:
        code, out, err = 1, (e.stdout or b"").decode() if isinstance(e.stdout, bytes) else (e.stdout or ""), "TIMEOUT"
    except Exception as e:
        code, out, err = 1, "", f"could not start: {e}"
    lines = [l for l in out.splitlines() if l.strip()]
    last = lines[-1][:600] if lines else ""
    if code in (0, 10) and not (last.startswith("WAKE:") or last.startswith("SILENT:")):
        # contract broken: treat as an error so it is never silently lost
        err += f"\n[wake_runner] last stdout line lacks WAKE:/SILENT: prefix (exit {code})"; code = 1
    secs = round((now() - t0).total_seconds(), 1)
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(f"===== {t0.isoformat(timespec='seconds')} {name} exit={code} secs={secs}\n$ {' '.join(cmd)}\n{out}\n")
        if err.strip(): fh.write(f"--- stderr\n{err[-4000:]}\n")
    st = ctx.state(); ts = st["tools"].setdefault(name, {})
    ts.update(last_run=t0.isoformat(timespec="seconds"), last_exit=code, last_line=last, last_secs=secs, log=str(log))
    ts["fail_streak"] = (ts.get("fail_streak", 0) + 1) if code not in (0, 10) else 0
    ts["runs"] = ts.get("runs", 0) + 1
    reason = None
    if code == 10: reason = "exit_10"
    elif code not in (0, 10) and ts["fail_streak"] >= 2 and (ts["fail_streak"] - 2) % 2 == 0: reason = "repeated_exit_2"  # 2nd, 4th, 6th...
    if reason:
        w = rj(ctx.wake_f, {"events": []})
        ev = {"id": f"{t0.strftime('%Y%m%dT%H%M%S')}-{name}", "ts": t0.isoformat(timespec="seconds"), "tool": name, "reason": reason,
              "exit": code, "last_line": last or (err.strip().splitlines() or [""])[-1][:300], "log": str(log), "acked": False}
        w["events"] = (w.get("events", []) + [ev])[-100:]
        w["pending"] = sum(1 for e in w["events"] if not e.get("acked")); w["updated"] = t0.isoformat(timespec="seconds")
        atomic_write(ctx.wake_f, json.dumps(w, indent=1))
        ts["last_wake"] = ev["id"]
    ctx.save_state(st)
    print(f"{'WAKE' if reason else 'SILENT'}: {name} exit={code} ({reason or 'no wake'}) {last[:200]}")
    return 10 if reason else (0 if code in (0, 10) else 2)


# ---------- scheduler
def due_now(ctx: Ctx, t: datetime): return [n for n, j in ctx.jobs().items() if j.get("cron") and cron_match(j["cron"], t)]

def pidfile(ctx): return ctx.runs / "daemon.pid"

def daemon(ctx: Ctx):
    lockf = open(ctx.runs / "daemon.lock", "w")
    try: fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError: print("SILENT: daemon already running"); return 0
    pidfile(ctx).write_text(str(os.getpid()))
    def beat(msg=""): atomic_write(ctx.runs / "daemon.json", json.dumps({"pid": os.getpid(), "heartbeat": now().isoformat(timespec="seconds"), "note": msg}))
    beat("started")
    # catch-up: jobs whose last scheduled minute (<= CATCHUP_HOURS ago) has no run since then
    st = ctx.state()
    for n, j in ctx.jobs().items():
        if not j.get("cron"): continue
        ls = last_scheduled(j["cron"], now(), CATCHUP_HOURS)
        lr = st["tools"].get(n, {}).get("last_run")
        if ls and (not lr or datetime.fromisoformat(lr) < ls):
            print(f"{now():%F %T} catch-up {n} (scheduled {ls:%F %R})", flush=True); run_job(ctx, n)
    last_min = now().replace(second=0, microsecond=0)
    while True:
        time.sleep(max(1, 60 - now().second + 1))
        cur = now().replace(second=0, microsecond=0)
        t = last_min + timedelta(minutes=1)
        while t <= cur:                       # also covers minutes skipped by a box pause < CATCHUP window
            for n in due_now(ctx, t):
                print(f"{now():%F %T} run {n}", flush=True)
                subprocess.Popen([sys.executable, __file__, "--jobs", str(ctx.jobs_file), "--runs-dir", str(ctx.runs), "run", n],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            t += timedelta(minutes=1)
        last_min = cur; beat()

def ensure(ctx: Ctx):
    d = rj(ctx.runs / "daemon.json", {})
    try:
        if d.get("pid") and os.path.exists(f"/proc/{d['pid']}") and (now() - datetime.fromisoformat(d["heartbeat"])).total_seconds() < 150:
            print(f"SILENT: daemon up pid {d['pid']}"); return 0
    except Exception: pass
    log = open(ctx.runs / "daemon.log", "a")
    subprocess.Popen([sys.executable, __file__, "--jobs", str(ctx.jobs_file), "--runs-dir", str(ctx.runs), "daemon"],
                     stdout=log, stderr=log, stdin=subprocess.DEVNULL, start_new_session=True)
    time.sleep(2); d = rj(ctx.runs / "daemon.json", {})
    print(f"SILENT: daemon start requested; pid {d.get('pid')}"); return 0

def status(ctx: Ctx):
    d = rj(ctx.runs / "daemon.json", {}); alive = bool(d.get("pid")) and os.path.exists(f"/proc/{d.get('pid')}")
    age = None
    if d.get("heartbeat"): age = round((now() - datetime.fromisoformat(d["heartbeat"])).total_seconds())
    print(f"daemon: pid={d.get('pid')} alive={alive} heartbeat_age_s={age}")
    st = ctx.state()["tools"]
    for n, j in ctx.jobs().items():
        s = st.get(n, {})
        nx = next_scheduled(j["cron"], now()) if j.get("cron") else None
        print(f"  {n:26s} cron='{j.get('cron','')}' next={nx:%a %Y-%m-%d %H:%M} local last_run={s.get('last_run','never')} exit={s.get('last_exit','-')} streak={s.get('fail_streak',0)}" if nx else f"  {n:26s} no schedule last_run={s.get('last_run','never')}")
    w = rj(ctx.wake_f, {}); print(f"WAKE.json: pending={w.get('pending', 0)} events={len(w.get('events', []))}")
    return 0

def ack(ctx: Ctx, which):
    w = rj(ctx.wake_f, None)
    if not w: print("SILENT: no WAKE.json"); return 0
    for e in w["events"]:
        if which == "--all" or e["id"] == which: e["acked"] = True
    w["pending"] = sum(1 for e in w["events"] if not e.get("acked")); w["updated"] = now().isoformat(timespec="seconds")
    atomic_write(ctx.wake_f, json.dumps(w, indent=1)); print(f"SILENT: acked; pending={w['pending']}"); return 0

def crontab_text(ctx: Ctx):
    lines = ["CRON_TZ=America/Los_Angeles", "SHELL=/bin/bash"]
    for n, j in ctx.jobs().items():
        if j.get("cron"): lines.append(f"{j['cron']} {sys.executable} {HERE/'wake_runner.py'} run {n}")
    return "\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--jobs", default=str(HERE / "jobs.json")); ap.add_argument("--runs-dir", default=str(TOOLS / "_runs"))
    ap.add_argument("cmd", choices=["run", "due", "daemon", "ensure", "status", "crontab", "ack"]); ap.add_argument("rest", nargs=argparse.REMAINDER)
    a = ap.parse_args(); ctx = Ctx(Path(a.jobs), Path(a.runs_dir)); rest = [r for r in a.rest if r != "--"]
    if a.cmd == "run":
        if not rest: print("ERROR: run needs a tool name", file=sys.stderr); return 2
        return run_job(ctx, rest[0], rest[1:])
    if a.cmd == "due":
        t = datetime.fromisoformat(rest[0]).astimezone(PT) if rest else now(); print("\n".join(due_now(ctx, t))); return 0
    if a.cmd == "daemon": return daemon(ctx)
    if a.cmd == "ensure": return ensure(ctx)
    if a.cmd == "status": return status(ctx)
    if a.cmd == "crontab": print(crontab_text(ctx), end=""); return 0
    if a.cmd == "ack": return ack(ctx, rest[0] if rest else "--all")

if __name__ == "__main__":
    sys.exit(main())
