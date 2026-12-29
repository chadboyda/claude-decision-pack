"""Card-face rules (card-rules.md): each lint check has one failing card, old cards keep loading with warnings,
publish --force never skips the face, defaults wait while he reads, and sweep finds cards that break a new rule.

python3 -m pytest -q lib/test_face.py   (from the plugin root)
"""
import copy
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import dp  # noqa: E402
import schema  # noqa: E402
import store  # noqa: E402
from test_dp import isolate, restore  # noqa: E402

FIX = HERE / "fixtures"
NOW = "2026-12-08T18:00:00Z"


def new_sample():
    return json.loads((FIX / "sample-pack.json").read_text().replace("{FIX}", str(FIX)))


def legacy_sample():
    return json.loads((FIX / "legacy-pack.json").read_text().replace("{FIX}", str(FIX)))


class FaceBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="dp-face-")
        self.env = isolate(self.tmp)
        os.environ["DP_NOW"] = NOW
        self.pack = new_sample()
        dp.save_pack(self.pack)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        restore(self.env)
        os.environ.pop("DP_NOW", None)

    def face_errors(self, fn, i=0):
        p = copy.deepcopy(self.pack)
        fn(p["decisions"][i], p)
        return dp.lint_split(p)[0]

    def fails(self, fn, expect, i=0):
        errs = self.face_errors(fn, i)
        self.assertTrue(any(expect in e for e in errs), f"expected {expect!r} in {errs}")
        return errs


class TestSampleAndShapes(FaceBase):
    def test_a_searched_value_that_is_not_a_list_fails_lint_and_still_serves_the_card(self):
        # Dec 28: "searched": true made the server drop the whole pack, and the page said nothing was waiting
        for bad in (True, "transcripts", {"a": 1}, [1]):
            self.pack["decisions"][0]["history_check"]["searched"] = bad
            self.assertTrue(any("history_check.searched" in e for e in schema.validate(self.pack)), bad)
            card = dp.public_decision(self.pack["decisions"][0], served=True, pack=self.pack)
            self.assertEqual(card["history_check"]["checked"], "")

    def test_sample_is_clean(self):
        self.assertEqual(schema.validate(self.pack), [])
        face, other, _ = dp.lint_split(self.pack)
        self.assertEqual(face + other, [])

    def test_schema_caps(self):
        self.assertEqual(schema.BUTTON_MAX, 24)
        self.assertEqual(schema.RESULT_MAX, 120)
        d = self.pack["decisions"][0]
        d["why_you"] = "vibes"
        self.assertTrue(any("why_you" in e for e in schema.validate(self.pack)))

    def test_old_cards_load_with_warnings_not_errors(self):
        pack = legacy_sample()
        dp.save_pack(pack)
        face, other, warns = dp.lint_split(pack)
        self.assertEqual(face, [])
        self.assertTrue(any("old card, not yet on the new face" in w for w in warns), warns)
        self.assertFalse(schema.is_face(pack["decisions"][0]))

    def test_add_marks_new_cards_and_stamps_version_at(self):
        card = copy.deepcopy(legacy_sample()["decisions"][0])
        card["id"] = "Q-9"
        f = Path(self.tmp) / "card.json"
        f.write_text(json.dumps(card))
        dp.main(["add", "sample", str(f), "--written-by", "drafter"])
        d = dp.find(dp.load_pack("sample"), "Q-9")
        self.assertEqual(d["card_format"], schema.FACE_FORMAT)
        self.assertEqual(d["version_at"], NOW)
        self.assertEqual(d["written_by"], "drafter")
        self.assertTrue(schema.is_face(d))
        face, _, _ = dp.lint_split(dp.load_pack("sample"))
        self.assertTrue(any(e.startswith("Q-9: add who") for e in face), face)


class TestFaceChecks(FaceBase):
    def test_required_face(self):
        self.fails(lambda d, p: d.pop("who"), "add who", 1)
        self.fails(lambda d, p: d.pop("if_nothing"), "add if_nothing", 1)
        # a card with a default needs no if_nothing: the page writes it
        self.assertFalse(any("if_nothing" in e for e in self.face_errors(lambda d, p: d.pop("if_nothing", None))))

    def test_jargon(self):
        self.fails(lambda d, p: d.update(title="Run training folds on the new set?"), "uses 'folds' (write 'test round')")
        self.fails(lambda d, p: d.update(who="Staff who open the drawer on each listing."), "'drawer'")
        self.fails(lambda d, p: d.update(example="Notiq scored 0.22 against the spec today, 4 times."), "'spec'")
        self.fails(lambda d, p: p.update(glossary_banned=["date box"]), "'date box'")
        # 'main' only as a noun after on/to/the
        self.assertFalse(any("'the main" in e for e in self.face_errors(
            lambda d, p: d.update(who="Customers on the main page. Today the date box starts empty."))))
        self.fails(lambda d, p: d.update(who="Customers whose reminders are already on main today, 3 of them."), "'on main'")

    def test_code_and_card_refs(self):
        self.fails(lambda d, p: d.update(who="Customers who use reminder_dates. Today the box is empty."), "code or an ID")
        self.fails(lambda d, p: d.update(example="See https://x.com for 3 cases."), "code or an ID")
        self.fails(lambda d, p: d.update(who="Same people as R-2, 40 a week."), "names another card")

    def test_title_shape(self):
        self.fails(lambda d, p: d.update(title="Surge guard: turn on the extra checks?"), "starts with a label")
        self.fails(lambda d, p: d.update(title="Should we start every single reminder email for every customer with a date?"), "words (max 12)")
        self.fails(lambda d, p: d.update(title="Set a date? Or not?"), "exactly one '?'")
        self.fails(lambda d, p: d.update(title="Merge it and turn on the switch?"), "bundles two asks")

    def test_example_concrete(self):
        self.fails(lambda d, p: d.update(example="A customer who forgets the date misses it."), "real case")

    def test_why_you_and_gates(self):
        self.fails(lambda d, p: d.update(gate="checkout", default_key=None, why_you="money"), "why_you: checkout", 1)

    def test_process_card(self):
        self.fails(lambda d, p: d.update(title="Old warnings on the board: fix or waive?"), "our own process")

    def test_buttons(self):
        self.fails(lambda d, p: d["options"][1].update(button="As built"), "says nothing")
        self.fails(lambda d, p: d["options"][1].update(button="Leave"), "2 to 4 words")

    def test_results(self):
        self.fails(lambda d, p: d["options"][1].update(result="Relabel the training set and rerun it overnight."), "engineering step")
        self.fails(lambda d, p: d["options"][1].update(result="Same."), "8 to 20 words")
        self.fails(lambda d, p: d["options"][1].update(result=d["options"][0]["result"]), "almost the same thing")

    def test_bluf(self):
        self.fails(lambda d, p: d.update(bluf="I recommend A: customers see the date."), "starts with 'I recommend A'")
        self.fails(lambda d, p: d.update(bluf="Pick a date, because people forget."), "button words 'Set a date'")
        self.fails(lambda d, p: d.update(bluf="Set a date. It helps."), "needs its reason")

    def test_if_nothing(self):
        self.fails(lambda d, p: d.update(if_nothing="The card build waits on which rule to wire in."), "our own work", 1)
        self.fails(lambda d, p: d.update(if_nothing="Unclear."), "must say what people", 1)

    def test_sentence_length(self):
        long = ("Customers who set up a reminder for any of their plans on any page of the site with or without "
                "a date today.")
        self.fails(lambda d, p: d.update(who=long), "sentence of")

    def test_doubtful(self):
        def same(d, p):
            d["history_check"].update(result="doubtful", quote="give them a date", quote_choice_key="A")
        self.fails(same, "already chose my pick")

        def thin(d, p):
            d["history_check"].update(result="doubtful", quote="leave it", quote_choice_key="B", new_fact="Recent buyers")
        self.fails(thin, "new_fact must be a full sentence")

    def test_stale_and_dates(self):
        self.fails(lambda d, p: d.update(checked_at="2026-12-01T00:00:00Z"), "checked_at is")
        self.fails(lambda d, p: d.update(who="Customers who set reminders after Dec 2. Today the box is empty."), "past date")
        self.fails(lambda d, p: d.update(checked_at="2026-12-07T15:00:00Z",
                                         example="Ana missed her renewal on Monday, 1 of 3 this week."), "was not checked today")

    def test_freeze(self):
        self.fails(lambda d, p: d.update(gate="freeze", default_key=None, if_nothing="Nothing changes for customers."), "needs gate_until")
        self.fails(lambda d, p: d.update(gate="freeze", gate_until="2026-12-02T00:00:00Z", default_key=None,
                                         if_nothing="Nothing changes for customers."), "freeze ended")

    def test_default_safety(self):
        self.fails(lambda d, p: d.update(default_at="2026-12-08T16:00:00Z"), "4 hours or more after the card first shows")
        self.fails(lambda d, p: d.update(version_at="2026-12-09T22:30:00Z"), "2 hours or more after the card's last change")

    def test_details_summary(self):
        self.fails(lambda d, p: d.pop("details_summary"), "add details_summary")
        self.fails(lambda d, p: d.update(details_summary="See https://example.com/pr/1"), "details_summary holds code")


class TestPackChecks(FaceBase):
    def test_already_answered_in_the_log(self):
        dp.record("sample", "Q-2", None, kind="something_else", source="page", words="only new listings")
        face, _, _ = dp.lint_split(dp.load_pack("sample"))
        self.assertTrue(any(e.startswith("Q-2: you answered on") and "something_else" in e for e in face), face)

    def test_already_answered_on_the_page_and_note_never_acted_on(self):
        pdir = dp.pack_dir("sample")
        store.put_response(pdir, "Q-2", {"decision_id": "Q-2", "decision_version": 1, "kind": "something_else",
                                         "note": "only new listings", "answered_at": "2026-12-07T10:00:00Z"})
        face, _, _ = dp.lint_split(dp.load_pack("sample"))
        self.assertTrue(any("you answered on" in e for e in face), face)
        self.assertTrue(any("never acted on" in e for e in face), face)

    def test_duplicate_and_size(self):
        p = copy.deepcopy(self.pack)
        p["decisions"][2]["bluf"] = p["decisions"][1]["bluf"]
        self.assertTrue(any("same bluf as Q-2" in e for e in dp.lint_split(p)[0]))
        for i in range(4, 13):
            c = copy.deepcopy(self.pack["decisions"][1])
            c.update(id=f"Q-{i}", order=i, who=f"Group {chr(60 + i)} of staff, who review listings by hand.",
                     bluf=f"Spend $310, because group {chr(60 + i)} keeps waiting on it.")
            p["decisions"].append(c)
        self.assertTrue(any("open cards (max 10)" in e for e in dp.lint_split(p)[0]))

    def test_agent_cards_need_vetting(self):
        p = copy.deepcopy(self.pack)
        p["decisions"][1].update(written_by="drafter", version_at="2026-12-08T17:00:00Z")
        self.assertTrue(any("not vetted" in e for e in dp.lint_split(p)[0]))
        p["decisions"][1]["vetted_at"] = "2026-12-08T17:30:00Z"
        self.assertFalse(any("not vetted" in e for e in dp.lint_split(p)[0]))

    def test_vet_refuses_a_broken_card(self):
        p = dp.load_pack("sample")
        p["decisions"][1]["who"] = "Staff in the drawer, 3 of them."
        dp.save_pack(p)
        with self.assertRaises(SystemExit):
            dp.main(["vet", "sample", "Q-2"])
        dp.main(["vet", "sample", "Q-3"])
        self.assertEqual(dp.find(dp.load_pack("sample"), "Q-3")["vetted_at"], NOW)


class TestPublishAndServe(FaceBase):
    def test_force_never_skips_the_face(self):
        p = dp.load_pack("sample")
        p["decisions"][1]["title"] = "Surge guard: run the folds?"
        dp.save_pack(p)
        with self.assertRaises(SystemExit):
            dp.main(["publish", "sample", "--force"])
        self.assertIsNone(dp.load_pack("sample").get("local"))

    def test_force_still_skips_pictures(self):
        p = dp.load_pack("sample")
        p["decisions"][0]["options"][0]["shots"][0]["viewed"] = False
        dp.save_pack(p)
        with self.assertRaises(SystemExit):
            dp.main(["publish", "sample"])
        dp.main(["publish", "sample", "--force"])
        pk = dp.load_pack("sample")
        self.assertTrue(pk["local"]["url"])
        self.assertEqual(dp.find(pk, "Q-2")["first_shown_at"], NOW)
        self.assertEqual(dp.find(pk, "Q-1")["first_shown_at"], "2026-12-08T15:00:00Z")  # kept

    def test_public_decision_flags_a_broken_face(self):
        d = copy.deepcopy(self.pack["decisions"][1])
        out = dp.public_decision(d, pack=self.pack)
        self.assertTrue(out["face"])
        self.assertEqual(out["face_errors"], 0)
        self.assertEqual(out["who"], d["who"])
        d["title"] = "Rank 11: run the folds?"
        self.assertGreater(dp.public_decision(d, pack=self.pack)["face_errors"], 0)
        # staleness is the page's to show, not a rewrite
        d = copy.deepcopy(self.pack["decisions"][1])
        d["checked_at"] = "2026-12-01T00:00:00Z"
        self.assertEqual(dp.public_decision(d, pack=self.pack)["face_errors"], 0)
        # old cards are served as before
        self.assertNotIn("face", dp.public_decision(legacy_sample()["decisions"][0]))

    def test_sweep_lists_packs_that_break_the_rules(self):
        dp.main(["publish", "sample"])
        self.assertEqual(dp.sweep(), [])
        p = dp.load_pack("sample")
        p["decisions"][1]["who"] = "Staff who open the drawer, 3 of them."
        dp.save_pack(p)
        rows = dp.sweep()
        self.assertEqual(rows[0][0], "sample")
        self.assertTrue(any("drawer" in e for e in rows[0][2]))


class TestDefaultsWaitWhileHeReads(FaceBase):
    def test_heartbeat_holds_a_default(self):
        os.environ["DP_NOW"] = "2026-12-10T00:00:00Z"
        hb = dp.heartbeat_path("sample")
        hb.parent.mkdir(parents=True, exist_ok=True)
        store.write_json_atomic(hb, {"at": "2026-12-09T23:55:00Z", "in_view": ["Q-1"], "drafts": []})
        res = dp.due(dp.load_pack("sample"), responses=[], use_tw=False)
        self.assertEqual(res["applied"], [])
        self.assertEqual(res["held"], ["Q-1"])
        d = dp.find(dp.load_pack("sample"), "Q-1")
        self.assertEqual(d["status"], "open")
        self.assertEqual(d["default_at"], "2026-12-10T02:00:00Z")

    def test_old_heartbeat_does_not_hold(self):
        os.environ["DP_NOW"] = "2026-12-10T00:00:00Z"
        hb = dp.heartbeat_path("sample")
        hb.parent.mkdir(parents=True, exist_ok=True)
        store.write_json_atomic(hb, {"at": "2026-12-09T23:00:00Z", "in_view": ["Q-1"], "drafts": []})
        res = dp.due(dp.load_pack("sample"), responses=[], use_tw=False)
        self.assertEqual(res["applied"], ["Q-1"])


if __name__ == "__main__":
    unittest.main()
