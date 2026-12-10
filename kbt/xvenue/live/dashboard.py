"""Local dashboard for the live bot: P&L and every trade attempt, refreshed every few seconds.

    python -m kbt.xvenue.live.dashboard            # then open http://127.0.0.1:8765

Read-only: it reads the bot's log files (data/xvenue/live/<mode>/...) and never touches the bot, its state or
the venues, so it can run while the bot runs. Serves on 127.0.0.1 only. Uses only the standard library.
"""
import argparse
import csv
import zlib
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[3] / "data" / "xvenue" / "live"


def read_rows(root, name):
    """Rows of every <date>/<name>.csv.gz under root. Tolerates a file the bot is appending to right now
    (a cut-off last member or line is skipped)."""
    rows = []
    for p in sorted(Path(root).glob(f"*/{name}.csv.gz")):
        try:
            raw = p.read_bytes()
        except OSError:
            continue
        data = bytearray()
        while raw:                                  # one gzip member per flush; keep each complete one
            d = zlib.decompressobj(wbits=31)
            try:
                out = d.decompress(raw)
            except zlib.error:
                break
            if not d.eof:                           # cut off: the bot is writing this member right now
                break
            data += out
            raw = d.unused_data
        text = data.decode("utf-8", "replace")
        if text and not text.endswith("\n"):
            text = text[: text.rfind("\n") + 1]
        rows += list(csv.DictReader(text.splitlines()))
    return rows


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _i(x):
    v = _f(x)
    return int(v) if v is not None else None


def summarize(root):
    """Everything the page shows, from the bot's attempts, settlements and state."""
    root = Path(root)
    attempts = read_rows(root, "attempts")
    settled = {r["trade_id"]: r for r in read_rows(root, "settled")}
    state = {}
    if (root / "state.json").exists():
        try:
            state = json.loads((root / "state.json").read_text())
        except (OSError, ValueError):
            state = {}
    open_ids = {t["id"]: t for t in state.get("open", [])}

    trades = []
    for r in attempts:
        tid = r.get("trade_id")
        s = settled.get(tid)
        held_yes, held_no, cost = _f(r.get("held_yes")), _f(r.get("held_no")), _f(r.get("cost"))
        locked = (min(held_yes, held_no) - cost) if None not in (held_yes, held_no, cost) else None
        trades.append({
            "id": tid, "ms": _i(r.get("decided_ms")) or _i(r.get("recv_ms")), "series": r.get("series"),
            "close_ms": _i(r.get("close_ms")), "yes_venue": r.get("yes_venue"), "no_venue": r.get("no_venue"),
            "plan_shares": _f(r.get("plan_shares")), "plan_cost": sum(_f(r.get(k)) or 0 for k in
                                                                       ("plan_yes_usd", "plan_no_usd", "plan_fee")),
            "plan_profit": _f(r.get("plan_profit")),
            "yes": {"shares": _f(r.get("yes_shares")), "usd": _f(r.get("yes_usd")), "fee": _f(r.get("yes_fee")),
                    "status": r.get("yes_status"), "ms": _i(r.get("yes_ms")), "error": r.get("yes_error")},
            "no": {"shares": _f(r.get("no_shares")), "usd": _f(r.get("no_usd")), "fee": _f(r.get("no_fee")),
                   "status": r.get("no_status"), "ms": _i(r.get("no_ms")), "error": r.get("no_error")},
            "unwind": {"venue": r.get("unwind_venue"), "wanted": _f(r.get("unwind_shares_wanted")),
                       "shares": _f(r.get("unwind_shares")), "usd": _f(r.get("unwind_usd")),
                       "status": r.get("unwind_status"), "error": r.get("unwind_error")},
            "held_yes": held_yes, "held_no": held_no, "cost": cost, "result": r.get("result"),
            "locked": locked if tid in open_ids else None,
            "pnl": _f(s.get("pnl")) if s else None, "settled_ms": _i(s.get("recv_ms")) if s else None,
            "won": [s.get("yes_won"), s.get("no_won")] if s else None,
            "state": "settled" if s else ("open" if tid in open_ids else "closed"),
        })
    trades.sort(key=lambda t: t["ms"] or 0, reverse=True)

    curve, cum = [], 0.0
    for s in sorted(settled.values(), key=lambda s: _i(s.get("recv_ms")) or 0):
        p = _f(s.get("pnl")) or 0.0
        cum += p
        curve.append({"ms": _i(s.get("recv_ms")), "pnl": p, "cum": cum, "id": s.get("trade_id"),
                      "series": s.get("series")})

    counts = {}
    for t in trades:
        counts[t["result"] or "?"] = counts.get(t["result"] or "?", 0) + 1
    return {
        "now_ms": int(time.time() * 1000), "realized": cum, "realized_today": state.get("realized_today"),
        "day": state.get("day"), "halted": state.get("halted"), "open": len(open_ids),
        "locked_open": sum(t["locked"] for t in trades if t["locked"] is not None),
        "attempts": len(trades), "counts": counts, "settled": len(curve), "wins": sum(c["pnl"] > 0 for c in curve),
        "curve": curve, "trades": trades[:500],
        "log_age_s": None if not attempts else round(time.time() - max((_i(r.get("done_ms")) or 0)
                                                                      for r in attempts) / 1000),
    }


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Arb bot - P&amp;L and trades</title>
<style>
.viz-root{color-scheme:light;--surface-0:#f6f6f4;--surface-1:#ffffff;--border:#e4e4e0;--grid:#ececea;
 --text-primary:#191919;--text-secondary:#666666;--series-1:#257de0;--good:#0aac23;--good-text:#006c10;
 --warning:#fbb315;--serious:#f18a59;--critical:#dc3c3d;--neutral:#9c9c9c;--loss-text:#b3261e}
@media (prefers-color-scheme:dark){.viz-root{color-scheme:dark;--surface-0:#111111;--surface-1:#191919;
 --border:#2c2c2c;--grid:#262626;--text-primary:#efefef;--text-secondary:#9c9c9c;--series-1:#338ced;
 --good-text:#4fd068;--loss-text:#ff8a80}}
*{box-sizing:border-box}body{margin:0}
.viz-root{font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif;background:var(--surface-0);
 color:var(--text-primary);min-height:100vh;padding:24px 28px 48px}
header{display:flex;align-items:baseline;gap:16px;flex-wrap:wrap;margin-bottom:20px}
h1{font-size:20px;font-weight:600;margin:0}
.sub{color:var(--text-secondary);font-size:13px}
.seg{margin-left:auto;display:flex;border:1px solid var(--border);border-radius:8px;overflow:hidden}
.seg button{background:var(--surface-1);color:var(--text-primary);border:0;padding:6px 14px;font:inherit;cursor:pointer}
.seg button[aria-pressed=true]{background:var(--text-primary);color:var(--surface-1)}
.banner{display:none;border:1px solid var(--critical);border-left-width:4px;background:var(--surface-1);
 padding:10px 14px;border-radius:8px;margin-bottom:16px}
.grid{display:grid;grid-template-columns:minmax(220px,1.1fr) repeat(4,minmax(150px,1fr));gap:12px;margin-bottom:16px}
.card{background:var(--surface-1);border:1px solid var(--border);border-radius:12px;padding:16px 18px}
.label{color:var(--text-secondary);font-size:13px}
.value{font-size:26px;font-weight:600;font-variant-numeric:tabular-nums;margin-top:4px}
.hero .value{font-size:48px;line-height:1.1}
.note{color:var(--text-secondary);font-size:12px;margin-top:4px}
.pos{color:var(--good-text)}.neg{color:var(--loss-text)}
.chart-card{margin-bottom:16px;position:relative}
.chart-head{display:flex;justify-content:space-between;align-items:baseline;margin-bottom:8px}
.chart-head h2,.table-card h2{font-size:15px;font-weight:600;margin:0}
#chart{position:relative;height:260px}
#chart svg{width:100%;height:100%;display:block;overflow:visible}
.empty{color:var(--text-secondary);display:flex;align-items:center;justify-content:center;height:100%}
.tip{position:absolute;pointer-events:none;background:var(--surface-1);border:1px solid var(--border);
 border-radius:8px;padding:8px 10px;font-size:12px;box-shadow:0 4px 14px rgba(0,0,0,.12);display:none;white-space:nowrap}
.tip strong{font-size:14px;font-variant-numeric:tabular-nums}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}
th{text-align:left;font-weight:500;color:var(--text-secondary);font-size:12px;padding:8px 10px;border-bottom:1px solid var(--border);white-space:nowrap}
td{padding:9px 10px;border-bottom:1px solid var(--grid);vertical-align:top;white-space:nowrap}
td.num,th.num{text-align:right}
td .small{display:block;color:var(--text-secondary);font-size:12px}
tr.err td{background:color-mix(in srgb,var(--critical) 6%,transparent)}
.badge{display:inline-flex;align-items:center;gap:6px;font-size:12px;padding:2px 8px;border-radius:999px;border:1px solid var(--border)}
.badge i{width:8px;height:8px;border-radius:50%;display:inline-block}
.table-card{overflow-x:auto}
.counts{display:flex;gap:8px;flex-wrap:wrap;margin-top:8px}
@media (max-width:1000px){.grid{grid-template-columns:1fr 1fr}}
</style></head>
<body><div class="viz-root">
<header><h1>Arbitrage bot</h1><span class="sub" id="sub">loading...</span>
 <div class="seg" role="group" aria-label="Mode"><button data-mode="live" aria-pressed="true">Live</button>
 <button data-mode="dry" aria-pressed="false">Dry run</button></div></header>
<div class="banner" id="halt"></div>
<div class="grid">
 <div class="card hero"><div class="label">Realized P&amp;L</div><div class="value" id="realized">-</div>
  <div class="note" id="realized-note"></div></div>
 <div class="card"><div class="label">Today</div><div class="value" id="today">-</div><div class="note" id="today-note"></div></div>
 <div class="card"><div class="label">Open, not settled</div><div class="value" id="open">-</div><div class="note" id="open-note"></div></div>
 <div class="card"><div class="label">Attempts</div><div class="value" id="attempts">-</div><div class="counts" id="counts"></div></div>
 <div class="card"><div class="label">Settled trades won</div><div class="value" id="wins">-</div><div class="note" id="wins-note"></div></div>
</div>
<div class="card chart-card"><div class="chart-head"><h2>Cumulative realized P&amp;L</h2>
 <span class="sub">each point is a settled trade</span></div><div id="chart"></div><div class="tip" id="tip"></div></div>
<div class="card table-card"><h2>Trades</h2><table><thead><tr>
 <th>Time</th><th>Market</th><th>Bought</th><th class="num">Plan</th><th>YES leg</th><th>NO leg</th>
 <th>Sell-back</th><th>Result</th><th class="num">P&amp;L</th></tr></thead><tbody id="rows"></tbody></table>
 <div class="empty" id="norows" style="height:80px">No trades yet.</div></div>
</div>
<script>
const $=id=>document.getElementById(id);
let mode=new URLSearchParams(location.search).get("mode")||"live";
const RESULT={hedged:["Hedged","var(--good)"],partial:["Partly hedged","var(--warning)"],
 one_leg:["One leg only","var(--serious)"],no_fill:["No fill","var(--neutral)"],
 unknown_fill:["Fill unknown","var(--critical)"],unknown_unwind:["Sell-back unknown","var(--critical)"]};
const money=(v,sign)=>v==null?"-":(sign&&v>0?"+":"")+(v<0?"-":"")+"$"+Math.abs(v).toFixed(2);
const cls=v=>v==null||Math.abs(v)<0.005?"":(v>0?"pos":"neg");
const t=ms=>ms?new Date(ms).toLocaleTimeString([], {hour:"2-digit",minute:"2-digit",second:"2-digit"}):"-";
const d=ms=>ms?new Date(ms).toLocaleDateString([], {month:"short",day:"numeric"}):"";
const venue=v=>({polymarket:"Polymarket",limitless:"Limitless"}[v]||v||"-");
const series=s=>({"btc-5min-price":"BTC 5m","btc-15min-price":"BTC 15m"}[s]||s||"-");
function el(tag,text,cl){const e=document.createElement(tag);if(text!=null)e.textContent=text;if(cl)e.className=cl;return e}
function setVal(id,v,sign){const e=$(id);e.textContent=money(v,sign);e.className="value "+cls(v)}
function badge(result){const [label,color]=RESULT[result]||[result||"-","var(--neutral)"];
 const b=el("span",null,"badge");const i=el("i");i.style.background=color;b.append(i,el("span",label));return b}
function leg(l){const td=el("td");
 if(l.shares>0){td.append(el("span",l.shares.toFixed(2)+" sh @ "+(l.usd/l.shares).toFixed(3)));
  td.append(el("span",venueFee(l),"small"))}
 else{td.append(el("span",l.status||"-"));if(l.error)td.append(el("span",l.error.slice(0,60),"small"))}
 return td}
function venueFee(l){return "$"+(l.usd||0).toFixed(2)+" + fee $"+(l.fee||0).toFixed(2)+(l.ms!=null?" · "+l.ms+" ms":"")}
function render(s){
 $("sub").textContent="updated "+t(s.now_ms)+(s.log_age_s!=null?" · last attempt "+fmtAge(s.log_age_s)+" ago":" · no attempts logged yet");
 const h=$("halt");if(s.halted){h.style.display="block";h.textContent="Halted: "+s.halted+" Check both venues, then restart the bot with --clear-halt."}else h.style.display="none";
 setVal("realized",s.realized,true);$("realized-note").textContent=s.settled+" settled trade"+(s.settled==1?"":"s");
 setVal("today",s.realized_today,true);$("today-note").textContent=s.day?("since "+s.day+" (resets daily)"):"";
 $("open").textContent=s.open;$("open-note").textContent=s.open?("locked in if both sides settle as expected: "+money(s.locked_open,true)):"nothing waiting to settle";
 $("attempts").textContent=s.attempts;const c=$("counts");c.replaceChildren();
 for(const k of Object.keys(s.counts)){const b=badge(k);b.append(el("span",String(s.counts[k])));c.append(b)}
 $("wins").textContent=s.settled?s.wins+" / "+s.settled:"-";$("wins-note").textContent=s.settled?Math.round(100*s.wins/s.settled)+"% finished with a profit":"";
 chart(s.curve);table(s.trades)}
function fmtAge(sec){return sec<90?sec+" s":sec<5400?Math.round(sec/60)+" min":Math.round(sec/3600)+" h"}
function table(trades){const tb=$("rows");tb.replaceChildren();$("norows").style.display=trades.length?"none":"flex";
 for(const x of trades){const tr=el("tr");if((x.result||"").startsWith("unknown")||(x.result||"").startsWith("error"))tr.className="err";
  const tm=el("td");tm.append(el("span",t(x.ms)),el("span",d(x.ms),"small"));
  const mk=el("td");mk.append(el("span",series(x.series)),el("span","closes "+t(x.close_ms),"small"));
  const bt=el("td");bt.append(el("span","YES on "+venue(x.yes_venue)),el("span","NO on "+venue(x.no_venue),"small"));
  const pl=el("td",null,"num");pl.append(el("span",(x.plan_shares||0).toFixed(2)+" sh"),el("span","cost $"+(x.plan_cost||0).toFixed(2)+" · edge "+money(x.plan_profit,true),"small"));
  const uw=el("td");const u=x.unwind;
  if(u.venue){uw.append(el("span",u.shares?("sold "+u.shares.toFixed(2)+" for $"+(u.usd||0).toFixed(2)):(u.status==="below_min_size_held"?"too small to sell, held":(u.status||"not sold"))));
   uw.append(el("span",(u.wanted||0).toFixed(2)+" extra on "+venue(u.venue),"small"))}else uw.append(el("span","-"));
  const rs=el("td");rs.append(badge(x.result));
  const pn=el("td",null,"num");
  if(x.state==="settled"){pn.append(el("span",money(x.pnl,true),cls(x.pnl)));pn.append(el("span","settled","small"))}
  else if(x.state==="open"){pn.append(el("span",money(x.locked,true),cls(x.locked)));pn.append(el("span","expected, not settled","small"))}
  else pn.append(el("span","-"));
  tr.append(tm,mk,bt,pl,leg(x.yes),leg(x.no),uw,rs,pn);tb.append(tr)}}
function chart(curve){const box=$("chart");box.replaceChildren();const tip=$("tip");tip.style.display="none";
 if(!curve.length){box.append(el("div","No settled trades yet. Points appear here as markets resolve.","empty"));return}
 const W=box.clientWidth,H=box.clientHeight,m={l:56,r:16,t:12,b:28},ns="http://www.w3.org/2000/svg";
 const pts=[{ms:curve[0].ms-60000,cum:0,start:true},...curve];
 const x0=pts[0].ms,x1=Math.max(pts[pts.length-1].ms,x0+60000);
 let lo=Math.min(0,...pts.map(p=>p.cum)),hi=Math.max(0,...pts.map(p=>p.cum));const pad=(hi-lo||1)*0.12;lo-=pad;hi+=pad;
 const X=v=>m.l+(v-x0)/(x1-x0)*(W-m.l-m.r),Y=v=>m.t+(hi-v)/(hi-lo)*(H-m.t-m.b);
 const svg=document.createElementNS(ns,"svg");svg.setAttribute("viewBox",`0 0 ${W} ${H}`);
 const mk=(tag,a)=>{const e=document.createElementNS(ns,tag);for(const k in a)e.setAttribute(k,a[k]);return e};
 const step=niceStep((hi-lo)/4);for(let v=Math.ceil(lo/step)*step;v<=hi;v+=step){
  svg.append(mk("line",{x1:m.l,x2:W-m.r,y1:Y(v),y2:Y(v),stroke:Math.abs(v)<1e-9?"var(--text-secondary)":"var(--grid)","stroke-width":1}));
  const tx=mk("text",{x:m.l-8,y:Y(v)+4,"text-anchor":"end","font-size":11,fill:"var(--text-secondary)"});tx.textContent=money(v);svg.append(tx)}
 for(const v of [x0,(x0+x1)/2,x1]){const tx=mk("text",{x:X(v),y:H-8,"text-anchor":v===x0?"start":v===x1?"end":"middle","font-size":11,fill:"var(--text-secondary)"});tx.textContent=t(v);svg.append(tx)}
 svg.append(mk("path",{d:pts.map((p,i)=>(i?"L":"M")+X(p.ms).toFixed(1)+","+Y(p.cum).toFixed(1)).join(""),fill:"none",stroke:"var(--series-1)","stroke-width":2,"stroke-linejoin":"round"}));
 const last=pts[pts.length-1];svg.append(mk("circle",{cx:X(last.ms),cy:Y(last.cum),r:4,fill:"var(--series-1)",stroke:"var(--surface-1)","stroke-width":2}));
 const hair=mk("line",{y1:m.t,y2:H-m.b,stroke:"var(--text-secondary)","stroke-width":1,"stroke-dasharray":"3 3",visibility:"hidden"});
 const dot=mk("circle",{r:5,fill:"var(--series-1)",stroke:"var(--surface-1)","stroke-width":2,visibility:"hidden"});svg.append(hair,dot);
 const hit=mk("rect",{x:m.l,y:m.t,width:W-m.l-m.r,height:H-m.t-m.b,fill:"transparent"});svg.append(hit);box.append(svg);
 hit.addEventListener("pointermove",ev=>{const r=svg.getBoundingClientRect(),px=ev.clientX-r.left;
  let best=curve[0];for(const p of curve)if(Math.abs(X(p.ms)-px)<Math.abs(X(best.ms)-px))best=p;
  const cx=X(best.ms),cy=Y(best.cum);for(const e of [hair])e.setAttribute("x1",cx),e.setAttribute("x2",cx),e.setAttribute("visibility","visible");
  dot.setAttribute("cx",cx);dot.setAttribute("cy",cy);dot.setAttribute("visibility","visible");
  tip.replaceChildren(el("strong",money(best.cum,true)),el("div","total after this trade"),el("div",money(best.pnl,true)+" on "+series(best.series)+" · "+t(best.ms)));
  tip.style.display="block";const cr=box.getBoundingClientRect(),pr=box.parentElement.getBoundingClientRect();
  tip.style.left=Math.min(cx+12,W-tip.offsetWidth)+(cr.left-pr.left)+"px";tip.style.top=(cy+(cr.top-pr.top)-tip.offsetHeight-10)+"px"});
 hit.addEventListener("pointerleave",()=>{tip.style.display="none";hair.setAttribute("visibility","hidden");dot.setAttribute("visibility","hidden")})}
function niceStep(raw){const p=Math.pow(10,Math.floor(Math.log10(raw||1)));const f=raw/p;return (f<=1?1:f<=2?2:f<=5?5:10)*p}
async function load(){try{const r=await fetch("/api?mode="+mode,{cache:"no-store"});render(await r.json())}
 catch(e){$("sub").textContent="dashboard server not reachable"}}
document.querySelectorAll(".seg button").forEach(b=>b.addEventListener("click",()=>{mode=b.dataset.mode;
 document.querySelectorAll(".seg button").forEach(x=>x.setAttribute("aria-pressed",x===b));
 history.replaceState(null,"","?mode="+mode);load()}));
document.querySelectorAll(".seg button").forEach(x=>x.setAttribute("aria-pressed",x.dataset.mode===mode));
load();setInterval(load,5000);addEventListener("resize",load);
</script></body></html>"""


def make_handler(root):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            u = urlparse(self.path)
            if u.path == "/api":
                mode = (parse_qs(u.query).get("mode") or ["live"])[0]
                if mode not in ("live", "dry"):
                    mode = "live"
                body = json.dumps(summarize(Path(root) / mode)).encode()
                ctype = "application/json"
            elif u.path == "/":
                body, ctype = PAGE.encode(), "text/html; charset=utf-8"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    return Handler


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--root", type=Path, default=ROOT, help="the bot's log folder (default data/xvenue/live)")
    a = ap.parse_args(argv)
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), make_handler(a.root))
    print(f"dashboard on http://127.0.0.1:{a.port}  (reading {a.root}; Ctrl+C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
