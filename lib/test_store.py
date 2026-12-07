"""Tests for lib/store.py: atomic writes, the pack lock, doc versions, response checks and the queue.

python3 -m pytest -q lib/test_store.py   (from the plugin root)
"""
import json
import os
import subprocess
import sys
import tempfile
import shutil
import textwrap
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import store  # noqa: E402

IDS = {"Q-1", "Q-2"}


def body(**data):
    d = {"decision_id": "Q-1", "decision_version": 1, "kind": "pick", "choice_key": "A", "note": "",
         "regions": [], "asset_ids": [], "answered_at": "2026-12-07T20:00:00Z"}
    d.update(data)
    return json.dumps({"data": d}).encode()


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="dp-store-"))
        self.old = os.environ.get("DP_STATE_DIR")
        os.environ["DP_STATE_DIR"] = str(self.tmp / "state")
        self.pdir = self.tmp / "pack"
        self.pdir.mkdir()

    def tearDown(self):
        if self.old is None:
            os.environ.pop("DP_STATE_DIR", None)
        else:
            os.environ["DP_STATE_DIR"] = self.old
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestAtomic(StoreCase):
    def test_crash_before_replace_leaves_target_intact(self):
        target = self.pdir / "pack.json"
        store.write_json_atomic(target, {"v": 1})
        # A process that dies between writing the tmp file and the rename (kill -9 at the worst moment).
        code = textwrap.dedent(f"""
            import os, sys
            sys.path.insert(0, {str(HERE)!r})
            import store
            os.replace = lambda *a: os._exit(3)
            store.write_json_atomic({str(target)!r}, {{"v": 2}})
        """)
        r = subprocess.run([sys.executable, "-c", code])
        self.assertEqual(r.returncode, 3)
        self.assertEqual(json.loads(target.read_text()), {"v": 1})
        self.assertTrue(list(self.pdir.glob(".pack.json.*.tmp")), "the half-done tmp file is left beside it")

    def test_failed_write_cleans_up(self):
        target = self.pdir / "x.json"
        store.write_json_atomic(target, {"v": 1})
        real = os.fsync
        os.fsync = lambda fd: (_ for _ in ()).throw(OSError("disk full"))
        try:
            with self.assertRaises(OSError):
                store.write_json_atomic(target, {"v": 2})
        finally:
            os.fsync = real
        self.assertEqual(json.loads(target.read_text()), {"v": 1})
        self.assertEqual(list(self.pdir.glob(".x.json.*.tmp")), [])

    def test_lock_serialises_cli_and_daemon_writes(self):
        """A writer holding the pack lock (the CLI's save) makes a second writer (the daemon's PUT) wait."""
        log = self.pdir / "order.txt"
        hold = textwrap.dedent(f"""
            import sys, time
            sys.path.insert(0, {str(HERE)!r})
            import store
            with store.pack_lock({str(self.pdir)!r}):
                open({str(log)!r}, "a").write("cli-start\\n")
                time.sleep(0.6)
                open({str(log)!r}, "a").write("cli-end\\n")
        """)
        p = subprocess.Popen([sys.executable, "-c", hold])
        deadline = time.time() + 5
        while not log.exists() and time.time() < deadline:
            time.sleep(0.02)
        with store.pack_lock(self.pdir):
            with open(log, "a") as fh:
                fh.write("daemon\n")
        p.wait()
        self.assertEqual(log.read_text().split(), ["cli-start", "cli-end", "daemon"])

    def test_lock_is_reentrant_in_one_thread(self):
        with store.pack_lock(self.pdir):
            with store.pack_lock(self.pdir):
                store.bump(self.pdir, "meta/pack")
        self.assertEqual(store.revs(self.pdir)["meta/pack"], 1)


class TestDocs(StoreCase):
    def test_revs_bump(self):
        self.assertEqual(store.bump(self.pdir, "decisions/Q-1"), 1)
        self.assertEqual(store.bump(self.pdir, "decisions/Q-1"), 2)
        self.assertEqual(store.revs(self.pdir), {"decisions/Q-1": 2})

    def test_put_response_versions_and_conflict(self):
        data, _ = store.validate_response(IDS, "Q-1", body())
        self.assertEqual(store.put_response(self.pdir, "Q-1", data), 1)
        self.assertEqual(store.put_response(self.pdir, "Q-1", data, if_version=1), 2)
        with self.assertRaises(store.Conflict) as cm:
            store.put_response(self.pdir, "Q-1", data, if_version=1)
        self.assertEqual((cm.exception.status, cm.exception.code), (409, "invalid_argument"))
        self.assertEqual(store.read_response(self.pdir, "Q-1")["version"], 2)
        self.assertEqual(store.revs(self.pdir)["responses/Q-1"], 2)
        ev = store.read_events(self.pdir)
        self.assertEqual([e["type"] for e in ev], ["response", "response"])
        self.assertLess(ev[0]["seq"], ev[1]["seq"])
        self.assertEqual(store.read_events(self.pdir, after=ev[0]["seq"]), ev[1:])

    def test_validation(self):
        def code(did, raw):
            with self.assertRaises(store.StoreError) as cm:
                store.validate_response(IDS, did, raw)
            return cm.exception.code
        self.assertEqual(code("Q-1", body(kind="delete_everything")), "bad_kind")
        self.assertEqual(code("Q-9", body()), "unknown_id")
        self.assertEqual(code("../etc", body()), "unknown_id")
        self.assertEqual(code("Q-1", b"x" * (store.MAX_BODY + 1)), "too_large")
        self.assertEqual(code("Q-1", body(decision_version="1")), "bad_decision_version")
        self.assertEqual(code("Q-1", body(note="x" * 9000)), "too_long")
        self.assertEqual(code("Q-1", b"not json"), "bad_json")
        self.assertEqual(code("Q-1", body(decision_id="Q-2")), "bad_decision_id")
        data, iv = store.validate_response(IDS, "Q-1", body(kind=None, regions=[{"callout_n": 3}]))
        self.assertEqual((data["decision_id"], iv), ("Q-1", None))

    def test_only_sent_at_changed(self):
        a = {"choice_key": "A", "sent_at": None}
        self.assertTrue(store.only_sent_at_changed(a, dict(a, sent_at="2026-12-07T20:00:00Z")))
        self.assertFalse(store.only_sent_at_changed(a, dict(a, choice_key="B")))
        self.assertFalse(store.only_sent_at_changed(None, a))

    def test_assets(self):
        png = b"\x89PNG\r\n\x1a\n" + b"0" * 100
        aid = store.save_asset(self.pdir, "image/png", png)
        self.assertRegex(aid, r"^[0-9a-f]{16}$")
        self.assertEqual(Path(store.asset_path(aid)).read_bytes(), png)
        self.assertIsNone(store.asset_path("../../etc/passwd"))
        with self.assertRaises(store.StoreError):
            store.save_asset(self.pdir, "text/html", b"<script>")
        with self.assertRaises(store.StoreError):
            store.save_asset(self.pdir, "image/png", b"0" * (store.MAX_UPLOAD + 1))

    def test_token_is_stable(self):
        t = store.token()
        self.assertRegex(t, r"^[0-9a-f]{64}$")
        self.assertEqual(store.token(), t)
        self.assertEqual(oct(os.stat(store.state_path("token")).st_mode & 0o777), "0o600")


class TestQueue(StoreCase):
    def setUp(self):
        super().setUp()
        self.now = 1000.0
        self.q = store.Queue(clock=lambda: self.now)

    def tearDown(self):
        self.q.close()
        super().tearDown()

    def test_answers_batch_per_project(self):
        a = self.q.add_answer("p", "Q-1")
        self.now += 5
        b = self.q.add_answer("p", "Q-2")
        self.assertEqual(a, b)
        m = self.q.get(a)
        self.assertEqual(m["payload"]["ids"], ["Q-1", "Q-2"])
        self.assertEqual(m["not_before"], self.now + store.ANSWER_DEBOUNCE)
        self.now += 100  # keeps clicking: never waits more than ANSWER_MAX_WAIT after the first
        self.q.add_answer("p", "Q-1")
        self.assertEqual(self.q.get(a)["not_before"], 1000.0 + store.ANSWER_MAX_WAIT)

    def test_send_flushes_pending_answers(self):
        a = self.q.add_answer("p", "Q-1")
        s = self.q.flush_send("p", "[decision-pack p] Q-1 B", "Q-1")
        self.assertEqual(self.q.get(a)["status"], "merged")
        m = self.q.get(s)
        self.assertEqual((m["kind"], m["not_before"], m["payload"]["ids"]), ("send", self.now, ["Q-1"]))
        self.assertEqual([x["id"] for x in self.q.pending()], [s])

    def test_double_claim_hands_out_once(self):
        mid = self.q.add("p", "send", {"text": "x"})
        self.q.set_target(mid, "S1")
        self.now += 31
        first = self.q.claim_for("S1")
        second = self.q.claim_for("S1")
        self.assertEqual([m["id"] for m in first], [mid])
        self.assertEqual(second, [])
        self.assertIsNone(self.q.lease(mid, "monitor:S1"))  # out with the mod: the monitor cannot take it too

    def test_lost_ack_is_not_resubmitted(self):
        mid = self.q.add("p", "send", {"text": "x"})
        self.q.set_target(mid, "S1")
        self.now += 31
        self.assertTrue(self.q.claim_for("S1"))
        self.now += store.LEASE_S + 1  # the ack was lost: the lease runs out and it is handed out again...
        again = self.q.claim_for("S1")
        self.assertEqual(again[0]["attempts"], 2)
        self.assertIsNone(self.q.ack(mid, "mod"))  # ...the channel only resends its ack
        self.assertIsNone(self.q.ack(mid, "mod"))  # a repeated ack is fine
        self.now += store.LEASE_S + 1
        self.assertEqual(self.q.claim_for("S1"), [])  # handed: never out again
        self.assertEqual(self.q.ack(mid, "mod", handed=False, error="x"), "already handed over")

    def test_gives_up_after_max_attempts(self):
        mid = self.q.add("p", "send", {"text": "x"})
        for _ in range(store.MAX_ATTEMPTS):
            self.assertTrue(self.q.lease(mid, "monitor:S1"))
            self.now += store.LEASE_S + 1
        self.assertIsNone(self.q.lease(mid, "monitor:S1"))
        self.assertEqual(self.q.get(mid)["error"], "lease_failed")

    def test_mark_synced(self):
        self.q.add_answer("p", "Q-1")
        self.q.add("p", "send", {"text": "x"})
        self.assertEqual(self.q.mark_synced(self.q.answer_marks("p")), 1)
        self.assertEqual([m["kind"] for m in self.q.pending()], ["send"])

    def test_mark_synced_keeps_what_changed_after_the_marks(self):
        self.q.add_answer("p", "Q-1")
        marks = self.q.answer_marks("p")
        self.now += 1
        self.q.add_answer("p", "Q-1")  # the same card answered again: same ids, later not_before
        self.assertEqual(self.q.mark_synced(marks), 0)
        self.q.add_answer("q", "Q-9")
        marks = self.q.answer_marks("p")
        self.assertEqual(self.q.mark_synced(marks), 1)
        self.assertEqual([m["project"] for m in self.q.pending()], ["q"])  # another pack's batch is untouched


if __name__ == "__main__":
    unittest.main()
