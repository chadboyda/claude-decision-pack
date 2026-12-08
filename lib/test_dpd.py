"""Tests for the local daemon (lib/dpd.py) and its client (lib/daemon_ctl.py): a daemon in a thread on an
ephemeral port, a temp home and state dir, and the sample fixture pack. The ensure tests start real daemon
processes on a free port and stop them.

python3 -m pytest -q lib/test_dpd.py   (from the plugin root)
"""
import contextlib
import http.client
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import daemon_ctl  # noqa: E402
import dp  # noqa: E402
import dpd  # noqa: E402
import store  # noqa: E402
from test_dp import isolate, restore, sample  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 64


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class DaemonCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="dp-dpd-")
        self.env = isolate(self.tmp)
        self.debounce = store.ANSWER_DEBOUNCE
        store.ANSWER_DEBOUNCE = 0.3
        pk = sample()
        pk["local"] = {"url": "x", "cwd": self.tmp, "owner_session": "S1", "served_since": "2026-12-07T00:00:00Z"}
        dp.save_pack(pk)
        self.httpd, self.app = dpd.make_server([0], store.token())
        self.app.httpd = self.httpd
        self.port = self.app.port
        self.host = f"127.0.0.1:{self.port}"
        dpd.start_threads(self.httpd, self.app)
        # the CLI side finds this daemon (notify_changed, monitor) through daemon.json
        store.write_json_atomic(store.state_path("daemon.json"), {"port": self.port, "pid": os.getpid(),
                                                                  "token": self.app.token, "version": self.app.version})

    def tearDown(self):
        dpd.shutdown(self.app)
        self.httpd.server_close()
        store.ANSWER_DEBOUNCE = self.debounce
        restore(self.env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ----- helpers -----

    def req(self, method, path, body=None, headers=None, host=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        h = {"Host": host or self.host}
        h.update(headers or {})
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
            h.setdefault("Content-Type", "application/json")
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        data = r.read()
        c.close()
        try:
            return r.status, json.loads(data or b"{}")
        except ValueError:
            return r.status, data

    def page_headers(self, **over):
        h = {"X-DP": "1", "X-DP-Token": self.app.token, "Origin": f"http://{self.host}", "Sec-Fetch-Site": "same-origin"}
        h.update(over)
        return {k: v for k, v in h.items() if v is not None}

    def answer(self, did="Q-1", key="B", **headers):
        data = {"decision_id": did, "decision_version": 1, "kind": "pick", "choice_key": key, "choice_label": key,
                "note": "", "regions": [], "asset_ids": [], "source": "page",
                "answered_at": dp.iso(dp.now_utc()).replace("Z", ".000Z"), "sent_at": None}
        return self.req("PUT", f"/api/p/sample/responses/{did}", {"data": data}, self.page_headers(**headers))

    def sse(self, path, headers=None):
        """Open an SSE stream; returns (connection, events list filled by a reader thread)."""
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"Host": self.host}
        h.update(headers or {})
        c.request("GET", path, headers=h)
        r = c.getresponse()
        self.assertEqual(r.status, 200)
        events = []

        def read():
            ev, data, eid = None, None, None
            try:
                for raw in r:
                    line = raw.decode().rstrip("\n")
                    if line.startswith("event:"):
                        ev = line[6:].strip()
                    elif line.startswith("data:"):
                        data = json.loads(line[5:].strip())
                    elif line.startswith("id:"):
                        eid = int(line[3:].strip())
                    elif line == "" and ev:
                        events.append((eid, ev, data))
                        ev, data, eid = None, None, None
            except Exception:
                pass
        threading.Thread(target=read, daemon=True).start()
        return c, events

    def wait_for(self, fn, timeout=4.0):
        end = time.time() + timeout
        while time.time() < end:
            v = fn()
            if v:
                return v
            time.sleep(0.05)
        return fn()


class TestRoutes(DaemonCase):
    def test_health(self):
        st, h = self.req("GET", "/health")
        self.assertEqual(st, 200)
        self.assertTrue(h["ok"])
        self.assertEqual((h["port"], h["packs"], h["version"]), (self.port, 1, daemon_ctl.version()))
        self.assertEqual(h["queue"], {"pending": 0, "claimed": 0})

    def test_page_and_index(self):
        st, html = self.req("GET", "/p/sample/")
        self.assertEqual(st, 200)
        html = html.decode()
        self.assertIn("window.DP_SERVER=", html)
        self.assertIn(self.app.token, html)
        self.assertIn("window.claude = runtime", html)
        self.assertNotIn("<!--DP_LOCAL-->", html)
        self.assertNotIn("DP_LOCAL_PACK=", html)
        self.assertLess(html.index("DP_SERVER"), html.index("<style>"))  # before the page's own script
        st, _ = self.req("GET", "/p/sample")
        self.assertEqual(st, 302)
        st, idx = self.req("GET", "/")
        self.assertIn(b'href="/p/sample/"', idx)
        self.assertIn(b"--bg:", idx)  # pack.html's own variables

    def test_guards(self):
        self.assertEqual(self.req("GET", "/p/sample/", host="evil.example:80")[0], 403)
        self.assertEqual(self.req("GET", "/health", host=f"attacker.test:{self.port}")[0], 403)
        self.assertEqual(self.answer(**{"X-DP-Token": None})[0], 403)
        self.assertEqual(self.answer(**{"X-DP-Token": "0" * 64})[0], 403)
        self.assertEqual(self.answer(Origin="http://evil.example")[0], 403)
        self.assertEqual(self.answer(Origin=None)[0], 403)
        self.assertEqual(self.answer(**{"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.answer(**{"X-DP": None})[0], 403)
        tok = {"Authorization": "Bearer " + self.app.token}
        self.assertEqual(self.req("POST", "/internal/changed", {}, dict(tok, Origin=f"http://{self.host}"))[0], 403)
        self.assertEqual(self.req("POST", "/internal/changed", {}, {"Authorization": "Bearer nope"})[0], 403)
        self.assertEqual(self.req("POST", "/internal/changed", {}, tok)[0], 200)
        snap = f"/api/p/sample/snapshot"
        self.assertEqual(self.req("GET", snap)[0], 403)
        self.assertEqual(self.req("GET", snap, headers={"X-DP-Token": self.app.token, "Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.req("GET", snap, headers={"X-DP-Token": self.app.token})[0], 200)
        self.assertEqual(self.req("GET", "/api/p/sample/events?t=wrong")[0], 403)
        self.assertEqual(self.req("GET", "/api/token", headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.req("GET", "/api/token", headers={"Sec-Fetch-Site": "same-origin"})[1]["token"], self.app.token)
        self.assertEqual(self.req("GET", "/p/sample/shots/" + os.path.basename(sample()["decisions"][0]["options"][0]["shots"][0]["path"]),
                                  headers={"Sec-Fetch-Site": "cross-site"})[0], 403)

    def test_shots_only_by_name_from_the_pack(self):
        shot = sample()["decisions"][0]["options"][0]["shots"][0]["path"]
        st, data = self.req("GET", "/p/sample/shots/" + os.path.basename(shot))
        self.assertEqual((st, data), (200, Path(shot).read_bytes()))
        for bad in ("/p/sample/shots/../../etc/passwd", "/p/sample/shots/%2e%2e/%2e%2e/etc/passwd",
                    "/p/sample/shots/..%2f..%2fetc%2fpasswd", "/p/sample/shots/nope.png", "/p/sample/shots/crops/nope.png",
                    "/p/sample/../../etc/passwd", "/_blob/../../etc/passwd", "/_blob/0123456789abcdef"):
            self.assertEqual(self.req("GET", bad)[0], 404, bad)

    def test_snapshot_serves_local_shots(self):
        st, snap = self.req("GET", "/api/p/sample/snapshot", headers={"X-DP-Token": self.app.token})
        self.assertEqual(st, 200)
        self.assertEqual({d["id"] for d in snap["decisions"]}, {"Q-1", "Q-2", "Q-3"})
        srcs = [s["src"] for d in snap["decisions"] for o in d["data"]["options"] for s in o["shots"]]
        self.assertTrue(srcs and all(s.startswith("shots/") for s in srcs))
        self.assertEqual(snap["meta"]["data"]["project"], "sample")
        self.assertEqual(snap["responses"], [])

    def test_upload_limits(self):
        h = self.page_headers()
        st, j = self.req("POST", "/api/p/sample/assets", PNG, dict(h, **{"Content-Type": "image/png"}))
        self.assertEqual(st, 200)
        st, data = self.req("GET", "/_blob/" + j["id"])
        self.assertEqual((st, data), (200, PNG))
        self.assertEqual(self.req("POST", "/api/p/sample/assets", b"<svg/>", dict(h, **{"Content-Type": "image/svg+xml"}))[0], 415)
        # the daemon refuses on Content-Length, before reading a byte of the body
        self.assertEqual(self.req("POST", "/api/p/sample/assets", b"x",
                                  dict(h, **{"Content-Type": "image/png", "Content-Length": str(store.MAX_UPLOAD + 1)}))[0], 413)
        self.assertEqual(self.req("POST", "/api/p/sample/assets", PNG, {"Content-Type": "image/png"})[0], 403)

    def test_bad_responses(self):
        h = self.page_headers()
        self.assertEqual(self.req("PUT", "/api/p/sample/responses/Q-9", {"data": {}}, h)[0], 404)
        self.assertEqual(self.req("PUT", "/api/p/sample/responses/Q-1", {"data": {"kind": "rm -rf"}}, h)[0], 400)
        self.assertEqual(self.req("PUT", "/api/p/sample/responses/Q-1", b"x", dict(h, **{"Content-Length": str(store.MAX_BODY + 1)}))[0], 413)
        self.assertEqual(self.req("PUT", "/api/p/nope/responses/Q-1", {"data": {}}, h)[0], 404)
        st, _ = self.answer()
        self.assertEqual(st, 200)
        st, j = self.req("PUT", "/api/p/sample/responses/Q-1", {"data": {"decision_version": 1}, "if_version": 7}, h)
        self.assertEqual((st, j["code"]), (409, "invalid_argument"))


class TestFlow(DaemonCase):
    def test_answer_event_then_queue_after_debounce(self):
        c, events = self.sse(f"/api/p/sample/events?t={self.app.token}")
        st, j = self.answer()
        self.assertEqual((st, j), (200, {"version": 1}))
        got = self.wait_for(lambda: [e for e in events if e[1] == "response"])
        self.assertEqual(got[0][2]["id"], "Q-1")
        self.assertEqual(got[0][2]["data"]["choice_key"], "B")
        self.assertEqual(got[0][2]["data"]["answered_by"], "local")
        m = self.app.queue.pending()
        self.assertEqual([(x["kind"], x["payload"]["ids"]) for x in m], [("answers", ["Q-1"])])
        self.assertGreater(m[0]["not_before"], time.time())  # waits for more clicks
        time.sleep(store.ANSWER_DEBOUNCE + 0.1)
        self.assertLessEqual(self.app.queue.pending()[0]["not_before"], time.time())
        c.close()

    def test_answer_to_an_older_card_version_is_saved_and_delivered(self):
        """The card was rewritten (version 2) while the user answered version 1: the answer is kept with its version,
        logged as a response event and queued for the session, never refused or dropped."""
        pk = dp.load_pack("sample")
        d = dp.find(pk, "Q-1")
        d["version"], d["title"] = 2, d["title"] + " (rewritten)"
        dp.save_pack(pk)
        self.app.refresh_packs(force=True)
        st, j = self.answer("Q-1", "A")
        self.assertEqual(st, 200)
        saved = store.read_response(dp.pack_dir("sample"), "Q-1")
        self.assertEqual((saved["version"], saved["data"]["decision_version"], saved["data"]["choice_key"]), (1, 1, "A"))
        self.assertIn("Q-1", [e["id"] for e in store.read_events(dp.pack_dir("sample")) if e["type"] == "response"])
        self.assertEqual([m["payload"]["ids"] for m in self.app.queue.pending()], [["Q-1"]])

    def test_answer_to_a_closed_card_is_saved_and_delivered(self):
        """A card closed or hidden while the page still showed it: the answer still lands and reaches the session."""
        pk = dp.load_pack("sample")
        dp.find(pk, "Q-2")["status"] = "moot"
        dp.save_pack(pk)
        self.app.refresh_packs(force=True)
        self.assertEqual(self.answer("Q-2", "A")[0], 200)
        self.assertEqual(store.read_response(dp.pack_dir("sample"), "Q-2")["data"]["choice_key"], "A")
        self.assertEqual([m["payload"]["ids"] for m in self.app.queue.pending()], [["Q-2"]])

    def test_identical_resend_is_queued_again(self):
        """Send again after a write whose reply was lost re-sends the same doc: it reaches the session again."""
        self.answer("Q-1", "A")
        self.app.queue.mark_synced(self.app.queue.answer_marks("sample"))
        data = store.read_response(dp.pack_dir("sample"), "Q-1")["data"]
        self.assertEqual(self.req("PUT", "/api/p/sample/responses/Q-1", {"data": data}, self.page_headers())[0], 200)
        self.assertEqual([m["payload"]["ids"] for m in self.app.queue.pending()], [["Q-1"]])

    def test_refused_answer_is_logged(self):
        """A write the daemon refuses goes to daemon.log with its reason, so a lost answer is never invisible."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            st, j = self.answer("Q-9", "A")
        self.assertEqual((st, j["code"]), (404, "unknown_id"))
        self.assertIn("refused PUT /api/p/sample/responses/Q-9: 404 unknown_id", out.getvalue())

    def test_sent_at_only_does_not_queue(self):
        self.answer()
        self.app.queue.mark_synced(self.app.queue.answer_marks("sample"))
        r = store.read_response(dp.pack_dir("sample"), "Q-1")["data"]
        r["sent_at"] = "2026-12-07T20:00:00.000Z"
        st, _ = self.req("PUT", "/api/p/sample/responses/Q-1", {"data": r}, self.page_headers())
        self.assertEqual(st, 200)
        self.assertEqual(self.app.queue.pending(), [])

    def test_send_flushes_at_once(self):
        self.answer()
        st, j = self.req("POST", "/api/p/sample/send", {"text": "[decision-pack sample] Q-1 B", "anchor": "Q-1"},
                         self.page_headers())
        self.assertEqual((st, j["delivery"]), (200, "queued"))
        p = self.app.queue.pending()
        self.assertEqual([(m["kind"], m["payload"]["ids"]) for m in p], [("send", ["Q-1"])])
        self.assertLessEqual(p[0]["not_before"], time.time())
        self.assertEqual(self.req("POST", "/api/p/sample/send", {"text": "x" * 5000}, self.page_headers())[0], 413)

    def test_heartbeat_records_cards_in_view(self):
        st, _ = self.req("POST", "/api/p/sample/heartbeat", {"in_view": ["Q-1", "nope"], "drafts": ["Q-2"]},
                         self.page_headers())
        self.assertEqual(st, 200)
        hb = store.read_json(dp.heartbeat_path("sample"))
        self.assertEqual((hb["in_view"], hb["drafts"]), (["Q-1"], ["Q-2"]))  # only this pack's card ids
        self.assertTrue(dp.being_read("sample", "Q-1", dp.parse_iso(hb["at"])))
        self.assertFalse(dp.being_read("sample", "Q-3", dp.parse_iso(hb["at"])))
        self.assertEqual(self.req("POST", "/api/p/sample/heartbeat", {"in_view": []})[0], 403)  # page token only

    def test_cli_record_pushes_decision_event(self):
        c, events = self.sse(f"/api/p/sample/events?t={self.app.token}")
        time.sleep(0.2)
        t0 = time.time()
        os.environ.pop("DP_NO_DAEMON", None)  # let save_pack poke /internal/changed
        try:
            dp.record("sample", "Q-2", "A", answered_at="2026-12-07T20:00:00Z", use_tw=False)
        finally:
            os.environ["DP_NO_DAEMON"] = "1"
        got = self.wait_for(lambda: [e for e in events if e[1] == "decision" and e[2]["id"] == "Q-2"], 2.0)
        self.assertTrue(got, "no decision event within 2 s")
        self.assertLess(time.time() - t0, 2.0)
        self.assertEqual(got[0][2]["data"]["status"], "decided")
        self.assertEqual(got[0][2]["version"], 2)
        c.close()

    def test_poll_sees_cli_write_without_notify(self):
        c, events = self.sse(f"/api/p/sample/events?t={self.app.token}")
        time.sleep(0.2)
        dp.record("sample", "Q-1", "A", answered_at="2026-12-07T20:00:00Z", use_tw=False)  # DP_NO_DAEMON: no poke
        got = self.wait_for(lambda: [e for e in events if e[1] == "decision"], 3.0)
        self.assertEqual(got[0][2]["data"]["status"], "decided")
        c.close()

    def test_last_event_id_replay(self):
        self.answer("Q-1")
        self.answer("Q-2")
        seqs = [e["seq"] for e in store.read_events(dp.pack_dir("sample"))]
        c, events = self.sse(f"/api/p/sample/events?t={self.app.token}", {"Last-Event-ID": str(seqs[0])})
        got = self.wait_for(lambda: events)
        self.assertEqual([(e[0], e[1], e[2]["id"]) for e in got], [(seqs[1], "response", "Q-2")])
        c.close()

    def test_mod_claim_hands_out_once(self):
        self.answer()
        self.req("POST", "/api/p/sample/send", {"text": "go", "anchor": "Q-1"}, self.page_headers())
        tok = {"Authorization": "Bearer " + self.app.token}
        self.req("POST", "/internal/hello", {"session": "S1", "cwd": self.tmp, "via": "mod"}, tok)
        self.app.dispatch()
        st, got = self.req("POST", "/internal/claim", {"session": "S1", "min_age": 0}, tok)
        self.assertEqual(st, 200)
        self.assertEqual(len(got), 1)
        self.assertTrue(got[0]["text"].startswith(f"[dp:sample:{got[0]['id']}] [decision-pack sample] Send to Claude: \"go\""))
        self.assertEqual(self.req("POST", "/internal/claim", {"session": "S1", "min_age": 0}, tok)[1], [])
        st, j = self.req("POST", "/internal/ack", {"id": got[0]["id"], "via": "mod"}, tok)
        self.assertTrue(j["ok"])
        self.assertTrue(self.app.queue.get(got[0]["id"])["handed_at"])
        st, j = self.req("POST", "/internal/status", {"msg_id": got[0]["id"], "status": "answered"}, tok)
        self.assertEqual(st, 200)
        self.assertEqual(self.app.queue.get(got[0]["id"])["status"], "answered")
        ev = [e for e in store.read_events(dp.pack_dir("sample")) if e["type"] == "send"]
        self.assertEqual([e["status"] for e in ev], ["delivered", "answered"])

    def test_free_text_answer_is_an_action_in_the_line(self):
        """A "Something else…" note reaches the session quoted, with the command that closes the card."""
        for did, note in (("Q-1", "use the old price"), ("Q-2", "drop this")):
            data = {"decision_id": did, "decision_version": 1, "kind": "something_else", "choice_key": None,
                    "choice_label": None, "note": note, "regions": [], "asset_ids": [], "source": "page",
                    "answered_at": dp.iso(dp.now_utc()).replace("Z", ".000Z"), "sent_at": None}
            self.assertEqual(self.req("PUT", f"/api/p/sample/responses/{did}", {"data": data}, self.page_headers())[0], 200)
        text = self.app.message_text({"project": "sample", "kind": "answers", "payload": {"ids": ["Q-1", "Q-2"]}})
        self.assertIn('Q-1 something else: "use the old price"', text)
        self.assertIn('Q-2 something else: "drop this" (reads as drop)', text)
        self.assertIn("act on Q-1 and close each: decision-pack resolve sample <id>", text)
        self.assertNotIn("act on Q-1, Q-2", text)
        self.assertEqual(dpd.answer_words({"kind": "material", "note": "the phone view"}), 'needs material: "the phone view"')

    def test_mod_stream_gets_json_once_per_session(self):
        """The hooks module's stream (Carat's pattern) gets each answer as JSON at once, with the note quoted; a
        session with two streams (the plugin monitor too) gets it on one of them only."""
        outs, stops, threads = [io.StringIO(), io.StringIO()], [threading.Event(), threading.Event()], []
        for out, stop, jsonl in zip(outs, stops, (False, True)):
            t = threading.Thread(target=daemon_ctl.monitor, kwargs={"out": out, "stop": stop, "sid": "S1",
                                                                    "cwd": self.tmp, "jsonl": jsonl}, daemon=True)
            t.start()
            threads.append(t)
            self.wait_for(lambda: len(self.app.monitors.get("S1", {}).get("qs") or []) == len(threads))
        data = {"decision_id": "Q-1", "decision_version": 1, "kind": "pick", "choice_key": "B", "choice_label": "B",
                "note": "only for new buyers", "regions": [], "asset_ids": [], "source": "page",
                "answered_at": dp.iso(dp.now_utc()).replace("Z", ".000Z"), "sent_at": None}
        self.req("PUT", "/api/p/sample/responses/Q-1", {"data": data}, self.page_headers())
        line = self.wait_for(lambda: outs[1].getvalue(), 5.0)
        m = json.loads(line.strip())
        self.assertEqual(m["project"], "sample")
        self.assertTrue(m["id"].startswith("m_"))
        self.assertIn('Q-1 pick B: "only for new buyers"', m["text"])
        self.assertTrue(self.app.queue.pending())  # printing is not delivery: the module acks once the prompt is in
        self.assertIsNone(self.app.queue.ack(m["id"], "mod"))
        self.wait_for(lambda: not self.app.queue.pending(), 3.0)
        self.assertEqual(outs[0].getvalue(), "")  # the older stream did not get it too
        for s in stops:
            s.set()

    def test_routing_owner_then_picked_then_default_never_the_folder(self):
        """A pack whose owner is gone never goes to whatever session is in its folder (often an unrelated background
        job): it waits for the page's pick or the configured default session."""
        self.answer()
        self.app.hello("S2", self.tmp, "mod")
        self.app.hello("S3", self.tmp, "mod")
        self.assertIsNone(self.app.route("sample"))  # owner S1 gone, nobody picked: stays queued
        st, j = self.req("GET", "/api/p/sample/sessions", headers=self.page_headers())
        self.assertEqual(st, 200)
        self.assertEqual({x["id"] for x in j["sessions"]}, {"S2", "S3"})
        self.assertIsNone(j["target"])
        self.assertTrue(all(x["name"] for x in j["sessions"]))
        st, j = self.req("POST", "/api/p/sample/route", {"session": "S3"}, self.page_headers())
        self.assertEqual((st, j["target"], j["chosen"]), (200, "S3", "S3"))
        self.assertEqual(dp.load_pack("sample")["local"]["route_session"], "S3")  # remembered per pack
        self.assertEqual(self.req("POST", "/api/p/sample/route", {"session": "NOPE"}, self.page_headers())[0], 400)
        self.app.hello("S1", "/elsewhere", "mod")
        self.assertEqual(self.app.route("sample"), "S3")  # the person's pick wins over the owner
        self.app.mods["S3"]["seen"] -= 1000
        self.assertEqual(self.app.route("sample"), "S1")  # pick gone: the owner
        self.app.mods["S1"]["seen"] -= 1000
        self.assertIsNone(self.app.route("sample"))  # both gone: queued again, never S2 in the folder
        self.app.hello("3c943f60-aaaa", "/elsewhere", "mod")
        self.app.hello("3c943f61-bbbb", "/elsewhere", "mod")
        for want, got in (("3c943f60", "3c943f60-aaaa"), ("3c943f6", None), ("3c94", None)):
            os.environ["DP_DEFAULT_SESSION"] = want  # a prefix of 8+ that matches one live session
            self.app._default_at = -1e9
            self.assertEqual(self.app.route("sample"), got, want)
        os.environ.pop("DP_DEFAULT_SESSION", None)
        self.app._default_at = -1e9

    def test_session_names_come_from_job_state(self):
        jobs = Path(self.tmp) / "claude" / "jobs" / "abc"
        jobs.mkdir(parents=True)
        (jobs / "state.json").write_text(json.dumps({"sessionId": "S2", "name": "plus-membership-dashboard"}))
        os.environ["CLAUDE_CONFIG_DIR"] = str(Path(self.tmp) / "claude")
        try:
            self.app.hello("S2", self.tmp, "mod")
            self.assertEqual(self.app.session_name("S2"), "plus-membership-dashboard")
            self.assertTrue(self.app.session_name("S9").endswith("(S9)"))
        finally:
            os.environ.pop("CLAUDE_CONFIG_DIR", None)

    def test_monitor_prints_then_acks(self):
        os.environ["CLAUDE_CODE_SESSION_ID"] = "S1"
        out = io.StringIO()
        stop = threading.Event()
        t = threading.Thread(target=daemon_ctl.monitor, kwargs={"out": out, "stop": stop}, daemon=True)
        t.start()
        self.wait_for(lambda: self.app.live())
        self.answer("Q-1")
        self.answer("Q-2", key="A")
        line = self.wait_for(lambda: out.getvalue(), 5.0)
        self.assertEqual(line.strip(), "[decision-pack sample] 2 new answers (Q-1 pick B, Q-2 pick A) — run: decision-pack sync sample")
        self.wait_for(lambda: not self.app.queue.pending(), 3.0)
        m = self.app.queue.all("sample")[0]
        self.assertTrue(m["handed_at"])
        self.assertEqual(m["claimed_by"], "monitor")
        stop.set()
        dpd.shutdown(self.app)  # ends the stream
        t.join(5)
        self.assertFalse(t.is_alive(), "the monitor must stop before the test env is restored")
        os.environ.pop("CLAUDE_CODE_SESSION_ID", None)

    def test_listening_and_send_delivery_follow_live_sessions(self):
        self.answer()
        st, j = self.req("GET", "/api/p/sample/listening", headers=self.page_headers())
        self.assertEqual((st, j), (200, {"listening": False}))
        self.assertEqual(self.req("POST", "/api/p/sample/send", {"text": "go"}, self.page_headers())[1]["delivery"], "queued")
        self.app.hello("S2", self.tmp, "mod")
        self.assertEqual(self.req("GET", "/api/p/sample/listening", headers=self.page_headers())[1], {"listening": False})
        self.req("POST", "/api/p/sample/route", {"session": "S2"}, self.page_headers())
        self.assertEqual(self.req("GET", "/api/p/sample/listening", headers=self.page_headers())[1], {"listening": True})
        self.assertEqual(self.req("POST", "/api/p/sample/send", {"text": "go"}, self.page_headers())[1]["delivery"], "routed")
        self.assertEqual(self.req("GET", "/api/p/sample/listening", headers={"X-DP": "1"})[0], 403)  # token needed

    def test_monitor_of_a_dead_claude_is_not_live(self):
        sleeper = subprocess.Popen(["sleep", "30"])
        os.environ["CLAUDE_CODE_SESSION_ID"] = "GHOST"
        os.environ["CLAUDE_PID"] = str(sleeper.pid)
        stop = threading.Event()
        t = threading.Thread(target=daemon_ctl.monitor, kwargs={"out": io.StringIO(), "stop": stop}, daemon=True)
        try:
            t.start()
            self.assertEqual(self.wait_for(lambda: self.app.live()), {"GHOST"})
            self.assertEqual(self.app.route("sample"), None)  # owner is S1; GHOST's cwd is the cwd of this process
            sleeper.kill()
            sleeper.wait()
            self.assertEqual(self.wait_for(lambda: not self.app.live(), 3.0), True)  # gone at once, not after a ping
            t.join(20)  # the monitor itself quits at its next line (a ping)
            self.assertFalse(t.is_alive())
        finally:
            stop.set()
            os.environ.pop("CLAUDE_PID", None)
            os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
            if sleeper.poll() is None:
                sleeper.kill()

    def test_child_session_monitor_does_not_connect(self):
        os.environ["CLAUDE_CODE_SESSION_ID"] = "CHILD"
        os.environ["CLAUDE_CODE_CHILD_SESSION"] = "1"
        try:
            self.assertEqual(daemon_ctl.monitor(out=io.StringIO()), 0)
            self.assertEqual(self.app.live(), set())
        finally:
            os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
            os.environ.pop("CLAUDE_CODE_CHILD_SESSION", None)

    def test_comment_reply_reaches_the_page(self):
        c, events = self.sse(f"/api/p/sample/events?t={self.app.token}")
        time.sleep(0.2)
        st, j = self.req("POST", "/api/p/sample/comments", {"anchor": "Q-1", "text": "why?"}, self.page_headers())
        self.assertEqual(st, 200)
        first = self.wait_for(lambda: [e for e in events if e[1] == "comment"])
        self.assertEqual((first[0][2]["text"], first[0][2]["replies"], first[0][2]["resolved"]), ("why?", [], False))
        store.reply_comment(dp.pack_dir("sample"), j["id"], "Because.", resolve=True)
        got = self.wait_for(lambda: [e for e in events if e[1] == "comment" and e[2].get("resolved")], 3.0)
        self.assertEqual(got[0][2]["replies"][0]["text"], "Because.")
        st, snap = self.req("GET", "/api/p/sample/snapshot", headers=self.page_headers())
        self.assertTrue(snap["comments"][0]["resolved"])
        c.close()

    def test_summary_lists_session_queues(self):
        self.answer()
        self.app.hello("S1", self.tmp, "mod")
        time.sleep(store.ANSWER_DEBOUNCE + 0.1)
        self.app.dispatch()
        s = self.app.summary()
        self.assertEqual(s["msgq"]["S1"]["n"], 1)
        self.assertIn("S1", s["receivers"])


class TestEnsure(unittest.TestCase):
    """Real daemon processes: a second ensure is a no-op, an older daemon is replaced, a newer one is kept."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="dp-ensure-")
        self.env = isolate(self.tmp)
        self.old_port, self.old_ver = os.environ.get("DP_PORT"), os.environ.get("DP_DAEMON_VERSION")
        os.environ["DP_PORT"] = str(free_port())
        os.environ.pop("DP_NO_DAEMON")  # these tests start real daemons (in the temp state dir)
        dp.save_pack(sample())

    def tearDown(self):
        d = daemon_ctl.read_daemon()
        if d:
            try:
                daemon_ctl.request(d, "POST", "/internal/shutdown", {}, timeout=2)
            except Exception:
                pass
            daemon_ctl.wait_exit(d.get("pid"), 5)
        for k, v in (("DP_PORT", self.old_port), ("DP_DAEMON_VERSION", self.old_ver)):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        restore(self.env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_ensure_versions(self):
        os.environ["DP_DAEMON_VERSION"] = "0.6.0"
        d1 = daemon_ctl.ensure(quiet=True)
        self.assertTrue(d1, (Path(os.environ["DP_STATE_DIR"]) / "daemon.log").read_text() if
                        (Path(os.environ["DP_STATE_DIR"]) / "daemon.log").exists() else "no log")
        self.assertEqual(daemon_ctl.health(d1)["version"], "0.6.0")
        self.assertEqual(daemon_ctl.ensure(quiet=True)["pid"], d1["pid"])  # a second call is a no-op
        os.environ["DP_DAEMON_VERSION"] = "0.7.0"  # this checkout is newer: the old daemon hands over
        d2 = daemon_ctl.ensure(quiet=True)
        self.assertNotEqual(d2["pid"], d1["pid"])
        self.assertEqual(daemon_ctl.health(d2)["version"], "0.7.0")
        self.assertFalse(daemon_ctl.pid_alive(d1["pid"]))
        os.environ["DP_DAEMON_VERSION"] = "0.6.5"  # an older checkout keeps the newer daemon
        self.assertEqual(daemon_ctl.ensure(quiet=True)["pid"], d2["pid"])
        self.assertEqual(oct(os.stat(store.state_path("daemon.json")).st_mode & 0o777), "0o600")

    def test_restart_keeps_its_port(self):
        """A killed daemon comes back on the same port (open pages keep their origin), even with an open stream."""
        os.environ.pop("DP_DAEMON_VERSION", None)
        d1 = daemon_ctl.ensure(quiet=True)
        os.environ.pop("DP_PORT")  # the restart finds its port from last time, not from the environment
        c = http.client.HTTPConnection("127.0.0.1", d1["port"], timeout=5)
        c.request("GET", f"/api/p/sample/events?t={d1['token']}", headers={"Host": f"127.0.0.1:{d1['port']}"})
        self.assertEqual(c.getresponse().status, 200)
        os.kill(d1["pid"], 15)
        d2 = daemon_ctl.ensure(quiet=True)
        c.close()
        self.assertNotEqual(d2["pid"], d1["pid"])
        self.assertEqual(d2["port"], d1["port"])
        self.assertEqual(d2["token"], d1["token"])


if __name__ == "__main__":
    unittest.main()
