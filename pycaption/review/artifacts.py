"""Reopenable review-window artifacts.

Produces two files next to each other:

* ``review-window.json`` -- the full :class:`ReviewWindow` model, readable
  back with :func:`pycaption.review.model.read_review_window`;
* ``review-window.html`` -- a single self-contained, offline-openable review
  monitor: a 15x32 CEA-608 screen rendering actual text at its row/column
  with styles and per-line track provenance, a segment timeline with the
  content / active-clear / missing verdicts, clear-validity recheck details,
  same-text-different-region occurrences and the read-back clips.

The HTML embeds the JSON, so reopening the file later (even without the
original SCC reels) reproduces the exact window.

The embedded HTML/JS template intentionally contains long lines, so E501 is
suppressed for this renderer module (the repo uses the same convention for
long caption fixtures).
"""

# ruff: noqa: E501

from __future__ import annotations

import html
import json

from pathlib import Path

from pycaption.base import Caption, CaptionNode, CaptionSet
from pycaption.srt import SRTWriter

from .model import ReviewWindow


_VERDICT_LABELS = {
    "content": "有字幕",
    "active_clear": "审阅本主动清空",
    "missing_material": "审阅本缺料",
}

_VERDICT_COLORS = {
    "content": "#1f6feb",
    "active_clear": "#8957e5",
    "missing_material": "#d29922",
}


def _embed_json(window: ReviewWindow) -> str:
    payload = json.dumps(window.to_dict(), ensure_ascii=False)
    # Prevent the embedded JSON from terminating the <script> element.
    return payload.replace("</", "<\\/")


def render_review_html(window: ReviewWindow) -> str:
    data_json = _embed_json(window)
    title = html.escape(window.title or window.manifest_id or "SCC 审阅窗口")
    return _HTML_TEMPLATE.replace("__TITLE__", title).replace(
        "__DATA_JSON__", data_json
    )


def write_window_artifacts(
    window: ReviewWindow,
    out_dir: str | Path,
    stem: str = "review-window",
    write_html: bool = True,
    write_json: bool = True,
) -> dict[str, Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    paths: dict[str, Path] = {}
    if write_json:
        json_path = out / f"{stem}.json"
        json_path.write_text(window.to_json(), encoding="utf-8")
        paths["json"] = json_path
    if write_html:
        html_path = out / f"{stem}.html"
        html_path.write_text(render_review_html(window), encoding="utf-8")
        paths["html"] = html_path
    return paths


def window_to_caption_set(  # noqa: C901
    window: ReviewWindow, lang: str = "zh"
) -> CaptionSet:
    """Bridge authoritative read-back clips to the pycaption model.

    Each clip becomes one :class:`~pycaption.base.Caption`; style runs become
    STYLE nodes and multiple screen rows become BREAK-separated text.  The
    resulting CaptionSet can be written with any pycaption writer (SRT,
    WebVTT, ...).
    """
    captions = []
    for clip in window.clips:
        nodes: list[CaptionNode] = []
        for line_index, line in enumerate(clip.lines):
            if line_index > 0:
                nodes.append(CaptionNode.create_break())
            style_open = False
            for run in line.runs:
                style_dict = {}
                if run.style.italic:
                    style_dict["italics"] = True
                if run.style.underline:
                    style_dict["underline"] = True
                if run.style.bold:
                    style_dict["bold"] = True
                if style_dict:
                    if style_open:
                        nodes.append(CaptionNode.create_style(False, {"italics": True}))
                    nodes.append(CaptionNode.create_style(True, style_dict))
                    style_open = True
                nodes.append(CaptionNode.create_text(run.text))
            if style_open:
                nodes.append(CaptionNode.create_style(False, {"italics": True}))
        if not nodes:
            continue
        captions.append(
            Caption(
                start=clip.start_us,
                end=max(clip.end_us, clip.start_us + 50_000),
                nodes=nodes,
                style={"track_id": clip.track_id, "clip_id": clip.clip_id},
            )
        )
    return CaptionSet({lang: captions})


def export_srt(window: ReviewWindow, lang: str = "zh") -> str:
    """Serialize the window's authoritative clips to SubRip text."""
    return SRTWriter().write(window_to_caption_set(window, lang=lang))


_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__ · SCC 审阅窗口</title>
<style>
  :root {
    --bg: #0d1117; --panel: #161b22; --panel-2: #1c2330; --border: #2d333b;
    --text: #e6edf3; --muted: #9aa7b4; --accent: #58a6ff;
    --content: #1f6feb; --clear: #8957e5; --missing: #d29922;
    --cw: 11px; --ch: 21px;
  }
  * { box-sizing: border-box; }
  body { margin:0; background:var(--bg); color:var(--text);
    font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif; }
  header { padding:18px 24px 12px; border-bottom:1px solid var(--border); background:linear-gradient(180deg,#11161d,#0d1117); }
  h1 { margin:0 0 4px; font-size:20px; }
  .sub { color:var(--muted); font-size:13px; }
  .counts { display:flex; gap:8px; margin-top:10px; flex-wrap:wrap; }
  .badge { display:inline-flex; align-items:center; gap:6px; padding:3px 10px; border-radius:999px;
    font-size:12px; border:1px solid var(--border); background:var(--panel); }
  .dot { width:9px; height:9px; border-radius:50%; display:inline-block; }
  main { display:grid; grid-template-columns: minmax(0,1fr) 420px; gap:18px; padding:18px 24px 40px; max-width:1500px; margin:0 auto; }
  @media (max-width:1100px){ main { grid-template-columns:1fr; } }
  .card { background:var(--panel); border:1px solid var(--border); border-radius:12px; padding:16px; margin-bottom:16px; }
  .card h2 { font-size:15px; margin:0 0 12px; letter-spacing:.5px; }
  .screen-wrap { overflow:auto; padding:8px; background:#05070b; border:1px solid var(--border); border-radius:10px; }
  .screen-ruler { display:flex; gap:0; margin-left:26px; height:16px; color:var(--muted); font-size:9px; font-family:ui-monospace,Menlo,monospace; }
  .screen-ruler span { width:var(--cw); text-align:center; }
  .screen-body { display:flex; align-items:flex-start; }
  .row-numbers { width:26px; flex:0 0 26px; }
  .row-num-cell { height:var(--ch); line-height:var(--ch); color:var(--muted); font-size:10px; font-family:ui-monospace,Menlo,monospace; text-align:right; padding-right:6px; }
  .screen { position:relative; flex:0 0 auto; width:calc(32 * var(--cw)); height:calc(15 * var(--ch));
    background-image:
      linear-gradient(to right, rgba(255,255,255,.05) 1px, transparent 1px),
      linear-gradient(to bottom, rgba(255,255,255,.05) 1px, transparent 1px);
    background-size:var(--cw) var(--ch); background-color:#02040a; border-radius:4px; overflow:hidden; }
  .cap-line { position:absolute; margin:0; white-space:pre; font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
    font-size:15px; line-height:var(--ch); letter-spacing:0; color:#f5f5f5; text-shadow:0 1px 2px #000; }
  .screen-overlay { position:absolute; inset:0; display:flex; flex-direction:column; align-items:center; justify-content:center;
    gap:6px; text-align:center; padding:12px; font-size:18px; font-weight:700; }
  .overlay-clear { background:rgba(137,87,229,.16); color:#d8c8ff; }
  .overlay-missing { background:rgba(210,153,34,.14); color:#f2cc60; }
  .overlay-note { font-size:12px; font-weight:400; color:var(--muted); max-width:90%; }
  .controls { display:flex; align-items:center; gap:10px; margin-top:12px; flex-wrap:wrap; }
  button { background:var(--panel-2); color:var(--text); border:1px solid var(--border); border-radius:8px;
    padding:6px 12px; font-size:13px; cursor:pointer; }
  button:hover { border-color:var(--accent); }
  button:disabled { opacity:.4; cursor:default; }
  input[type=range] { flex:1; min-width:160px; accent-color:var(--accent); }
  .tc { font-family:ui-monospace,Menlo,monospace; color:var(--accent); font-size:12px; }
  .track-tabs { display:flex; gap:6px; flex-wrap:wrap; margin:10px 0 0; }
  .track-tab { font-size:12px; padding:3px 10px; border-radius:999px; cursor:pointer; border:1px solid var(--border); background:var(--panel-2); }
  .track-tab.active { border-color:var(--accent); color:var(--accent); }
  .seg-list { max-height:560px; overflow:auto; display:flex; flex-direction:column; gap:8px; }
  .seg { border:1px solid var(--border); border-radius:10px; padding:10px 12px; cursor:pointer; background:var(--panel-2); }
  .seg:hover { border-color:var(--accent); }
  .seg.active { border-color:var(--accent); box-shadow:0 0 0 1px var(--accent) inset; }
  .seg-head { display:flex; align-items:center; gap:8px; font-size:12px; margin-bottom:4px; flex-wrap:wrap; }
  .vtag { padding:1px 8px; border-radius:999px; color:#0b0f14; font-weight:700; font-size:11px; }
  .seg-text { color:var(--text); font-size:13px; white-space:pre-wrap; word-break:break-word; }
  .seg-text .muted { color:var(--muted); }
  table { width:100%; border-collapse:collapse; font-size:12px; }
  th,td { text-align:left; padding:6px 8px; border-bottom:1px solid var(--border); vertical-align:top; }
  th { color:var(--muted); font-weight:600; position:sticky; top:0; background:var(--panel); }
  code { background:#0b0f14; border:1px solid var(--border); border-radius:4px; padding:1px 5px; font-size:11px; }
  .detail-grid { display:grid; grid-template-columns:110px 1fr; gap:4px 12px; font-size:12px; margin-top:8px; }
  .detail-grid dt { color:var(--muted); } .detail-grid dd { margin:0; }
  .line-chip { display:inline-block; border:1px solid var(--border); border-radius:8px; padding:6px 10px; margin:4px 6px 0 0; background:#0b0f14; }
  .line-chip .pos { color:var(--accent); font-size:11px; font-family:ui-monospace,monospace; }
  .cov-lane { display:flex; align-items:center; gap:8px; margin:6px 0; font-size:11px; }
  .cov-label { width:150px; color:var(--muted); overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .cov-track { position:relative; flex:1; height:18px; background:#0b0f14; border:1px solid var(--border); border-radius:5px; overflow:hidden; }
  .cov-block { position:absolute; top:0; bottom:0; border-right:1px solid #0d1117; }
  .cov-confirmed { background:rgba(31,111,235,.55); }
  .cov-unconfirmed { background:repeating-linear-gradient(45deg,rgba(210,153,34,.7),rgba(210,153,34,.7) 4px,rgba(210,153,34,.35) 4px,rgba(210,153,34,.35) 8px); }
  .cov-absent { background:transparent; }
  .clear-mark { position:absolute; top:-2px; bottom:-2px; width:3px; background:var(--clear); }
  .muted { color:var(--muted); }
  .warn { color:#f2cc60; } .ok { color:#3fb950; } .purple { color:#d8c8ff; }
  footer { color:var(--muted); font-size:12px; padding:0 24px 30px; max-width:1500px; margin:0 auto; }
  .legend { display:flex; gap:14px; flex-wrap:wrap; margin-top:8px; font-size:12px; color:var(--muted); }
</style>
</head>
<body>
<header>
  <h1 id="title">__TITLE__</h1>
  <div class="sub" id="subtitle"></div>
  <div class="counts" id="counts"></div>
  <div class="legend">
    <span><span class="dot" style="background:var(--content)"></span> 有字幕（权威轨）</span>
    <span><span class="dot" style="background:var(--clear)"></span> 审阅本主动清空（EDM）</span>
    <span><span class="dot" style="background:var(--missing)"></span> 审阅本缺料（覆盖/收齐不足）</span>
  </div>
</header>
<main>
  <section>
    <div class="card">
      <h2>实际画面（CEA-608 15 行 × 32 列）</h2>
      <div class="screen-wrap">
        <div class="screen-ruler" id="ruler"></div>
        <div class="screen-body">
          <div class="row-numbers" id="rowNumbers"></div>
          <div class="screen" id="screen"></div>
        </div>
      </div>
      <div class="track-tabs" id="trackTabs"></div>
      <div class="controls">
        <button id="prevBtn" type="button">← 上一段</button>
        <button id="playBtn" type="button">▶ 播放</button>
        <button id="nextBtn" type="button">下一段 →</button>
        <input id="scrub" type="range" min="0" max="0" value="0" aria-label="段时间轴">
        <span class="tc" id="tcLabel"></span>
      </div>
    </div>

    <div class="card">
      <h2>当前段证据</h2>
      <div id="segmentDetail"></div>
    </div>

    <div class="card">
      <h2>覆盖区间与清屏有效期（按轨）</h2>
      <div id="coverageMap"></div>
      <div id="clearTable"></div>
    </div>

    <div class="card">
      <h2>来源索引：同文不同屏区仍指向实际轨</h2>
      <div id="occurrenceTable"></div>
    </div>

    <div class="card">
      <h2>读回裁片（clips）</h2>
      <div id="clipTable"></div>
    </div>

    <div class="card">
      <h2>本次实际读取的卷（reels）</h2>
      <div id="readPaths" class="muted"></div>
    </div>
  </section>

  <aside>
    <div class="card">
      <h2>窗口分段（<span id="segCount"></span>）</h2>
      <div class="seg-list" id="segList"></div>
    </div>
  </aside>
</main>
<footer>
  本窗口由 <code>pycaption.review</code> 生成，数据已内嵌于本文件，可离线重开；
  机器可读结果见同目录 <code>review-window.json</code>（<code>read_review_window()</code> 可读回）。
</footer>

<script type="application/json" id="review-data">
__DATA_JSON__
</script>
<script>
(function () {
  "use strict";
  var DATA = JSON.parse(document.getElementById("review-data").textContent);
  var SEGS = DATA.segments || [];
  var state = { index: 0, viewTrack: "__authoritative__", playing: false, timer: null };

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;" }[c];
    });
  }
  function tc(us) {
    if (us == null) return "—";
    var ms = Math.floor(us / 1000) % 1000;
    var s = Math.floor(us / 1000000);
    var h = Math.floor(s / 3600); s = s % 3600;
    var m = Math.floor(s / 60); s = s % 60;
    function p(n, l) { return String(n).padStart(l || 2, "0"); }
    return p(h) + ":" + p(m) + ":" + p(s) + "." + p(ms, 3);
  }
  function vlabel(v) { return ({content:"有字幕", active_clear:"主动清空", missing_material:"缺料"})[v] || v; }
  function vcolor(v) { return ({content:"#1f6feb", active_clear:"#8957e5", missing_material:"#d29922"})[v] || "#666"; }
  function styleCss(st) {
    if (!st) return "";
    var out = [];
    if (st.italic) out.push("font-style:italic");
    if (st.underline) out.push("text-decoration:underline");
    if (st.bold) out.push("font-weight:700");
    var colors = {white:"#f5f5f5", green:"#39d353", blue:"#58a6ff", cyan:"#39c5cf", red:"#ff6b6b", yellow:"#f2cc60", magenta:"#e377c2", black:"#111"};
    if (st.color) out.push("color:" + (colors[st.color] || st.color));
    return out.join(";");
  }
  function lineHtml(line) {
    var runs = (line.runs && line.runs.length) ? line.runs : [{text: line.text, style: {}}];
    var inner = runs.map(function (r) {
      return '<span style="' + styleCss(r.style) + '">' + esc(r.text) + "</span>";
    }).join("");
    var pos = "top:calc(" + ((line.row - 1) * 1) + " * var(--ch));left:calc(" + line.column + " * var(--cw));";
    return '<div class="cap-line" style="' + pos + '" title="row ' + line.row + ', col ' + line.column + '">' + inner + "</div>";
  }
  function linesText(lines) {
    return (lines || []).map(function (l) { return l.text.replace(/\\u00a0/g, " "); }).join("\\n");
  }

  // Header
  document.getElementById("title").textContent = DATA.title || DATA.manifest_id || "SCC 审阅窗口";
  document.getElementById("subtitle").textContent =
    "清单 " + esc(DATA.manifest_id) + " · 窗口 " + tc(DATA.window.start_us) + " – " + tc(DATA.window.end_us) +
    " · 读取卷 " + (DATA.read_paths || []).length + " 个";
  var counts = {content:0, active_clear:0, missing_material:0};
  SEGS.forEach(function (s) { counts[s.verdict] = (counts[s.verdict] || 0) + 1; });
  document.getElementById("counts").innerHTML =
    '<span class="badge"><span class="dot" style="background:var(--content)"></span>有字幕段 ' + counts.content + "</span>" +
    '<span class="badge"><span class="dot" style="background:var(--clear)"></span>主动清空段 ' + counts.active_clear + "</span>" +
    '<span class="badge"><span class="dot" style="background:var(--missing)"></span>缺料段 ' + counts.missing_material + "</span>";

  // Ruler and row numbers
  var ruler = document.getElementById("ruler");
  for (var c = 0; c < 32; c++) { var sp = document.createElement("span"); sp.textContent = (c % 4 === 0) ? String(c) : ""; ruler.appendChild(sp); }
  var rowNumbers = document.getElementById("rowNumbers");
  for (var r = 1; r <= 15; r++) {
    var num = document.createElement("div"); num.className = "row-num-cell"; num.textContent = r; rowNumbers.appendChild(num);
  }
  var screenEl = document.getElementById("screen");

  function currentSegment() { return SEGS[state.index] || null; }

  function renderScreen() {
    var seg = currentSegment();
    screenEl.innerHTML = "";
    var tabs = document.getElementById("trackTabs");
    tabs.innerHTML = "";
    if (!seg) return;

    var viewStates = seg.track_states || [];
    var tabDefs = [{id: "__authoritative__", label: "权威：" + (seg.authoritative_track_id || "—")}];
    viewStates.forEach(function (ts) {
      tabDefs.push({id: ts.track_id, label: ts.track_id + "（" + ts.coverage_status + "/" + ts.screen_state + "）"});
    });
    tabDefs.forEach(function (td) {
      var b = document.createElement("button");
      b.type = "button"; b.className = "track-tab" + (state.viewTrack === td.id ? " active" : "");
      b.textContent = td.label;
      b.onclick = function () { state.viewTrack = td.id; renderAll(); };
      tabs.appendChild(b);
    });

    var lines = seg.lines || [];
    var overlay = null;
    if (state.viewTrack !== "__authoritative__") {
      var ts = viewStates.filter(function (x) { return x.track_id === state.viewTrack; })[0];
      if (ts) {
        lines = ts.lines || [];
        if (ts.screen_state === "cleared" && !(ts.lines && ts.lines.length)) overlay = ["overlay-clear", "该轨 EDM 清屏", ts.clear ? ts.clear.recheck : ""];
        else if (ts.coverage_status !== "confirmed") overlay = ["overlay-missing", "覆盖未确认 / 缺料", ts.coverage_status];
      }
    } else if (seg.verdict === "active_clear") {
      overlay = ["overlay-clear", "审阅本主动清空（EDM）", seg.reason || ""];
    } else if (seg.verdict === "missing_material") {
      overlay = ["overlay-missing", "审阅本缺料", seg.reason || ""];
    }

    lines.forEach(function (line) {
      var wrap = document.createElement("div");
      wrap.innerHTML = lineHtml(line);
      while (wrap.firstChild) screenEl.appendChild(wrap.firstChild);
    });
    if (overlay) {
      var ov = document.createElement("div");
      ov.className = "screen-overlay " + overlay[0];
      ov.innerHTML = "<div>" + esc(overlay[1]) + "</div><div class='overlay-note'>" + esc(overlay[2] || "") + "</div>";
      screenEl.appendChild(ov);
    }
    document.getElementById("tcLabel").textContent =
      tc(seg.start_us) + " – " + tc(seg.end_us) + "  [" + vlabel(seg.verdict) + "]";
  }

  function renderDetail() {
    var seg = currentSegment();
    var host = document.getElementById("segmentDetail");
    if (!seg) { host.innerHTML = '<span class="muted">无分段。</span>'; return; }
    var html = '<dl class="detail-grid">' +
      "<dt>段</dt><dd>" + esc(seg.segment_id) + " · " + tc(seg.start_us) + " → " + tc(seg.end_us) + "</dd>" +
      "<dt>结论</dt><dd><span class='vtag' style='background:" + vcolor(seg.verdict) + "'>" + vlabel(seg.verdict) + "</span></dd>" +
      "<dt>权威轨</dt><dd><code>" + esc(seg.authoritative_track_id || "—") + "</code></dd>" +
      "<dt>原因</dt><dd>" + esc(seg.reason || "—") + "</dd>";
    if (seg.clear) {
      var c = seg.clear;
      html += "<dt>清屏复查</dt><dd>" +
        "EDM @" + tc(c.clear_us) + "（" + esc(c.source && c.source.timecode) + " L" + (c.source && c.source.scc_line) + "）<br>" +
        "有效期 " + tc(c.valid_from_us) + " → " + (c.valid_until_us == null ? "∞" : tc(c.valid_until_us)) + "<br>" +
        "后续显示事件 " + (c.next_display_us == null ? "无" : tc(c.next_display_us)) +
        "；已证覆盖结束 " + (c.coverage_end_us == null ? "无" : tc(c.coverage_end_us)) +
        "；复查结论 <b class='purple'>" + esc(c.recheck) + "</b></dd>";
    }
    html += "</dl>";
    if (seg.lines && seg.lines.length) {
      html += "<div>" + seg.lines.map(function (l) {
        return '<span class="line-chip"><span class="pos">R' + l.row + ' C' + l.column + '</span> ' +
          esc(l.text.replace(/\\u00a0/g, " ")) +
          '<div class="muted" style="font-size:10px">' + esc(l.source ? l.source.track_id + " / " + (l.source.reel_id || "") + " / L" + l.source.scc_line : "") +
          (l.confirmation === "unconfirmed" ? ' · <span class="warn">未确认</span>' : "") + "</div></span>";
      }).join("") + "</div>";
    }
    host.innerHTML = html;
  }

  function renderSegList() {
    var list = document.getElementById("segList");
    document.getElementById("segCount").textContent = SEGS.length;
    list.innerHTML = SEGS.map(function (s, i) {
      var preview = (s.lines && s.lines.length) ? linesText(s.lines) :
        (s.verdict === "active_clear" ? "（屏幕已清空）" : s.verdict === "missing_material" ? (s.reason || "缺料") : "（无可见行）");
      return '<div class="seg' + (i === state.index ? " active" : "") + '" data-i="' + i + '">' +
        '<div class="seg-head"><span class="tc">' + tc(s.start_us).slice(0, 12) + "</span>" +
        '<span class="vtag" style="background:' + vcolor(s.verdict) + '">' + vlabel(s.verdict) + "</span>" +
        "<code>" + esc(s.authoritative_track_id || "—") + "</code></div>" +
        '<div class="seg-text">' + esc(preview) + "</div></div>";
    }).join("");
    Array.prototype.forEach.call(list.querySelectorAll(".seg"), function (el) {
      el.onclick = function () { state.index = parseInt(el.getAttribute("data-i"), 10); stopPlay(); renderAll(); };
    });
  }

  function renderCoverage() {
    var map = document.getElementById("coverageMap");
    var start = DATA.window.start_us, end = DATA.window.end_us, span = Math.max(1, end - start);
    var tracks = {};
    SEGS.forEach(function (s) {
      (s.track_states || []).forEach(function (ts) {
        if (!tracks[ts.track_id]) tracks[ts.track_id] = {blocks: [], clears: []};
        tracks[ts.track_id].blocks.push({s: s.start_us, e: s.end_us, st: ts.coverage_status});
      });
      if (s.clear) tracks[s.clear.track_id] = tracks[s.clear.track_id] || {blocks: [], clears: []};
      if (s.clear) tracks[s.clear.track_id].clears.push(s.clear.clear_us);
    });
    var html = "";
    Object.keys(tracks).forEach(function (tid) {
      var t = tracks[tid];
      var blocks = t.blocks.map(function (b) {
        var left = ((b.s - start) / span) * 100, width = Math.max(0.2, ((b.e - b.s) / span) * 100);
        var cls = b.st === "confirmed" ? "cov-confirmed" : b.st === "unconfirmed" ? "cov-unconfirmed" : "cov-absent";
        return '<div class="cov-block ' + cls + '" style="left:' + left + '%;width:' + width + '%"></div>';
      }).join("");
      var marks = t.clears.map(function (ct) {
        var left = ((ct - start) / span) * 100;
        return '<div class="clear-mark" style="left:' + left + '%" title="EDM @ ' + tc(ct) + '"></div>';
      }).join("");
      html += '<div class="cov-lane"><div class="cov-label" title="' + esc(tid) + '">' + esc(tid) + '</div>' +
        '<div class="cov-track">' + blocks + marks + "</div></div>";
    });
    map.innerHTML = html || '<span class="muted">无覆盖数据。</span>';

    var ct = document.getElementById("clearTable");
    var audits = DATA.clear_audits || [];
    ct.innerHTML = audits.length ?
      '<table><thead><tr><th>轨</th><th>EDM 时刻</th><th>有效期至</th><th>后续显示</th><th>覆盖结束</th><th>复查</th><th>来源</th></tr></thead><tbody>' +
      audits.map(function (a) {
        return "<tr><td><code>" + esc(a.track_id) + "</code></td><td class='tc'>" + tc(a.clear_us) +
          "</td><td class='tc'>" + (a.valid_until_us == null ? "∞" : tc(a.valid_until_us)) +
          "</td><td class='tc'>" + (a.next_display_us == null ? "无" : tc(a.next_display_us)) +
          "</td><td class='tc'>" + (a.coverage_end_us == null ? "—" : tc(a.coverage_end_us)) +
          "</td><td><span class='purple'>" + esc(a.recheck) + "</span></td>" +
          "<td>" + esc(a.source && a.source.reel_id) + " L" + (a.source && a.source.scc_line) + " " + esc(a.source && a.source.timecode) + "</td></tr>";
      }).join("") + "</tbody></table>"
      : '<p class="muted">本窗口没有检测到显式清屏事件。</p>';
  }

  function renderOccurrences() {
    var host = document.getElementById("occurrenceTable");
    var occ = DATA.occurrences || [];
    host.innerHTML = occ.length ?
      '<table><thead><tr><th>实际文字</th><th>原轨</th><th>卷</th><th>行/列</th><th>节目时间</th><th>样式</th><th>SCC 来源</th></tr></thead><tbody>' +
      occ.map(function (o) {
        var st = o.style || {};
        var style = [st.italic ? "斜" : "", st.underline ? "下划" : "", st.color || ""].filter(Boolean).join("/") || "plain";
        return "<tr><td>" + esc(o.text.replace(/\\u00a0/g, " ")) + "</td>" +
          "<td><code>" + esc(o.track_id) + "</code></td><td>" + esc(o.reel_id) + "</td>" +
          "<td>R" + o.row + " / C" + o.column + "</td><td class='tc'>" + tc(o.start_us) + "</td>" +
          "<td>" + esc(style) + "</td>" +
          "<td class='muted'>" + esc(o.source && o.source.path) + " L" + (o.source && o.source.scc_line) + " " + esc(o.source && o.source.timecode) + "</td></tr>";
      }).join("") + "</tbody></table>"
      : '<p class="muted">窗口内无文字定位记录。</p>';
  }

  function renderClips() {
    var host = document.getElementById("clipTable");
    var clips = DATA.clips || [];
    host.innerHTML = clips.length ?
      '<table><thead><tr><th>裁片</th><th>轨</th><th>时间</th><th>实际文字（含屏区）</th></tr></thead><tbody>' +
      clips.map(function (cl) {
        var body = (cl.lines || []).map(function (l) {
          return "<div><span class='pos'>R" + l.row + "C" + l.column + "</span> " + esc(l.text.replace(/\\u00a0/g, " ")) + "</div>";
        }).join("");
        return "<tr><td><code>" + esc(cl.clip_id) + "</code></td><td><code>" + esc(cl.track_id) + "</code></td>" +
          "<td class='tc'>" + tc(cl.start_us) + "<br>→ " + tc(cl.end_us) + "</td><td>" + body + "</td></tr>";
      }).join("") + "</tbody></table>"
      : '<p class="muted">没有可读回的内容裁片（可能整段为清空或缺料）。</p>';
    document.getElementById("readPaths").innerHTML =
      (DATA.read_paths || []).map(function (p) { return "<code>" + esc(p) + "</code>"; }).join("<br>") || "—";
  }

  function renderAll() {
    var scrub = document.getElementById("scrub");
    scrub.max = Math.max(0, SEGS.length - 1);
    scrub.value = state.index;
    document.getElementById("prevBtn").disabled = state.index <= 0;
    document.getElementById("nextBtn").disabled = state.index >= SEGS.length - 1;
    renderScreen(); renderDetail(); renderSegList(); renderCoverage(); renderOccurrences(); renderClips();
  }

  function stopPlay() {
    state.playing = false;
    document.getElementById("playBtn").textContent = "▶ 播放";
    if (state.timer) { clearInterval(state.timer); state.timer = null; }
  }
  document.getElementById("prevBtn").onclick = function () {
    stopPlay(); if (state.index > 0) { state.index--; renderAll(); }
  };
  document.getElementById("nextBtn").onclick = function () {
    stopPlay(); if (state.index < SEGS.length - 1) { state.index++; renderAll(); }
  };
  document.getElementById("scrub").oninput = function (e) {
    stopPlay(); state.index = parseInt(e.target.value, 10); renderAll();
  };
  document.getElementById("playBtn").onclick = function () {
    if (state.playing) { stopPlay(); return; }
    state.playing = true; this.textContent = "⏸ 暂停";
    state.timer = setInterval(function () {
      if (state.index >= SEGS.length - 1) { stopPlay(); return; }
      state.index++; renderAll();
    }, 1400);
  };

  renderAll();
})();
</script>
</body>
</html>
"""
