"""`decision-pack migrate`: move packs off claude.ai Artifacts onto the local server.

Per pack (SPEC.md "Migration"):
  1. count decisions by status (and unclosed mirrors) before;
  2. rebuild store/responses/<id>.json from what is on disk, newest answer per card, preferring
     (a) outbox/read/responses/*.json (ArtifactData dumps), (b) outbox/responses-*.json (ingest),
     (c) the newest decisions.jsonl row (source "log"; a default is not an answer and is skipped);
  3. leave every decision alone: only the `local` block is added and artifact_url becomes legacy_artifact_url;
  4. queue one `migrated` message for answers newer than the card's synced_answer_at on a card still open, so the
     answers that stopped at the account switch reach a session;
  5. report missing shots; 6. flag upload ids that pointed at artifact blobs (asset_ids_unavailable);
  7. a pack only in another home is copied into the configured home when the name is free (the original stays);
  8. the registry entry gets local_url; 9. counts after must equal counts before, or the pack is rolled back;
  10. a second run changes nothing.
"""
import collections
import json
import os
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import dp  # noqa: E402
import store  # noqa: E402

OPEN = ("open", "needs_material")


def counts(pack):
    c = collections.Counter(d.get("status") for d in pack.get("decisions") or [])
    return {"open": c.get("open", 0), "needs_material": c.get("needs_material", 0),
            "decided": c.get("decided", 0) + c.get("defaulted", 0),
            "other": sum(v for k, v in c.items() if k not in ("open", "needs_material", "decided", "defaulted")),
            "by_status": dict(sorted(c.items(), key=lambda kv: str(kv[0]))),
            "unclosed": sum(1 for d in pack.get("decisions") or [] if dp.is_unclosed(d))}


def primary_home():
    configured = dp.config().get("home")
    return Path(os.path.expandvars(configured)).expanduser() if configured else dp.root()


def _flat(doc, stem):
    if not isinstance(doc, dict):
        return None
    data = doc.get("data") if isinstance(doc.get("data"), dict) else doc
    data = dict(data)
    did = data.get("decision_id") or doc.get("id") or stem
    data["decision_id"] = did
    return dp.migrate(data)


def candidates(pdir, project):
    """{id: [(rank, response)]} from the three sources, rank 0 best."""
    out = collections.defaultdict(list)
    for f in sorted((pdir / "outbox" / "read" / "responses").glob("*.json")):
        try:
            r = _flat(json.loads(f.read_text()), f.stem)
        except (OSError, ValueError):
            continue
        if r and r.get("answered_at"):
            out[r["decision_id"]].append((0, r))
    for f in sorted((pdir / "outbox").glob("responses-*.json")):
        try:
            r = _flat(json.loads(f.read_text()), f.stem[len("responses-"):])
        except (OSError, ValueError):
            continue
        if r and r.get("answered_at"):
            out[r["decision_id"]].append((1, r))
    newest = {}
    for row in dp.read_log():
        if row.get("project") != project or not row.get("answered_at") or row.get("source") == "default":
            continue
        cur = newest.get(row["id"])
        if not cur or dp.parse_iso(row["answered_at"]) >= dp.parse_iso(cur["answered_at"]):
            newest[row["id"]] = row
    for did, row in newest.items():
        out[did].append((2, {
            "decision_id": did, "decision_version": row.get("decision_version") or 1, "kind": row.get("kind"),
            "choice_key": row.get("choice_key"), "choice_label": row.get("choice_label"),
            "was_recommended": None, "note": row.get("words") or "", "regions": row.get("regions") or [],
            "asset_ids": row.get("asset_ids") or [], "source": "log", "log_source": row.get("source"),
            "answered_by": None, "answered_at": row["answered_at"],
            "answered_at_local": row.get("answered_at_local"), "sent_at": None}))
    return out


def best(cands):
    """Newest answered_at; a tie goes to the better source."""
    return sorted(cands, key=lambda rc: (dp.parse_iso(rc[1]["answered_at"]), -rc[0]))[-1][1]


def missing_shots(pack):
    miss = []
    for did, s in dp.pack_shots(pack):
        if s.get("path") and not os.path.isfile(s["path"]):
            miss.append(f"{did}: {s['path']}")
        for c in s.get("callouts") or []:
            if c.get("crop_path") and not os.path.isfile(c["crop_path"]):
                miss.append(f"{did}: {c['crop_path']}")
    return miss


def pack_cwd(pack, cwd):
    return (dp.config().get("cwd") or (pack.get("local") or {}).get("cwd") or pack.get("cwd") or cwd or os.getcwd())


def migrate_pack(pdir, dry_run=False, cwd=None, queue=None):
    pdir = Path(pdir)
    pack = dp.migrate(json.loads((pdir / "pack.json").read_text()))
    project = pack["project"]
    before = counts(pack)
    rep = {"project": project, "dir": str(pdir), "before": before, "after": before, "written": [], "queued": [],
           "missing_shots": missing_shots(pack), "unavailable_assets": [], "changed": False, "ok": True}
    ids = {d["id"] for d in pack.get("decisions") or []}
    by_id = {d["id"]: d for d in pack.get("decisions") or []}
    backup_pack = (pdir / "pack.json").read_bytes()
    backup_resp = {}
    try:
        # 2. responses
        for did, cs in sorted(candidates(pdir, project).items()):
            if did not in ids:
                continue
            r = best(cs)
            aids = r.get("asset_ids") or []
            if aids and not all(store.asset_path(a) for a in aids):
                r["asset_ids_unavailable"] = True
                rep["unavailable_assets"] += [f"{did}: {a}" for a in aids if not store.asset_path(a)]
            cur = store.read_response(pdir, did)
            if cur and (cur.get("data") or {}).get("answered_at") and \
                    dp.parse_iso(cur["data"]["answered_at"]) >= dp.parse_iso(r["answered_at"]):
                continue
            rep["written"].append(did)
            if not dry_run:
                backup_resp[did] = cur
                store.put_response(pdir, did, r, event=False)
        # 3. pack.json: only the local block and the artifact_url rename
        changed = False
        if not pack.get("local"):
            pack["local"] = {"url": dp.local_url(project), "cwd": pack_cwd(pack, cwd), "owner_session": None,
                             "served_since": dp.iso(dp.now_utc())}
            changed = True
        if pack.get("artifact_url") and not pack.get("legacy_artifact_url"):
            pack["legacy_artifact_url"] = pack.pop("artifact_url")
            changed = True
        if changed and not dry_run:
            with store.pack_lock(pdir):
                store.write_json_atomic(pdir / "pack.json", pack)
            reg_entry(pdir.parent, project, pack["local"]["url"])
        rep["changed"] = changed or bool(rep["written"])
        # 4. answers that never reached a session
        resp = {r["id"]: r["data"] for r in store.list_responses(pdir)} if not dry_run else {}
        if dry_run:
            for did, cs in candidates(pdir, project).items():
                if did in ids:
                    cur = store.read_response(pdir, did)
                    resp[did] = (cur or {}).get("data") or best(cs)
        for did, r in sorted(resp.items()):
            d = by_id.get(did)
            if not d or d.get("status") not in OPEN or not r.get("answered_at"):
                continue
            last = d.get("synced_answer_at")
            if not last or dp.parse_iso(r["answered_at"]) > dp.parse_iso(last):
                rep["queued"].append(did)
        if rep["queued"] and not dry_run and queue is not None:
            if not any(m["kind"] == "migrated" for m in queue.all(project)):
                queue.add(project, "migrated", {"ids": rep["queued"]}, cwd=pack["local"]["cwd"])
            else:
                rep["queue_note"] = "already queued by an earlier run"
        # 9. nothing about the decisions may have moved
        after = counts(dp.migrate(json.loads((pdir / "pack.json").read_text()))) if not dry_run else before
        rep["after"] = after
        if after != before:
            raise RuntimeError(f"decision counts changed {before} -> {after}")
        rep["url"] = (pack.get("local") or {}).get("url") or dp.local_url(project)
    except Exception as e:
        rep["ok"] = False
        rep["error"] = f"{type(e).__name__}: {e}"
        if not dry_run:
            (pdir / "pack.json").write_bytes(backup_pack)
            for did, cur in backup_resp.items():
                f = store.responses_dir(pdir) / f"{did}.json"
                if cur is None:
                    f.unlink(missing_ok=True)
                else:
                    store.write_json_atomic(f, cur)
        rep["url"] = dp.local_url(project)
    return rep


def reg_entry(home, project, url, extra=None):
    path = dp.registry_path(home)
    with store.file_lock(path.with_suffix(".lock")):
        reg = dp.read_json(path, {}) or {}
        e = dict(reg.get(project) or {})
        if e.get("local_url") == url and not extra:
            return
        e["local_url"] = url
        for k, v in (extra or {}).items():
            e.setdefault(k, v)
        reg[project] = e
        dp.write_json(path, reg)


def migrate(projects=None, dry_run=False, cwd=None):
    """Migrate the named packs, or every pack in every home. Returns one report per pack."""
    home = primary_home()
    seen, todo = set(), []
    for h in dp.pack_homes():
        for pj in sorted(Path(h).glob("*/pack.json")):
            try:
                project = json.loads(pj.read_text()).get("project")
            except (OSError, ValueError):
                continue
            if not project or (projects and project not in projects) or project in seen:
                continue
            seen.add(project)
            todo.append((Path(h), pj.parent, project))
    if projects:
        for p in projects:
            if p not in seen:
                todo.append((None, None, p))
    q = None if dry_run else store.Queue()
    reports = []
    for h, pdir, project in todo:
        if pdir is None:
            reports.append({"project": project, "ok": False, "error": "no such pack in any home"})
            continue
        copied = None
        if Path(h).resolve() != home.resolve():
            dst = home / pdir.name
            if not (dst / "pack.json").exists():
                copied = str(pdir)
                if not dry_run:
                    shutil.copytree(pdir, dst, ignore=shutil.ignore_patterns(".lock"))
                    old = (dp.read_json(dp.registry_path(h), {}) or {}).get(project) or {}
                    reg_entry(home, project, dp.local_url(project), extra=old)
                    pdir = dst
        rep = migrate_pack(pdir, dry_run=dry_run, cwd=cwd, queue=q)
        if copied:
            rep["copied_from"] = copied
        reports.append(rep)
    if q:
        q.close()
    return reports


def report_text(reports, dry_run=False):
    out = [("Dry run: nothing written. " if dry_run else "") + f"{len(reports)} pack(s)"]
    for r in sorted(reports, key=lambda r: (-(r.get("before", {}).get("open", 0) + r.get("before", {}).get("needs_material", 0)),
                                            r["project"])):
        if not r.get("ok") and "before" not in r:
            out.append(f"- {r['project']}: FAILED {r.get('error')}")
            continue
        b, a = r["before"], r["after"]
        line = (f"- {r['project']}: open {b['open']}->{a['open']}, needs_material {b['needs_material']}->{a['needs_material']},"
                f" decided {b['decided']}->{a['decided']} · {len(r['written'])} answer(s) stored · "
                f"{len(r['queued'])} queued for a session · {r['url']}")
        if r.get("copied_from"):
            line += f" · copied from {r['copied_from']}"
        if not r.get("ok"):
            line += f" · FAILED, rolled back: {r.get('error')}"
        out.append(line)
        if r.get("missing_shots"):
            out.append(f"    missing shots ({len(r['missing_shots'])}): " + "; ".join(r["missing_shots"][:5]))
        if r.get("unavailable_assets"):
            out.append(f"    uploads only on the old artifact ({len(r['unavailable_assets'])}): "
                       + "; ".join(r["unavailable_assets"][:5]))
    return "\n".join(out)
