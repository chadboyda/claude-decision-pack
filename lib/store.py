"""decision-pack local storage, shared by the CLI (dp.py) and the daemon (dpd.py).

Per pack, beside pack.json (Claude-owned, written by the CLI only):

    <home>/<project>/.lock                    fcntl.flock for every write, by the CLI or the daemon
    <home>/<project>/store/responses/<id>.json {"id", "version", "data"}: the page's answer to one card
    <home>/<project>/store/assets/<asset>.<ext> images the page uploaded
    <home>/<project>/store/events.jsonl       {seq, ts, type, id}: what changed, in order (SSE replay source)
    <home>/<project>/store/revs.json          {"meta/pack": n, "decisions/<id>": n, "responses/<id>": n}
    <home>/<project>/store/comments.jsonl     region comments from the page

Shared, in the state dir (~/.claude/decision-pack, or $DP_STATE_DIR):

    seq            the global event counter (an SSE `id:` is unique across packs)
    queue.sqlite   messages waiting to reach a Claude session (answers, send, comment, migrated)
    assets.json    {asset_id: absolute path}, so the page's absolute /_blob/<id> URL resolves

Every write is a tmp file, fsync, then os.replace, so a crash leaves the old file or the new one, never half of one.
Stdlib only.
"""
import contextlib
import fcntl
import json
import os
import re
import secrets
import sqlite3
import tempfile
import threading
import time
from pathlib import Path

KINDS = ("pick", "ok_recommended", "disagree_go", "change", "material", "something_else", "yes_that_stands")
MAX_BODY = 64 * 1024
MAX_UPLOAD = 10 * 1024 * 1024
UPLOAD_TYPES = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif"}
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
TEXT_CAPS = {"note": 8000, "choice_label": 300, "answered_at": 40, "answered_at_local": 60, "sent_at": 40,
             "source": 20, "choice_key": 8, "decision_id": 64, "answered_by": 64}
ANSWER_DEBOUNCE = 2.0      # a page answer waits this long for more clicks before Claude is told (one batch), then goes live
ANSWER_MAX_WAIT = 60.0     # ...but never longer than this after the first one
LEASE_S = 60.0
MAX_ATTEMPTS = 5


class StoreError(Exception):
    """A request the store refuses. `status` is the HTTP status, `code` a short machine word."""

    def __init__(self, status, code, msg):
        super().__init__(msg)
        self.status, self.code, self.msg = status, code, msg


class Conflict(StoreError):
    def __init__(self, have):
        super().__init__(409, "invalid_argument", f"version mismatch (have {have})")
        self.have = have


# ---------- paths ----------

def state_dir() -> Path:
    p = Path(os.environ.get("DP_STATE_DIR") or (Path.home() / ".claude" / "decision-pack")).expanduser()
    if not p.exists():
        p.mkdir(parents=True, exist_ok=True)
        os.chmod(p, 0o700)
    return p


def state_path(name) -> Path:
    return state_dir() / name


def store_dir(pdir) -> Path:
    return Path(pdir) / "store"


def responses_dir(pdir) -> Path:
    return store_dir(pdir) / "responses"


# ---------- atomic writes and locks ----------

def write_bytes_atomic(path, data: bytes, mode=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def write_json_atomic(path, obj, mode=None, indent=1):
    write_bytes_atomic(path, (json.dumps(obj, indent=indent, ensure_ascii=False) + "\n").encode(), mode)


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        return default


_held = threading.local()


@contextlib.contextmanager
def file_lock(path):
    """An exclusive flock on `path`, re-entrant within one thread (a save inside a held lock does not deadlock)."""
    path = str(path)
    held = getattr(_held, "locks", None)
    if held is None:
        held = _held.locks = {}
    if path in held:
        held[path][1] += 1
        try:
            yield
        finally:
            held[path][1] -= 1
        return
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+")
    fcntl.flock(fh, fcntl.LOCK_EX)
    held[path] = [fh, 1]
    try:
        yield
    finally:
        held[path][1] -= 1
        if held[path][1] == 0:
            del held[path]
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()


def pack_lock(pdir):
    """The lock every write to one pack takes: pack.json (CLI) and store/ (CLI and daemon)."""
    return file_lock(Path(pdir) / ".lock")


# ---------- global event seq and per-pack events ----------

def next_seq() -> int:
    with file_lock(state_path("seq.lock")):
        p = state_path("seq")
        try:
            n = int(p.read_text().strip() or 0)
        except (FileNotFoundError, ValueError):
            n = 0
        n += 1
        write_bytes_atomic(p, f"{n}\n".encode())
        return n


def append_event(pdir, type_, id_=None, extra=None) -> int:
    """One line in <pack>/store/events.jsonl. The daemon tails these files and pushes each line to the page."""
    seq = next_seq()
    row = {"seq": seq, "ts": time.time(), "type": type_, "id": id_}
    if extra:
        row.update(extra)
    p = store_dir(pdir) / "events.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    with pack_lock(pdir):
        with open(p, "a") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
    return seq


def read_events(pdir, after=0):
    out = []
    try:
        with open(store_dir(pdir) / "events.jsonl") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("seq", 0) > after:
                    out.append(row)
    except FileNotFoundError:
        pass
    return out


def last_seq() -> int:
    try:
        return int(state_path("seq").read_text().strip() or 0)
    except (FileNotFoundError, ValueError):
        return 0


# ---------- doc versions ----------

def revs(pdir) -> dict:
    return read_json(store_dir(pdir) / "revs.json", {}) or {}


def bump(pdir, key) -> int:
    with pack_lock(pdir):
        r = revs(pdir)
        r[key] = int(r.get(key, 0)) + 1
        write_json_atomic(store_dir(pdir) / "revs.json", r)
        return r[key]


def set_revs(pdir, updates: dict):
    with pack_lock(pdir):
        r = revs(pdir)
        r.update(updates)
        write_json_atomic(store_dir(pdir) / "revs.json", r)
        return r


# ---------- responses ----------

def read_response(pdir, did):
    return read_json(responses_dir(pdir) / f"{did}.json")


def list_responses(pdir):
    """[{id, version, data}] for every stored response, oldest answer first."""
    out = []
    d = responses_dir(pdir)
    if d.is_dir():
        for f in sorted(d.glob("*.json")):
            try:
                doc = json.loads(f.read_text())
            except (OSError, ValueError):
                continue
            if isinstance(doc, dict) and isinstance(doc.get("data"), dict):
                out.append(doc)
    out.sort(key=lambda x: x["data"].get("answered_at") or "")
    return out


def validate_response(decision_ids, did, raw: bytes):
    """The body of a page PUT ({data, if_version?}) as (data, if_version), or StoreError."""
    if len(raw) > MAX_BODY:
        raise StoreError(413, "too_large", f"body over {MAX_BODY // 1024} KB")
    if not ID_RE.match(did or "") or did not in decision_ids:
        raise StoreError(404, "unknown_id", f"no decision {did!r} in this pack")
    try:
        body = json.loads(raw.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        raise StoreError(400, "bad_json", "body is not JSON")
    if not isinstance(body, dict) or not isinstance(body.get("data"), dict):
        raise StoreError(400, "bad_body", "body needs a data object")
    data = dict(body["data"])
    iv = body.get("if_version")
    if iv is not None and (isinstance(iv, bool) or not isinstance(iv, int)):
        raise StoreError(400, "bad_version", "if_version must be an integer")
    kind = data.get("kind")
    if kind is not None and kind not in KINDS:
        raise StoreError(400, "bad_kind", f"kind {kind!r} is not one of {', '.join(KINDS)}")
    dv = data.get("decision_version", 1)
    if isinstance(dv, bool) or not isinstance(dv, int):
        raise StoreError(400, "bad_decision_version", "decision_version must be an integer")
    if data.get("decision_id") not in (None, did):
        raise StoreError(400, "bad_decision_id", "decision_id does not match the URL")
    data["decision_id"] = did
    for k, cap in TEXT_CAPS.items():
        v = data.get(k)
        if v is not None and not isinstance(v, str):
            raise StoreError(400, "bad_field", f"{k} must be a string")
        if isinstance(v, str) and len(v) > cap:
            raise StoreError(400, "too_long", f"{k} is over {cap} characters")
    regions = data.get("regions") or []
    if not isinstance(regions, list) or len(regions) > 50 or not all(isinstance(g, dict) for g in regions):
        raise StoreError(400, "bad_regions", "regions must be a list of at most 50 objects")
    aids = data.get("asset_ids") or []
    if not isinstance(aids, list) or len(aids) > 20 or not all(isinstance(a, str) and len(a) <= 64 for a in aids):
        raise StoreError(400, "bad_asset_ids", "asset_ids must be at most 20 short strings")
    return data, iv


def put_response(pdir, did, data, if_version=None, event=True):
    """Write one response doc; returns its new version. Conflict when if_version is given and stale."""
    with pack_lock(pdir):
        cur = read_response(pdir, did)
        have = (cur or {}).get("version", 0)
        if if_version is not None and if_version != have:
            raise Conflict(have)
        version = have + 1
        write_json_atomic(responses_dir(pdir) / f"{did}.json", {"id": did, "version": version, "data": data})
        r = revs(pdir)
        r[f"responses/{did}"] = version
        write_json_atomic(store_dir(pdir) / "revs.json", r)
    if event:
        append_event(pdir, "response", did)
    return version


def only_sent_at_changed(old, new) -> bool:
    if not old:
        return False
    a, b = dict(old), dict(new)
    for k in ("sent_at", "received_at", "answered_by"):
        a.pop(k, None)
        b.pop(k, None)
    return a == b


# ---------- uploads ----------

def save_asset(pdir, ctype, raw: bytes) -> str:
    ext = UPLOAD_TYPES.get((ctype or "").split(";")[0].strip().lower())
    if not ext:
        raise StoreError(415, "bad_type", "only PNG, JPEG, WebP and GIF images")
    if not raw:
        raise StoreError(400, "empty", "empty upload")
    if len(raw) > MAX_UPLOAD:
        raise StoreError(413, "too_large", "image over 10 MB")
    import hashlib
    aid = hashlib.sha256(raw).hexdigest()[:16]
    p = store_dir(pdir) / "assets" / f"{aid}.{ext}"
    if not p.exists():
        write_bytes_atomic(p, raw)
    with file_lock(state_path("assets.lock")):
        m = read_json(state_path("assets.json"), {}) or {}
        if m.get(aid) != str(p):
            m[aid] = str(p)
            write_json_atomic(state_path("assets.json"), m, mode=0o600)
    return aid


def asset_path(aid):
    if not re.fullmatch(r"[0-9a-f]{16}", aid or ""):
        return None
    p = (read_json(state_path("assets.json"), {}) or {}).get(aid)
    return p if p and os.path.isfile(p) else None


def _append_comment_rows(pdir, rows):
    p = store_dir(pdir) / "comments.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    with pack_lock(pdir):
        with open(p, "a") as fh:
            fh.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)


def add_comment(pdir, anchor, text, now=None):
    row = {"id": "c_" + secrets.token_hex(5), "anchor": anchor, "text": text, "at": now or time.time()}
    _append_comment_rows(pdir, [row])
    return row


def _comment_rows(pdir):
    out = []
    try:
        for line in (store_dir(pdir) / "comments.jsonl").read_text().splitlines():
            with contextlib.suppress(ValueError):
                out.append(json.loads(line))
    except FileNotFoundError:
        pass
    return out


def list_comments(pdir):
    """Comment threads, oldest first: each top-level comment with its `replies` and `resolved` folded in."""
    threads, by_id = [], {}
    for row in _comment_rows(pdir):
        if row.get("reply_to"):
            t = by_id.get(row["reply_to"])
            if t:
                t["replies"].append({k: row.get(k) for k in ("id", "text", "by", "at")})
        elif row.get("resolve"):
            if row["resolve"] in by_id:
                by_id[row["resolve"]]["resolved"] = True
        elif row.get("id"):
            t = dict(row, replies=[], resolved=False)
            by_id[t["id"]] = t
            threads.append(t)
    return threads


def get_comment(pdir, cid):
    return next((t for t in list_comments(pdir) if t["id"] == cid), None)


def reply_comment(pdir, cid, text, by="claude", resolve=False, now=None):
    """Claude's reply to a thread (and optionally resolve it). Returns the folded thread; StoreError when unknown."""
    if not get_comment(pdir, cid):
        raise StoreError(404, "not_found", f"no comment {cid}")
    at = now or time.time()
    rows = [{"id": "r_" + secrets.token_hex(5), "reply_to": cid, "text": text, "by": by, "at": at}] if text else []
    if resolve:
        rows.append({"resolve": cid, "at": at})
    _append_comment_rows(pdir, rows)
    t = get_comment(pdir, cid)
    append_event(pdir, "comment", cid, {"thread": t})
    return t


# ---------- token ----------

def token() -> str:
    """32 random bytes in hex, made once and reused across daemon restarts (the page keeps working)."""
    p = state_path("token")
    with file_lock(state_path("token.lock")):
        try:
            t = p.read_text().strip()
            if re.fullmatch(r"[0-9a-f]{64}", t):
                return t
        except FileNotFoundError:
            pass
        t = secrets.token_hex(32)
        write_bytes_atomic(p, (t + "\n").encode(), mode=0o600)
        return t


# ---------- queue (Todo Watch's lease model) ----------

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
  id TEXT PRIMARY KEY, project TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL,
  target_session TEXT, cwd TEXT, created_at REAL NOT NULL, not_before REAL NOT NULL,
  claimed_by TEXT, claimed_at REAL, lease_until REAL, attempts INTEGER NOT NULL DEFAULT 0,
  handed_at REAL, acked_at REAL, error TEXT, status TEXT);
CREATE INDEX IF NOT EXISTS messages_open ON messages(handed_at, error);
"""


class Queue:
    """Messages to Claude sessions. A page answer is on disk (store/responses) before it is queued: the queue only
    decides when a session is told. A message is leased for LEASE_S to one channel (monitor or mod) at a time,
    at most MAX_ATTEMPTS times; an ack marks it handed and it is never handed out again."""

    def __init__(self, path=None, clock=time.time):
        self.path = str(path or state_path("queue.sqlite"))
        self.clock = clock
        self._lock = threading.RLock()
        new = not os.path.exists(self.path)
        self.db = sqlite3.connect(self.path, timeout=10, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        if new:
            with contextlib.suppress(OSError):
                os.chmod(self.path, 0o600)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=10000")
        self.db.executescript(SCHEMA)

    @contextlib.contextmanager
    def tx(self):
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield self.db
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise

    def close(self):
        with contextlib.suppress(Exception):
            self.db.close()

    @staticmethod
    def row(r):
        if r is None:
            return None
        d = dict(r)
        d["payload"] = json.loads(d["payload"] or "{}")
        return d

    def get(self, mid):
        with self._lock:
            return self.row(self.db.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone())

    def all(self, project=None):
        with self._lock:
            q = "SELECT * FROM messages" + (" WHERE project=?" if project else "") + " ORDER BY created_at"
            return [self.row(r) for r in self.db.execute(q, (project,) if project else ()).fetchall()]

    def add(self, project, kind, payload, not_before=None, cwd=None, mid=None):
        now = self.clock()
        mid = mid or "m_" + secrets.token_hex(6)
        with self.tx() as c:
            c.execute("INSERT INTO messages(id, project, kind, payload, cwd, created_at, not_before) VALUES (?,?,?,?,?,?,?)",
                      (mid, project, kind, json.dumps(payload), cwd, now, now if not_before is None else not_before))
        return mid

    def _open_answers(self, c, project):
        return c.execute("SELECT * FROM messages WHERE project=? AND kind='answers' AND handed_at IS NULL AND error IS NULL"
                         " AND claimed_at IS NULL ORDER BY created_at LIMIT 1", (project,)).fetchone()

    def add_answer(self, project, did, cwd=None):
        """Create or extend this project's one open `answers` message; Claude hears once the clicking stops."""
        now = self.clock()
        with self.tx() as c:
            r = self._open_answers(c, project)
            if r:
                p = json.loads(r["payload"])
                ids = p.setdefault("ids", [])
                if did not in ids:
                    ids.append(did)
                nb = min(now + ANSWER_DEBOUNCE, r["created_at"] + ANSWER_MAX_WAIT)
                c.execute("UPDATE messages SET payload=?, not_before=? WHERE id=?", (json.dumps(p), nb, r["id"]))
                return r["id"]
            mid = "m_" + secrets.token_hex(6)
            c.execute("INSERT INTO messages(id, project, kind, payload, cwd, created_at, not_before) VALUES (?,?,?,?,?,?,?)",
                      (mid, project, "answers", json.dumps({"ids": [did]}), cwd, now, now + ANSWER_DEBOUNCE))
            return mid

    def flush_send(self, project, text, anchor, cwd=None):
        """Send to Claude: fold the project's pending answers into one `send` message that goes out now."""
        now = self.clock()
        with self.tx() as c:
            ids = []
            for r in c.execute("SELECT * FROM messages WHERE project=? AND kind='answers' AND handed_at IS NULL"
                               " AND error IS NULL AND claimed_at IS NULL", (project,)).fetchall():
                ids += [i for i in json.loads(r["payload"]).get("ids", []) if i not in ids]
                c.execute("UPDATE messages SET handed_at=?, acked_at=?, status='merged' WHERE id=?", (now, now, r["id"]))
            mid = "m_" + secrets.token_hex(6)
            c.execute("INSERT INTO messages(id, project, kind, payload, cwd, created_at, not_before) VALUES (?,?,?,?,?,?,?)",
                      (mid, project, "send", json.dumps({"text": text, "anchor": anchor, "ids": ids}), cwd, now, now))
            return mid

    def pending(self):
        """Every message not handed and not failed."""
        with self._lock:
            return [self.row(r) for r in self.db.execute(
                "SELECT * FROM messages WHERE handed_at IS NULL AND error IS NULL ORDER BY created_at").fetchall()]

    def set_target(self, mid, sid):
        with self.tx() as c:
            c.execute("UPDATE messages SET target_session=? WHERE id=? AND handed_at IS NULL", (sid, mid))

    def lease(self, mid, by):
        """Lease one message to a channel. None when it is out with another channel, handed, or used up."""
        now = self.clock()
        with self.tx() as c:
            r = c.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
            if not r or r["handed_at"] or r["error"]:
                return None
            if r["lease_until"] and r["lease_until"] > now:
                return None
            if r["attempts"] >= MAX_ATTEMPTS:
                c.execute("UPDATE messages SET error='lease_failed' WHERE id=?", (mid,))
                return None
            c.execute("UPDATE messages SET claimed_by=?, claimed_at=?, lease_until=?, attempts=attempts+1 WHERE id=?",
                      (by, now, now + LEASE_S, mid))
            return self.row(c.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone())

    def claim_for(self, sid, min_age=30.0):
        """The mod's fallback: due messages routed to this session that no channel took for min_age seconds."""
        now = self.clock()
        out = []
        for m in self.pending():
            if m["target_session"] != sid or m["not_before"] > now - min_age:
                continue
            got = self.lease(m["id"], "mod:" + sid)
            if got:
                out.append(got)
        return out

    def ack(self, mid, via, handed=True, error=None):
        """Record what the channel did. None when recorded (a repeated handed ack too), else why not."""
        now = self.clock()
        with self.tx() as c:
            r = c.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
            if not r:
                return "no such message"
            if r["handed_at"]:
                return None if handed else "already handed over"
            if handed:
                c.execute("UPDATE messages SET handed_at=?, acked_at=?, claimed_by=?, error=NULL, status='handed' WHERE id=?",
                          (now, now, via, mid))
            else:
                c.execute("UPDATE messages SET error=?, lease_until=NULL WHERE id=?", (str(error or "refused")[:300], mid))
        return None

    def set_status(self, mid, status):
        with self.tx() as c:
            c.execute("UPDATE messages SET status=? WHERE id=?", (status, mid))

    def answer_marks(self, project):
        """The project's pending answer batches as they stand now: take this before sync reads the store."""
        with self._lock:
            return [(r["id"], r["payload"], r["not_before"]) for r in self.db.execute(
                "SELECT id, payload, not_before FROM messages WHERE project=? AND handed_at IS NULL AND error IS NULL"
                " AND kind IN ('answers','migrated')", (project,)).fetchall()]

    def mark_synced(self, marks):
        """Claude ran sync: close the batches in `marks` (from answer_marks) that have not changed since. A batch
        extended or made after the marks were taken holds an answer that sync did not read, so it stays pending."""
        now = self.clock()
        n = 0
        with self.tx() as c:
            for mid, payload, nb in marks:
                n += c.execute("UPDATE messages SET handed_at=?, acked_at=?, status='synced' WHERE id=? AND payload=?"
                               " AND not_before=? AND handed_at IS NULL AND error IS NULL", (now, now, mid, payload, nb)).rowcount
        return n

    def counts(self):
        now = self.clock()
        p = self.pending()
        return {"pending": len(p), "claimed": sum(1 for m in p if m["lease_until"] and m["lease_until"] > now)}
