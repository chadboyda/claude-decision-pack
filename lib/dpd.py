"""decision-pack daemon: serves every pack at http://127.0.0.1:<port>/p/<project>/ and carries the page's answers
to a waiting Claude session (the plugin monitor first, the mod as fallback). Stdlib only.

    python3 -I lib/dpd.py serve        (normally started by `decision-pack ensure`)

pack.json stays Claude's: the daemon never writes it. It watches each pack.json (mtime and size, every second, or at
once on POST /internal/changed), turns the cards into the docs the page reads (dp.public_decision and
dp.public_meta), and pushes what changed over SSE. Page answers go to <pack>/store/responses/<id>.json (store.py)
and then into the queue (store.Queue), which decides when a session is told. references/local-server.md has the
routes, guards and troubleshooting.
"""
import hashlib
import hmac
import json
import os
import queue as pyqueue
import re
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import daemon_ctl  # noqa: E402
import dp  # noqa: E402
import store  # noqa: E402

SHIM = dp.PLUGIN / "assets" / "dp-local.js"
CLAIMED = set(range(47821, 47831)) | {47831} | set(range(47901, 47911))
PING_S = 15.0
LIVE_MOD_S = 90.0
SUMMARY_S = 2.0
STAT_S = 1.0
MOD_MIN_AGE = 30.0
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif"}
KIND_WORDS = {"ok_recommended": "ok", "disagree_go": "go, with a worry", "change": "change", "material": "needs material",
              "something_else": "something else", "yes_that_stands": "earlier answer stands"}


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S ") + msg, flush=True)


def doc_hash(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def norm_cwd(p):
    try:
        return os.path.realpath(os.path.expanduser(p)) if p else None
    except (OSError, TypeError):
        return None


class PackState:
    """What the daemon serves for one pack, rebuilt whenever pack.json changes."""

    def __init__(self, project, pdir):
        self.project, self.pdir = project, Path(pdir)
        self.stat = None
        self.raw = {}
        self.meta = None
        self.decisions = {}
        self.files = {}
        self.ev_offset = 0

    def load(self):
        pack = dp.migrate(json.loads((self.pdir / "pack.json").read_text()))
        meta = dp.public_meta(pack, served=True)
        meta.pop("updated_at", None)  # the time of the read, not of a change
        ds = {d["id"]: dp.public_decision(d, served=True, pack=pack) for d in dp.decisions(pack) if d.get("id")}
        files = {}
        for _, s in dp.pack_shots(pack):
            if s.get("path"):
                files.setdefault("shots/" + os.path.basename(s["path"]), s["path"])
            for c in s.get("callouts") or []:
                if c.get("crop_path"):
                    files.setdefault("shots/crops/" + os.path.basename(c["crop_path"]), c["crop_path"])
        self.raw, self.meta, self.decisions, self.files = pack, meta, ds, files
        return pack

    def counts(self):
        ds = self.raw.get("decisions") or []
        return {"open": sum(1 for d in ds if d.get("status") == "open"),
                "needs_material": sum(1 for d in ds if d.get("status") == "needs_material"),
                "decided": sum(1 for d in ds if d.get("status") in dp.CLOSED_STATUSES)}


class App:
    def __init__(self, port, tok, ver=None, clock=time.time):
        self.port, self.token, self.version = port, tok, ver or daemon_ctl.version()
        self.clock = clock
        self.queue = store.Queue(clock=clock)
        self.packs = {}
        self.clashes = []
        self.lock = threading.RLock()
        self.subs = {}          # project -> set of queue.Queue (SSE pages)
        self._names, self._names_at = {}, -1e9
        self._default, self._default_at = None, -1e9
        self.monitors = {}      # session -> {"qs": [queue, oldest first], "cwd": str}
        self.mods = {}          # session -> {"seen": t, "cwd": str}
        self.first_seen = {}    # session -> first time any channel said hello
        self.changed = threading.Event()
        self.stopping = threading.Event()
        self._last_stat = 0.0
        self._last_summary = 0.0
        self.started_at = clock()

    # ---------- packs ----------

    def homes(self):
        return [str(h) for h in dp.pack_homes()]

    def scan(self):
        """Find every pack in every home; the first home wins a name clash (config.home comes first)."""
        found, clashes = {}, []
        for h in dp.pack_homes():
            for p in sorted(Path(h).glob("*/pack.json")):
                try:
                    project = json.loads(p.read_text()).get("project")
                except (OSError, ValueError):
                    continue
                if not project or not store.PROJECT_RE.match(project):
                    continue
                if project in found:
                    if found[project] != p.parent:
                        clashes.append(f"{project}: serving {found[project]}, not {p.parent}")
                    continue
                found[project] = p.parent
        if clashes != self.clashes:
            for c in clashes:
                log("clash: " + c)
            self.clashes = clashes
        return found

    def refresh_packs(self, force=False):
        found = self.scan()
        with self.lock:
            for project in list(self.packs):
                if project not in found:
                    del self.packs[project]
            for project, pdir in found.items():
                ps = self.packs.get(project)
                if ps is None or ps.pdir != pdir:
                    ps = PackState(project, pdir)
                    try:
                        ps.ev_offset = (store.store_dir(pdir) / "events.jsonl").stat().st_size
                    except FileNotFoundError:
                        ps.ev_offset = 0
                    self.packs[project] = ps
                try:
                    st = (pdir / "pack.json").stat()
                except FileNotFoundError:
                    continue
                key = (st.st_mtime_ns, st.st_size)
                if ps.stat == key and not force:
                    continue
                ps.stat = key
                try:
                    self.reload(ps)
                except Exception as e:
                    log(f"{project}: could not read pack.json ({type(e).__name__}: {e})")

    def reload(self, ps):
        """Re-read one pack, bump the version of every doc that changed and log an event for each."""
        old = dict(ps.decisions)
        ps.load()
        served = store.read_json(store.store_dir(ps.pdir) / "served.json", {}) or {}
        revs = store.revs(ps.pdir)
        now_hash = {"meta/pack": doc_hash(ps.meta)}
        now_hash.update({f"decisions/{i}": doc_hash(d) for i, d in ps.decisions.items()})
        changed = [k for k, h in now_hash.items() if served.get(k) != h]
        removed = [k for k in served if k.startswith("decisions/") and k not in now_hash]
        if not changed and not removed and all(k in revs for k in now_hash):
            return
        updates = {k: int(revs.get(k, 0)) + 1 for k in changed}
        updates.update({k: 1 for k in now_hash if k not in revs and k not in updates})
        store.set_revs(ps.pdir, updates)
        store.write_json_atomic(store.store_dir(ps.pdir) / "served.json", now_hash)
        first = not served
        if first:
            return  # first sight of this pack: nothing on a page can be out of date yet
        for k in changed:
            coll, did = k.split("/", 1)
            store.append_event(ps.pdir, "meta" if coll == "meta" else "decision", did)
        for k in removed:
            store.append_event(ps.pdir, "removed", k.split("/", 1)[1])
        del old

    def pack(self, project):
        with self.lock:
            return self.packs.get(project)

    # ---------- docs ----------

    def doc(self, ps, type_, did):
        revs = store.revs(ps.pdir)
        if type_ == "meta":
            return {"version": revs.get("meta/pack", 1), "data": ps.meta}
        if type_ == "decision":
            d = ps.decisions.get(did)
            return {"id": did, "version": revs.get(f"decisions/{did}", 1), "data": d} if d else None
        if type_ == "response":
            r = store.read_response(ps.pdir, did)
            return {"id": did, "version": r.get("version", 1), "data": r.get("data")} if r else None
        return None

    def snapshot(self, ps):
        revs = store.revs(ps.pdir)
        return {"seq": store.last_seq(), "meta": {"version": revs.get("meta/pack", 1), "data": ps.meta},
                "decisions": [{"id": i, "version": revs.get(f"decisions/{i}", 1), "data": d}
                              for i, d in ps.decisions.items()],
                "responses": store.list_responses(ps.pdir), "comments": store.list_comments(ps.pdir)}

    def event_payload(self, ps, row):
        t, did = row.get("type"), row.get("id")
        if t in ("meta", "decision", "response"):
            body = self.doc(ps, t, did)
            if body is None:
                return ("removed", {"id": did}) if t == "decision" else None
            return t, body
        if t == "removed":
            return "removed", {"id": did}
        if t == "send":
            return "send", {"msg_id": row.get("msg_id"), "status": row.get("status")}
        if t == "comment":
            return "comment", row.get("thread") or {"id": did, "anchor": row.get("anchor"), "text": row.get("text"),
                                                    "replies": [], "resolved": False}
        return None

    # ---------- events out ----------

    def tail(self):
        """Push new lines of every pack's events.jsonl to that pack's open pages."""
        with self.lock:
            items = list(self.packs.values())
        for ps in items:
            p = store.store_dir(ps.pdir) / "events.jsonl"
            try:
                size = p.stat().st_size
            except FileNotFoundError:
                continue
            if size < ps.ev_offset:
                ps.ev_offset = 0
            if size == ps.ev_offset:
                continue
            with open(p, "rb") as fh:
                fh.seek(ps.ev_offset)
                chunk = fh.read(size - ps.ev_offset)
            end = chunk.rfind(b"\n")
            if end < 0:
                continue
            ps.ev_offset += end + 1
            for line in chunk[:end].splitlines():
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                self.broadcast(ps, row)

    def broadcast(self, ps, row):
        with self.lock:
            subs = list(self.subs.get(ps.project, ()))
        if not subs:
            return
        out = self.event_payload(ps, row)
        if not out:
            return
        for q in subs:
            q.put((row.get("seq", 0), out[0], out[1]))

    # ---------- sessions and routing ----------

    def live(self):
        """Sessions that can take a message now: a monitor stream whose Claude process is alive, or a mod seen lately."""
        now = self.clock()
        with self.lock:
            s = {sid for sid, m in self.monitors.items() if m["qs"] and (not m.get("pid") or daemon_ctl.pid_alive(m["pid"]))}
            s |= {sid for sid, m in self.mods.items() if now - m["seen"] < LIVE_MOD_S}
        return s

    def cwd_of(self, sid):
        with self.lock:
            m = self.monitors.get(sid) or self.mods.get(sid) or {}
            return m.get("cwd")

    def hello(self, sid, cwd, via):
        if not sid:
            return
        now = self.clock()
        with self.lock:
            self.first_seen.setdefault(sid, now)
            if via == "mod":
                m = self.mods.setdefault(sid, {"seen": now, "cwd": None})
                m["seen"] = now
                if cwd:
                    m["cwd"] = norm_cwd(cwd)
        self.changed.set()

    def default_session(self):
        """config.json's default_session (or $DP_DEFAULT_SESSION), read at most every 10 s. A config that does not
        parse means no default, never a dead daemon thread."""
        now = self.clock()
        if now - self._default_at > 10:
            try:
                v = dp.setting("DP_DEFAULT_SESSION", "default_session")
            except (SystemExit, Exception):
                v = None
            self._default, self._default_at = (str(v).strip() if v else None), now
        return self._default

    def route_candidates(self, project):
        """In order: the session picked on the pack's page (local.route_session: the person's explicit choice wins),
        the pack's owner session, then the configured default session."""
        ps = self.pack(project)
        local = (ps.raw.get("local") if ps else None) or {}
        return [str(x) for x in (local.get("route_session"), local.get("owner_session"), self.default_session()) if x]

    def route(self, project):
        """The first live session of route_candidates, else nobody: the answer waits and the page asks which session
        should take it. Never the oldest session in the folder: that is often an unrelated background job. An id may be
        a prefix ("3c943f60") of 8 characters or more that matches exactly one live session."""
        live = self.live()
        for want in self.route_candidates(project):
            if want in live:
                return want
            hit = [sid for sid in live if len(want) >= 8 and sid.startswith(want)]
            if len(hit) == 1:
                return hit[0]
        return None

    def session_name(self, sid):
        """A person-readable name: the background job's name (~/.claude/jobs/*/state.json), else the folder."""
        now = self.clock()
        if now - self._names_at > 10:
            names = {}
            base = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "jobs"
            for f in base.glob("*/state.json"):
                try:
                    j = json.loads(f.read_text())
                except (OSError, ValueError):
                    continue
                if j.get("sessionId") and j.get("name"):
                    names[j["sessionId"]] = str(j["name"])[:80]
            self._names, self._names_at = names, now
        return self._names.get(sid) or f"{os.path.basename(self.cwd_of(sid) or '') or 'session'} ({sid[:8]})"

    def sessions_for(self, project):
        """The page's session picker: live sessions in the pack's folder, plus any live route candidate."""
        ps = self.pack(project)
        cwd = norm_cwd(((ps.raw.get("local") if ps else None) or {}).get("cwd"))
        target = self.route(project)
        out = []
        for sid in sorted(self.live()):
            if self.cwd_of(sid) == cwd or sid == target:
                out.append({"id": sid, "name": self.session_name(sid), "cwd": self.cwd_of(sid)})
        out.sort(key=lambda x: (x["id"] != target, x["name"].lower()))
        local = (ps.raw.get("local") if ps else None) or {}
        return {"sessions": out, "target": target, "chosen": local.get("route_session"), "owner": local.get("owner_session")}

    def message_text(self, m):
        p = m["project"]
        ps = self.pack(p)
        pl = m["payload"]
        tail = f" — run: decision-pack sync {p}"
        if m["kind"] == "send":
            return f'[decision-pack {p}] Send to Claude: "{(pl.get("text") or "")[:200]}"{tail}'
        if m["kind"] == "comment":
            cid = pl.get("comment_id") or ""
            return (f'[decision-pack {p}] Comment on {describe_anchor(pl.get("anchor"))}: "{(pl.get("text") or "")[:300]}"'
                    f' — reply: decision-pack comment {p} {cid} --reply "<text>" [--resolve]')
        parts, acts = [], []
        for did in pl.get("ids") or []:
            r = (store.read_response(ps.pdir, did) or {}).get("data") if ps else None
            parts.append(f"{did} {answer_words(r)}")
            if r and dp.note_intent(r.get("kind"), r.get("note")) == "action":
                acts.append(did)
        if acts:
            tail += f"; then act on {', '.join(acts)} and close each: {dp.resolve_hint(p)}"
        n = len(parts)
        what = f"{n} new answer{'s' if n != 1 else ''}"
        if m["kind"] == "migrated":
            what = f"{n} answer{'s' if n != 1 else ''} waiting from before the move to the local server"
        return f"[decision-pack {p}] {what} ({', '.join(parts)}){tail}"

    def dispatch(self):
        now = self.clock()
        for m in self.queue.pending():
            if m["not_before"] > now:
                continue
            leased = m["lease_until"] and m["lease_until"] > now
            target = self.route(m["project"])
            if not leased and target != m["target_session"]:
                self.queue.set_target(m["id"], target)
            if not target or leased:
                continue
            with self.lock:
                mon = self.monitors.get(target)
                # One stream per session takes it (the newest), so a session with two (the plugin monitor and the
                # mod's own) never gets the same answer twice.
                qs = list(mon["qs"][-1:]) if mon else []
            if not qs:
                continue  # the mod claims it after MOD_MIN_AGE
            got = self.queue.lease(m["id"], "monitor:" + target)
            if got:
                text = self.message_text(got)
                for q in qs:
                    q.put(("message", {"id": got["id"], "project": got["project"], "text": text}))

    def summary(self):
        now = self.clock()
        msgq = {}
        unrouted = 0
        for m in self.queue.pending():
            if m["not_before"] > now:
                continue
            sid = m["target_session"]
            if not sid:
                unrouted += 1
                continue
            e = msgq.setdefault(sid, {"n": 0, "oldest": int(m["not_before"] * 1000)})
            e["n"] += 1
            e["oldest"] = min(e["oldest"], int(m["not_before"] * 1000))
        live = self.live()
        with self.lock:
            receivers = {sid: {"monitor": bool(self.monitors.get(sid, {}).get("qs")), "cwd": self.cwd_of(sid)} for sid in live}
            n_open = sum(ps.counts()["open"] + ps.counts()["needs_material"] for ps in self.packs.values())
        return {"updated_at": int(now * 1000), "port": self.port, "url": f"http://127.0.0.1:{self.port}/",
                "version": self.version, "open": n_open, "msgq": msgq, "unrouted": unrouted, "receivers": receivers}

    def health(self):
        with self.lock:
            n = len(self.packs)
        rec = []
        for sid in self.live():
            with self.lock:
                rec.append({"session": sid, "cwd": self.cwd_of(sid), "monitor": bool(self.monitors.get(sid, {}).get("qs")),
                            "mod_seen": (self.mods.get(sid) or {}).get("seen")})
        return {"ok": True, "version": self.version, "pid": os.getpid(), "port": self.port, "homes": self.homes(),
                "packs": n, "queue": self.queue.counts(), "receivers": rec}

    # ---------- loop ----------

    def tick(self, force=False):
        now = self.clock()
        if force or now - self._last_stat >= STAT_S:
            self._last_stat = now
            self.refresh_packs()
        self.tail()
        self.dispatch()
        if now - self._last_summary >= SUMMARY_S:
            self._last_summary = now
            try:
                store.write_json_atomic(store.state_path("summary.json"), self.summary(), mode=0o600)
            except OSError as e:
                log(f"summary.json: {e}")

    def run_loop(self):
        while not self.stopping.is_set():
            forced = self.changed.wait(0.25)
            self.changed.clear()
            try:
                self.tick(force=forced)
            except Exception:
                log("tick failed:\n" + traceback.format_exc())


def answer_words(r):
    """'pick B', 'ok', 'something else: "only new buyers"': how one answer reads in the line that wakes the session.
    The choice comes first and any note is quoted, so the session sees what was asked without a sync."""
    if not r:
        return "(no answer stored)"
    kind, ck, note = r.get("kind"), r.get("choice_key"), (r.get("note") or "").strip()
    if kind == "ok_recommended":
        w = "ok"
    elif kind == "pick" or (not kind and ck):
        w = f"pick {ck}"
    elif kind in KIND_WORDS:
        w = KIND_WORDS[kind]
    else:
        w = "note" if note else ("pointed" if r.get("regions") else "answer")
    if note:
        q = note if len(note) <= 200 else note[:199] + "…"
        w += f': "{q}"' + (" (reads as drop)" if dp.note_intent(kind, note) == "drop" else "")
    return w


def describe_anchor(a):
    """'Q-3:before-1440#c2' -> 'Q-3 shot before-1440 #c2'; 'Q-3' -> 'Q-3'."""
    a = str(a or "")
    did, _, rest = a.partition(":")
    if not rest:
        return did or "the pack"
    shot, _, c = rest.partition("#")
    return f"{did} shot {shot}" + (f" #{c}" if c else "")


# ---------- HTTP ----------

def page_html(app, ps):
    html = dp.TEMPLATE.read_text()
    cfg = {"token": app.token, "project": ps.project, "base": f"/p/{quote(ps.project)}/", "timezone": dp.zone_name()}
    inject = ("<script>window.DP_SERVER=" + json.dumps(cfg).replace("</", "<\\/") + ";</script>\n<script>\n"
              + SHIM.read_text().replace("</script", "<\\/script") + "\n</script>")
    return html.replace("<!--DP_LOCAL-->", inject, 1)


def root_vars():
    """pack.html's own colour variables (light and dark), so the index reuses its look."""
    css = dp.TEMPLATE.read_text()
    out = re.findall(r":root\{[^}]*\}", css)[:1]
    dark = re.search(r"@media \(prefers-color-scheme: ?dark\)\{:root\{[^}]*\}\}", css)
    if dark:
        out.append(dark.group(0))
    return "\n".join(out)


def esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;"))


def index_html(app):
    rows = []
    with app.lock:
        items = list(app.packs.values())
    for ps in items:
        c = ps.counts()
        by_id = {d.get("id"): d for d in ps.raw.get("decisions") or []}
        unsynced = sum(1 for r in store.list_responses(ps.pdir) if r["id"] in by_id and dp.is_unsynced(by_id[r["id"]], r["data"]))
        try:
            mtime = (ps.pdir / "pack.json").stat().st_mtime
        except OSError:
            mtime = 0
        rows.append((c["open"] + c["needs_material"] > 0, mtime, ps, c, unsynced))
    rows.sort(key=lambda r: (not r[0], -r[1]))
    body = []
    for _, mtime, ps, c, unsynced in rows:
        title = ps.raw.get("title") or ps.project
        body.append(f'<tr><td><a href="/p/{quote(ps.project)}/">{esc(title)}</a><br><small>{esc(ps.project)}</small></td>'
                    f'<td>{c["open"]}</td><td>{c["needs_material"]}</td><td>{c["decided"]}</td><td>{unsynced}</td>'
                    f'<td><small>{esc(time.strftime("%b %d %H:%M", time.localtime(mtime)))}</small></td></tr>')
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Decision packs</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>{root_vars()}
body{{margin:0;background:var(--bg);color:var(--fg);font:16px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}}
main{{max-width:960px;margin:0 auto;padding:24px 16px}}
table{{width:100%;border-collapse:collapse;background:var(--surface)}}
th,td{{text-align:left;padding:10px 12px;border-bottom:1px solid var(--line);vertical-align:top}}
th{{color:var(--muted);font-weight:600;font-size:14px}} small{{color:var(--muted)}} a{{color:inherit}}
</style></head><body><main><h1>Decision packs</h1>
<table><thead><tr><th>Pack</th><th>Open</th><th>Needs material</th><th>Decided</th><th>Not synced</th><th>Changed</th></tr></thead>
<tbody>{''.join(body) or '<tr><td colspan="6">No packs yet.</td></tr>'}</tbody></table></main></body></html>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "decision-pack"
    protocol_version = "HTTP/1.1"
    app: App = None

    def log_message(self, fmt, *args):  # quiet: only errors reach daemon.log
        pass

    # ----- responses -----

    def _send(self, code, body, ctype="application/json", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _err(self, code, msg, kind=None):
        if self.command in ("PUT", "POST", "DELETE"):
            # A refused write is the user's input not landing: never let it pass silently, here or on the page.
            log(f"refused {self.command} {urlsplit(self.path).path}: {code} {kind or ''} {msg}".rstrip())
        self._send(code, {"ok": False, "error": msg, "code": kind or str(code)})

    def _body(self, limit):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise store.StoreError(400, "bad_length", "bad Content-Length")
        if n > limit or n < 0:
            self.close_connection = True  # the unread body must not be parsed as the next request
            raise store.StoreError(413, "too_large", "body too large")
        return self.rfile.read(n) if n else b""

    # ----- guards -----

    def _host_ok(self):
        host = (self.headers.get("Host") or "").lower()
        p = self.app.port
        return host in (f"127.0.0.1:{p}", f"localhost:{p}")

    def _token_ok(self, t):
        return bool(t) and hmac.compare_digest(str(t), self.app.token)

    def _write_ok(self):
        """Every non-GET page request: our header and token, an Origin of this host, and same-origin fetch metadata."""
        if self.headers.get("X-DP") != "1" or not self._token_ok(self.headers.get("X-DP-Token")):
            return False
        if self.headers.get("Origin") != f"http://{self.headers.get('Host') or ''}":
            return False
        sfs = self.headers.get("Sec-Fetch-Site")
        return sfs is None or sfs == "same-origin"

    def _same_site_get(self):
        sfs = self.headers.get("Sec-Fetch-Site")
        return sfs is None or sfs == "same-origin"

    def _internal_ok(self):
        if self.headers.get("Origin") is not None:
            return False
        auth = self.headers.get("Authorization") or ""
        return auth.startswith("Bearer ") and self._token_ok(auth[7:].strip())

    # ----- dispatch -----

    def do_GET(self):
        self._route("GET")

    def do_HEAD(self):
        self._route("GET")

    def do_PUT(self):
        self._route("PUT")

    def do_POST(self):
        self._route("POST")

    def do_DELETE(self):
        self._route("DELETE")

    def _route(self, method):
        try:
            if not self._host_ok():
                return self._err(403, "bad host")
            u = urlsplit(self.path)
            path, qs = unquote(u.path), parse_qs(u.query)
            if path == "/health" and method == "GET":
                return self._send(200, self.app.health())
            if path.startswith("/internal/"):
                if not self._internal_ok():
                    return self._err(403, "forbidden")
                return self._internal(method, path[len("/internal/"):], qs)
            if path.startswith("/api/"):
                return self._api(method, path[len("/api/"):], qs)
            if method != "GET":
                return self._err(405, "method not allowed")
            if path == "/":
                return self._send(200, index_html(self.app), "text/html; charset=utf-8")
            if path.startswith("/_blob/"):
                if self.headers.get("Sec-Fetch-Site") == "cross-site":
                    return self._err(403, "forbidden")
                p = store.asset_path(path[len("/_blob/"):])
                return self._file(p) if p else self._err(404, "not found")
            m = re.fullmatch(r"/p/([^/]+)(/.*)?", path)
            if m:
                return self._pack_get(m.group(1), m.group(2) or "")
            return self._err(404, "not found")
        except store.StoreError as e:
            return self._err(e.status, e.msg, e.code)
        except (BrokenPipeError, ConnectionResetError):
            return None
        except Exception:
            log("request failed: " + self.path + "\n" + traceback.format_exc())
            try:
                return self._err(500, "internal error")
            except Exception:
                return None

    def _file(self, p):
        ext = os.path.splitext(p)[1].lower()
        ctype = IMAGE_TYPES.get(ext)
        if not ctype:
            return self._err(404, "not found")
        try:
            data = Path(p).read_bytes()
        except OSError:
            return self._err(404, "not found")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _pack_get(self, project, rest):
        ps = self.app.pack(project)
        if not ps:
            return self._err(404, "no such pack")
        if rest == "":
            self.send_response(302)
            self.send_header("Location", f"/p/{quote(project)}/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return None
        if rest in ("/", "/index.html"):
            return self._send(200, page_html(self.app, ps), "text/html; charset=utf-8")
        if rest.startswith("/shots/"):
            if self.headers.get("Sec-Fetch-Site") == "cross-site":
                return self._err(403, "forbidden")
            key = rest[1:]
            # only names the pack itself lists: a client path is never joined onto the disk
            p = ps.files.get(key)
            return self._file(p) if p else self._err(404, "not found")
        return self._err(404, "not found")

    # ----- /api -----

    def _api(self, method, rest, qs):
        if rest == "token" and method == "GET":
            if not self._same_site_get():
                return self._err(403, "forbidden")
            return self._send(200, {"token": self.app.token})
        m = re.fullmatch(r"p/([^/]+)/(snapshot|events|listening|sessions|route|responses/[^/]+|assets|send|comments|heartbeat)", rest)
        if not m:
            return self._err(404, "not found")
        ps = self.app.pack(m.group(1))
        if not ps:
            return self._err(404, "no such pack")
        what = m.group(2)
        if method == "GET":
            if what not in ("snapshot", "events", "listening", "sessions"):
                return self._err(405, "method not allowed")
            tok = self.headers.get("X-DP-Token") or (qs.get("t") or [""])[0]
            if not self._same_site_get() or not self._token_ok(tok):
                return self._err(403, "forbidden")
            if what == "snapshot":
                return self._send(200, self.app.snapshot(ps))
            if what == "listening":  # is a Claude session there to take Send to Claude now?
                return self._send(200, {"listening": bool(self.app.route(ps.project))})
            if what == "sessions":
                return self._send(200, self.app.sessions_for(ps.project))
            return self._sse(ps, qs)
        if not self._write_ok():
            return self._err(403, "forbidden")
        if what.startswith("responses/") and method == "PUT":
            return self._put_response(ps, what.split("/", 1)[1])
        if what == "assets" and method == "POST":
            raw = self._body(store.MAX_UPLOAD)
            aid = store.save_asset(ps.pdir, self.headers.get("Content-Type"), raw)
            return self._send(200, {"id": aid})
        if what == "route" and method == "POST":
            sid = str(self._json_body(1024).get("session") or "")
            if sid and sid not in {x["id"] for x in self.app.sessions_for(ps.project)["sessions"]}:
                raise store.StoreError(400, "not_live", "that session is not live in this pack's folder")
            dp.set_route_session(ps.project, sid or None)
            self.app.refresh_packs(force=True)
            self.app.changed.set()
            return self._send(200, self.app.sessions_for(ps.project))
        if what == "send" and method == "POST":
            body = self._json_body(8 * 1024)
            text = str(body.get("text") or "")
            if len(text.encode()) > 4096:
                raise store.StoreError(413, "too_long", "text over 4 KB")
            cwd = (ps.raw.get("local") or {}).get("cwd")
            mid = self.app.queue.flush_send(ps.project, text, str(body.get("anchor") or "")[:200], cwd=cwd)
            self.app.changed.set()
            return self._send(200, {"msg_id": mid, "delivery": "routed" if self.app.route(ps.project) else "queued"})
        if what == "heartbeat" and method == "POST":
            # Which cards are on screen and which have a note drafted: a default never closes a card he is reading.
            body = self._json_body(8 * 1024)
            ids = set(ps.decisions)
            clean = lambda xs: [x for x in (xs if isinstance(xs, list) else [])[:50] if isinstance(x, str) and x in ids]
            store.write_json_atomic(store.store_dir(ps.pdir) / "heartbeat.json",
                                    {"at": dp.iso(dp.now_utc()), "in_view": clean(body.get("in_view")),
                                     "drafts": clean(body.get("drafts"))})
            return self._send(200, {"ok": True})
        if what == "comments" and method == "POST":
            body = self._json_body(16 * 1024)
            text, anchor = str(body.get("text") or "").strip(), str(body.get("anchor") or "")[:200]
            if not text:
                raise store.StoreError(400, "empty", "comment text is empty")
            if len(text) > 4000:
                raise store.StoreError(413, "too_long", "comment over 4000 characters")
            row = store.add_comment(ps.pdir, anchor, text)
            store.append_event(ps.pdir, "comment", row["id"], {"anchor": anchor, "text": text})
            self.app.queue.add(ps.project, "comment", {"anchor": anchor, "text": text, "comment_id": row["id"]},
                               cwd=(ps.raw.get("local") or {}).get("cwd"))
            self.app.changed.set()
            return self._send(200, {"id": row["id"]})
        return self._err(405, "method not allowed")

    def _json_body(self, limit):
        raw = self._body(limit)
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            raise store.StoreError(400, "bad_json", "body is not JSON")
        if not isinstance(body, dict):
            raise store.StoreError(400, "bad_body", "body must be an object")
        return body

    def _put_response(self, ps, did):
        raw = self._body(store.MAX_BODY)
        data, iv = store.validate_response(set(ps.decisions), did, raw)
        old = (store.read_response(ps.pdir, did) or {}).get("data")
        data["received_at"] = dp.iso(dp.now_utc())
        data["answered_by"] = "local"
        version = store.put_response(ps.pdir, did, data, if_version=iv)
        # Skip only a real sent_at stamp. An identical resend (Send again after a write that failed after the file
        # was saved) is queued again, so an answer is never saved without reaching the session.
        if not (store.only_sent_at_changed(old, data) and (old or {}).get("sent_at") != data.get("sent_at")):
            self.app.queue.add_answer(ps.project, did, cwd=(ps.raw.get("local") or {}).get("cwd"))
        self.app.changed.set()
        return self._send(200, {"version": version})

    def _sse(self, ps, qs):
        q = pyqueue.Queue()
        try:
            last = int(self.headers.get("Last-Event-ID") or (qs.get("since") or ["0"])[0] or 0)
        except ValueError:
            last = 0
        with self.app.lock:
            self.app.subs.setdefault(ps.project, set()).add(q)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.close_connection = True
            self.wfile.write(b"retry: 2000\n\n")
            self.wfile.flush()
            sent = last
            if last:
                for row in store.read_events(ps.pdir, last):
                    out = self.app.event_payload(ps, row)
                    if out:
                        self._sse_write(row["seq"], out[0], out[1])
                        sent = max(sent, row["seq"])
            next_ping = time.time() + PING_S
            while not self.app.stopping.is_set():
                try:
                    seq, type_, data = q.get(timeout=1.0)
                except pyqueue.Empty:
                    if time.time() >= next_ping:
                        self._sse_write(None, "ping", {"t": int(time.time())})
                        next_ping = time.time() + PING_S
                    continue
                if seq and seq <= sent:
                    continue
                self._sse_write(seq, type_, data)
                sent = max(sent, seq or 0)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with self.app.lock:
                self.app.subs.get(ps.project, set()).discard(q)

    def _sse_write(self, seq, type_, data):
        buf = (f"id: {seq}\n" if seq else "") + f"event: {type_}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
        self.wfile.write(buf.encode())
        self.wfile.flush()

    # ----- /internal -----

    def _internal(self, method, what, qs):
        app = self.app
        if what == "stream" and method == "GET":
            return self._monitor_stream((qs.get("session") or [""])[0], (qs.get("cwd") or [""])[0],
                                        (qs.get("pid") or [""])[0])
        if method != "POST":
            return self._err(405, "method not allowed")
        body = self._json_body(64 * 1024)
        if what == "changed":
            app.changed.set()
            return self._send(200, {"ok": True})
        if what == "shutdown":
            self._send(200, {"ok": True})
            threading.Thread(target=shutdown, args=(app,), daemon=True).start()
            return None
        if what == "hello":
            app.hello(body.get("session"), body.get("cwd"), body.get("via") or "mod")
            return self._send(200, {"ok": True})
        if what == "claim":
            sid = body.get("session")
            if not sid:
                return self._err(400, "session needed")
            app.hello(sid, body.get("cwd"), "mod")
            app.dispatch()  # route first, so a fresh hello can take what waits for its cwd
            got = app.queue.claim_for(sid, float(body.get("min_age", MOD_MIN_AGE)))
            return self._send(200, [{"id": m["id"], "project": m["project"],
                                     "text": f"[dp:{m['project']}:{m['id']}] " + app.message_text(m)} for m in got])
        if what == "ack":
            mid = body.get("id")
            err = app.queue.ack(mid, body.get("via") or "mod", handed=not body.get("error"), error=body.get("error"))
            m = app.queue.get(mid)
            if m and not err and m["kind"] == "send" and not body.get("error"):
                ps = app.pack(m["project"])
                if ps:
                    store.append_event(ps.pdir, "send", None, {"msg_id": mid, "status": "delivered"})
                    app.changed.set()
            return self._send(200, {"ok": err is None, "error": err})
        if what == "status":
            mid = body.get("msg_id")
            m = app.queue.get(mid)
            if not m:
                return self._err(404, "no such message")
            app.queue.set_status(mid, str(body.get("status") or "")[:40])
            ps = app.pack(m["project"])
            if ps:
                store.append_event(ps.pdir, "send", None, {"msg_id": mid, "status": body.get("status")})
                app.changed.set()
            return self._send(200, {"ok": True})
        return self._err(404, "not found")

    def _monitor_stream(self, sid, cwd, pid=""):
        if not sid:
            return self._err(400, "session needed")
        app = self.app
        q = pyqueue.Queue()
        pid = int(pid) if str(pid).isdigit() else None
        with app.lock:
            app.first_seen.setdefault(sid, app.clock())
            m = app.monitors.setdefault(sid, {"qs": [], "cwd": None})
            m["qs"].append(q)
            if cwd:
                m["cwd"] = norm_cwd(cwd)
            if pid:
                m["pid"] = pid
        app.changed.set()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.close_connection = True
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            next_ping = time.time() + PING_S
            while not app.stopping.is_set():
                try:
                    type_, data = q.get(timeout=1.0)
                except pyqueue.Empty:
                    if pid and not daemon_ctl.pid_alive(pid):
                        break  # its Claude is gone: stop counting it live; a leased message comes back after the lease
                    if time.time() >= next_ping:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                        next_ping = time.time() + PING_S
                    continue
                self.wfile.write(f"event: {type_}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with app.lock:
                m = app.monitors.get(sid)
                if m:
                    if q in m["qs"]:
                        m["qs"].remove(q)
            app.changed.set()


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # A restart must get its old port back while the last connections sit in TIME_WAIT, or open pages (whose
    # origin is that port) could never reconnect. SO_REUSEADDR still refuses a port another process listens on.
    allow_reuse_address = True


def make_server(app_port_candidates, tok, ver=None):
    """Bind the first free port. Returns (httpd, app)."""
    last = None
    for port in app_port_candidates:
        try:
            httpd = Server(("127.0.0.1", port), Handler)
        except OSError as e:
            last = e
            continue
        app = App(httpd.server_address[1], tok, ver)
        httpd.RequestHandlerClass = type("H", (Handler,), {"app": app})
        httpd.app = app
        return httpd, app
    raise OSError(f"no free port in {list(app_port_candidates)}: {last}")


def start_threads(httpd, app):
    app.tick(force=True)
    threading.Thread(target=app.run_loop, name="dp-loop", daemon=True).start()
    t = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.2}, name="dp-http", daemon=True)
    t.start()
    return t


def shutdown(app):
    app.stopping.set()
    srv = getattr(app, "httpd", None)
    if srv:
        srv.shutdown()


def serve():
    import fcntl
    sd = store.state_dir()
    os.chmod(sd, 0o700)
    lk = open(store.state_path("serve.lock"), "a+")
    end = time.time() + 5.0  # a daemon that is stopping holds it a moment longer
    while True:
        try:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            if time.time() > end:
                log("another daemon holds serve.lock; exiting")
                return 0
            time.sleep(0.1)
    tok = store.token()
    # Same port as last time unless DP_PORT says otherwise: open pages keep their origin across restarts.
    last = (store.read_json(store.state_path("last.json"), {}) or {}).get("port")
    want = int(os.environ.get("DP_PORT") or last or daemon_ctl.DEFAULT_PORT)
    ports = [want] + [p for p in daemon_ctl.PORT_RANGE if p != want and p not in CLAIMED]
    httpd, app = make_server(ports, tok)
    app.httpd = httpd
    store.write_json_atomic(store.state_path("daemon.json"),
                            {"port": app.port, "pid": os.getpid(), "token": tok, "version": app.version,
                             "started_at": dp.iso(dp.now_utc())}, mode=0o600)
    store.write_json_atomic(store.state_path("last.json"), {"port": app.port}, mode=0o600)
    log(f"decision-pack daemon {app.version} on http://127.0.0.1:{app.port}/ (pid {os.getpid()})")
    import signal

    def on_term(*_):
        threading.Thread(target=shutdown, args=(app,), daemon=True).start()
    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)
    app.tick(force=True)
    threading.Thread(target=app.run_loop, name="dp-loop", daemon=True).start()
    try:
        httpd.serve_forever(poll_interval=0.2)
    finally:
        app.stopping.set()
        d = store.read_json(store.state_path("daemon.json"), {}) or {}
        if d.get("pid") == os.getpid():
            try:
                os.unlink(store.state_path("daemon.json"))
            except OSError:
                pass
        log("stopped")
    return 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "serve":
        sys.exit(serve())
    print("usage: dpd.py serve", file=sys.stderr)
    sys.exit(2)
