/* decision-pack local runtime: window.claude.use(...) for assets/pack.html, served by the local daemon.
 *
 * The daemon puts window.DP_SERVER = {token, project, base, timezone} and this file at pack.html's DP_LOCAL comment
 * marker, before the page's own script, so pack.html's start() runs unchanged. The shapes returned here are the
 * ones pack.html reads from the claude.ai Artifact runtime (lib/test_page.py holds them as the contract):
 *   use("db")       doc("meta/pack").onSnapshot, collection("decisions"|"responses").onSnapshot, doc("responses/<id>").set
 *   use("user")     id() -> "local", isOwner() -> true (the local user always owns the page)
 *   use("assets")   upload(file) -> {id}
 *   use("comments") canSendToClaude, sendToClaude, anchorFor, openComposer, customAnchors
 * In place of the Artifact host's chrome, this file also draws what the host drew around the page: a pin per open
 * comment thread at the spot pack.html's placeThreads() reports (click it for the thread and Claude's replies), and a
 * small "Comment" toggle for click-anywhere comment mode (Esc leaves it). Both live in one overlay layer outside the
 * cards, so the card styles are untouched.
 * Reads: GET snapshot, then SSE deltas. A dropped stream reconnects with backoff (up to 10 s) and takes a fresh
 * snapshot, so nothing is missed.
 */
(function(){
  "use strict";
  var CFG = window.DP_SERVER;
  if (!CFG || !CFG.project) return;
  var API = "/api/p/" + encodeURIComponent(CFG.project);
  var token = CFG.token;
  var EVENTS = ["meta", "decision", "response", "removed", "send", "comment"];
  var state = {meta:null, decisions:{}, responses:{}, comments:[], seq:0, loaded:false, fromCache:false};
  var subs = {meta:[], decisions:[], responses:[]};
  var threadHandlers = null;
  var es = null, backoff = 1000, downTimer = null, retryTimer = null, loading = null, started = false;

  function req(method, path, body, ctype, retried){
    var h = {"X-DP":"1", "X-DP-Token":token};
    if (ctype) h["Content-Type"] = ctype;
    return fetch(path, {method:method, headers:h, body:body, credentials:"same-origin", cache:"no-store"}).catch(function(){
      /* the daemon is down or restarting: say so, never a bare "Failed to fetch" */
      throw Object.assign(new Error("the decision server did not answer"), {code:"unavailable", status:0});
    }).then(function(r){
      if (r.status === 403 && !retried){
        return fetch("/api/token", {credentials:"same-origin", cache:"no-store"}).then(function(t){ return t.json(); })
          .catch(function(){ throw Object.assign(new Error("the decision server did not answer"), {code:"unavailable", status:0}); })
          .then(function(j){ if (j && j.token) token = j.token; return req(method, path, body, ctype, true); });
      }
      return r.text().then(function(txt){
        var j = {}; try { j = txt ? JSON.parse(txt) : {}; } catch(e){}
        if (!r.ok){
          var err = new Error(j.error || ("HTTP " + r.status));
          /* 409 is a stale if_version here, not a missing permission: the page keeps the answer and can send it again */
          err.code = r.status === 409 ? "conflict" : (j.code || String(r.status));
          err.status = r.status;
          throw err;
        }
        return j;
      });
    });
  }

  function docSnap(id, entry){
    return {id:id, exists:!!entry, version:entry ? entry.version : 0,
      data:function(){ return entry ? entry.data : undefined; },
      metadata:{fromCache:state.fromCache, hasPendingWrites:false}};
  }
  function collSnap(name){
    var src = state[name];
    var docs = Object.keys(src).map(function(k){ return docSnap(k, src[k]); });
    return {docs:docs, size:docs.length, empty:!docs.length, metadata:{fromCache:state.fromCache, hasPendingWrites:false},
      docChanges:function(){ return []; }, forEach:function(f){ docs.forEach(f); }};
  }
  function emit(which){
    (which ? [which] : ["meta", "decisions", "responses"]).forEach(function(w){
      subs[w].forEach(function(s){
        try { s.cb(w === "meta" ? docSnap("pack", state.meta) : collSnap(w)); } catch(e){ console.error(e); }
      });
    });
  }
  function openThreads(){ return state.comments.filter(function(c){ return !c.resolved; }); }
  function emitThreads(){
    if (!threadHandlers || !threadHandlers.threads) return;
    try { threadHandlers.threads(openThreads().map(function(c){ return {id:c.id, anchor:c.anchor, text:c.text}; })); } catch(e){}
  }
  function failAll(e){
    ["meta", "decisions", "responses"].forEach(function(w){ subs[w].forEach(function(s){ if (s.err) try { s.err(e); } catch(x){} }); });
  }

  function applySnapshot(s){
    state.meta = s.meta || null;
    state.decisions = {}; (s.decisions || []).forEach(function(d){ state.decisions[d.id] = {version:d.version, data:d.data}; });
    state.responses = {}; (s.responses || []).forEach(function(r){ state.responses[r.id] = {version:r.version, data:r.data}; });
    state.comments = s.comments || [];
    state.seq = s.seq || 0;
    state.loaded = true;
    state.fromCache = false;
  }

  function load(){
    if (loading) return loading;
    loading = req("GET", API + "/snapshot").then(function(s){
      loading = null;
      applySnapshot(s);
      emit();
      emitThreads();
      connect();
    }, function(e){
      loading = null;
      if (!state.loaded) failAll(e);
      retry();
      throw e;
    });
    return loading;
  }
  function retry(){
    clearTimeout(retryTimer);
    retryTimer = setTimeout(function(){ load().catch(function(){}); }, backoff);
    backoff = Math.min(backoff * 2, 10000);
  }

  function onEvent(type, data, lastId){
    var n = parseInt(lastId, 10);
    if (n > state.seq) state.seq = n;
    if (type === "meta"){ state.meta = {version:data.version, data:data.data}; emit("meta"); }
    else if (type === "decision"){ state.decisions[data.id] = {version:data.version, data:data.data}; emit("decisions"); }
    else if (type === "removed"){ delete state.decisions[data.id]; emit("decisions"); }
    else if (type === "response"){ state.responses[data.id] = {version:data.version, data:data.data}; emit("responses"); }
    else if (type === "comment"){
      var at = -1;
      state.comments.forEach(function(c, i){ if (c.id === data.id) at = i; });
      if (at < 0) state.comments.push(data); else state.comments[at] = data;
      emitThreads();
    }
    else if (type === "send"){
      try { window.dispatchEvent(new CustomEvent("dp-send", {detail:data})); } catch(e){}
    }
  }

  function connect(){
    if (es){ es.close(); es = null; }
    var url = API + "/events?t=" + encodeURIComponent(token) + (state.seq ? "&since=" + state.seq : "");
    var src = es = new EventSource(url);
    src.onopen = function(){
      backoff = 1000;
      clearTimeout(downTimer); downTimer = null;
      if (state.fromCache){ state.fromCache = false; emit(); }
    };
    EVENTS.forEach(function(t){
      src.addEventListener(t, function(ev){
        if (src !== es) return;
        var d; try { d = JSON.parse(ev.data); } catch(e){ return; }
        onEvent(t, d, ev.lastEventId);
      });
    });
    src.onerror = function(){
      if (src !== es) return;
      src.close(); es = null;
      /* Down for more than 3 s: say so through fromCache, the way the Artifact runtime does offline. */
      if (!downTimer) downTimer = setTimeout(function(){ state.fromCache = true; emit(); }, 3000);
      retry();
    };
  }

  function start(){ if (!started){ started = true; load().catch(function(){}); } }
  function listen(which, cb, err){
    var s = {cb:cb, err:err};
    subs[which].push(s);
    start();
    if (state.loaded) setTimeout(function(){ try { cb(which === "meta" ? docSnap("pack", state.meta) : collSnap(which)); } catch(e){ console.error(e); } }, 0);
    return function(){ subs[which] = subs[which].filter(function(x){ return x !== s; }); };
  }

  var db = {
    doc:function(path){
      var parts = String(path).split("/");
      return {
        path:path,
        onSnapshot:function(cb, err){
          if (path === "meta/pack") return listen("meta", cb, err);
          var coll = parts[0];
          return listen(coll, function(q){ var d = (q.docs || []).filter(function(x){ return x.id === parts[1]; })[0]; cb(d || docSnap(parts[1], null)); }, err);
        },
        set:function(data, opts){
          if (parts[0] !== "responses" || !parts[1]) return Promise.reject(Object.assign(new Error("read only"), {code:"invalid_argument"}));
          var body = {data:data};
          if (opts && opts.ifVersion != null) body.if_version = opts.ifVersion;
          return req("PUT", API + "/responses/" + encodeURIComponent(parts[1]), JSON.stringify(body), "application/json").then(function(j){
            state.responses[parts[1]] = {version:j.version, data:data};
            return j;
          });
        }
      };
    },
    collection:function(name){
      return {onSnapshot:function(cb, err){ return listen(name === "decisions" || name === "responses" ? name : "decisions", cb, err); }};
    }
  };

  var user = {id:function(){ return Promise.resolve("local"); }, isOwner:function(){ return Promise.resolve(true); }};

  var assets = {upload:function(file){
    return req("POST", API + "/assets", file, (file && file.type) || "application/octet-stream").then(function(j){ return {id:j.id}; });
  }};

  function anchorOf(el){
    if (!el || !el.closest) return "pack";
    var a = el.closest("[data-anchor]");
    if (a) return a.getAttribute("data-anchor");
    var card = el.closest("article.card");
    if (card && card.id) return card.id.replace(/^d-/, "");
    return "pack";
  }
  function compose(anchor, el, opts){
    /* No new UI: the browser's own prompt. A local page is not sandboxed, so it is never blocked. */
    var label = (opts && opts.label) || anchor;
    var text = window.prompt("Comment for Claude on " + label + ":");
    if (!text || !text.trim()) return Promise.resolve(null);
    return req("POST", API + "/comments", JSON.stringify({anchor:anchor, text:text.trim()}), "application/json");
  }
  /* ---------- the host's chrome: thread pins and the comment-mode toggle ---------- */
  var layer = null, pop = null, openPin = null, modeOn = false, modeBtn = null;
  var Z = "2147483000";
  function ui(tag, css, text){ var e = document.createElement(tag); if (css) e.style.cssText = css; if (text != null) e.textContent = text; return e; }
  function ensureLayer(){
    if (layer) return layer;
    layer = ui("div", "position:absolute;left:0;top:0;width:0;height:0;z-index:" + Z);
    layer.setAttribute("data-dp-host", "");
    document.body.appendChild(layer);
    modeBtn = ui("button", "position:fixed;right:16px;bottom:16px;z-index:" + Z + ";font:600 13px/1 system-ui,sans-serif;" +
      "padding:9px 12px;border-radius:999px;border:1px solid rgba(0,0,0,.2);background:#fff;color:#111;cursor:pointer;" +
      "box-shadow:0 2px 8px rgba(0,0,0,.15)", "Comment");
    modeBtn.type = "button";
    modeBtn.setAttribute("data-dp-host", "");
    modeBtn.setAttribute("aria-pressed", "false");
    modeBtn.title = "Click anywhere on a card to comment for Claude (Esc to stop)";
    modeBtn.addEventListener("click", function(e){ e.stopPropagation(); setMode(!modeOn); });
    document.body.appendChild(modeBtn);
    document.addEventListener("keydown", function(e){
      if (e.key !== "Escape") return;
      if (pop){ closePop(); } else if (modeOn){ setMode(false); }
    });
    document.addEventListener("click", function(e){ if (pop && !pop.contains(e.target) && !(e.target.closest && e.target.closest("[data-dp-pin]"))) closePop(); });
    return layer;
  }
  function setMode(on){
    modeOn = !!on;
    if (modeBtn){
      modeBtn.setAttribute("aria-pressed", String(modeOn));
      modeBtn.textContent = modeOn ? "Commenting · Esc" : "Comment";
      modeBtn.style.background = modeOn ? "#111" : "#fff";
      modeBtn.style.color = modeOn ? "#fff" : "#111";
    }
    document.documentElement.style.cursor = modeOn ? "crosshair" : "";
    if (threadHandlers && threadHandlers.mode) try { threadHandlers.mode(modeOn); } catch(e){}
  }
  function closePop(){ if (pop){ pop.remove(); pop = null; openPin = null; } }
  function fmt(t){ try { return new Date((t || 0) * 1000).toLocaleString([], {month:"short", day:"numeric", hour:"numeric", minute:"2-digit"}); } catch(e){ return ""; } }
  function showThread(c, x, y){
    closePop();
    openPin = c.id;
    pop = ui("div", "position:absolute;left:" + Math.max(8, x - 300) + "px;top:" + (y + 18) + "px;width:300px;max-width:80vw;" +
      "background:#fff;color:#111;border:1px solid rgba(0,0,0,.18);border-radius:10px;padding:12px;z-index:" + Z + ";" +
      "font:14px/1.4 system-ui,sans-serif;box-shadow:0 6px 24px rgba(0,0,0,.18)");
    pop.setAttribute("role", "dialog");
    pop.setAttribute("data-dp-host", "");
    pop.appendChild(ui("div", "font-size:12px;color:#555;margin-bottom:6px", "You · " + fmt(c.at)));
    pop.appendChild(ui("div", "white-space:pre-wrap", c.text || ""));
    (c.replies || []).forEach(function(r){
      pop.appendChild(ui("div", "font-size:12px;color:#555;margin:10px 0 4px", (r.by === "claude" ? "Claude" : "You") + " · " + fmt(r.at)));
      pop.appendChild(ui("div", "white-space:pre-wrap", r.text || ""));
    });
    if (!(c.replies || []).length) pop.appendChild(ui("div", "font-size:12px;color:#555;margin-top:10px", "Sent to Claude. A reply shows here."));
    layer.appendChild(pop);
  }
  function liftToggle(){
    /* Sit above the page's send bar when it shows, so the toggle never covers Send. */
    var bar = document.getElementById("sendbar");
    var off = bar && !bar.hidden ? bar.getBoundingClientRect().height : 0;
    if (modeBtn) modeBtn.style.bottom = (16 + off) + "px";
  }
  function placed(map){
    ensureLayer();
    liftToggle();
    [].slice.call(layer.querySelectorAll("[data-dp-pin]")).forEach(function(p){ p.remove(); });
    openThreads().forEach(function(c){
      var at = map && map[c.id];
      if (!at) return;
      var n = 1 + (c.replies || []).length;
      var pin = ui("button", "position:absolute;left:" + (at.x - 11) + "px;top:" + (at.y - 11) + "px;min-width:22px;height:22px;" +
        "padding:0 6px;border-radius:11px 11px 11px 2px;border:2px solid #fff;background:#111;color:#fff;cursor:pointer;" +
        "font:700 11px/18px system-ui,sans-serif;box-shadow:0 1px 4px rgba(0,0,0,.3)", String(n));
      pin.type = "button";
      pin.setAttribute("data-dp-pin", c.id);
      pin.setAttribute("aria-label", "Comment thread: " + (c.text || "").slice(0, 80));
      pin.addEventListener("click", function(e){
        e.stopPropagation();
        if (openPin === c.id){ closePop(); return; }
        showThread(c, at.x, at.y);
        if (threadHandlers && threadHandlers.reveal) try { threadHandlers.reveal(c.id); } catch(x){}
      });
      layer.appendChild(pin);
    });
    if (openPin){
      var c = openThreads().filter(function(x){ return x.id === openPin; })[0];
      if (c && map[c.id]) showThread(c, map[c.id].x, map[c.id].y); else closePop();
    }
  }

  var comments = {
    canSendToClaude:function(){
      /* "available" only while a Claude session would take it now; otherwise the page says it waits for the next check. */
      return req("GET", API + "/listening").then(function(j){ return j && j.listening ? "available" : "unknown"; },
                                                 function(){ return "unknown"; });
    },
    sendToClaude:function(o){
      return req("POST", API + "/send", JSON.stringify({text:(o && o.text) || "", anchor:(o && o.anchor) || ""}), "application/json")
        .then(function(j){
          /* Kept in the queue but no session to take it now: the page's own "picks these up next time" path. */
          if (j && j.delivery === "queued") throw Object.assign(new Error("no Claude session listening"), {code:"claude_unavailable"});
          return j;
        });
    },
    anchorFor:function(el){ return Promise.resolve(anchorOf(el)); },
    openComposer:function(o){ var el = o && o.element; return compose(anchorOf(el), el, null); },
    customAnchors:function(handlers){
      threadHandlers = handlers || null;
      start();
      if (document.body) ensureLayer();
      if (state.loaded) setTimeout(emitThreads, 0);
      return Promise.resolve({compose:function(anchor, el, opts){
        if (modeOn) setMode(false);  /* one comment per click, the way the host's mode ends after a pin */
        return compose(anchor, el, opts);
      }, placed:placed});
    }
  };

  /* Which Claude session takes this pack's answers: the live sessions in its folder, and the page's pick. */
  var route = {
    sessions:function(){ return req("GET", API + "/sessions"); },
    choose:function(id){ return req("POST", API + "/route", JSON.stringify({session:id || ""}), "application/json"); },
    /* which cards are on screen and which have a note drafted; the daemon holds a default while he reads */
    beat:function(o){ return req("POST", API + "/heartbeat", JSON.stringify(o || {}), "application/json"); }
  };

  var runtime = {use:function(name){
    if (name === "db") return Promise.resolve(db);
    if (name === "user") return Promise.resolve(user);
    if (name === "assets") return Promise.resolve(assets);
    if (name === "comments") return Promise.resolve(comments);
    if (name === "route") return Promise.resolve(route);
    return Promise.resolve(null);
  }};
  window.DP_RUNTIME = runtime;
  window.claude = runtime;
})();
