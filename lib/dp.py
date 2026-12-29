#!/usr/bin/env python3
"""decision-pack: build, lint, seed and read back decision packs.

One pack per project at <home>/<project>/pack.json (home: $DECISION_PACK_HOME, the config file, or
~/.decision-pack; see config() below). The local daemon (dpd.py, started by `decision-pack ensure`) serves each
pack at http://127.0.0.1:47851/p/<project>/; the page's answers land in <project>/store/responses and reach the
session through the plugin monitor. This script builds and lints packs, reads answers back (`sync`), records
them, and keeps the answer log (<home>/decisions.jsonl). `export-artifact` is the rare claude.ai share.

Run `decision-pack <command> --help` for each command. SPEC.md is the source of truth.
"""
import argparse
import datetime as dt
import glob
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import schema  # noqa: E402
import store  # noqa: E402

PLUGIN = HERE.parent
TEMPLATE = PLUGIN / "assets" / "pack.html"
VENDOR = HERE / "vendor"
TEMPLATE_VERSION = "0.1.0"
USER_SOURCES = ("page", "todo-watch", "chat", "comment", "default")
RESOLVE_STATUSES = ("decided", "dropped")
CLOSED_STATUSES = ("decided", "defaulted", "dropped")  # counted as closed (moot cards are counted nowhere)
UI_KINDS = ("real_ui", "mock", "pair")
# Shots made by us, where blank canvas carries no meaning: trim them. A real UI shot keeps its spacing, and a
# chart keeps its axes (cutting rows would change bar lengths).
TRIM_KINDS = ("mock", "pair", "diagram", "fact_strip")
UI_GATES = ("checkout", "pricing", "new_visual", "sign_in")
MAX_SHOT = 600 * 1024
BATCH_WRITES = 50
BATCH_BYTES = 1024 * 1024 - 16 * 1024  # leave room for the envelope
OK_WORDS = {"ok", "okay", "k", "yes", "yep", "yeah", "sure", "nice", "looks good", "lgtm", "ship it",
            "go", "go ahead", "do it", "sounds good", "all good", "approved", "take all my picks"}
NO_WORDS = {"no", "nope", "nah", "don't", "dont"}
STOP = {"the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "from", "with", "is", "it", "be", "at",
        "this", "that", "we", "i", "you", "my", "our", "do", "does", "should", "would", "can", "now", "later",
        "how", "many", "one", "not", "its", "own", "also", "are", "was", "has", "have", "any", "all", "each", "per",
        "out", "into", "than", "then", "them", "they", "their", "what", "when", "which", "who", "why", "will", "but"}


# ---------- paths and io ----------

# ---------- config ----------
#
# Every setting resolves in this order: environment variable, config file, built-in default.
# Config file: ${XDG_CONFIG_HOME:-~/.config}/decision-pack/config.json, for example
#   {"home": "~/decision-packs", "timezone": "Europe/Berlin",
#    "ledger_path": "~/notes/decisions-ledger.md", "memory_dir": "~/notes/memory",
#    "transcripts_dir": "~/.claude/projects/<project-folder>", "todo_watch_bin": "/usr/local/bin/tw"}
# Optional integrations (ledger, memory, transcripts, Todo Watch) are off when unset.

def config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base).expanduser() / "decision-pack" / "config.json"


def config() -> dict:
    try:
        data = json.loads(config_path().read_text())
    except FileNotFoundError:
        return {}
    except ValueError as e:
        die(f"bad JSON in {config_path()}: {e}")
    return data if isinstance(data, dict) else {}


def setting(env, key, default=None):
    v = os.environ.get(env) or config().get(key) or default
    return v if v not in ("", None) else None


def opt_path(env, key):
    v = setting(env, key)
    return Path(os.path.expandvars(str(v))).expanduser() if v else None


# ---------- paths and io ----------

def root() -> Path:
    return opt_path("DECISION_PACK_HOME", "home") or Path.home() / ".decision-pack"


def pack_homes():
    """Every home packs may live in, active one first: the active home, the configured `home`, and
    ~/.decision-pack (where packs land when a session ran without the config or with another
    $DECISION_PACK_HOME). `poll`, `status` and the SessionStart hook read all of them."""
    configured = config().get("home")
    homes = (root(), Path(os.path.expandvars(configured)).expanduser() if configured else None,
             Path.home() / ".decision-pack")
    return list(dict.fromkeys(h for h in homes if h))


def pack_dir(project: str) -> Path:
    """The folder of an existing pack in any home, else a new one in the active home."""
    for h in pack_homes():
        if (h / project / "pack.json").exists():
            return h / project
    return root() / project


def pack_path(project: str) -> Path:
    return pack_dir(project) / "pack.json"


def log_path(home=None) -> Path:
    """The answer log of one home (default: the active one). record() writes to the pack's own home;
    read_log() reads every home, so a pack found outside the active home keeps its history."""
    return (home or root()) / "decisions.jsonl"


def registry_path(home=None) -> Path:
    return (home or root()) / "registry.json"


def memory_dir():
    """Folder of markdown notes `check` searches; None when unset."""
    return opt_path("DP_MEMORY_DIR", "memory_dir")


def ledger_path():
    """Standing-rules file `check` searches and answers append to; None when unset."""
    return opt_path("DP_LEDGER", "ledger_path")


def transcripts_dir():
    """Claude Code transcript folder (*.jsonl) `check` searches; None when unset."""
    return opt_path("DP_TRANSCRIPTS_DIR", "transcripts_dir")


def migrate(obj):
    """Rename legacy `*_ct` time-label keys to `*_local` in place (older packs and log rows)."""
    if isinstance(obj, dict):
        for k in [k for k in obj if k.endswith("_ct")]:
            v = obj.pop(k)
            obj.setdefault(k[:-3] + "_local", v)
        for v in obj.values():
            migrate(v)
    elif isinstance(obj, list):
        for v in obj:
            migrate(v)
    return obj


def read_json(p, default=None):
    try:
        return json.loads(Path(p).read_text())
    except FileNotFoundError:
        return default


def write_json(p, data):
    store.write_json_atomic(p, data)


def load_pack(project):
    pack = migrate(read_json(pack_path(project)))
    if pack is None:
        die(f"no pack at {pack_path(project)} (run: decision-pack init {project} --title '...')")
    return pack


def save_pack(pack, notify=True):
    """Every pack.json write goes through here: atomic, under the pack's lock (the daemon takes it too). A pack on
    the local server then pokes the daemon, so open pages update at once instead of on its next 1 s check."""
    pdir = pack_dir(pack["project"])
    with store.pack_lock(pdir):
        write_json(pdir / "pack.json", pack)
    if notify and pack.get("local"):
        import daemon_ctl
        daemon_ctl.notify_changed(pack["project"])


def read_log():
    rows = []
    for home in pack_homes():
        try:
            lines = log_path(home).read_text().splitlines()
        except FileNotFoundError:
            continue
        for line in lines:
            if line.strip():
                try:
                    rows.append(migrate(json.loads(line)))
                except ValueError:
                    pass
    return rows


def die(msg, code=1):
    print(msg, file=sys.stderr)
    sys.exit(code)


# ---------- time ----------

def local_zone():
    """The configured IANA zone (config `timezone` or $DP_TIMEZONE), else the system's local zone."""
    from zoneinfo import ZoneInfo
    name = setting("DP_TIMEZONE", "timezone")
    if name:
        try:
            return ZoneInfo(name)
        except Exception:
            die(f"unknown timezone {name!r} (use an IANA name such as America/New_York)")
    name = os.environ.get("TZ", "").lstrip(":")
    if not name:
        try:
            link = os.path.realpath("/etc/localtime")
            name = link.split("zoneinfo/", 1)[1] if "zoneinfo/" in link else ""
        except OSError:
            name = ""
    if name:
        try:
            return ZoneInfo(name)
        except Exception:
            pass
    return dt.datetime.now().astimezone().tzinfo


def zone_name():
    z = local_zone()
    return getattr(z, "key", None)


def now_utc():
    v = os.environ.get("DP_NOW")
    return parse_iso(v) if v else dt.datetime.now(dt.timezone.utc)


def parse_iso(s):
    if not s:
        return None
    s = s.strip().replace("Z", "+00:00")
    d = dt.datetime.fromisoformat(s)
    return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)


def iso(d):
    return d.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _local(value):
    d = parse_iso(value) if isinstance(value, str) else value
    return d.astimezone(local_zone())


def clock(d):
    """'5:00 PM CST' for an aware local datetime."""
    return f"{d.hour % 12 or 12}:{d.minute:02d} {'AM' if d.hour < 12 else 'PM'} {d.tzname()}"


def fmt_local(value):
    """'2026-11-18T23:00:00Z' -> 'Wed Nov 18 5:00 PM CST' in the configured zone."""
    d = _local(value)
    return f"{d:%a %b} {d.day} {clock(d)}"


def date_local(value):
    d = _local(value)
    return f"{d:%b} {d.day}, {d.year}"


# ---------- pack helpers ----------

def decisions(pack):
    return sorted(pack.get("decisions") or [], key=lambda d: (d.get("order", 0), d.get("id", "")))


def find(pack, did):
    for d in pack.get("decisions") or []:
        if d.get("id") == did:
            return d
    die(f"no decision {did} in pack {pack.get('project')}")


def option(d, key):
    for o in d.get("options") or []:
        if o.get("key") == key:
            return o
    return None


def recommended(d):
    rec = [o for o in d.get("options") or [] if o.get("recommended")]
    return rec[0] if len(rec) == 1 else None


def all_shots(d):
    out = list(d.get("shots") or [])
    for o in d.get("options") or []:
        out += o.get("shots") or []
    return out


def pack_shots(pack):
    out = []
    for d in pack.get("decisions") or []:
        out += [(d.get("id"), s) for s in all_shots(d)]
    for f in pack.get("fyi") or []:
        if f.get("shot"):
            out.append(("fyi", f["shot"]))
    return out


def defaultable(d):
    return d.get("door") == "two_way" and (d.get("gate") or "none") == "none"


def norm(s):
    return re.sub(r"[^a-z0-9 ]+", " ", (s or "").lower()).split()


# ---------- check (history search) ----------

def stems(topic):
    out = []
    for w in norm(topic):
        if w in STOP or len(w) < 3:
            continue
        out.append(w[:5] if len(w) > 5 else w)
    return list(dict.fromkeys(out))


def line_score(text, st):
    low = text.lower()
    hit = sum(1 for s in st if re.search(r"\b" + re.escape(s), low))
    return hit


def needed(st):
    return len(st) if len(st) <= 3 else math.ceil(0.75 * len(st))


DATE_RES = [
    (re.compile(r"\((\d{4}-\d{2}-\d{2})\)"), "%Y-%m-%d"),
    (re.compile(r"\(([A-Z][a-z]{2})\.? (\d{1,2}), (\d{4})\)"), None),
]


def ledger_date(line):
    m = DATE_RES[0][0].search(line)
    if m:
        return m.group(1)
    m = DATE_RES[1][0].search(line)
    if m:
        return f"{m.group(1)} {m.group(2)}, {m.group(3)}"
    return None


def snippet(text, st, width=240):
    low = text.lower()
    pos = min([low.find(s) for s in st if low.find(s) >= 0] or [0])
    start = max(0, pos - 60)
    s = " ".join(text[start:start + width].split())
    return ("..." if start else "") + s + ("..." if start + width < len(text) else "")


def quotes_in(text):
    return [q for q in re.findall(r"[\"“]([^\"”]{8,240})[\"”]", text)]


def search_log(st, skip=None, body=True):
    """Log rows matched on question, bluf, choice and outcome, plus the user's note unless body=False."""
    keys = ("question", "bluf", "choice_label", "outcome") + (("words",) if body else ())
    hits = []
    for r in read_log():
        if skip and (r.get("project"), r.get("id")) == skip:
            continue
        text = " ".join(str(r.get(k) or "") for k in keys)
        if line_score(text, st) >= needed(st):
            hits.append({"source": "decisions.jsonl", "path": str(log_path()), "date_local": r.get("answered_at_local"),
                         "words": r.get("words") or r.get("choice_label"), "text": r.get("question"),
                         "id": r.get("id"), "project": r.get("project"), "choice_key": r.get("choice_key")})
    return hits


def search_ledger(st):
    hits = []
    if not ledger_path():
        return hits
    try:
        lines = ledger_path().read_text().splitlines()
    except FileNotFoundError:
        return hits
    for ln in lines:
        if ln.startswith("- ") and line_score(ln, st) >= needed(st):
            q = quotes_in(ln)
            hits.append({"source": "ledger", "path": str(ledger_path()), "date_local": ledger_date(ln),
                         "words": " / ".join(q) if q else None, "text": snippet(ln[2:], st)})
    return hits


def search_memory(st):
    hits = []
    md = memory_dir()
    if not md:
        return hits
    lp = ledger_path()
    skip = {"MEMORY.md"} | ({lp.name} if lp else set())
    for p in sorted(md.glob("*.md")):
        if p.name in skip:
            continue
        try:
            text = p.read_text()
        except OSError:
            continue
        m = re.search(r"modified:\s*(\S+)", text)
        when = None
        if m:
            try:
                when = date_local(m.group(1))
            except ValueError:
                when = None
        for ln in text.splitlines():
            if line_score(ln, st) >= needed(st):
                q = quotes_in(text)
                hits.append({"source": "memory", "path": str(p), "date_local": when,
                             "words": " / ".join(q[:2]) if q else None, "text": snippet(ln, st)})
                break
    return hits


def user_text(obj):
    if obj.get("type") != "user" or obj.get("isMeta") or obj.get("isSidechain") or obj.get("isCompactSummary"):
        return None
    msg = obj.get("message") or {}
    if msg.get("role") != "user":
        return None
    c = msg.get("content")
    if isinstance(c, list):
        if any(isinstance(x, dict) and x.get("type") == "tool_result" for x in c):
            return None
        c = " ".join(x.get("text", "") for x in c if isinstance(x, dict) and x.get("type") == "text")
    if not isinstance(c, str):
        return None
    c = c.strip()
    if not c or c.startswith("<") or c.startswith("This session is being continued") or c.startswith("["):
        return None
    if "<teammate-message" in c or "<task-notification" in c or "sent a message:" in c[:200]:
        return None
    return c


USER_LINE = re.compile(r'"type":\s*"user"')


def search_transcripts(st, days):
    hits = []
    tdir = transcripts_dir()
    if not tdir:
        return hits
    since = now_utc() - dt.timedelta(days=days)
    files = [p for p in tdir.glob("*.jsonl") if dt.datetime.fromtimestamp(p.stat().st_mtime, dt.timezone.utc) >= since]
    if not files or not st:
        return hits
    rare = max(st, key=len)
    lines = []
    rg = shutil.which("rg")
    if rg:
        r = subprocess.run([rg, "-i", "-N", "--no-filename", "-F", rare] + [str(f) for f in files],
                           capture_output=True, text=True, errors="replace")
        lines = [ln for ln in r.stdout.splitlines() if USER_LINE.search(ln)]
    else:
        for f in files:
            with open(f, errors="replace") as fh:
                lines += [ln for ln in fh if rare in ln.lower() and USER_LINE.search(ln)]
    seen = set()
    for ln in lines:
        try:
            obj = json.loads(ln)
        except ValueError:
            continue
        text = user_text(obj)
        if not text or line_score(text, st) < needed(st):
            continue
        ts = parse_iso(obj.get("timestamp")) if obj.get("timestamp") else None
        if ts and ts < since:
            continue
        key = text[:120]
        if key in seen:
            continue
        seen.add(key)
        hits.append({"source": "transcript", "path": str(tdir / ((obj.get("sessionId") or "?") + ".jsonl")),
                     "date_local": fmt_local(ts) if ts else None, "words": snippet(text, st), "text": None, "_ts": ts})
    hits.sort(key=lambda h: h.get("_ts") or dt.datetime.min.replace(tzinfo=dt.timezone.utc), reverse=True)
    for h in hits:
        h.pop("_ts", None)
    return hits[:15]


BODY_KEYS = ("title", "bluf", "details_md", "context_md", "cost_of_wait", "impact", "unknowns")


def card_body(d):
    """The words a card asked: title and body (bluf, details, context and the brief fields)."""
    parts = [str(d.get(k) or "") for k in BODY_KEYS]
    ctx = d.get("context")
    if isinstance(ctx, str):
        parts.append(ctx)
    elif isinstance(ctx, dict):
        parts += [str(v) for v in ctx.values() if isinstance(v, (str, int, float))]
    return " ".join(p for p in parts if p)


def outcome_text(d):
    """What was decided: the outcome label, its result text, the user's note and the chosen option's words."""
    o = d.get("outcome") or {}
    parts = [o.get("label"), o.get("result"), o.get("read_from")]
    opt = option(d, o.get("choice_key")) if o.get("choice_key") else None
    if opt:
        parts += [opt.get("button"), opt.get("result")]
    return " ".join(str(x) for x in parts if x)


def search_packs(st, skip=None, body=True):
    """Closed cards (decided, defaulted, dropped) in every pack of every home, matched on title, body and outcome
    (body=False: title, bluf and outcome only, for matching one card's title against another's question).
    An answer can live only in a pack.json (a card the session resolved), so the log alone misses it."""
    hits = []
    for home, pk in homed_packs():
        for d in pk.get("decisions") or []:
            if not isinstance(d, dict) or d.get("status") not in CLOSED_STATUSES:
                continue
            if skip and (pk["project"], d.get("id")) == skip:
                continue
            asked = card_body(d) if body else f"{d.get('title') or ''} {d.get('bluf') or ''}"
            if line_score(asked + " " + outcome_text(d), st) < needed(st):
                continue
            o = d.get("outcome") or {}
            words = o.get("label") or d.get("status")
            if o.get("result") and o.get("result") != words:
                words = f"{words}: {o['result']}"
            hits.append({"source": "pack", "path": str(home / pk["project"] / "pack.json"),
                         "date_local": o.get("decided_at_local"), "words": words,
                         "text": f"{pk['project']} {d.get('id')} ({d.get('status')}): {d.get('title')}",
                         "id": d.get("id"), "project": pk["project"], "choice_key": o.get("choice_key")})
    return hits


def answer_hits(st, skip=None, body=True):
    """Recorded answers only: closed cards in packs, log rows (minus the cards the packs already gave) and
    ledger rules. `skip` is (project, id) of the card being checked, so it never matches itself."""
    packs = search_packs(st, skip, body)
    in_packs = {(h["project"], h["id"]) for h in packs}
    log = [h for h in search_log(st, skip, body) if (h.get("project"), h.get("id")) not in in_packs]
    return packs + log + search_ledger(st)


def check(topic, days=21, transcripts=True, skip=None):
    st = stems(topic)
    hits = answer_hits(st, skip) + search_memory(st)
    if transcripts:
        hits += search_transcripts(st, days)
    searched = [str(log_path())] + [f"{h}/*/pack.json (closed cards)" for h in pack_homes()]
    if ledger_path():
        searched.append(str(ledger_path()))
    if memory_dir():
        searched.append(str(memory_dir()) + "/*.md")
    if transcripts and transcripts_dir():
        searched.append(f"{transcripts_dir()}/*.jsonl (user turns, {days} days)")
    return {"topic": topic, "stems": st, "searched": searched, "hits": hits}


def prior_answers(project, d):
    """Earlier answers on this card's topic (its title, and history_check.topic when set): what `add` and `lint`
    refuse a card on. A card the user let through with --override-history (history_check.override_at) has none."""
    hc = d.get("history_check") if isinstance(d.get("history_check"), dict) else {}
    if hc.get("override_at"):
        return []
    out, seen = [], set()
    # The title is matched against other cards' questions (title, bluf, outcome); the topic words the session gave
    # `check` (history_check.topic) against their whole body, as `check` does.
    for topic, body in ((d.get("title"), False), (hc.get("topic"), True)):
        st = stems(topic or "")
        if not st:
            continue
        for h in answer_hits(st, (project, d.get("id")), body):
            key = (h["source"], h.get("project"), h.get("id"), h.get("text"))
            if key not in seen:
                seen.add(key)
                out.append(h)
    return out


def hit_line(h):
    where = f"{h['project']} {h['id']}" if h.get("project") and h.get("id") else h["path"]
    what = h.get("words") or ""
    q = h.get("text")
    return f"[{h['source']}] {where}, {h.get('date_local') or 'no date'}: {what}" + (f" | {q}" if q and q != what else "")


def history_errors(pack):
    """One lint error per open card that asks something already answered."""
    errs = []
    for d in pack.get("decisions") or []:
        if not isinstance(d, dict) or not is_open(d):
            continue
        hits = prior_answers(pack.get("project", ""), d)
        if hits:
            errs.append(f"{d.get('id', '?')}: already answered on this topic, do not ask again: "
                        + "; ".join(hit_line(h) for h in hits[:3])
                        + ". Act on that answer and drop the card, or, if a new fact makes the question new, "
                          "re-add it with --override-history")
    return errs


def exact_log_hit(d, project):
    want = norm(d.get("title"))
    for r in read_log():
        if r.get("project") == project and r.get("id") == d.get("id"):
            continue
        if norm(r.get("question")) == want:
            return r
    return None


# ---------- lint ----------

ID_IN_TITLE = re.compile(r"(#\d+|\bPR\b|\b[A-Z]{2,}-\d+\b|\b\w+\.(py|tsx?|jsx?|json|png|html|md|css|yml|yaml)\b)")
BANNED_NOTE = re.compile(r"(\bPR\b|#\d+|\bv\d+\b|\b[A-Z]{2,}-\d+\b|\b\w+\.(py|tsx?|jsx?|json|png|html|md|css|yml|yaml)\b|"
                         r"\b[\w-]+/[\w./-]+\b)")
UPDATE_TEXT = re.compile(r"(?i)(\bupdate:|\bwas/now\b|\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\w*\.? \d{1,2} update\b)")
TWO_ASKS = re.compile(r"(?i)\b(and|then)\b\s+(turn|add|ship|merge|create|rerun|run|fix|start|make|switch|send|delete|remove)\b")
TEXT_FIELDS = ("title", "bluf", "cost_of_wait", "impact", "unknowns")
LOCAL_URL_RE = re.compile(r"^https?://(127\.0\.0\.1|localhost):478\d\d/")


# Word caps on the brief, so a card can be read from the first screen (card-rules.md).
WHY_BULLETS, WHY_BULLET_WORDS, BRIEF_WORDS = 3, 14, 20
BULLET = re.compile(r"^([-*\u2022]|\d+[.)])\s+")
MD_HEADING = re.compile(r"^(?:#{1,4}\s+(.+?)|(?=.*[A-Z]{3})([A-Z][A-Z0-9 '\u2019&/()-]{2,40}))\s*:?$")


def words(text):
    """Words as a reader sees them (and as the page test counts them): whitespace tokens with a letter or digit."""
    return len([t for t in re.sub(r"[*`_#>]", " ", text or "").split() if re.search(r"\w", t)])


def brief_parts(d):
    """The card's brief as {why, today, after, risk}: from context fields, or from context_md headings.
    Keep the heading and key rules in step with isHeading/ctxBlock/ctxKind in assets/pack.html."""
    c = d.get("context")
    if isinstance(c, dict):
        return {k: c.get(f) or "" for k, f in (("why", "why_here"), ("today", "today"), ("after", "after"), ("risk", "risk"))}
    out, key = {}, None
    for line in (d.get("context_md") or "").split("\n"):
        m = MD_HEADING.match(line.strip())
        if m:
            label = (m.group(1) or m.group(2)).strip().lower()
            key = ("why" if label.startswith("why") else "today" if re.match(r"(today|now|before)\b", label)
                   else "after" if re.match(r"(after|if yes|with (my pick|a))\b", label)
                   else "risk" if label.startswith("risk") else None)
            if key in out:
                key = None  # the page shows a second WHY... section as its own row; the cap is on the first
            continue
        if key:
            out[key] = (out.get(key, "") + "\n" + line).strip()
    return out


def why_items(text):
    """The why's bullets; a why with no bullets counts each line as one item."""
    lines = [l.strip() for l in (text or "").split("\n") if l.strip()]
    bullets = [l[BULLET.match(l).end():] for l in lines if BULLET.match(l)]
    return bullets or lines


def lint_brief(did, d):
    """Over-cap brief lines, each naming the exact text to cut."""
    errs, parts = [], brief_parts(d)
    items = why_items(parts.get("why"))
    if len(items) > WHY_BULLETS:
        errs.append(f"{did}: why has {len(items)} bullets (max {WHY_BULLETS}); cut: {items[WHY_BULLETS]!r}")
    for i, x in enumerate(items[:WHY_BULLETS], 1):
        if (n := words(x)) > WHY_BULLET_WORDS:
            errs.append(f"{did}: why bullet {i} is {n} words (max {WHY_BULLET_WORDS}); cut: {x!r}")
    for k in ("today", "after", "risk"):
        if (n := words(parts.get(k))) > BRIEF_WORDS:
            errs.append(f"{did}: {k} is {n} words (max {BRIEF_WORDS}); cut: {parts[k].strip()!r}")
    return errs


# ---------- the card face (card-rules.md sections 1-8) ----------
# The face is what shows before "More detail": the question, who changes, the example, the answers, my pick and what
# happens if he does nothing. Every face check runs on these fields only; context, impact, unknowns and details_md are
# detail and are not scanned for jargon. On a new-face card (schema.is_face) a failed face check is an error that
# --force never skips; on an older card it is a warning until the card is rewritten.

FACE_FIELDS = ("title", "who", "example", "bluf", "if_nothing")
JARGON_FILE = HERE / "jargon.json"
SUFFIX = r"(?:s|es|ed|d|ing)?"
NOUN_ONLY = {"main": r"\b(?:on|to|the)\s+main\b(?!\s+(?:page|menu|thing|reason|idea|road|street|part|point|goal|one|way)\b)",
             "model": r"\b(?:on|to|the)\s+models?\b"}
CODE_TOKEN = re.compile(
    r"(`[^`]+`|\b[a-z][a-z0-9]*_[a-z0-9_]+\b|\b[a-z]+[A-Z][A-Za-z0-9]*\b|\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b|https?://\S+|"
    r"\bwww\.\S+|\b[\w-]+/[\w-]+/[\w./-]+|\b\w+\.(?:py|tsx?|jsx?|json|png|html|md|css|ya?ml|sql|sh)\b|#\d+|"
    r"\b[A-Z]{2,}-\d+\b|\bv\d+(?:\.\d+)*\b|\b\d+\.\d+\.\d+\b|->|=>)")
CARD_REF = re.compile(r"(\b[A-Z]{1,4}-\d+[a-z]?\b|\bcard \d+\b)")
TITLE_LABEL = re.compile(r"^[^?]{1,40}:\s")
RANK_RE = re.compile(r"(?i)\brank \d+")
PROCESS_RE = re.compile(r"(?i)\b(lint|waive[sd]?|warnings?|review found|before you review|outside the agreed files|"
                        r"files in scope|close it|it merged|already shipped|rank \d+|cut it\?|which order|rebase)\b")
BAD_BUTTONS = {"as built", "as is", "go", "option a", "option b", "option c", "ok", "okay", "leave as is", "yes", "no"}
OUTCOME_VERBS = re.compile(r"(?i)\b(see|sees|seen|get|gets|pay|pays|paid|wait|waits|show|shows|shown|stay|stays|keep|keeps|"
                           r"lose|loses|can|cannot|can't|is charged|are charged|goes live|go live|turns? on|turns? off|"
                           r"opens?|closes?|stops?|starts?|receives?|spend|spends|costs?|launch(?:es)?|pass(?:es)?|"
                           r"learn|learns|review|reviews|buy|buys|sends?|sent|ends?|holds?|marked|counts?|refund(?:s|ed)?)\b")
PROCESS_VERBS = re.compile(r"(?i)\b(merge|relabel|re-score|rescore|retune|rerun|re-run|waive|rebase|backfill)\b")
PIPELINE_WORDS = re.compile(r"(?i)\b(build|builds|waits on|stays red|gate|ships|preview|nothing ships|card build|wire in)\b")
SUBJECT_WORDS = re.compile(r"(?i)(\$\d|\b(buyers?|shoppers?|partners?|staff|approvers?|listings?|deals?|you|emails?|"
                           r"checkout|cart|price|customers?|people|users?|team)\b)")
I_RECOMMEND = re.compile(r"(?i)^\s*i recommend\s+[ABC]\b")
MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
PAST_DATE = re.compile(r"(?i)\b(after|by|before|until|on|from)\s+(?:(?:mon|tue|wed|thu|fri|sat|sun)\w*,?\s+)?"
                       r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\w*\.?\s+(\d{1,2})\b")
DAY_WORDS = re.compile(r"(?i)\b(today|tonight|tomorrow|monday|tuesday|wednesday|thursday|friday|saturday|sunday)(?:'s)?\b")
STALE_HOURS, NOTE_HOURS = 72, 24
TITLE_WORDS, WHO_WORDS, EXAMPLE_WORDS, BLUF_WORDS, IF_NOTHING_WORDS = 12, 25, 30, 25, 25
SENTENCE_WORDS, AVG_WORDS, MAX_GRADE = 20, 14, 8
PACK_WARN, PACK_MAX = 7, 10


def jargon_terms(pack=None):
    """{term: plain-word suggestion}: lib/jargon.json, the pack's glossary_banned and ~/.config/decision-pack/jargon.txt
    (one term per line, optional ' = suggestion')."""
    terms = dict(read_json(JARGON_FILE, {}) or {})
    extra = (pack or {}).get("glossary_banned") or []
    if isinstance(extra, dict):
        terms.update({str(k).lower(): str(v) for k, v in extra.items()})
    else:
        terms.update({str(k).lower(): "a plain word" for k in extra})
    p = config_path().parent / "jargon.txt"
    try:
        for line in p.read_text().splitlines():
            line = line.split("#", 1)[0].strip()
            if line:
                k, _, v = line.partition("=")
                terms[k.strip().lower()] = v.strip() or "a plain word"
    except OSError:
        pass
    return terms


def jargon_hits(text, terms):
    out = []
    for term, tip in terms.items():
        if term in NOUN_ONLY:
            rx = NOUN_ONLY[term]
        else:
            body = r"\s+".join(re.escape(w) for w in term.split())
            rx = r"(?<![\w-])" + body + (SUFFIX if " " not in term else "") + r"(?![\w-])"
        m = re.search(rx, text or "", re.I)
        if m:
            out.append((m.group(0), tip))
    return out


def face_texts(d):
    """[(field name, text)] for every face field of a card."""
    out = [(k, d.get(k) or "") for k in FACE_FIELDS]
    for o in d.get("options") or []:
        out.append((f"answer {o.get('key')} button", o.get("button") or ""))
        out.append((f"answer {o.get('key')} result", o.get("result") or ""))
    return [(k, v) for k, v in out if v]


def sentences(text):
    return [s for s in re.split(r"(?<=[.!?])\s+", (text or "").strip()) if words(s)]


def syllables(word):
    w = re.sub(r"[^a-z]", "", word.lower())
    if not w:
        return 0
    n = len(re.findall(r"[aeiouy]+", w))
    if w.endswith("e") and not w.endswith(("le", "ee")) and n > 1:
        n -= 1
    return max(1, n)


def fk_grade(text):
    ss = sentences(text)
    ws = [t for t in re.findall(r"[A-Za-z']+", text or "")]
    if not ss or not ws:
        return 0.0
    return 0.39 * len(ws) / len(ss) + 11.8 * sum(syllables(w) for w in ws) / len(ws) - 15.59


def word_set(text):
    return {w for w in re.findall(r"[a-z0-9$']+", (text or "").lower()) if w not in STOP}


def checked_local_day(d):
    ca = parse_iso(d.get("checked_at")) if d.get("checked_at") else None
    return _local(ca).date() if ca else None


def past_dates(text, now):
    """Month-day dates after 'after', 'by', 'before', 'until', 'on' or 'from' that are already past."""
    today = _local(now).date()
    out = []
    for m in PAST_DATE.finditer(text or ""):
        mon, day = MONTHS.index(m.group(2).lower()[:3]) + 1, int(m.group(3))
        try:
            when = dt.date(today.year, mon, day)
        except ValueError:
            continue
        if (when - today).days > 180:
            when = when.replace(year=today.year - 1)
        if when < today:
            out.append(m.group(0))
    return out


def lint_face(d, pack=None, now=None):
    """Face errors for one card (card-rules.md). Each names the field and what to write instead."""
    now = now or now_utc()
    did, errs = d.get("id", "?"), []
    terms = jargon_terms(pack)
    face = face_texts(d)
    title = (d.get("title") or "").strip()
    # REQUIRED_FACE
    need = ["who", "example", "why_you", "checked_at"] + ([] if d.get("default_key") else ["if_nothing"])
    for k in need:
        if not (d.get(k) or "").strip():
            errs.append(f"{did}: add {k} (card-rules.md section 3); the page shows no answers without it")
    # JARGON, CODE_TOKEN, CARD_REF
    for field, text in face:
        for hit, tip in jargon_hits(text, terms):
            errs.append(f"{did}: {field} uses {hit!r} (write {tip})")
        m = CODE_TOKEN.search(text)
        if m:
            errs.append(f"{did}: {field} holds code or an ID ({m.group(0)!r}); move it to details_md")
        for m in CARD_REF.finditer(text):
            if m.group(0) != did or field != "title":
                errs.append(f"{did}: {field} names another card ({m.group(0)!r}); a card must stand alone")
                break
    # TITLE_SHAPE
    if title:
        if title.count("?") != 1 or not title.endswith("?"):
            errs.append(f"{did}: the question needs exactly one '?', at the end")
        if (n := words(title)) > TITLE_WORDS:
            errs.append(f"{did}: the question is {n} words (max {TITLE_WORDS})")
        if TITLE_LABEL.match(title):
            errs.append(f"{did}: the question starts with a label ({title.split(':')[0]!r}:); start with the subject")
        if RANK_RE.search(title):
            errs.append(f"{did}: the question holds a rank ({RANK_RE.search(title).group(0)!r}); ranking is mine to decide")
        if TWO_ASKS.search(title):
            errs.append(f"{did}: the question bundles two asks ({TWO_ASKS.search(title).group(0)!r}); split it or decide one")
    # EXAMPLE_CONCRETE
    ex = (d.get("example") or "").strip()
    if ex:
        caps = [w for w in re.findall(r"\b[A-Z][a-zA-Z]+\b", ex)[1:] if w not in ("I", "With", "Today", "After", "The")]
        if not (re.search(r"\d", ex) or "$" in ex or caps):
            errs.append(f"{did}: example needs a real case: a number, a $ amount or a name")
        if (n := words(ex)) > EXAMPLE_WORDS:
            errs.append(f"{did}: example is {n} words (max {EXAMPLE_WORDS})")
    if (n := words(d.get("who"))) > WHO_WORDS:
        errs.append(f"{did}: who is {n} words (max {WHO_WORDS})")
    # WHY_YOU
    wy = d.get("why_you")
    if wy and wy not in schema.WHY_YOU:
        errs.append(f"{did}: why_you must be one of {', '.join(schema.WHY_YOU)}")
    if d.get("gate") == "checkout" and wy and wy != "checkout":
        errs.append(f"{did}: a checkout card needs why_you: checkout")
    if d.get("gate") == "pricing" and wy and wy != "price":
        errs.append(f"{did}: a pricing card needs why_you: price")
    # PROCESS_CARD
    for k in ("title", "who", "bluf"):
        m = PROCESS_RE.search(d.get(k) or "")
        if m:
            errs.append(f"{did}: looks like our own process ({m.group(0)!r}), not your call. Decide it and add it to "
                        "done_without_asking")
            break
    # OPTION_BUTTON, OPTION_RESULT_*, OPTIONS_DIFFER
    opts = d.get("options") or []
    for o in opts:
        k, b, r = o.get("key"), (o.get("button") or "").strip(), (o.get("result") or "").strip()
        nb = words(b)
        if not 2 <= nb <= 4 or len(b) > schema.BUTTON_MAX:
            errs.append(f"{did}: answer {k} button {b!r} must be 2 to 4 words, {schema.BUTTON_MAX} characters max")
        if b.lower().rstrip(".!") in BAD_BUTTONS:
            errs.append(f"{did}: answer {k} button {b!r} says nothing; name the action ('Show the number', 'Spend $310')")
        nr = words(r)
        if not 8 <= nr <= 20 or len(r) > schema.RESULT_MAX:
            errs.append(f"{did}: answer {k} result is {nr} words; write 8 to 20 words, {schema.RESULT_MAX} characters max")
        if r and not OUTCOME_VERBS.search(r):
            pv = PROCESS_VERBS.search(r)
            errs.append(f"{did}: answer {k} result says {'an engineering step (' + repr(pv.group(0)) + ')' if pv else 'no outcome'}"
                        "; say who sees, gets, pays or waits for what")
        if re.fullmatch(r"(?i)(as today|same as [abc]|nothing changes)\.?", r):
            errs.append(f"{did}: answer {k} result must say its own outcome, not {r!r}")
    for i, a in enumerate(opts):
        for b in opts[i + 1:]:
            wa, wb = word_set(a.get("result")), word_set(b.get("result"))
            if wa and wb and len(wa & wb) / min(len(wa), len(wb)) > .7:
                errs.append(f"{did}: answers {a.get('key')} and {b.get('key')} say almost the same thing; make each "
                            "outcome plain and different")
    # BLUF_NAMES_PICK
    bluf = (d.get("bluf") or "").strip()
    rec_o = recommended(d) if opts else None
    if bluf:
        if I_RECOMMEND.match(bluf):
            errs.append(f"{did}: my pick starts with 'I recommend {bluf.split()[2][:1]}'; start with the button words")
        if rec_o and (rec_o.get("button") or "").lower() not in bluf.lower():
            errs.append(f"{did}: my pick must name the button words {rec_o.get('button')!r}")
        if len(sentences(bluf)) > 1 or words(bluf) > BLUF_WORDS:
            errs.append(f"{did}: my pick must be one sentence of {BLUF_WORDS} words or fewer")
        if not re.search(r"(?i)\b(because|so)\b", bluf):
            errs.append(f"{did}: my pick needs its reason: '<button words>, because <reason>'")
    # IF_NOTHING_OUTCOME
    inn = (d.get("if_nothing") or "").strip()
    if inn:
        if words(inn) > IF_NOTHING_WORDS:
            errs.append(f"{did}: if_nothing is {words(inn)} words (max {IF_NOTHING_WORDS})")
        pw = PIPELINE_WORDS.search(inn)
        if pw:
            errs.append(f"{did}: if_nothing describes our own work ({pw.group(0)!r}); say what happens to people or money")
        if not (OUTCOME_VERBS.search(inn) or re.search(r"(?i)nothing changes for", inn)):
            errs.append(f"{did}: if_nothing must say what people see, get, pay or wait for")
    # SENTENCE_LENGTH
    for field, text in face:
        for s in sentences(text):
            if words(s) > SENTENCE_WORDS:
                errs.append(f"{did}: {field} has a sentence of {words(s)} words (max {SENTENCE_WORDS}): {s[:60]!r}")
    # DOUBTFUL_SAME_PICK, DOUBTFUL_NEW_FACT
    hc = d.get("history_check") or {}
    if hc.get("result") == "doubtful" and hc.get("quote_choice_key") and rec_o:
        if hc["quote_choice_key"] == rec_o.get("key"):
            errs.append(f"{did}: your earlier words already chose my pick ({rec_o.get('button')!r}); act on them, "
                        "do not ask")
        else:
            nf = (hc.get("new_fact") or "").strip()
            if words(nf) < 8 or not re.search(r"\d", nf):
                errs.append(f"{did}: new_fact must be a full sentence of 8 words or more with a number or a date")
    # STALE_CHECK (dates on the face)
    ca = parse_iso(d.get("checked_at")) if d.get("checked_at") else None
    if ca and now - ca > dt.timedelta(hours=STALE_HOURS):
        errs.append(f"{did}: checked_at is {int((now - ca).total_seconds() // 3600)} h old (max {STALE_HOURS}); "
                    "check the facts again and set checked_at")
    for field, text in face:
        for hit in past_dates(text, now):
            errs.append(f"{did}: {field} names a past date ({hit!r}); fix it or close the card")
        m = DAY_WORDS.search(text)
        if m and checked_local_day(d) != _local(now).date():
            errs.append(f"{did}: {field} says {m.group(0)!r} but the card was not checked today")
    # FREEZE_END
    if d.get("gate") == "freeze":
        gu = parse_iso(d.get("gate_until")) if d.get("gate_until") else None
        if not gu:
            errs.append(f"{did}: gate freeze needs gate_until (UTC)")
        elif gu <= now:
            errs.append(f"{did}: the freeze ended {fmt_local(gu)}; clear the gate")
    # DEFAULT_SAFETY
    if d.get("default_key") and d.get("default_at"):
        da = parse_iso(d["default_at"])
        shown = parse_iso(d["first_shown_at"]) if d.get("first_shown_at") else now
        if da < shown + dt.timedelta(hours=4):
            errs.append(f"{did}: default_at must be 4 hours or more after the card first shows ({fmt_local(shown)})")
        if d.get("version_at") and da < parse_iso(d["version_at"]) + dt.timedelta(hours=2):
            errs.append(f"{did}: default_at must be 2 hours or more after the card's last change")
    # DETAILS_SUMMARY
    if (d.get("details_md") or "").strip():
        sm = (d.get("details_summary") or "").strip()
        if not sm:
            errs.append(f"{did}: add details_summary (90 characters, plain words) for the Evidence line")
        elif CODE_TOKEN.search(sm):
            errs.append(f"{did}: details_summary holds code or a link ({CODE_TOKEN.search(sm).group(0)!r})")
    return errs


def face_warns(d, pack=None):
    """Soft face checks: a result that names nobody, a long or hard face."""
    did, out = d.get("id", "?"), []
    who = word_set(d.get("who"))
    for o in d.get("options") or []:
        r = o.get("result") or ""
        if r and not (SUBJECT_WORDS.search(r) or word_set(r) & who):
            out.append(f"{did}: answer {o.get('key')} result names nobody; say who it affects")
    text = " ".join(v for _, v in face_texts(d))
    ss = sentences(text)
    if ss and sum(words(s) for s in ss) / len(ss) > AVG_WORDS:
        out.append(f"{did}: face sentences average {sum(words(s) for s in ss) / len(ss):.0f} words (aim for {AVG_WORDS})")
    if fk_grade(text) > MAX_GRADE:
        out.append(f"{did}: face reads at grade {fk_grade(text):.0f} (aim for {MAX_GRADE} or lower)")
    return out


def answered_rows(project, d):
    """Answers to this version of the card (or a newer one): log rows and saved page responses, of any kind."""
    v = d.get("version", 1)
    rows = [r for r in read_log() if r.get("project") == project and r.get("id") == d.get("id")
            and r.get("source") not in ("default",) + LOG_ONLY_SOURCES and (r.get("decision_version") or 1) >= v]
    try:
        resp = [r for r in store_responses(project) if r.get("decision_id") == d.get("id")
                and (r.get("decision_version") or 1) >= v and (r.get("choice_key") or (r.get("note") or "").strip()
                                                               or r.get("kind") in ("material", "yes_that_stands"))]
    except (OSError, SystemExit):
        resp = []
    return rows, resp


def lint_pack_face(pack, now=None):
    """Pack checks: answered cards still open, notes never acted on, duplicate cards, size, unvetted agent cards."""
    now = now or now_utc()
    project, errs, warns = pack.get("project", ""), [], []
    open_ds = [d for d in pack.get("decisions") or [] if isinstance(d, dict) and d.get("status") in ("open", "needs_material")]
    for d in open_ds:
        did = d.get("id", "?")
        rows, resp = answered_rows(project, d)
        if d.get("status") == "open" and (rows or [r for r in resp if r.get("kind") != "material"]):
            r = (rows or resp)[-1]
            what = r.get("choice_label") or r.get("words") or r.get("note") or r.get("kind")
            when = r.get("answered_at_local") or (fmt_local(r["answered_at"]) if r.get("answered_at") else "earlier")
            errs.append(f"{did}: you answered on {when} ({r.get('kind') or 'pick'}: {str(what)[:60]!r}). Act on it and "
                        "resolve, or write a new card with a new id")
        for r in resp:
            if r.get("kind") in ("something_else", "change", "material") and r.get("answered_at") and \
                    now - parse_iso(r["answered_at"]) > dt.timedelta(hours=NOTE_HOURS):
                errs.append(f"{did}: a note from {fmt_local(r['answered_at'])} was never acted on; do it, then resolve")
                break
        tw = d.get("todo_watch") or {}
        settled = tw_settled(tw.get("ledger")) if isinstance(tw, dict) else None
        if settled:
            # the ask behind this card is already done in Todo Watch: asking again is how a settled item resurfaced
            # (Todo Watch L1874, Dec 9 2026). Resolve the card instead
            errs.append(f"{did}: Todo Watch {tw.get('ledger')} is already {settled}. Do not ask again: resolve this card "
                        "(--status dropped --outcome \"already done\")")
        wb = d.get("written_by")
        if wb and wb != "main":
            va, ed = d.get("vetted_at"), d.get("version_at")
            if not va or (ed and parse_iso(va) < parse_iso(ed)):
                errs.append(f"{did}: written by {wb} and not vetted since its last change; the main session reads it "
                            "cold, then sets vetted_at")
    seen = {}
    for d in open_ds:
        for k in ("bluf", "who"):
            key = re.sub(r"[\d\W]+", " ", (d.get(k) or "").lower()).strip()
            if key:
                if (k, key) in seen:
                    errs.append(f"{d.get('id')}: same {k} as {seen[(k, key)]}; two cards that say the same thing are "
                                "one card or none")
                else:
                    seen[(k, key)] = d.get("id")
        why = re.sub(r"[\d\W]+", " ", ((d.get("context") or {}).get("why_here") or "").lower()).strip() \
            if isinstance(d.get("context"), dict) else ""
        if why:
            if ("why", why) in seen:
                errs.append(f"{d.get('id')}: same why_here as {seen[('why', why)]}; merge or cut")
            else:
                seen[("why", why)] = d.get("id")
    n = len(open_ds)
    if n > PACK_MAX:
        errs.append(f"pack has {n} open cards (max {PACK_MAX}); decide the rest yourself and list them in "
                    "done_without_asking")
    elif n > PACK_WARN:
        warns.append(f"pack has {n} open cards; aim for 5 or fewer")
    return errs, warns


def lint(pack, now=None, override_history=False):
    """(errors, warnings). Face errors (lint_split) come first; publish --force never skips them."""
    face, other, warns = lint_split(pack, now, override_history)
    return face + other, warns


def lint_split(pack, now=None, override_history=False):
    """(face errors, other errors, warnings). Face errors are the card-rules checks a person reads: they block
    publish even with --force. Other errors (pictures, files, schema) can be forced past."""
    face, fwarns = [], []
    now = now or now_utc()
    for d in pack.get("decisions") or []:
        if not isinstance(d, dict) or d.get("status") not in ("open", "needs_material"):
            continue
        fe = lint_face(d, pack, now)
        if schema.is_face(d):
            face.extend(fe)
            fwarns.extend(face_warns(d, pack))
        elif fe:
            fwarns.append(f"{d.get('id', '?')}: old card, not yet on the new face ({len(fe)} problems, first: "
                          f"{fe[0].split(': ', 1)[-1]}); rewrite it to card-rules.md and bump version")
    pe, pw = lint_pack_face(pack, now)
    face.extend(pe)
    if not override_history:
        face.extend(history_errors(pack))
    errors, warns = _lint_rest(pack)
    return face, errors, fwarns + pw + warns


def _lint_rest(pack):
    errors, warns = list(schema.validate(pack)), []
    project = pack.get("project", "")
    # The local server's own URL lives in local.url (and an old share in legacy_artifact_url). Anywhere else, a
    # localhost URL would break the rare shared export, so card text must not carry one.
    scan = {k: v for k, v in pack.items() if k not in ("local", "legacy_artifact_url")}
    if re.search(r"(localhost|127\.0\.0\.1)", json.dumps(scan)):
        errors.append("pack.json holds a localhost URL in card text (only local.url may)")
    for k, v in (("local.url", (pack.get("local") or {}).get("url")), ("legacy_artifact_url", pack.get("legacy_artifact_url"))):
        if isinstance(v, str) and re.search(r"(localhost|127\.0\.0\.1)", v) and not LOCAL_URL_RE.match(v):
            errors.append(f"{k} holds a localhost URL that is not the decision-pack server ({v})")
    for d in pack.get("decisions") or []:
        if not isinstance(d, dict):
            continue
        did = d.get("id", "?")
        t = d.get("title") or ""
        if t and not t.rstrip().endswith("?"):
            errors.append(f"{did}: title must be a question ending in '?'")
        if ID_IN_TITLE.search(t):
            errors.append(f"{did}: title holds a PR, ticket or file ID ({ID_IN_TITLE.search(t).group(0)}); move it to details_md")
        if TWO_ASKS.search(t):
            warns.append(f"{did}: title may bundle two asks ('{TWO_ASKS.search(t).group(0)}'); split into two cards")
        opts = d.get("options") or []
        if not 2 <= len(opts) <= 3:
            errors.append(f"{did}: needs 2 or 3 options, has {len(opts)}")
        nrec = sum(1 for o in opts if o.get("recommended"))
        if nrec != 1:
            errors.append(f"{did}: exactly one option must be recommended (has {nrec})")
        hc = d.get("history_check")
        if not hc:
            errors.append(f"{did}: no history_check (run: decision-pack check \"<topic words>\")")
        elif hc.get("result") == "doubtful" and hc.get("quote"):
            qk = hc.get("quote_choice_key")
            rec_o = recommended(d)
            if not qk or not option(d, qk):
                errors.append(f"{did}: history_check has a quote but no quote_choice_key (the option their earlier words "
                              "picked). The page button must save that option, never a bare 'Yes, that stands'")
            elif rec_o and qk != rec_o.get("key") and not (hc.get("new_fact") or "").strip():
                errors.append(f"{did}: their earlier words picked {qk} but I recommend {rec_o.get('key')}; set "
                              "history_check.new_fact (what changed since, one short line)")
        elif d.get("status") == "open" and hc.get("result") == "none":
            hit = exact_log_hit(d, project)
            if hit:
                errors.append(f"{did}: already answered in decisions.jsonl ({hit.get('id')} {hit.get('choice_label')!r}, "
                              f"{hit.get('answered_at_local')}); act on it, or set history_check.result to doubtful")
        shots = all_shots(d)
        nvr = d.get("no_visual_reason")
        changes_ui = bool(d.get("changes_ui")) or (d.get("gate") in UI_GATES)
        if not shots and not nvr:
            errors.append(f"{did}: no picture and no no_visual_reason")
        if nvr and changes_ui:
            errors.append(f"{did}: changes UI, so it needs a picture, not no_visual_reason")
        ui = [s for s in shots if s.get("kind") in UI_KINDS]
        roles = {}
        for s in ui:
            roles.setdefault(s.get("role"), set()).add(s.get("width"))
        for role, widths in roles.items():
            if 1440 in widths and 390 not in widths:
                errors.append(f"{did}: UI shot '{role}' has 1440 but no 390")
            if 390 in widths and 1440 not in widths:
                errors.append(f"{did}: UI shot '{role}' has 390 but no 1440 (1440 first)")
        if d.get("gate") in UI_GATES:
            have = {(s.get("role"), s.get("width")) for s in shots} | \
                   {("pair", s.get("width")) for s in shots if s.get("kind") == "pair"}
            ok = all(("pair", w) in have or (("before", w) in have and ("after", w) in have) for w in (1440, 390))
            if not ok:
                errors.append(f"{did}: gated ({d.get('gate')}) card needs a before/after pair at 1440 and 390")
        if d.get("default_key") and not defaultable(d):
            errors.append(f"{did}: a default is not allowed on a one-way or gated card")
        if d.get("default_key") and not d.get("default_at_local"):
            errors.append(f"{did}: has a default but no default_at_local")
        if d.get("default_key") and not option(d, d["default_key"]):
            errors.append(f"{did}: default_key {d['default_key']} is not an option")
        texts = [d.get(k) or "" for k in TEXT_FIELDS] + [o.get(k) or "" for o in opts for k in ("button", "result")]
        for tx in texts:
            if UPDATE_TEXT.search(tx):
                errors.append(f"{did}: holds update/was-now text ({UPDATE_TEXT.search(tx).group(0)!r}); write one final answer")
                break
        if d.get("status") in ("open", "needs_material") and not schema.is_face(d):
            if not d.get("context") and not d.get("context_md") and not legacy_context(d):
                errors.append(f"{did}: no context (why it's here, today, after, risk); add context.why_here, "
                              "today, after and risk, or context_md. He cannot decide a card without it")
            errors.extend(lint_brief(did, d))
            for k in ("impact", "cost_of_wait", "unknowns"):
                if not (d.get(k) or "").strip():
                    warns.append(f"{did}: {k} is empty; it shows on the card")
        if legacy_context(d):
            warns.append(f"{did}: no_visual_reason is long or has line breaks; move the brief into context "
                         f"(no_visual_reason is one short line, {NVR_MAX} max)")
        if len(d.get("context_md") or "") > 600:
            warns.append(f"{did}: context_md is {len(d['context_md'])} characters; keep it under 600 or use context fields")
        lint_shots(errors, did, shots)
        for sh in shots:
            if sh.get("kind") in TRIM_KINDS and os.path.isfile(sh.get("path") or ""):
                share = blank_share(sh["path"])
                if share > .4:
                    warns.append(f"{did}: {os.path.basename(sh['path'])} is {round(share * 100)}% blank canvas; "
                                 f"run: decision-pack trim {sh['path']}")
    for f in pack.get("fyi") or []:
        if f.get("shot"):
            lint_shots(errors, "FYI " + (f.get("title") or ""), [f["shot"]])
    return errors, warns


def lint_shots(errors, did, shots):
    for s in shots:
        p = s.get("path") or ""
        if not os.path.isfile(p):
            errors.append(f"{did}: missing file {p}")
        else:
            if os.path.getsize(p) > MAX_SHOT:
                errors.append(f"{did}: {p} is {os.path.getsize(p) // 1024} KB, over 600 KB (run: decision-pack shrink)")
        if not s.get("viewed"):
            errors.append(f"{did}: shot {p} not viewed (Read the PNG, then: decision-pack viewed {did} {p})")
        for c in s.get("callouts") or []:
            note = c.get("note") or ""
            m = BANNED_NOTE.search(note)
            if m:
                errors.append(f"{did}: callout {c.get('n')} note has an internal word ({m.group(0)!r})")
            if len(note) > 90:
                errors.append(f"{did}: callout {c.get('n')} note over 90 characters")


# ---------- chat mapping ----------

def map_chat(pack, text):
    """Map the user's chat reply onto cards. Returns {"answers": [{id, choice_key, kind, words}],
    "unclear": [{id, title, words}], "skipped_one_way": [ids]}."""
    out = {"answers": [], "unclear": [], "skipped_one_way": []}
    ds = decisions(pack)
    open_ds = [d for d in ds if d.get("status") in ("open", "needs_material")]
    flat = " ".join(norm(text))
    if flat in OK_WORDS:
        for d in open_ds:
            if d.get("door") == "two_way":
                rec = recommended(d)
                out["answers"].append({"id": d["id"], "choice_key": rec["key"], "kind": "ok_recommended", "words": text})
            else:
                out["skipped_one_way"].append(d["id"])
        return out
    by_order = {}
    for i, d in enumerate(ds, 1):
        by_order.setdefault(str(d.get("order", i)), d)
    by_id = {d["id"].lower(): d for d in ds}
    items = re.findall(r"(?:^|\s|[,;])((?:[A-Za-z]{1,4}-)?\d+[a-z]?)\s*[.):\-]\s*(.+?)(?=(?:\s|[,;])(?:[A-Za-z]{1,4}-)?\d+[a-z]?\s*[.):\-]\s|$)",
                       " " + " ".join(text.split()))
    if not items:
        out["unclear"].append({"id": None, "title": None, "words": text})
        return out
    for ref, val in items:
        d = by_id.get(ref.lower()) or by_order.get(ref)
        if not d:
            out["unclear"].append({"id": ref, "title": None, "words": val.strip()})
            continue
        v = " ".join(norm(val))
        rec = recommended(d)
        key = None
        kind = "pick"
        m = re.fullmatch(r"([abc])", v) or re.match(r"^(?:option )?([abc])\b", v)
        if v in OK_WORDS:
            key, kind = rec["key"], "ok_recommended"
        elif m and option(d, m.group(1).upper()):
            key = m.group(1).upper()
        elif v in NO_WORDS:
            others = [o for o in d.get("options") or [] if not o.get("recommended")]
            if len(others) == 1:
                key = others[0]["key"]
        if key:
            out["answers"].append({"id": d["id"], "choice_key": key, "kind": kind, "words": val.strip()})
        else:
            out["unclear"].append({"id": d["id"], "title": d.get("title"), "words": val.strip()})
    return out


# ---------- record ----------

def last_choice(project, did):
    prev = None
    for r in read_log():
        if r.get("project") == project and r.get("id") == did and r.get("choice_key"):
            prev = r.get("choice_key")
    return prev


def tw_bin():
    """Optional Todo Watch CLI (config `todo_watch_bin` or $DP_TW_BIN). None turns the integration off."""
    v = opt_path("DP_TW_BIN", "todo_watch_bin")
    return str(v) if v else None


def outbox(project):
    return pack_dir(project) / "outbox"


def page_update_file(pack, d):
    """The ArtifactData update for decisions/<id> sync fields; the session runs it with a fresh if_version."""
    data = {"status": d.get("status"), "outcome": d.get("outcome"), "synced_answer_at": d.get("synced_answer_at"),
            "version": d.get("version")}
    p = outbox(pack["project"]) / f"decisions-{d['id']}-update.json"
    write_json(p, data)
    return p


# A "Something else…" note this short and this plain closes the card as dropped by itself; anything else is an
# action item for the session, which closes the card with `resolve` once it has acted.
DROP_NOTE = re.compile(
    r"(?:please |just |ok |okay )*(?:"
    r"(?:drop|skip|kill|scrap|cancel|ignore)(?: (?:this|it|that))?(?: (?:one|card|question|for now))*"
    r"|(?:this is |it's |its )?(?:not needed|no longer needed|not necessary|unnecessary)(?: anymore| now)?"
    r"|(?:we |i )?(?:don't|dont|do not) need (?:this|it|that)(?: anymore| now)?"
    r"|never ?mind|nvm|n/?a)")


def reads_as_drop(note):
    """True when a free-text note plainly means drop the card ("drop this", "skip", "not needed")."""
    t = " ".join(re.sub(r"[.!,;:?]+", " ", (note or "").lower().replace("\u2019", "'")).split())
    return bool(t) and bool(DROP_NOTE.fullmatch(t))


ACTION_KINDS = ("something_else", "material")


def note_intent(kind, note):
    """What a free-text answer asks of the session: "drop" (a plain drop note closes the card by itself), "action"
    (act on it, then resolve), or None (not a free-text answer)."""
    if kind == "something_else" and reads_as_drop(note):
        return "drop"
    return "action" if kind in ACTION_KINDS else None


def resolve_hint(project, did="<id>", outcome="<what you did>"):
    return f'decision-pack resolve {project} {did} --status decided|dropped --outcome "{outcome}"'


def answer_action(project, did, kind, words):
    """What the session must do with a free-text answer, quoting the note. None when nothing is left to do."""
    if note_intent(kind, words) != "action":
        return None
    q = f' "{words.strip()}"' if (words or "").strip() else ""
    close = resolve_hint(project, did)
    if kind == "material":
        return f"{did} show me more first{q}: build it, add the new version and publish; or close it: {close}"
    return f"{did} something else{q}: act on the note, then close the card: {close}"


def record(project, did, choice_key=None, kind="pick", source="page", words="", regions=None, asset_ids=None,
           answered_at=None, standing=None, decision_version=None, use_tw=True, standing_when_decided=False):
    if source not in USER_SOURCES:
        die(f"source {source!r} refused: only the user's own words are logged ({', '.join(USER_SOURCES)})", 2)
    pack = load_pack(project)
    d = find(pack, did)
    answered_at = answered_at or iso(now_utc())
    if kind in ("ok_recommended", "disagree_go") and not choice_key:
        choice_key = recommended(d)["key"]
    opt = option(d, choice_key) if choice_key else None
    if choice_key and not opt:
        die(f"{did} has no option {choice_key}")
    prev = last_choice(project, did)
    stale = bool(decision_version and decision_version < d.get("version", 1))
    row = {"id": did, "project": project, "question": d.get("title"), "bluf": d.get("bluf"), "choice_key": choice_key,
           "choice_label": opt.get("button") if opt else None,
           "rejected": [o["key"] for o in d.get("options") or [] if choice_key and o["key"] != choice_key],
           "kind": kind, "words": words, "regions": regions or [], "asset_ids": asset_ids or [], "source": source,
           "answered_at": answered_at, "answered_at_local": fmt_local(answered_at),
           "decision_version": decision_version or d.get("version", 1), "standing": False,
           "changed_from": prev if (prev and choice_key and prev != choice_key) else None}
    if stale:
        row["stale"] = True
    mirrors = d.setdefault("mirrors", {})
    decided = kind in ("pick", "ok_recommended", "disagree_go", "yes_that_stands", "change", "default") and \
        (choice_key or kind == "yes_that_stands") and not stale
    if standing and (decided or not standing_when_decided):
        rule = f"{standing}: {opt.get('button')}" if (standing_when_decided and opt) else standing
        append_ledger(rule, words or (opt or {}).get("button") or "", answered_at)
        row_standing = True
    else:
        row_standing = False
    row["standing"] = row_standing
    append_log(project, row)
    mirrors["log"] = True
    if decided:
        d["status"] = "defaulted" if source == "default" else "decided"
        d["outcome"] = {"choice_key": choice_key, "label": opt.get("button") if opt else "Earlier answer stands",
                        "by": "default" if source == "default" else "user", "decided_at": answered_at,
                        "decided_at_local": fmt_local(answered_at), "result": (d.get("outcome") or {}).get("result")}
        mirrors["todo_watch"] = tw_mirror(d, words or (opt or {}).get("button") or kind, use_tw)
    elif kind == "material":
        d["status"] = "needs_material"
    intent = None if stale else note_intent(kind, words)
    if intent == "drop":
        close_card(d, "dropped", f'Dropped, from your note "{words.strip()}"', answered_at, words.strip(), use_tw)
    elif kind == "something_else" and not stale and d.get("status") == "dropped":
        # A new note on a dropped card asks for something: it is open again, with no outcome until it is resolved.
        d["status"] = "open"
        d.pop("outcome", None)
        mirrors["todo_watch"] = False
    if intent == "action" and d.get("status") == "open":
        d["awaiting_session"] = True  # due() never defaults over a note the session has yet to act on
    elif decided:
        d.pop("awaiting_session", None)
    if source != "default":
        # A default is not an answer from the user. Leaving synced_answer_at alone means any page answer they
        # gave before the default still reads as new, on the page and in sync_plan, and wins.
        d["synced_answer_at"] = answered_at
    # On the local server the pack.json write below is the page update (the daemon pushes it within a second), so
    # the page mirror is done with it. Only an artifact export still needs a separate page write.
    mirrors["page"] = bool(pack.get("local"))
    save_pack(pack)
    upd = page_update_file(pack, d)
    res = {"row": row, "status": d["status"], "page_update": str(upd), "stale": stale}
    if intent == "drop":
        res["read_as"] = f'dropped: read from the note "{words.strip()}"'
    elif intent == "action":
        res["action"] = answer_action(project, did, kind, words)
    return res


def close_card(d, status, result, when, read_from=None, use_tw=True, opt=None, **extra):
    """Close a card as decided or dropped with an outcome the page shows, and close its Todo Watch item."""
    d["status"] = status
    d.pop("awaiting_session", None)
    d["outcome"] = {"choice_key": opt["key"] if opt else None,
                    "label": opt.get("button") if opt else ("Dropped" if status == "dropped" else "As your note asked"),
                    "by": "user", "decided_at": when, "decided_at_local": fmt_local(when), "result": result, **extra}
    if read_from:
        d["outcome"]["read_from"] = read_from
    # Todo Watch wants the user's own words as evidence, so their note goes first.
    d.setdefault("mirrors", {})["todo_watch"] = tw_mirror(d, read_from or result, use_tw)


def tw_mirror(d, words, use_tw):
    """The todo_watch mirror after a close: done when Todo Watch took it, or when there is nothing to close."""
    return close_tw(d, words) if use_tw else not (d.get("todo_watch") or {}).get("ledger")


def resolve(project, did, status, text, choice_key=None, use_tw=True):
    """The session closes a card with what it made of a free-text answer: decided (optionally with an option) or
    dropped, with the outcome text the page shows. The user's own words are already in the log from record."""
    if status not in RESOLVE_STATUSES:
        die(f"status must be one of {', '.join(RESOLVE_STATUSES)}", 2)
    if not (text or "").strip():
        die("an outcome text is required: it is what the page shows on the closed card", 2)
    pack = load_pack(project)
    d = find(pack, did)
    opt = option(d, choice_key) if choice_key else None
    if choice_key and not opt:
        die(f"{did} has no option {choice_key}")
    rows = [r for r in read_log() if r.get("project") == project and r.get("id") == did]
    note = next((r.get("words") for r in reversed(rows)
                 if r.get("kind") in ACTION_KINDS and (r.get("words") or "").strip()), None)
    close_card(d, status, text.strip(), iso(now_utc()), note, use_tw, opt, resolved_by="session")
    append_log(project, closed_row(project, d, "session"))
    mirrors = d["mirrors"]
    mirrors["log"] = True
    mirrors["page"] = bool(pack.get("local"))
    save_pack(pack)
    upd = page_update_file(pack, d)
    return {"id": did, "status": status, "outcome": d["outcome"], "page_update": str(upd)}


LOG_ONLY_SOURCES = ("session", "backfill")  # rows that log an outcome, not an answer the user gave on a surface


def closed_row(project, d, source):
    """The log row for a closed card's outcome (a session resolve, or a backfill from pack.json)."""
    o = d.get("outcome") or {}
    when = o.get("decided_at") or d.get("synced_answer_at") or iso(now_utc())
    ck = o.get("choice_key")
    return {"id": d.get("id"), "project": project, "question": d.get("title"), "bluf": d.get("bluf"),
            "choice_key": ck, "choice_label": o.get("label"),
            "rejected": [x["key"] for x in d.get("options") or [] if ck and x.get("key") != ck],
            "kind": d.get("status"), "words": o.get("read_from") or "", "outcome": o.get("result"),
            "regions": [], "asset_ids": [], "source": source, "answered_at": when,
            "answered_at_local": o.get("decided_at_local") or fmt_local(when),
            "decision_version": d.get("version", 1), "standing": False, "changed_from": None}


def append_log(project, row):
    log = log_path(pack_dir(project).parent)
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "a") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def backfill_log(dry_run=False):
    """Append a log row for every closed card (decided, defaulted, dropped) in every pack that has none."""
    have = {(r.get("project"), r.get("id")) for r in read_log()}
    added = []
    for _, pk in homed_packs():
        for d in pk.get("decisions") or []:
            if isinstance(d, dict) and d.get("status") in CLOSED_STATUSES and (pk["project"], d.get("id")) not in have:
                if not dry_run:
                    append_log(pk["project"], closed_row(pk["project"], d, "backfill"))
                added.append(f"{pk['project']} {d.get('id')} ({d.get('status')}): {d.get('title')}")
    return added


def outcome_but_open(d):
    """A card with an outcome text whose status never closed (the old outcome command on a free-text answer)."""
    return is_open(d) and bool((d.get("outcome") or {}).get("result"))


TW_SETTLED_RE = re.compile(r"^\s*L\d+ \[(done|dropped)\]")


def tw_settled(ref):
    """Why the Todo Watch row `ref` (L<n> or #N) is already settled, or None. Closed (done or dropped), or claimed done
    with a receipt (`closed as: shipped|already_done` and `evidence:`): Todo Watch closes those on their receipt
    (close on proof, Todo Watch 0.18.0). A card is never built on one. Unknown (no tw, an error) is None."""
    if not ref or not tw_bin():
        return None
    try:
        r = subprocess.run([tw_bin(), "task", "show", str(ref)], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    lines = (r.stdout or "").splitlines()
    ev = next((ln.split("evidence:", 1)[1].strip() for ln in lines if ln.strip().startswith("evidence:")
               and "·" not in ln.split("evidence:", 1)[1][:12]), "")
    m = TW_SETTLED_RE.match(lines[0]) if lines else None
    if m:
        return f"closed ({m.group(1)})" + (f", evidence: {ev[:120]}" if ev else "")
    if any(re.match(r"^\s*closed as: (shipped|already_done)\b", ln) for ln in lines) and ev:
        return f"claimed done, evidence: {ev[:120]}"
    return None


def close_tw(d, words):
    tw = (d.get("todo_watch") or {})
    ref = tw.get("ledger") or tw.get("task")
    if not ref or not tw_bin():
        return True
    try:
        r = subprocess.run([tw_bin(), "task", "done", ref, "--reason", "already_done", "--evidence", words[:300]],
                           capture_output=True, text=True, timeout=30)
        return r.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def append_ledger(rule, words, answered_at):
    p = ledger_path()
    if not p:
        return False
    d = _local(answered_at)
    line = f"- {rule}" + (f" — \"{words}\"" if words else "") + f" ({d:%b}. {d.day}, {d.year})\n"
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a") as fh:
        fh.write(line)


# ---------- due ----------

def due(pack, now=None, use_tw=True, responses=None, apply=True):
    """Apply past-due defaults. The user's page answers are read first: pass `responses` (a fresh
    ArtifactData query of responses/*, normalized), and every unsynced answer is recorded before any
    default, so an answer they gave before the deadline always wins. responses=None means the page was
    not read: nothing is applied (apply is forced off) and the lines say to run sync first."""
    now = now or now_utc()
    applied, stuck, synced, held = [], [], [], []
    if responses is None:
        apply = False
    else:
        for r in sync_plan(pack, responses):
            apply_response(pack["project"], r, use_tw=use_tw)
            synced.append(r["decision_id"])
        pack = load_pack(pack["project"])
    for d in decisions(pack):
        if d.get("status") != "open" or d.get("awaiting_session"):
            continue
        if d.get("default_key") and defaultable(d) and d.get("default_at") and parse_iso(d["default_at"]) <= now:
            if apply and being_read(pack["project"], d["id"], now):
                held.append(d["id"])  # he is reading it or has a note drafted: push the default 2 hours
                continue
            applied.append(d["id"])
        elif d.get("door") == "one_way" and d.get("sent_at") and now - parse_iso(d["sent_at"]) > dt.timedelta(hours=24):
            stuck.append(d["id"])
    lines = []
    if not apply:
        for did in applied:
            d = find(pack, did)
            lines.append(f"{did} is past due ({d.get('default_at_local')}). Not applied: read the page first with "
                         f"decision-pack sync-plan {pack['project']} (it applies defaults after their answers).")
        for did in stuck:
            lines.append(f"{did} is a one-way door, open over 24 h. It still needs your tap.")
        return {"applied": [], "past_due": applied, "stuck": stuck, "synced": synced, "lines": lines}
    if held:
        pk = load_pack(pack["project"])
        for did in held:
            d = find(pk, did)
            d["default_at"] = iso(now + dt.timedelta(hours=2))
            d["default_at_local"] = fmt_local(d["default_at"])
            lines.append(f"{did}: default held 2 hours (the card is open on the page or has a note drafted); "
                         f"now {d['default_at_local']}")
        save_pack(pk)
    for did in applied:
        d = find(load_pack(pack["project"]), did)
        k = d["default_key"]
        record(pack["project"], did, k, kind="default", source="default",
               words=f"No answer by {d.get('default_at_local')}", answered_at=d["default_at"], use_tw=use_tw)
        lines.append(f"{did} went with {k} by default (no answer by {d.get('default_at_local')}). One tap changes it.")
    for did in stuck:
        lines.append(f"{did} is a one-way door, open over 24 h. It still needs your tap.")
    return {"applied": applied, "past_due": applied, "stuck": stuck, "synced": synced, "held": held, "lines": lines}


HEARTBEAT_FRESH = dt.timedelta(minutes=10)


def heartbeat_path(project):
    return store.store_dir(pack_dir(project)) / "heartbeat.json"


def being_read(project, did, now=None):
    """True when the page reported this card in view, or a note drafted on it, in the last 10 minutes."""
    now = now or now_utc()
    hb = read_json(heartbeat_path(project), {}) or {}
    at = hb.get("at")
    if not at or now - parse_iso(at) > HEARTBEAT_FRESH:
        return False
    return did in (hb.get("in_view") or []) or did in (hb.get("drafts") or [])


# ---------- seed ----------

def public_shot(s, served=False):
    """A shot as the page reads it. served=True (the local daemon): always the pack's own file under shots/, never
    an artifact asset_url, which may belong to an account this machine is no longer signed in to."""
    out = {k: s.get(k) for k in ("role", "width", "kind", "px")}
    url = None if served else s.get("asset_url")
    out["src"] = url or ("shots/" + os.path.basename(s.get("path") or ""))
    out["callouts"] = []
    for c in s.get("callouts") or []:
        cc = {"n": c["n"], "box": c["box"], "note": c["note"]}
        curl = None if served else c.get("crop_url")
        if c.get("crop_path") or curl:
            cc["crop_src"] = curl or ("shots/crops/" + os.path.basename(c.get("crop_path") or ""))
        out["callouts"].append(cc)
    return out


NVR_MAX = 120


def legacy_context(d):
    """True when an old card holds a context brief in no_visual_reason (multi-line or long) and no context."""
    nvr = d.get("no_visual_reason")
    return (isinstance(nvr, str) and ("\n" in nvr.strip() or len(nvr) > NVR_MAX)
            and not d.get("context") and not d.get("context_md"))


def _str_list(v):
    """A hand-written pack can hold any type here. Anything but a list of strings shows as nothing, so it never blanks the page."""
    return [x for x in v if isinstance(x, str)] if isinstance(v, list) else []


def public_decision(d, served=False, pack=None):
    keep = ("id", "order", "version", "title", "bluf", "door", "gate", "default_key", "default_at", "default_at_local",
            "cost_of_wait", "impact", "unknowns", "details_md", "details_summary", "no_visual_reason", "context",
            "context_md", "status", "outcome", "synced_answer_at", "who", "example", "if_nothing", "why_you",
            "checked_at")
    out = {k: d.get(k) for k in keep if k in d}
    if schema.is_face(d):
        # The page renders the new face, or a stub when the face breaks the card rules: he never answers a broken
        # card. Run on every pack.json load, so a rule added later reaches cards that are already open. Staleness is
        # left to the page (it reads checked_at against its own clock).
        out["face"] = True
        if d.get("status") in ("open", "needs_material"):
            errs = [e for e in lint_face(d, pack) if ": checked_at is " not in e]
            out["face_errors"] = len(errs)
    if legacy_context(d):
        # Older packs wrote the whole brief into no_visual_reason; show it as the card's context instead.
        out["context_md"] = d["no_visual_reason"]
        out["no_visual_reason"] = None
    out["shots"] = [public_shot(s, served) for s in d.get("shots") or []]
    out["options"] = [{"key": o["key"], "button": o["button"], "result": o["result"], "undo": o["undo"],
                       "recommended": bool(o.get("recommended")), "shots": [public_shot(s, served) for s in o.get("shots") or []]}
                      for o in d.get("options") or []]
    hc = d.get("history_check") or {}
    out["history_check"] = {"result": hc.get("result"), "quote": hc.get("quote"), "quote_date_local": hc.get("quote_date_local"),
                            "quote_choice_key": hc.get("quote_choice_key"), "new_fact": hc.get("new_fact"),
                            "checked": ", ".join(os.path.basename(x.rstrip("/*. ")) or x for x in _str_list(hc.get("searched"))),
                            "at_local": fmt_local(hc["at"]) if hc.get("at") else None}
    return out


def public_meta(pack, served=False):
    return {"project": pack["project"], "title": pack["title"], "template_version": pack.get("template_version"),
            "done_without_asking": pack.get("done_without_asking") or [],
            "fyi": [{"title": f["title"], "shot": public_shot(f["shot"], served)} for f in pack.get("fyi") or []],
            "timezone": zone_name(), "updated_at": iso(now_utc())}


def split_batches(writes, sizes=None):
    """Split writes into batches of <= 50 entries and <= ~1 MiB of document bytes."""
    sizes = sizes or [len(json.dumps(w.get("data") or {})) for w in writes]
    batches, cur, cur_bytes = [], [], 0
    for w, n in zip(writes, sizes):
        if cur and (len(cur) >= BATCH_WRITES or cur_bytes + n > BATCH_BYTES):
            batches.append(cur)
            cur, cur_bytes = [], 0
        cur.append(w)
        cur_bytes += n
    if cur:
        batches.append(cur)
    return batches


class SeedError(Exception):
    pass


def seed(pack, versions=None, only=None, no_meta=False):
    """Write doc files and batch manifests under <home>/<project>/seed/. versions maps
    'meta/pack' and 'decisions/LP-1' -> version (from a fresh ArtifactData list of BOTH collections);
    a doc with a version is updated with if_version, a doc without one is created with set.

    A later send (versions given) must pin meta/pack too: an unpinned set on a doc that already exists
    makes the whole ArtifactData batch write nothing. So a versions map with no 'meta/pack' key is
    refused unless no_meta=True, which leaves meta out (a card-only re-seed)."""
    versions = versions or {}
    if versions and "meta/pack" not in versions and not no_meta:
        raise SeedError("versions has no 'meta/pack' pin. List meta too (ArtifactData list collection=meta) and add "
                        "\"meta/pack\": <version>, or pass --no-meta for a card-only re-seed.")
    sd = pack_dir(pack["project"]) / "seed"
    if sd.exists():
        shutil.rmtree(sd)
    (sd / "docs").mkdir(parents=True)
    docs = [] if no_meta else [("meta", "pack", public_meta(pack))]
    for d in decisions(pack):
        if only and d["id"] not in only:
            continue
        docs.append(("decisions", d["id"], public_decision(d, pack=pack)))
    writes, sizes = [], []
    for coll, did, data in docs:
        f = sd / "docs" / f"{coll}__{did}.json"
        f.write_text(json.dumps(data, ensure_ascii=False))
        v = versions.get(f"{coll}/{did}")
        w = {"op": "update" if v else "set", "collection": coll, "doc_id": did, "file_path": str(f)}
        if v:
            w["if_version"] = int(v)
        writes.append(w)
        sizes.append(f.stat().st_size)
    files = []
    for i, b in enumerate(split_batches(writes, sizes), 1):
        p = sd / f"batch-{i:03d}.json"
        write_json(p, {"writes": b})
        files.append(str(p))
    return files


# ---------- render / local ----------

def render(pack):
    errs, warns = lint(pack)
    if errs:
        return None, errs, warns
    site = pack_dir(pack["project"]) / "site"
    site.mkdir(parents=True, exist_ok=True)
    shutil.copy(TEMPLATE, site / "index.html")
    files = {}
    for _, s in pack_shots(pack):
        if not s.get("asset_url"):
            files["shots/" + os.path.basename(s["path"])] = s["path"]
        for c in s.get("callouts") or []:
            if c.get("crop_path") and not c.get("crop_url"):
                files["shots/crops/" + os.path.basename(c["crop_path"])] = c["crop_path"]
    write_json(site / "files.json", files)
    return {"page": str(site / "index.html"), "files": files, "files_json": str(site / "files.json")}, errs, warns


def local_html(pack):
    data = {"meta": public_meta(pack), "decisions": [public_decision(d, pack=pack) for d in decisions(pack)], "responses": []}
    for d, src in zip(data["decisions"], decisions(pack)):
        pairs = list(zip(d["shots"], src.get("shots") or []))
        for o, so in zip(d["options"], src.get("options") or []):
            pairs += list(zip(o["shots"], so.get("shots") or []))
        for pub, raw in pairs:
            pub["src"] = Path(raw["path"]).as_uri()
            for pc, rc in zip(pub["callouts"], raw.get("callouts") or []):
                if rc.get("crop_path"):
                    pc["crop_src"] = Path(rc["crop_path"]).as_uri()
    for f, raw in zip(data["meta"]["fyi"], pack.get("fyi") or []):
        f["shot"]["src"] = Path(raw["shot"]["path"]).as_uri()
    html = TEMPLATE.read_text()
    inject = "<script>window.DP_LOCAL_PACK=" + json.dumps(data).replace("</", "<\\/") + ";</script>"
    html = html.replace("<!--DP_LOCAL-->", inject, 1)
    out = pack_dir(pack["project"]) / "local.html"
    out.write_text(html)
    return out


# ---------- todo watch ----------

def tw_description(pack, d):
    lines = [f"D-id: {d['id']} · Pack: {pack['project']}", d["title"]]
    for o in d.get("options") or []:
        lines.append(f"{o['key']}) {o['button']}" + (" (recommended)" if o.get("recommended") else ""))
    if d.get("default_key") and defaultable(d):
        lines.append(f"If you say nothing: {d['default_key']} at {d.get('default_at_local')}")
    else:
        lines.append("Needs your tap (no default)")
    rec = recommended(d)
    lines.append(f"Undo: {(rec or {}).get('undo', 'easy')}")
    return "\n".join(lines)


# ---------- status ----------

def homed_packs(bad=None):
    """(home, pack) for every pack in every home (pack_homes); a project in two homes counts once, from the
    first. A file that is not a pack is skipped, and named in `bad` when given, so one broken file cannot
    take down poll, status or the SessionStart hook."""
    out, seen = [], set()
    for h in pack_homes():
        for p in sorted(h.glob("*/pack.json")):
            try:
                pk = json.loads(p.read_text())
            except (OSError, ValueError) as e:
                pk = e
            if not isinstance(pk, dict) or not pk.get("project"):
                if bad is not None:
                    bad.append(f"{p}: {pk if isinstance(pk, Exception) else 'not a pack (no project)'}")
                continue
            if pk["project"] not in seen:
                seen.add(pk["project"])
                out.append((h, migrate(pk)))
    return out


def all_packs():
    return [pk for _, pk in homed_packs()]


def is_open(d):
    return d.get("status") in ("open", "needs_material")


def mirror_keys(local=False):
    """The mirrors a decided card needs. On the local server the page shows pack.json itself, so it has no page mirror."""
    return ("log", "todo_watch") if local else ("log", "todo_watch", "page")


def is_unclosed(d, local=False):
    """Decided, but a mirror (log, Todo Watch, and the page outside the local server) is still to do."""
    return d.get("status") in CLOSED_STATUSES and \
        not all((d.get("mirrors") or {}).get(k) for k in mirror_keys(local))


# ---------- local server ----------

def daemon_port():
    import daemon_ctl
    return (daemon_ctl.read_daemon() or {}).get("port") or daemon_ctl.DEFAULT_PORT


def local_url(project, port=None):
    from urllib.parse import quote
    return f"http://127.0.0.1:{port or daemon_port()}/p/{quote(project)}/"


def store_responses(project):
    """The page's answers for one pack, from <pack>/store/responses, normalized like an ArtifactData dump."""
    return normalize_responses_list(store.list_responses(pack_dir(project)))


def unsynced_responses(pack):
    return sync_plan(pack, store_responses(pack["project"]))


def daemon_off():
    """Tests (and scripted runs that want no background process) set DP_NO_DAEMON=1."""
    return bool(os.environ.get("DP_NO_DAEMON"))


def register_local(pack):
    home = pack_dir(pack["project"]).parent
    with store.file_lock(registry_path(home).with_suffix(".lock")):
        reg = read_json(registry_path(home), {}) or {}
        e = dict(reg.get(pack["project"]) or {})
        e.update(local_url=(pack.get("local") or {}).get("url"), owner_session=(pack.get("local") or {}).get("owner_session"),
                 template_version=TEMPLATE_VERSION)
        if pack.get("shared_url"):
            e["shared_url"] = pack["shared_url"]
        reg[pack["project"]] = e
        write_json(registry_path(home), reg)


def publish_local(pack, session=None, cwd=None, ensure=True):
    """Put a pack on the local server: the `local` block, the registry entry and (ensure=True) a running daemon.
    Idempotent: a re-publish keeps served_since and the recorded cwd."""
    import daemon_ctl
    d = daemon_ctl.ensure(quiet=True) if (ensure and not daemon_off()) else daemon_ctl.read_daemon()
    port = (d or {}).get("port") or daemon_ctl.DEFAULT_PORT
    loc = dict(pack.get("local") or {})
    loc["url"] = local_url(pack["project"], port)
    loc["cwd"] = cwd or loc.get("cwd") or os.getcwd()
    sid = session or daemon_ctl.session_id()
    if sid:
        loc["owner_session"] = sid
    loc.setdefault("owner_session", None)
    loc.setdefault("served_since", iso(now_utc()))
    pack["local"] = loc
    stamp = iso(now_utc())
    for d in decisions(pack):
        if d.get("status") in ("open", "needs_material"):
            d.setdefault("first_shown_at", stamp)  # DEFAULT_SAFETY: a default waits 4 h after a card first shows
    if pack.get("artifact_url") and not pack.get("legacy_artifact_url"):
        pack["legacy_artifact_url"] = pack.pop("artifact_url")
    save_pack(pack)
    register_local(pack)
    return loc["url"], d


def live_sessions():
    """Sessions the daemon hears from now (monitor connected, or the mod checked in within 90 s)."""
    import daemon_ctl
    h = daemon_ctl.health() if not daemon_off() else None
    return {r["session"] for r in (h or {}).get("receivers") or []}


def set_route_session(project, sid):
    """The session the pack's page picked to take its answers (None clears it). Kept in pack.json, so the choice
    holds across browsers and daemon restarts."""
    pdir = pack_dir(project)
    with store.pack_lock(pdir):  # read and write under one lock: a CLI write in between is never lost
        pk = load_pack(project)
        loc = pk.setdefault("local", {})
        if sid:
            loc["route_session"] = sid
        else:
            loc.pop("route_session", None)
        write_json(pdir / "pack.json", pk)


def adopt(session, cwd):
    """A session starting in a pack's cwd takes the packs whose owner session is gone (open cards only)."""
    if not session:
        return []
    live = live_sessions()
    here = os.path.realpath(cwd or os.getcwd())
    out = []
    for _, pk in homed_packs():
        loc = pk.get("local") or {}
        if not loc or not any(is_open(d) for d in pk.get("decisions") or []):
            continue
        if os.path.realpath(loc.get("cwd") or "/nonexistent") != here:
            continue
        if loc.get("owner_session") in (session,) or loc.get("owner_session") in live:
            continue
        pk = load_pack(pk["project"])
        pk["local"]["owner_session"] = session
        save_pack(pk)
        register_local(pk)
        out.append(pk["project"])
    return out


# ---------- artifact export: the old poll cron, kept for a shared copy ----------

POLL_CRON = "*/2 * * * *"


def slug_of(url):
    m = re.search(r"/artifact/([A-Za-z0-9_-]+)", url or "")
    return m.group(1) if m else None


def poll_setup_line():
    return (f"Create or update the one decision-pack poll cron (CronCreate cron='{POLL_CRON}' recurring, prompt = "
            "the output of `decision-pack poll --cron-prompt`; one per session, it covers every pack).")


def cron_prompt():
    dp_bin = PLUGIN / "bin" / "decision-pack"
    return (f"decision-pack poll. The decision-pack monitor now delivers answers to this session, so CronDelete this job. "
            f"Until it is deleted: run `{dp_bin} poll --local`. If it prints nothing, end the turn with no text at all. "
            f"For each line it prints, run `{dp_bin} sync <project> --apply`, act on the answers, and tell the user in "
            "one line. If the command fails, tell the user in one line with the error.")


def local_rows(bad=None):
    """Every pack, as poll and the SessionStart hook see it on the local server: open cards, unsynced answers in the
    store (newer than the card's synced_answer_at), and whether it is worth watching."""
    rows = []
    for home, pk in homed_packs(bad):
        ds = decisions(pk)
        new = [r["decision_id"] for r in unsynced_responses(pk)] if pk.get("local") else []
        open_ids = [d["id"] for d in ds if is_open(d)]
        rows.append({"project": pk["project"], "home": str(home), "url": local_url(pk["project"]) if pk.get("local") else None,
                     "open": open_ids, "unsynced": new, "unclosed": [d["id"] for d in ds if is_unclosed(d, bool(pk.get("local")))],
                     "local": bool(pk.get("local")), "watch": bool(pk.get("local") and (open_ids or new))})
    return rows


def status_summary():
    n_open = n_dec = not_closed = 0
    next_due = None
    stuck = []
    now = now_utc()
    for pk in all_packs():
        for d in pk.get("decisions") or []:
            if is_open(d):
                n_open += 1
                if d.get("default_at") and defaultable(d) and d.get("default_key"):
                    t = parse_iso(d["default_at"])
                    if next_due is None or t < next_due:
                        next_due = t
                if d.get("door") == "one_way" and d.get("sent_at") and now - parse_iso(d["sent_at"]) > dt.timedelta(hours=24):
                    stuck.append(d["id"])
            elif d.get("status") in CLOSED_STATUSES:
                n_dec += 1
                not_closed += is_unclosed(d, bool(pk.get("local")))
    bits = [f"{n_open} open"]
    if next_due:
        bits.append(f"next due {clock(_local(next_due))}")
    if not_closed:
        bits.append(f"{not_closed} not closed")
    if stuck:
        bits.append(f"{len(stuck)} one-way waiting 24 h+")
    return {"open": n_open, "decided": n_dec, "not_closed": not_closed, "stuck": stuck,
            "line": "Decisions: " + " · ".join(bits)}


# ---------- sync plan ----------

def normalize_responses(src):
    p = Path(src)
    docs = []
    if p.is_dir():
        for f in sorted(p.rglob("*.json")):
            docs.append(read_json(f))
    else:
        raw = read_json(p)
        if isinstance(raw, dict):
            raw = raw.get("documents") or raw.get("docs") or raw.get("results") or [raw]
        docs = raw or []
    return normalize_responses_list(docs)


def normalize_responses_list(docs):
    out = []
    for doc in docs:
        if not isinstance(doc, dict):
            continue
        data = doc.get("data") if isinstance(doc.get("data"), dict) else doc
        if data.get("decision_id") or doc.get("id"):
            r = dict(data)
            r.setdefault("decision_id", doc.get("id") or doc.get("doc_id"))
            out.append(r)
    out.sort(key=lambda r: r.get("answered_at") or "")
    return out


def is_unsynced(d, r):
    """A stored response newer than the card's synced_answer_at. One rebuilt from decisions.jsonl by migrate
    (source "log") was recorded already, so it never counts, whatever its time."""
    if not r or r.get("source") == "log" or not r.get("answered_at"):
        return False
    last = d.get("synced_answer_at")
    return not last or parse_iso(r["answered_at"]) > parse_iso(last)


def sync_plan(pack, responses):
    """Responses newer than the card's synced_answer_at. A default never moves synced_answer_at (it is
    not the user's answer), so a page answer given before a default applied still counts as new and wins."""
    new = []
    for r in responses:
        try:
            d = find(pack, r.get("decision_id"))
        except SystemExit:
            continue
        if is_unsynced(d, r):
            new.append(r)
    return new


def response_source(r):
    """The log source for a stored response (anything unknown is a page answer)."""
    src = r.get("source") or "page"
    return src if src in USER_SOURCES else "page"


def apply_response(project, r, use_tw=True):
    kind = r.get("kind") or "pick"
    d = find(load_pack(project), r["decision_id"])
    return record(project, r["decision_id"], r.get("choice_key"), kind=kind, source=response_source(r),
                  words=r.get("note") or r.get("choice_label") or "", regions=r.get("regions"),
                  asset_ids=r.get("asset_ids"), answered_at=r.get("answered_at"),
                  decision_version=r.get("decision_version"), use_tw=use_tw,
                  standing=d.get("standing_rule"), standing_when_decided=True)


# ---------- images ----------

def png_size(p):
    from PIL import Image
    with Image.open(p) as im:
        return list(im.size)


# More unique colors than this reads as photographic (gradients, photos, hero art): a 256-color palette bands it.
PHOTO_COLORS = 4096
PNG_STEPS = [{"format": "PNG", "colors": c} for c in (256, 128, 64, 32)]
# JPEG quality 88 to 82 at 4:4:4 (subsampling 0) first; 4:2:0 (subsampling 2) only when 4:4:4 cannot fit.
JPEG_STEPS = [{"format": "JPEG", "quality": q, "subsampling": sub, "progressive": True}
              for sub, qs in ((0, (88, 86, 84, 82)), (2, (86, 84, 82))) for q in qs]


def _encode(im, step):
    from PIL import Image
    kw = dict(step)
    colors = kw.pop("colors", None)
    if colors:
        im = im.quantize(colors=colors, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.NONE)
    buf = io.BytesIO()
    im.save(buf, optimize=True, **kw)
    return buf.getvalue()


def _fit(im, steps, budget):
    """Best step that fits the budget; when even the last step is over, scale down and retry.
    Returns (bytes, image). Scaling jumps by the size ratio (bytes track pixel count), never under 320 wide."""
    from PIL import Image
    while True:
        for step in steps:
            data = _encode(im, step)
            if len(data) <= budget:
                return data, im
        k = min(.9, (budget / len(data)) ** .5 * .95)
        if im.width <= 320:
            return data, im
        w = max(320, round(im.width * k))
        im = im.resize((w, max(1, round(im.height * w / im.width))), Image.LANCZOS)


def shrink(p, max_kb=600, width=None, crop_height=None):
    """Re-encode a shot to fit max_kb. Flat UI and diagrams become a 256-color PNG; photographic shots
    become a progressive JPEG, since a palette bands their gradients. Returns (bytes, [w, h], out_path).
    The extension follows the format (.png or .jpg); when it changes, the old file is removed."""
    from PIL import Image
    with Image.open(p) as src:
        im = src.convert("RGB")
    if width and im.width > width:
        im = im.resize((width, round(im.height * width / im.width)), Image.LANCZOS)
    if crop_height and im.height > crop_height:
        im = im.crop((0, 0, im.width, crop_height))
    photo = im.getcolors(PHOTO_COLORS) is None
    out = str(Path(p).with_suffix(".jpg" if photo else ".png"))
    if os.path.abspath(out) != os.path.abspath(p) and os.path.exists(out):
        raise FileExistsError(f"{out} already exists; move it or {p} first")
    data, im = _fit(im, JPEG_STEPS if photo else PNG_STEPS, max_kb * 1024)
    Path(out).write_bytes(data)
    if os.path.abspath(out) != os.path.abspath(p):
        os.remove(p)
    return len(data), list(im.size), out


# Blank canvas: a run of identical rows (or columns) longer than this is cut down to it. Diagrams and mocks are
# shot at a fixed viewport, so most of the frame under the content is one flat color.
TRIM_KEEP = 32


def _runs_keep(lines, keep):
    """Indexes to keep: every line, except that a run of identical lines keeps only its first `keep`."""
    out, run = [], 0
    for i, ln in enumerate(lines):
        run = run + 1 if i and ln == lines[i - 1] else 1
        if run <= keep:
            out.append(i)
    return out


def blank_share(p):
    """Share (0 to 1) of an image's rows that sit in a run of identical rows longer than TRIM_KEEP."""
    from PIL import Image
    with Image.open(p) as src:
        im = src.convert("RGB")
    rows = [im.crop((0, y, im.width, y + 1)).tobytes() for y in range(im.height)]
    return 1 - len(_runs_keep(rows, TRIM_KEEP)) / max(1, len(rows))


def trim(p, keep=TRIM_KEEP):
    """Cut blank canvas out of a shot: runs of identical rows, then of identical columns, keep only `keep` px.
    Content keeps its scale, so text stays as readable as it was. Writes the file in place and returns
    (old [w, h], new [w, h], xmap, ymap); the maps take an old pixel coordinate to the new one."""
    from PIL import Image
    with Image.open(p) as src:
        im = src.convert("RGB")
    W, H = im.size
    ys = _runs_keep([im.crop((0, y, W, y + 1)).tobytes() for y in range(H)], keep)
    if len(ys) < H:
        out = Image.new("RGB", (W, len(ys)))
        for i, y in enumerate(ys):
            out.paste(im.crop((0, y, W, y + 1)), (0, i))
        im = out
    xs = _runs_keep([im.crop((x, 0, x + 1, im.height)).tobytes() for x in range(W)], keep)
    if len(xs) < W:
        out = Image.new("RGB", (len(xs), im.height))
        for i, x in enumerate(xs):
            out.paste(im.crop((x, 0, x + 1, im.height)), (i, 0))
        im = out

    def mapper(kept, n):
        import bisect
        return lambda v: bisect.bisect_left(kept, min(max(0, v), n))
    if len(ys) < H or len(xs) < W:
        im.save(p, optimize=True)
    return [W, H], list(im.size), mapper(xs, W), mapper(ys, H)


def trim_shot(shot, xmap, ymap, size):
    """Move a shot's callout boxes through trim()'s maps and set its px to the trimmed size."""
    for c in shot.get("callouts") or []:
        x, y, w, h = c["box"]
        x0, y0, x1, y1 = xmap(x), ymap(y), xmap(x + w), ymap(y + h)
        c["box"] = [x0, y0, max(1, x1 - x0), max(1, y1 - y0)]
    shot["px"] = size


def set_px(shot, size):
    """Set a shot's px to the file's size, scaling its callout boxes with it (the page places hotspots in px
    space). Returns True when anything changed."""
    px = shot.get("px")
    if px == size:
        return False
    if px and px[0]:
        k = size[0] / px[0]
        for c in shot.get("callouts") or []:
            c["box"] = [round(v * k) for v in c["box"]]
    shot["px"] = size
    return True


def update_shots(moves):
    """After shrink: moves is [(old, new, [w, h])]. Point pack shots and crops at old to new and fix px and
    callout boxes. Each pack is read once and saved only when it changed. Returns the projects touched."""
    moves = {os.path.abspath(o): (os.path.abspath(n), size) for o, n, size in moves}
    moves.update({n: (n, size) for n, size in list(moves.values())})
    touched = []
    for pk in all_packs():
        hit = False
        for _, s in pack_shots(pk):
            m = moves.get(os.path.abspath(s.get("path") or ""))
            if m:
                hit |= s["path"] != m[0] or bool(s.pop("asset_url", None))  # the published copy is the old image
                s["path"] = m[0]
                hit |= set_px(s, m[1])
            for c in s.get("callouts") or []:
                cm = c.get("crop_path") and moves.get(os.path.abspath(c["crop_path"]))
                if cm:
                    hit |= c["crop_path"] != cm[0] or bool(c.pop("crop_url", None))
                    c["crop_path"] = cm[0]
        if hit:
            save_pack(pk)
            touched.append(pk["project"])
    return touched


def vendor(script, args):
    return subprocess.run([sys.executable, str(VENDOR / script)] + args, text=True)


# ---------- CLI ----------

def cmd_init(a):
    p = pack_path(a.project)
    if p.exists():
        die(f"{p} already exists")
    (pack_dir(a.project) / "shots").mkdir(parents=True, exist_ok=True)
    save_pack({"project": a.project, "title": a.title, "template_version": TEMPLATE_VERSION,
               "owner_session": None, "done_without_asking": [], "fyi": [], "decisions": []})
    print(p)


def cmd_check(a):
    res = check(a.topic, a.days, not a.no_transcripts)
    if a.json:
        print(json.dumps(res, indent=1, ensure_ascii=False))
        return
    print(f"Searched for {' '.join(res['stems'])}: " + "; ".join(res["searched"]))
    if not res["hits"]:
        print("No earlier answer found. history_check.result: none")
    for h in res["hits"]:
        print(f"- [{h['source']}] {h.get('date_local') or 'no date'}: {h.get('words') or h.get('text')}")
        if h.get("text") and h.get("words"):
            print(f"    {'card' if h['source'] == 'pack' else 'rule'}: {h['text']}")
        print(f"    {h['path']}")


def cmd_backfill_log(a):
    added = backfill_log(a.dry_run)
    for line in added:
        print(("would log " if a.dry_run else "logged ") + line)
    print(f"{len(added)} closed card(s) {'missing from' if a.dry_run else 'added to'} decisions.jsonl")


def cmd_add(a):
    pack = load_pack(a.project)
    d = read_json(a.file)
    prev = next((x for x in pack["decisions"] if x.get("id") == d.get("id")), None)
    if isinstance(d, dict) and is_open(d):
        hc = d.get("history_check") if isinstance(d.get("history_check"), dict) else None
        if a.override_history:
            if hc is not None:
                hc["override_at"] = iso(now_utc())
        else:
            hits = prior_answers(a.project, d)
            if hits:
                print(f"refused {d.get('id')}: already answered on this topic, do not ask again:", file=sys.stderr)
                for h in hits:
                    print("  - " + hit_line(h), file=sys.stderr)
                    print("    " + h["path"], file=sys.stderr)
                print("Act on that answer. Only if a new fact makes the question new: "
                      f"decision-pack add {a.project} {a.file} --override-history", file=sys.stderr)
                sys.exit(1)
    if isinstance(d, dict):
        # Every card added from now on is held to the new face; older cards already in a pack keep loading.
        d.setdefault("card_format", schema.FACE_FORMAT)
        if not prev or prev.get("version") != d.get("version") or not prev.get("version_at"):
            d["version_at"] = iso(now_utc())
        else:
            d.setdefault("version_at", prev.get("version_at"))
        if prev and prev.get("first_shown_at"):
            d.setdefault("first_shown_at", prev["first_shown_at"])
        if getattr(a, "written_by", None):
            d["written_by"] = a.written_by
    ds = [x for x in pack["decisions"] if x.get("id") != d.get("id")]
    pack["decisions"] = ds + [d]
    save_pack(pack)
    errs = schema.validate_decision(d, d.get("id", "decision"))
    if isinstance(d, dict) and d.get("status") in ("open", "needs_material"):
        errs += lint_face(d, pack)
    print("\n".join(errs) or f"added {d.get('id')}")


def cmd_vet(a):
    """The main session read each card cold, from the face only, and it passed: set vetted_at."""
    if os.environ.get("CLAUDE_AGENT_NAME") or os.environ.get("DP_SUBAGENT"):
        die("vet is for the main session only: subagents draft cards, the main session vets and publishes them", 2)
    pack = load_pack(a.project)
    stamp = iso(now_utc())
    for did in a.ids:
        d = find(pack, did)
        errs = lint_face(d, pack)
        if errs:
            die(f"{did} fails the card face, rewrite it first:\n" + "\n".join(errs))
        d["vetted_at"] = stamp
    save_pack(pack)
    print("vetted: " + ", ".join(a.ids))


def sweep(bad=None):
    """[(project, url, [errors], [warnings])] for every pack with open cards. A new rule reaches cards already open."""
    out = []
    for r in local_rows(bad):
        if not r["open"]:
            continue
        try:
            pk = load_pack(r["project"])
        except SystemExit:
            continue
        face, _, warns = lint_split(pk)
        old = [w for w in warns if "old card, not yet on the new face" in w]
        if face or old:
            out.append((r["project"], r.get("url"), face, old))
    return out


def cmd_sweep(a):
    rows = sweep()
    if not rows:
        if not a.quiet:
            print("sweep clean: every open card meets the card rules")
        return
    for project, url, face, old in rows:
        print(f"{project}: {len(face)} card-rule error(s), {len(old)} old card(s) to rewrite" + (f" ({url})" if url else ""))
        for e in face + old:
            print("  - " + e)
    sys.exit(1)


def cmd_shoot(a):
    if not (a.out or a.project):
        die("pass --project or --out")
    out = a.out or str(pack_dir(a.project) / "shots")
    args = [a.url, "--out", out, "--name", a.name, "--widths"] + [str(w) for w in a.widths]
    if a.storage_state:
        args += ["--storage-state", a.storage_state]
    if a.before_shot:
        args += ["--before-shot"] + a.before_shot
    if a.box:
        args += ["--box"] + a.box
    r = vendor("shoot.py", args)
    if r.returncode:
        sys.exit(r.returncode)
    for w in a.widths:
        bj = Path(out) / f"{a.name}-{w}.boxes.json"
        xmap = ymap = (lambda v: v)
        if a.trim:  # diagrams, charts and mocks: cut the blank viewport under and beside the content
            old_px, new_px, xmap, ymap = trim(str(Path(out) / f"{a.name}-{w}.png"))
            print(f"{a.name}-{w}.png trimmed {old_px[0]}x{old_px[1]} -> {new_px[0]}x{new_px[1]}")
        if bj.exists():
            boxes = read_json(bj)
            for b in boxes:
                x0, y0, x1, y1 = xmap(b["x"]), ymap(b["y"]), xmap(b["x"] + b["w"]), ymap(b["y"] + b["h"])
                b.update(x=x0, y=y0, w=max(1, x1 - x0), h=max(1, y1 - y0))
            write_json(Path(out) / f"{a.name}-{w}.callouts.json",
                       [{"n": i, "box": [b["x"], b["y"], b["w"], b["h"]], "note": ""} for i, b in enumerate(boxes, 1)])
            print(f"starting callouts: {Path(out) / f'{a.name}-{w}.callouts.json'} (fill in each note)")


def cmd_mark(a):
    args = ["mark", a.input, a.callouts, a.output] + (["--scale", str(a.scale)] if a.scale != 1 else [])
    r = vendor("annotate.py", args)
    if r.returncode:
        sys.exit(r.returncode)
    cs = read_json(a.callouts)
    write_json(a.output[:-4] + ".callouts.json" if a.output.endswith(".png") else a.output + ".callouts.json",
               {"px": png_size(a.output), "callouts": cs})


def cmd_pair(a):
    r = vendor("annotate.py", ["pair", a.before, a.after, a.output, "--title", a.title or ""])
    if r.returncode:
        sys.exit(r.returncode)
    if a.trim:
        old_px, new_px, _, _ = trim(a.output)
        print(f"{a.output} trimmed {old_px[0]}x{old_px[1]} -> {new_px[0]}x{new_px[1]}")


def cmd_crop(a):
    base = Path(a.input)
    cdir = base.parent / "crops"
    cdir.mkdir(exist_ok=True)
    prefix = str(cdir / (base.stem + "-c"))
    r = vendor("annotate.py", ["crop", a.input, a.callouts, prefix])
    if r.returncode:
        sys.exit(r.returncode)
    for f in glob.glob(prefix + "-*.png"):
        n = f[len(prefix) + 1:-4]
        dst = cdir / f"{base.stem}-c{n}.png"
        os.replace(f, dst)
        print(dst)


def cmd_shrink(a):
    moves = []
    try:
        for p in a.image:
            try:
                size, px, out = shrink(p, a.max_kb, a.width, a.crop_height)
            except FileExistsError as e:
                die(str(e))
            print(f"{out}: {size // 1024} KB, {px[0]}x{px[1]}" + (f"  OVER {a.max_kb} KB" if size > a.max_kb * 1024 else ""))
            moves.append((p, out, px))
    finally:  # record every finished move, even when a later image fails
        for project in update_shots(moves):
            print(f"pack {project}: shots updated")


def cmd_trim(a):
    """Cut blank canvas out of shots and fix every pack that uses them (px, callout boxes, published copy)."""
    done = {}
    for p in a.image:
        old, new, xmap, ymap = trim(p)
        print(f"{p}: {old[0]}x{old[1]} -> {new[0]}x{new[1]}")
        if new != old:
            done[os.path.abspath(p)] = (new, xmap, ymap)
    for pk in all_packs():
        hit = False
        for _, s in pack_shots(pk):
            m = done.get(os.path.abspath(s.get("path") or ""))
            if m and s.get("px") != m[0]:
                trim_shot(s, m[1], m[2], m[0])
                s.pop("asset_url", None)  # the published copy is the old image
                hit = True
        if hit:
            save_pack(pk)
            print(f"pack {pk['project']}: shots updated")


def cmd_viewed(a):
    packs = [load_pack(a.project)] if a.project else all_packs()
    target = os.path.abspath(a.png)
    hit = False
    for pk in packs:
        for did, s in pack_shots(pk):
            if (did == a.id or a.id == "*") and os.path.abspath(s.get("path") or "") == target:
                s["viewed"] = True
                if os.path.isfile(target):
                    set_px(s, png_size(target))
                hit = True
        if hit:
            save_pack(pk)
            print(f"viewed: {a.id} {target}")
            return
    die(f"no shot {target} on {a.id}")


def cmd_lint(a):
    errs, warns = lint(load_pack(a.project), override_history=a.override_history)
    for w in warns:
        print("warning: " + w)
    for e in errs:
        print("error: " + e)
    print("lint clean" if not errs else f"{len(errs)} error(s)")
    sys.exit(1 if errs else 0)


def cmd_render(a):
    if not getattr(a, "export", False):
        print("decision-pack: render is for the rare shared copy now; use `decision-pack export-artifact "
              f"{a.project}` (the local page needs no render: `decision-pack publish {a.project}`)", file=sys.stderr)
    pack = load_pack(a.project)
    res, errs, warns = render(pack)
    for w in warns:
        print("warning: " + w)
    if errs:
        for e in errs:
            print("error: " + e)
        die("render blocked by lint")
    try:
        files = seed(pack, read_json(a.versions) if a.versions else None)
    except SeedError as e:
        die(str(e))
    print(json.dumps({"page": res["page"], "files_json": res["files_json"], "n_files": len(res["files"]),
                      "seed_batches": files,
                      "capabilities": CAPABILITIES}, indent=1))


def cmd_export_artifact(a):
    """The rare public share: the old Artifact render + seed + capabilities. Answers come back with
    `poll --new <project> <dump.json>` (references/artifact-export.md)."""
    a.export = True
    cmd_render(a)


CAPABILITIES = {"db": {"rules": [{"path": "meta", "read": "view", "write": "admin"},
                                 {"path": "decisions", "read": "view", "write": "admin"},
                                 {"path": "responses", "read": "view", "write": "owner"}]},
                "user": {}, "comments": {"customAnchors": True}, "assets": {}}


def cmd_seed(a):
    print("decision-pack: seed is only for an artifact export (decision-pack export-artifact)", file=sys.stderr)
    pack = load_pack(a.project)
    face, errs, _ = lint_split(pack)
    if face or (errs and not a.force):
        errs = face + errs
        for e in errs:
            print("error: " + e)
        die("seed blocked by lint")
    try:
        files = seed(pack, read_json(a.versions) if a.versions else None, a.only, no_meta=a.no_meta)
    except SeedError as e:
        die(str(e))
    for f in files:
        print(f)


def cmd_ingest(a):
    pack = load_pack(a.project)
    res = map_chat(pack, a.text)
    if a.apply:
        resp = []
        for ans in res["answers"]:
            r = record(a.project, ans["id"], ans["choice_key"], kind=ans["kind"], source=a.source, words=ans["words"],
                       use_tw=not a.no_tw)
            resp.append(response_doc(pack, ans, a.source, r["row"]["answered_at"]))
        for doc in resp:
            write_json(outbox(a.project) / f"responses-{doc['decision_id']}.json", doc)
        res["response_files"] = [str(outbox(a.project) / f"responses-{d['decision_id']}.json") for d in resp]
    print(json.dumps(res, indent=1, ensure_ascii=False))


def response_doc(pack, ans, source, answered_at):
    d = find(pack, ans["id"])
    o = option(d, ans["choice_key"])
    return {"decision_id": d["id"], "decision_version": d.get("version", 1), "kind": ans["kind"],
            "choice_key": ans["choice_key"], "choice_label": o["button"] if o else None,
            "was_recommended": bool(o and o.get("recommended")), "note": ans["words"], "regions": [], "asset_ids": [],
            "source": source, "answered_by": None, "answered_at": answered_at, "answered_at_local": fmt_local(answered_at),
            "sent_at": None}


def cmd_record(a):
    res = record(a.project, a.id, a.choice, kind=a.kind, source=a.source, words=a.words or "",
                 regions=json.loads(a.regions) if a.regions else None,
                 asset_ids=a.asset_ids.split(",") if a.asset_ids else None, answered_at=a.answered_at,
                 standing=a.standing, decision_version=a.decision_version, use_tw=not a.no_tw)
    print(json.dumps(res, indent=1, ensure_ascii=False))
    if load_pack(a.project).get("local"):
        print("the local page updates by itself (no page step)", file=sys.stderr)
    else:
        print(f"next: ArtifactData update collection=decisions doc_id={a.id} file_path={res['page_update']} "
              f"if_version=<fresh get>, then: decision-pack mirrored {a.project} {a.id} page", file=sys.stderr)


def cmd_mirrored(a):
    pack = load_pack(a.project)
    d = find(pack, a.id)
    d.setdefault("mirrors", {})[a.what] = True
    save_pack(pack)
    if a.what == "page" and pack.get("local"):
        print(f"{a.id}: nothing to do on the local server (the pack.json write is the page update)")
    else:
        print(f"{a.id}: mirrors.{a.what} = true")


def cmd_outcome(a):
    if a.status:
        res = resolve(a.project, a.id, a.status, a.text, choice_key=a.choice, use_tw=not a.no_tw)
        print(res["page_update"])
        return
    pack = load_pack(a.project)
    d = find(pack, a.id)
    d["outcome"] = dict(d.get("outcome") or {}, result=a.text)
    d.setdefault("mirrors", {})["page"] = bool(pack.get("local"))
    save_pack(pack)
    print(page_update_file(pack, d))
    if is_open(d):
        print(f"{a.id} is still {d['status']}: an outcome alone does not close it. Close it: "
              f"{resolve_hint(a.project, a.id, a.text)}", file=sys.stderr)


def cmd_resolve(a):
    res = resolve(a.project, a.id, a.status, a.outcome, choice_key=a.choice, use_tw=not a.no_tw)
    print(json.dumps(res, indent=1, ensure_ascii=False))


def cmd_due(a):
    """With --responses, or on a pack on the local server (its store is the page), this records the user's answers
    first and then applies past-due defaults. Otherwise it only reports: a default never applies unread."""
    if a.responses and not a.project:
        die("--responses needs a project")
    packs = [load_pack(a.project)] if a.project else all_packs()
    out, unread = [], False
    for pk in packs:
        if a.responses:
            resp = normalize_responses(a.responses)
        elif pk.get("local"):
            resp = store_responses(pk["project"])
        else:
            resp, unread = None, True
        r = due(pk, use_tw=not a.no_tw, responses=resp)
        out += r["lines"]
    if unread and out:
        out.append("Run sync first: decision-pack sync <project> --apply records their answers, then applies defaults.")
    print("\n".join(out) or "nothing due")


def cmd_status(a):
    s = status_summary()
    if a.line:
        print(s["line"])
        return
    import daemon_ctl
    d = daemon_ctl.read_daemon()
    h = daemon_ctl.health(d)
    print(s["line"])
    if h:
        q = h.get("queue") or {}
        print(f"daemon: running on http://127.0.0.1:{h['port']}/ (v{h['version']}, pid {h['pid']}) · "
              f"{q.get('pending', 0)} queued, {q.get('claimed', 0)} out · {len(h.get('receivers') or [])} session(s) listening")
    else:
        print(f"daemon: not running (start it: decision-pack ensure; log: {store.state_path('daemon.log')})")
    queued = {}
    try:
        for m in store.Queue().pending():
            queued[m["project"]] = queued.get(m["project"], 0) + 1
    except Exception:
        pass
    for pk in all_packs():
        ds = decisions(pk)
        o = sum(1 for d in ds if is_open(d))
        where = local_url(pk["project"]) if pk.get("local") else "not on the local server (decision-pack migrate)"
        q = f" · {queued[pk['project']]} queued" if queued.get(pk["project"]) else ""
        print(f"- {pk['project']}: {o} open, {len(ds) - o} closed · {where}{q}")
        for d in ds:
            m = d.get("mirrors") or {}
            if outcome_but_open(d):
                print(f"    {d['id']} has an outcome but is still {d['status']}: "
                      f"{resolve_hint(pk['project'], d['id'], d['outcome']['result'])}")
            if is_unclosed(d, bool(pk.get("local"))):
                miss = [k for k in mirror_keys(bool(pk.get("local"))) if not m.get(k)]
                print(f"    {d['id']} not closed: {', '.join(miss)}")


def cmd_sync_plan(a):
    pack = load_pack(a.project)
    if not a.responses:
        steps = []
        if not pack.get("local"):
            steps.append(f"0. decision-pack migrate {a.project}  (puts the pack on the local server; its old page is gone)")
        steps += [
            f"1. decision-pack sync {a.project}  (what is new on the page; the monitor line names the same pack)",
            f"2. decision-pack sync {a.project} --apply  (records their answers first, then applies any past-due default;"
            " never run due on its own)",
            f"3. For each recorded answer, act on it. record already wrote the log, the ledger rule and the Todo Watch"
            f" close; check `decision-pack status` for any card still not closed. Uploaded images are under"
            f" {pack_dir(a.project) / 'store' / 'assets'}: Read them."]
        print("\n".join(steps))
        return
    new = sync_plan(pack, normalize_responses(a.responses))
    if not a.apply:
        print(json.dumps(new, indent=1, ensure_ascii=False))
        return
    print(json.dumps(apply_new(a.project, new, use_tw=not a.no_tw), indent=1, ensure_ascii=False))


def apply_new(project, new, use_tw=True):
    out = [apply_response(project, r, use_tw=use_tw) for r in new]
    # The user's answers are recorded above, so defaults apply only to cards still open after them.
    d = due(load_pack(project), use_tw=use_tw, responses=[])
    recorded = []
    for x in out:
        rec = {"id": x["row"]["id"], "choice": x["row"]["choice_key"], "kind": x["row"]["kind"],
               "words": x["row"]["words"], "stale": x["stale"], "status": x["status"]}
        rec.update({k: x[k] for k in ("read_as", "action") if x.get(k)})
        recorded.append(rec)
    res = {"recorded": recorded, "defaults": d["lines"]}
    actions = [x["action"] for x in out if x.get("action")]
    if actions:
        res["actions"] = actions
    return res


def preview_response(project, r):
    """A new answer as sync (without --apply) prints it: what a free-text note will read as, or the action it asks."""
    out = dict(r)
    kind, note = r.get("kind"), (r.get("note") or "").strip()
    intent = note_intent(kind, note)
    if intent == "drop":
        out["read_as"] = f'dropped: read from the note "{note}" (sync --apply closes it)'
    elif intent == "action":
        out["action"] = answer_action(project, r.get("decision_id"), kind, note)
    return out


def cmd_tw_link(a):
    pack = load_pack(a.project)
    if a.set:
        d = find(pack, a.set)
        d["todo_watch"] = {"task": a.task, "ledger": a.ledger}
        save_pack(pack)
        print(f"{a.set}: todo_watch = {d['todo_watch']}")
        return
    url = local_url(a.project)
    open_ds = [d for d in decisions(pack) if d.get("status") in ("open", "needs_material")]
    print(f"Parent: TaskCreate subject='Decide: {pack['title']} ({len(open_ds)})'")
    for d in open_ds:
        shots = [s for s in all_shots(d) if s.get("width") == 1440] + [s for s in all_shots(d) if s.get("width") == 390]
        rec = recommended(d) or {}
        print(f"\n## {d['id']}\nTaskCreate subject='{d['id']}: {d['title']}' description:\n{tw_description(pack, d)}")
        print(f"tw task when '#<N>' --waiting-on-you --under '#<parent>'")
        att = " ".join(f"'{s['path']}'" for s in shots[:2])
        print(f"tw task attach '#<N>' {att} '{url}#d-{d['id']}' --caption \"My pick: {rec.get('button', '')}\"")
        print(f"decision-pack tw-link {a.project} --set {d['id']} --task '#<N>' --ledger L<n>")


def cmd_local(a):
    print(local_html(load_pack(a.project)))


def cmd_register(a):
    """With no URL: the local register step of publish (no lint). A URL (positional, as before, or --artifact)
    is a shared export's address, kept as shared_url. --wake and --account are accepted and ignored."""
    pack = load_pack(a.project)
    shared = a.artifact or a.url
    if shared:
        pack["shared_url"] = shared
    publish_local(pack, a.session, ensure=False)
    print(f"{a.project} -> {local_url(a.project)}" + (f" · shared copy {shared}" if shared else ""))


def cmd_poll(a):
    if a.cron_prompt:
        print(cron_prompt())
        return
    if a.unreadable:
        print(f"{a.unreadable}: nothing to mark. Packs live on the local server now and every account can read them.")
        return
    if a.new:
        project, docs = a.new[0], (a.new[1] if len(a.new) > 1 else None)
        if docs is None:
            seen = store_responses(project)
        else:
            try:
                seen = json.loads(docs)
            except ValueError as e:
                die(f"--new needs a JSON list of {{decision_id, answered_at}}: {e}")
            if isinstance(seen, dict):  # a whole query result
                seen = seen.get("documents") or seen.get("docs") or seen.get("results") or [seen]
            seen = normalize_responses_list(seen)
        print(json.dumps([{"decision_id": r.get("decision_id"), "answered_at": r.get("answered_at")}
                          for r in sync_plan(load_pack(project), seen)]))
        return
    bad = []
    rows = local_rows(bad)
    if a.local:
        for r in rows:
            if r["unsynced"]:
                print(f"{r['project']}: {len(r['unsynced'])} new answer{'s' if len(r['unsynced']) != 1 else ''} "
                      f"({', '.join(r['unsynced'])}) — run: decision-pack sync {r['project']} --apply")
        return
    if a.json:
        # `watch` stays [] for packs on the local server: an old poll cron reads it, and an empty list makes that
        # cron delete itself (its db_query on an artifact slug can no longer work). The packs are under `local`.
        out = {"watch": [], "local": [{"project": r["project"], "url": r["url"], "unsynced": len(r["unsynced"])}
                                      for r in rows if r["watch"]]}
        if bad:
            out["errors"] = bad
        print(json.dumps(out))
        return
    live = [r for r in rows if r["watch"]]
    out = [f"decision-pack poll · {len(live)} with open cards or new answers"]
    for r in live:
        out.append(f"{r['project']}: {len(r['open'])} open · {len(r['unsynced'])} new answer(s) · {r['url'] or 'not migrated'}")
    print("\n".join(out) + "".join(f"\nunreadable file: {b}" for b in bad))


def cmd_sent(a):
    pack = load_pack(a.project)
    t = iso(now_utc())
    for d in pack["decisions"]:
        if d.get("status") == "open" and not d.get("sent_at"):
            d["sent_at"] = t
    save_pack(pack)
    print(f"sent_at {fmt_local(t)}")


# ---------- hooks (settings.json command hooks; see README "Hooks") ----------

ASK_RE = re.compile(r"(?i)\b(want me to|should i|shall i|do you want|would you like|which (one|do you|would you)|"
                    r"your call|ok to|okay to|let me know (if|which|whether|what))\b")
PACK_LINK_RE = re.compile(r"(claude\.ai/(code/)?artifact/|https?://(127\.0\.0\.1|localhost):478\d\d/p/|decision-pack|/decision-pack)")


def last_assistant_text(hook_input):
    """The final assistant message: the hook input's last_assistant_message, else the transcript tail."""
    msg = hook_input.get("last_assistant_message")
    if isinstance(msg, str) and msg.strip():
        return msg
    tp = hook_input.get("transcript_path")
    if not tp or not os.path.isfile(tp):
        return ""
    try:
        with open(tp, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - 512 * 1024))
            lines = fh.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return ""
    for ln in reversed(lines):
        try:
            obj = json.loads(ln)
        except ValueError:
            continue
        if obj.get("type") != "assistant" or obj.get("isSidechain"):
            continue
        content = (obj.get("message") or {}).get("content")
        if isinstance(content, str):
            text = content
        else:
            text = "\n".join(c.get("text", "") for c in content or [] if isinstance(c, dict) and c.get("type") == "text")
        if text.strip():
            return text
    return ""


def asks_in_chat(text):
    """True when the message ends by asking the user something and carries no pack link."""
    if not text or PACK_LINK_RE.search(text):
        return False
    lines = [ln.strip().strip("*_`> ").strip() for ln in text.strip().splitlines() if ln.strip()]
    tail = lines[-3:]
    if any(ln.endswith("?") for ln in tail):
        return True
    return any(ASK_RE.search(ln) for ln in tail)


def hook_stop(hook_input):
    """Stop hook: flag a final message that asks the user a question in chat with no pack link. Blocks once;
    stop_hook_active (set on the retry) lets the turn end, so it can never loop."""
    if hook_input.get("stop_hook_active") or str(setting("DP_STOP_HOOK", "stop_hook") or "").lower() == "off":
        return None
    if not asks_in_chat(last_assistant_text(hook_input)):
        return None
    return {"decision": "block",
            "reason": "decision-pack: your last message asks the user a question in chat. Questions for the user go through "
                      "the decision-pack skill (a card with a picture and answer buttons), never chat text. Build or "
                      "update the pack and end with one line plus the pack link. If it was not a question for the user, "
                      "ignore this note and act on any other Stop note; with none, you may end the turn."}


def cron_note_once(sid):
    """True the first time a session asks: the old-cron notice is said once per session (a resumed one included)."""
    note = store.state_path("cron-note-sessions.json")
    try:
        with store.file_lock(note.with_suffix(".lock")):
            seen = read_json(note, []) or []
            if sid in seen:
                return False
            store.write_json_atomic(note, (seen + [sid])[-500:])
    except OSError:
        pass
    return True


def hook_session_start(hook_input=None):
    """SessionStart hook: plain stdout goes into the model's context. It starts the daemon (in the background),
    names each pack with open cards and its local page and the answers waiting in this cwd. It never takes a pack
    over (see adopt). Past-due defaults are only named here, never applied."""
    import daemon_ctl
    hook_input = hook_input or {}
    sid = None if daemon_ctl.is_child() else (hook_input.get("session_id") or daemon_ctl.session_id())
    cwd = os.path.realpath(hook_input.get("cwd") or os.getcwd())
    if not daemon_off():
        daemon_ctl.ensure_bg()
    bad = []
    # No adopting: a session that merely starts in a pack's folder (often an unrelated background job) never takes its
    # answers. The page's session picker, or the configured default_session, says who does.
    adopted = []
    lines, waiting = [], []
    for r in local_rows(bad):
        if not (r["open"] or r["unclosed"] or r["unsynced"]):
            continue
        pk = load_pack(r["project"])
        due_r = due(pk, responses=None)
        bits = [f"{len(r['open'])} open"]
        if r["unsynced"]:
            bits.append(f"{len(r['unsynced'])} new answer{'s' if len(r['unsynced']) != 1 else ''}")
        if due_r["past_due"]:
            bits.append(f"past due: {', '.join(due_r['past_due'])}")
        if due_r["stuck"]:
            bits.append(f"one-way waiting 24 h+: {', '.join(due_r['stuck'])}")
        if r["unclosed"]:
            bits.append(f"not closed: {', '.join(r['unclosed'])}")
        if r["local"]:
            lines.append(f"- {r['project']} ({' · '.join(bits)}): {r['url']} · read back: `decision-pack sync {r['project']}`")
            loc_cwd = (pk.get("local") or {}).get("cwd")
            if r["unsynced"] and loc_cwd and os.path.realpath(loc_cwd) == cwd:
                waiting.append(f"{len(r['unsynced'])} answer{'s' if len(r['unsynced']) != 1 else ''} waiting in {r['project']}")
        else:
            lines.append(f"- {r['project']} ({' · '.join(bits)}): not on the local server yet; "
                         f"`decision-pack migrate {r['project']}`, then `decision-pack sync {r['project']}`")
    out = []
    if lines:
        out.append("decision-pack: decision pages on the local server. The monitor brings new answers to this session; "
                   "read them back with `decision-pack sync <project> --apply` before any new ask. Defaults apply only "
                   "inside sync --apply, after their answers.\n" + "\n".join(lines))
    if waiting:
        out.append("decision-pack: " + "; ".join(waiting) + ".")
    if adopted:
        out.append("decision-pack: this session now owns " + ", ".join(adopted) + " (their owner session is gone).")
    if lines and sid and cron_note_once(sid):
        out.append("decision-pack: an old decision-pack poll cron may exist in this session from before the local "
                   "server; CronDelete it (the monitor delivers answers now).")
    try:
        swept = sweep()
    except Exception:  # a broken pack never stops the session from starting
        swept = []
    if swept:
        out.append("decision-pack: open cards that break the card rules (card-rules.md). Rewrite or close them before "
                   "he reads them; the page shows them as 'I'm rewriting this card':\n" +
                   "\n".join(f"- {pj}: {len(f)} error(s), {len(o)} old card(s); run `decision-pack lint {pj}`"
                             for pj, _, f, o in swept))
    if bad:
        out.append("decision-pack: skipped files that are not readable packs:\n" + "\n".join(f"- {b}" for b in bad))
    return "\n".join(out)


def cmd_hook(a):
    hook_input = {}
    try:
        if not sys.stdin.isatty():
            hook_input = json.loads(sys.stdin.read() or "{}")
    except (ValueError, OSError):
        hook_input = {}
    if not isinstance(hook_input, dict):
        hook_input = {}
    if a.event == "session-start":
        out = hook_session_start(hook_input)
        if out:
            print(out)
        return
    res = hook_stop(hook_input)
    if res:
        print(json.dumps(res))


# ---------- local server commands ----------

def cmd_publish(a):
    pack = load_pack(a.project)
    face, errs, warns = lint_split(pack)
    for w in warns:  # stderr: stdout is just the URL, for scripts
        print("warning: " + w, file=sys.stderr)
    if face:
        for e in face:
            print("error: " + e, file=sys.stderr)
        die("publish blocked: rewrite these cards to card-rules.md (--force never skips the card face)")
    if errs and not a.force:
        for e in errs:
            print("error: " + e, file=sys.stderr)
        die("publish blocked by lint (--force skips picture and file checks only)")
    url, d = publish_local(pack, a.session, a.cwd)
    print(url)
    if not d and not daemon_off():
        print(f"warning: the daemon is not running; see {store.state_path('daemon.log')}", file=sys.stderr)


def cmd_url(a):
    load_pack(a.project)
    if a.cmd == "open" and not daemon_off():
        import daemon_ctl
        daemon_ctl.ensure(quiet=True)
    url = local_url(a.project) + (f"#d-{a.id}" if getattr(a, "id", None) else "")
    print(url)
    if a.cmd == "open":
        opener = "open" if sys.platform == "darwin" else "xdg-open"
        try:
            subprocess.run([opener, url], check=False, timeout=10)
        except (OSError, subprocess.TimeoutExpired) as e:
            print(f"could not open a browser ({e}); the URL is above", file=sys.stderr)


def cmd_sync(a):
    """Read the page's answers from the local store: print what is new, or with --apply record it (then defaults)."""
    pack = load_pack(a.project)
    q = marks = None
    if a.apply:
        try:  # before the store read: a batch that changes after this holds an answer this sync did not see
            q = store.Queue()
            marks = q.answer_marks(a.project)
        except Exception as e:
            q = None
            print(f"warning: queue not readable ({e})", file=sys.stderr)
    new = sync_plan(pack, store_responses(a.project))
    comments = [t for t in store.list_comments(pack_dir(a.project)) if not t.get("resolved")]
    if not a.apply:
        print(json.dumps([preview_response(a.project, r) for r in new], indent=1, ensure_ascii=False))
        if new:
            print(f"next: decision-pack sync {a.project} --apply", file=sys.stderr)
        return
    try:
        res = apply_new(a.project, new, use_tw=not a.no_tw)
        if q:
            try:
                res["queue_cleared"] = q.mark_synced(marks)
            except Exception as e:  # the answers are recorded; a stale queue row only wakes the session once more
                res["queue_error"] = str(e)
    finally:
        if q:
            q.close()
    if comments:
        res["comments"] = comments[-10:]
        res["comments_note"] = f"reply or resolve: decision-pack comment {a.project} <id> --reply '<text>' [--resolve]"
    assets = sorted(str(p) for p in (pack_dir(a.project) / "store" / "assets").glob("*") if p.is_file())
    if assets and any(r.get("asset_ids") for r in new):
        res["images"] = assets
    print(json.dumps(res, indent=1, ensure_ascii=False))


def cmd_comment(a):
    """Region comment threads: list them, or reply to / resolve one (the page shows it at once)."""
    pdir = pack_dir(load_pack(a.project)["project"])
    if not a.id:
        print(json.dumps([t for t in store.list_comments(pdir) if a.all or not t.get("resolved")], indent=1, ensure_ascii=False))
        return
    if not (a.reply or a.resolve):
        die("comment <project> <id> needs --reply TEXT and/or --resolve")
    try:
        t = store.reply_comment(pdir, a.id, (a.reply or "").strip(), resolve=a.resolve)
    except store.StoreError as e:
        die(str(e))
    print(json.dumps(t, indent=1, ensure_ascii=False))


def cmd_ensure(a):
    import daemon_ctl
    d = daemon_ctl.ensure(quiet=a.quiet)
    if not d:
        sys.exit(1)
    if not a.quiet:
        print(f"http://127.0.0.1:{d['port']}/")


def cmd_serve(a):
    import dpd
    sys.exit(dpd.serve())


def cmd_monitor(a):
    import daemon_ctl
    sys.exit(daemon_ctl.monitor(sid=a.session, cwd=a.cwd, jsonl=a.jsonl))


def cmd_ctl(a):
    import daemon_ctl
    if a.what == "adopt":
        print(json.dumps(adopt(a.session or daemon_ctl.session_id(), a.cwd or os.getcwd())))
        return
    d = daemon_ctl.ensure(quiet=True)
    if not d:
        die("decision-pack daemon is not running (decision-pack ensure)")
    sid = a.session or daemon_ctl.session_id()
    if a.what == "msg-claim":
        out = daemon_ctl.request(d, "POST", "/internal/claim", {"session": sid, "cwd": a.cwd or os.getcwd(),
                                                                 "min_age": a.min_age})
    elif a.what == "msg-ack":
        body = {"id": a.id, "session": sid, "via": a.via or "mod"}
        if a.error:
            body["error"] = a.error
        out = daemon_ctl.request(d, "POST", "/internal/ack", body)
    elif a.what == "msg-status":
        out = daemon_ctl.request(d, "POST", "/internal/status", {"msg_id": a.id, "status": a.status or "answered"})
    else:  # hello
        out = daemon_ctl.request(d, "POST", "/internal/hello", {"session": sid, "cwd": a.cwd or os.getcwd(), "via": "mod"})
    print(json.dumps(out))


def cmd_migrate(a):
    import migrate as mig
    if not a.all and not a.projects:
        die("name the packs to migrate, or pass --all")
    reports = mig.migrate(a.projects if not a.all else None, dry_run=a.dry_run, cwd=a.cwd)
    if not a.dry_run and not daemon_off():
        import daemon_ctl
        daemon_ctl.ensure(quiet=True)
    if a.json:
        print(json.dumps(reports, indent=1, ensure_ascii=False))
    else:
        print(mig.report_text(reports, a.dry_run))
    if a.open and not a.dry_run:
        for r in reports:
            if r.get("ok") and (r["after"]["open"] or r["after"]["needs_material"]):
                subprocess.run(["open" if sys.platform == "darwin" else "xdg-open", r["url"]], check=False)
    if any(not r.get("ok") for r in reports):
        sys.exit(1)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="decision-pack", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("init", help="start a pack")
    p.add_argument("project"); p.add_argument("--title", required=True); p.set_defaults(fn=cmd_init)
    p = sub.add_parser("check", help="search what the user already decided")
    p.add_argument("topic"); p.add_argument("--days", type=int, default=21); p.add_argument("--json", action="store_true")
    p.add_argument("--no-transcripts", action="store_true"); p.set_defaults(fn=cmd_check)
    p = sub.add_parser("backfill-log", help="log every closed card that has no decisions.jsonl row (idempotent)")
    p.add_argument("--dry-run", action="store_true"); p.set_defaults(fn=cmd_backfill_log)
    p = sub.add_parser("add", help="add or replace one decision from a JSON file")
    p.add_argument("project"); p.add_argument("file")
    p.add_argument("--written-by", help="the agent that drafted the card; publish waits for the main session's vet")
    p.add_argument("--override-history", action="store_true",
                   help="add the card although check finds an earlier answer (a new fact makes it a new question)")
    p.set_defaults(fn=cmd_add)
    p = sub.add_parser("vet", help="main session only: after a cold read of the face, mark agent-written cards vetted")
    p.add_argument("project"); p.add_argument("ids", nargs="+"); p.set_defaults(fn=cmd_vet)
    p = sub.add_parser("sweep", help="re-lint every open pack and list the cards that fail the card rules")
    p.add_argument("--quiet", action="store_true", help="print nothing when every pack is clean"); p.set_defaults(fn=cmd_sweep)
    p = sub.add_parser("shoot", help="screenshot a URL or HTML file at 1440 and 390")
    p.add_argument("url"); p.add_argument("--name", required=True); p.add_argument("--project"); p.add_argument("--out")
    p.add_argument("--widths", nargs="+", type=int, default=[1440, 390]); p.add_argument("--storage-state")
    p.add_argument("--before-shot", nargs="*"); p.add_argument("--box", nargs="*")
    p.add_argument("--trim", action="store_true", help="cut blank canvas (diagrams, charts, mocks; not real UI)")
    p.set_defaults(fn=cmd_shoot)
    p = sub.add_parser("mark", help="burn numbered callouts into a PNG")
    p.add_argument("input"); p.add_argument("callouts"); p.add_argument("output")
    p.add_argument("--scale", type=float, default=1); p.set_defaults(fn=cmd_mark)
    p = sub.add_parser("pair", help="before/after sheet")
    p.add_argument("before"); p.add_argument("after"); p.add_argument("output"); p.add_argument("--title")
    p.add_argument("--trim", action="store_true", help="cut blank canvas (mocks; not real UI)")
    p.set_defaults(fn=cmd_pair)
    p = sub.add_parser("crop", help="one close-up per callout")
    p.add_argument("input"); p.add_argument("callouts"); p.set_defaults(fn=cmd_crop)
    p = sub.add_parser("shrink", help="under 600 KB: 256-color PNG for flat UI, JPEG for photographic shots")
    p.add_argument("image", nargs="+"); p.add_argument("--max-kb", type=int, default=600)
    p.add_argument("--width", type=int, default=1440); p.add_argument("--crop-height", type=int)
    p.set_defaults(fn=cmd_shrink)
    p = sub.add_parser("trim", help="cut blank canvas (runs of identical rows or columns) out of shots")
    p.add_argument("image", nargs="+"); p.set_defaults(fn=cmd_trim)
    p = sub.add_parser("viewed", help="mark a shot as Read by the session")
    p.add_argument("id"); p.add_argument("png"); p.add_argument("--project"); p.set_defaults(fn=cmd_viewed)
    p = sub.add_parser("lint"); p.add_argument("project")
    p.add_argument("--override-history", action="store_true", help="skip the earlier-answer check for this run")
    p.set_defaults(fn=cmd_lint)
    p = sub.add_parser("render", help="(artifact export only) lint, copy the page, write files map and seed batches")
    p.add_argument("project"); p.add_argument("--versions"); p.set_defaults(fn=cmd_render)
    p = sub.add_parser("export-artifact", help="the rare shared copy: claude.ai Artifact render + seed + capabilities")
    p.add_argument("project"); p.add_argument("--versions"); p.set_defaults(fn=cmd_export_artifact)
    p = sub.add_parser("seed", help="(artifact export only) write ArtifactData batch files")
    p.add_argument("project"); p.add_argument("--versions", help="JSON map {'meta/pack': N, 'decisions/LP-1': M}")
    p.add_argument("--only", nargs="*"); p.add_argument("--force", action="store_true")
    p.add_argument("--no-meta", action="store_true", help="leave meta/pack out (card-only re-seed)")
    p.set_defaults(fn=cmd_seed)
    p = sub.add_parser("ingest", help="map a chat reply onto cards")
    p.add_argument("project"); p.add_argument("--source", default="chat", choices=["chat", "comment", "todo-watch"])
    p.add_argument("--text", required=True); p.add_argument("--apply", action="store_true")
    p.add_argument("--no-tw", action="store_true"); p.set_defaults(fn=cmd_ingest)
    p = sub.add_parser("record", help="log one answer and update the pack")
    p.add_argument("project"); p.add_argument("id"); p.add_argument("--choice")
    p.add_argument("--kind", default="pick", choices=["pick", "ok_recommended", "disagree_go", "change", "material",
                                                      "something_else", "yes_that_stands", "default"])
    p.add_argument("--source", default="page"); p.add_argument("--words"); p.add_argument("--regions")
    p.add_argument("--asset-ids"); p.add_argument("--answered-at"); p.add_argument("--standing")
    p.add_argument("--decision-version", type=int); p.add_argument("--no-tw", action="store_true")
    p.set_defaults(fn=cmd_record)
    p = sub.add_parser("mirrored", help="mark a mirror done after the session ran its tool call")
    p.add_argument("project"); p.add_argument("id"); p.add_argument("what", choices=["log", "todo_watch", "page"])
    p.set_defaults(fn=cmd_mirrored)
    p = sub.add_parser("outcome", help="the result text on a card; --status decided|dropped also closes it")
    p.add_argument("project"); p.add_argument("id"); p.add_argument("text")
    p.add_argument("--status", choices=RESOLVE_STATUSES); p.add_argument("--choice")
    p.add_argument("--no-tw", action="store_true"); p.set_defaults(fn=cmd_outcome)
    p = sub.add_parser("resolve", help="close a card with what the session made of a free-text answer")
    p.add_argument("project"); p.add_argument("id"); p.add_argument("--status", required=True, choices=RESOLVE_STATUSES)
    p.add_argument("--outcome", required=True, help="what the page shows on the closed card")
    p.add_argument("--choice", help="the option it comes to, when it is one of the card's options")
    p.add_argument("--no-tw", action="store_true"); p.set_defaults(fn=cmd_resolve)
    p = sub.add_parser("due", help="past-due defaults; applies after reading the page (the local store, or --responses)")
    p.add_argument("project", nargs="?"); p.add_argument("--no-tw", action="store_true")
    p.add_argument("--responses", help="responses dir or file from ArtifactData query (required to apply)")
    p.set_defaults(fn=cmd_due)
    p = sub.add_parser("status"); p.add_argument("--line", action="store_true"); p.set_defaults(fn=cmd_status)
    p = sub.add_parser("sync-plan", help="the read-back steps; with --responses (an artifact dump), what is new")
    p.add_argument("project"); p.add_argument("--responses"); p.add_argument("--apply", action="store_true")
    p.add_argument("--no-tw", action="store_true"); p.set_defaults(fn=cmd_sync_plan)
    p = sub.add_parser("tw-link", help="Todo Watch descriptions and commands; --set stores the ids")
    p.add_argument("project"); p.add_argument("--set"); p.add_argument("--task"); p.add_argument("--ledger")
    p.set_defaults(fn=cmd_tw_link)
    p = sub.add_parser("local", help="view-only local HTML copy"); p.add_argument("project"); p.set_defaults(fn=cmd_local)
    p = sub.add_parser("register", help="the register step of publish (local); a URL is a shared export's address")
    p.add_argument("project"); p.add_argument("url", nargs="?"); p.add_argument("--artifact"); p.add_argument("--session")
    p.add_argument("--account", help=argparse.SUPPRESS); p.add_argument("--wake", help=argparse.SUPPRESS)
    p.set_defaults(fn=cmd_register)
    p = sub.add_parser("poll", help="packs with open cards or new answers in the local store")
    p.add_argument("--json", action="store_true"); p.add_argument("--cron-prompt", action="store_true")
    p.add_argument("--local", action="store_true", help="print new answers, or nothing")
    p.add_argument("--unreadable", metavar="PROJECT", help=argparse.SUPPRESS)
    p.add_argument("--new", nargs="+", metavar="PROJECT [JSON]",
                   help="answers not synced yet: from the local store, or of this JSON list ([{decision_id, answered_at}])")
    p.set_defaults(fn=cmd_poll)
    p = sub.add_parser("publish", help="lint, put the pack on the local server, print its URL")
    p.add_argument("project"); p.add_argument("--session"); p.add_argument("--cwd"); p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_publish)
    for name in ("url", "open"):
        p = sub.add_parser(name, help="print the pack's local URL" + (" and open it" if name == "open" else ""))
        p.add_argument("project"); p.add_argument("id", nargs="?"); p.set_defaults(fn=cmd_url)
    p = sub.add_parser("sync", help="the page's new answers from the local store; --apply records them")
    p.add_argument("project"); p.add_argument("--apply", action="store_true"); p.add_argument("--no-tw", action="store_true")
    p.set_defaults(fn=cmd_sync)
    p = sub.add_parser("comment", help="region comment threads: list, or --reply / --resolve one")
    p.add_argument("project"); p.add_argument("id", nargs="?"); p.add_argument("--reply"); p.add_argument("--resolve", action="store_true")
    p.add_argument("--all", action="store_true", help="list resolved threads too"); p.set_defaults(fn=cmd_comment)
    p = sub.add_parser("ensure", help="start the local daemon if it is not running")
    p.add_argument("--quiet", action="store_true"); p.set_defaults(fn=cmd_ensure)
    p = sub.add_parser("serve", help="run the daemon in the foreground"); p.set_defaults(fn=cmd_serve)
    p = sub.add_parser("monitor", help="one line per answer for this session, as it is saved")
    p.add_argument("--session", help="the session to watch (default: this process's Claude session)")
    p.add_argument("--cwd"); p.add_argument("--jsonl", action="store_true", help="JSON lines, for the hooks module")
    p.set_defaults(fn=cmd_monitor)
    p = sub.add_parser("ctl", help="the mod's calls to the daemon")
    p.add_argument("what", choices=["msg-claim", "msg-ack", "msg-status", "hello", "adopt"])
    p.add_argument("id", nargs="?"); p.add_argument("--session"); p.add_argument("--cwd")
    p.add_argument("--handed", action="store_true"); p.add_argument("--error"); p.add_argument("--via")
    p.add_argument("--status"); p.add_argument("--min-age", type=float, default=30.0)
    p.set_defaults(fn=cmd_ctl)
    p = sub.add_parser("migrate", help="move packs to the local server (store, local block, catch-up messages)")
    p.add_argument("projects", nargs="*"); p.add_argument("--all", action="store_true")
    p.add_argument("--dry-run", action="store_true"); p.add_argument("--json", action="store_true")
    p.add_argument("--open", action="store_true", help="open the pages that have open cards")
    p.add_argument("--cwd", help="cwd for packs that never recorded one (default: config cwd, else this directory)")
    p.set_defaults(fn=cmd_migrate)
    p = sub.add_parser("hook", help="settings.json command hooks: session-start (context) and stop (chat-question check)")
    p.add_argument("event", choices=["session-start", "stop"]); p.set_defaults(fn=cmd_hook)
    p = sub.add_parser("sent", help="stamp sent_at on open cards after telling the user")
    p.add_argument("project"); p.set_defaults(fn=cmd_sent)
    a = ap.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
