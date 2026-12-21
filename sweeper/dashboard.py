"""Premium read-only local dashboard (default http://127.0.0.1:8787/).

Binds to localhost by default and never exposes secrets: only addresses, amounts,
tx ids, candidate metadata and notification titles are rendered. All UI assets
(Chart.js, Inter, JetBrains Mono) are vendored locally under sweeper/static so the
console works offline and never phones home.
"""

import html
import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

from .config import resolve_path
from .db import StateDB
from .status import build_status

log = logging.getLogger("sweeper.dashboard")

STATIC_DIR = Path(__file__).resolve().parent / "static"

FONT_FACES = """
@font-face{font-family:'Inter';font-style:normal;font-weight:400;font-display:swap;src:url('/assets/fonts/inter-latin-400-normal.woff2') format('woff2')}
@font-face{font-family:'Inter';font-style:normal;font-weight:500;font-display:swap;src:url('/assets/fonts/inter-latin-500-normal.woff2') format('woff2')}
@font-face{font-family:'Inter';font-style:normal;font-weight:600;font-display:swap;src:url('/assets/fonts/inter-latin-600-normal.woff2') format('woff2')}
@font-face{font-family:'Inter';font-style:normal;font-weight:700;font-display:swap;src:url('/assets/fonts/inter-latin-700-normal.woff2') format('woff2')}
@font-face{font-family:'Inter';font-style:normal;font-weight:800;font-display:swap;src:url('/assets/fonts/inter-latin-800-normal.woff2') format('woff2')}
@font-face{font-family:'JetBrains Mono';font-style:normal;font-weight:400;font-display:swap;src:url('/assets/fonts/jetbrains-mono-latin-400-normal.woff2') format('woff2')}
@font-face{font-family:'JetBrains Mono';font-style:normal;font-weight:600;font-display:swap;src:url('/assets/fonts/jetbrains-mono-latin-600-normal.woff2') format('woff2')}
"""

CSS = """
:root{
  --bg:#05080f;--bg2:#080d17;
  --panel:rgba(13,20,33,.78);--panel-solid:#0b1220;--panel-hi:rgba(22,32,50,.82);
  --line:rgba(148,163,184,.13);--line-strong:rgba(148,163,184,.24);
  --txt:#eef4fb;--muted:#8b9bb0;--dim:#5d6c81;
  --emerald:#34d399;--emerald-soft:rgba(52,211,153,.11);--emerald-line:rgba(52,211,153,.30);
  --cyan:#22d3ee;--cyan-soft:rgba(34,211,238,.10);--cyan-line:rgba(34,211,238,.28);
  --violet:#a78bfa;--violet-soft:rgba(167,139,250,.11);--violet-line:rgba(167,139,250,.30);
  --amber:#fbbf24;--amber-soft:rgba(251,191,36,.10);--amber-line:rgba(251,191,36,.30);
  --rose:#fb7185;--rose-soft:rgba(251,113,133,.10);--rose-line:rgba(251,113,133,.30);
  --blue:#60a5fa;--blue-soft:rgba(96,165,250,.10);--blue-line:rgba(96,165,250,.28);
  --sans:'Inter',-apple-system,BlinkMacSystemFont,'SF Pro Text','Segoe UI',Roboto,Helvetica,Arial,sans-serif;
  --mono:'JetBrains Mono',ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
  --radius:18px;
}
*{box-sizing:border-box}
html{scroll-behavior:smooth}
body{
  margin:0;min-height:100vh;color:var(--txt);background:var(--bg);font:14px/1.55 var(--sans);
  -webkit-font-smoothing:antialiased;text-rendering:optimizeLegibility;
  background-image:
    radial-gradient(1100px 520px at 6% -12%, rgba(52,211,153,.12), transparent 62%),
    radial-gradient(1000px 480px at 98% -16%, rgba(99,102,241,.14), transparent 62%),
    radial-gradient(900px 460px at 50% 116%, rgba(34,211,238,.07), transparent 62%);
  background-attachment:fixed;
}
body::before{
  content:"";position:fixed;inset:0;pointer-events:none;z-index:0;opacity:.5;
  background-image:linear-gradient(rgba(148,163,184,.045) 1px,transparent 1px),linear-gradient(90deg,rgba(148,163,184,.045) 1px,transparent 1px);
  background-size:56px 56px;
  -webkit-mask-image:radial-gradient(ellipse 85% 60% at 50% 0%,#000 30%,transparent 78%);
  mask-image:radial-gradient(ellipse 85% 60% at 50% 0%,#000 30%,transparent 78%);
}
body::after{
  content:"";position:fixed;inset:-20%;pointer-events:none;z-index:0;
  background:radial-gradient(520px 300px at 22% 18%, rgba(52,211,153,.06), transparent 70%),
             radial-gradient(560px 320px at 80% 26%, rgba(139,92,246,.07), transparent 70%);
  animation:aurora 20s ease-in-out infinite alternate;
}
@keyframes aurora{0%{transform:translate3d(-2%,-1%,0) scale(1)}100%{transform:translate3d(2%,2%,0) scale(1.06)}}
a{color:#8fd0ff;text-decoration:none}
a:hover{text-decoration:underline}
button{font-family:inherit}
.wrap{max-width:1220px;margin:0 auto;padding:0 22px;position:relative;z-index:1}

/* top bar */
.topbar{position:sticky;top:0;z-index:30;background:rgba(5,8,15,.72);backdrop-filter:blur(18px) saturate(140%);
  -webkit-backdrop-filter:blur(18px) saturate(140%);border-bottom:1px solid var(--line)}
.topbar-in{display:flex;align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap;padding-top:14px;padding-bottom:12px}
.brand{display:flex;align-items:center;gap:13px;min-width:0}
.logo{width:42px;height:42px;border-radius:13px;display:grid;place-items:center;flex:none;
  background:linear-gradient(150deg,rgba(52,211,153,.22),rgba(59,130,246,.14) 55%,rgba(139,92,246,.16));
  border:1px solid rgba(52,211,153,.34);box-shadow:0 8px 26px rgba(0,0,0,.4),inset 0 1px 0 rgba(255,255,255,.1)}
.brand .eyebrow{font-size:10px;font-weight:700;letter-spacing:.2em;color:var(--emerald);text-transform:uppercase}
.brand h1{margin:0;font-size:18px;font-weight:700;letter-spacing:-.015em;line-height:1.2;
  background:linear-gradient(90deg,#f5f9ff 10%,#a9ecd4 70%,#8fd0ff);-webkit-background-clip:text;background-clip:text;color:transparent}
.top-right{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
.clock{font:12.5px/1.3 var(--mono);color:var(--muted);text-align:right;white-space:nowrap}
.clock b{display:block;color:var(--txt);font-weight:600;font-size:13px}
.chips{display:flex;align-items:center;gap:7px;flex-wrap:wrap}
.chip{display:inline-flex;align-items:center;gap:6px;padding:5px 11px;border-radius:999px;font-size:11.5px;font-weight:600;letter-spacing:.01em;
  border:1px solid var(--line);background:rgba(15,23,36,.72);color:var(--muted);white-space:nowrap}
.chip .dot{width:7px;height:7px;border-radius:50%;background:currentColor;flex:none}
.chip.ok{color:var(--emerald);border-color:var(--emerald-line);background:var(--emerald-soft)}
.chip.ok .dot{animation:pulse 2.2s ease-in-out infinite}
.chip.warn{color:var(--amber);border-color:var(--amber-line);background:var(--amber-soft)}
.chip.bad{color:var(--rose);border-color:var(--rose-line);background:var(--rose-soft)}
.chip.info{color:var(--cyan);border-color:var(--cyan-line);background:var(--cyan-soft)}
@keyframes pulse{0%,100%{box-shadow:0 0 0 0 rgba(52,211,153,.5)}50%{box-shadow:0 0 0 5px rgba(52,211,153,0)}}
.actions{display:flex;gap:8px;align-items:center}
.btn{appearance:none;border:1px solid var(--line);background:rgba(255,255,255,.035);color:var(--txt);
  padding:8px 13px;border-radius:11px;font-size:12.5px;font-weight:600;cursor:pointer;transition:.16s;display:inline-flex;align-items:center;gap:7px}
.btn:hover{background:rgba(255,255,255,.075);border-color:var(--line-strong);transform:translateY(-1px)}
.btn:active{transform:none}
.btn:disabled{opacity:.5;cursor:default;transform:none}
.btn.primary{background:linear-gradient(180deg,rgba(52,211,153,.24),rgba(52,211,153,.12));border-color:var(--emerald-line);color:#b6f5dc;
  box-shadow:0 6px 18px rgba(16,185,129,.14)}
.btn.warn{background:linear-gradient(180deg,rgba(251,191,36,.2),rgba(251,191,36,.09));border-color:var(--amber-line);color:#fde68a}
.btn.ghost{padding:6px 10px;font-size:11.5px;border-radius:9px}

/* tabs */
.tabs{display:flex;gap:4px;overflow-x:auto;padding-bottom:0;scrollbar-width:none}
.tabs::-webkit-scrollbar{display:none}
.tab{appearance:none;background:none;border:none;color:var(--muted);font-size:13px;font-weight:600;letter-spacing:.01em;
  padding:11px 14px 12px;cursor:pointer;position:relative;display:inline-flex;align-items:center;gap:8px;white-space:nowrap;border-radius:10px 10px 0 0;transition:.15s}
.tab:hover{color:var(--txt)}
.tab .badge{font-size:10.5px;font-weight:700;padding:1px 7px;border-radius:999px;background:rgba(255,255,255,.06);color:var(--muted);border:1px solid var(--line)}
.tab[aria-selected="true"]{color:var(--txt)}
.tab[aria-selected="true"]::after{content:"";position:absolute;left:12px;right:12px;bottom:0;height:2px;border-radius:2px;
  background:linear-gradient(90deg,var(--emerald),var(--cyan));box-shadow:0 0 12px rgba(52,211,153,.55)}
.tab[aria-selected="true"] .badge{color:var(--emerald);border-color:var(--emerald-line);background:var(--emerald-soft)}

main.wrap{padding-top:22px;padding-bottom:44px}
.panel{display:none;animation:fadeUp .28s ease}
.panel.active{display:block}
@keyframes fadeUp{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}

/* cards */
.card{background:linear-gradient(180deg,rgba(18,28,44,.82),rgba(10,16,28,.9));border:1px solid var(--line);
  border-radius:var(--radius);padding:20px;box-shadow:0 14px 40px rgba(0,0,0,.28),inset 0 1px 0 rgba(255,255,255,.035);
  backdrop-filter:blur(12px);-webkit-backdrop-filter:blur(12px);position:relative;min-width:0}
.card.glow::before{content:"";position:absolute;inset:0;border-radius:inherit;padding:1px;pointer-events:none;
  background:linear-gradient(140deg,rgba(52,211,153,.34),rgba(96,165,250,.12) 40%,transparent 70%);
  -webkit-mask:linear-gradient(#000 0 0) content-box,linear-gradient(#000 0 0);-webkit-mask-composite:xor;mask-composite:exclude}
h2.sec{font-size:11.5px;font-weight:700;letter-spacing:.12em;text-transform:uppercase;color:var(--muted);margin:0 0 14px;
  display:flex;align-items:center;gap:9px}
h2.sec .count{font-size:10.5px;font-weight:700;letter-spacing:.02em;color:var(--muted);background:rgba(255,255,255,.045);
  border:1px solid var(--line);padding:2px 8px;border-radius:999px}
h2.sec .right{margin-left:auto;display:flex;gap:6px;align-items:center}

/* hero */
.hero-grid{display:grid;grid-template-columns:minmax(0,1.08fr) minmax(0,.92fr);gap:16px;margin-bottom:16px}
@media(max-width:940px){.hero-grid{grid-template-columns:minmax(0,1fr)}}
.radar-card{display:flex;flex-direction:column;gap:16px}
.radar-top{display:flex;gap:20px;align-items:center}
@media(max-width:520px){.radar-top{flex-direction:column;align-items:flex-start}}
.radar{width:148px;height:148px;border-radius:50%;position:relative;flex:none;overflow:hidden;
  background:radial-gradient(circle at 50% 50%, rgba(52,211,153,.12), rgba(8,13,22,.9) 68%);
  border:1px solid rgba(52,211,153,.28);box-shadow:inset 0 0 34px rgba(52,211,153,.10),0 0 40px rgba(52,211,153,.08)}
.radar.off{filter:saturate(.25) brightness(.9);border-color:var(--rose-line)}
.radar-ring{position:absolute;border-radius:50%;border:1px solid rgba(52,211,153,.18);left:50%;top:50%;transform:translate(-50%,-50%)}
.radar-ring.r1{width:62%;height:62%}.radar-ring.r2{width:32%;height:32%}
.radar::before,.radar::after{content:"";position:absolute;background:rgba(52,211,153,.13)}
.radar::before{left:50%;top:8%;bottom:8%;width:1px}
.radar::after{top:50%;left:8%;right:8%;height:1px}
.radar-sweep{position:absolute;inset:0;border-radius:50%;
  background:conic-gradient(from 0deg, rgba(52,211,153,.42) 0deg, rgba(52,211,153,.10) 38deg, transparent 78deg, transparent 360deg);
  animation:sweep 4.2s linear infinite}
.radar.off .radar-sweep{animation:none;opacity:.25}
@keyframes sweep{to{transform:rotate(360deg)}}
.radar-blip{position:absolute;width:6px;height:6px;border-radius:50%;background:#6ee7b7;box-shadow:0 0 10px #34d399;animation:blip 4.2s ease-in-out infinite}
@keyframes blip{0%,100%{opacity:.25}18%{opacity:1}}
.radar-core{position:absolute;left:50%;top:50%;width:40px;height:40px;transform:translate(-50%,-50%);border-radius:50%;
  display:grid;place-items:center;background:rgba(6,12,20,.86);border:1px solid rgba(52,211,153,.42);box-shadow:0 0 18px rgba(52,211,153,.25)}
.radar-core svg{width:18px;height:18px}
.hero-title{font-size:20px;font-weight:700;letter-spacing:-.02em;line-height:1.2;margin:0 0 6px}
.hero-sub{color:var(--muted);font-size:13px;line-height:1.55}
.hero-sub b{color:var(--txt);font-weight:600}
.hero-facts{display:flex;flex-wrap:wrap;gap:8px;margin-top:12px}
.fact{font:12px/1.3 var(--mono);color:var(--muted);background:rgba(255,255,255,.035);border:1px solid var(--line);
  padding:5px 9px;border-radius:8px}
.fact b{color:var(--txt);font-weight:600}
@keyframes spin{to{transform:rotate(360deg)}}
.spin{animation:spin 1.1s linear infinite}

/* vault */
.vault-head{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:12px;flex-wrap:wrap}
.vault-head h2.sec{margin:0}
.addr-list{display:grid;gap:7px}
.addr{display:flex;align-items:center;gap:10px;padding:8px 10px;border-radius:11px;background:rgba(255,255,255,.028);border:1px solid var(--line)}
.addr .net{font-size:10px;font-weight:700;letter-spacing:.07em;text-transform:uppercase;color:var(--muted);width:74px;flex:none}
.addr code{font:12px/1.3 var(--mono);color:#c9d6e6;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1;min-width:0}
.icon-btn{appearance:none;background:rgba(255,255,255,.04);border:1px solid var(--line);color:var(--muted);width:28px;height:28px;border-radius:8px;
  display:grid;place-items:center;cursor:pointer;flex:none;transition:.15s}
.icon-btn:hover{color:var(--txt);background:rgba(255,255,255,.09);border-color:var(--line-strong)}
.bal-list{margin-top:14px;display:grid;gap:2px}
.bal-row{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:9px 0;border-bottom:1px solid rgba(148,163,184,.08)}
.bal-row:last-child{border-bottom:none}
.bal-left{display:flex;align-items:center;gap:11px;min-width:0}
.bal-sym{font-weight:650}
.bal-sub{font-size:11.5px;color:var(--muted)}
.bal-amt{font-family:var(--mono);font-size:12.5px;font-weight:600;font-variant-numeric:tabular-nums;white-space:nowrap}
.vault-empty{padding:18px 14px;text-align:center;color:var(--dim);border:1px dashed rgba(148,163,184,.2);border-radius:12px;background:rgba(6,10,18,.35);margin-top:12px;font-size:13px}
.vault-empty b{display:block;color:var(--muted);font-weight:600;margin-bottom:2px}
.vault-foot{display:flex;justify-content:space-between;gap:10px;flex-wrap:wrap;color:var(--dim);font-size:11.5px;margin-top:10px}

/* badges */
.chain-badge{width:34px;height:34px;border-radius:10px;display:grid;place-items:center;font-size:10px;font-weight:800;letter-spacing:.03em;flex:none;
  background:var(--badge-bg,rgba(96,165,250,.12));border:1px solid var(--badge-bd,rgba(96,165,250,.3));color:var(--badge-fg,#bfdbfe);text-transform:uppercase}
.chain-badge.sm{width:26px;height:26px;border-radius:8px;font-size:9px}
.c-eth{--badge-bg:rgba(99,102,241,.16);--badge-bd:rgba(129,140,248,.38);--badge-fg:#c7d2fe}
.c-bsc{--badge-bg:rgba(250,204,21,.13);--badge-bd:rgba(250,204,21,.36);--badge-fg:#fde68a}
.c-pol{--badge-bg:rgba(168,85,247,.15);--badge-bd:rgba(192,132,252,.38);--badge-fg:#e9d5ff}
.c-arb{--badge-bg:rgba(56,189,248,.14);--badge-bd:rgba(56,189,248,.36);--badge-fg:#bae6fd}
.c-op{--badge-bg:rgba(251,113,133,.14);--badge-bd:rgba(251,113,133,.36);--badge-fg:#fecdd3}
.c-base{--badge-bg:rgba(59,130,246,.16);--badge-bd:rgba(96,165,250,.4);--badge-fg:#bfdbfe}
.c-avax{--badge-bg:rgba(239,68,68,.15);--badge-bd:rgba(248,113,113,.38);--badge-fg:#fecaca}
.c-trx{--badge-bg:rgba(239,68,68,.13);--badge-bd:rgba(248,113,113,.34);--badge-fg:#fecaca}
.c-sol{--badge-bg:rgba(52,211,153,.13);--badge-bd:rgba(52,211,153,.36);--badge-fg:#a7f3d0}
.c-btc{--badge-bg:rgba(245,158,11,.14);--badge-bd:rgba(251,191,36,.38);--badge-fg:#fde68a}

/* KPIs */
.kpis{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:12px;margin-bottom:16px}
@media(max-width:980px){.kpis{grid-template-columns:repeat(3,minmax(0,1fr))}}
@media(max-width:580px){.kpis{grid-template-columns:repeat(2,minmax(0,1fr))}}
.kpi{position:relative;overflow:hidden;min-width:0;background:linear-gradient(180deg,rgba(18,28,44,.82),rgba(10,16,28,.9));border:1px solid var(--line);
  border-radius:15px;padding:15px 16px;box-shadow:0 10px 26px rgba(0,0,0,.22),inset 0 1px 0 rgba(255,255,255,.03)}
.kpi::after{content:"";position:absolute;left:0;right:0;top:0;height:2px;background:linear-gradient(90deg,var(--kpi-c,var(--blue)),transparent 75%);opacity:.75}
.kpi .l{font-size:10.5px;font-weight:700;letter-spacing:.11em;text-transform:uppercase;color:var(--muted)}
.kpi .n{font-size:29px;font-weight:750;letter-spacing:-.03em;margin-top:5px;line-height:1.05;font-variant-numeric:tabular-nums;font-family:var(--sans)}
.kpi .h{font-size:11.5px;color:var(--dim);margin-top:4px}
.kpi.green{--kpi-c:var(--emerald)} .kpi.green .n{color:var(--emerald)}
.kpi.amber{--kpi-c:var(--amber)} .kpi.amber .n{color:var(--amber)}
.kpi.violet{--kpi-c:var(--violet)} .kpi.violet .n{color:var(--violet)}
.kpi.cyan{--kpi-c:var(--cyan)} .kpi.cyan .n{color:var(--cyan)}
.kpi.blue{--kpi-c:var(--blue)} .kpi.blue .n{color:var(--blue)}

/* charts */
.charts{display:grid;grid-template-columns:minmax(0,1.45fr) minmax(0,1fr);gap:16px;margin-bottom:16px}
@media(max-width:980px){.charts{grid-template-columns:minmax(0,1fr)}}
.chart-head{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;margin-bottom:10px;flex-wrap:wrap}
.chart-head h2.sec{margin:0 0 3px}
.chart-sub{font-size:12px;color:var(--dim)}
.chart-box{position:relative;height:238px}
.legend{display:flex;flex-wrap:wrap;gap:6px 12px;font-size:11.5px;color:var(--muted)}
.legend span{display:inline-flex;align-items:center;gap:6px}
.legend i{width:8px;height:8px;border-radius:50%;display:inline-block}
.mix-wrap{display:grid;grid-template-columns:minmax(0,1fr) 168px;gap:12px;align-items:center}
@media(max-width:520px){.mix-wrap{grid-template-columns:1fr}}
.mix-legend{display:grid;gap:7px;align-content:center}
.mix-item{display:flex;align-items:center;gap:8px;font-size:12.5px;color:var(--muted)}
.mix-item b{margin-left:auto;color:var(--txt);font-weight:650;font-variant-numeric:tabular-nums}
.mix-item i{width:8px;height:8px;border-radius:3px;flex:none}
.donut-center{position:absolute;inset:0;display:grid;place-items:center;pointer-events:none;text-align:center}
.donut-center b{display:block;font-size:24px;font-weight:750;letter-spacing:-.02em;line-height:1.1}
.donut-center span{font-size:10px;font-weight:700;letter-spacing:.12em;text-transform:uppercase;color:var(--dim)}

/* lists / tables */
.grid2{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px;margin-bottom:16px}
@media(max-width:940px){.grid2{grid-template-columns:minmax(0,1fr)}}
.tbl-wrap{overflow-x:auto;border:1px solid var(--line);border-radius:13px;background:rgba(6,10,18,.5)}
table{width:100%;border-collapse:separate;border-spacing:0;font-size:13px}
th{text-align:left;padding:10px 12px;font-size:10.5px;font-weight:700;letter-spacing:.09em;text-transform:uppercase;color:var(--dim);
  background:rgba(255,255,255,.025);border-bottom:1px solid var(--line);white-space:nowrap;position:sticky;top:0}
td{padding:11px 12px;border-bottom:1px solid rgba(148,163,184,.075);vertical-align:top;word-break:break-word}
tr:last-child td{border-bottom:none}
tbody tr{transition:background .12s}
tbody tr:hover td{background:rgba(255,255,255,.024)}
.ts{color:var(--muted);white-space:nowrap;font-size:12px;font-variant-numeric:tabular-nums}
.sub{color:var(--dim);font-size:11px;margin-top:1px}
.mono{font-family:var(--mono);font-size:11.5px;color:#b8c7da}
.amount{font-weight:650;font-variant-numeric:tabular-nums;white-space:nowrap}
.detail{color:#b9c6d6;font-size:12.5px;line-height:1.5;max-width:560px}
.empty{padding:26px 16px;text-align:center;color:var(--dim);border:1px dashed rgba(148,163,184,.2);border-radius:13px;background:rgba(6,10,18,.32);font-size:13px}
.empty b{display:block;color:var(--muted);font-weight:600;margin-bottom:3px;font-size:13.5px}
.empty.sm{padding:16px 12px}
.pill{display:inline-flex;align-items:center;gap:5px;padding:2.5px 9px;border-radius:999px;font-size:11px;font-weight:650;letter-spacing:.01em;
  border:1px solid var(--line);background:rgba(255,255,255,.04);color:var(--muted);white-space:nowrap;text-transform:capitalize}
.pill.swept,.pill.ok,.pill.delivered{color:var(--emerald);border-color:var(--emerald-line);background:var(--emerald-soft)}
.pill.funded,.pill.pending,.pill.dry_run,.pill.warn,.pill.update{color:var(--amber);border-color:var(--amber-line);background:var(--amber-soft)}
.pill.error,.pill.bad,.pill.undelivered,.pill.source_failure{color:var(--rose);border-color:var(--rose-line);background:var(--rose-soft)}
.pill.unswepable{color:var(--violet);border-color:var(--violet-line);background:var(--violet-soft)}
.pill.new,.pill.info,.pill.destination,.pill.heartbeat{color:var(--blue);border-color:var(--blue-line);background:var(--blue-soft)}
.pill.empty,.pill.invalid{color:var(--dim)}

/* toolbar */
.toolbar{display:flex;gap:10px;align-items:center;justify-content:space-between;flex-wrap:wrap;margin-bottom:12px}
.search{position:relative;flex:1;min-width:200px;max-width:360px}
.search svg{position:absolute;left:11px;top:50%;transform:translateY(-50%);width:14px;height:14px;color:var(--dim);pointer-events:none}
.search input{width:100%;background:rgba(6,10,18,.6);border:1px solid var(--line);border-radius:10px;color:var(--txt);
  padding:8px 12px 8px 32px;font:12.5px var(--sans);outline:none;transition:.15s}
.search input:focus{border-color:var(--emerald-line);box-shadow:0 0 0 3px rgba(52,211,153,.10)}
.search input::placeholder{color:var(--dim)}
.filters{display:flex;gap:6px;flex-wrap:wrap}
.filter{appearance:none;background:rgba(255,255,255,.03);border:1px solid var(--line);color:var(--muted);padding:6px 11px;border-radius:999px;font-size:11.5px;font-weight:600;cursor:pointer;transition:.15s}
.filter:hover{color:var(--txt);border-color:var(--line-strong)}
.filter.active{color:var(--emerald);border-color:var(--emerald-line);background:var(--emerald-soft)}
.hide{display:none!important}

/* totals strip */
.totals{display:flex;gap:10px;flex-wrap:wrap;margin-bottom:14px}
.total{display:flex;align-items:center;gap:10px;padding:9px 13px;border-radius:12px;background:rgba(255,255,255,.03);border:1px solid var(--line)}
.total .amt{font-weight:700;font-variant-numeric:tabular-nums}
.total .sym{color:var(--muted);font-size:12px}

/* system */
.sys-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px;margin-bottom:16px}
@media(max-width:940px){.sys-grid{grid-template-columns:minmax(0,1fr)}}
.kv{display:grid;grid-template-columns:auto 1fr;gap:10px 18px;font-size:13px}
.kv .k{color:var(--muted)}
.kv .v{text-align:right;font-weight:550}
.kv .v .pill{margin-left:4px}
.notice{display:flex;gap:10px;align-items:flex-start;padding:12px 14px;border-radius:12px;border:1px solid var(--amber-line);
  background:var(--amber-soft);color:#fde68a;font-size:12.5px;line-height:1.5}
.notice.blue{border-color:var(--cyan-line);background:var(--cyan-soft);color:#bae6fd}
.cmd{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px}
@media(max-width:760px){.cmd{grid-template-columns:1fr}}
.cmd code{display:block;padding:9px 12px;border-radius:10px;background:rgba(5,9,16,.75);border:1px solid var(--line);
  font:11.5px/1.45 var(--mono);color:#c7d5e6;white-space:pre-wrap;word-break:break-all}
.sec-list{display:grid;gap:8px;font-size:13px;color:#c3d0df}
.sec-list div{display:flex;gap:9px;align-items:flex-start}
.sec-list svg{width:15px;height:15px;flex:none;margin-top:2px;color:var(--emerald)}

/* footer / toast */
.foot{display:flex;justify-content:space-between;gap:14px;flex-wrap:wrap;color:var(--dim);font-size:11.5px;margin-top:18px}
.toast{position:fixed;right:20px;bottom:20px;padding:10px 15px;border-radius:11px;background:#111c2c;border:1px solid var(--line-strong);
  color:var(--txt);font-size:13px;box-shadow:0 14px 34px rgba(0,0,0,.45);opacity:0;transform:translateY(10px);transition:.22s;pointer-events:none;z-index:50}
.toast.show{opacity:1;transform:none}
@media(prefers-reduced-motion:reduce){body::after,.radar-sweep,.radar-blip,.chip.ok .dot{animation:none!important}}
@media(max-width:640px){
  .wrap{padding:0 14px}
  main.wrap{padding-top:16px}
  .clock{display:none}
  .card{padding:16px}
  .top-right{width:100%;justify-content:space-between}
  .chips{flex:1;min-width:0}
  .hero-title{font-size:18px}
  .hero-facts{gap:6px}
  .fact{font-size:11px;padding:4px 7px}
  .kpi{padding:13px 13px}
  .kpi .l{font-size:9.5px;letter-spacing:.05em}
  .kpi .n{font-size:25px}
  .mix-wrap{grid-template-columns:minmax(0,1fr) 128px}
  .donut-center b{font-size:20px}
  .foot{font-size:11px}
}
"""

LOGO_SVG = ('<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="#6ee7b7" stroke-width="1.9" '
            'stroke-linecap="round" stroke-linejoin="round"><path d="M12 2.5l7.5 3.2v5.6c0 4.6-3.1 8.4-7.5 10.2-4.4-1.8-7.5-5.6-7.5-10.2V5.7L12 2.5z"/>'
            '<path d="M12.6 7.6l-3.4 5h2.7l-.5 3.8 3.4-5h-2.7l.5-3.8z" fill="#6ee7b7" stroke="none"/></svg>')
CORE_SVG = ('<svg viewBox="0 0 24 24" fill="none" stroke="#6ee7b7" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
            '<path d="M13 2L4.5 13.5H11L10 22l8.5-11.5H12L13 2z"/></svg>')
COPY_SVG = ('<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
            'stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="12" height="12" rx="2"/>'
            '<path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>')
SEARCH_SVG = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" '
              'stroke-linejoin="round"><circle cx="11" cy="11" r="7"/><path d="M21 21l-4.3-4.3"/></svg>')
CHECK_SVG = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" '
             'stroke-linejoin="round"><path d="M20 6L9 17l-5-5"/></svg>')
REFRESH_SVG = ('<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
               'stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><path d="M21 3v6h-6"/></svg>')

CHAIN_CSS = {"ethereum": "c-eth", "bsc": "c-bsc", "polygon": "c-pol", "arbitrum": "c-arb", "optimism": "c-op",
             "base": "c-base", "avalanche": "c-avax", "tron": "c-trx", "solana": "c-sol", "bitcoin": "c-btc",
             "linea": "c-eth", "scroll": "c-arb", "gnosis": "c-sol", "sonic": "c-pol", "celo": "c-bsc",
             "zksync": "c-base", "mantle": "c-sol", "unichain": "c-op", "berachain": "c-bsc",
             "worldchain": "c-arb", "cronos": "c-base", "mode": "c-sol", "polygon_zkevm": "c-pol",
             "zora": "c-pol", "ink": "c-pol", "monad": "c-pol", "hyperevm": "c-sol", "plasma": "c-arb"}
CHAIN_LABEL = {"ethereum": "ETH", "bsc": "BSC", "polygon": "POL", "arbitrum": "ARB", "optimism": "OP",
               "base": "BASE", "avalanche": "AVAX", "tron": "TRX", "solana": "SOL", "bitcoin": "BTC",
               "linea": "LN", "scroll": "SCR", "gnosis": "GNO", "sonic": "S", "celo": "CELO",
               "zksync": "ZK", "mantle": "MNT", "unichain": "UNI", "berachain": "BERA",
               "worldchain": "WLD", "cronos": "CRO", "mode": "MODE", "polygon_zkevm": "PZK",
               "zora": "ZORA", "ink": "INK", "monad": "MON", "hyperevm": "HYPE", "plasma": "XPL"}
STATUS_COLORS = {"swept": "#34d399", "funded": "#fbbf24", "pending": "#f59e0b", "unswepable": "#a78bfa",
                 "error": "#fb7185", "dry_run": "#60a5fa", "new": "#38bdf8", "empty": "#475569", "invalid": "#334155"}
EVENT_LABEL = {"sweep": "Sweep", "sweep_pending": "Pending", "funded": "Funded", "destination": "Vault",
               "error": "Error", "source_failure": "Source", "heartbeat": "Heartbeat", "update": "Update"}


def _esc(v):
    return html.escape(str(v if v is not None else ""))


def _ts(v, fmt="%Y-%m-%d %H:%M:%S"):
    try:
        return time.strftime(fmt, time.localtime(int(v)))
    except Exception:  # noqa: BLE001
        return "—"


def _ago(v, now=None):
    try:
        now = time.time() if now is None else now
        d = max(0, int(now - int(v)))
    except Exception:  # noqa: BLE001
        return ""
    if d < 60:
        return "%ds ago" % d
    if d < 3600:
        return "%dm ago" % (d // 60)
    if d < 86400:
        return "%dh ago" % (d // 3600)
    return "%dd ago" % (d // 86400)


def _short(s, head=10, tail=8):
    s = str(s or "")
    if len(s) <= head + tail + 3:
        return s
    return s[:head] + "…" + s[-tail:]


def _link(url, text):
    if url and (url.startswith("https://") or url.startswith("http://")):
        return '<a href="%s" target="_blank" rel="noopener noreferrer">%s</a>' % (_esc(url), _esc(text))
    return _esc(text)


def _pill(status, label=None):
    s = str(status or "unknown").lower().replace(" ", "_")
    cls = s if s in ("swept", "funded", "pending", "dry_run", "error", "unswepable", "new", "empty", "invalid",
                     "ok", "warn", "bad", "info", "update", "delivered", "undelivered", "heartbeat",
                     "destination", "source_failure") else "info"
    return '<span class="pill %s">%s</span>' % (cls, _esc(label if label is not None else status))


def _chain_badge(chain, small=False):
    c = str(chain or "").lower()
    return '<div class="chain-badge %s%s">%s</div>' % (
        CHAIN_CSS.get(c, "c-eth"), " sm" if small else "", _esc(CHAIN_LABEL.get(c, (c or "?")[:4])))


def _copy_btn(text, label="Copy"):
    return ('<button class="icon-btn" type="button" data-copy="%s" aria-label="%s" title="Copy">%s</button>'
            % (_esc(text), _esc(label), COPY_SVG))


def _event_pill(kind):
    k = str(kind or "").lower()
    return '<span class="pill %s">%s</span>' % (
        k if k in EVENT_LABEL else "info", _esc(EVENT_LABEL.get(k, kind or "event")))


SOURCE_LABELS = (
    ("github", "GitHub"), ("twitter", "X / Twitter"), ("farcaster", "Farcaster"),
    ("lens", "Lens"), ("bluesky", "Bluesky"), ("mastodon", "Mastodon"),
    ("gists", "Gists"), ("hackernews", "Hacker News"), ("fourchan", "4chan"),
    ("stackexchange", "Stack Exchange"), ("inbox", "Inbox"),
)


def _source_pills(st):
    a = st["agent"]
    src = a.get("sources") or {}
    out = []
    for key, label in SOURCE_LABELS:
        if not (st["sources_configured"].get(key)):
            continue
        info = src.get(key) or {}
        fails = int(info.get("consecutive_failures") or 0)
        nxt = info.get("next_run_in")
        if fails:
            cls, note = "warn", "%d fail%s" % (fails, "s" if fails != 1 else "")
        else:
            cls, note = "ok", ("next in %ss" % nxt) if nxt is not None else "active"
        out.append('<span class="chip %s"><span class="dot"></span>%s · %s</span>' % (cls, _esc(label), _esc(note)))
    return "".join(out)


def render_html(st, read_only=False):
    a = st["agent"]
    stats = st["stats"]
    by = stats.get("candidates_by_status") or {}
    total = int(stats.get("candidates_total", 0) or 0)
    swept_n = sum(t["count"] for t in st["swept_totals"])
    pending_n = int(by.get("funded", 0) or 0) + int(by.get("pending", 0) or 0) + int(by.get("error", 0) or 0)
    unsw_n = int(by.get("unswepable", 0) or 0)
    events = st.get("recent_events") or []
    sweeps = st.get("recent_sweeps") or []
    cands = st.get("candidates_interesting") or []
    now = st["now"]

    # ---- chips (live-updatable) ----
    mode_cls = "warn" if st["dry_run"] else "ok"
    agent_cls = "ok" if a["alive"] else "bad"
    agent_txt = "Agent online" if a["alive"] else ("Agent offline" if not a.get("heartbeat_ts") else "Heartbeat stale")
    chips = [
        '<span class="chip %s" id="chip-mode"><span class="dot"></span>%s</span>' % (
            mode_cls, "DRY RUN" if st["dry_run"] else "LIVE"),
        ('<span class="chip warn" id="chip-paused"><span class="dot"></span>PAUSED</span>' if st["paused"] else ""),
        '<span class="chip %s" id="chip-agent"><span class="dot"></span><span id="chip-agent-txt">%s</span></span>' % (
            agent_cls, _esc(agent_txt)),
        '<span class="chip info"><span class="dot"></span><span id="chip-cycles">%s</span> cycles</span>' % _esc(a.get("cycles") or 0),
    ]
    if read_only:
        chips.append('<span class="chip info" title="Read-only mirror of the GitHub cloud runner state; control via Telegram bot">'
                     '<span class="dot"></span>CLOUD SNAPSHOT</span>')

    parts = ['<!doctype html><html lang="en"><head><meta charset="utf-8">',
             '<meta name="viewport" content="width=device-width,initial-scale=1">',
             '<meta name="color-scheme" content="dark">',
             '<title>Leak Sweeper · Mission Control</title><link rel="icon" href="/favicon.ico">',
             '<style>%s%s</style></head><body>' % (FONT_FACES, CSS)]

    # ---- top bar ----
    paused_btn = ""
    if not read_only:
        paused_btn = ('<button class="btn warn" id="btn-pause" onclick="act(\'resume\', this)">▶ Resume</button>'
                      if st["paused"] else
                      '<button class="btn" id="btn-pause" onclick="act(\'pause\', this)">❚❚ Pause</button>')
    parts.append(
        '<header class="topbar"><div class="wrap topbar-in">'
        '<div class="brand"><div class="logo">%s</div><div><div class="eyebrow">Mission Control</div>'
        '<h1>Leak Sweeper</h1></div></div>'
        '<div class="top-right"><div class="clock"><b id="clock-local">--:--:--</b><span id="clock-date">local time</span></div>'
        '<div class="chips">%s</div><div class="actions">%s'
        '<button class="btn primary" onclick="location.reload()">%s Refresh</button></div></div></div>'
        '<nav class="wrap tabs" role="tablist" aria-label="Dashboard sections">'
        '<button class="tab" role="tab" data-tab="overview" aria-selected="true">Overview</button>'
        '<button class="tab" role="tab" data-tab="sweeps" aria-selected="false">Sweeps <span class="badge">%d</span></button>'
        '<button class="tab" role="tab" data-tab="candidates" aria-selected="false">Candidates <span class="badge">%d</span></button>'
        '<button class="tab" role="tab" data-tab="alerts" aria-selected="false">Alerts <span class="badge">%d</span></button>'
        '<button class="tab" role="tab" data-tab="system" aria-selected="false">System</button>'
        '</nav></header>' % (
            LOGO_SVG, "".join(chips), paused_btn, REFRESH_SVG, swept_n, len(cands), len(events)))

    parts.append('<main class="wrap">')

    # ================= OVERVIEW =================
    parts.append('<section class="panel active" data-panel="overview" role="tabpanel">')

    last_stats = a.get("last_cycle_stats") or {}
    cycle_txt = ("%s docs · %s candidates · %s rechecked" % (
        last_stats.get("docs", 0), last_stats.get("candidates", 0), last_stats.get("rechecked", 0))
        if last_stats else "no cycle yet")
    radar_cls = "" if a["alive"] else " off"
    parts.append(
        '<div class="hero-grid">'
        '<div class="card glow radar-card">'
        '<div class="radar-top"><div class="radar%s" aria-hidden="true"><div class="radar-sweep"></div>'
        '<div class="radar-ring r1"></div><div class="radar-ring r2"></div>'
        '<div class="radar-blip" style="top:29%%;left:65%%"></div>'
        '<div class="radar-blip" style="top:62%%;left:34%%;animation-delay:1.6s"></div>'
        '<div class="radar-core">%s</div></div>'
        '<div><h2 class="hero-title" id="hero-title">%s</h2>'
        '<div class="hero-sub">Last cycle <b id="hero-last-cycle">%s</b> · <span id="hero-cycle-stats">%s</span></div>'
        '<div class="hero-facts"><span class="fact">PID <b id="hero-pid">%s</b></span>'
        '<span class="fact"><b id="hero-cycles">%s</b> cycles</span>'
        '<span class="fact">uptime <b>%s</b></span></div></div></div>'
        '<div><h2 class="sec">Data sources</h2><div class="chips" id="source-chips" style="gap:7px">%s</div></div>'
        '</div>'
        '<div class="card vault-card"><div class="vault-head"><h2 class="sec">Destination vault '
        '<span class="count">fresh · mnemonic stored offline-only</span></h2></div>'
        '%s%s<div class="vault-foot"><span>checked %s · %s</span><span>hot wallet — keep swept funds minimal here</span></div>'
        '</div></div>' % (
            radar_cls, CORE_SVG,
            "Agent is monitoring &amp; sweeping" if a["alive"] else "Agent is not reporting",
            _esc(_ts(a.get("last_cycle_ts"))) if a.get("last_cycle_ts") else "never",
            _esc(cycle_txt), _esc(a.get("pid") or "—"), _esc(a.get("cycles") or 0),
            _esc(_ago(a.get("started_at"), now)) if a.get("started_at") else "—",
            _source_pills(st),
            _render_addresses(st), _render_balances(st),
            _esc(_ts(st["destination"].get("checked_at"))) if st["destination"].get("checked_at") else "not yet",
            _esc(_ago(st["destination"].get("checked_at"), now)) if st["destination"].get("checked_at") else "pending",
        ))

    # KPI row
    kpis = [
        ("Candidates", total, "%d empty · %d new" % (int(by.get("empty", 0) or 0), int(by.get("new", 0) or 0)), "blue", "candidates"),
        ("Sweeps confirmed", swept_n, "across every chain", "green", "swept"),
        ("Funds pending", pending_n, "funded / pending / error", "amber" if pending_n else "", "pending"),
        ("Unsweepable", unsw_n, "hijacked / nonce traps", "violet", "unswepable"),
        ("Secrets stored", int(st.get("secret_store", 0) or 0), "encrypted at rest", "cyan", "secrets"),
    ]
    parts.append('<div class="kpis">' + "".join(
        '<div class="kpi %s"><div class="l">%s</div><div class="n" id="kpi-%s">%s</div><div class="h" id="kpi-%s-h">%s</div></div>' % (
            cls, _esc(lbl), key, _esc(num), key, _esc(hint)) for lbl, num, hint, cls, key in kpis) + "</div>")

    # Charts
    hours = (st.get("activity") or {}).get("hours") or []
    parts.append(
        '<div class="charts">'
        '<div class="card"><div class="chart-head"><div><h2 class="sec">Discovery activity</h2>'
        '<div class="chart-sub">Hourly · last 24 hours</div></div>'
        '<div class="legend"><span><i style="background:#34d399"></i>Candidates</span>'
        '<span><i style="background:#a78bfa"></i>Alerts</span><span><i style="background:#fbbf24"></i>Sweeps</span></div></div>'
        '<div class="chart-box"><canvas id="chart-activity" aria-label="Hourly candidates, alerts and sweeps"></canvas></div></div>'
        '<div class="card"><div class="chart-head"><div><h2 class="sec">Candidate mix</h2>'
        '<div class="chart-sub">Status distribution</div></div></div>'
        '<div class="mix-wrap"><div class="chart-box" style="height:210px"><canvas id="chart-mix" aria-label="Candidate status mix"></canvas>'
        '<div class="donut-center"><div><b>%s</b><span>Total</span></div></div></div>'
        '<div class="mix-legend" id="mix-legend">%s</div></div></div></div>' % (
            _esc(total), _render_mix_legend(by, total)))

    # Recent sweeps + alerts preview
    parts.append('<div class="grid2">')
    parts.append('<div class="card"><h2 class="sec">Recent sweeps <span class="count">%d</span>'
                 '<span class="right"><button class="btn ghost" onclick="showTab(\'sweeps\')">View all</button></span></h2>' % len(sweeps))
    if sweeps:
        rows = ""
        for s in sweeps[:5]:
            rows += ('<tr><td class="ts">%s<div class="sub">%s</div></td><td>%s</td>'
                     '<td><span class="amount">%s %s</span></td><td class="mono">%s</td><td>%s</td></tr>') % (
                _esc(_ago(s["ts"], now)), _esc(_ts(s["ts"], "%H:%M:%S")), _chain_badge(s["chain"], small=True) + " " + _esc(s["chain"]),
                _esc(s["amount"]), _esc(s["symbol"]), _link(s["url"], _short(s["txid"])), _link(s["url"], "explorer ↗"))
        parts.append('<div class="tbl-wrap"><table><thead><tr><th>When</th><th>Chain</th><th>Amount</th><th>Tx</th><th></th></tr></thead>'
                     '<tbody>%s</tbody></table></div>' % rows)
    else:
        parts.append('<div class="empty sm"><b>No confirmed sweeps yet</b>Leaked keys with sweepable funds will appear here instantly.</div>')
    parts.append('</div>')

    parts.append('<div class="card"><h2 class="sec">Latest alerts <span class="count">%d</span>'
                 '<span class="right"><button class="btn ghost" onclick="showTab(\'alerts\')">View all</button></span></h2>' % len(events))
    if events:
        rows = ""
        for e in events[:5]:
            rows += ('<tr><td class="ts">%s<div class="sub">%s</div></td><td>%s</td><td><b>%s</b>'
                     '<div class="sub">%s</div></td><td>%s</td></tr>') % (
                _esc(_ago(e["ts"], now)), _esc(_ts(e["ts"], "%H:%M:%S")), _event_pill(e["kind"]), _esc(e["title"]),
                _esc((e.get("message") or "").splitlines()[0][:90]) if e.get("message") else "",
                _pill("delivered", "delivered") if e["delivered"] else _pill("undelivered", "undelivered"))
        parts.append('<div class="tbl-wrap"><table><thead><tr><th>When</th><th>Type</th><th>Event</th><th>Delivery</th></tr></thead>'
                     '<tbody>%s</tbody></table></div>' % rows)
    else:
        parts.append('<div class="empty sm"><b>No notifications yet</b>Sweeps, funding, arrivals and heartbeats are reported here.</div>')
    parts.append('</div></div>')
    parts.append('</section>')

    # ================= SWEEPS =================
    parts.append('<section class="panel" data-panel="sweeps" role="tabpanel">')
    parts.append('<div class="card"><h2 class="sec">Confirmed sweeps <span class="count">%d</span></h2>' % len(sweeps))
    if st["swept_totals"]:
        parts.append('<div class="totals">' + "".join(
            '<div class="total">%s<div><span class="amt">%s</span> <span class="sym">%s</span>'
            '<div class="sub">%s · %d tx</div></div></div>' % (
                _chain_badge(t["chain"], small=True), _esc(t["amount"]), _esc(t["symbol"]),
                _esc(t["chain"]), int(t["count"])) for t in st["swept_totals"]) + "</div>")
    if sweeps:
        rows = ""
        for s in sweeps:
            rows += ('<tr><td class="ts">%s<div class="sub">%s</div></td><td>%s %s</td><td><span class="amount">%s %s</span></td>'
                     '<td class="mono">%s</td><td class="mono">%s</td><td class="mono">%s</td><td class="detail">%s</td></tr>') % (
                _esc(_ts(s["ts"])), _esc(_ago(s["ts"], now)), _chain_badge(s["chain"], small=True), _esc(s["chain"]),
                _esc(s["amount"]), _esc(s["symbol"]), _esc(_short(s["from"])), _esc(_short(s["to"])),
                _link(s["url"], _short(s["txid"])), _esc((s.get("detail") or "")[:220]))
        parts.append('<div class="tbl-wrap"><table><thead><tr><th>Time</th><th>Chain</th><th>Amount</th>'
                     '<th>From (leaked address)</th><th>To</th><th>Transaction</th><th>Detail</th></tr></thead>'
                     '<tbody>%s</tbody></table></div>' % rows)
    else:
        parts.append('<div class="empty"><b>No confirmed sweeps yet</b>'
                     'The moment a leaked key with sweepable funds is found, it is swept, verified and recorded here.</div>')
    parts.append('</div></section>')

    # ================= CANDIDATES =================
    statuses = []
    for k, v in sorted(by.items(), key=lambda kv: -int(kv[1] or 0)):
        if k not in ("empty", "invalid"):
            statuses.append(k)
    parts.append('<section class="panel" data-panel="candidates" role="tabpanel">')
    parts.append('<div class="card"><h2 class="sec">Candidates needing attention <span class="count">%d</span></h2>' % len(cands))
    if cands:
        parts.append('<div class="toolbar"><div class="search">%s<input type="search" placeholder="Search kind, source, status, detail…" '
                     'data-filter-table="cand-table" aria-label="Search candidates"></div><div class="filters" data-filter-group="cand-table">'
                     '<button class="filter active" data-status="all">All</button>%s</div></div>' % (
                         SEARCH_SVG, "".join('<button class="filter" data-status="%s">%s</button>' % (
                             _esc(s), _esc(s.replace("_", " "))) for s in statuses)))
        rows = ""
        for c in cands:
            rows += ('<tr data-status="%s"><td class="ts">%s<div class="sub">%s</div></td><td>%s</td><td>%s</td>'
                     '<td>%s</td><td class="detail">%s</td></tr>') % (
                _esc(c["status"]), _esc(_ts(c["last_checked"])), _esc(_ago(c["last_checked"], now)),
                _pill(c["status"]), _esc(c["kind"]), _link(c["ref"], (c["source"] or "source") + " ↗"),
                _esc((c["detail"] or "")[:520]))
        parts.append('<div class="tbl-wrap"><table id="cand-table"><thead><tr><th>Checked</th><th>Status</th><th>Kind</th>'
                     '<th>Source</th><th>Detail</th></tr></thead><tbody>%s</tbody></table></div>' % rows)
        parts.append('<div class="empty sm hide" id="cand-noresults"><b>No matches</b>Try a different search or filter.</div>')
    else:
        parts.append('<div class="empty"><b>All clear</b>Nothing pending, funded or unsweepable right now.</div>')
    parts.append('</div></section>')

    # ================= ALERTS =================
    parts.append('<section class="panel" data-panel="alerts" role="tabpanel">')
    parts.append('<div class="card"><h2 class="sec">Recent notifications <span class="count">%d</span></h2>' % len(events))
    if events:
        parts.append('<div class="toolbar"><div class="search">%s<input type="search" placeholder="Search alerts, messages, channels…" '
                     'data-filter-table="alerts-table" aria-label="Search alerts"></div>'
                     '<div class="filters"><button class="filter active" data-status="all" data-filter-group="alerts-table">All</button>'
                     '<button class="filter" data-status="delivered" data-filter-group="alerts-table">Delivered</button>'
                     '<button class="filter" data-status="undelivered" data-filter-group="alerts-table">Undelivered</button></div></div>' % SEARCH_SVG)
        rows = ""
        for e in events:
            state = "delivered" if e["delivered"] else "undelivered"
            chans = (" · " + _esc(e["channels"])) if e["channels"] else ""
            rows += ('<tr data-status="%s"><td class="ts">%s<div class="sub">%s</div></td><td>%s</td>'
                     '<td><b>%s</b><div class="detail" style="margin-top:4px">%s</div>%s</td><td>%s<div class="sub">%s</div></td></tr>') % (
                state, _esc(_ts(e["ts"])), _esc(_ago(e["ts"], now)), _event_pill(e["kind"]), _esc(e["title"]),
                _esc((e["message"] or "")[:520]).replace("\n", "<br>"),
                (" " + _link(e["url"], "open ↗")) if e.get("url") else "",
                _pill(state, state), chans.lstrip(" ·") or "—")
        parts.append('<div class="tbl-wrap"><table id="alerts-table"><thead><tr><th>Time</th><th>Type</th><th>Event</th>'
                     '<th>Delivery</th></tr></thead><tbody>%s</tbody></table></div>' % rows)
        parts.append('<div class="empty sm hide" id="alerts-noresults"><b>No matches</b>Try a different search or filter.</div>')
    else:
        parts.append('<div class="empty"><b>No notifications yet</b>Alerts for sweeps, funding, destination arrivals, updates '
                     'and the daily heartbeat will show up here.</div>')
    parts.append('</div></section>')

    # ================= SYSTEM =================
    src_rows = ""
    for key, label in SOURCE_LABELS:
        if not st["sources_configured"].get(key):
            continue
        info = (a.get("sources") or {}).get(key) or {}
        fails = int(info.get("consecutive_failures") or 0)
        nxt = info.get("next_run_in")
        age = info.get("last_ok_age_s")
        extra = ""
        if age is not None:
            extra += " · polled %ss ago" % age
        if nxt is not None:
            extra += " · next in %ss" % nxt
        src_rows += '<div class="k">%s</div><div class="v">%s%s</div>' % (
            _esc(label), _pill("ok", "healthy") if not fails else _pill("error", "%d failure(s)" % fails),
            _esc(extra))
    parts.append('<section class="panel" data-panel="system" role="tabpanel">')
    parts.append('<div class="sys-grid">')
    parts.append('<div class="card"><h2 class="sec">System health</h2><div class="kv">'
                 '<div class="k">Notification channels</div><div class="v">%s</div>'
                 '<div class="k">Recheck cadence</div><div class="v">every %ss (active) · %sh (empty)</div>'
                 '<div class="k">Destination monitor</div><div class="v">every %ss</div>'
                 '<div class="k">Last state backup</div><div class="v">%s</div>'
                 '<div class="k">Pending sweep actions</div><div class="v">%s</div>'
                 '<div class="k">Agent process</div><div class="v">%s</div>'
                 '<div class="k">Dashboard</div><div class="v">%s</div>'
                 '<div class="k">Console version</div><div class="v">%s</div>'
                 '</div></div>' % (
                     _esc(", ".join(st["notifications"]["channels"]) or "none"),
                     _esc(st["recheck"].get("active_after_s")), _esc(int(st["recheck"].get("empty_after_s", 0)) // 3600),
                     _esc((st.get("destination_monitor") or {}).get("interval", 120)),
                     _esc(_ts(st["last_backup_ts"])) if st["last_backup_ts"] else "not yet",
                     ('<span class="pill amber">%d</span>' % pending_n) if pending_n else '<span class="pill ok">0</span>',
                     ("pid %s · %s cycles · uptime %s" % (_esc(a.get("pid") or "—"), _esc(a.get("cycles") or 0),
                                                          _esc(_ago(a.get("started_at"), now)) if a.get("started_at") else "—")),
                     _esc(st.get("dashboard") or "disabled") + " · localhost only", _esc(st.get("version") or "1.1")))
    parts.append('<div class="card"><h2 class="sec">Data sources</h2><div class="kv">%s'
                 '<div class="k">Destination monitor</div><div class="v">%s</div>'
                 '<div class="k">Self-update</div><div class="v">%s</div></div>'
                 '<div class="notice" style="margin-top:14px"><span>⚠</span><span>Vault mnemonic is stored locally at '
                 'data/vault-mnemonic.txt (mode 0600). Back it up offline and keep only minimal funds in this hot wallet.</span></div>'
                 '<div class="notice blue" style="margin-top:10px"><span>ℹ</span><span>Leaked candidate secrets are encrypted '
                 'at rest (XSalsa20-Poly1305 SecretBox, mode-0600 master key) and never written to logs or the dashboard.</span></div></div>' % (
                     src_rows, _pill("ok", "every %ss" % st.get("destination_monitor", {}).get("interval", 120)),
                     _pill("ok", "daily · auto-verified") if (st.get("self_update") or {}).get("enabled", True)
                     else _pill("warn", "disabled")))
    parts.append('</div>')
    parts.append('<div class="grid2"><div class="card"><h2 class="sec">Safety model</h2><div class="sec-list">'
                 '<div>%s<span><b>Private-first broadcasts</b> — EVM sweeps go to private/MEV-protected relays first, '
                 'then public RPCs in parallel only as fallback.</span></div>'
                 '<div>%s<span><b>No hijacked accounts</b> — TRON accounts with a known competing spender and nonce traps '
                 'are marked unsweepable instead of donating gas.</span></div>'
                 '<div>%s<span><b>Verified transfers</b> — token balances are re-checked after transfer; false-returning '
                 'tokens stay pending and native sweeps are held until tokens settle.</span></div>'
                 '<div>%s<span><b>Encrypted store</b> — candidate secrets are XSalsa20-Poly1305 encrypted (PyNaCl SecretBox) with a mode-0600 key; '
                 'daily backups keep the last 7 copies.</span></div>'
                 '</div></div>' % (CHECK_SVG, CHECK_SVG, CHECK_SVG, CHECK_SVG))
    parts.append('<div class="card"><h2 class="sec">Operator quick reference</h2><div class="cmd">'
                 '<code>python3 -m sweeper status</code><code>python3 -m sweeper notify test</code>'
                 '<code>python3 -m sweeper pause · resume</code><code>python3 -m sweeper update --check</code>'
                 '<code>python3 -m sweeper selftest</code><code>tail -f logs/agent.log</code>'
                 '<code>launchctl print gui/$(id -u)/com.delight.leak-sweeper</code><code>Telegram: /status · /sweeps · /dest</code>'
                 '</div></div></div>')
    parts.append('</section>')

    # footer
    parts.append('<div class="foot"><span>%s · localhost only · read-only except pause/resume · '
                 'JSON at <a href="/api/status">/api/status</a></span>'
                 '<span>Live updates every 5s · <span id="next-refresh">5</span>s · rendered %s</span></div>' % (
                     _esc(st.get("dashboard") or ""), _esc(_ts(now))))

    parts.append('<div class="toast" id="toast"></div>')
    parts.append('</main>')

    boot = {
        "activity": st.get("activity") or {},
        "mix": [[k, int(v or 0), STATUS_COLORS.get(k, "#64748b")]
                for k, v in sorted(by.items(), key=lambda kv: -int(kv[1] or 0)) if int(v or 0) > 0],
        "now": now,
    }
    boot_json = json.dumps(boot).replace("</", "<\\/")

    parts.append('<script src="/assets/chart.umd.min.js"></script>')
    parts.append('<script id="boot" type="application/json">%s</script>' % boot_json)
    parts.append("<script>" + JS + "</script>")
    parts.append("</body></html>")
    return "".join(parts)


def _render_addresses(st):
    addrs = st["destination"].get("addresses") or {}
    n_evm = len(st.get("evm_chains") or [])
    labels = [("evm", ("EVM · %d" % n_evm) if n_evm else "EVM"), ("btc", "Bitcoin"),
              ("tron", "Tron"), ("solana", "Solana")]
    if not any(addrs.get(k) for k, _ in labels):
        return ""
    rows = ""
    for key, label in labels:
        a = addrs.get(key)
        if not a:
            continue
        rows += '<div class="addr"><span class="net">%s</span><code title="%s">%s</code>%s</div>' % (
            _esc(label), _esc(a), _esc(_short(a, 14, 10)), _copy_btn(a, "Copy " + label + " address"))
    return '<div class="addr-list">%s</div>' % rows


def _render_balances(st):
    bals = st["destination"].get("balances") or []
    if not bals:
        return '<div class="vault-empty"><b>No funds in the vault yet</b>Balances are refreshed every two minutes.</div>'
    rows = ""
    for b in bals:
        rows += ('<div class="bal-row"><div class="bal-left">%s<div><div class="bal-sym">%s</div>'
                 '<div class="bal-sub">%s · %s</div></div></div><div class="bal-amt">%s</div></div>') % (
            _chain_badge(b["chain"], small=True), _esc(b["symbol"]), _esc(b["chain"]),
            _esc(_short(b["asset"])), _esc(b["amount"]))
    return '<div class="bal-list">%s</div>' % rows


def _render_mix_legend(by, total):
    order = sorted(by.items(), key=lambda kv: -int(kv[1] or 0))
    order = [(k, int(v or 0)) for k, v in order if int(v or 0) > 0]
    if not order:
        return '<div class="sub" style="font-size:12px">No candidates yet — sources are warming up.</div>'
    out = ""
    for k, v in order:
        out += '<div class="mix-item"><i style="background:%s"></i>%s<b>%s</b></div>' % (
            STATUS_COLORS.get(k, "#64748b"), _esc(k.replace("_", " ")), _esc(v))
    return out


JS = r"""
(function(){
  var boot = {};
  try { boot = JSON.parse(document.getElementById('boot').textContent); } catch(e) {}
  var pad = function(n){ return (n < 10 ? '0' : '') + n; };

  // ---------- live clocks ----------
  function tick(){
    var d = new Date();
    var e1 = document.getElementById('clock-local'), e2 = document.getElementById('clock-date');
    if (e1) e1.textContent = pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds());
    if (e2) e2.textContent = d.toLocaleDateString(undefined, {weekday:'short', month:'short', day:'numeric'}) + ' · local';
  }
  tick(); setInterval(tick, 1000);

  // ---------- tabs ----------
  window.showTab = function(name){
    var tabs = document.querySelectorAll('.tab');
    var panels = document.querySelectorAll('.panel');
    var found = false;
    panels.forEach(function(p){ if (p.getAttribute('data-panel') === name) found = true; });
    if (!found) name = 'overview';
    tabs.forEach(function(t){
      var on = t.getAttribute('data-tab') === name;
      t.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    panels.forEach(function(p){ p.classList.toggle('active', p.getAttribute('data-panel') === name); });
    if (location.hash !== '#' + name) history.replaceState(null, '', '#' + name);
    window.scrollTo({top:0, behavior:'smooth'});
    if (name === 'overview' && window.__charts) { setTimeout(function(){ Object.keys(window.__charts).forEach(function(k){
      try { window.__charts[k].resize(); window.__charts[k].update('none'); } catch(e){} }); }, 60); }
  };
  document.querySelectorAll('.tab').forEach(function(t){
    t.addEventListener('click', function(){ showTab(t.getAttribute('data-tab')); });
  });
  if (location.hash) showTab(location.hash.slice(1));

  // ---------- toast / copy / actions ----------
  var toastTimer = null;
  window.toast = function(msg){
    var el = document.getElementById('toast');
    if (!el) return;
    el.textContent = msg; el.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function(){ el.classList.remove('show'); }, 2200);
  };
  document.addEventListener('click', function(ev){
    var b = ev.target.closest ? ev.target.closest('[data-copy]') : null;
    if (!b) return;
    var text = b.getAttribute('data-copy');
    function done(){ toast('Copied to clipboard'); }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(done, fallback);
    } else { fallback(); }
    function fallback(){
      try {
        var ta = document.createElement('textarea');
        ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
        document.body.appendChild(ta); ta.select(); document.execCommand('copy'); document.body.removeChild(ta); done();
      } catch(e) { toast('Copy failed'); }
    }
  });
  window.act = function(kind, btn){
    if (btn) btn.disabled = true;
    fetch('/api/' + kind, {method:'POST', headers:{'X-Sweeper-Action':'1'}})
      .then(function(r){ return r.json(); })
      .then(function(j){ toast(j.ok ? ('Agent ' + kind + 'd') : 'Action failed'); setTimeout(function(){ location.reload(); }, 350); })
      .catch(function(){ toast('Action failed'); if (btn) btn.disabled = false; });
  };

  // ---------- table search + filters ----------
  function applyFilters(tableId){
    var table = document.getElementById(tableId);
    if (!table) return;
    var input = document.querySelector('[data-filter-table="' + tableId + '"]');
    var q = input ? input.value.trim().toLowerCase() : '';
    var active = document.querySelector('[data-filter-group="' + tableId + '"].active');
    var status = active ? active.getAttribute('data-status') : 'all';
    var rows = table.querySelectorAll('tbody tr');
    var shown = 0;
    rows.forEach(function(tr){
      var okStatus = (status === 'all') || (tr.getAttribute('data-status') === status);
      var okText = !q || tr.textContent.toLowerCase().indexOf(q) !== -1;
      var ok = okStatus && okText;
      tr.classList.toggle('hide', !ok);
      if (ok) shown++;
    });
    var empty = document.getElementById(tableId === 'cand-table' ? 'cand-noresults' : 'alerts-noresults');
    if (empty) empty.classList.toggle('hide', shown > 0);
  }
  document.querySelectorAll('[data-filter-table]').forEach(function(inp){
    inp.addEventListener('input', function(){ applyFilters(inp.getAttribute('data-filter-table')); });
  });
  document.querySelectorAll('.filters').forEach(function(group){
    var tbl = group.getAttribute('data-filter-group');
    group.addEventListener('click', function(ev){
      var btn = ev.target.closest ? ev.target.closest('.filter') : null;
      if (!btn) return;
      group.querySelectorAll('.filter').forEach(function(b){ b.classList.remove('active'); });
      btn.classList.add('active');
      if (tbl) applyFilters(tbl);
    });
  });

  // ---------- charts ----------
  var charts = {};
  function initCharts(){
    if (!window.Chart) return;
    Chart.defaults.font.family = "'Inter', -apple-system, sans-serif";
    Chart.defaults.font.size = 11;
    Chart.defaults.color = '#8497ad';
    Chart.defaults.borderColor = 'rgba(148,163,184,.10)';
    Chart.defaults.plugins.legend.display = false;
    Chart.defaults.animation.duration = 450;
    var act = boot.activity || {};
    var hours = act.hours || [];
    var labels = hours.map(function(h){
      var d = new Date(h * 1000);
      return pad(d.getHours()) + ':00';
    });
    var ac = document.getElementById('chart-activity');
    if (ac) {
      var ctx = ac.getContext('2d');
      var grad = ctx.createLinearGradient(0, 0, 0, 238);
      grad.addColorStop(0, 'rgba(52,211,153,.30)'); grad.addColorStop(1, 'rgba(52,211,153,0)');
      function line(label, data, color, fill, dash){
        return {label:label, data:data, borderColor:color, backgroundColor:fill || 'transparent',
          borderWidth:2, tension:.38, pointRadius:0, pointHoverRadius:4, pointHoverBackgroundColor:color,
          fill: fill ? true : false, borderDash: dash || []};
      }
      charts.activity = new Chart(ctx, {type:'line', data:{labels:labels, datasets:[
          line('Candidates', act.candidates || [], '#34d399', grad),
          line('Alerts', act.alerts || [], '#a78bfa', null, [4,4]),
          line('Sweeps', act.sweeps || [], '#fbbf24', null)
        ]}, options:{responsive:true, maintainAspectRatio:false, interaction:{mode:'index', intersect:false},
          scales:{x:{grid:{display:false}, ticks:{maxTicksLimit:12, maxRotation:0}},
                  y:{beginAtZero:true, ticks:{precision:0, maxTicksLimit:5}, grid:{color:'rgba(148,163,184,.08)'}}},
          plugins:{tooltip:{backgroundColor:'#0d1626', borderColor:'rgba(148,163,184,.22)', borderWidth:1,
            titleColor:'#eef4fb', bodyColor:'#c3d0df', padding:10, cornerRadius:10, displayColors:true}}}});
    }
    var mx = document.getElementById('chart-mix');
    var mix = boot.mix || [];
    if (mx) {
      if (!mix.length) {
        var wrap = mx.parentElement; mx.style.display = 'none';
      } else {
        charts.mix = new Chart(mx.getContext('2d'), {type:'doughnut', data:{labels:mix.map(function(m){return m[0];}),
          datasets:[{data:mix.map(function(m){return m[1];}), backgroundColor:mix.map(function(m){return m[2];}),
            borderColor:'rgba(8,13,22,.9)', borderWidth:3, hoverOffset:6, spacing:2}]},
          options:{responsive:true, maintainAspectRatio:false, cutout:'72%',
            plugins:{tooltip:{backgroundColor:'#0d1626', borderColor:'rgba(148,163,184,.22)', borderWidth:1,
              titleColor:'#eef4fb', bodyColor:'#c3d0df', padding:10, cornerRadius:10}}}});
      }
    }
    window.__charts = charts;
  }
  initCharts();

  // ---------- live polling ----------
  var bootSig = null;
  function materialSig(st){
    var s = st.stats || {}, by = s.candidates_by_status || {};
    var ev = (st.recent_events || [])[0] || {};
    var sw = (st.recent_sweeps || [])[0] || {};
    var c = (st.candidates_interesting || [])[0] || {};
    return [st.paused, st.dry_run, st.agent.alive, s.candidates_total, by.swept, by.funded, by.pending, by.error,
      by.unswepable, by.empty, by.new, ev.ts, ev.title, sw.ts, sw.txid, c.fp, c.last_checked,
      JSON.stringify(st.destination.balances || []), st.last_backup_ts,
      (st.candidates_interesting || []).length, (st.recent_events || []).length, (st.recent_sweeps || []).length].join('|');
  }
  function setText(id, val){ var el = document.getElementById(id); if (el) el.textContent = val; }
  function ago(ts, now){ if (!ts) return 'never'; var d = Math.max(0, Math.floor(now - ts));
    if (d < 60) return d + 's ago'; if (d < 3600) return Math.floor(d/60) + 'm ago';
    if (d < 86400) return Math.floor(d/3600) + 'h ago'; return Math.floor(d/86400) + 'd ago'; }
  function applyLive(st){
    var a = st.agent || {}, s = st.stats || {}, by = s.candidates_by_status || {};
    var now = st.now || Math.floor(Date.now() / 1000);
    setText('chip-cycles', a.cycles || 0);
    var ag = document.getElementById('chip-agent');
    var agt = document.getElementById('chip-agent-txt');
    if (ag) { ag.classList.toggle('ok', !!a.alive); ag.classList.toggle('bad', !a.alive); }
    if (agt) agt.textContent = a.alive ? 'Agent online' : (a.heartbeat_ts ? 'Heartbeat stale' : 'Agent offline');
    var ht = document.getElementById('hero-title');
    if (ht) ht.textContent = a.alive ? 'Agent is monitoring & sweeping' : 'Agent is not reporting';
    var ls = a.last_cycle_stats || {};
    setText('hero-last-cycle', a.last_cycle_ts ? new Date(a.last_cycle_ts * 1000).toLocaleString() : 'never');
    setText('hero-cycle-stats', a.last_cycle_stats ? ((ls.docs || 0) + ' docs · ' + (ls.candidates || 0) + ' candidates · ' + (ls.rechecked || 0) + ' rechecked') : 'no cycle yet');
    setText('hero-cycles', a.cycles || 0);
    var total = s.candidates_total || 0;
    setText('kpi-candidates', total); setText('kpi-cand-hint', (by.empty || 0) + ' empty · ' + (by.new || 0) + ' new');
    var sw = (st.swept_totals || []).reduce(function(n, t){ return n + (t.count || 0); }, 0); setText('kpi-swept', sw);
    var pend = (by.funded || 0) + (by.pending || 0) + (by.error || 0); setText('kpi-pending', pend);
    setText('kpi-unsweepable', by.unswepable || 0); setText('kpi-secrets', st.secret_store || 0);
    // charts
    if (charts.activity && st.activity) {
      var act = st.activity;
      charts.activity.data.datasets[0].data = act.candidates || [];
      charts.activity.data.datasets[1].data = act.alerts || [];
      charts.activity.data.datasets[2].data = act.sweeps || [];
      charts.activity.update('none');
      boot.activity = act;
    }
    if (charts.mix) {
      var mix = [];
      Object.keys(by).sort(function(x, y){ return (by[y] || 0) - (by[x] || 0); }).forEach(function(k){
        if ((by[k] || 0) > 0) mix.push([k, by[k], (boot.mix || []).filter(function(m){return m[0]===k;}).map(function(m){return m[2];})[0] || '#64748b']);
      });
      charts.mix.data.labels = mix.map(function(m){return m[0];});
      charts.mix.data.datasets[0].data = mix.map(function(m){return m[1];});
      charts.mix.data.datasets[0].backgroundColor = mix.map(function(m){return m[2];});
      charts.mix.update('none');
    }
    var donutNum = document.querySelector('.donut-center b');
    if (donutNum) donutNum.textContent = total;
  }
  var countdown = 5;
  var firstPoll = true;
  function refresh(){
    fetch('/api/status', {cache:'no-store'}).then(function(r){ return r.json(); }).then(function(st){
      if (firstPoll) { firstPoll = false; bootSig = materialSig(st); applyLive(st); return; }
      var sig = materialSig(st);
      if (bootSig !== null && sig !== bootSig) { location.reload(); return; }
      applyLive(st);
    }).catch(function(){});
  }
  setInterval(function(){
    countdown--;
    if (countdown <= 0) { countdown = 5; refresh(); }
    setText('next-refresh', countdown);
  }, 1000);
  refresh();
})();
"""


def make_handler(cfg, agent):
    read_only = bool((cfg.get("dashboard") or {}).get("read_only", False))

    class Handler(BaseHTTPRequestHandler):
        server_version = "leak-sweeper"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # noqa: A003
            log.debug("%s " + fmt, self.address_string(), *args)

        def _status(self):
            db_file = resolve_path(cfg, cfg.get("database", "data/state.db"))
            db = StateDB(db_file)
            try:
                state = agent.snapshot() if agent is not None and hasattr(agent, "snapshot") else None
                return build_status(cfg, db, agent_state=state)
            finally:
                db.close()

        def _send(self, code, body, ctype, cache="no-store"):
            data = body.encode("utf-8") if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", cache)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "same-origin")
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _serve_asset(self, rel):
            rel = unquote(rel).lstrip("/")
            if not rel or ".." in rel.split("/") or rel.startswith("."):
                self._send(404, "not found\n", "text/plain; charset=utf-8")
                return
            p = (STATIC_DIR / rel).resolve()
            try:
                p.relative_to(STATIC_DIR)
            except ValueError:
                self._send(404, "not found\n", "text/plain; charset=utf-8")
                return
            if not p.is_file():
                self._send(404, "not found\n", "text/plain; charset=utf-8")
                return
            ext = p.suffix.lower()
            ctype = {".js": "application/javascript; charset=utf-8", ".woff2": "font/woff2",
                     ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml"}.get(ext, "application/octet-stream")
            self._send(200, p.read_bytes(), ctype, cache="public, max-age=86400")

        def do_GET(self):  # noqa: N802
            path = self.path.split("?", 1)[0]
            try:
                if path == "/healthz":
                    self._send(200, "ok\n", "text/plain; charset=utf-8")
                    return
                if path.startswith("/assets/"):
                    self._serve_asset(path[len("/assets/"):])
                    return
                if path == "/favicon.ico":
                    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><rect width="24" height="24" rx="6" '
                           'fill="#0b1220"/><path d="M12 3l6 2.6v4.6c0 3.7-2.5 6.7-6 8.1-3.5-1.4-6-4.4-6-8.1V5.6L12 3z" '
                           'fill="none" stroke="#34d399" stroke-width="1.6"/></svg>')
                    self._send(200, svg, "image/svg+xml")
                    return
                st = self._status()
                if path == "/api/status":
                    self._send(200, json.dumps(st, indent=2), "application/json; charset=utf-8")
                elif path in ("/", "/index.html"):
                    self._send(200, render_html(st, read_only=read_only), "text/html; charset=utf-8")
                else:
                    self._send(404, "not found\n", "text/plain; charset=utf-8")
            except Exception as e:  # noqa: BLE001
                log.warning("dashboard request failed: %s", type(e).__name__)
                try:
                    self._send(500, "internal error\n", "text/plain; charset=utf-8")
                except Exception:  # noqa: BLE001
                    pass

        def do_POST(self):  # noqa: N802
            path = self.path.split("?", 1)[0]
            # Simple CSRF guard: browsers cannot send this custom header cross-origin without a
            # (not granted) CORS preflight. Dashboard is bound to localhost anyway.
            if self.headers.get("X-Sweeper-Action") != "1":
                self._send(403, json.dumps({"ok": False, "error": "missing action header"}),
                           "application/json; charset=utf-8")
                return
            if read_only:
                self._send(403, json.dumps({"ok": False, "error": "read-only cloud snapshot; use Telegram bot commands"}),
                           "application/json; charset=utf-8")
                return
            if path not in ("/api/pause", "/api/resume"):
                self._send(404, json.dumps({"ok": False, "error": "not found"}), "application/json; charset=utf-8")
                return
            try:
                db_file = resolve_path(cfg, cfg.get("database", "data/state.db"))
                db = StateDB(db_file)
                try:
                    db.kv_set("paused", path == "/api/pause")
                finally:
                    db.close()
                self._send(200, json.dumps({"ok": True, "paused": path == "/api/pause"}),
                           "application/json; charset=utf-8")
            except Exception as e:  # noqa: BLE001
                log.warning("dashboard action failed: %s", type(e).__name__)
                self._send(500, json.dumps({"ok": False}), "application/json; charset=utf-8")

    return Handler


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def start_dashboard(cfg, agent):
    d = cfg.get("dashboard") or {}
    if not d.get("enabled", True):
        return None
    host = d.get("host", "127.0.0.1")
    port = int(d.get("port", 8787))
    srv = DashboardServer((host, port), make_handler(cfg, agent))
    t = threading.Thread(target=srv.serve_forever, name="dashboard", daemon=True)
    t.start()
    log.info("dashboard listening on http://%s:%d/ (localhost read-only status)", host, port)
    return srv
