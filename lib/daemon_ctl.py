"""Client side of the decision-pack daemon: ensure, ensure_bg, monitor and the internal HTTP calls.

Modelled on Todo Watch's daemon/cli.py (ensure under a lock, newer daemon wins and is never downgraded, spawned
detached with start_new_session, no launchd: `ensure` on demand is the whole keep-alive).
"""
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import store  # noqa: E402

PLUGIN = HERE.parent
DEFAULT_PORT = 47851
PORT_RANGE = list(range(47851, 47861))
START_WAIT_S = 5.0


def version() -> str:
    v = os.environ.get("DP_DAEMON_VERSION")  # tests start an "older" or "newer" daemon with this
    if v:
        return v
    try:
        return json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text()).get("version") or "0.0.0"
    except (OSError, ValueError):
        return "0.0.0"


def vkey(v) -> tuple:
    out = []
    for part in str(v or "").replace("+", ".").replace("-", ".").split(".")[:3]:
        out.append(int(part) if part.isdigit() else -1)
    while len(out) < 3:
        out.append(-1)
    return tuple(out)


def current_enough(h, want) -> bool:
    """A running daemon is kept unless it is strictly older. Newer wins, never downgrade."""
    return bool(h) and vkey(h.get("version")) >= vkey(want)


def read_daemon():
    return store.read_json(store.state_path("daemon.json"))


def url_of(d) -> str:
    return f"http://127.0.0.1:{d['port']}"


def request(d, method, path, body=None, timeout=3.0):
    """An /internal or /health call with the daemon's bearer token. Returns the parsed JSON, or raises."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url_of(d) + path, data=data, method=method)
    req.add_header("Authorization", "Bearer " + (d.get("token") or ""))
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    return json.loads(raw or b"{}")


def health(d=None, timeout=1.0):
    d = d if d is not None else read_daemon()
    if not d or not d.get("port"):
        return None
    try:
        h = request(d, "GET", "/health", timeout=timeout)
    except (OSError, ValueError, urllib.error.URLError):
        return None
    return h if h.get("ok") else None


def pid_alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, TypeError):
        return False


def wait_exit(pid, seconds) -> bool:
    end = time.time() + seconds
    while time.time() < end:
        if not pid_alive(pid):
            return True
        time.sleep(0.05)
    return not pid_alive(pid)


def is_daemon(pid) -> bool:
    """Never signal a recycled pid: only a process running our dpd.py."""
    try:
        cmd = subprocess.run(["ps", "-o", "command=", "-p", str(int(pid))], capture_output=True, text=True,
                             timeout=2).stdout
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False
    return "dpd.py" in cmd and "serve" in cmd


def spawn():
    if os.environ.get("DP_NO_DAEMON"):  # tests and scripted runs: never start a background process
        return None
    log = open(store.state_path("daemon.log"), "a")
    keep = ("DECISION_PACK_HOME", "DP_", "XDG_CONFIG_HOME", "HOME", "PATH", "LANG", "TZ")
    env = {k: v for k, v in os.environ.items() if k.startswith(keep)}
    p = subprocess.Popen([sys.executable, "-I", str(HERE / "dpd.py"), "serve"], stdin=subprocess.DEVNULL,
                         stdout=log, stderr=subprocess.STDOUT, start_new_session=True, close_fds=True, env=env)
    log.close()
    return p.pid


def ensure(quiet=False):
    """Make sure one daemon at least as new as this checkout runs. Returns its daemon.json, or None."""
    want = version()
    d = read_daemon()
    if current_enough(health(d), want):
        return d
    with open(store.state_path("daemon.lock"), "a+") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            d = read_daemon()
            h = health(d)
            if current_enough(h, want):
                return d
            if not h and d and d.get("pid") and pid_alive(d["pid"]) and is_daemon(d["pid"]):
                # stopping, or wedged: it holds the port and serve.lock. Let it finish, then stop it.
                if not wait_exit(d["pid"], 3.0):
                    try:
                        os.kill(int(d["pid"]), signal.SIGTERM)
                    except OSError:
                        pass
                    wait_exit(d["pid"], 2.0)
            if h:  # strictly older: ask it to hand over, and wait until it is gone
                try:
                    request(d, "POST", "/internal/shutdown", {}, timeout=1.0)
                except Exception:
                    pass
                if not wait_exit(h.get("pid"), 5.0):
                    try:
                        os.kill(int(h["pid"]), signal.SIGTERM)
                    except (OSError, ValueError, KeyError):
                        pass
                    wait_exit(h.get("pid"), 2.0)
            spawn()
            end = time.time() + START_WAIT_S
            while time.time() < end:
                time.sleep(0.05)
                d = read_daemon()
                if current_enough(health(d, 0.5), want):
                    return d
            if not quiet:
                print(f"decision-pack: the daemon did not start; see {store.state_path('daemon.log')}", file=sys.stderr)
            return None
        finally:
            fcntl.flock(lk, fcntl.LOCK_UN)


def ensure_bg():
    """Start `decision-pack ensure --quiet` detached, for hooks that must not wait."""
    try:
        subprocess.Popen([sys.executable, "-I", str(HERE / "dp.py"), "ensure", "--quiet"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except Exception:
        pass


def notify_changed(project):
    """Best effort: tell a running daemon a pack changed, so the page updates without the 1 s poll."""
    d = read_daemon()
    if not d or not d.get("port"):
        return False
    try:
        request(d, "POST", "/internal/changed", {"project": project}, timeout=0.5)
        return True
    except Exception:
        return False


def session_id():
    """The session this process belongs to, the way Todo Watch's `tw monitor` finds it. A subagent or workflow child
    (CLAUDE_CODE_CHILD_SESSION) is not a session the user talks to: it never owns a pack and its monitor stays off,
    so answers go to the main session in the pack's cwd. DP_SESSION_ID names a session explicitly."""
    return os.environ.get("DP_SESSION_ID") or (None if is_child() else os.environ.get("CLAUDE_CODE_SESSION_ID") or None)


def is_child():
    return bool(os.environ.get("CLAUDE_CODE_CHILD_SESSION")) and not os.environ.get("DP_SESSION_ID")


def monitor(out=None, stop=None, sid=None, cwd=None, jsonl=False):
    """Per session: hold /internal/stream open and print one line per message for this session, then ack it.
    Each printed line wakes the session: the plugin monitor prints plain text, and the hooks module (which passes
    sid and cwd, and jsonl=True) reads {"id", "project", "text"} lines and submits each one as a prompt at once,
    the way Carat's listener does. Ack only after the line is out: a monitor that dies before printing leaves the
    message leased, the lease runs out, and it is delivered again. A message already printed is never printed
    again; after a lost ack only the ack is resent."""
    out = out or sys.stdout
    sid = sid or session_id()
    owner = os.environ.get("CLAUDE_PID")
    cwd = cwd or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()
    if not sid:
        print("decision-pack monitor: no main-session CLAUDE_CODE_SESSION_ID (a child session, or none); nothing to watch",
              file=sys.stderr)
        return 0
    printed = set()
    backoff = [1, 2, 5, 10]
    fails = 0
    from urllib.parse import urlencode
    while not (stop and stop.is_set()):
        if owner and not pid_alive(owner):
            return 0
        d = ensure(quiet=True)
        if not d:
            time.sleep(backoff[min(fails, 3)])
            fails += 1
            continue
        try:
            q = urlencode({"session": sid, "cwd": cwd, **({"pid": owner} if owner else {})})
            req = urllib.request.Request(f"{url_of(d)}/internal/stream?{q}")
            req.add_header("Authorization", "Bearer " + (d.get("token") or ""))
            with urllib.request.urlopen(req, timeout=60) as r:
                fails = 0
                event = None
                for raw in r:  # a ping comes every 15 s, so a dead owner is noticed within that
                    if (stop and stop.is_set()) or (owner and not pid_alive(owner)):
                        return 0
                    line = raw.decode("utf-8", "replace").rstrip("\n")
                    if line.startswith("event:"):
                        event = line[6:].strip()
                    elif line.startswith("data:") and event == "message":
                        try:
                            m = json.loads(line[5:].strip())
                        except ValueError:
                            m = {}
                        mid, text = m.get("id"), m.get("text")
                        if not mid or not text:
                            continue
                        flat = " ".join(str(text).split())
                        if jsonl:
                            # The hooks module acks it (handed, or the submit error) once the prompt is in: printing
                            # is not delivery. A lease that runs out brings it back, and the module never submits twice.
                            try:
                                print(json.dumps({"id": mid, "project": m.get("project"), "text": flat},
                                                 ensure_ascii=False), file=out, flush=True)
                            except BrokenPipeError:
                                return 0  # the module (and its session) is gone
                            continue
                        if mid not in printed:
                            print(flat, file=out, flush=True)
                            printed.add(mid)
                        for _ in range(3):
                            try:
                                request(d, "POST", "/internal/ack", {"id": mid, "via": "monitor", "session": sid}, timeout=2.0)
                                break
                            except Exception:
                                time.sleep(0.2)
                    elif line == "":
                        event = None
        except Exception as e:
            print(f"decision-pack monitor: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            time.sleep(backoff[min(fails, 3)])
            fails += 1
    return 0
