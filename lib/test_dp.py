"""Unit tests for dp.py (SPEC.md section 11, tests 1-9).

python3 -m pytest -q lib/test_page.py lib/test_dp.py   (from the plugin root)
"""
import contextlib
import copy
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import daemon_ctl  # noqa: E402
import dp  # noqa: E402
import schema  # noqa: E402
import store  # noqa: E402

FIX = HERE / "fixtures"
# Optional: point DP_TW_PARSER_DIR at a Todo Watch daemon folder (holding detail.py) to run its real parser.
TW_DETAIL = Path(os.environ["DP_TW_PARSER_DIR"]) if os.environ.get("DP_TW_PARSER_DIR") else None
ENV_KEYS = ("DECISION_PACK_HOME", "XDG_CONFIG_HOME", "DP_TIMEZONE", "DP_LEDGER", "DP_MEMORY_DIR",
            "DP_TRANSCRIPTS_DIR", "DP_NOW", "DP_TW_BIN", "DP_STOP_HOOK", "CLAUDE_CONFIG_DIR", "DP_STATE_DIR",
            "DP_NO_DAEMON", "DP_DEFAULT_SESSION", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_CHILD_SESSION", "DP_SESSION_ID", "CLAUDE_PID")


def isolate(tmp):
    """Point every setting at tmp, with an empty config dir and a fixed zone. Returns the old values."""
    old = {k: os.environ.get(k) for k in ENV_KEYS + ("HOME",)}
    os.environ["DECISION_PACK_HOME"] = str(tmp)
    os.environ["XDG_CONFIG_HOME"] = str(Path(tmp) / "config")
    os.environ["DP_TIMEZONE"] = "America/New_York"
    os.environ["DP_LEDGER"] = str(Path(tmp) / "ledger.md.txt")
    os.environ["DP_MEMORY_DIR"] = str(Path(tmp) / "memory")
    os.environ["DP_TRANSCRIPTS_DIR"] = str(Path(tmp) / "transcripts")
    os.environ["DP_TW_BIN"] = "/bin/false"
    os.environ.pop("DP_NOW", None)
    os.environ.pop("DP_STOP_HOOK", None)
    os.environ["HOME"] = str(Path(tmp) / "home")  # keeps the real ~/.decision-pack and ~/.claude.json out
    os.environ.pop("CLAUDE_CONFIG_DIR", None)
    os.environ["DP_STATE_DIR"] = str(Path(tmp) / "state")  # never the real daemon's queue or daemon.json
    os.environ["DP_NO_DAEMON"] = "1"  # unit tests start no background daemon
    os.environ.pop("DP_DEFAULT_SESSION", None)
    for k in ("CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_CHILD_SESSION", "DP_SESSION_ID", "CLAUDE_PID"):
        os.environ.pop(k, None)  # the tests may run inside a Claude session, a child one included
    return old


def restore(old):
    for k, v in old.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


def sample():
    raw = (FIX / "legacy-pack.json").read_text().replace("{FIX}", str(FIX))
    return json.loads(raw)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="dp-test-")
        self.env = isolate(self.tmp)
        self.pack = sample()
        dp.save_pack(self.pack)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        restore(self.env)

    def lint_errors(self, pack):
        return dp.lint(pack)[0]


class TestSchemaAndLint(Base):
    """Test 1: the sample passes; each lint rule has one failing fixture."""

    def test_sample_passes(self):
        self.assertEqual(schema.validate(self.pack), [])
        errs, warns = dp.lint(self.pack)
        self.assertEqual(errs, [], errs)

    def mutate(self, fn, expect):
        p = copy.deepcopy(self.pack)
        fn(p)
        errs = self.lint_errors(p)
        self.assertTrue(any(expect in e for e in errs), f"expected {expect!r} in {errs}")

    def d(self, p, i=0):
        return p["decisions"][i]

    def test_open_card_needs_context(self):
        def drop(p):
            for d in p["decisions"]:
                if d.get("status") == "open":
                    d.pop("context", None); d.pop("context_md", None)
                    if d.get("no_visual_reason"):
                        d["no_visual_reason"] = d["no_visual_reason"][:40]
        self.mutate(drop, "no context")

    def test_trim_cuts_blank_canvas_and_moves_callouts(self):
        from PIL import Image, ImageDraw
        p = os.path.join(self.tmp, "diagram.png")
        im = Image.new("RGB", (400, 900), "white")
        dr = ImageDraw.Draw(im)
        dr.rectangle((20, 20, 380, 120), outline="black", width=3)
        dr.rectangle((20, 600, 380, 700), fill="red")  # content below a 480 px blank band
        im.save(p)
        self.assertGreater(dp.blank_share(p), .4)
        old, new, xmap, ymap = dp.trim(p)
        self.assertEqual(old, [400, 900])
        self.assertLess(new[1], 500)
        shot = {"px": old, "callouts": [{"n": 1, "box": [20, 600, 360, 100], "note": "x"}]}
        dp.trim_shot(shot, xmap, ymap, new)
        x, y, w, h = shot["callouts"][0]["box"]
        with Image.open(p) as out:
            self.assertEqual(out.getpixel((x + w // 2, y + h // 2)), (255, 0, 0))
        self.assertEqual(shot["px"], new)

    def test_title_too_long(self):
        self.mutate(lambda p: self.d(p).update(title="x" * 58 + " ok?"), "max 60")

    def test_title_not_question(self):
        self.mutate(lambda p: self.d(p).update(title="Start with a set date"), "ending in '?'")

    def test_title_has_id(self):
        self.mutate(lambda p: self.d(p).update(title="Merge #123 first?"), "PR, ticket or file ID")

    def test_title_has_ticket(self):
        self.mutate(lambda p: self.d(p).update(title="Ship ABC-123 today?"), "PR, ticket or file ID")

    def test_two_recommended(self):
        self.mutate(lambda p: self.d(p)["options"][1].update(recommended=True), "exactly one option")

    def test_no_recommended(self):
        self.mutate(lambda p: self.d(p)["options"][0].update(recommended=False), "exactly one option")

    def test_one_option(self):
        self.mutate(lambda p: self.d(p).update(options=self.d(p)["options"][:1]), "2 or 3 options")

    def test_four_options(self):
        def f(p):
            o = self.d(p, 1)["options"]
            o.append(dict(o[2], key="C", button="Later"))
        self.mutate(f, "2 or 3 options")

    def test_button_long(self):
        self.mutate(lambda p: self.d(p)["options"][0].update(button="Set a date for every single card"), "max 24")

    def test_no_history_check(self):
        self.mutate(lambda p: self.d(p).pop("history_check"), "history_check")

    def test_exact_log_hit(self):
        dp.log_path().write_text(json.dumps({"id": "OLD-1", "project": "other", "question": "Turn on the 4 switches?",
                                             "choice_key": "A", "choice_label": "Turn on", "answered_at_local": "Mon Nov 9 2:00 PM EST"}) + "\n")
        self.mutate(lambda p: None, "already answered")

    def test_no_shot_no_reason(self):
        def f(p):
            d = self.d(p, 2)
            d["shots"] = []
            d["no_visual_reason"] = None
        self.mutate(f, "no picture")

    def test_reason_on_ui(self):
        self.mutate(lambda p: self.d(p).update(no_visual_reason="none needed"), "needs a picture")

    def test_ui_without_390(self):
        def f(p):
            for o in self.d(p)["options"]:
                o["shots"] = [s for s in o["shots"] if s["width"] == 1440]
        self.mutate(f, "no 390")

    def test_gated_without_pair(self):
        self.mutate(lambda p: self.d(p).update(gate="pricing", default_key=None, default_at=None, default_at_local=None),
                    "before/after pair")

    def test_unviewed(self):
        self.mutate(lambda p: self.d(p)["options"][0]["shots"][0].update(viewed=False), "not viewed")

    def test_missing_file(self):
        self.mutate(lambda p: self.d(p)["options"][0]["shots"][0].update(path="/nope/x.png"), "missing file")

    def test_big_png(self):
        big = Path(self.tmp) / "big.png"
        big.write_bytes(b"\x89PNG" + os.urandom(700 * 1024))
        self.mutate(lambda p: self.d(p)["options"][0]["shots"][0].update(path=str(big)), "over 600 KB")

    def test_localhost(self):
        self.mutate(lambda p: self.d(p).update(details_md="http://localhost:3000/x"), "localhost")

    def test_banned_note_word(self):
        self.mutate(lambda p: self.d(p)["options"][0]["shots"][0]["callouts"][0].update(note="Fixed in PR 12"), "internal word")

    def test_note_too_long(self):
        self.mutate(lambda p: self.d(p)["options"][0]["shots"][0]["callouts"][0].update(note="word " * 20), "over 90")

    def test_default_on_one_way(self):
        self.mutate(lambda p: self.d(p, 2).update(default_key="A", default_at_local="Wed Nov 18 6:00 PM EST"), "not allowed")

    def test_default_without_time(self):
        self.mutate(lambda p: self.d(p).update(default_at_local=None), "no default_at_local")

    def test_update_text(self):
        self.mutate(lambda p: self.d(p).update(bluf="Update: I recommend A now."), "update/was-now")

    def test_two_asks_warns(self):
        p = copy.deepcopy(self.pack)
        self.d(p).update(title="Merge it and turn on the switch?")
        errs, warns = dp.lint(p)
        self.assertTrue(any("two asks" in w for w in warns))
        self.assertFalse(any("two asks" in e for e in errs))


class TestChatMapping(Base):
    """Test 2."""

    def test_ok_picks_two_way_only(self):
        r = dp.map_chat(self.pack, "ok")
        self.assertEqual({a["id"]: a["choice_key"] for a in r["answers"]}, {"Q-1": "A", "Q-2": "A"})
        self.assertEqual(r["skipped_one_way"], ["Q-3"])

    def test_numbered(self):
        r = dp.map_chat(self.pack, "1. yes 2. B 3. no")
        self.assertEqual({a["id"]: a["choice_key"] for a in r["answers"]}, {"Q-1": "A", "Q-2": "B", "Q-3": "B"})
        self.assertEqual(r["unclear"], [])

    def test_maybe_is_unclear_for_one_card(self):
        r = dp.map_chat(self.pack, "2. maybe")
        self.assertEqual(r["answers"], [])
        self.assertEqual([u["id"] for u in r["unclear"]], ["Q-2"])

    def test_yes_does_not_spread(self):
        r = dp.map_chat(self.pack, "1. yes 2. maybe")
        self.assertEqual([a["id"] for a in r["answers"]], ["Q-1"])
        self.assertEqual([u["id"] for u in r["unclear"]], ["Q-2"])

    def test_no_with_three_options_is_unclear(self):
        r = dp.map_chat(self.pack, "2. no")
        self.assertEqual([u["id"] for u in r["unclear"]], ["Q-2"])

    def test_ids_work(self):
        r = dp.map_chat(self.pack, "Q-2: C")
        self.assertEqual([(a["id"], a["choice_key"]) for a in r["answers"]], [("Q-2", "C")])


class TestRecord(Base):
    def test_conflict_newest_wins(self):
        """Test 3: page A then chat B logs B with changed_from A."""
        dp.record("sample", "Q-1", "A", source="page", words="", answered_at="2026-11-16T20:00:00Z", use_tw=False)
        res = dp.record("sample", "Q-1", "B", source="chat", words="2. B", answered_at="2026-11-16T21:00:00Z", use_tw=False)
        self.assertEqual(res["row"]["changed_from"], "A")
        rows = dp.read_log()
        self.assertEqual([r["choice_key"] for r in rows], ["A", "B"])
        d = dp.find(dp.load_pack("sample"), "Q-1")
        self.assertEqual(d["outcome"]["choice_key"], "B")
        self.assertEqual(d["status"], "decided")
        self.assertTrue(d["mirrors"]["log"])
        self.assertFalse(d["mirrors"]["page"])
        self.assertTrue(Path(res["page_update"]).exists())

    def test_agent_source_rejected(self):
        """Test 4."""
        r = subprocess.run([sys.executable, str(HERE / "dp.py"), "record", "sample", "Q-1", "--choice", "A",
                            "--source", "agent", "--no-tw"], capture_output=True, text=True, env=dict(os.environ))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("refused", r.stderr)
        self.assertEqual(dp.read_log(), [])

    def test_standing_rule_goes_to_ledger(self):
        dp.record("sample", "Q-2", "A", source="chat", words="only Pro", standing="Tiers: Pro only",
                  answered_at="2026-11-16T21:00:00Z", use_tw=False)
        text = Path(os.environ["DP_LEDGER"]).read_text()
        self.assertIn('- Tiers: Pro only — "only Pro" (Nov. 16, 2026)', text)

    def test_material_and_stale(self):
        dp.record("sample", "Q-2", None, kind="material", source="page", use_tw=False)
        self.assertEqual(dp.find(dp.load_pack("sample"), "Q-2")["status"], "needs_material")
        pack = dp.load_pack("sample")
        dp.find(pack, "Q-1")["version"] = 2
        dp.save_pack(pack)
        res = dp.record("sample", "Q-1", "A", source="page", decision_version=1, use_tw=False)
        self.assertTrue(res["stale"])
        self.assertEqual(dp.find(dp.load_pack("sample"), "Q-1")["status"], "open")

    def test_tw_close_called(self):
        log = Path(self.tmp) / "tw.log"
        fake = Path(self.tmp) / "tw"
        fake.write_text(f"#!/bin/sh\necho \"$@\" >> {log}\n")
        fake.chmod(0o755)
        os.environ["DP_TW_BIN"] = str(fake)
        pack = dp.load_pack("sample")
        dp.find(pack, "Q-1")["todo_watch"] = {"task": "#9", "ledger": "L77"}
        dp.save_pack(pack)
        dp.record("sample", "Q-1", "A", source="page", words="go with A")
        self.assertIn("task done L77 --reason already_done --evidence go with A", log.read_text())
        self.assertTrue(dp.find(dp.load_pack("sample"), "Q-1")["mirrors"]["todo_watch"])


class TestFreeTextAnswers(Base):
    """A "Something else…" note or "Show me more first" is an action item, and the session can close the card."""

    def test_drop_note_reads_as_dropped(self):
        for note in ("drop this", "Drop this.", "skip", "not needed", "please drop it", "don\u2019t need this",
                     "never mind", "skip for now"):
            self.assertTrue(dp.reads_as_drop(note), note)
        for note in ("", "drop the old tracking code", "remove it", "keep it but later", "skip the email, do the rest"):
            self.assertFalse(dp.reads_as_drop(note), note)

    def test_something_else_drop_closes_card(self):
        res = dp.record("sample", "Q-1", None, kind="something_else", words="drop this",
                        answered_at="2026-11-16T20:00:00Z", use_tw=False)
        self.assertEqual(res["status"], "dropped")
        self.assertIn('"drop this"', res["read_as"])
        self.assertNotIn("action", res)
        d = dp.find(dp.load_pack("sample"), "Q-1")
        self.assertEqual(d["status"], "dropped")
        self.assertEqual(d["outcome"]["read_from"], "drop this")
        self.assertFalse(dp.is_open(d))
        self.assertEqual(dp.schema.validate(dp.load_pack("sample")), [])

    def test_something_else_note_is_action_item(self):
        res = dp.record("sample", "Q-1", None, kind="something_else", words="only for new buyers",
                        answered_at="2026-11-16T20:00:00Z", use_tw=False)
        self.assertEqual(res["status"], "open")
        self.assertIn('Q-1 something else "only for new buyers"', res["action"])
        self.assertIn("decision-pack resolve sample Q-1", res["action"])
        res = dp.record("sample", "Q-2", None, kind="material", words="show the phone view",
                        answered_at="2026-11-16T20:00:00Z", use_tw=False)
        self.assertEqual(res["status"], "needs_material")
        self.assertIn('"show the phone view"', res["action"])

    def test_resolve_closes_with_outcome(self):
        dp.record("sample", "Q-1", None, kind="something_else", words="only for new buyers",
                  answered_at="2026-11-16T20:00:00Z", use_tw=False)
        res = dp.resolve("sample", "Q-1", "decided", "Done: new buyers only", use_tw=False)
        d = dp.find(dp.load_pack("sample"), "Q-1")
        self.assertEqual((res["status"], d["status"]), ("decided", "decided"))
        self.assertEqual(d["outcome"]["result"], "Done: new buyers only")
        self.assertEqual(d["outcome"]["read_from"], "only for new buyers")
        self.assertTrue(d["mirrors"]["log"])
        self.assertFalse(dp.is_unclosed(d, True))  # log and Todo Watch done; only an artifact export needs a page write
        dp.resolve("sample", "Q-2", "dropped", "Not needed after all", use_tw=False)
        d2 = dp.find(dp.load_pack("sample"), "Q-2")
        self.assertEqual((d2["status"], d2["outcome"]["label"]), ("dropped", "Dropped"))
        with self.assertRaises(SystemExit):
            dp.resolve("sample", "Q-1", "open", "x", use_tw=False)
        with self.assertRaises(SystemExit):
            dp.resolve("sample", "Q-1", "decided", "x", choice_key="Z", use_tw=False)

    def test_new_note_reopens_dropped_card(self):
        dp.record("sample", "Q-1", None, kind="something_else", words="skip", answered_at="2026-11-16T20:00:00Z",
                  use_tw=False)
        res = dp.record("sample", "Q-1", None, kind="something_else", words="actually do it for Plus only",
                        answered_at="2026-11-16T21:00:00Z", use_tw=False)
        self.assertEqual(res["status"], "open")
        self.assertIn("action", res)
        d = dp.find(dp.load_pack("sample"), "Q-1")
        self.assertNotIn("outcome", d)
        self.assertFalse(d["mirrors"]["todo_watch"])
        self.assertFalse(dp.outcome_but_open(d))

    def test_pending_note_is_never_defaulted(self):
        pack = dp.load_pack("sample")
        d = dp.find(pack, "Q-1")
        d.update(default_key=dp.recommended(d)["key"], default_at="2026-11-16T19:00:00Z",
                 default_at_local="Mon Nov 16 2:00 PM EST", door="two_way", gate="none")
        dp.save_pack(pack)
        resp = [{"decision_id": "Q-1", "kind": "something_else", "note": "only for new buyers", "choice_key": None,
                 "answered_at": "2026-11-16T20:00:00Z"}]
        out = dp.apply_new("sample", resp, use_tw=False)
        self.assertEqual(out["defaults"], [])
        d = dp.find(dp.load_pack("sample"), "Q-1")
        self.assertEqual(d["status"], "open")
        self.assertTrue(d["awaiting_session"])
        dp.resolve("sample", "Q-1", "decided", "Done", use_tw=False)
        self.assertNotIn("awaiting_session", dp.find(dp.load_pack("sample"), "Q-1"))

    def test_drop_closes_todo_watch_with_the_users_words(self):
        log = Path(self.tmp) / "tw.log"
        fake = Path(self.tmp) / "tw"
        fake.write_text(f"#!/bin/sh\necho \"$@\" >> {log}\n")
        fake.chmod(0o755)
        os.environ["DP_TW_BIN"] = str(fake)
        pack = dp.load_pack("sample")
        dp.find(pack, "Q-1")["todo_watch"] = {"ledger": "L9"}
        dp.save_pack(pack)
        dp.record("sample", "Q-1", None, kind="something_else", words="drop this", answered_at="2026-11-16T20:00:00Z")
        self.assertIn("task done L9 --reason already_done --evidence drop this", log.read_text())

    def test_lint_refuses_a_card_on_a_settled_todo_watch_row(self):
        """Todo Watch L1874 (Dec 9 2026): a row already claimed done with a receipt came back as a card. A card whose
        Todo Watch row is closed, or claimed done with evidence, fails lint; an open row passes."""
        fake = Path(self.tmp) / "tw"
        fake.write_text("#!/bin/sh\ncase \"$3\" in\n"
                        "L1) echo 'L1 [done] Ask Chad to verify the domain'; echo '  closed as: already_done';"
                        " echo '  evidence: Stripe shows the domain verified';;\n"
                        "L2) echo 'L2 [needs a person to confirm] Verify it'; echo '  closed as: shipped';"
                        " echo '  evidence: PR 13040 merged and live';;\n"
                        "L3) echo 'L3 [open] Pick the hero';;\n"
                        "*) exit 1;;\nesac\n")
        fake.chmod(0o755)
        os.environ["DP_TW_BIN"] = str(fake)
        self.assertIn("closed (done)", dp.tw_settled("L1"))
        self.assertIn("Stripe shows", dp.tw_settled("L1"))
        self.assertIn("claimed done, evidence: PR 13040", dp.tw_settled("L2"))
        self.assertIsNone(dp.tw_settled("L3"))
        self.assertIsNone(dp.tw_settled("L404"))
        for ref, bad in (("L1", True), ("L2", True), ("L3", False)):
            pack = dp.load_pack("sample")
            dp.find(pack, "Q-1")["todo_watch"] = {"ledger": ref}
            errs, _ = dp.lint_pack_face(pack)
            self.assertEqual(any(f"Todo Watch {ref} is already" in e for e in errs), bad, (ref, errs))

    def test_dropped_card_with_open_todo_watch_is_unclosed(self):
        dp.resolve("sample", "Q-1", "dropped", "Not needed", use_tw=False)
        pack = dp.load_pack("sample")
        d = dp.find(pack, "Q-1")
        d["mirrors"]["todo_watch"] = False
        self.assertTrue(dp.is_unclosed(d, True))

    def test_resolve_note_ignores_pick_labels(self):
        dp.record("sample", "Q-1", "A", source="page", words="Option A label", answered_at="2026-11-16T20:00:00Z",
                  use_tw=False)
        dp.resolve("sample", "Q-1", "dropped", "Not needed", use_tw=False)
        self.assertNotIn("read_from", dp.find(dp.load_pack("sample"), "Q-1")["outcome"])

    def test_sync_apply_and_preview_name_actions(self):
        resp = [{"decision_id": "Q-1", "kind": "something_else", "note": "drop this", "choice_key": None,
                 "answered_at": "2026-11-16T20:00:00Z"},
                {"decision_id": "Q-2", "kind": "something_else", "note": "use the old price",
                 "choice_key": None, "answered_at": "2026-11-16T20:01:00Z"}]
        prev = [dp.preview_response("sample", r) for r in resp]
        self.assertIn("dropped", prev[0]["read_as"])
        self.assertIn('"use the old price"', prev[1]["action"])
        out = dp.apply_new("sample", dp.sync_plan(dp.load_pack("sample"), resp), use_tw=False)
        by = {r["id"]: r for r in out["recorded"]}
        self.assertEqual(by["Q-1"]["status"], "dropped")
        self.assertIn('"drop this"', by["Q-1"]["read_as"])
        self.assertEqual(by["Q-2"]["status"], "open")
        self.assertEqual(out["actions"], [by["Q-2"]["action"]])

    def test_outcome_cli_status_closes_and_warns_when_open(self):
        run = lambda *a: subprocess.run([sys.executable, str(HERE / "dp.py"), *a], capture_output=True, text=True,
                                        env=dict(os.environ))
        r = run("outcome", "sample", "Q-1", "Dropped per note")
        self.assertIn("still open", r.stderr)
        self.assertTrue(dp.outcome_but_open(dp.find(dp.load_pack("sample"), "Q-1")))
        r = run("status")
        self.assertIn("Q-1 has an outcome but is still open", r.stdout)
        r = run("outcome", "sample", "Q-1", "Dropped per note", "--status", "dropped", "--no-tw")
        self.assertEqual(r.returncode, 0, r.stderr)
        d = dp.find(dp.load_pack("sample"), "Q-1")
        self.assertEqual((d["status"], d["outcome"]["result"]), ("dropped", "Dropped per note"))
        r = run("resolve", "sample", "Q-2", "--status", "decided", "--outcome", "Done: kept as is", "--no-tw")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["status"], "decided")


class TestTime(Base):
    def test_local(self):
        """Test 5: times show in the configured zone with that zone's own abbreviation."""
        self.assertEqual(dp.fmt_local("2026-11-18T23:00:00Z"), "Wed Nov 18 6:00 PM EST")
        self.assertEqual(dp.fmt_local("2026-07-01T14:05:00Z"), "Wed Jul 1 10:05 AM EDT")
        os.environ["DP_TIMEZONE"] = "Europe/Berlin"
        self.assertEqual(dp.fmt_local("2026-11-18T23:00:00Z"), "Thu Nov 19 12:00 AM CET")
        self.assertEqual(dp.date_local("2026-11-18T23:00:00Z"), "Nov 19, 2026")

    def test_meta_carries_zone(self):
        self.assertEqual(dp.public_meta(self.pack)["timezone"], "America/New_York")

    def test_default_zone_is_system_local(self):
        os.environ.pop("DP_TIMEZONE")
        os.environ["TZ"] = "Asia/Tokyo"
        try:
            self.assertEqual(dp.fmt_local("2026-11-18T23:00:00Z"), "Thu Nov 19 8:00 AM JST")
        finally:
            os.environ.pop("TZ")

    def test_bad_zone_exits(self):
        os.environ["DP_TIMEZONE"] = "Mars/Olympus"
        with self.assertRaises(SystemExit):
            dp.local_zone()


class TestConfig(unittest.TestCase):
    """Settings resolve env first, then the config file, then built-in defaults."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="dp-cfg-"))
        self.old = {k: os.environ.pop(k, None) for k in ENV_KEYS + ("TZ",)}
        os.environ["XDG_CONFIG_HOME"] = str(self.tmp / "xdg")
        self.home = self.tmp / "home"
        self.old_home = os.environ.get("HOME")
        os.environ["HOME"] = str(self.home)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        restore(self.old)
        os.environ["HOME"] = self.old_home

    def write_config(self, data):
        p = self.tmp / "xdg" / "decision-pack" / "config.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data))
        return p

    def test_defaults(self):
        self.assertEqual(dp.config_path(), self.tmp / "xdg" / "decision-pack" / "config.json")
        self.assertEqual(dp.root(), self.home / ".decision-pack")
        self.assertIsNone(dp.ledger_path())
        self.assertIsNone(dp.memory_dir())
        self.assertIsNone(dp.transcripts_dir())
        self.assertIsNone(dp.tw_bin())

    def test_xdg_unset_uses_home_config(self):
        os.environ.pop("XDG_CONFIG_HOME")
        self.assertEqual(dp.config_path(), self.home / ".config" / "decision-pack" / "config.json")

    def test_config_file(self):
        self.write_config({"home": "~/packs", "timezone": "Europe/Berlin", "ledger_path": "~/notes/ledger.md",
                           "memory_dir": str(self.tmp / "mem"), "transcripts_dir": str(self.tmp / "tr"),
                           "todo_watch_bin": "/opt/tw"})
        self.assertEqual(dp.root(), self.home / "packs")
        self.assertEqual(dp.ledger_path(), self.home / "notes" / "ledger.md")
        self.assertEqual(dp.memory_dir(), self.tmp / "mem")
        self.assertEqual(dp.transcripts_dir(), self.tmp / "tr")
        self.assertEqual(dp.tw_bin(), "/opt/tw")
        self.assertEqual(dp.zone_name(), "Europe/Berlin")

    def test_env_beats_config(self):
        self.write_config({"home": str(self.tmp / "from-config"), "timezone": "Europe/Berlin"})
        os.environ["DECISION_PACK_HOME"] = str(self.tmp / "from-env")
        os.environ["DP_TIMEZONE"] = "Asia/Tokyo"
        self.assertEqual(dp.root(), self.tmp / "from-env")
        self.assertEqual(dp.zone_name(), "Asia/Tokyo")

    def test_bad_config_exits(self):
        p = self.tmp / "xdg" / "decision-pack" / "config.json"
        p.parent.mkdir(parents=True)
        p.write_text("{not json")
        with self.assertRaises(SystemExit):
            dp.root()

    def test_optional_integrations_noop(self):
        """No ledger, memory, transcripts or Todo Watch configured: check and record still work."""
        os.environ["DECISION_PACK_HOME"] = str(self.tmp / "packs")
        os.environ["DP_TIMEZONE"] = "America/New_York"
        res = dp.check("reminder default date")
        self.assertEqual(res["searched"], [str(self.tmp / "packs" / "decisions.jsonl")]
                         + [f"{h}/*/pack.json (closed cards)" for h in dp.pack_homes()])
        self.assertEqual(res["hits"], [])
        pack = sample()
        dp.find(pack, "Q-1")["todo_watch"] = {"task": "#9", "ledger": "L77"}
        dp.save_pack(pack)
        dp.record("sample", "Q-1", "A", source="page", words="go", standing="A rule")
        d = dp.find(dp.load_pack("sample"), "Q-1")
        self.assertTrue(d["mirrors"]["todo_watch"])
        self.assertEqual(d["status"], "decided")

    def test_legacy_ct_keys_migrate(self):
        os.environ["DECISION_PACK_HOME"] = str(self.tmp / "packs")
        pack = sample()
        d = dp.find(pack, "Q-1")
        d["default_at_ct"] = d.pop("default_at_local")
        d["history_check"]["quote_date_ct"] = d["history_check"].pop("quote_date_local")
        dp.save_pack(pack)
        dp.log_path().write_text(json.dumps({"id": "Q-9", "answered_at_ct": "Mon Nov 9 2:00 PM EST"}) + "\n")
        d2 = dp.find(dp.load_pack("sample"), "Q-1")
        self.assertEqual(d2["default_at_local"], "Wed Nov 18 6:00 PM EST")
        self.assertNotIn("default_at_ct", d2)
        self.assertIn("quote_date_local", d2["history_check"])
        self.assertEqual(dp.read_log()[0]["answered_at_local"], "Mon Nov 9 2:00 PM EST")


class TestDue(Base):
    def test_defaults(self):
        """Test 6: a two-way default past due applies; one-way or freeze never does."""
        pack = dp.load_pack("sample")
        d3 = dp.find(pack, "Q-3")
        d3.update(default_key="A", default_at="2026-11-18T23:00:00Z", default_at_local="Wed Nov 18 6:00 PM EST")
        d2 = dp.find(pack, "Q-2")
        d2.update(gate="freeze", default_key="A", default_at="2026-11-18T23:00:00Z", default_at_local="Wed Nov 18 6:00 PM EST")
        dp.save_pack(pack)
        os.environ["DP_NOW"] = "2026-11-19T00:00:00Z"
        res = dp.due(dp.load_pack("sample"), use_tw=False, responses=[])  # page read, no answers
        self.assertEqual(res["applied"], ["Q-1"])
        after = dp.load_pack("sample")
        self.assertEqual(dp.find(after, "Q-1")["status"], "defaulted")
        self.assertEqual(dp.find(after, "Q-1")["outcome"]["by"], "default")
        self.assertEqual(dp.find(after, "Q-2")["status"], "open")
        self.assertEqual(dp.find(after, "Q-3")["status"], "open")
        self.assertEqual(dp.read_log()[-1]["source"], "default")

    def test_not_due_yet(self):
        os.environ["DP_NOW"] = "2026-11-18T22:00:00Z"
        self.assertEqual(dp.due(dp.load_pack("sample"), use_tw=False, responses=[])["applied"], [])


class TestSeed(Base):
    def test_split(self):
        """Test 7: 120 writes split into 3 batches, each <= 50 writes and under 1 MiB."""
        writes = [{"op": "set", "collection": "decisions", "doc_id": f"X-{i}", "data": {"pad": "y" * 6000}} for i in range(120)]
        batches = dp.split_batches(writes)
        self.assertEqual(len(batches), 3)
        for b in batches:
            self.assertLessEqual(len(b), 50)
            self.assertLess(len(json.dumps({"writes": b}).encode()), 1024 * 1024)

    def test_split_by_bytes(self):
        writes = [{"op": "set", "collection": "d", "doc_id": f"X-{i}", "data": {"pad": "y" * 200_000}} for i in range(12)]
        for b in dp.split_batches(writes):
            self.assertLess(len(json.dumps({"writes": b}).encode()), 1024 * 1024)

    def test_seed_files(self):
        files = dp.seed(self.pack, versions={"meta/pack": 2, "decisions/Q-1": 4})
        self.assertEqual(len(files), 1)
        writes = json.loads(Path(files[0]).read_text())["writes"]
        by = {w["doc_id"]: w for w in writes}
        self.assertEqual(by["Q-1"]["op"], "update")
        self.assertEqual(by["Q-1"]["if_version"], 4)
        self.assertEqual(by["Q-2"]["op"], "set")
        doc = json.loads(Path(by["Q-1"]["file_path"]).read_text())
        self.assertEqual(doc["options"][0]["shots"][0]["src"], "shots/ui-a-1440.png")
        self.assertNotIn(str(FIX), json.dumps(doc))


class TestTodoWatch(Base):
    def test_description(self):
        """Test 8: the real Todo Watch parser reads the options and the pick."""
        text = dp.tw_description(self.pack, dp.find(self.pack, "Q-2"))
        self.assertIn("A) Pro only (recommended)", text)
        if not (TW_DETAIL and (TW_DETAIL / "detail.py").exists()):
            self.skipTest("DP_TW_PARSER_DIR not set")
        sys.path.insert(0, str(TW_DETAIL))
        try:
            import detail as DT
        except Exception as e:  # pragma: no cover
            self.skipTest(f"Todo Watch parser not importable: {e}")
        out = DT.decision_field({"lane": "need", "kind": "task", "subject": "Q-2", "description": text})
        self.assertEqual(len(out["opts"]), 3)
        self.assertEqual(out["rec_i"], 0)
        self.assertEqual(out["q"], "New tiers on Starter and Pro?")


class TestCheck(unittest.TestCase):
    def test_memory_and_ledger(self):
        """Test 9: finds a rule in the memory folder and the ledger, with the user's words and a date."""
        tmp = Path(tempfile.mkdtemp(prefix="dp-test-"))
        old = isolate(tmp)
        try:
            mem = tmp / "memory"
            mem.mkdir()
            (mem / "beta-users-see-new-ui.md").write_text(
                "---\nmodified: 2026-11-02T15:00:00Z\n---\nNever exclude beta users from experiments: \"beta users see "
                "the treatment too\".\n")
            (mem / "unrelated.md").write_text("Prefer short titles.\n")
            Path(os.environ["DP_LEDGER"]).write_text('- Beta users stay in experiments — "never exclude beta users" (Nov. 4, 2026)\n')
            res = dp.check("exclude beta users from experiments", transcripts=False)
        finally:
            restore(old)
            shutil.rmtree(tmp, ignore_errors=True)
        mem_hits = [h for h in res["hits"] if h["source"] == "memory"]
        self.assertEqual(len(mem_hits), 1, res["hits"])
        self.assertIn("beta users see the treatment", mem_hits[0]["words"])
        self.assertEqual(mem_hits[0]["date_local"], "Nov 2, 2026")
        led = [h for h in res["hits"] if h["source"] == "ledger"]
        self.assertEqual(led[0]["words"], "never exclude beta users")
        self.assertEqual(led[0]["date_local"], "Nov 4, 2026")

    def test_transcripts_user_turns_only(self):
        tmp = Path(tempfile.mkdtemp(prefix="dp-test-"))
        old = isolate(tmp)
        try:
            os.environ["DP_TRANSCRIPTS_DIR"] = str(tmp)
            now = dp.iso(dp.now_utc())
            rows = [
                {"type": "user", "message": {"role": "user", "content": "never put a default date on page fix cards"}, "timestamp": now, "sessionId": "s1"},
                {"type": "assistant", "message": {"role": "assistant", "content": "default date page fix cards"}, "timestamp": now},
                {"type": "user", "isMeta": True, "message": {"role": "user", "content": "default date page fix cards meta"}, "timestamp": now},
            ]
            (tmp / "s1.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
            res = dp.check("page fix default date")
            t = [h for h in res["hits"] if h["source"] == "transcript"]
            self.assertEqual(len(t), 1)
            self.assertIn("never put a default date", t[0]["words"])
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            shutil.rmtree(tmp, ignore_errors=True)


class TestPriorAnswers(Base):
    """An answer that lives only in a pack.json is found by check, logged, and blocks a second ask."""

    def old_pack(self, status="decided"):
        """A closed card whose title has none of the topic words: only its body and outcome do."""
        old = copy.deepcopy(self.pack)
        old["project"], old["title"] = "old-calls", "Old calls"
        d = old["decisions"][0]
        d.update(id="Q-9", title="Reload the site's old AI debug traces?", status=status,
                 bluf="I recommend B: skip it.",
                 context_md="WHY THIS IS HERE\nLangfuse lost its traces. Backfill or no backfill.",
                 outcome={"choice_key": "B", "label": "Skip", "by": "user", "decided_at": "2026-12-07T17:27:20Z",
                          "decided_at_local": "Mon Dec 7 12:27 PM EST", "result": None})
        old["decisions"] = [d]
        dp.save_pack(old)
        return old

    def new_card(self, title="Backfill the old Langfuse traces?", topic=None):
        d = copy.deepcopy(self.pack["decisions"][1])
        d.update(id="Q-7", title=title)
        if topic:
            d["history_check"]["topic"] = topic
        f = Path(self.tmp) / "q7.json"
        f.write_text(json.dumps(d))
        return f

    def test_check_finds_card_only_in_pack(self):
        self.old_pack()
        self.assertFalse(Path(dp.log_path()).exists())
        res = dp.check("langfuse backfill", transcripts=False)
        packs = [h for h in res["hits"] if h["source"] == "pack"]
        self.assertEqual([(h["project"], h["id"]) for h in packs], [("old-calls", "Q-9")])
        self.assertEqual(packs[0]["words"], "Skip")
        out = io.StringIO()
        with redirect_stdout(out):
            dp.main(["check", "langfuse backfill", "--no-transcripts"])
        self.assertIn("old-calls Q-9 (decided)", out.getvalue())
        self.assertNotIn("No earlier answer found", out.getvalue())

    def test_check_skips_open_cards_and_dedupes_log(self):
        self.old_pack(status="open")
        self.assertEqual([h for h in dp.check("langfuse backfill", transcripts=False)["hits"]], [])
        self.old_pack()
        dp.backfill_log()
        hits = dp.check("langfuse backfill", transcripts=False)["hits"]
        self.assertEqual([h["source"] for h in hits], ["pack"])  # the log row of the same card is not repeated

    def test_resolve_appends_log_row(self):
        dp.resolve("sample", "Q-1", "decided", "Set date it is", choice_key="A", use_tw=False)
        rows = [r for r in dp.read_log() if r["id"] == "Q-1"]
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["source"], rows[0]["kind"], rows[0]["choice_key"], rows[0]["outcome"]),
                         ("session", "decided", "A", "Set date it is"))
        self.assertTrue(dp.find(dp.load_pack("sample"), "Q-1")["mirrors"]["log"])
        # a session row is not the user's answer: answered_rows and migrate leave it out
        self.assertEqual(dp.answered_rows("sample", dp.find(dp.load_pack("sample"), "Q-1"))[0], [])

    def test_record_row_carries_bluf(self):
        dp.record("sample", "Q-1", "A", source="page", words="go", use_tw=False)
        self.assertEqual(dp.read_log()[-1]["bluf"], dp.find(self.pack, "Q-1")["bluf"])

    def test_backfill_is_idempotent(self):
        self.old_pack()
        self.assertEqual(len(dp.backfill_log(dry_run=True)), 1)
        self.assertFalse(Path(dp.log_path()).exists())
        self.assertEqual(len(dp.backfill_log()), 1)
        self.assertEqual(dp.backfill_log(), [])
        row = dp.read_log()[0]
        self.assertEqual((row["project"], row["id"], row["source"], row["choice_label"]), ("old-calls", "Q-9", "backfill", "Skip"))

    def test_add_refuses_prior_answer_and_shows_it(self):
        self.old_pack()
        f = self.new_card(topic="langfuse backfill")
        err = io.StringIO()
        with self.assertRaises(SystemExit) as cm, contextlib.redirect_stderr(err):
            dp.main(["add", "sample", str(f)])
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("old-calls Q-9", err.getvalue())
        self.assertIn("Skip", err.getvalue())
        self.assertIsNone(next((d for d in dp.load_pack("sample")["decisions"] if d["id"] == "Q-7"), None))

    def test_add_matches_title_against_old_question(self):
        self.old_pack()
        f = self.new_card(title="Reload the old AI debug traces now?")
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            dp.main(["add", "sample", str(f)])

    def test_override_history_adds_and_lint_respects_it(self):
        self.old_pack()
        f = self.new_card(topic="langfuse backfill")
        with redirect_stdout(io.StringIO()):
            dp.main(["add", "sample", str(f), "--override-history"])
        d = dp.find(dp.load_pack("sample"), "Q-7")
        self.assertTrue(d["history_check"]["override_at"])
        self.assertFalse([e for e in self.lint_errors(dp.load_pack("sample")) if "already answered on this topic" in e])

    def test_lint_refuses_open_card_with_prior_answer(self):
        self.old_pack()
        pack = dp.load_pack("sample")
        dp.find(pack, "Q-2")["history_check"]["topic"] = "langfuse backfill"
        errs = [e for e in self.lint_errors(pack) if "already answered on this topic" in e]
        self.assertEqual(len(errs), 1)
        self.assertTrue(errs[0].startswith("Q-2:") and "old-calls Q-9" in errs[0], errs)
        self.assertFalse([e for e in dp.lint(pack, override_history=True)[0] if "already answered" in e])
        dp.save_pack(pack)
        out = io.StringIO()
        with self.assertRaises(SystemExit) as cm, redirect_stdout(out):
            dp.main(["lint", "sample"])
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("old-calls Q-9", out.getvalue())

    def test_unrelated_cards_pass(self):
        self.old_pack()
        self.assertEqual(dp.history_errors(dp.load_pack("sample")), [])


class TestSyncPlan(Base):
    def test_new_responses_once(self):
        """The core of runtime test 16, offline: a response maps once; a second sync does nothing."""
        resp = Path(self.tmp) / "responses.json"
        resp.write_text(json.dumps([{"id": "Q-1", "version": 3, "data": {
            "decision_id": "Q-1", "decision_version": 1, "kind": "pick", "choice_key": "B", "choice_label": "No date",
            "note": "no date for now", "regions": [{"shot_role": "option-A", "width": 1440, "callout_n": 3,
                                                    "box_px": [80, 480, 1280, 200], "anchor": "Q-1:option-A-1440#c3"}],
            "asset_ids": [], "source": "page", "answered_at": "2026-11-16T21:12:04Z"}}]))
        out = io.StringIO()
        with redirect_stdout(out):
            dp.main(["sync-plan", "sample", "--responses", str(resp), "--apply", "--no-tw"])
        got = json.loads(out.getvalue())
        self.assertEqual([r["id"] for r in got["recorded"]], ["Q-1"])
        row = dp.read_log()[-1]
        self.assertEqual(row["regions"][0]["callout_n"], 3)
        self.assertEqual(row["words"], "no date for now")
        out2 = io.StringIO()
        with redirect_stdout(out2):
            dp.main(["sync-plan", "sample", "--responses", str(resp), "--apply", "--no-tw"])
        self.assertEqual(json.loads(out2.getvalue())["recorded"], [])
        self.assertEqual(len(dp.read_log()), 1)


class TestReviewFixes(Base):
    """Regression tests: due vs sync, seed meta pin, page answers to the ledger, hooks, quote box."""

    def resp_file(self, did, key, at, kind="pick"):
        f = Path(self.tmp) / f"resp-{did}-{key}.json"
        f.write_text(json.dumps([{"id": did, "data": {"decision_id": did, "decision_version": 1, "kind": kind,
                                                     "choice_key": key, "choice_label": key, "note": "", "regions": [],
                                                     "asset_ids": [], "source": "page", "answered_at": at}}]))
        return f

    def test_page_answer_before_default_wins(self):
        """The user picks B at 3:00 PM EST, the default (A) was due 6:00 PM EST, due runs at 7:30 PM EST."""
        resp = self.resp_file("Q-1", "B", "2026-11-18T20:00:00Z")
        os.environ["DP_NOW"] = "2026-11-19T00:30:00Z"
        # due on its own (no page read) never applies a default
        r = dp.due(dp.load_pack("sample"), use_tw=False)
        self.assertEqual(r["applied"], [])
        self.assertEqual(r["past_due"], ["Q-1"])
        self.assertIn("Not applied", r["lines"][0])
        self.assertEqual(dp.find(dp.load_pack("sample"), "Q-1")["status"], "open")
        # due with the page read records the answer first; no default
        r = dp.due(dp.load_pack("sample"), use_tw=False, responses=dp.normalize_responses(str(resp)))
        self.assertEqual(r["synced"], ["Q-1"])
        self.assertEqual(r["applied"], [])
        d = dp.find(dp.load_pack("sample"), "Q-1")
        self.assertEqual((d["status"], d["outcome"]["choice_key"], d["outcome"]["by"]), ("decided", "B", "user"))

    def test_default_then_sync_his_earlier_answer_wins(self):
        """Even if a default was applied first (old flow), the earlier page answer is still new and wins."""
        os.environ["DP_NOW"] = "2026-11-19T00:30:00Z"
        dp.due(dp.load_pack("sample"), use_tw=False, responses=[])
        d = dp.find(dp.load_pack("sample"), "Q-1")
        self.assertEqual((d["status"], d["outcome"]["by"]), ("defaulted", "default"))
        self.assertIsNone(d.get("synced_answer_at"))
        resp = self.resp_file("Q-1", "B", "2026-11-18T20:00:00Z")
        new = dp.sync_plan(dp.load_pack("sample"), dp.normalize_responses(str(resp)))
        self.assertEqual([r["choice_key"] for r in new], ["B"])
        out = io.StringIO()
        with redirect_stdout(out):
            dp.main(["sync-plan", "sample", "--responses", str(resp), "--apply", "--no-tw"])
        d = dp.find(dp.load_pack("sample"), "Q-1")
        self.assertEqual((d["status"], d["outcome"]["choice_key"], d["outcome"]["by"]), ("decided", "B", "user"))
        self.assertEqual(dp.read_log()[-1]["changed_from"], "A")
        self.assertEqual(dp.sync_plan(dp.load_pack("sample"), dp.normalize_responses(str(resp))), [])

    def test_cli_due_without_responses_does_not_apply(self):
        os.environ["DP_NOW"] = "2026-11-19T00:30:00Z"
        out = io.StringIO()
        with redirect_stdout(out):
            dp.main(["due", "sample", "--no-tw"])
        self.assertIn("Run sync first", out.getvalue())
        self.assertEqual(dp.read_log(), [])

    def test_seed_versions_need_meta_pin(self):
        pack = dp.load_pack("sample")
        with self.assertRaises(dp.SeedError):
            dp.seed(pack, {"decisions/Q-1": 3})
        files = dp.seed(pack, {"decisions/Q-1": 3}, no_meta=True)
        writes = [w for f in files for w in json.loads(Path(f).read_text())["writes"]]
        self.assertNotIn("meta", {w["collection"] for w in writes})
        files = dp.seed(pack, {"meta/pack": 2, "decisions/Q-1": 3})
        writes = {f"{w['collection']}/{w['doc_id']}": w for f in files for w in json.loads(Path(f).read_text())["writes"]}
        self.assertEqual((writes["meta/pack"]["op"], writes["meta/pack"]["if_version"]), ("update", 2))
        self.assertEqual(writes["decisions/Q-1"]["if_version"], 3)
        # no versions at all: a first seed, every doc is a set
        files = dp.seed(pack)
        self.assertTrue(all(w["op"] == "set" for f in files for w in json.loads(Path(f).read_text())["writes"]))

    def test_page_answer_on_standing_card_goes_to_ledger(self):
        pack = dp.load_pack("sample")
        dp.find(pack, "Q-1")["standing_rule"] = "Reminders from customer answers"
        dp.save_pack(pack)
        resp = self.resp_file("Q-1", "A", "2026-11-16T21:00:00Z")
        with redirect_stdout(io.StringIO()):
            dp.main(["sync-plan", "sample", "--responses", str(resp), "--apply", "--no-tw"])
        lines = [ln for ln in Path(os.environ["DP_LEDGER"]).read_text().splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1)
        self.assertIn("- Reminders from customer answers: ", lines[0])
        self.assertIn("(Nov. 16, 2026)", lines[0])
        self.assertTrue(dp.read_log()[-1]["standing"])
        # a note-only answer on a standing card does not write a ledger line
        resp2 = self.resp_file("Q-1", None, "2026-11-16T22:00:00Z", kind="something_else")
        with redirect_stdout(io.StringIO()):
            dp.main(["sync-plan", "sample", "--responses", str(resp2), "--apply", "--no-tw"])
        self.assertEqual(len([ln for ln in Path(os.environ["DP_LEDGER"]).read_text().splitlines() if ln.strip()]), 1)

    def test_quote_needs_choice_key_and_new_fact(self):
        p = copy.deepcopy(self.pack)
        d = dp.find(p, "Q-2")
        d["history_check"].pop("quote_choice_key")
        self.assertTrue(any("quote_choice_key" in e for e in self.lint_errors(p)))
        d["history_check"]["quote_choice_key"] = "B"
        self.assertTrue(any("new_fact" in e for e in self.lint_errors(p)))
        d["history_check"]["new_fact"] = "In tests about half the fixes were wrong."
        self.assertEqual(self.lint_errors(p), [])
        self.assertEqual(dp.public_decision(d)["history_check"]["quote_choice_key"], "B")

    def test_stop_hook(self):
        self.assertTrue(dp.asks_in_chat("Built it.\n\nWant me to deploy it now?"))
        self.assertTrue(dp.asks_in_chat("Done. Should I merge the PR"))
        self.assertFalse(dp.asks_in_chat("Done. 2 decisions for you: https://claude.ai/artifact/abc ?"))
        self.assertFalse(dp.asks_in_chat("Deployed and verified in prod."))
        res = dp.hook_stop({"last_assistant_message": "Which one do you prefer, A or B?"})
        self.assertNotIn("unchanged", res["reason"])  # never tells the model to end the turn over other Stop notes
        self.assertIn("act on any other Stop note", res["reason"])
        self.assertEqual(res["decision"], "block")
        self.assertIsNone(dp.hook_stop({"last_assistant_message": "Which one?", "stop_hook_active": True}))
        tp = Path(self.tmp) / "t.jsonl"
        tp.write_text(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Ok to ship?"}]}}) + "\n")
        self.assertEqual(dp.hook_stop({"transcript_path": str(tp)})["decision"], "block")
        r = subprocess.run([sys.executable, str(HERE / "dp.py"), "hook", "stop"], input=json.dumps({"last_assistant_message": "All done."}),
                           capture_output=True, text=True, env=dict(os.environ))
        self.assertEqual((r.returncode, r.stdout), (0, ""))

    def test_stop_hook_off_switch(self):
        ask = {"last_assistant_message": "Which one do you prefer, A or B?"}
        os.environ["DP_STOP_HOOK"] = "off"
        try:
            self.assertIsNone(dp.hook_stop(ask))
        finally:
            os.environ.pop("DP_STOP_HOOK")
        cfg = dp.config_path()
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(json.dumps({"stop_hook": "off"}))
        try:
            self.assertIsNone(dp.hook_stop(ask))
        finally:
            cfg.unlink()
        self.assertEqual(dp.hook_stop(ask)["decision"], "block")

    def test_session_start_hook(self):
        os.environ["DP_NOW"] = "2026-11-19T00:30:00Z"
        out = dp.hook_session_start({"session_id": "s1", "cwd": self.tmp})
        self.assertIn("not on the local server yet", out)  # an unmigrated pack is named, with its migrate step
        self.assertIn("decision-pack migrate sample", out)
        dp.publish_local(dp.load_pack("sample"), cwd=self.tmp, ensure=False)
        out = dp.hook_session_start({"session_id": "s1", "cwd": self.tmp})
        self.assertIn("http://127.0.0.1:47851/p/sample/", out)
        self.assertIn("decision-pack sync sample", out)
        self.assertIn("past due: Q-1", out)
        self.assertNotIn("CronCreate", out)
        self.assertNotIn("account", out)
        self.assertEqual(dp.read_log(), [])  # never applies anything

    def test_sync_plan_steps_are_local(self):
        out = io.StringIO()
        with redirect_stdout(out):
            dp.main(["sync-plan", "sample"])
        self.assertIn("0. decision-pack migrate sample", out.getvalue())
        self.assertIn("1. decision-pack sync sample", out.getvalue())
        self.assertIn("never run due on its own", out.getvalue())
        self.assertNotIn("Artifact", out.getvalue())


class TestLocal(Base):
    """The local server path: publish, the store, sync, poll, mirrors, lint, hooks and Todo Watch links."""

    def run_dp(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            dp.main(list(args))
        return out.getvalue()

    def publish(self, project="sample"):
        return self.run_dp("publish", project, "--force", "--cwd", self.tmp, "--session", "sess-1").strip()

    def answer(self, did, key="B", at="2026-12-07T20:00:00.000Z", project="sample", **kw):
        data = {"decision_id": did, "decision_version": 1, "kind": "pick", "choice_key": key, "choice_label": key,
                "note": "", "regions": [], "asset_ids": [], "source": "page", "answered_at": at, "sent_at": None}
        data.update(kw)
        return store.put_response(dp.pack_dir(project), did, data)

    def test_publish_writes_local_block(self):
        url = self.publish()
        self.assertEqual(url, "http://127.0.0.1:47851/p/sample/")
        pk = dp.load_pack("sample")
        self.assertEqual(pk["local"]["url"], url)
        self.assertEqual(pk["local"]["cwd"], self.tmp)
        self.assertEqual(pk["local"]["owner_session"], "sess-1")
        self.assertIn("served_since", pk["local"])
        self.assertEqual(dp.read_json(dp.registry_path())["sample"]["local_url"], url)
        since = pk["local"]["served_since"]
        self.publish()  # idempotent: a re-publish keeps the first served time
        self.assertEqual(dp.load_pack("sample")["local"]["served_since"], since)

    def test_publish_renames_artifact_url(self):
        pk = dp.load_pack("sample")
        pk["artifact_url"] = "https://claude.ai/artifact/Old"
        dp.save_pack(pk)
        self.publish()
        pk = dp.load_pack("sample")
        self.assertNotIn("artifact_url", pk)
        self.assertEqual(pk["legacy_artifact_url"], "https://claude.ai/artifact/Old")

    def test_poll_json_reads_local_store(self):
        self.publish()
        out = json.loads(self.run_dp("poll", "--json"))
        self.assertEqual(out["watch"], [])  # an old artifact poll cron reads `watch`: empty makes it delete itself
        self.assertEqual(out["local"], [{"project": "sample", "url": "http://127.0.0.1:47851/p/sample/", "unsynced": 0}])
        self.answer("Q-1")
        self.assertEqual(json.loads(self.run_dp("poll", "--json"))["local"][0]["unsynced"], 1)
        self.assertIn("sample: 1 new answer (Q-1)", self.run_dp("poll", "--local"))
        self.assertEqual(json.loads(self.run_dp("poll", "--new", "sample")),
                         [{"decision_id": "Q-1", "answered_at": "2026-12-07T20:00:00.000Z"}])

    def test_poll_new_with_json_still_works(self):
        pk = dp.load_pack("sample")
        pk["decisions"][0]["synced_answer_at"] = "2026-12-04T22:00:00Z"
        dp.save_pack(pk)
        docs = json.dumps([{"decision_id": "Q-1", "answered_at": "2026-12-04T22:00:00Z"},
                           {"decision_id": "Q-1", "answered_at": "2026-12-04T22:05:00Z"},
                           {"decision_id": "Q-2", "answered_at": "2026-12-04T21:00:00Z"}])
        new = json.loads(self.run_dp("poll", "--new", "sample", docs))
        self.assertEqual([(r["decision_id"], r["answered_at"]) for r in new],
                         [("Q-2", "2026-12-04T21:00:00Z"), ("Q-1", "2026-12-04T22:05:00Z")])

    def test_cron_prompt_has_no_db_query(self):
        prompt = self.run_dp("poll", "--cron-prompt")
        self.assertNotIn("db_query", prompt)
        self.assertIn("poll --local", prompt)
        self.assertIn("CronDelete this job", prompt)
        self.assertIn("no text at all", prompt)
        self.assertIn("nothing to mark", self.run_dp("poll", "--unreadable", "sample"))

    def test_sync_apply_updates_synced_answer_at(self):
        self.publish()
        self.answer("Q-1", note="later is fine")
        plan = json.loads(self.run_dp("sync", "sample"))
        self.assertEqual([r["decision_id"] for r in plan], ["Q-1"])
        q = store.Queue()
        q.add_answer("sample", "Q-1")
        res = json.loads(self.run_dp("sync", "sample", "--apply", "--no-tw"))
        self.assertEqual([(r["id"], r["choice"], r["status"]) for r in res["recorded"]], [("Q-1", "B", "decided")])
        self.assertEqual(res["queue_cleared"], 1)  # the batch has nothing left to say
        d = dp.find(dp.load_pack("sample"), "Q-1")
        self.assertEqual(d["synced_answer_at"], "2026-12-07T20:00:00.000Z")
        self.assertEqual(d["status"], "decided")
        self.assertEqual(dp.read_log()[-1]["words"], "later is fine")
        self.assertEqual(json.loads(self.run_dp("sync", "sample")), [])  # a second sync finds nothing new

    def test_log_rebuilt_response_is_not_recorded_again(self):
        self.publish()
        self.answer("Q-1", source="log", log_source="chat")
        res = json.loads(self.run_dp("sync", "sample", "--apply", "--no-tw"))
        self.assertEqual(res["recorded"], [])
        self.assertEqual([r for r in dp.read_log() if r["id"] == "Q-1" and r.get("source") != "default"], [])

    def test_record_sets_page_mirror_on_local_packs(self):
        r = dp.record("sample", "Q-1", "A", answered_at="2026-12-07T20:00:00Z", use_tw=False)
        self.assertFalse(dp.find(dp.load_pack("sample"), "Q-1")["mirrors"]["page"])  # not local: the page needs a write
        self.publish()
        dp.record("sample", "Q-2", "A", answered_at="2026-12-07T20:00:00Z", use_tw=False)
        self.assertTrue(dp.find(dp.load_pack("sample"), "Q-2")["mirrors"]["page"])
        self.run_dp("outcome", "sample", "Q-2", "shipped")
        self.assertTrue(dp.find(dp.load_pack("sample"), "Q-2")["mirrors"]["page"])
        self.assertTrue(r["page_update"].endswith("decisions-Q-1-update.json"))  # still written, for exports

    def test_local_packs_need_no_page_mirror(self):
        d = {"status": "decided", "mirrors": {"log": True, "todo_watch": True, "page": False}}
        self.assertTrue(dp.is_unclosed(d))
        self.assertFalse(dp.is_unclosed(d, local=True))

    def test_mirrored_page_is_a_no_op(self):
        self.publish()
        out = self.run_dp("mirrored", "sample", "Q-1", "page")
        self.assertIn("nothing to do on the local server", out)
        self.assertTrue(dp.find(dp.load_pack("sample"), "Q-1")["mirrors"]["page"])

    def test_lint_allows_local_url_only(self):
        self.publish()
        self.assertFalse([e for e in self.lint_errors(dp.load_pack("sample")) if "localhost" in e])
        pk = dp.load_pack("sample")
        pk["decisions"][0]["bluf"] = "see http://127.0.0.1:47851/p/sample/"
        self.assertTrue([e for e in self.lint_errors(pk) if "localhost URL in card text" in e])
        pk = dp.load_pack("sample")
        pk["local"]["url"] = "http://localhost:3000/x"
        self.assertTrue([e for e in self.lint_errors(pk) if "not the decision-pack server" in e])

    def test_pack_link_re_matches_local_urls(self):
        self.assertTrue(dp.PACK_LINK_RE.search("2 decisions: http://127.0.0.1:47851/p/sample/"))
        self.assertTrue(dp.PACK_LINK_RE.search("see http://localhost:47852/p/x/#d-Q-1"))
        self.assertFalse(dp.asks_in_chat("Two cards for you: http://127.0.0.1:47851/p/sample/ ?"))
        self.assertTrue(dp.asks_in_chat("Should I deploy http://127.0.0.1:3000/ now?"))

    def test_tw_link_uses_local_url(self):
        self.publish()
        out = self.run_dp("tw-link", "sample")
        self.assertIn("'http://127.0.0.1:47851/p/sample/#d-Q-1'", out)
        st = Path(os.environ["DP_STATE_DIR"])
        st.mkdir(parents=True, exist_ok=True)
        (st / "daemon.json").write_text(json.dumps({"port": 47853, "token": "x"}))
        self.assertIn("http://127.0.0.1:47853/p/sample/#d-Q-1", self.run_dp("tw-link", "sample"))

    def test_due_reads_local_store(self):
        self.publish()
        os.environ["DP_NOW"] = "2026-11-19T00:30:00Z"  # Q-1's default is past due
        self.answer("Q-1", key="B", at="2026-11-18T20:00:00Z")  # ...but they answered B before it
        out = self.run_dp("due", "sample", "--no-tw")
        d = dp.find(dp.load_pack("sample"), "Q-1")
        self.assertEqual((d["status"], d["outcome"]["choice_key"]), ("decided", "B"))
        self.assertNotIn("went with", out)

    def test_register_without_url_is_local(self):
        out = self.run_dp("register", "sample", "--session", "s9")
        self.assertIn("http://127.0.0.1:47851/p/sample/", out)
        pk = dp.load_pack("sample")
        self.assertEqual(pk["local"]["owner_session"], "s9")
        self.run_dp("register", "sample", "--artifact", "https://claude.ai/artifact/Share", "--wake", "armed")
        self.assertEqual(dp.load_pack("sample")["shared_url"], "https://claude.ai/artifact/Share")

    def test_session_start_never_adopts_and_counts_waiting(self):
        self.publish()  # owner sess-1, which no daemon hears (no daemon at all here)
        self.answer("Q-1")
        out = dp.hook_session_start({"session_id": "sess-2", "cwd": self.tmp})
        self.assertIn("1 answer waiting in sample", out)
        self.assertNotIn("now owns", out)  # never taken over by whoever starts in the folder
        self.assertEqual(dp.load_pack("sample")["local"]["owner_session"], "sess-1")
        self.assertIn("CronDelete", out)  # once per session
        self.assertNotIn("CronDelete", dp.hook_session_start({"session_id": "sess-2", "cwd": self.tmp}))
        self.assertIn("CronDelete", dp.hook_session_start({"session_id": "sess-3", "cwd": self.tmp}))  # a new session hears it

    def test_child_session_never_owns_or_adopts(self):
        os.environ["CLAUDE_CODE_SESSION_ID"] = "child-1"
        os.environ["CLAUDE_CODE_CHILD_SESSION"] = "1"
        self.assertIsNone(daemon_ctl.session_id())
        self.run_dp("publish", "sample", "--force", "--cwd", self.tmp)
        self.assertIsNone(dp.load_pack("sample")["local"]["owner_session"])
        out = dp.hook_session_start({"session_id": "child-1", "cwd": self.tmp})
        self.assertNotIn("now owns", out)
        self.assertIsNone(dp.load_pack("sample")["local"]["owner_session"])
        self.publish()  # the main session (explicit --session) publishes; a child re-publish keeps that owner
        self.run_dp("publish", "sample", "--force", "--cwd", self.tmp)
        self.assertEqual(dp.load_pack("sample")["local"]["owner_session"], "sess-1")
        os.environ["DP_SESSION_ID"] = "named"
        self.assertEqual(daemon_ctl.session_id(), "named")

    def test_log_rebuilt_response_is_never_new(self):
        self.publish()
        pk = dp.load_pack("sample")
        pk["decisions"][0]["synced_answer_at"] = "2026-12-07T18:00:00Z"
        dp.save_pack(pk)
        self.answer("Q-1", at="2026-12-07T20:06:17Z", source="log", log_source="chat")
        self.assertEqual(json.loads(self.run_dp("poll", "--new", "sample")), [])
        self.assertEqual(self.run_dp("poll", "--local"), "")
        self.answer("Q-1", at="2026-12-07T20:30:00Z")  # a real page answer after it still counts
        self.assertEqual([r["decision_id"] for r in json.loads(self.run_dp("poll", "--new", "sample"))], ["Q-1"])

    def test_sync_keeps_a_batch_that_grew_during_the_sync(self):
        self.publish()
        q = store.Queue()
        self.answer("Q-1")
        q.add_answer("sample", "Q-1")
        real = dp.apply_new

        def slow_apply(project, new, use_tw=True):  # an answer lands while sync records the others
            self.answer("Q-2", key="A", at="2026-12-07T20:01:00.000Z")
            q.add_answer("sample", "Q-2")
            return real(project, new, use_tw=use_tw)
        dp.apply_new = slow_apply
        try:
            res = json.loads(self.run_dp("sync", "sample", "--apply", "--no-tw"))
        finally:
            dp.apply_new = real
        self.assertEqual([r["id"] for r in res["recorded"]], ["Q-1"])
        self.assertEqual(res["queue_cleared"], 0)  # the batch now holds Q-2: it stays to wake the session
        self.assertEqual([m["payload"]["ids"] for m in q.pending()], [["Q-1", "Q-2"]])
        res = json.loads(self.run_dp("sync", "sample", "--apply", "--no-tw"))
        self.assertEqual(([r["id"] for r in res["recorded"]], res["queue_cleared"]), (["Q-2"], 1))
        self.assertEqual(q.pending(), [])
        q.close()

    def test_comment_reply_and_resolve(self):
        self.publish()
        pdir = dp.pack_dir("sample")
        c = store.add_comment(pdir, "Q-1", "why this one?")
        self.assertEqual([t["id"] for t in json.loads(self.run_dp("comment", "sample"))], [c["id"]])
        t = json.loads(self.run_dp("comment", "sample", c["id"], "--reply", "Because it is cheaper."))
        self.assertEqual([(r["by"], r["text"]) for r in t["replies"]], [("claude", "Because it is cheaper.")])
        ev = [e for e in store.read_events(pdir) if e["type"] == "comment"][-1]
        self.assertEqual(ev["thread"]["replies"][0]["text"], "Because it is cheaper.")  # the page updates at once
        self.run_dp("comment", "sample", c["id"], "--resolve")
        self.assertEqual(json.loads(self.run_dp("comment", "sample")), [])
        self.assertTrue(json.loads(self.run_dp("comment", "sample", "--all"))[0]["resolved"])
        with self.assertRaises(SystemExit):
            self.run_dp("comment", "sample", "c_nope", "--reply", "x")

    def test_writes_follow_a_pack_in_another_home(self):
        second = Path(os.environ["HOME"]) / ".decision-pack"
        os.environ["DECISION_PACK_HOME"] = str(second)
        pk = sample()
        pk["project"] = "other"
        dp.save_pack(pk)
        os.environ["DECISION_PACK_HOME"] = self.tmp
        self.publish("other")
        self.assertFalse((Path(self.tmp) / "other").exists())
        self.assertIn("other", dp.read_json(second / "registry.json"))
        dp.record("other", "Q-1", "A", answered_at="2026-12-04T22:00:00Z", use_tw=False)
        self.assertTrue((second / "decisions.jsonl").exists())
        self.assertEqual(dp.last_choice("other", "Q-1"), "A")  # read_log reads every home

    def test_broken_files_are_named_not_fatal(self):
        self.publish()
        (Path(self.tmp) / "broken").mkdir()
        (Path(self.tmp) / "broken" / "pack.json").write_text("{bad")
        out = json.loads(self.run_dp("poll", "--json"))
        self.assertEqual([r["project"] for r in out["local"]], ["sample"])
        self.assertIn("broken", out["errors"][0])
        self.assertIn("skipped files that are not readable packs", dp.hook_session_start({"session_id": "s", "cwd": self.tmp}))

    def test_configured_home_is_searched(self):
        cfg = dp.config_path()
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(json.dumps({"home": "$HOME/cfg-home"}))
        self.assertEqual(dp.pack_homes()[1], Path(os.environ["HOME"]) / "cfg-home")


class TestImages(Base):
    def test_mark_crop_shrink(self):
        src = Path(self.tmp) / "in.png"
        shutil.copy(FIX / "ui-a-1440.png", src)
        cj = Path(self.tmp) / "c.json"
        cj.write_text(json.dumps([{"n": 3, "box": [80, 120, 600, 300], "note": "The card"}]))
        out = Path(self.tmp) / "out.png"
        dp.main(["mark", str(src), str(cj), str(out)])
        self.assertTrue(out.exists())
        meta = json.loads((Path(self.tmp) / "out.callouts.json").read_text())
        self.assertEqual(meta["px"], [1440, 900])
        dp.main(["crop", str(out), str(cj)])
        self.assertTrue((Path(self.tmp) / "crops" / "out-c3.png").exists())
        size, px, path = dp.shrink(str(out))
        self.assertLess(size, dp.MAX_SHOT)
        self.assertEqual(path, str(out))  # flat UI stays a 256-color PNG

    def gradient(self, path, w=720, h=1200):
        """A dark two-axis gradient, the hero art a 256-color palette bands."""
        from PIL import Image, ImageChops
        g = Image.linear_gradient("L")
        x, y = g.rotate(90).resize((w, h)), g.resize((w, h))
        Image.merge("RGB", (x, y, ImageChops.multiply(x, y))).save(path)
        return path

    def test_shrink_photo_to_jpeg(self):
        src = self.gradient(Path(self.tmp) / "hero.png")
        size, px, path = dp.shrink(str(src), max_kb=100)
        self.assertTrue(path.endswith("hero.jpg"))
        self.assertFalse(src.exists())
        self.assertLessEqual(size, 100 * 1024)
        from PIL import Image
        with Image.open(path) as im:
            self.assertEqual(im.format, "JPEG")
            self.assertTrue(im.info.get("progressive"))
            self.assertEqual(list(im.size), px)

    def test_shrink_scales_to_fit_and_updates_pack(self):
        src = self.gradient(Path(self.tmp) / "big.png")
        pack = sample()
        pack["project"] = "imgs"
        shot = dp.all_shots(pack["decisions"][0])[0]
        shot.update(path=str(src), px=[720, 1200], callouts=[{"n": 1, "box": [100, 200, 300, 400], "note": "x"}])
        dp.save_pack(pack)
        with redirect_stdout(io.StringIO()) as out:
            dp.main(["shrink", str(src), "--max-kb", "15"])
        self.assertIn("pack imgs: shots updated", out.getvalue())
        s2 = dp.all_shots(dp.load_pack("imgs")["decisions"][0])[0]
        self.assertTrue(s2["path"].endswith("big.jpg"))
        self.assertLessEqual(os.path.getsize(s2["path"]), 15 * 1024)
        self.assertLess(s2["px"][0], 720)
        k = s2["px"][0] / 720
        self.assertEqual(s2["callouts"][0]["box"], [round(v * k) for v in (100, 200, 300, 400)])

    def test_shrink_keeps_an_existing_jpeg(self):
        src = self.gradient(Path(self.tmp) / "hero.png")
        other = Path(self.tmp) / "hero.jpg"
        other.write_bytes(b"keep me")
        with self.assertRaises(FileExistsError):
            dp.shrink(str(src))
        self.assertEqual(other.read_bytes(), b"keep me")
        self.assertTrue(src.exists())

if __name__ == "__main__":
    unittest.main()
