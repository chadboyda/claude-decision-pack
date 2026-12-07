"""Tests for `decision-pack migrate` (lib/migrate.py), with the fixtures in lib/fixtures/migrate/.

python3 -m pytest -q lib/test_migrate.py   (from the plugin root)
"""
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import dp  # noqa: E402
import migrate  # noqa: E402
import store  # noqa: E402
from test_dp import isolate, restore, sample  # noqa: E402

MFIX = HERE / "fixtures" / "migrate"


class TestMigrate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="dp-migrate-")
        self.env = isolate(self.tmp)
        cfg = dp.config_path()
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(json.dumps({"home": self.tmp, "cwd": "/work/here"}))
        home = Path(self.tmp)
        # answered: Q-1 open never synced, Q-2 open synced Dec 1, Q-3 decided; answers in all three sources
        pk = sample()
        pk["project"] = "answered"
        pk["artifact_url"] = "https://claude.ai/artifact/Answered"
        pk["decisions"][1]["synced_answer_at"] = "2026-12-01T00:00:00Z"
        pk["decisions"][2].update(status="decided", synced_answer_at="2026-12-02T10:00:00Z",
                                  outcome={"choice_key": "A", "by": "user", "decided_at": "2026-12-02T10:00:00Z"},
                                  mirrors={"log": True, "todo_watch": True, "page": False})
        pk["decisions"][0]["options"][1]["shots"][0]["path"] = str(home / "gone.png")  # a shot that is missing
        dp.save_pack(pk)
        shutil.copytree(MFIX / "answered" / "outbox", home / "answered" / "outbox")
        shutil.copy(MFIX / "decisions.jsonl", home / "decisions.jsonl")
        # closed: every card decided
        pk = sample()
        pk["project"] = "closed"
        pk["artifact_url"] = "https://claude.ai/artifact/Closed"
        for d in pk["decisions"]:
            d.update(status="decided", synced_answer_at="2026-11-20T10:00:00Z",
                     outcome={"choice_key": "A", "by": "user", "decided_at": "2026-11-20T10:00:00Z"})
        dp.save_pack(pk)
        # a pack only in ~/.decision-pack (a session that ran without the config)
        os.environ["DECISION_PACK_HOME"] = str(Path(os.environ["HOME"]) / ".decision-pack")
        pk = sample()
        pk["project"] = "stray"
        dp.save_pack(pk)
        dp.write_json(dp.registry_path(), {"stray": {"artifact_url": "https://claude.ai/artifact/Stray", "owner_session": None}})
        os.environ["DECISION_PACK_HOME"] = self.tmp

    def tearDown(self):
        restore(self.env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def by_project(self, reports):
        return {r["project"]: r for r in reports}

    def test_migrate_all(self):
        before = {p: json.loads((Path(self.tmp) / p / "pack.json").read_text()) for p in ("answered", "closed")}
        reps = self.by_project(migrate.migrate())
        self.assertEqual(set(reps), {"answered", "closed", "stray"})
        a = reps["answered"]
        self.assertTrue(a["ok"], a.get("error"))
        self.assertEqual(a["before"], a["after"])  # status counts equal before and after
        self.assertEqual((a["before"]["open"], a["before"]["decided"]), (2, 1))
        self.assertEqual(sorted(a["written"]), ["Q-1", "Q-2", "Q-3"])
        pdir = Path(self.tmp) / "answered"
        r1 = store.read_response(pdir, "Q-1")["data"]
        self.assertEqual((r1["choice_key"], r1["note"]), ("B", "later"))  # the dump is newest: it beats ingest
        self.assertTrue(r1["asset_ids_unavailable"])
        self.assertEqual(a["unavailable_assets"], ["Q-1: a1b2c3d4e5f60718"])
        self.assertEqual(store.read_response(pdir, "Q-2")["data"]["source"], "chat")  # the default row is skipped
        r3 = store.read_response(pdir, "Q-3")["data"]
        self.assertEqual((r3["source"], r3["log_source"], r3["note"]), ("log", "page", "yes do it"))
        # only the open card with an answer newer than its last sync is queued for a session
        self.assertEqual(a["queued"], ["Q-1"])
        q = store.Queue()
        msgs = q.all()
        self.assertEqual([(m["project"], m["kind"], m["payload"]["ids"], m["cwd"]) for m in msgs],
                         [("answered", "migrated", ["Q-1"], "/work/here")])
        # decisions untouched; only the local block and the artifact_url rename
        after = json.loads((pdir / "pack.json").read_text())
        self.assertEqual(after["decisions"], before["answered"]["decisions"])
        self.assertEqual(after["legacy_artifact_url"], "https://claude.ai/artifact/Answered")
        self.assertNotIn("artifact_url", after)
        self.assertEqual(after["local"]["url"], "http://127.0.0.1:47851/p/answered/")
        self.assertEqual(after["local"]["cwd"], "/work/here")
        self.assertEqual(dp.read_json(dp.registry_path())["answered"]["local_url"], after["local"]["url"])
        self.assertTrue(any("gone.png" in m for m in a["missing_shots"]))
        # the closed pack stays closed and queues nothing
        c = reps["closed"]
        self.assertEqual((c["before"], c["queued"]), (c["after"], []))
        self.assertEqual(c["after"]["decided"], 3)
        self.assertEqual([d["status"] for d in json.loads((Path(self.tmp) / "closed" / "pack.json").read_text())["decisions"]],
                         ["decided"] * 3)
        self.assertEqual(store.read_response(Path(self.tmp) / "closed", "Q-1")["data"]["source"], "log")
        # the stray pack is copied into the configured home; the original stays as it was
        s = reps["stray"]
        self.assertTrue(s["copied_from"].endswith(".decision-pack/stray"))
        self.assertTrue((Path(self.tmp) / "stray" / "pack.json").exists())
        self.assertNotIn("local", json.loads((Path(s["copied_from"]) / "pack.json").read_text()))
        self.assertEqual(dp.read_json(dp.registry_path())["stray"]["artifact_url"], "https://claude.ai/artifact/Stray")
        # a second run changes nothing
        again = self.by_project(migrate.migrate())
        self.assertEqual({p: (r["written"], r["changed"]) for p, r in again.items()},
                         {p: ([], False) for p in ("answered", "closed", "stray")})
        self.assertEqual(again["answered"]["queue_note"], "already queued by an earlier run")
        self.assertEqual(len(store.Queue().all()), 1)
        self.assertEqual(json.loads((pdir / "pack.json").read_text()), after)

    def test_sync_after_migrate_records_the_stalled_answer(self):
        migrate.migrate(["answered"])
        out = io.StringIO()
        with redirect_stdout(out):
            dp.main(["sync", "answered", "--apply", "--no-tw"])
        res = json.loads(out.getvalue())
        self.assertEqual([(r["id"], r["choice"]) for r in res["recorded"]], [("Q-1", "B")])
        self.assertEqual(dp.find(dp.load_pack("answered"), "Q-1")["status"], "decided")
        self.assertEqual(res["queue_cleared"], 1)

    def test_logged_answer_after_last_sync_is_not_a_new_answer(self):
        """A decided card whose newest log row (a chat answer) is later than synced_answer_at: the log row was
        recorded already, so migrate queues nothing, poll and the hook see nothing new, and sync logs nothing again."""
        with open(dp.log_path(), "a") as fh:
            fh.write(json.dumps({"id": "Q-3", "project": "closed", "question": "x", "choice_key": "B",
                                 "kind": "something_else", "source": "chat", "words": "changed my mind",
                                 "answered_at": "2026-12-07T20:06:17Z"}) + "\n")
        rows_before = len(dp.read_log())
        self.assertEqual(self.by_project(migrate.migrate(dry_run=True))["closed"]["queued"], [])
        rep = self.by_project(migrate.migrate(["closed"]))["closed"]
        self.assertEqual(rep["queued"], [])
        self.assertEqual(store.read_response(Path(self.tmp) / "closed", "Q-3")["data"]["source"], "log")
        out = io.StringIO()
        with redirect_stdout(out):
            dp.main(["poll", "--local"])
        self.assertEqual(out.getvalue(), "")
        out = io.StringIO()
        with redirect_stdout(out):
            dp.main(["sync", "closed", "--apply", "--no-tw"])
        self.assertEqual(json.loads(out.getvalue())["recorded"], [])
        self.assertEqual(len(dp.read_log()), rows_before)

    def test_dry_run_writes_nothing(self):
        snap = {p: (Path(self.tmp) / p / "pack.json").read_text() for p in ("answered", "closed")}
        reps = self.by_project(migrate.migrate(dry_run=True))
        self.assertEqual(reps["answered"]["queued"], ["Q-1"])
        self.assertEqual(sorted(reps["answered"]["written"]), ["Q-1", "Q-2", "Q-3"])
        self.assertEqual({p: (Path(self.tmp) / p / "pack.json").read_text() for p in snap}, snap)
        self.assertFalse((Path(self.tmp) / "answered" / "store").exists())
        self.assertFalse((Path(self.tmp) / "stray").exists())
        self.assertIn("Dry run", migrate.report_text(list(reps.values()), True))

    def test_count_change_rolls_back(self):
        pdir = Path(self.tmp) / "answered"
        raw = (pdir / "pack.json").read_bytes()
        real = migrate.counts
        calls = {"n": 0}

        def flaky(pack):
            calls["n"] += 1
            c = real(pack)
            return dict(c, open=c["open"] + (calls["n"] > 1))
        migrate.counts = flaky
        try:
            rep = migrate.migrate_pack(pdir)
        finally:
            migrate.counts = real
        self.assertFalse(rep["ok"])
        self.assertIn("decision counts changed", rep["error"])
        self.assertEqual((pdir / "pack.json").read_bytes(), raw)
        self.assertEqual(store.list_responses(pdir), [])

    def test_cli_migrate_report(self):
        out = io.StringIO()
        with redirect_stdout(out):
            dp.main(["migrate", "answered", "closed"])
        text = out.getvalue()
        self.assertIn("- answered: open 2->2, needs_material 0->0, decided 1->1 · 3 answer(s) stored · 1 queued", text)
        self.assertIn("missing shots (1)", text)


if __name__ == "__main__":
    unittest.main()
