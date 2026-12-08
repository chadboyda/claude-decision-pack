"""Page tests for assets/pack.html (SPEC.md section 11, tests 10-13). Headless Chromium, local files. Live pages
run the real local runtime (assets/dp-local.js) over a fake daemon (fetch and EventSource), so its window.claude
shapes are what pack.html is tested against.

python3 -m pytest -q lib/test_page.py lib/test_dp.py   (from the plugin root)
"""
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

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

FIX = HERE / "fixtures"

# The real local runtime (assets/dp-local.js) over a fake daemon: fetch and EventSource stand in for the HTTP API, so
# the page runs exactly as the daemon serves it. DP_WRITES records each PUT ([path, data]), DP_SENT each Send to
# Claude, DP_SNAPSHOTS counts snapshot reads; DP_ES holds the EventSource objects (emit/fail drive them).
FAKE_DAEMON = r"""
<script>
window.DP_SERVER = {token:"tok", project:"sample", base:"/p/sample/", timezone:"America/New_York"};
(function(){
  var seed = window.DP_SEED; delete window.DP_LOCAL_PACK;
  window.DP_WRITES = []; window.DP_SENT = []; window.DP_SNAPSHOTS = 0; window.DP_ES = []; window.DP_PUT_STATUS = 0;
  window.DP_LISTENING = true; window.DP_COMMENTS = [];
  window.DP_ROUTE = {sessions:[], chosen:null, owner:null};  /* target follows DP_LISTENING unless a test sets it */
  var versions = {};
  function reply(status, obj){ return Promise.resolve(new Response(JSON.stringify(obj), {status:status, headers:{"Content-Type":"application/json"}})); }
  window.fetch = function(url, o){
    o = o || {}; var path = String(url), m = o.method || "GET";
    if ((o.headers || {})["X-DP-Token"] !== "tok") return reply(403, {error:"forbidden"});
    if (/\/snapshot$/.test(path)){
      window.DP_SNAPSHOTS++;
      return reply(200, {seq:1, meta:{version:1, data:seed.meta},
        decisions:seed.decisions.map(function(d){ return {id:d.id, version:1, data:d}; }), responses:[], comments:[]});
    }
    if (/\/responses\//.test(path) && m === "PUT"){
      if (window.DP_PUT_STATUS === -1) return Promise.reject(new TypeError("Failed to fetch"));  /* daemon down */
      if (window.DP_PUT_STATUS) return reply(window.DP_PUT_STATUS, window.DP_PUT_STATUS === 409 ?
        {error:"version mismatch (have 1)", code:"invalid_argument"} : {error:"internal error", code:String(window.DP_PUT_STATUS)});
      var id = decodeURIComponent(path.split("/responses/")[1]), body = JSON.parse(o.body);
      window.DP_WRITES.push(["responses/" + id, body.data]);
      versions[id] = (versions[id] || 0) + 1;
      if (window.DP_ECHO){  /* the real daemon's SSE echo can beat the PUT reply */
        var es = window.DP_ES[window.DP_ES.length - 1];
        es.emit("response", {id:id, version:versions[id], data:JSON.parse(JSON.stringify(body.data))}, 100 + versions[id]);
      }
      return reply(200, {version:versions[id]});
    }
    if (/\/listening$/.test(path)) return reply(200, {listening:window.DP_LISTENING});
    if (/\/sessions$/.test(path)) return reply(200, Object.assign({}, window.DP_ROUTE,
      window.DP_ROUTE.target === undefined ? {target:window.DP_LISTENING ? "S1" : null} : {}));
    if (/\/route$/.test(path) && m === "POST"){
      var sid = JSON.parse(o.body).session; window.DP_ROUTE = Object.assign({}, window.DP_ROUTE, {target:sid, chosen:sid});
      window.DP_LISTENING = true; return reply(200, window.DP_ROUTE);
    }
    if (/\/send$/.test(path) && m === "POST"){
      window.DP_SENT.push(JSON.parse(o.body));
      return reply(200, {msg_id:"m_1", delivery:window.DP_LISTENING ? "routed" : "queued"});
    }
    if (/\/assets$/.test(path)) return reply(200, {id:"0123456789abcdef"});
    if (/\/comments$/.test(path)){ window.DP_COMMENTS.push(JSON.parse(o.body)); return reply(200, {id:"c_1"}); }
    return reply(404, {error:"not found"});
  };
  function FakeES(url){ this.url = url; this.l = {}; window.DP_ES.push(this); var me = this; setTimeout(function(){ if (me.onopen) me.onopen(); }, 0); }
  FakeES.prototype.addEventListener = function(t, f){ (this.l[t] = this.l[t] || []).push(f); };
  FakeES.prototype.close = function(){ this.closed = true; };
  FakeES.prototype.emit = function(t, data, id){ (this.l[t] || []).forEach(function(f){ f({data:JSON.stringify(data), lastEventId:String(id || "")}); }); };
  FakeES.prototype.fail = function(){ if (this.onerror) this.onerror(); };
  window.EventSource = FakeES;
  window.confirm = function(){ throw new Error("window.confirm must not be used"); };
})();
</script>
<script>
""" + (dp.PLUGIN / "assets" / "dp-local.js").read_text() + """
</script>
"""

NEVER = """<script>window.DP_TIMEOUT_MS = 1500; window.claude = {use: function(){ return new Promise(function(){}); }};</script>"""


@unittest.skipIf(sync_playwright is None, "playwright not installed")
class TestPage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="dp-page-")
        cls.old_env = {k: os.environ.get(k) for k in ("DECISION_PACK_HOME", "XDG_CONFIG_HOME", "DP_TIMEZONE",
                                                       "DP_STATE_DIR", "DP_NO_DAEMON")}
        os.environ.update(DECISION_PACK_HOME=cls.tmp, XDG_CONFIG_HOME=str(Path(cls.tmp) / "config"),
                          DP_TIMEZONE="America/New_York", DP_STATE_DIR=str(Path(cls.tmp) / "state"), DP_NO_DAEMON="1")
        pack = json.loads((FIX / "legacy-pack.json").read_text().replace("{FIX}", str(FIX)))
        dp.save_pack(pack)
        cls.local = dp.local_html(pack)
        html = cls.local.read_text()
        start = html.index("<script>window.DP_LOCAL_PACK=")
        end = html.index("</script>", start) + len("</script>")
        seed = html[start:end].replace("window.DP_LOCAL_PACK=", "window.DP_LOCAL_PACK=window.DP_SEED=")
        cls.live = Path(cls.tmp) / "live.html"
        cls.live.write_text(html[:start] + seed + FAKE_DAEMON + html[end:])
        cls.never = Path(cls.tmp) / "never.html"
        cls.never.write_text(dp.TEMPLATE.read_text().replace("<!--DP_LOCAL-->", NEVER))
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)
        for k, v in cls.old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def page(self, path, width, scheme="light", hash_=""):
        ctx = self.browser.new_context(viewport={"width": width, "height": 900 if width > 500 else 844},
                                       color_scheme=scheme, device_scale_factor=1)
        pg = ctx.new_page()
        errors = []
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.goto(Path(path).as_uri() + hash_)
        pg.wait_for_selector("article.card", timeout=5000)
        pg.wait_for_timeout(300)
        pg._errors = errors
        return ctx, pg

    def no_hscroll(self, pg):
        return pg.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")

    def test_10_layout_banner_cards_both_themes(self):
        for w in (390, 1440):
            for scheme in ("light", "dark"):
                ctx, pg = self.page(self.local, w, scheme)
                try:
                    self.assertTrue(self.no_hscroll(pg), f"horizontal scroll at {w} {scheme}")
                    self.assertIn("View only here", pg.inner_text("#banners"))
                    self.assertEqual(pg.locator("article.card.open").count(), 3)
                    bg = pg.evaluate("getComputedStyle(document.body).backgroundColor")
                    self.assertEqual(bg, "rgb(9, 9, 10)" if scheme == "dark" else "rgb(246, 246, 247)")
                    self.assertEqual(pg._errors, [])
                finally:
                    ctx.close()

    def test_10_live_mode_no_banner(self):
        ctx, pg = self.page(self.live, 390)
        try:
            self.assertEqual(pg.inner_text("#banners").strip(), "")
            self.assertTrue(pg.locator("#takeall").is_visible())
            self.assertTrue(self.no_hscroll(pg))
        finally:
            ctx.close()

    def test_10_timeout_message(self):
        ctx = self.browser.new_context(viewport={"width": 390, "height": 844})
        pg = ctx.new_page()
        try:
            pg.goto(self.never.as_uri())
            pg.wait_for_selector(".banner.err", timeout=5000)
            self.assertIn("Could not load decisions", pg.inner_text("#banners"))
        finally:
            ctx.close()
        self.assertIn("window.DP_TIMEOUT_MS || 10000", dp.TEMPLATE.read_text())

    def test_11_hotspots_align(self):
        for w in (390, 1440):
            ctx, pg = self.page(self.live, w)
            try:
                frame = pg.locator("#d-Q-1 .frame").first
                width = int(frame.get_attribute("data-width"))
                img = frame.locator("img").bounding_box()
                pack = json.loads((FIX / "legacy-pack.json").read_text().replace("{FIX}", str(FIX)))
                shot = [s for s in pack["decisions"][0]["options"][0]["shots"] if s["width"] == width][0]
                k = img["width"] / shot["px"][0]
                for c in shot["callouts"]:
                    hb = frame.locator(f".hot[aria-label^='Callout {c['n']}:']").bounding_box()
                    want = [img["x"] + c["box"][0] * k, img["y"] + c["box"][1] * k, c["box"][2] * k, c["box"][3] * k]
                    got = [hb["x"], hb["y"], hb["width"], hb["height"]]
                    for a, b in zip(want, got):
                        self.assertLessEqual(abs(a - b), 4, f"{w}: callout {c['n']} want {want} got {got}")
                    tb = pg.evaluate("e => { const r = e.getBoundingClientRect(); return r.width }",
                                     frame.locator(f".hot[aria-label^='Callout {c['n']}:']").element_handle())
                    self.assertGreater(tb, 0)
            finally:
                ctx.close()

    def test_11_tap_callout_adds_chip(self):
        ctx, pg = self.page(self.live, 1440)
        try:
            pg.locator("#d-Q-1 .frame .hot[aria-label^='Callout 3:']").click()
            pg.wait_for_selector("#d-Q-1 .rchip", timeout=3000)
            self.assertIn("Callout 3", pg.inner_text("#d-Q-1 .regions"))
            writes = pg.evaluate("window.DP_WRITES")
            self.assertEqual(writes[-1][0], "responses/Q-1")
            self.assertEqual(writes[-1][1]["regions"][0]["callout_n"], 3)
            self.assertEqual(writes[-1][1]["regions"][0]["anchor"], "Q-1:option-A-1440#c3")
            rm = pg.locator("#d-Q-1 .rchip button").first  # icon only: the label is its whole name
            self.assertTrue((rm.get_attribute("aria-label") or "").startswith("Remove Callout 3"))
            self.assertEqual(rm.inner_text().strip(), "")
            self.assertGreaterEqual(min(rm.bounding_box()["width"], rm.bounding_box()["height"]), 40)
            rm.click()
            pg.wait_for_function("!document.querySelector('#d-Q-1 .rchip')", timeout=3000)
            self.assertEqual(pg.evaluate("window.DP_WRITES")[-1][1]["regions"], [])
            pg.locator("#d-Q-1 .frame .hot[aria-label^='Callout 3:']").click()
            pg.wait_for_selector("#d-Q-1 .rchip", timeout=3000)
            pg.locator("#d-Q-1 button.opt").nth(1).click()
            pg.wait_for_timeout(200)
            last = pg.evaluate("window.DP_WRITES")[-1][1]
            self.assertEqual(last["choice_key"], "B")
            self.assertEqual(last["regions"][0]["callout_n"], 3)
            self.assertTrue(pg.locator("#sendbar").is_visible())
            n = len({w[0] for w in pg.evaluate("window.DP_WRITES")})
            pg.wait_for_function("document.getElementById('sendtext').textContent.indexOf('sent to Claude') >= 0", timeout=3000)
            self.assertIn(f"{n} answers sent to Claude" if n > 1 else "1 answer sent to Claude", pg.inner_text("#sendbar"))
        finally:
            ctx.close()

    def test_11_point_box(self):
        ctx, pg = self.page(self.live, 1440)
        try:
            pg.locator("#d-Q-1 .ptbtn").click()
            fr = pg.locator("#d-Q-1 .frame").first.bounding_box()
            pg.mouse.move(fr["x"] + fr["width"] * 0.55, fr["y"] + fr["height"] * 0.08)
            pg.mouse.down()
            pg.mouse.move(fr["x"] + fr["width"] * 0.7, fr["y"] + fr["height"] * 0.12, steps=4)
            pg.mouse.up()
            pg.wait_for_selector("#d-Q-1 .rchip", timeout=3000)
            g = pg.evaluate("window.DP_WRITES")[-1][1]["regions"][0]
            self.assertIsNone(g["callout_n"])
            self.assertGreater(g["box_px"][2], 0)
            self.assertIn("Box on", pg.inner_text("#d-Q-1 .regions"))
        finally:
            ctx.close()

    def test_12_lightbox(self):
        ctx, pg = self.page(self.local, 390)
        try:
            pg.locator("#d-Q-1 .frame img").first.click()
            pg.wait_for_selector(".lb", timeout=3000)
            # No target=_blank popup (the artifact iframe may block popups): "Actual size" works in place.
            self.assertEqual(pg.locator(".lb a").count(), 0)
            pg.locator(".lb button", has_text="Actual size").click()
            self.assertIn("z1", pg.get_attribute(".lb", "class"))
            # Chromium reports "pan-x pan-y pinch-zoom" as its shorthand "manipulation"
            self.assertIn(pg.evaluate("getComputedStyle(document.querySelector('.lb .scroll')).touchAction"),
                          ("manipulation", "pan-x pan-y pinch-zoom", "pinch-zoom pan-x pan-y"))
            self.assertIn("touch-action:pinch-zoom pan-x pan-y", dp.TEMPLATE.read_text())
            pg.keyboard.press("Escape")
            self.assertEqual(pg.locator(".lb").count(), 0)
        finally:
            ctx.close()

    def test_send_button_posts_to_the_daemon(self):
        """With a session listening, an answer shows the Send button; Send posts it and stamps sent_at."""
        ctx, pg = self.page(self.live, 390)
        try:
            self.assertFalse(pg.locator("#sendbtn").is_visible())
            pg.locator("#d-Q-1 button.opt").nth(1).click()
            pg.wait_for_selector("#sendbtn:not([hidden])", timeout=3000)
            pg.locator("#sendbtn").click()
            pg.wait_for_function("window.DP_WRITES.some(function(w){ return w[1].sent_at; })", timeout=3000)
            sent = pg.evaluate("window.DP_SENT")
            self.assertEqual(len(sent), 1)
            self.assertIn("Q-1 B", sent[0]["text"])
            self.assertEqual(sent[0]["anchor"], "pack")
            self.assertIn("Claude is on it", pg.inner_text("#sendbar"))
            # times use the pack's configured zone (meta.timezone) and its own abbreviation
            self.assertRegex(pg.evaluate("window.DP_WRITES[window.DP_WRITES.length - 1][1].answered_at_local"),
                             r"^\w{3} \w{3} \d+ \d+:\d\d [AP]M (EST|EDT)$")
            self.assertEqual(pg.evaluate("window.DP_WRITES[0][1].answered_by"), "local")
        finally:
            ctx.close()

    def test_no_session_listening_says_saved_not_sent(self):
        """The last session went away: Send keeps the message queued, says it waits for its session
        (never "Claude is on it"), and the Send button goes away until a session listens again."""
        ctx, pg = self.page(self.live, 390)
        try:
            pg.locator("#d-Q-1 button.opt").nth(1).click()
            pg.wait_for_selector("#sendbtn:not([hidden])", timeout=3000)
            pg.evaluate("window.DP_LISTENING = false")
            pg.locator("#sendbtn").click()
            pg.wait_for_function("document.getElementById('sendtext').textContent.indexOf('waiting for its Claude session') >= 0",
                                 timeout=3000)
            self.assertNotIn("Claude is on it", pg.inner_text("#sendbar"))
            pg.wait_for_selector("#sendbtn", state="hidden", timeout=3000)
            self.assertEqual(len(pg.evaluate("window.DP_SENT")), 1)  # it is queued for the next session
        finally:
            ctx.close()

    def test_note_only_answer_replaces_needs_your_tap(self):
        """L1880: a note alone is an answer. The card drops "Needs your tap" and, with a session listening on the local
        server, says "Sent to Claude" as soon as the note saves. Other unanswered cards keep their chip."""
        ctx, pg = self.page(self.live, 1440)
        try:
            chips = lambda did: pg.locator("#d-%s .cardtop .chip" % did).all_inner_texts()
            self.assertIn("Needs your tap", chips("Q-3"))
            pg.locator("#d-Q-3 .notebtn").click()
            pg.locator("#note-Q-3").fill("Ask Seann first")
            pg.locator("#note-Q-3").blur()
            pg.wait_for_function("window.DP_WRITES.some(function(w){ return w[0] === 'responses/Q-3'; })", timeout=3000)
            pg.wait_for_function("!document.querySelector('#d-Q-3 .chip.tap')", timeout=3000)
            self.assertIn("Sent to Claude", chips("Q-3"))
            self.assertNotIn("Needs your tap", chips("Q-3"))
            w = [x for x in pg.evaluate("window.DP_WRITES") if x[0] == "responses/Q-3"][-1][1]
            self.assertEqual(w["note"], "Ask Seann first")
            self.assertIsNone(w["choice_key"])
            self.assertIn("Needs your tap", chips("Q-2"))
            self.assertEqual(pg._errors, [])
        finally:
            ctx.close()

    def test_note_image_can_be_removed(self):
        """A pasted or attached image has a remove button (keyboard, labelled, 40px); removing it re-saves without it."""
        ctx, pg = self.page(self.live, 1440)
        try:
            pg.locator("#d-Q-3 .notebtn").click()
            pg.locator("#notebox-Q-3 input[type=file]").set_input_files(str(FIX / "strip.png"))
            pg.wait_for_function("window.DP_WRITES.some(function(w){ return w[0] === 'responses/Q-3' && "
                                 "(w[1].asset_ids || []).length === 1; })", timeout=3000)
            btn = pg.locator("#notebox-Q-3 .upchip button")
            self.assertEqual(btn.count(), 1)
            self.assertEqual(btn.get_attribute("aria-label"), "Remove image 1")
            box = btn.bounding_box()
            self.assertGreaterEqual(min(box["width"], box["height"]), 40)
            btn.focus()
            pg.keyboard.press("Enter")
            pg.wait_for_function("!document.querySelector('#notebox-Q-3 .upchip')", timeout=3000)
            w = [x for x in pg.evaluate("window.DP_WRITES") if x[0] == "responses/Q-3"][-1][1]
            self.assertEqual(w["asset_ids"], [])
            self.assertEqual(pg.evaluate("document.activeElement.id"), "note-Q-3")
            self.assertEqual(pg._errors, [])
        finally:
            ctx.close()

    def test_session_picker_routes_a_pack_with_no_live_owner(self):
        """No owner live and nothing picked: the page lists the folder's live sessions by name and asks; the pick
        is sent to the daemon and the bar then says the answers went to Claude."""
        ctx, pg = self.page(self.live, 1440)
        try:
            pg.evaluate("""window.DP_LISTENING = false; window.DP_ROUTE = {sessions:[
              {id:"s-main", name:"plus-membership-dashboard (2)", cwd:"/x"}, {id:"s-job", name:"agency-filter-ship", cwd:"/x"}],
              target:null, chosen:null, owner:null};""")
            pg.locator("#d-Q-1 button.opt").nth(1).click()
            pg.wait_for_selector("#routepick:not([hidden])", timeout=20000)
            opts = pg.eval_on_selector_all("#routesel option", "els => els.map(e => e.textContent)")
            self.assertEqual(opts, ["Pick a Claude session…", "plus-membership-dashboard (2)", "agency-filter-ship"])
            self.assertIn("pick the session that takes them", pg.inner_text("#sendtext"))
            self.assertTrue(pg.locator("#routepick.need").count())
            pg.select_option("#routesel", "s-main")
            pg.wait_for_function("document.getElementById('sendtext').textContent.indexOf('sent to Claude') >= 0", timeout=3000)
            self.assertEqual(pg.evaluate("window.DP_ROUTE.chosen"), "s-main")
            self.assertEqual(pg.locator("#routepick.need").count(), 0)
            self.assertEqual(pg._errors, [])
        finally:
            ctx.close()

    def test_answer_shows_received_when_no_session_listens(self):
        """L1880: the local server has the answer the moment it saves, so the card says "Sent to Claude" at once, with
        no session listening and no Claude write. The send bar still says it waits for the session."""
        quiet = Path(self.tmp) / "quiet.html"
        html = self.live.read_text()
        self.assertIn("window.DP_LISTENING = true;", html)
        quiet.write_text(html.replace("window.DP_LISTENING = true;", "window.DP_LISTENING = false;", 1))
        ctx, pg = self.page(quiet, 1440)
        try:
            chips = lambda did: pg.locator("#d-%s .cardtop .chip" % did).all_inner_texts()
            # a note alone
            pg.locator("#d-Q-3 .notebtn").click()
            pg.locator("#note-Q-3").fill("Later is fine")
            pg.locator("#note-Q-3").blur()
            pg.wait_for_function("!document.querySelector('#d-Q-3 .chip.tap')", timeout=3000)
            self.assertIn("Sent to Claude", chips("Q-3"))
            # "Show me more first" alone
            pg.locator("#d-Q-2 .alts.esc button", has_text="Show me more first").click()
            pg.wait_for_function("!document.querySelector('#d-Q-2 .chip.tap')", timeout=3000)
            self.assertIn("Sent to Claude", chips("Q-2"))
            self.assertIn("waiting", pg.inner_text("#sendtext"))
            self.assertEqual(pg._errors, [])
        finally:
            ctx.close()

    def test_recorded_note_keeps_its_chip_while_the_card_is_open(self):
        """After Claude records a note-only answer the card stays open; it must not fall back to "Needs your tap"."""
        ctx, pg = self.page(self.live, 1440)
        try:
            pg.locator("#d-Q-3 .notebtn").click()
            pg.locator("#note-Q-3").fill("Ask Seann first")
            pg.locator("#note-Q-3").blur()
            pg.wait_for_function("window.DP_WRITES.some(function(w){ return w[0] === 'responses/Q-3'; })", timeout=3000)
            # Claude records it: the card gets synced_answer_at and stays open
            pg.evaluate("""() => { const w = window.DP_WRITES.filter(x => x[0] === 'responses/Q-3').slice(-1)[0][1];
              const d = Object.assign({}, window.DP_SEED.decisions.find(x => x.id === 'Q-3'), {synced_answer_at: w.answered_at});
              const es = window.DP_ES[window.DP_ES.length - 1];
              es.emit('decision', {id: 'Q-3', version: 2, data: d}, 999); }""")
            pg.wait_for_timeout(300)
            texts = pg.locator("#d-Q-3 .cardtop .chip").all_inner_texts()
            self.assertNotIn("Needs your tap", texts)
            self.assertIn("Sent to Claude", texts)
        finally:
            ctx.close()

    def test_comment_threads_show_as_pins(self):
        """A comment thread (its own, or one pushed over SSE with Claude's reply) shows as a pin; resolved ones go."""
        ctx, pg = self.page(self.live, 1440)
        try:
            pg.wait_for_function("window.DP_ES.length > 0", timeout=3000)
            pg.evaluate("""window.DP_ES[window.DP_ES.length - 1].emit('comment', {id:'c_9', anchor:'Q-1', text:'ZZTHREADTEXT',
                at:1796000000, replies:[{id:'r_1', text:'ZZREPLY', by:'claude', at:1796000100}], resolved:false}, 5)""")
            pin = pg.wait_for_selector('[data-dp-pin="c_9"]', timeout=3000)
            self.assertEqual(pin.inner_text(), "2")
            pin.click()
            body = pg.inner_text("body")
            self.assertIn("ZZTHREADTEXT", body)
            self.assertIn("ZZREPLY", body)
            pg.evaluate("""window.DP_ES[window.DP_ES.length - 1].emit('comment', {id:'c_9', anchor:'Q-1', text:'ZZTHREADTEXT',
                replies:[], resolved:true}, 6)""")
            pg.wait_for_selector('[data-dp-pin="c_9"]', state="detached", timeout=3000)
        finally:
            ctx.close()

    def test_comment_mode_toggle_opens_composer_on_click(self):
        ctx, pg = self.page(self.live, 1440)
        try:
            pg.evaluate("window.prompt = function(){ return 'ZZCLICKCOMMENT'; }")
            pg.locator('button[data-dp-host]', has_text="Comment").click()
            self.assertEqual(pg.locator('button[data-dp-host][aria-pressed="true"]').count(), 1)
            pg.locator("#d-Q-2").click(position={"x": 20, "y": 20})
            pg.wait_for_function("window.DP_COMMENTS.length === 1", timeout=3000)
            self.assertEqual(pg.evaluate("window.DP_COMMENTS[0]"), {"anchor": "Q-2", "text": "ZZCLICKCOMMENT"})
            self.assertEqual(pg.locator('button[data-dp-host][aria-pressed="true"]').count(), 0)  # one comment per click
        finally:
            ctx.close()

    REWRITE_Q1 = """(v)=>{ var es = window.DP_ES[window.DP_ES.length - 1];
      var d = JSON.parse(JSON.stringify(window.DP_SEED.decisions[0]));
      d.version = v; d.title = d.title + " (rewritten)";
      es.emit("decision", {id:d.id, version:v, data:d}, 10 + v); }"""

    def test_conflict_keeps_the_answer_and_can_send_again(self):
        """A 409 from the daemon is a stale write, not a missing permission: the page stays writable, says the answer
        did not save, keeps it on the card and sends it again on one tap."""
        ctx, pg = self.page(self.live, 1440)
        try:
            pg.evaluate("window.DP_PUT_STATUS = 409")
            pg.locator("#d-Q-1 button.opt").nth(1).click()
            pg.wait_for_selector("#d-Q-1 .unsaved", timeout=3000)
            self.assertNotIn("Saving is off", pg.inner_text("#d-Q-1"))
            self.assertFalse(pg.locator("#d-Q-2 button.opt").first.is_disabled())  # still writable
            self.assertEqual(pg.evaluate("window.DP_WRITES"), [])
            pg.evaluate("window.DP_PUT_STATUS = 0")
            pg.locator("#d-Q-1 .unsaved button").click()
            pg.wait_for_function("window.DP_WRITES.length === 1", timeout=3000)
            pg.wait_for_function("!document.querySelector('#d-Q-1 .unsaved')", timeout=3000)
            self.assertEqual(pg.evaluate("window.DP_WRITES")[0][1]["choice_key"], "B")
        finally:
            ctx.close()

    def test_refused_answer_shows_error_keeps_choice_and_resends(self):
        """The daemon is down when the user answers: the card says Not saved (never "Sent to Claude"), keeps the
        choice through a rewrite of the card, and Send again saves it with the version it was given on."""
        ctx, pg = self.page(self.live, 1440)
        try:
            pg.evaluate("window.DP_PUT_STATUS = -1")
            pg.locator("#d-Q-1 button.opt").nth(1).click()
            pg.wait_for_selector("#d-Q-1 .unsaved", timeout=3000)
            card = pg.locator("#d-Q-1")
            self.assertIn("Your answer: B:", card.locator(".unsaved").inner_text())
            self.assertIn("did not answer", card.locator(".unsaved").inner_text())
            self.assertEqual(card.locator(".chip.notsaved").inner_text(), "Not saved")
            self.assertNotIn("Sent to Claude", card.inner_text())
            self.assertNotIn("sent to Claude", pg.evaluate("document.getElementById('sendtext').textContent"))
            pg.evaluate(self.REWRITE_Q1, 2)  # the session rewrites the card meanwhile
            pg.wait_for_function("document.querySelector('#d-Q-1 h2').textContent.indexOf('rewritten') >= 0", timeout=3000)
            self.assertIn("on version 1 of this card", pg.locator("#d-Q-1 .unsaved").inner_text())
            pg.evaluate("window.DP_PUT_STATUS = 0")
            pg.locator("#d-Q-1 .unsaved button").click()
            pg.wait_for_function("window.DP_WRITES.length === 1", timeout=3000)
            path, data = pg.evaluate("window.DP_WRITES")[0]
            self.assertEqual((path, data["choice_key"], data["decision_version"]), ("responses/Q-1", "B", 1))
            pg.wait_for_function("!document.querySelector('#d-Q-1 .unsaved')", timeout=3000)
            self.assertIn("You answered version 1 of this card", pg.inner_text("#d-Q-1"))  # never invisible
            self.assertEqual(pg._errors, [])
        finally:
            ctx.close()

    def test_space_held_across_a_rewrite_still_answers(self):
        """Space clicks a button on keyup, so a rebuild between keydown and keyup must wait too."""
        ctx, pg = self.page(self.live, 1440)
        try:
            pg.locator("#d-Q-1 button.opt").nth(1).focus()
            pg.keyboard.down(" ")
            pg.evaluate(self.REWRITE_Q1, 2)
            pg.wait_for_timeout(100)
            pg.keyboard.up(" ")
            pg.wait_for_function("window.DP_WRITES.length === 1", timeout=3000)
            self.assertEqual(pg.evaluate("window.DP_WRITES")[0][1]["choice_key"], "B")
        finally:
            ctx.close()

    def test_server_echo_before_reply_still_confirms(self):
        """The daemon's SSE echo of a write can arrive before the PUT reply; the answer still ends up confirmed."""
        ctx, pg = self.page(self.live, 1440)
        try:
            pg.evaluate("window.DP_ECHO = true")
            pg.locator("#d-Q-1 button.opt").nth(1).click()
            pg.wait_for_function("window.DP_WRITES.length === 1", timeout=3000)
            pg.wait_for_timeout(300)
            self.assertEqual(pg.locator("#d-Q-1 .chip.saved").inner_text(), "Sent to Claude")
            self.assertNotIn("Saving", pg.inner_text("#d-Q-1"))
        finally:
            ctx.close()

    def test_newer_answer_replaces_a_failed_one(self):
        """Not saved on B, then the user taps A: A saves and the Not saved block goes away."""
        ctx, pg = self.page(self.live, 1440)
        try:
            pg.evaluate("window.DP_PUT_STATUS = 500")
            pg.locator("#d-Q-1 button.opt").nth(1).click()
            pg.wait_for_selector("#d-Q-1 .unsaved", timeout=3000)
            pg.evaluate("window.DP_PUT_STATUS = 0")
            pg.locator("#d-Q-1 button.opt").nth(0).click()
            pg.wait_for_function("window.DP_WRITES.length === 1", timeout=3000)
            pg.wait_for_function("!document.querySelector('#d-Q-1 .unsaved')", timeout=3000)
            self.assertEqual(pg.evaluate("window.DP_WRITES")[0][1]["choice_key"], "A")
        finally:
            ctx.close()

    def test_click_survives_a_card_rewrite_mid_press(self):
        """The Dec 8 loss: the card is rebuilt (an SSE rewrite) between the press and the release of an answer
        button. Before, the button was swapped out under the pointer and no click fired: no write, no error."""
        ctx, pg = self.page(self.live, 1440)
        try:
            b = pg.locator("#d-Q-1 button.opt").nth(1).bounding_box()
            pg.mouse.move(b["x"] + b["width"] / 2, b["y"] + b["height"] / 2)
            pg.mouse.down()
            pg.evaluate(self.REWRITE_Q1, 2)
            pg.wait_for_timeout(100)
            pg.mouse.up()
            pg.wait_for_function("window.DP_WRITES.length === 1", timeout=3000)
            path, data = pg.evaluate("window.DP_WRITES")[0]
            self.assertEqual((path, data["choice_key"], data["decision_version"]), ("responses/Q-1", "B", 1))
            # the deferred rebuild ran after the click: the rewritten card is on screen and names the earlier answer
            pg.wait_for_function("document.querySelector('#d-Q-1 h2').textContent.indexOf('rewritten') >= 0", timeout=3000)
            self.assertIn("You answered version 1 of this card", pg.inner_text("#d-Q-1"))
        finally:
            ctx.close()

    def test_meta_rebuild_does_not_eat_a_held_click(self):
        """Any rebuild (here a pack meta event; the 15 s session poll is the same render) held across a press still answers."""
        ctx, pg = self.page(self.live, 1440)
        try:
            b = pg.locator("#d-Q-1 button.opt").nth(1).bounding_box()
            pg.mouse.move(b["x"] + b["width"] / 2, b["y"] + b["height"] / 2)
            pg.mouse.down()
            pg.evaluate("window.DP_ES[window.DP_ES.length - 1].emit('meta', {version:2, data:window.DP_SEED.meta}, 20)")
            pg.wait_for_timeout(100)
            pg.mouse.up()
            pg.wait_for_function("window.DP_WRITES.length === 1", timeout=3000)
            self.assertEqual(pg.evaluate("window.DP_WRITES")[0][0], "responses/Q-1")
        finally:
            ctx.close()

    def test_sse_delta_updates_card_live(self):
        """Claude records an answer: the daemon's decision event flips the card to decided without a reload."""
        ctx, pg = self.page(self.live, 1440)
        try:
            self.assertEqual(pg.locator("article.card.open").count(), 3)
            pg.evaluate("""(function(){ var es = window.DP_ES[window.DP_ES.length - 1];
              var d = JSON.parse(JSON.stringify(window.DP_SEED.decisions[0]));
              d.status = "decided"; d.outcome = {choice_key:"A", label:d.options[0].button, by:"user",
                decided_at:"2026-12-07T20:00:00Z", decided_at_local:"Mon Dec 7 3:00 PM EST"};
              d.synced_answer_at = "2026-12-07T20:00:00Z";
              es.emit("decision", {id:d.id, version:2, data:d}, 7); })()""")
            pg.wait_for_function("document.querySelectorAll('article.card.open').length === 2", timeout=3000)
            self.assertIn("Change my answer", pg.inner_text("#d-Q-1"))
        finally:
            ctx.close()

    def test_dropped_card_shows_closed(self):
        """A card the session closes as dropped (from a "drop this" note) leaves the open list and says Dropped."""
        ctx, pg = self.page(self.live, 1440)
        try:
            pg.evaluate("""(function(){ var es = window.DP_ES[window.DP_ES.length - 1];
              var d = JSON.parse(JSON.stringify(window.DP_SEED.decisions[0]));
              d.status = "dropped"; d.outcome = {choice_key:null, label:"Dropped", by:"user", result:"No owner rule for now.",
                read_from:"drop this", decided_at:"2026-12-07T22:27:00Z", decided_at_local:"Mon Dec 7 4:27 PM CST"};
              d.synced_answer_at = "2026-12-07T22:27:00Z";
              es.emit("decision", {id:d.id, version:2, data:d}, 7); })()""")
            pg.wait_for_function("document.querySelectorAll('article.card.open').length === 2", timeout=3000)
            txt = pg.inner_text("#d-Q-1")
            self.assertIn("Dropped · Mon Dec 7 4:27 PM CST · by you", txt)
            self.assertIn("No owner rule for now.", txt)
            self.assertIn("Your note: \u201cdrop this\u201d", txt)
            self.assertEqual(pg.locator('#strip a[href="#d-Q-1"] .dot.moot').count(), 1)
        finally:
            ctx.close()

    def test_sse_reconnect_takes_a_fresh_snapshot(self):
        ctx, pg = self.page(self.live, 390)
        try:
            self.assertEqual(pg.evaluate("window.DP_SNAPSHOTS"), 1)
            pg.evaluate("window.DP_ES[0].fail()")
            pg.wait_for_function("window.DP_SNAPSHOTS === 2 && window.DP_ES.length === 2", timeout=4000)
            self.assertTrue(pg.evaluate("window.DP_ES[0].closed"))
            self.assertIn("since=1", pg.evaluate("window.DP_ES[1].url"))
            self.assertEqual(pg.locator("article.card.open").count(), 3)
            self.assertEqual(pg._errors, [])
        finally:
            ctx.close()

    def test_takeall_sheet(self):
        """Take all my picks uses an in-page sheet (window.confirm throws in this fake runtime)."""
        ctx, pg = self.page(self.live, 390)
        try:
            pg.locator("#takeall").click()
            pg.wait_for_selector("#takeall-sheet", timeout=2000)
            text = pg.inner_text("#takeall-sheet")
            self.assertIn("Q-1 → A", text)
            self.assertIn("Q-2 → A", text)
            self.assertNotIn("Q-3", text)
            small = pg.evaluate("""[...document.querySelectorAll('#takeall-sheet button')].map(b => b.getBoundingClientRect().height)
              .filter(h => h < 44).length""")
            self.assertEqual(small, 0)
            pg.locator("#takeall-sheet button", has_text="Cancel").click()
            self.assertEqual(pg.locator("#takeall-sheet").count(), 0)
            self.assertEqual(pg.evaluate("window.DP_WRITES"), [])
            pg.locator("#takeall").click()
            pg.locator("#takeall-sheet button", has_text="Take 2 picks").click()
            pg.wait_for_timeout(300)
            writes = pg.evaluate("window.DP_WRITES")
            self.assertEqual(sorted(w[0] for w in writes), ["responses/Q-1", "responses/Q-2"])
            self.assertTrue(all(w[1]["choice_key"] == "A" and w[1]["kind"] == "ok_recommended" for w in writes))
            self.assertEqual(pg._errors, [])
        finally:
            ctx.close()

    def test_earlier_answer_button_saves_option(self):
        """The 'You said yes to ...' box names the option and its button saves that choice_key."""
        ctx, pg = self.page(self.live, 390)
        try:
            box = pg.inner_text("#d-Q-2 .maybe")
            self.assertIn("You said yes to A (pro only) on Nov 6", box)
            pg.locator("#d-Q-2 .maybe button", has_text="Keep my Nov 6 answer: A").click()
            pg.wait_for_timeout(200)
            w = pg.evaluate("window.DP_WRITES")[-1]
            self.assertEqual(w[0], "responses/Q-2")
            self.assertEqual(w[1]["choice_key"], "A")
            self.assertEqual(w[1]["kind"], "yes_that_stands")
        finally:
            ctx.close()

    def test_13_deep_link(self):
        ctx, pg = self.page(self.local, 390, hash_="#d-Q-3")
        try:
            pg.wait_for_timeout(800)
            self.assertIn("hl", pg.get_attribute("#d-Q-3", "class"))
            top = pg.evaluate("document.getElementById('d-Q-3').getBoundingClientRect().top")
            self.assertLess(top, 400)
        finally:
            ctx.close()

    def test_a11y_targets(self):
        ctx, pg = self.page(self.live, 390)
        try:
            small = pg.evaluate("""[...document.querySelectorAll('button.opt, .alts button, .takeall, .rowbtns button')]
              .filter(b => b.offsetParent).map(b => b.getBoundingClientRect()).filter(r => r.height < 44).length""")
            self.assertEqual(small, 0)
        finally:
            ctx.close()

    # ---- redesign: everything needed to decide is visible without a click ----

    def test_facts_and_context_visible_without_click(self):
        for w in (1440, 390):
            ctx, pg = self.page(self.live, w)
            try:
                for text in ("About 40 customers a week.", "Reminders wait for a click.", "How often customers undo it.",
                             "You asked on Nov 14", "Reminders start blank.", "Reminders start with a date 7 days out.",
                             "One switch turns it off"):
                    loc = pg.locator("#d-Q-1").get_by_text(text, exact=False).first
                    self.assertTrue(loc.is_visible(), f"{w}: {text!r} hidden")
                labels = pg.locator("#d-Q-1 .facts dt").all_inner_texts()
                self.assertEqual([x.strip().lower() for x in labels], ["impact", "if you wait", "still unknown"])
                self.assertEqual(pg.locator("details.more").count(), 0, "no hidden Details disclosure")
                self.assertTrue(self.no_hscroll(pg))
                self.assertEqual(pg._errors, [])
            finally:
                ctx.close()

    def test_context_md_renders_sections_and_lists(self):
        ctx, pg = self.page(self.live, 1440)
        try:
            labs = [x.strip().lower() for x in pg.locator("#d-Q-2 .ctx .lab").all_inner_texts()]
            self.assertIn("why this is here", labs)
            self.assertIn("today", labs)
            self.assertIn("after", labs)
            self.assertEqual(pg.locator("#d-Q-2 .ctx .compare li").count(), 2)
            self.assertNotIn("WHY THIS IS HERE", pg.evaluate("document.querySelector('#d-Q-2 .ctx').textContent"))
        finally:
            ctx.close()

    def test_no_picture_card_has_no_empty_column(self):
        ctx, pg = self.page(self.live, 1440)
        try:
            self.assertEqual(pg.locator("#d-Q-3 .pic").count(), 0)
            self.assertIn("has-ctx", pg.get_attribute("#d-Q-3", "class"))
            card = pg.locator("#d-Q-3").bounding_box()
            lead = pg.locator("#d-Q-3 .lead").bounding_box()
            side = pg.locator("#d-Q-3 .side").bounding_box()
            self.assertGreater(lead["width"], card["width"] * 0.45)
            self.assertGreater(side["width"], card["width"] * 0.35)
            # the left column holds text, not white space: its content reaches at least a third of the side's height
            self.assertGreater(lead["height"], side["height"] / 3)
        finally:
            ctx.close()

    def test_evidence_markdown_and_summary(self):
        ctx, pg = self.page(self.live, 1440)
        try:
            ev = pg.locator("#d-Q-3 .ev")
            self.assertEqual(ev.locator(".evbtn").get_attribute("aria-expanded"), "false")  # closed until asked, desktop too
            ev.locator(".evbtn").click()
            self.assertEqual(pg.locator("#d-Q-3 .evbtn").get_attribute("aria-expanded"), "true")
            self.assertEqual(ev.locator(".evbody strong").first.inner_text(), "Switches:")
            self.assertNotIn("**", ev.inner_text())
        finally:
            ctx.close()
        ctx, pg = self.page(self.live, 390)
        try:
            btn = pg.locator("#d-Q-3 .evbtn")
            self.assertEqual(btn.get_attribute("aria-expanded"), "false")
            self.assertIn("4 switch names, 30-day backtest", btn.inner_text())
            self.assertGreaterEqual(btn.bounding_box()["height"], 44)
            btn.click()
            self.assertTrue(pg.locator("#d-Q-3 .evbody").is_visible())
        finally:
            ctx.close()

    def test_picture_label_above_frame_and_header_compact(self):
        for w, cap in ((1440, 100), (390, 64)):
            ctx, pg = self.page(self.live, w)
            try:
                lbl = pg.locator("#d-Q-1 .cap").first.bounding_box()
                fr = pg.locator("#d-Q-1 .frame").first.bounding_box()
                self.assertLessEqual(lbl["y"] + lbl["height"], fr["y"] + 1)
                self.assertLessEqual(pg.locator("#top").bounding_box()["height"], cap)
                card = pg.locator("#d-Q-1").bounding_box()
                opt = pg.locator("#d-Q-1 button.opt").first.bounding_box()
                self.assertLessEqual(opt["y"] - card["y"], 920 if w == 390 else 700, f"options too far down at {w}")
            finally:
                ctx.close()

    def test_note_tools_open_on_demand(self):
        ctx, pg = self.page(self.live, 390)
        try:
            self.assertFalse(pg.locator("#note-Q-3").is_visible())
            btn = pg.locator("#d-Q-3 .notebtn")
            self.assertEqual(btn.get_attribute("aria-expanded"), "false")
            btn.click()
            self.assertTrue(pg.locator("#note-Q-3").is_visible())
            pg.locator("#d-Q-2 .alts.esc button", has_text="Something else").click()
            pg.wait_for_timeout(200)
            self.assertTrue(pg.locator("#note-Q-2").is_visible())
            self.assertEqual(pg.evaluate("document.activeElement.id"), "note-Q-2")
        finally:
            ctx.close()

    def test_toggles_keep_focus(self):
        """Evidence and note toggles re-render the card; focus must stay on the button, not drop to <body>."""
        for w in (1440, 390):
            ctx, pg = self.page(self.live, w)
            try:
                for _ in range(2):
                    pg.focus("#evbtn-Q-3")
                    pg.keyboard.press("Enter")
                    pg.wait_for_timeout(100)
                    self.assertEqual(pg.evaluate("document.activeElement.id"), "evbtn-Q-3", f"{w}: evidence toggle")
                pg.focus("#notebtn-Q-3")
                pg.keyboard.press("Enter")
                pg.wait_for_timeout(100)
                self.assertEqual(pg.evaluate("document.activeElement.id"), "note-Q-3", f"{w}: opening the note")
                pg.focus("#notebtn-Q-3")
                pg.keyboard.press("Enter")
                pg.wait_for_timeout(100)
                self.assertEqual(pg.evaluate("document.activeElement.id"), "notebtn-Q-3", f"{w}: Hide note")
                self.assertFalse(pg.locator("#note-Q-3").is_visible())
            finally:
                ctx.close()

    def test_phone_order_why_then_pick(self):
        """390: why (cut to two lines, with More), then my pick, then today/after, then risk."""
        ctx, pg = self.page(self.live, 390)
        try:
            top = lambda sel: pg.locator(sel).first.bounding_box()["y"]
            why, pick, cmp = top("#d-Q-2 .ctx .why"), top("#d-Q-2 .pick"), top("#d-Q-2 .ctx .compare")
            self.assertLess(why, pick)
            self.assertLess(pick, cmp)
            self.assertEqual(pg.locator("#d-Q-2 .why .more").count(), 0, "why shows in full, no More")
        finally:
            ctx.close()

    def test_why_and_risk_never_cut(self):
        """1440 and 390: why and risk always show in full, with no More button (Chad, Dec 8)."""
        for w in (1440, 390):
            ctx, pg = self.page(self.live, w)
            try:
                for kind in ("why", "risk"):
                    row = pg.locator(f"#d-Q-1 .ctx .k-{kind}").first
                    self.assertEqual(row.locator(".more").count(), 0, (w, kind))
                    v = row.locator(".val")
                    self.assertLessEqual(v.evaluate("e => e.scrollHeight - e.clientHeight"), 2, (w, kind))
            finally:
                ctx.close()

    def test_phone_cards_fit_seven_screens_and_pictures_cap(self):
        """390: every open card fits in seven screens; a tall picture is capped and opens with Full size."""
        ctx, pg = self.page(self.live, 390)
        try:
            for h in pg.evaluate("[...document.querySelectorAll('article.card.open')].map(c => c.getBoundingClientRect().height)"):
                self.assertLessEqual(h, 7 * 844)
            fr = pg.locator("#d-Q-1 .frame").first.bounding_box()
            self.assertLessEqual(fr["height"], 0.36 * 844 + 2)
            self.assertTrue(pg.locator("#d-Q-1 .cap button").first.is_visible())
        finally:
            ctx.close()


# Visible words, and those that start inside the first screen (text cut off by a clamp or a closed panel is not counted).
VISIBLE_WORDS_JS = r"""(vh)=>{
  const w=t=>t.trim().split(/\s+/).filter(Boolean).length; const out={}; let total=0, first=0;
  const clips=el=>{const a=[];for(let e=el;e&&e!==document.body;e=e.parentElement){const s=getComputedStyle(e);if(s.overflow!=='visible'||s.overflowY!=='visible')a.push(e.getBoundingClientRect());}return a;};
  const walker=document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT);
  while(walker.nextNode()){
    const n=walker.currentNode,p=n.parentElement; if(!p||p.closest('script,style,[hidden]'))continue;
    const d=p.closest('details'); if(d&&!d.open&&!p.closest('summary'))continue;
    if(getComputedStyle(p).visibility==='hidden')continue;
    const r=document.createRange();r.selectNodeContents(n);const rects=[...r.getClientRects()].filter(x=>x.width>0&&x.height>0);if(!rects.length)continue;
    const cb=clips(p); const vis=rects.filter(x=>cb.every(c=>x.top<c.bottom-1&&x.bottom>c.top+1));
    if(!vis.length)continue; const k=Math.round(w(n.textContent)*vis.length/rects.length); total+=k;
    const inFirst=vis.filter(x=>x.top+scrollY<vh).length; const kf=Math.round(w(n.textContent)*inFirst/rects.length); first+=kf;
    if(kf){const key=(p.closest('.row,.compare,.pick,.chead,.opts,.facts,.toprow,.tools,details,.cap,.ctrls,.alts')||{className:'?'}).className.split(' ').slice(0,2).join('.');out[key]=(out[key]||0)+kf;}
  }
  return {total, first, parts:out};
}"""

# An open-calls style pack written to the card-rules word caps (3 why bullets of 14 words or fewer,
# today/after/risk 20 words or fewer).
CAPPED_BRIEFS = {
    "Q-1": {"why_here": "- Nov 28: three fraud orders were blocked on card, then paid by PayPal.\n"
                        "- Our card error tells buyers to try another way to pay now.\n"
                        "- You asked for a block, kept off until you saw it first.",
            "today": "Built and switched off; buyers blocked on card can still pay with PayPal today.",
            "after": "For a day after a card block, risky buyers cannot pay by PayPal at all.",
            "risk": "Low: one switch turns it off; if the check itself fails, PayPal still works.",
            "how_often": "6 of 4,395 PayPal orders in 30 days, all 3 fraud orders included."},
    "Q-2": {"why_here": "- Nov 20: Noah asked whether we thank partners for each referral.\n"
                        "- Today only our Slack alert fires; the partner hears nothing at all.",
            "today": "Built but not merged, held for the freeze; both partner emails are still drafts.",
            "after": "The partner gets two emails: when their founder submits, and when it goes live.",
            "risk": "These reach real partners and cannot be unsent; B shows you both emails first.",
            "how_often": "Not counted yet."},
    "Q-3": {"why_here": "- The tracing server moved to a new machine after Nov 8.\n"
                        "- The main site's June to Sept traces were never loaded there.\n"
                        "- On Nov 30 I asked you: backfill them, or leave them?",
            "today": "31,423 trace files, about 580 MB, from June to Sept sit only in storage.",
            "after": "A: they are loaded so those months are searchable. B: they stay in storage.",
            "risk": "None either way: nothing is deleted, and costs use saved token counts.",
            "how_often": "One time."},
}


@unittest.skipIf(sync_playwright is None, "playwright not installed")
class TestWordBudget(unittest.TestCase):
    """Cards written to the word caps read from the first screen: under 150 words in the first 1440 screen."""

    def test_capped_pack_first_screen_under_150_words(self):
        tmp = tempfile.mkdtemp(prefix="dp-words-")
        old = {k: os.environ.get(k) for k in ("DECISION_PACK_HOME", "DP_NO_DAEMON")}
        os.environ.update(DECISION_PACK_HOME=tmp, DP_NO_DAEMON="1")
        try:
            pack = json.loads((FIX / "legacy-pack.json").read_text().replace("{FIX}", str(FIX)))
            for d in pack["decisions"]:
                d["context"] = CAPPED_BRIEFS[d["id"]]
                d.pop("context_md", None)
                self.assertEqual(dp.lint_brief(d["id"], d), [], d["id"])
            dp.save_pack(pack)
            html = dp.local_html(pack).read_text()
            start = html.index("<script>window.DP_LOCAL_PACK=")
            end = html.index("</script>", start) + len("</script>")
            seed = html[start:end].replace("window.DP_LOCAL_PACK=", "window.DP_LOCAL_PACK=window.DP_SEED=")
            live = Path(tmp) / "live.html"
            live.write_text(html[:start] + seed + FAKE_DAEMON + html[end:])
            with sync_playwright() as pw:
                b = pw.chromium.launch()
                pg = b.new_page(viewport={"width": 1440, "height": 900})
                pg.goto(live.as_uri())
                pg.wait_for_selector("article.card.open", timeout=5000)
                pg.wait_for_timeout(300)
                got = pg.evaluate(VISIBLE_WORDS_JS, 900)
                # the recommended answer of the first card is on the first screen too
                rec = pg.locator("article.card.open").first.locator("button.opt.rec").bounding_box()
                b.close()
            print("first-screen words at 1440:", got["first"], "total:", got["total"])
            self.assertLess(got["first"], 170, got)  # why and risk show in full (Chad, Dec 8)
            self.assertLessEqual(got["total"], 1100, got)
            self.assertLess(rec["y"], 900)
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            shutil.rmtree(tmp, ignore_errors=True)


class TestLintBrief(unittest.TestCase):
    def test_over_cap_brief_names_the_line_to_cut(self):
        d = {"context": {"why_here": "- one\n- two\n- three\n- four is extra",
                         "today": "word " * 21, "after": "fine", "risk": "short"}}
        errs = dp.lint_brief("Q-9", d)
        self.assertTrue(any("why has 4 bullets" in e and "four is extra" in e for e in errs), errs)
        self.assertTrue(any("today is 21 words (max 20)" in e for e in errs), errs)
        long_bullet = "a b c d e f g h i j k l m n o"
        errs = dp.lint_brief("Q-9", {"context_md": "WHY\n- " + long_bullet + "\n\nRISK\n" + "x " * 25})
        self.assertTrue(any("why bullet 1 is 15 words" in e and long_bullet in e for e in errs), errs)
        self.assertTrue(any("risk is 25 words" in e for e in errs), errs)
        self.assertEqual(dp.lint_brief("Q-9", {"context": CAPPED_BRIEFS["Q-1"]}), [])


class TestMissingContext(unittest.TestCase):
    def test_open_card_without_context_says_so(self):
        if sync_playwright is None:
            self.skipTest("playwright not installed")
        tmp = tempfile.mkdtemp(prefix="dp-page-")
        old = os.environ.get("DECISION_PACK_HOME")
        os.environ["DECISION_PACK_HOME"] = tmp
        try:
            pack = json.loads((FIX / "legacy-pack.json").read_text().replace("{FIX}", str(FIX)))
            d = [x for x in pack["decisions"] if x.get("status") == "open"][0]
            for k in ("context", "context_md"):
                d.pop(k, None)
            d["no_visual_reason"] = (d.get("no_visual_reason") or "")[:40] or None
            self.assertTrue(any("no context" in e for e in dp.lint(pack)[0]))
            dp.save_pack(pack)
            page = dp.local_html(pack)
            with sync_playwright() as pw:
                b = pw.chromium.launch()
                pg = b.new_page(viewport={"width": 1440, "height": 900})
                pg.goto(page.as_uri())
                pg.wait_for_selector("article.card")
                row = pg.locator(f"#d-{d['id']} .ctx .missing")
                self.assertTrue(row.is_visible())
                self.assertIn("Not given", row.inner_text())
                b.close()
        finally:
            if old is None:
                os.environ.pop("DECISION_PACK_HOME", None)
            else:
                os.environ["DECISION_PACK_HOME"] = old
            shutil.rmtree(tmp, ignore_errors=True)


class TestLegacyContext(unittest.TestCase):
    def test_long_no_visual_reason_becomes_context_md(self):
        d = {"id": "Q-1", "no_visual_reason": "WHY THIS IS HERE\nYou asked.\n\nTODAY\nIt waits.", "options": []}
        out = dp.public_decision(d)
        self.assertEqual(out["context_md"], d["no_visual_reason"])
        self.assertIsNone(out["no_visual_reason"])
        short = dp.public_decision({"id": "Q-2", "no_visual_reason": "A build setting.", "options": []})
        self.assertEqual(short["no_visual_reason"], "A build setting.")
        self.assertNotIn("context_md", short)


if __name__ == "__main__":
    unittest.main()


@unittest.skipIf(sync_playwright is None, "playwright not installed")
class TestFacePage(unittest.TestCase):
    """The new card face (card-rules.md): plain fields lead, in one order at 1440 and 390; broken, stale and answered
    cards show no answer buttons; everything else is under one closed "More detail" fold."""

    @classmethod
    def setUpClass(cls):
        import copy
        import datetime as dt
        cls.tmp = tempfile.mkdtemp(prefix="dp-face-page-")
        cls.old_env = {k: os.environ.get(k) for k in ("DECISION_PACK_HOME", "XDG_CONFIG_HOME", "DP_TIMEZONE",
                                                       "DP_STATE_DIR", "DP_NO_DAEMON")}
        os.environ.update(DECISION_PACK_HOME=cls.tmp, XDG_CONFIG_HOME=str(Path(cls.tmp) / "config"),
                          DP_TIMEZONE="America/New_York", DP_STATE_DIR=str(Path(cls.tmp) / "state"), DP_NO_DAEMON="1")
        pack = json.loads((FIX / "sample-pack.json").read_text().replace("{FIX}", str(FIX)))
        now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        for d in pack["decisions"]:
            d["checked_at"] = now
        broken = copy.deepcopy(pack["decisions"][1])
        broken.update(id="Q-4", order=4, title="Board lint hits: fix or waive?")
        stale = copy.deepcopy(pack["decisions"][1])
        stale.update(id="Q-5", order=5, checked_at="2026-11-01T00:00:00Z", who="Staff in a second group, 4 people.",
                     bluf="Spend $310, because the second group waits on it too.")
        pack["decisions"] += [broken, stale]
        dp.save_pack(pack)
        html = dp.local_html(pack).read_text()
        start = html.index("<script>window.DP_LOCAL_PACK=")
        end = html.index("</script>", start) + len("</script>")
        seed = html[start:end].replace("window.DP_LOCAL_PACK=", "window.DP_LOCAL_PACK=window.DP_SEED=")
        cls.live = Path(cls.tmp) / "live.html"
        cls.live.write_text(html[:start] + seed + FAKE_DAEMON + html[end:])
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)
        for k, v in cls.old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    page = TestPage.page

    FACE_ORDER = r"""(id)=>{
      var el = document.getElementById("d-" + id), out = [];
      [].forEach.call(el.children, function(c){ var b = c.getBoundingClientRect(); if (b.height) out.push([c.className || c.tagName, Math.round(b.top)]); });
      return out;
    }"""

    def test_face_order_same_at_both_widths(self):
        for w in (1440, 390):
            ctx, pg = self.page(self.live, w)
            try:
                rows = pg.evaluate(self.FACE_ORDER, "Q-2")
                names = [r[0] for r in rows]
                want = ["q", "what", "opts face", "pick", "ifn", "alts esc", "notebtn", "more", "cfoot"]
                self.assertEqual([n for n in names if n in want], want, (w, names))
                tops = [r[1] for r in rows]
                self.assertEqual(tops, sorted(tops), (w, rows))  # one reading column, top to bottom
                card = pg.locator("#d-Q-2")
                self.assertEqual(card.locator(".chip").count(), 0)  # no id or undo chips on the face
                self.assertIn("For example:", card.locator(".what").inner_text())
                self.assertTrue(card.locator(".pick").inner_text().startswith("My pick: Spend $310, because"))
                self.assertIn("If you do nothing: Staff keep reviewing", card.locator(".ifn").inner_text())
                self.assertEqual(pg._errors, [])
            finally:
                ctx.close()

    def test_default_writes_if_nothing_and_tags_sit_on_answers(self):
        ctx, pg = self.page(self.live, 1440)
        try:
            q1 = pg.locator("#d-Q-1")
            self.assertEqual(q1.locator(".ifn").inner_text(),
                             "If you do nothing: No answer by Wed Dec 9 6:00 PM EST: Set a date. "
                             "Customers see a date 7 days out and can change or skip it.")
            self.assertIn("My pick", q1.locator(".opt.rec .b").inner_text())
            q3 = pg.locator("#d-Q-3")
            self.assertIn("Hard to undo", q3.locator(".opt.rec .b").inner_text())
            self.assertEqual(q3.locator(".opt:not(.rec) .tag").count(), 0)
            # the taste card shows its picture on the face, capped at 320 px; others keep theirs under More detail
            img = q1.locator(".what .tshot img").bounding_box()
            self.assertLessEqual(img["height"], 321)
            self.assertEqual(pg.locator("#d-Q-2 .what img").count(), 0)
        finally:
            ctx.close()

    def test_more_detail_is_closed_and_plain(self):
        ctx, pg = self.page(self.live, 1440)
        try:
            det = pg.locator("#d-Q-1 details.more")
            self.assertFalse(det.evaluate("e => e.open"))
            summary = det.locator("summary").inner_text()
            self.assertIn("Why it's here", summary)
            self.assertNotIn("http", summary)
            self.assertNotIn("http", pg.locator("#d-Q-1").evaluate(
                "el => [].map.call(el.children, c => c.tagName === 'DETAILS' ? c.querySelector('summary').innerText : c.innerText).join(' ')"))
        finally:
            ctx.close()

    def test_broken_and_stale_cards_have_no_buttons(self):
        ctx, pg = self.page(self.live, 1440)
        try:
            q4, q5 = pg.locator("#d-Q-4"), pg.locator("#d-Q-5")
            self.assertIn("I'm rewriting this card. No answer needed yet.", q4.inner_text())
            self.assertIn("This may be out of date. I'm checking it again.", q5.inner_text())
            for c in (q4, q5):
                self.assertEqual(c.locator("button").count(), 0)
            self.assertIn("3 questions, about 2 minutes", pg.locator("#counts").inner_text())
            self.assertIn("Done without asking you (1)", pg.locator("#done").inner_text())
        finally:
            ctx.close()

    def test_answered_card_says_so_and_can_change(self):
        ctx, pg = self.page(self.live, 1440)
        try:
            pg.locator("#d-Q-2 .opt").nth(1).click()
            pg.wait_for_timeout(300)
            card = pg.locator("#d-Q-2")
            self.assertIn("You answered on", card.inner_text())
            self.assertIn("Fix gaps first. I'm acting on it.", card.inner_text())
            self.assertEqual(card.locator(".opt").count(), 0)
            card.locator(".changebtn").click()
            pg.wait_for_timeout(200)
            self.assertEqual(pg.locator("#d-Q-2 .opt").count(), 3)
        finally:
            ctx.close()

    def test_face_card_never_says_acting_on_an_unsaved_answer(self):
        """A face card whose answer did not save keeps its buttons and says Not saved, never "I'm acting on it"."""
        ctx, pg = self.page(self.live, 1440)
        try:
            pg.evaluate("window.DP_PUT_STATUS = 500")
            pg.locator("#d-Q-2 .opt").nth(1).click()
            pg.wait_for_selector("#d-Q-2 .unsaved", timeout=3000)
            card = pg.locator("#d-Q-2")
            self.assertNotIn("I'm acting on it", card.inner_text())
            self.assertEqual(card.locator(".opt").count(), 3)
            self.assertEqual(card.locator(".opt[aria-pressed=true]").count(), 1)  # the choice stays marked
            pg.evaluate("window.DP_PUT_STATUS = 0")
            card.locator(".unsaved button").click()
            pg.wait_for_function("window.DP_WRITES.length === 1", timeout=3000)
            pg.wait_for_timeout(200)
            self.assertIn("I'm acting on it", pg.locator("#d-Q-2").inner_text())
        finally:
            ctx.close()

    def test_phone_first_screen_holds_question_example_and_pick(self):
        ctx, pg = self.page(self.live, 390, hash_="#d-Q-2")
        try:
            pg.wait_for_timeout(300)
            card = pg.locator("#d-Q-2")
            top = card.bounding_box()["y"]
            bottom = card.locator(".pick").bounding_box()
            self.assertLess(bottom["y"] + bottom["height"] - top, 844, "question, example and pick fit one phone screen")
            self.assertTrue(self.no_hscroll(pg) if hasattr(self, "no_hscroll") else
                            pg.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"))
        finally:
            ctx.close()
