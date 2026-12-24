"""Sentient NPC Engine: the "Ask the DM" page, served at /dm by each game's own web panel.

The panel's existing pages are untouched; its request handler hands /dm and /api/npc-dm/... here first
(hook marked ``npc-engine``, stamped by "Sentient NPC Engine/stamp.py"). Everything the page changes lives in the
engine's own state (npc_mind_data/state_<game>.sqlite) and can be undone from the page.
"""
from __future__ import annotations
import logging as _logging

import json
from html import escape
from typing import Any
from urllib.parse import parse_qs, urlsplit

from . import npc_mind

MAX_POST_BODY_BYTES = 1_048_576


def _send(handler: Any, status: int, ctype: str, body: bytes) -> None:
    handler.send_response(status)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)


def _json(handler: Any, payload: Any, status: int = 200) -> None:
    _send(handler, status, "application/json; charset=utf-8", json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def handle(handler: Any, method: str) -> bool:
    """True when the request was the DM page's; False leaves it to the panel."""
    parts = urlsplit(handler.path)
    path = parts.path.rstrip("/") or "/"
    if path not in {"/dm", "/journal"} and not path.startswith("/api/npc-dm/"):
        return False
    try:
        if path == "/dm":
            _send(handler, 200, "text/html; charset=utf-8", PAGE.encode("utf-8"))
            return True
        m = npc_mind.mind()
        if m is None:
            _json(handler, {"error": "The NPC engine is not running in this game's backend yet."}, 503)
            return True
        if method == "GET" and path == "/journal":
            rows = m.memory_journal()
            cards = "".join(
                f'<article><small>{escape(" · ".join(filter(None, (row["kind"], row["npc"], row["place"]))))}</small>'
                f'<p>{escape(row["text"])}</p></article>' for row in rows
            ) or '<p>Your journal is empty. Say “Make a note: …” during a conversation to add an entry.</p>'
            _send(handler, 200, "text/html; charset=utf-8", JOURNAL.format(cards=cards).encode("utf-8"))
            return True
        qs = parse_qs(parts.query)
        body: dict[str, Any] = {}
        if method == "POST":
            try:
                n = int(handler.headers.get("Content-Length", "0") or 0)
            except ValueError:
                _json(handler, {"error": "Invalid Content-Length"}, 400)
                return True
            if n < 0:
                _json(handler, {"error": "Invalid Content-Length"}, 400)
                return True
            if n > MAX_POST_BODY_BYTES:
                _json(handler, {"error": "Request body too large"}, 413)
                return True
            raw = handler.rfile.read(n) if n > 0 else b""
            body = json.loads(raw.decode("utf-8") or "{}") if raw else {}
        name = path[len("/api/npc-dm/"):]
        if method == "GET" and name == "info":
            _json(handler, {"game": m.game, "title": m.title, "ai": bool(m.ensure_llm())})
        elif method == "GET" and name == "npcs":
            _json(handler, {"npcs": m.find_npcs((qs.get("q") or [""])[0])})
        elif method == "GET" and name == "npc":
            _json(handler, m.npc_card((qs.get("sid") or [""])[0]))
        elif method == "GET" and name == "log":
            _json(handler, {"log": m.dm_log()})
        elif method == "POST" and name == "ask":
            _json(handler, m.dm_request(str(body.get("text") or ""), str(body.get("sid") or "")))
        elif method == "POST" and name == "undo":
            _json(handler, m.dm_undo(int(body.get("id") or 0)))
        elif method == "POST" and name == "remove":
            _json(handler, m.dm_remove(str(body.get("kind") or ""), int(body.get("id") or 0)))
        else:
            _json(handler, {"error": "unknown request"}, 404)
    except Exception as e:  # the page reports it; the panel keeps running
        try:
            _json(handler, {"error": str(e)}, 500)
        except Exception as _err:
            _logging.getLogger("oblivion_bridge").warning("[npc_dm_web.py:90] failed: _json(handler, {'error': str(e)}, 500): %r", _err)
            pass
    return True


JOURNAL = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Memory Journal</title>
<style>body{{background:#101113;color:#e9e0cc;font:1rem/1.5 Georgia,serif;max-width:48rem;margin:2rem auto;padding:0 1rem}}
a{{color:#e3ba70}}article{{border-top:1px solid #38332b;padding:.75rem 0}}small{{color:#d1ad72}}article p{{margin:.25rem 0}}</style>
</head><body><nav><a href="/">Control panel</a></nav><main><h1>Memory Journal</h1>{cards}</main></body></html>"""


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Ask the DM</title>
<style>
:root{--bg:#0b0c0f;--panel:#14161b;--line:#262a33;--text:#e7e4dc;--dim:#9a968c;--acc:#d9a441;--ok:#6fbf73;--bad:#d9665b}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:15px/1.45 Georgia,'Times New Roman',serif}
header{display:flex;align-items:baseline;gap:14px;padding:14px 20px;border-bottom:1px solid var(--line)}
header h1{margin:0;font-size:22px;letter-spacing:.04em;color:var(--acc)}header .sub{color:var(--dim);font-size:13px}
main{display:grid;grid-template-columns:280px 1fr 340px;gap:14px;padding:14px;height:calc(100vh - 58px)}
section{background:var(--panel);border:1px solid var(--line);border-radius:8px;overflow:auto;padding:12px}
h2{font-size:13px;text-transform:uppercase;letter-spacing:.12em;color:var(--dim);margin:14px 0 6px}h2:first-child{margin-top:0}
input,textarea{width:100%;background:#0f1115;color:var(--text);border:1px solid var(--line);border-radius:6px;padding:8px;font:inherit}
textarea{min-height:70px;resize:vertical}button{background:var(--acc);color:#1a1408;border:0;border-radius:6px;padding:7px 14px;font:600 14px Georgia,serif;cursor:pointer}
button.small{background:transparent;color:var(--dim);border:1px solid var(--line);padding:1px 7px;font-size:12px}
.npc{padding:7px 8px;border-radius:6px;cursor:pointer;display:flex;justify-content:space-between;gap:6px}
.npc:hover,.npc.sel{background:#1d2027}.npc .t{color:var(--dim);font-size:12px}.tag{font-size:11px;color:var(--acc);border:1px solid #4a3b1c;border-radius:4px;padding:0 4px}
.item{display:flex;justify-content:space-between;gap:8px;padding:5px 0;border-bottom:1px dashed #22252d}.item:last-child{border:0}
.kv{display:grid;grid-template-columns:120px 1fr;gap:4px 10px}.kv div:nth-child(odd){color:var(--dim)}
.msg{padding:8px 10px;border-radius:6px;margin:8px 0}.you{background:#1a1d24}.dm{background:#1f1a10;border-left:3px solid var(--acc)}
.chg{font-size:13px;color:var(--ok)}.undone{opacity:.45;text-decoration:line-through}.err{color:var(--bad)}
.hint{color:var(--dim);font-size:13px}.row{display:flex;gap:8px;margin-top:8px;align-items:center}
</style></head><body>
<header><h1>Ask the DM</h1><span class="sub" id="sub">Tell the world keeper what to change, in plain words. NPCs keep their own will.</span><a href="/journal" style="color:var(--acc)">Memory Journal</a></header>
<main>
<section><h2>People</h2><input id="q" placeholder="Search a name..." autocomplete="off"><div id="list"></div></section>
<section id="mid"><div id="card" class="hint">Pick someone on the left, or just ask below: "Hadvar keeps forgetting I saved him at Helgen."</div>
<h2>Ask the DM</h2><div id="chat"></div>
<textarea id="ask" placeholder="e.g. Make Nazeem less smug and more nervous. / Lydia should live at Breezehome with me. / Whiterun should know I killed the dragon at the Western Watchtower."></textarea>
<div class="row"><button id="send">Ask</button><span class="hint" id="state"></span></div></section>
<section><h2>What the DM changed</h2><div id="log" class="hint">Nothing yet.</div></section>
</main>
<script>
const $=s=>document.querySelector(s);let sel="";
const esc=s=>String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
async function api(p,b){const r=await fetch("/api/npc-dm/"+p,b?{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(b)}:{});return r.json();}
async function info(){const i=await api("info");$("#sub").textContent=i.title+" - tell the world keeper what to change, in plain words. NPCs keep their own will.";}
async function search(){const d=await api("npcs?q="+encodeURIComponent($("#q").value));
 $("#list").innerHTML=(d.npcs||[]).map(n=>`<div class="npc ${n.sid===sel?"sel":""}" data-sid="${esc(n.sid)}"><span>${esc(n.name)}<br><span class="t">${esc(n.town||n.class||"")}</span></span>${n.met?'<span class="tag">met</span>':n.modded?'<span class="tag">mod</span>':""}</div>`).join("")||'<p class="hint">Nobody found. Type a name.</p>';
 document.querySelectorAll(".npc").forEach(e=>e.onclick=()=>pick(e.dataset.sid));}
function list(title,items,kind){if(!items||!items.length)return"";return`<h2>${title}</h2>`+items.map(i=>`<div class="item"><span>${esc(i.text)}</span>${kind?`<button class="small" data-k="${kind}" data-id="${i.id}">x</button>`:""}</div>`).join("");}
async function pick(sid){sel=sid;search();const c=await api("npc?sid="+encodeURIComponent(sid));if(c.error){$("#card").innerHTML=`<p class="err">${esc(c.error)}</p>`;return;}
 const sh=c.sheet||{};const kv=[["Race / job",[c.race,c.class].filter(Boolean).join(", ")],["Lives",c.lives_at?c.lives_at+" (with you)":(c.home||"")],["Town",c.town],["World",c.world],["From",c.modded?c.plugin+" (mod)":c.plugin],
 ["Status",c.household==="household"?"part of your household":c.household==="companion"?"your companion":""],["Temperament",sh.temperament],["Speech",sh.speech],["Wants",sh.wants],["Fears",sh.fears],["Background",sh.background],["Thinks of you",sh.about_player]].filter(r=>r[1]);
 $("#card").innerHTML=`<h2>${esc(c.name)}</h2><div class="kv">${kv.map(r=>`<div>${esc(r[0])}</div><div>${esc(r[1])}</div>`).join("")}</div>`+
  list("Will never forget",c.remember,"remember")+list("Wants before agreeing",c.hooks,"hook")+list("Corrections waiting",c.corrections,"correction")+
  list("What "+esc(c.town||"the town")+" holds true",c.canon,"canon")+list("Said lately",(c.said||[]).map(t=>({text:t})),"");
 document.querySelectorAll("#card button.small").forEach(b=>b.onclick=async()=>{await api("remove",{kind:b.dataset.k,id:+b.dataset.id});pick(sel);log();});}
async function ask(){const t=$("#ask").value.trim();if(!t)return;$("#ask").value="";$("#state").textContent="The DM is thinking...";
 $("#chat").insertAdjacentHTML("beforeend",`<div class="msg you">${esc(t)}</div>`);
 const r=await api("ask",{text:t,sid:sel});$("#state").textContent="";
 $("#chat").insertAdjacentHTML("beforeend",`<div class="msg dm">${esc(r.reply||r.error||"")}${(r.changes||[]).map(c=>`<div class="chg">+ ${esc(c)}</div>`).join("")}${r.change_id&&(r.changes||[]).length?`<div class="row"><button class="small" data-u="${r.change_id}">Undo</button></div>`:""}</div>`);
 document.querySelectorAll("#chat button[data-u]").forEach(b=>b.onclick=async()=>{await api("undo",{id:+b.dataset.u});b.parentNode.parentNode.classList.add("undone");b.remove();if(sel)pick(sel);log();});
 if(r.sid&&!sel){sel=r.sid;} if(sel)pick(sel);log();}
async function log(){const d=await api("log");$("#log").innerHTML=(d.log||[]).map(l=>`<div class="msg ${l.undone?"undone":""}"><div class="hint">${new Date(l.t*1000).toLocaleString()}</div>${esc(l.request)}${(l.changes||[]).map(c=>`<div class="chg">+ ${esc(c)}</div>`).join("")}</div>`).join("")||"Nothing yet.";}
$("#q").oninput=()=>{clearTimeout(window._t);window._t=setTimeout(search,200)};$("#send").onclick=ask;
$("#ask").onkeydown=e=>{if(e.key==="Enter"&&(e.ctrlKey||e.metaKey))ask();};
info();search();log();
</script></body></html>
"""
