/* decision-pack local runtime: window.claude.use(...) for assets/pack.html, served by the local daemon.
 *
 * The daemon puts window.DP_SERVER = {token, project, base, timezone} and this file at pack.html's DP_LOCAL comment
 * marker, before the page's own script, so pack.html's start() runs unchanged. The shapes returned here are the
 * ones pack.html reads from the claude.ai Artifact runtime (lib/test_page.py holds them as the contract):
 *   use("db")       doc("meta/pack").onSnapshot, collection("decisions"|"responses").onSnapshot, doc("responses/<id>").set
 *   use("user")     id() -> "local", isOwner() -> true (the local user always owns the page)
 *   use("assets")   upload(file) -> {id}
 *   use("comments") canSendToClaude, sendToClaude, anchorFor, openComposer, customAnchors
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
    return fetch(path, {method:method, headers:h, body:body, credentials:"same-origin", cache:"no-store"}).then(function(r){
      if (r.status === 403 && !retried){
        return fetch("/api/token", {credentials:"same-origin", cache:"no-store"}).then(function(t){ return t.json(); })
          .then(function(j){ if (j && j.token) token = j.token; return req(method, path, body, ctype, true); });
      }
      return r.text().then(function(txt){
        var j = {}; try { j = txt ? JSON.parse(txt) : {}; } catch(e){}
        if (!r.ok){
          var err = new Error(j.error || ("HTTP " + r.status));
          err.code = r.status === 409 ? "invalid_argument" : (j.code || String(r.status));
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
  function emitThreads(){
    if (!threadHandlers || !threadHandlers.threads) return;
    try { threadHandlers.threads(state.comments.map(function(c){ return {id:c.id, anchor:c.anchor, text:c.text}; })); } catch(e){}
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
      if (!state.comments.some(function(c){ return c.id === data.id; })) state.comments.push(data);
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
  var comments = {
    canSendToClaude:function(){ return Promise.resolve("available"); },
    sendToClaude:function(o){
      return req("POST", API + "/send", JSON.stringify({text:(o && o.text) || "", anchor:(o && o.anchor) || ""}), "application/json");
    },
    anchorFor:function(el){ return Promise.resolve(anchorOf(el)); },
    openComposer:function(o){ var el = o && o.element; return compose(anchorOf(el), el, null); },
    customAnchors:function(handlers){
      threadHandlers = handlers || null;
      start();
      if (state.loaded) setTimeout(emitThreads, 0);
      return Promise.resolve({compose:compose, placed:function(){}});
    }
  };

  var runtime = {use:function(name){
    if (name === "db") return Promise.resolve(db);
    if (name === "user") return Promise.resolve(user);
    if (name === "assets") return Promise.resolve(assets);
    if (name === "comments") return Promise.resolve(comments);
    return Promise.resolve(null);
  }};
  window.DP_RUNTIME = runtime;
  window.claude = runtime;
})();
