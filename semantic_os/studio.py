"""The studio: a local web app for designing, building and rolling back a Semantic OS project.

    sos studio            # opens http://127.0.0.1:8770

Listens on localhost only. Every write request must carry the per-run token embedded in the
page, so other websites cannot drive it.
"""
from __future__ import annotations

import json
import secrets
import threading
import traceback
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from semantic_os.design import DesignError
from semantic_os.workspace import Project, WorkspaceError

TOKEN = secrets.token_urlsafe(16)


def serve(project: Project, port: int = 8770, open_browser: bool = True) -> None:
    handler = type("Handler", (_Handler,), {"project": project})
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    url = f"http://127.0.0.1:{port}/"
    print(f"Semantic OS studio for {project.root.name}: {url}  (Ctrl+C to stop)")
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


class _Handler(BaseHTTPRequestHandler):
    project: Project

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 — quiet
        return

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/":
            self._send(HTTPStatus.OK, _PAGE.replace("__TOKEN__", TOKEN), "text/html; charset=utf-8")
        elif path == "/api/state":
            self._json(self.project.snapshot())
        elif path.startswith("/version/"):
            parts = path.strip("/").split("/")  # version/<n>/receipt/<flow>
            if len(parts) == 4 and parts[0] == "version" and parts[1].isdigit() and parts[2] == "receipt":
                file = _receipt_file(self.project.state / "versions" / f"{int(parts[1]):04d}", unquote(parts[3]))
                if file.exists():
                    self._send(HTTPStatus.OK, file.read_text(), "text/html; charset=utf-8")
                    return
            self._send(HTTPStatus.NOT_FOUND, "No receipt was kept for that version.", "text/plain")
        elif path.startswith("/receipt/"):
            flow = unquote(path.removeprefix("/receipt/")).strip("/")
            file = _receipt_file(self.project.state / "receipts", flow)
            if file.exists():
                self._send(HTTPStatus.OK, file.read_text(), "text/html; charset=utf-8")
            else:
                self._send(HTTPStatus.NOT_FOUND, "No receipt yet: run a check or a build.", "text/plain")
        else:
            self._send(HTTPStatus.NOT_FOUND, "not found", "text/plain")

    def do_POST(self) -> None:  # noqa: N802
        if self.headers.get("X-SOS-Token") != TOKEN:
            self._send(HTTPStatus.FORBIDDEN, "missing token", "text/plain")
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        parts = urlparse(self.path).path.strip("/").split("/")
        p = self.project
        try:
            match parts:
                case ["api", "flows"]:
                    result: Any = {"flow": p.new_flow(body["name"])}
                case ["api", "flow", flow, "text"]:
                    p.save_draft(flow, body["text"], note="edit text")
                    result = {"changes": p.changes(flow)}
                case ["api", "flow", flow, "edit"]:
                    op = body.pop("op")
                    result = {"changes": p.edit(flow, op, **body)}
                case ["api", "flow", flow, "ask"]:
                    result = p.ask(flow, body["instruction"])
                case ["api", "flow", flow, "undo"]:
                    result = {"undone": p.undo(flow)}
                case ["api", "flow", flow, "discard"]:
                    p.discard_draft(flow)
                    result = {}
                case ["api", "flow", flow, "check"]:
                    result = p.check(flow)
                case ["api", "build"]:
                    result = {"build": vars(p.start_build(body.get("mode")))}
                case ["api", "build", "check"]:
                    threading.Thread(target=p.finish_build, daemon=True).start()
                    result = {}
                case ["api", "approve"]:
                    result = {"version": p.approve(note=str(body.get("note") or ""), via="studio",
                                                   include_other=bool(body.get("include_other"))).number}
                case ["api", "reject"]:
                    result = {"build": vars(p.reject())}
                case ["api", "plan"]:
                    result = {"plan": p.start_plan(str(body.get("mode") or "mixed"), agent=body.get("agent"))}
                case ["api", "plan", "check"]:
                    result = {"plan": p.finish_plan()}
                case ["api", "answer"]:
                    result = p.answer(str(body["ref"]), choice=body.get("choice"), reject=bool(body.get("reject")),
                                      agent_decides=bool(body.get("agent")))
                case ["api", "keep"]:
                    result = p.keep(str(body["ref"]))
                case ["api", "decide"]:
                    result = p.decide(str(body["flow"]), str(body["topic"]), str(body["choice"]), step=body.get("step") or None)
                case ["api", "rollback"]:
                    result = {"version": p.rollback(int(body["version"]), force=bool(body.get("force"))).number}
                case _:
                    self._json({"error": "unknown request"}, HTTPStatus.NOT_FOUND)
                    return
        except (WorkspaceError, DesignError, KeyError) as exc:
            self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        except Exception as exc:  # noqa: BLE001 — show unexpected errors in the UI
            traceback.print_exc()
            self._json({"error": f"{type(exc).__name__}: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        self._json(result)

    def _json(self, data: Any, status: HTTPStatus = HTTPStatus.OK) -> None:
        self._send(status, json.dumps(data, default=str), "application/json")

    def _send(self, status: HTTPStatus, body: str, content_type: str) -> None:
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)


def _receipt_file(folder: Path, name: str) -> Path:
    """receipt.html of a flow, or the page of one of its inner layers (layer-<flow>.<box>.html, linked from it)."""
    name = Path(name).name
    if name.startswith("layer-") and name.endswith(".html"):
        return folder / name.removeprefix("layer-").split(".")[0] / name
    return folder / name / "receipt.html"


_PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Semantic OS Studio</title>
<style>
:root{--bg:#f6f6f4;--fg:#1b1b1a;--muted:#6b6b66;--card:#fff;--line:#e2e1dc;--accent:#2f5bd3;--accent-fg:#fff;
--add:#1e8449;--rem:#c0392b;--chg:#b9770e;--soft:#f0efe9}
@media (prefers-color-scheme:dark){:root{--bg:#151514;--fg:#ecebe6;--muted:#9a9993;--card:#1e1e1c;--line:#33322f;--accent:#7c9cff;--accent-fg:#0b0b0b;--soft:#262624}}
*{box-sizing:border-box} body{margin:0;font:14px/1.45 system-ui,-apple-system,sans-serif;background:var(--bg);color:var(--fg)}
header{display:flex;align-items:center;gap:16px;padding:10px 20px;border-bottom:1px solid var(--line);background:var(--card);flex-wrap:wrap}
header h1{font-size:15px;margin:0;font-weight:600} header .proj{color:var(--muted)}
.tabs{display:flex;gap:4px;flex-wrap:wrap} .tab{padding:4px 10px;border-radius:6px;cursor:pointer;border:1px solid transparent}
.tab.on{background:var(--soft);border-color:var(--line);font-weight:600}
.pill{margin-left:auto;padding:3px 10px;border-radius:12px;font-size:12px;border:1px solid var(--line)}
.pill.ok{color:var(--add);border-color:var(--add)} .pill.warn{color:var(--chg);border-color:var(--chg)} .pill.bad{color:var(--rem);border-color:var(--rem)}
main{display:grid;grid-template-columns:minmax(0,1.6fr) minmax(320px,1fr);gap:16px;padding:16px 20px;max-width:1500px;margin:0 auto}
@media (max-width:950px){main{grid-template-columns:1fr;padding:12px 16px}}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin-bottom:16px}
.card h2{font-size:13px;text-transform:uppercase;letter-spacing:.04em;color:var(--muted);margin:0 0 10px;font-weight:600}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
button,select,input,textarea{font:inherit;color:inherit}
button{padding:6px 12px;border-radius:7px;border:1px solid var(--line);background:var(--card);cursor:pointer}
button:hover{background:var(--soft)} button.primary{background:var(--accent);color:var(--accent-fg);border-color:var(--accent)}
button.danger{color:var(--rem)} button:disabled{opacity:.5;cursor:default}
input,select,textarea{padding:6px 9px;border-radius:7px;border:1px solid var(--line);background:var(--bg);min-width:0}
input.grow{flex:1} textarea{width:100%;font:12px/1.5 ui-monospace,Menlo,monospace;min-height:260px}
.diagram{min-height:240px;overflow:auto;padding:8px 0} .diagram svg{max-width:100%;height:auto}
.diagram .node{cursor:pointer} .diagram .node.sel rect,.diagram .node.sel polygon{stroke:var(--accent)!important;stroke-width:3px!important}
.legend{display:flex;gap:12px;flex-wrap:wrap;font-size:12px;color:var(--muted)} .sw{display:inline-block;width:12px;height:12px;border-radius:3px;vertical-align:-2px;margin-right:4px;border:2px solid}
.changes{list-style:none;padding:0;margin:0 0 10px} .changes li{padding:3px 0;border-bottom:1px dashed var(--line)}
.changes li:last-child{border:none} .m{display:inline-block;width:16px;font-weight:700}
.m.add{color:var(--add)} .m.rem{color:var(--rem)} .m.chg{color:var(--chg)}
.muted{color:var(--muted)} .small{font-size:12px} code{font:12px ui-monospace,Menlo,monospace;background:var(--soft);padding:1px 5px;border-radius:4px}
pre.log{max-height:240px;overflow:auto;background:var(--bg);border:1px solid var(--line);border-radius:7px;padding:8px;font:11.5px/1.45 ui-monospace,Menlo,monospace;white-space:pre-wrap;margin:8px 0 0}
.rules{padding-left:0;list-style:none;margin:6px 0} .rules li{display:flex;gap:6px;align-items:flex-start;padding:3px 0}
.rules li span{flex:1} .x{border:none;background:none;color:var(--muted);padding:0 4px} .x:hover{color:var(--rem);background:none}
.verdict{display:inline-block;padding:1px 8px;border-radius:10px;font-size:12px;border:1px solid var(--line)}
.v-tested{color:var(--add);border-color:var(--add)} .v-failed,.v-undeclared{color:var(--rem);border-color:var(--rem)} .v-observed{color:var(--chg);border-color:var(--chg)}
.problems{margin:6px 0;padding-left:18px;color:var(--rem)} .toast{position:fixed;bottom:16px;left:50%;transform:translateX(-50%);background:var(--fg);color:var(--bg);padding:8px 14px;border-radius:8px;max-width:90vw;display:none;z-index:9}
.versions{list-style:none;padding:0;margin:0} .versions li{display:flex;gap:8px;align-items:baseline;padding:6px 0;border-bottom:1px solid var(--line)}
.versions li:last-child{border:none} .versions .grow{flex:1;min-width:0} .seg{display:inline-flex;border:1px solid var(--line);border-radius:7px;overflow:hidden}
.seg button{border:none;border-radius:0} .seg button.on{background:var(--soft);font-weight:600}
.empty{padding:30px;text-align:center;color:var(--muted)}
.crumbs{margin:8px 0 0;color:var(--muted)} .crumbs a{cursor:pointer;color:var(--accent)}
.o{display:inline-block;padding:0 7px;border-radius:9px;font-size:11.5px;border:1.5px solid}
.o-stated{color:#2f5bd3;border-color:#2f5bd3} .o-filled{color:#1e8449;border-color:#1e8449} .o-assumed{color:#b9770e;border-color:#b9770e} .o-open{color:#8e44ad;border-color:#8e44ad;border-style:dashed}
.q{border:1px dashed #8e44ad;border-radius:8px;padding:8px 10px;margin:8px 0} .q .opts{display:flex;gap:6px;flex-wrap:wrap;margin:6px 0}
.dec{display:flex;gap:6px;align-items:baseline;padding:2px 0} .dec span.t{flex:1}
</style></head><body>
<header><h1>Semantic OS <span class="proj" id="proj"></span></h1><div class="tabs" id="tabs"></div><span class="pill" id="pill"></span></header>
<main>
<div>
  <section class="card">
    <div class="row" style="justify-content:space-between">
      <div class="seg" id="viewseg"><button data-v="draft" class="on">Design</button><button data-v="origin" title="Who decided each part: you, or the agent">Who decided</button><button data-v="check">Last check</button><button data-v="text">Text</button></div>
      <div class="legend" id="legend"></div>
    </div>
    <div class="crumbs small" id="crumbs"></div>
    <div class="diagram" id="diagram"></div>
    <textarea id="text" style="display:none"></textarea>
    <div class="row" id="textbar" style="display:none;margin-top:8px"><button class="primary" id="savetext">Save text</button><span class="muted small">Mermaid flowchart. Rules: <code>%% rule step_id: …</code></span></div>
  </section>
  <section class="card">
    <h2>Change the design</h2>
    <div class="row"><input class="grow" id="ask" placeholder="Describe a change, e.g. “add a fraud check before approving, and send risky ones to manual review”"><button class="primary" id="askbtn">Apply</button></div>
    <div class="muted small" id="asknote" style="margin-top:6px">Changes go into the draft. Nothing is built until you press Build.</div>
  </section>
</div>
<div>
  <section class="card" id="questions" style="display:none"></section>
  <section class="card" id="changescard"></section>
  <section class="card" id="inspector"></section>
  <section class="card" id="buildcard"></section>
  <section class="card"><h2>Versions</h2><ul class="versions" id="versions"></ul></section>
</div>
</main>
<div class="toast" id="toast"></div>
<script src="https://cdn.jsdelivr.net/npm/mermaid@10.9.1/dist/mermaid.min.js"></script>
<script>
const TOKEN = "__TOKEN__";
let S = null, flow = null, path = null, view = "draft", selected = null, busy = false, renderSeq = 0;
const $ = id => document.getElementById(id);
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const mark = c => c.startsWith("Add") ? ["add","+"] : c.startsWith("Remove") ? ["rem","−"] : ["chg","~"];
function toast(msg, ms=4000){ const t=$("toast"); t.textContent=msg; t.style.display="block"; clearTimeout(t._h); t._h=setTimeout(()=>t.style.display="none", ms); }

async function api(path, body){
  const r = await fetch(path, {method:"POST", headers:{"Content-Type":"application/json","X-SOS-Token":TOKEN}, body:JSON.stringify(body||{})});
  const data = await r.json().catch(()=>({error:r.statusText}));
  if(!r.ok) throw new Error(data.error || r.statusText);
  return data;
}
async function act(fn, ok){ if(busy) return; busy=true; document.body.style.cursor="progress";
  try{ const res = await fn(); if(ok) toast(typeof ok==="function"? ok(res): ok); }
  catch(e){ toast(e.message, 7000); } finally{ busy=false; document.body.style.cursor=""; await load(true); } }

let lastState = "", mode = null;
async function load(force){
  const text = await (await fetch("/api/state")).text();
  if(text === lastState && !force) return;  // redraw only when something changed, so buttons stay put
  lastState = text; S = JSON.parse(text);
  if(!flow || !S.flows.find(f=>f.name===flow)) flow = S.flows[0]?.name || null;
  if(!path || !F()) path = flow;
  render();
}
const TOP = () => S.flows.find(f=>f.name===flow);
// F(): the design on screen — your flow, or the inner layer of one of its boxes
const F = () => { const t = TOP(); if(!t) return null; return t.name===path ? t : (t.layers||[]).find(l=>l.name===path) || null; };
const ORIGIN = {stated:"you", filled:"agent", assumed:"agent assumed", open:"open question"};
const originChip = o => `<span class="o o-${esc(o)}" title="${esc({stated:"you said this",filled:"the agent filled this in (an implementation detail)",assumed:"the agent guessed this, and it changes behavior",open:"waiting for your answer"}[o]||"")}">${esc(ORIGIN[o]||o)}</span>`;
function openLayer(name){ path = name; selected = null; render(); }
const receiptHref = f => f.layer ? `/receipt/layer-${encodeURIComponent(f.name)}.html` : `/receipt/${encodeURIComponent(f.name)}`;

function render(){
  $("proj").textContent = "· " + S.name;
  $("tabs").innerHTML = S.flows.map(f=>`<span class="tab ${f.name===flow?"on":""}" data-f="${esc(f.name)}">${esc(f.name)}${f.changes.length||(f.layers||[]).some(l=>l.changes.length)?` <span class="m chg">•</span>`:""}</span>`).join("")
    + `<span class="tab" id="newflow" title="Add a flow">＋ flow</span>`;
  document.querySelectorAll(".tab[data-f]").forEach(t=>t.onclick=()=>{flow=t.dataset.f; path=flow; selected=null; render();});
  $("newflow").onclick=()=>{ const n=prompt("Name of the new flow (e.g. checkout)"); if(n) act(()=>api("/api/flows",{name:n}).then(r=>{flow=r.flow;}), "Flow added"); };
  const f = F(); const b = S.build; const pill = $("pill");
  const pending = S.flows.reduce((n,x)=>n+x.changes.length+(x.layers||[]).reduce((m,l)=>m+l.changes.length,0),0);
  if(["running","checking"].includes(b.status)){ pill.className="pill warn"; pill.textContent = b.status==="checking" ? "Checking…" : `Building (round ${b.round})…`; }
  else if(b.status==="waiting_for_agent"){ pill.className="pill warn"; pill.textContent="Waiting for your agent"; }
  else if(b.status==="ready"){ pill.className="pill ok"; pill.textContent="Checks pass · waiting for your approval"; }
  else if(b.status==="failed" || b.status==="error"){ pill.className="pill bad"; pill.textContent = b.status==="error" ? "Build error" : "Checks failed"; }
  else if(pending){ pill.className="pill warn"; pill.textContent = `${pending} unbuilt change${pending>1?"s":""}`; }
  else if(S.versions.length){ const v=S.versions[0]; const ok=Object.values(v.receipts).every(r=>r.passed); pill.className="pill "+(ok?"ok":"bad"); pill.textContent=`Built v${v.number}`; }
  else { pill.className="pill"; pill.textContent="Not built yet"; }
  renderQuestions(); renderChanges(); renderInspector(); renderBuild(); renderVersions(); renderCrumbs(); renderDiagram();
}

function renderDiagram(){
  const f = F(); const d = $("diagram");
  document.querySelectorAll("#viewseg button").forEach(b=>b.classList.toggle("on", b.dataset.v===view));
  $("text").style.display = view==="text" ? "" : "none"; $("textbar").style.display = view==="text" ? "" : "none";
  d.style.display = view==="text" ? "none" : "";
  if(!f){ d.innerHTML = `<div class="empty">No flows yet. Use “＋ flow”.</div>`; return; }
  if(view==="text"){ if(document.activeElement!==$("text")) $("text").value = f.text; return; }
  if(!f.error && !f.steps.length){ $("legend").innerHTML=""; d.innerHTML = `<div class="empty">This flow has no steps yet.<br>Add the first one on the right, or describe the flow below (e.g. “receive a refund request, check it for fraud, then approve it or send it to review”).</div>`; return; }
  if(f.error){ d.innerHTML = `<div class="empty">This design has an error:<br><code>${esc(f.error)}</code><br>Fix it in Text view or press Undo.</div>`; return; }
  let src, legend;
  if(view==="origin"){
    const cls = {stated:"fill:#e4ecff,stroke:#2f5bd3,stroke-width:2px,color:#000", filled:"fill:#dff5e3,stroke:#1e8449,stroke-width:2px,color:#000",
      assumed:"fill:#fff1d6,stroke:#b9770e,stroke-width:2px,color:#000", open:"fill:#f3e6fa,stroke:#8e44ad,stroke-width:2px,stroke-dasharray:5 3,color:#000"};
    src = f.text.split("\n").filter(l=>!l.trim().startsWith("%%")).join("\n") + "\n" + Object.entries(cls).map(([k,v])=>`    classDef ${k} ${v}`).join("\n") + "\n";
    for(const s of f.steps){ const open = s.decisions.some(d=>d.origin==="open"); const assumed = s.decisions.some(d=>d.origin==="assumed");
      src += `    class ${s.id} ${open?"open":(s.origin==="stated"&&assumed)?"assumed":s.origin}\n`; }
    const withInner = f.steps.filter(s=>s.inner);
    if(withInner.length) src += `    classDef inner stroke-width:4px\n    class ${withInner.map(s=>s.id).join(",")} inner\n`;
    legend = [["#2f5bd3","you"],["#1e8449","agent filled"],["#b9770e","agent assumed"],["#8e44ad","open question"]].map(([c,l])=>`<span><span class="sw" style="border-color:${c}"></span>${l}</span>`).join("")
      + (withInner.length?`<span>thick border: has an inner layer (double-click to open)</span>`:"");
  } else if(view==="draft"){
    src = f.diagram;
    legend = !f.built ? `<span>Nothing built yet: everything here is draft.</span>`
      : f.changes.length ? [["var(--add)","new"],["var(--chg)","changed"],["var(--rem)","removed"]].map(([c,l])=>`<span><span class="sw" style="border-color:${c}"></span>${l} (not built yet)</span>`).join("")
      : `<span>Matches what is built.</span>`;
  } else {
    const chk = f.check; const cls = {tested:"fill:#dff5e3,stroke:#1e8449,stroke-width:2px,color:#000", unchecked:"fill:#f1f1ef,stroke:#8a8a85,color:#000",
      failed:"fill:#fde2e1,stroke:#c0392b,stroke-width:2px,color:#000", not_run:"fill:#fff4d6,stroke:#b9770e,stroke-dasharray:4 3,color:#000", not_annotated:"fill:#fff4d6,stroke:#b9770e,stroke-dasharray:4 3,color:#000"};
    src = f.text.split("\n").filter(l=>!l.trim().startsWith("%%")).join("\n") + "\n" + Object.entries(cls).map(([k,v])=>`    classDef ${k} ${v}`).join("\n") + "\n";
    if(chk) for(const n of chk.nodes){ const local = n.id.slice(f.name.length+1); if(local && f.steps.find(s=>s.id===local)) src += `    class ${local} ${n.verdict.replace(" ","_")}\n`; }
    legend = chk ? [["#1e8449","tested"],["#8a8a85","unchecked"],["#c0392b","failed"],["#b9770e","not run / no code"]].map(([c,l])=>`<span><span class="sw" style="border-color:${c}"></span>${l}</span>`).join("")
      + `<span>${esc(chk.summary)} · <a href="${receiptHref(f)}" target="_blank">full receipt</a></span>` : `<span>Not checked yet.</span>`;
  }
  $("legend").innerHTML = legend;
  const seq = ++renderSeq;
  mermaid.render("m"+seq, src).then(({svg})=>{
    if(seq!==renderSeq) return; d.innerHTML = svg;
    d.querySelectorAll(".node").forEach(el=>{ const m = el.id.match(/flowchart-(.+)-\d+$/); if(!m) return;
      if(m[1]===selected) el.classList.add("sel");
      const step = f.steps.find(s=>s.id===m[1]);
      if(step?.inner) el.setAttribute("title", `Double-click to open how “${step.label}” works inside (${step.inside})`);
      // a click selects after a short pause, so a double-click (open the inner layer) isn't lost to the redraw
      el.onclick = ()=>{ if(!step) return; clearTimeout(window._clickT);
        window._clickT = setTimeout(()=>{ selected = selected===m[1]? null : m[1]; render(); }, step.inner ? 250 : 0); };
      el.ondblclick = ()=>{ clearTimeout(window._clickT); if(step?.inner) openLayer(step.inner); }; });
  }).catch(e=>{ d.innerHTML = `<div class="empty">Could not draw: ${esc(e.message||e)}</div>`; });
}

function renderCrumbs(){
  const t = TOP(), f = F(), c = $("crumbs"); if(!t || !f){ c.innerHTML=""; return; }
  const parts = [t.name]; if(f.layer) parts.push(...f.name.slice(t.name.length+1).split("."));
  c.innerHTML = parts.map((p,i)=>{ const name = [t.name, ...parts.slice(1, i+1)].join("."); const entry = i===0 ? t : t.layers.find(l=>l.name===name);
      const label = i===0 ? `${esc(t.name)} <span class="muted">(your design)</span>` : esc(entry?.box || p);
      return i===parts.length-1 ? `<b>${label}</b>` : `<a data-p="${esc(name)}">${label}</a>`; }).join(" › ")
    + (f.layer ? ` <span class="muted">· inner layer: ${esc(f.summary)}</span>` : (t.layers?.length ? ` <span class="muted">· ${t.layers.length} box${t.layers.length>1?"es have":" has"} an inner layer; use “Who decided”, then double-click a thick box</span>` : ""));
  c.querySelectorAll("a[data-p]").forEach(a=>a.onclick=()=>openLayer(a.dataset.p));
}

function renderQuestions(){
  const card = $("questions"), qs = S.questions || [];
  card.style.display = qs.length ? "" : "none"; if(!qs.length){ card.innerHTML=""; return; }
  card.innerHTML = `<h2>${qs.length} question${qs.length>1?"s":""} for you</h2>
    <div class="small muted">The agent found gaps your design doesn't settle. Nothing is built until they are answered.</div>`
    + qs.map((q,i)=>`<div class="q"><div><b>${esc(q.where)}:</b> ${esc(q.topic)}?</div>
      <div class="opts">${q.options.map((o,j)=>`<button data-q="${i}" data-o="${j}" ${o===q.choice?'class="primary" title="the agent\'s proposal"':""}>${esc(o)}</button>`).join("")}</div>
      <div class="row"><input class="grow" id="qown${i}" placeholder="…or say it in your own words"><button data-own="${i}">Use mine</button></div>
      <div class="row small" style="margin-top:4px"><button data-agent="${i}" ${q.choice||q.options.length?"":"disabled"}>Let the agent decide</button><button data-rej="${i}" ${q.choice?"":"disabled"}>None of these</button></div></div>`).join("");
  const ans = (i, body, ok) => act(()=>api("/api/answer", {ref: qs[i].id, ...body}), ok);
  card.querySelectorAll("button[data-o]").forEach(b=>b.onclick=()=>ans(+b.dataset.q, {choice: qs[+b.dataset.q].options[+b.dataset.o]}, "Answered: it is now yours"));
  card.querySelectorAll("button[data-own]").forEach(b=>b.onclick=()=>{ const v=$("qown"+b.dataset.own).value.trim(); if(v) ans(+b.dataset.own, {choice:v}, "Answered in your words"); });
  card.querySelectorAll("button[data-agent]").forEach(b=>b.onclick=()=>ans(+b.dataset.agent, {agent:true}, "Left to the agent"));
  card.querySelectorAll("button[data-rej]").forEach(b=>b.onclick=()=>ans(+b.dataset.rej, {reject:true}, "Rejected: the next plan must propose something else"));
}

function planControls(){
  const pl = S.plan || {}; const modes = S.plan_modes || {};
  const waiting = pl.status==="waiting_for_agent", running = pl.status==="running";
  return `<h3 style="font-size:13px;margin:14px 0 4px">Fill in the lower layers</h3>
    <div class="small muted">The agent works out how each box works (inner steps, storage, libraries, error handling) without writing code. You see what it filled in, and answer what it can't decide.</div>
    <div class="row" style="margin-top:6px"><select id="pmode">${Object.entries(modes).map(([k,v])=>`<option value="${k}" title="${esc(v)}">${{ask:"Ask me everything",mixed:"Ask me about behavior",auto:"Decide everything"}[k]||k}</option>`).join("")}</select>
      <button id="planbtn" ${running||waiting?"disabled":""}>Plan</button>
      ${waiting?`<button class="primary" id="plancheck">Check the plan</button>`:""}</div>
    ${pl.message?`<div class="small" style="margin-top:4px">${esc(pl.message)}</div>`:""}
    ${waiting?`<div class="small">In your Claude Code session, say: <code>Follow .semantic-os/plan/brief.md</code></div>`:""}
    ${(pl.notes||[]).length?`<ul class="problems small" style="color:var(--chg)">${pl.notes.map(n=>`<li>⚠ ${esc(n)}</li>`).join("")}</ul>`:""}`;
}

function renderChanges(){
  const f = F(); const c = $("changescard"); if(!f){ c.innerHTML=""; return; }
  const b = S.build; const running = ["running","checking"].includes(b.status);
  const list = f.changes.length ? `<ul class="changes">${f.changes.map(x=>{const [k,s]=mark(x); return `<li><span class="m ${k}">${s}</span>${esc(x)}</li>`;}).join("")}</ul>`
    : `<p class="muted">${f.built ? "The draft matches what is built." : "Empty draft."}</p>`;
  const others = [...S.flows, ...S.flows.flatMap(x=>x.layers||[])].filter(x=>x.name!==path && x.changes.length).map(x=>x.layer?`${x.box} (inner)`:x.name);
  c.innerHTML = `<h2>Not built yet${f.changes.length?` (${f.changes.length})`:""}</h2>${list}
    ${others.length?`<p class="small muted">Other flows with changes: ${others.map(esc).join(", ")}. A build includes them.</p>`:""}
    <div class="row">
      <button class="primary" id="buildbtn" ${running?"disabled":""}>${S.versions.length?"Build changes":"Build it"}</button>
      <select id="mode" title="Who writes the code"><option value="claude">with Claude Code</option><option value="codex">with Codex</option><option value="handoff">hand off to my agent</option></select>
      <button id="undo">Undo edit</button>
      ${f.built && f.changes.length?`<button class="danger" id="discard">Discard draft</button>`:""}
    </div>${planControls()}`;
  $("pmode").value = S.plan?.mode || "mixed";
  $("planbtn").onclick = ()=>act(()=>api("/api/plan",{mode:$("pmode").value, agent:$("mode").value}), r=>r.plan.status==="waiting_for_agent"?"Plan brief written: hand it to your agent":"Planning…");
  if($("plancheck")) $("plancheck").onclick = ()=>act(()=>api("/api/plan/check"), r=>r.plan.message);
  $("mode").value = mode || S.config.agent || "claude";
  $("mode").onchange = e => { mode = e.target.value; };
  $("buildbtn").onclick = ()=>{ const pend = S.flows.some(x=>x.changes.length);
    if(!pend && !confirm("The design has no unbuilt changes. Rebuild anyway (e.g. to fix failing checks)?")) return;
    act(()=>api("/api/build",{mode:$("mode").value}), "Build started"); };
  $("undo").onclick = ()=>act(()=>api(`/api/flow/${path}/undo`), r=>`Undid: ${r.undone}`);
  if($("discard")) $("discard").onclick = ()=>{ if(confirm("Drop every unbuilt change in this design?")) act(()=>api(`/api/flow/${path}/discard`), "Draft discarded"); };
}

function stepOptions(exclude){ return F().steps.filter(s=>s.id!==exclude).map(s=>`<option value="${esc(s.id)}">${esc(s.label)}</option>`).join(""); }

function renderInspector(){
  const f = F(); const box = $("inspector"); if(!f || f.error){ box.innerHTML=""; return; }
  const edit = (body, ok) => act(()=>api(`/api/flow/${path}/edit`, body), ok);
  const chk = f.check;
  const decisionList = (items, step) => `<h3 style="font-size:13px;margin:12px 0 4px">Decisions</h3>
    ${items.length?items.map(d=>`<div class="dec small"><span class="t">${esc(d.topic)} = <b>${esc(d.choice||"?")}</b></span>${originChip(d.origin)}${["filled","assumed"].includes(d.origin)?`<button class="x" data-keep="${esc(d.id)}" title="Make it yours: later plans won't change it">keep</button>`:""}</div>`).join("")
      : `<div class="small muted">None recorded.</div>`}
    <div class="row" style="margin-top:4px"><input class="grow" id="dnew" placeholder="State one yourself, e.g. storage = Postgres"><button id="dadd">State</button></div>`;
  const wireDecisions = step => {
    box.querySelectorAll("button[data-keep]").forEach(b=>b.onclick=()=>act(()=>api("/api/keep",{ref:b.dataset.keep}), "It is yours now"));
    $("dadd").onclick = ()=>{ const v=$("dnew").value; const i=v.indexOf("="); if(i<1) return toast("Write it as: topic = choice");
      act(()=>api("/api/decide",{flow:path, step, topic:v.slice(0,i).trim(), choice:v.slice(i+1).trim()}), "Stated"); };
  };
  if(!selected){
    box.innerHTML = `<h2>${f.layer?`Inside “${esc(f.box)}”`:`Flow “${esc(f.name)}”`}</h2>
      <div class="small muted">${f.layer?`How the agent filled in this box (${esc(f.summary)}). It is checked like your own design. Click a step to see or change it.`:"Click a step in the diagram to edit it."}</div>
      ${decisionList(f.flow_decisions)}
      <h3 style="font-size:13px;margin:12px 0 4px">Rules for the whole flow</h3>
      <ul class="rules">${f.flow_rules.map(r=>`<li><span>${esc(r)}</span><button class="x" data-r="${esc(r)}" title="Remove rule">✕</button></li>`).join("") || `<li class="muted small">None yet.</li>`}</ul>
      <div class="row"><input class="grow" id="frule" placeholder="e.g. every request gets exactly one decision"><button id="fruleadd">Add rule</button></div>
      <h3 style="font-size:13px;margin:14px 0 4px">Add a step</h3>
      <div class="row"><input class="grow" id="nlabel" placeholder="Step name, e.g. Notify customer"></div>
      <div class="row" style="margin-top:6px"><span class="small muted">after</span><select id="nafter"><option value="">(nothing)</option>${stepOptions()}</select>
        <label class="small"><input type="checkbox" id="ndec"> decision</label><button id="nadd">Add step</button></div>`;
    box.querySelectorAll(".x[data-r]").forEach(x=>x.onclick=()=>edit({op:"remove_rule", text:x.dataset.r}, "Rule removed"));
    $("fruleadd").onclick = ()=>{ const t=$("frule").value.trim(); if(t) edit({op:"add_rule", text:t}, "Rule added"); };
    $("nadd").onclick = ()=>{ const l=$("nlabel").value.trim(); if(!l) return toast("Give the step a name");
      edit({op:"add_step", label:l, after:$("nafter").value, decision:$("ndec").checked}, "Step added"); };
    wireDecisions(null);
    return;
  }
  const s = f.steps.find(x=>x.id===selected); if(!s){ selected=null; return renderInspector(); }
  const node = chk?.nodes.find(n=>n.id===`${f.name}.${s.id}`);
  const label = id => (f.steps.find(x=>x.id===id)||{label:id}).label;
  box.innerHTML = `<h2>Step</h2>
    <div class="row"><input class="grow" id="slabel" value="${esc(s.label)}"><button id="srename">Rename</button></div>
    <div class="small muted" style="margin-top:4px">${originChip(s.origin)} · id <code>${esc(s.id)}</code> · code annotates it as <code>@node("${esc(f.name)}.${esc(s.id)}")</code></div>
    ${s.inner?`<div class="row" style="margin-top:8px"><button class="primary" id="sinner">Open inner layer ↓</button><span class="small muted">${esc(s.inside)}</span></div>`:""}
    ${decisionList(s.decisions)}
    ${node?`<div style="margin-top:10px">Last check: <span class="verdict v-${esc(node.verdict.replace(" ","_"))}">${esc(node.verdict)}</span> <span class="small muted">${node.runs} runs${node.location.length?" · "+esc(node.location.join(", ")):""}</span>
      ${node.problems.length?`<ul class="problems small">${node.problems.map(p=>`<li>${esc(p)}</li>`).join("")}</ul>`:""}
      ${node.warnings?.length?`<ul class="problems small" style="color:var(--chg)">${node.warnings.map(p=>`<li>⚠ ${esc(p)}</li>`).join("")}</ul>`:""}
      ${node.notes?.length?`<ul class="small muted" style="padding-left:18px">${node.notes.map(p=>`<li>ℹ ${esc(p)}</li>`).join("")}</ul>`:""}</div>`:""}
    <h3 style="font-size:13px;margin:12px 0 4px">Rules</h3>
    <ul class="rules">${s.rules.map(r=>{ const res = node?.rules.find(x=>x.text.toLowerCase()===r.toLowerCase());
        const st = res ? (res.failed?`<span class="m rem">✗</span>`: res.sensitivity==="insensitive" ? `<span class="m chg" title="never failed even on wrong data: it may not be able to fail">⚠</span>`
          : res.sensitivity==="world-only" ? `<span class="m add" title="checks the test world; the wrong-output probe does not apply">✓</span>` : `<span class="m add">✓</span>`) : (node? `<span class="m chg" title="not implemented yet">?</span>`:"");
        const detail = res ? `<br><span class="small muted">${esc(res.stats)}</span>` : (node ? `<br><span class="small muted">no check written yet</span>` : "");
        const ex = res?.failed && res.examples[0] ? `<br><span class="small" style="color:var(--rem)">e.g. ${esc(res.examples[0])}</span> <a class="small" target="_blank" href="${receiptHref(f)}#span-${res.example_spans[0]}">open that run</a>` : "";
        return `<li>${st}<span>${esc(r)}${detail}${ex}</span><button class="x" data-r="${esc(r)}" title="Remove rule">✕</button></li>`;}).join("") || `<li class="muted small">No rules: the check only confirms this step runs in the right order (it will show as “unchecked”).</li>`}</ul>
    <div class="row"><input class="grow" id="srule" placeholder="What must always be true of this step?"><button id="sruleadd">Add rule</button></div>
    <h3 style="font-size:13px;margin:14px 0 4px">Connections</h3>
    <div class="small">${s.prev.length?`From: ${s.prev.map(p=>`${esc(label(p))} <button class="x" data-dis="${esc(p)}|${esc(s.id)}" title="Remove arrow">✕</button>`).join(" ")}`:"<span class='muted'>Nothing leads here (a starting step).</span>"}</div>
    <div class="small" style="margin-top:4px">${s.next.length?`To: ${s.next.map(n=>`${esc(label(n))}${s.labels[n]?` <span class="muted">[${esc(s.labels[n])}]</span>`:""} <button class="x" data-lab="${esc(n)}" title="Label this arrow">✎</button><button class="x" data-dis="${esc(s.id)}|${esc(n)}" title="Remove arrow">✕</button>`).join(" ")}`:"<span class='muted'>Leads nowhere (an ending step).</span>"}</div>
    <div class="row" style="margin-top:8px"><select id="sto">${stepOptions(s.id)}</select><input id="slab" placeholder="arrow label (optional)" style="width:150px"><button id="sconnect">Connect →</button></div>
    <h3 style="font-size:13px;margin:14px 0 4px">Add a step after this one</h3>
    <div class="row"><input class="grow" id="snext" placeholder="Step name"><button id="saddnext">Add</button></div>
    <div style="margin-top:12px" class="small">
      <label title="A decision has labeled arrows, and its code reports which one it takes"><input type="checkbox" id="sdec" ${s.decision?"checked":""}> is a decision (its arrows are choices)</label><br>
      <label title="Its output may differ for the same input: LLM calls, clocks, randomness"><input type="checkbox" id="snd" ${s.nondeterministic?"checked":""}> may give different results for the same input</label></div>
    <details style="margin-top:10px"><summary class="small muted">Change the id</summary><div class="row" style="margin-top:6px"><input id="sid" value="${esc(s.id)}" style="width:180px"><button id="srenameid">Change id</button></div>
      <div class="small muted">Also updates <code>@node</code> and <code>@rule</code> references in the code.</div></details>
    <div class="row" style="margin-top:12px;justify-content:flex-end"><button class="danger" id="sremove">Remove step</button></div>`;
  $("srename").onclick = ()=>edit({op:"rename_step", step:s.id, label:$("slabel").value}, "Renamed");
  if($("sinner")) $("sinner").onclick = ()=>openLayer(s.inner);
  wireDecisions(s.id);
  $("sruleadd").onclick = ()=>{ const t=$("srule").value.trim(); if(t) edit({op:"add_rule", step:s.id, text:t}, "Rule added"); };
  box.querySelectorAll(".x[data-r]").forEach(x=>x.onclick=()=>edit({op:"remove_rule", step:s.id, text:x.dataset.r}, "Rule removed"));
  box.querySelectorAll(".x[data-dis]").forEach(x=>{ const [a,b]=x.dataset.dis.split("|"); x.onclick=()=>edit({op:"disconnect", from:a, to:b}, "Arrow removed"); });
  $("sconnect").onclick = ()=>edit({op:"connect", from:s.id, to:$("sto").value, label:$("slab").value}, "Connected");
  $("saddnext").onclick = ()=>{ const l=$("snext").value.trim(); if(l) edit({op:"add_step", label:l, after:s.id}, "Step added"); };
  $("snd").onchange = e=>edit({op:"set_nondeterministic", step:s.id, value:e.target.checked});
  $("sdec").onchange = e=>edit({op:"set_decision", step:s.id, value:e.target.checked});
  $("srenameid").onclick = ()=>{ const v=$("sid").value.trim(); if(v && v!==s.id){ selected=null; act(()=>api(`/api/flow/${path}/edit`,{op:"rename_id", step:s.id, new_id:v}), "Id changed"); } };
  box.querySelectorAll(".x[data-lab]").forEach(x=>x.onclick=()=>{ const to=x.dataset.lab; const l=prompt(`Label for the arrow to “${label(to)}” (empty removes it)`, s.labels[to]||""); if(l!==null) edit({op:"label_arrow", from:s.id, to, label:l}, "Arrow labeled"); });
  $("sremove").onclick = ()=>{ if(confirm(`Remove “${s.label}” from the design? Its neighbors are reconnected. (Only the draft changes.)`)){ selected=null; edit({op:"remove_step", step:s.id}, "Step removed"); } };
}

function renderBuild(){
  const b = S.build; const c = $("buildcard");
  if(b.status==="idle" && !S.log){ c.innerHTML = `<h2>Build</h2><p class="muted small">Press Build to have a coding agent change the code to match the draft. Semantic OS checks the result and records a version only if every check passes.</p>`; return; }
  const label = {running:`Building — round ${b.round}`, checking:"Checking the code against the design", waiting_for_agent:"Waiting for your coding agent", ready:"Checks pass — review and approve", passed:`Recorded version ${b.version}`, failed:"Checks failed", error:"Build error", idle:"Idle"}[b.status] || b.status;
  const warnings = S.flows.flatMap(x=>(x.check?.warnings||[]).map(w=>`${x.name}: ${w}`));
  const rv = b.review || {};
  c.innerHTML = `<h2>Build</h2><div><b>${esc(label)}</b> <span class="small muted">${esc(b.started_at||"")}</span></div>
    ${b.message?`<p class="small">${esc(b.message)}</p>`:""}
    ${b.status==="waiting_for_agent"?`<p class="small">In your Claude Code session, say: <code>Follow .semantic-os/build/brief.md</code></p>`:""}
    ${["waiting_for_agent","failed"].includes(b.status)?`<div class="row"><button class="primary" id="finish">Check the agent's work</button>${F()?`<a class="small" href="/receipt/${esc(flow)}" target="_blank">open receipt</a>`:""}</div>`:""}
    ${b.status==="ready"?`<div class="small">${S.flows.map(x=>`<div><b>${esc(x.name)}</b>: ${esc(x.check?.summary||"")} · <a href="/receipt/${esc(x.name)}" target="_blank">receipt</a></div>`).join("")}</div>
      ${warnings.length?`<ul class="problems small" style="color:var(--chg)">${warnings.slice(0,6).map(w=>`<li>⚠ ${esc(w)}</li>`).join("")}</ul>`:""}
      ${Object.keys(rv.checks_diff||{}).length?`<div class="small" style="margin-top:8px"><b>The checks changed in this build.</b> Read them: a weakened check can make a bad build pass.
        ${rv.code_and_checks_changed?`<div style="color:var(--chg)">⚠ Both the code and the checks for it changed. Make sure the checks still say what the design says.</div>`:""}
        ${Object.entries(rv.checks_diff).map(([name,d])=>`<details><summary><code>${esc(name)}</code></summary><pre class="log">${esc(d)}</pre></details>`).join("")}</div>`:""}
      <details class="small"><summary>${b.files.length} file${b.files.length===1?"":"s"} will be committed</summary><ul>${b.files.map(x=>`<li><code>${esc(x)}</code>${(rv.preexisting||[]).includes(x)?` <span class="muted">(changed before the build started)</span>`:""}${(rv.other_files||[]).includes(x)?` <span style="color:var(--chg)">(outside the code, checks and design)</span>`:""}</li>`).join("")}</ul></details>
      ${(rv.other_files||[]).length?`<label class="small"><input type="checkbox" id="aother"> also commit the ${rv.other_files.length} file(s) outside the code, checks and design</label>`:""}
      <div class="row" style="margin-top:8px"><input class="grow" id="anote" placeholder="Why you approve it (kept with the version)"><button class="primary" id="approve">Approve</button><button id="reject">Not yet</button></div>
      <div class="small muted">Recorded as approved in the studio by your git identity. A local tool cannot prove who pressed the button.</div>`:""}
    <details ${["running","checking"].includes(b.status)?"open":""}><summary class="small muted">Log</summary><pre class="log" id="log">${esc(S.log)}</pre></details>`;
  if($("finish")) $("finish").onclick = ()=>act(()=>api("/api/build/check"), "Checking…");
  if($("approve")) $("approve").onclick = ()=>act(()=>api("/api/approve",{note:$("anote").value, include_other: !!$("aother")?.checked}), r=>`Recorded version ${r.version}`);
  if($("reject")) $("reject").onclick = ()=>act(()=>api("/api/reject"), "Not approved; the changes stay in your working tree");
  const log=$("log"); if(log) log.scrollTop = log.scrollHeight;
}

function renderVersions(){
  const ul = $("versions");
  if(!S.versions.length){ ul.innerHTML = `<li class="muted small">No versions yet. Each successful build becomes one, and you can roll back to any of them.</li>`; return; }
  ul.innerHTML = S.versions.map((v,i)=>{ const ok = Object.values(v.receipts).every(r=>r.passed);
    return `<li><b>v${v.number}</b><div class="grow"><div class="small">${esc(v.rollback_of?`Rollback to v${v.rollback_of}`:(v.summary[0]||""))}${v.summary.length>1&&!v.rollback_of?` <span class="muted">+${v.summary.length-1} more</span>`:""}</div>
      <div class="small muted">${esc(v.created_at.replace("T"," ").slice(0,16))} · <code>${esc(v.commit.slice(0,8))}</code> · ${ok?"checks passed":"checks failed"}${v.approved_by?` · approved by ${esc(v.approved_by.split(" <")[0])}${v.approved_via?` (${esc(v.approved_via)})`:""}`:""}${v.attempts?` · after ${v.attempts} failed check${v.attempts>1?"s":""}`:""}${v.note?`: “${esc(v.note)}”`:""}
        · ${Object.keys(v.receipts).map(fl=>`<a href="/version/${v.number}/receipt/${esc(fl)}" target="_blank">${Object.keys(v.receipts).length>1?esc(fl)+" ":""}receipt</a>`).join(" ")}</div></div>
      ${i===0?`<span class="small muted">current</span>`:`<button data-v="${v.number}">Roll back</button>`}</li>`; }).join("");
  ul.querySelectorAll("button[data-v]").forEach(btn=>btn.onclick=()=>{ const n=btn.dataset.v; const v=S.versions.find(x=>x.number==n);
    const foreign = v.foreign||[];
    const warn = foreign.length ? `\n\nThis also undoes ${foreign.length} commit(s) made outside Semantic OS:\n${foreign.slice(0,6).join("\n")}` : "";
    if(confirm(`Restore the code and design of v${n}? Its checks run first; if they fail, nothing changes. This adds a new version (nothing is deleted), so you can roll forward again.${warn}`)) act(()=>api("/api/rollback",{version:n}), r=>`Rolled back: now v${r.version}`); });
}

document.querySelectorAll("#viewseg button").forEach(b=>b.onclick=()=>{view=b.dataset.v; renderDiagram();});
document.addEventListener("click", e=>{ /* clicks inside the diagram re-render via render(); nothing else needed */ });
$("savetext").onclick = ()=>act(()=>api(`/api/flow/${path}/text`,{text:$("text").value}), "Saved");
$("askbtn").onclick = ()=>{ const t=$("ask").value.trim(); if(!t) return; $("asknote").textContent="Asking the model… (10–30 s)";
  act(()=>api(`/api/flow/${path}/ask`,{instruction:t}).then(r=>{ $("ask").value=""; $("asknote").textContent = (r.note?`Model: ${r.note} `:"") + (r.new.length?`Draft now has: ${r.new.join("; ")}.`:"No change to the design."); return r; }), "Draft updated")
    .catch(()=>{}); };
$("ask").addEventListener("keydown", e=>{ if(e.key==="Enter") $("askbtn").click(); });
mermaid.initialize({startOnLoad:false, securityLevel:"strict", theme: matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "default", flowchart:{htmlLabels:true}});
load();
setInterval(()=>{ if(S && (["running","checking","waiting_for_agent"].includes(S.build.status) || ["running","waiting_for_agent"].includes(S.plan?.status)) && !busy && document.activeElement?.tagName!=="INPUT") load(); }, 2500);
</script></body></html>
"""
