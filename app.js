"use strict";
// ---- which build this is ----
// Replaced at deploy time by scripts/stamp_build.mjs; left as the placeholder
// when served from a checkout, which is how a dev copy tells itself apart.
//
// Pages serves everything with a fixed 10-minute max-age, so a stale index.html
// is unavoidable. What the build id fixes is not being able to *tell*: it
// travels in every freeze snapshot, and the data files carry it in their URLs,
// so a cached page can never pair with a newer schedule.json than its own.
const BUILD = "__BUILD__";
const V_SCHEDULE = "__V_SCHEDULE__", V_TILES = "__V_TILES__";
const DEPLOYED = !BUILD.startsWith("__");     // false in a working copy
// Set by checkVersion() below, and reported in every snapshot. Declared up here
// because resourceStats() reads it and is defined long before the poll is.
let staleBuild = null;

const cv = document.getElementById("c"), ctx = cv.getContext("2d");
// A canvas past a certain size stops being accelerated and falls back to
// software: a cliff, not a slope. Measured here at a fixed view: 4096x1900
// costs 0.5 ms a frame, 5120x1900 costs 9.7 ms, for 25% more pixels. A 2560 CSS
// px window at DPR 2 lands the wrong side of it.
//
// So the backing store is capped and the ratio follows it, costing a little
// sharpness on very wide windows. DPR is therefore read at call time everywhere
// (transforms, sprite sizes, tile level, zoom limit) rather than being constant.
const MAX_CANVAS_PX = 4096;
let DPR = Math.min(devicePixelRatio || 1, 2);
let W = 0, H = 0;
function resize() {
  W = Math.max(1, innerWidth); H = Math.max(1, innerHeight);
  const raw = Math.min(devicePixelRatio || 1, 2);
  const fit = Math.min(raw, MAX_CANVAS_PX / W, MAX_CANVAS_PX / H);
  cv.width = Math.max(1, Math.round(W * fit));
  DPR = cv.width / W;                  // the ratio the buffer actually has
  cv.height = Math.max(1, Math.round(H * DPR));
  cv.style.width = W + "px"; cv.style.height = H + "px";
}
addEventListener("resize", () => { resize(); });
resize();

// ---- view (map px -> screen) ----
const view = { x: 0, y: 0, k: 0.2 };   // screen = (map - x,y) * k
function fitView(mw, mh) {
  view.k = Math.min(W / mw, H / mh);
  view.x = (mw - W / view.k) / 2;
  view.y = (mh - H / view.k) / 2;
}
// Keep the map on screen. Zoomed in, a map edge may come at most PAN_MARGIN of
// the viewport inside the screen edge. Zoomed out far enough that the map fits
// with that margin, the whole map stays on screen. Without this, a pan can
// leave only empty background in view.
const PAN_MARGIN = 0.25;
function clampAxis(v, span, size) {
  const m = PAN_MARGIN * span;
  const lo = Math.min(-m, size - span), hi = Math.max(size - span + m, 0);
  return Math.min(hi, Math.max(lo, v));
}
function clampView() {
  if (!map) return;
  view.x = clampAxis(view.x, W / view.k, map.width);
  view.y = clampAxis(view.y, H / view.k, map.height);
}

// ---- state ----
let map = null, data = null;
let shapes = [];        // {pts: Float32Array, cum: Float32Array}
let insetRuns = [];     // per shape: null or [{d, p}] mirroring it into the DTLA inset
let insetRanges = [];   // each run's entry and exit on the geographic shape, 0..1
let insetRect = null;   // [x0, y0, x1, y1] inset frame in map px
let trips = [];         // {r, p, times:Int32Array, t0, t1}
let vAlpha = null;      // per-trip opacity, eased in real time so vehicles fade in/out
const FADE_SEC = 0.16;  // how long a vehicle takes to fade on appear/disappear
let sprites = [];       // per route: {img, w, h}
let simT = 0;           // seconds since midnight
let playing = true;
let pathTrip = -1;      // index into trips whose path is shown, or -1
// The sheet already draws every route in its own ink, so tracing a path in that
// same color loses it in the line underneath, and which line the vehicle is on
// is the whole question. A fixed bright stroke reads against the map's muted
// palette instead; magenta is what scripts/debug_line.py reaches for first, so
// the browser and the offline tool draw a path the same way.
const PATH_INK = "#FF00FF";
const PATH_ALPHA = 0.55;
let lastFrame = performance.now();
const speedSel = document.getElementById("speed");
const scrub = document.getElementById("scrub");
const playBtn = document.getElementById("play");
const stats = document.getElementById("stats");

// URL params: ?t=HH:MM start time, ?speed=N, ?paused=1, ?live
const qp = new URLSearchParams(location.search);
const refreshState = history.state?.transitRefresh;
const resume = refreshState?.version === 1 ? refreshState : null;
if (qp.get("t")) { const [h, m] = qp.get("t").split(":").map(Number); simT = h * 3600 + (m || 0) * 60; }
if (qp.get("speed")) speedSel.value = qp.get("speed");

function setPlaying(on) { playing = on; playBtn.textContent = on ? "⏸" : "▶"; }
if (qp.get("paused")) setPlaying(false);

function togglePlay() {
  if (live) return;   // the wall clock is not ours to pause
  setPlaying(!playing);
}
playBtn.onclick = togglePlay;
scrub.oninput = () => { simT = +scrub.value; };
// space always plays/pauses, and never re-activates the last-clicked control
addEventListener("keydown", e => {
  if (e.code !== "Space" || e.metaKey || e.ctrlKey || e.altKey) return;
  if (e.target.id === "find") return;   // a space typed into the find box
  e.preventDefault();
  togglePlay();
});

// ---- Los Angeles' day ----
// Both modes open on today's timetable, the build carrying one per weekday, and
// live additionally holds the clock to Los Angeles' at 1×. No realtime feed
// behind either, so what they show is where each vehicle is *due*.
let live = qp.has("live");

// Seconds since midnight in Los Angeles, which is the schedule's zone rather
// than the viewer's. Through Intl rather than a fixed offset, which is an hour wrong for
// half the year.
const LA_ZONE = "America/Los_Angeles";
const laParts = new Intl.DateTimeFormat("en-US", {
  timeZone: LA_ZONE, hourCycle: "h23",
  hour: "2-digit", minute: "2-digit", second: "2-digit",
});
function laTimeOfDay(ms) {
  let s = 0;
  for (const { type, value } of laParts.formatToParts(new Date(ms))) {
    if (type === "hour") s += (+value % 24) * 3600;          // h23 still says 24 in some engines
    else if (type === "minute") s += +value * 60;
    else if (type === "second") s += +value;
  }
  // zone offsets are whole minutes, so the wall clock's fraction completes it
  return s + (ms % 1000) / 1000;
}

const DAY_NAMES = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];
const laDayFmt = new Intl.DateTimeFormat("en-US", { timeZone: LA_ZONE, weekday: "long" });

// Formatting a date every frame would allocate in the hot path. The offset is
// constant between DST switches and the weekday between midnights, so keep both
// and re-measure rarely; a caller that knows the day just turned over expires
// the sample itself rather than waiting for it to age out.
const LA_RESAMPLE_MS = 60000;
let laOffset = 0, laOffsetAt = -Infinity, laDow = 0;
function laResample() {
  const ms = Date.now();
  if (ms - laOffsetAt >= LA_RESAMPLE_MS) {
    laOffset = laTimeOfDay(ms) - ms / 1000;
    laDow = DAY_NAMES.indexOf(laDayFmt.format(new Date(ms)));
    laOffsetAt = ms;
  }
  return ms;
}
function liveClock() {
  const ms = laResample();
  const t = (ms / 1000 + laOffset) % 86400;
  return t < 0 ? t + 86400 : t;
}
// Seconds since midnight as "h:mm AM".
function clock12(t) {
  const h = Math.floor(t / 3600) % 24;
  const mm = String(Math.floor(t % 3600 / 60)).padStart(2, "0");
  return `${h % 12 || 12}:${mm} ${h < 12 ? "AM" : "PM"}`;
}

// The weekday it is in Los Angeles, 0 = Sunday.
function laDay() { laResample(); return laDow; }
// The weekday whose timetable is on screen. It opens on Los Angeles' today, the
// popover's picker changes it, and the clock passing midnight advances it.
let simDay = laDay();

// Open on the clock rather than at midnight, so the first thing on screen is
// the network as it is now; ?t= still says otherwise. The scrubber is set from
// here too, since when paused no frame will do it and it would read midnight.
if (!qp.get("t")) simT = liveClock();
scrub.value = simT | 0;

// ---- popover: view mode, then which systems are shown ----
const bar = document.getElementById("bar");
const filtersEl = document.getElementById("filters");
const sysBtn = document.getElementById("sys");
let sysOn = [];
let sysBoxes = [];      // the popover's per-system checkboxes, by system index
// index.html has to stay byte-identical across deploys, so markup added since
// brings its own styles, since a cached copy would not carry them.
sysBtn.title = "settings";
sysBtn.innerHTML = `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor"
  stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="vertical-align:-3px">
  <circle cx="12" cy="12" r="3"/>
  <path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33
    1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06
    a2 2 0 1 1-2.83-2.83l.06-.06A1.65 1.65 0 0 0 4.68 15a1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09
    A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06A1.65 1.65 0 0 0 9 4.68
    1.65 1.65 0 0 0 10 3.17V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06
    a2 2 0 1 1 2.83 2.83l-.06.06A1.65 1.65 0 0 0 19.4 9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09
    a1.65 1.65 0 0 0-1.51 1z"/></svg>`;
const panelCss = document.createElement("style");
panelCss.textContent = `
  #filters .modes { display: flex; gap: 6px; }
  #filters .modes button { flex: 1 1 0; background: rgba(255,255,255,.12); color: #fff;
                           border: 0; border-radius: 8px; padding: 6px 14px;
                           font: inherit; cursor: pointer; }
  #filters .modes button:hover { background: rgba(255,255,255,.22); }
  #filters .modes button[aria-pressed=true] { background: #e8a33d; color: #201800;
                                              font-weight: 600; }
  #filters .modes { margin-bottom: 10px; padding-bottom: 10px;
                    border-bottom: 1px solid rgba(255,255,255,.25); }
  #filters .toprow { display: flex; align-items: center; justify-content: space-between;
                     gap: 8px; margin-bottom: 9px; }
  #filters .day { display: block; background: #333; color: #fff;
                  border: 0; border-radius: 6px; padding: 4px 6px; font: inherit;
                  font-weight: 600; cursor: pointer; }
  #filters .findbtn { display: flex; align-items: center; justify-content: center;
                      background: rgba(255,255,255,.12); color: #fff; border: 0;
                      border-radius: 6px; padding: 6px; cursor: pointer; }
  #filters .findbtn:hover { background: rgba(255,255,255,.22); }
  #filters .tools { display: flex; gap: 6px; flex: none; }
  #filters .helpbtn { width: 26px; height: 26px; padding: 0; font: inherit;
                      font-weight: 700; }
  /* The highlighted line, between the day picker and the find button. It takes
     the row's spare width and truncates rather than widening the popover. */
  #filters .line { flex: 1 1 auto; min-width: 0; padding: 4px 8px; border-radius: 6px;
                   background: rgba(255,255,255,.12); font-weight: 600;
                   white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  #filters .line .what { font-weight: 400; opacity: .7; margin-right: 6px; }
  #bar :disabled { opacity: .35; }
  /* Stops iOS Safari double-tap zoom on the controls; taps, drags and pinch still work. */
  #bar, #filters, #bar *, #filters * { touch-action: manipulation; }
  #filters .headrow { display: flex; align-items: center; justify-content: space-between;
                      gap: 16px; border-bottom: 1px solid rgba(255,255,255,.25);
                      padding-bottom: 8px; }
  #filters .headrow .head { border: 0; padding: 0; }
  #filters .count { display: none; font-variant-numeric: tabular-nums; opacity: .7;
                    white-space: nowrap; }
  /* Never wider than the screen, or the clamp below puts its left edge offscreen. */
  #filters { box-sizing: border-box; max-width: calc(100vw - 16px); }
  /* Phones: the bar spans the screen, the play button narrows and the vehicle
     count moves into the popover, so the slider gets the freed width. */
  @media (max-width: 640px) {
    #bar { left: 10px; right: 10px; transform: none; max-width: none; padding-left: 8px; }
    #bar #play { width: 24px; }
    #bar input[type=range] { flex: 1 1 0; width: auto; }
    #stats .cnt { display: none; }
    #filters .count { display: block; }
    /* Two equal columns that wrap long names, instead of two max-content ones. */
    #filters .grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px 12px; }
    #filters label { white-space: normal; align-items: flex-start; }
    #filters label input { flex: none; margin-top: 1px; }
  }
`;
document.head.append(panelCss);
sysBtn.onclick = () => {
  if (filtersEl.classList.toggle("open")) {
    // center over the button, clamped to the viewport; aim the caret at it
    const cx = sysBtn.getBoundingClientRect().left + sysBtn.offsetWidth / 2;
    const w = filtersEl.offsetWidth;
    const left = Math.max(Math.min(cx - w / 2, W - w - 8), 8);
    filtersEl.style.left = left + "px";
    filtersEl.style.setProperty("--caret-x", (cx - left) + "px");
  }
};

// Live drives the clock from outside, so the transport controls are disabled
// rather than hidden, since the bar losing half its width reads as breakage. The speed
// would read as wrong rather than inert at 60×, so live lends it a 1× of its own.
const liveSpeed = new Option("1×", "1");
let speedWas = "";
let modeBtns = [];
const daySel = document.createElement("select");
daySel.className = "day";
daySel.title = "which day's timetable to play";
for (const [i, name] of DAY_NAMES.entries()) daySel.append(new Option(name, i));
daySel.onchange = () => { simDay = +daySel.value; };
// The bar's readout in three parts so the count can be hidden on its own. The
// popover repeats the count for when it is.
const statsTime = document.createElement("span");
const statsCount = document.createElement("span");
const statsExtra = document.createElement("span");
statsCount.className = "cnt";
stats.append(statsTime, statsCount, statsExtra);
const countEl = document.createElement("div");
countEl.className = "count";
// The highlighted line, tapped or found, is named in the popover rather than
// in the bar, so the bar keeps its width for the slider.
const lineEl = document.createElement("div");
lineEl.className = "line";
lineEl.hidden = true;
const lineWhat = document.createElement("span");
lineWhat.className = "what";
const lineName = document.createElement("span");
lineEl.append(lineWhat, lineName);
let lineShown = "";
function showLine(what, name) {
  const key = what + "\n" + name;
  if (key === lineShown) return;   // written every frame; touch the DOM on change only
  lineShown = key;
  lineEl.hidden = !name;
  lineWhat.textContent = what;
  lineName.textContent = name;
  lineEl.title = name ? `${what} ${name}` : "";   // the row truncates on a narrow screen
}
function setLive(on) {
  const was = live;
  live = on;
  if (live) {
    // Entering live returns to today. The clock is taken over here rather than
    // on the next frame, which would read the jump as midnight passing.
    if (!was) simDay = laDay();
    simT = liveClock();
    setPlaying(true);   // a disabled ▶ over a moving map reads as stuck
    if (!liveSpeed.parentNode) { speedWas = speedSel.value; speedSel.append(liveSpeed); }
    speedSel.value = liveSpeed.value;
  } else if (liveSpeed.parentNode) {
    liveSpeed.remove();
    speedSel.value = speedWas;
  }
  playBtn.disabled = scrub.disabled = speedSel.disabled = live;
  for (const [btn, isLive] of modeBtns) btn.setAttribute("aria-pressed", String(isLive === live));
  daySel.value = simDay;
}

function buildPanel(systems, groups) {
  const modes = document.createElement("div");
  modes.className = "modes";
  modeBtns = [["Time-lapse", false], ["Live", true]].map(([label, isLive]) => {
    const btn = document.createElement("button");
    btn.textContent = label;
    btn.onclick = () => setLive(isLive);
    modes.append(btn);
    return [btn, isLive];
  });
  // The same box as ⌘F / Ctrl+F, for touch screens and anyone who doesn't know
  // the shortcut.
  const findBtn = document.createElement("button");
  findBtn.className = "findbtn";
  findBtn.title = "find a line (⌘F / Ctrl+F)";
  findBtn.setAttribute("aria-label", "find a line");
  findBtn.innerHTML = `<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor"
    stroke-width="2.5" stroke-linecap="round"><circle cx="11" cy="11" r="7"/>
    <path d="M20 20l-4-4"/></svg>`;
  findBtn.onclick = () => {
    filtersEl.classList.remove("open");
    openFind();
  };
  const helpBtn = document.createElement("button");
  helpBtn.className = "findbtn helpbtn";
  helpBtn.title = "what you can do here";
  helpBtn.setAttribute("aria-label", "help");
  helpBtn.textContent = "?";
  helpBtn.onclick = () => {
    filtersEl.classList.remove("open");
    openHelp();
  };
  const topRow = document.createElement("div");
  topRow.className = "toprow";
  const tools = document.createElement("div");
  tools.className = "tools";
  tools.append(findBtn, helpBtn);
  topRow.append(daySel, lineEl, tools);
  filtersEl.append(topRow, modes);
  buildFilters(systems, groups || []);
  setLive(live);
}

// A group (the many small operators the sheet lists together) gets one box
// standing for all its systems; every other system gets its own.
function buildFilters(systems, groups) {
  sysOn = systems.map(name => resume?.systems?.[name] !== false);
  const allCb = document.createElement("input");
  allCb.type = "checkbox";
  function syncAll() {
    const on = sysOn.filter(Boolean).length;
    allCb.checked = on === sysOn.length;
    allCb.indeterminate = on > 0 && on < sysOn.length;
  }
  syncAll();
  const head = document.createElement("label");
  head.className = "head";
  head.append(allCb, "All systems");
  const grid = document.createElement("div");
  grid.className = "grid";
  const grouped = new Map();
  for (const g of groups) for (const i of g.sy) grouped.set(i, g);
  const entries = [];
  systems.forEach((name, i) => {
    const g = grouped.get(i);
    if (!g) entries.push([name, [i]]);
    else if (g.sy[0] === i) entries.push([g.n, g.sy]);
  });
  const boxes = entries.map(([name, members]) => {
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = members.some(i => sysOn[i]);
    cb.indeterminate = cb.checked && members.some(i => !sysOn[i]);
    for (const i of members) sysBoxes[i] = cb;
    cb.onchange = () => {
      for (const i of members) sysOn[i] = cb.checked;
      cb.indeterminate = false;
      syncAll();
    };
    const lab = document.createElement("label");
    lab.append(cb, name);
    grid.append(lab);
    return cb;
  });
  allCb.onchange = () => {
    allCb.indeterminate = false;
    sysOn.fill(allCb.checked);
    boxes.forEach(b => { b.checked = allCb.checked; b.indeterminate = false; });
  };
  const headRow = document.createElement("div");
  headRow.className = "headrow";
  headRow.append(head, countEl);
  filtersEl.append(headRow, grid);
}

// ---- auto-hide the control bar; wake on activity near the bottom edge ----
let barTimer = 0;
function bumpBar() {
  bar.classList.remove("faded");
  clearTimeout(barTimer);
  barTimer = setTimeout(() => {
    if (filtersEl.classList.contains("open")) { bumpBar(); return; }
    bar.classList.add("faded");
  }, 5000);
}
addEventListener("mousemove", e => { if (H - e.clientY < 140) bumpBar(); });
addEventListener("touchstart", e => {
  const t = e.touches[0];
  if (t && H - t.clientY < 140) bumpBar();
}, { passive: true });
for (const el of [bar, filtersEl])
  for (const ev of ["pointerdown", "input"]) el.addEventListener(ev, bumpBar);
bumpBar();

// ---- help ----
// A card listing the controls. It opens by itself on the first visit, and the
// ? button in the settings popover reopens it. Closing it records the visit in
// localStorage. Wording follows the input: "tap" on a touch screen, "click"
// otherwise, and keyboard shortcuts only where there is likely a keyboard.
const HELP_SEEN_KEY = "transit.helpSeen";
const touchFirst = matchMedia("(pointer: coarse)").matches;
const modKey = /Mac|iPhone|iPad/.test(navigator.platform) ? "⌘" : "Ctrl+";
const helpCss = document.createElement("style");
helpCss.textContent = `
  #help { position: fixed; inset: 0; display: none; place-items: center;
          background: rgba(10,10,15,.45); z-index: 10; padding: 16px;
          box-sizing: border-box; touch-action: pan-y; }
  #help.open { display: grid; }
  #help .card { position: relative; width: min(760px, 100%); max-height: 100%;
                overflow-y: auto; box-sizing: border-box;
                background: rgba(20,20,25,.94); color: #fff; border-radius: 14px;
                padding: 20px 22px 18px; backdrop-filter: blur(6px);
                box-shadow: 0 8px 30px rgba(0,0,0,.4); font-size: 14px;
                line-height: 1.4; }
  #help h2 { margin: 0 28px 6px 0; font-size: 18px; }
  #help .intro { margin: 0 0 14px; opacity: .8; }
  #help .intro a { color: inherit; text-decoration: underline; text-underline-offset: 2px; }
  #help .intro a:hover { color: #f0b459; }
  #help dl { display: grid; grid-template-columns: max-content 1fr;
             gap: 10px 14px; margin: 0; align-items: baseline; }
  #help dt { justify-self: start; white-space: nowrap;
             background: rgba(255,255,255,.12); border-radius: 6px;
             padding: 2px 8px; font-size: 13px; font-weight: 600; }
  #help dd { margin: 0; }
  #help .x { position: absolute; top: 12px; right: 12px; width: 30px; height: 30px;
             background: transparent; color: #fff; border: 0; border-radius: 8px;
             font-size: 20px; line-height: 1; cursor: pointer; }
  #help .x:hover { background: rgba(255,255,255,.16); }
  #help .foot { display: flex; align-items: center; justify-content: space-between;
                gap: 12px; margin-top: 18px; padding-top: 12px;
                border-top: 1px solid rgba(255,255,255,.25); }
  #help .foot span { opacity: .7; font-size: 13px; }
  #help .ok { flex: none; background: #e8a33d; color: #201800; border: 0;
              border-radius: 8px; padding: 7px 16px; font: inherit;
              font-weight: 600; cursor: pointer; }
  #help .ok:hover { background: #f0b459; }
  @media (max-width: 520px) {
    #help { padding: 12px; }
    #help .card { padding: 18px 16px 14px; }
    #help dl { grid-template-columns: 1fr; gap: 4px; }
    #help dd { margin-bottom: 8px; }
    #help .foot { flex-wrap: wrap; }
    #help .ok { flex: 1 1 auto; }
  }
  /* Phones held sideways: tighter spacing so the footer fits without scrolling. */
  @media (max-height: 480px) {
    #help { padding: 8px; }
    #help .card { padding: 14px 18px 12px; }
    #help .intro { margin-bottom: 10px; }
    #help dl { row-gap: 6px; }
    #help .foot { margin-top: 12px; padding-top: 8px; }
  }
`;
document.head.append(helpCss);
const tap = touchFirst ? "Tap" : "Click";
const helpRows = [
  [touchFirst ? "Drag · Pinch" : "Drag · Scroll",
   "Pan and zoom. On a trackpad or on mobile, swipe to pan and pinch to zoom."],
  [`${tap} a vehicle`, `Show its route. ${tap} an empty spot to hide it.`],
  [touchFirst ? "Double-tap a vehicle" : "Double-click a vehicle",
   "Keep the map centered on it. Drag the map to stop."],
  ...touchFirst ? [] : [[`${modKey}F`, "Search for a line by number, such as 720 or A. Esc clears the highlight."]],
  [touchFirst ? "Slider" : "Space · Slider",
   "Play or pause, and change the time of day. The menu next to the slider sets speed."],
  ["Settings ⚙",
   "Choose Time-lapse or Live, pick a weekday, find a line, and filter transit systems."],
];
const helpEl = document.createElement("div");
helpEl.id = "help";
helpEl.innerHTML = `<div class="card" role="dialog" aria-modal="true" aria-labelledby="help-title">
  <button class="x" aria-label="close">×</button>
  <h2 id="help-title">LA transit map</h2>
  <p class="intro">This map shows every scheduled bus and train in the Los Angeles area on
    <a href="https://www.metro.net/riding/schedules/" target="_blank" rel="noopener">Metro's
    system map</a>.</p>
  <dl></dl>
  <div class="foot"><span>To open this again, ${touchFirst ? "use" : "press ? or use"} the ? button in settings.</span>
    <button class="ok">Got it</button></div>
</div>`;
const helpList = helpEl.querySelector("dl");
for (const [key, text] of helpRows) {
  const dt = document.createElement("dt"), dd = document.createElement("dd");
  dt.textContent = key; dd.textContent = text;
  helpList.append(dt, dd);
}
document.body.append(helpEl);
function openHelp() {
  helpEl.classList.add("open");
  helpEl.querySelector(".ok").focus({ preventScroll: true });
}
function closeHelp() {
  helpEl.classList.remove("open");
  try { localStorage.setItem(HELP_SEEN_KEY, "1"); } catch (e) { /* storage blocked */ }
}
helpEl.querySelector(".x").onclick = closeHelp;
helpEl.querySelector(".ok").onclick = closeHelp;
// a press on the backdrop closes it; one inside the card does not
helpEl.addEventListener("pointerdown", e => { if (e.target === helpEl) closeHelp(); });
// a trackpad pinch over the card would otherwise zoom the page rather than nothing
helpEl.addEventListener("wheel", e => { if (e.ctrlKey) e.preventDefault(); }, { passive: false });
helpEl.addEventListener("gesturestart", e => e.preventDefault());
// Capture phase, so Escape closes the card without also clearing a found line.
addEventListener("keydown", e => {
  if (e.key !== "Escape" || !helpEl.classList.contains("open")) return;
  e.preventDefault();
  e.stopImmediatePropagation();
  closeHelp();
}, { capture: true });
// ? opens the card and closes it again. Not while typing into a text field,
// where ? is a character.
addEventListener("keydown", e => {
  if (e.key !== "?" || e.metaKey || e.ctrlKey || e.altKey || e.repeat) return;
  const el = e.target;
  if (el.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName)) return;
  e.preventDefault();
  if (helpEl.classList.contains("open")) closeHelp();
  else { filtersEl.classList.remove("open"); openHelp(); }
});
// An automatic reload for a new build restores a session already under way.
let helpSeen = true;
try { helpSeen = !!localStorage.getItem(HELP_SEEN_KEY); } catch (e) { /* storage blocked */ }
if (!helpSeen && !resume) openHelp();

// ---- tile pyramid (levels are pixels per map coordinate) ----
const TILE = 512;
const TILE_LEVELS = [0.25, 0.5, 1, 2, 4, 8];
// Decoded tiles use up to 1 MB apiece. Only part of the pyramid stays resident.
//
// They are ImageBitmaps rather than <img> elements because an <img> does not own
// its decoded surface. It names one in the browser's image cache, which the
// document cannot free. Dropping the element only releases a reference, so
// evictions leaked until the content process died. close() frees the surface
// then and there, so the live set is what the cache says it is.
//
// The budget must never fall below one frame's working set: the cascade can draw
// three levels at once, and a budget under that evicts tiles the same frame is
// still drawing, which reads as stutter rather than as a slow cache. So it
// follows demand: twice the recent peak, floored and capped. levelsFor() bounds
// demand under the cap, so the two never have to fight.
const TILE_FLOOR = 192;        // tiles; a small viewport still caches usefully
const TILE_CEIL = 256;         // tiles, and 1 MB each: the live-memory ceiling
const TILE_HEADROOM = 1.25;    // budget over working set; a frame must never
                               // evict a tile it is itself still drawing
const TILE_INFLIGHT = 12;      // concurrent decodes; see pumpTiles
const tileCache = new Map();   // "level/c_r" -> tile, held in LRU order
const tileQueue = [];          // tiles waiting for a decode slot, oldest first
let tilesDrawn = 0, tileEvictions = 0, tileDemand = 0;
let tileDecodes = 0, tileDiscards = 0, tileErrors = 0, tileInflight = 0;
let tilePx = 0, peakTileMB = 0;   // live decoded tile pixels, and the high-water mark

function tileBudget() {
  // levelsFor() keeps demand at or under TILE_CEIL / TILE_HEADROOM, so this is
  // always comfortably above one frame's working set without the cap giving way.
  return Math.min(TILE_CEIL, Math.max(TILE_FLOOR, Math.ceil(tileDemand * 2)));
}

// Release a tile's decoded surface now, and abandon a fetch still on its way.
function dropTile(t) {
  t.dead = true;
  t.state = "dead";
  if (t.bmp) { tilePx -= t.bmp.width * t.bmp.height; t.bmp.close(); t.bmp = null; }
  if (t.ctl) { t.ctl.abort(); t.ctl = null; }
}

function evictTiles(budget) {
  if (tileCache.size < budget) return;
  const keep = Math.floor(budget * 0.75);  // still comfortably above one frame
  for (const [k, t] of tileCache) {        // oldest entries first
    // Keep the six overview tiles available during pans and failed detail loads.
    if (t.level === TILE_LEVELS[0]) continue;
    tileCache.delete(k);
    dropTile(t);
    tileEvictions++;
    if (tileCache.size <= keep) break;
  }
}

// Retry failed tiles a bounded number of times. Coarser tiles fill the gaps.
const TILE_RETRY_MS = 4000;    // before a failed tile is asked for again
const TILE_TRIES = 3;          // attempts before it is left alone for good

// Nothing is fetched for a view that is still moving. A zoom gesture walks
// through every level, each stop asking for a screenful of tiles it will have
// left before they arrive, measured at ~50 bitmaps created and closed per
// second, none on screen long enough to be seen. The tile budget bounds what is
// resident and says nothing about that churn. So the ask is deferred and the
// view drawn from what is cached, which is what the coarse levels are for.
// TILE_SETTLE_MS holds back a flung gesture without interrupting a slow one.
const TILE_SETTLE_MS = 140;
let viewMovedAt = 0, viewSeen = "";
let tilesMayLoad = true;      // set once a frame, from the view's own stillness
let tileHoldFrames = 0;       // how many frames were drawn with loading held off
// A tile that was never asked for. Returned instead of a cache entry on a miss
// while the view moves, because *recording* the miss is itself the damage:
// inserting a placeholder counts against the budget and evicts a decoded tile
// that is still on screen, to reserve room for one nobody has asked for.
const COLD = { state: "idle", bmp: null };

function wantTile(t) {
  // "idle" is a tile the cache knows it needs and has deliberately not asked
  // for yet. It becomes "queued" on the first look after the view settles.
  if (t.state !== "idle") return;
  t.state = "queued";
  tileQueue.push(t);
  pumpTiles();
}

function getTile(level, c, r) {
  const key = `${level}/${c}_${r}`;
  let t = tileCache.get(key);
  if (t) {                                // re-insert: Map iterates in insertion
    tileCache.delete(key);                // order, so this is the LRU bookkeeping
    tileCache.set(key, t);
    if (tilesMayLoad) wantTile(t);
    if (t.state === "error" && t.tries < TILE_TRIES
        && performance.now() - t.errAt >= TILE_RETRY_MS) {
      t.state = "queued";
      tileQueue.push(t);
      pumpTiles();
    }
    return t;
  }
  if (!tilesMayLoad) return COLD;
  evictTiles(tileBudget());
  t = { level, c, r, key, bmp: null, ctl: null, state: "idle", dead: false,
        tries: 0, errAt: 0 };
  tileCache.set(key, t);
  wantTile(t);
  return t;
}

// A pan asks for tiles far faster than they decode, and every decode in flight
// is another megabyte allocated at once. The peak, not the resident set, is
// what runs a process out of image memory. So decodes are rationed, and the
// queue is served newest-first: the newest request is what the current view is
// waiting on, while anything still queued from a view two gestures ago has
// usually been evicted already and is skipped on sight.
function pumpTiles() {
  if (tileQueue.length > 4 * TILE_CEIL) {   // compact away the evicted backlog
    let n = 0;
    for (const t of tileQueue) if (t.state === "queued") tileQueue[n++] = t;
    tileQueue.length = n;
  }
  while (tileInflight < TILE_INFLIGHT && tileQueue.length) {
    const t = tileQueue.pop();
    if (t.state === "queued") fetchTile(t);
  }
}

async function fetchTile(t) {
  t.state = "loading";
  t.ctl = new AbortController();
  tileInflight++;
  try {
    const res = await fetch(`tiles/${t.level}/${t.c}_${t.r}.webp?v=${V_TILES}`, { signal: t.ctl.signal });
    if (!res.ok) throw new Error(`tile ${t.key}: HTTP ${res.status}`);
    const bmp = await createImageBitmap(await res.blob());
    if (t.dead) { bmp.close(); tileDiscards++; return; }   // evicted mid-flight
    t.bmp = bmp; t.state = "ready";
    tilePx += bmp.width * bmp.height;
    const liveMB = tilePx * 4 / 1048576;
    if (liveMB > peakTileMB) peakTileMB = +liveMB.toFixed(1);
    tileDecodes++;
    bgDirty = true;                       // a newly arrived tile must repaint
  } catch (err) {
    // An evicted tile aborts its own fetch, so only a real failure counts. The
    // tile stays in the cache as an error and getTile() retries it a few times
    // on a delay, so a blip heals instead of pinning coarse tiles under every
    // recompose for as long as the view holds the tile.
    if (!t.dead) { t.state = "error"; t.errAt = performance.now(); t.tries++; tileErrors++; }
  } finally {
    tileInflight--;
    t.ctl = null;
    pumpTiles();
  }
}

// These surfaces are the page's to free, so a reload starts from nothing
// instead of stacking a second set on top of the first.
addEventListener("pagehide", () => {
  for (const t of tileCache.values()) dropTile(t);
  tileCache.clear();
  tileQueue.length = 0;
});
// the tile column/row range covering the viewport, for a tile size in map px
function tileRange(ts) {
  return [
    Math.max(0, Math.floor(view.x / ts)),
    Math.max(0, Math.floor(view.y / ts)),
    Math.min(Math.ceil(map.width / ts) - 1, Math.floor((view.x + W / view.k) / ts)),
    Math.min(Math.ceil(map.height / ts) - 1, Math.floor((view.y + H / view.k) / ts)),
  ];
}

// how many tiles this level needs to cover the viewport
function levelCost(level) {
  const [c0, r0, c1, r1] = tileRange(TILE / level);
  return Math.max(0, c1 - c0 + 1) * Math.max(0, r1 - r0 + 1);
}

// The cascade to draw for a given sharpness: every level up to the one that is
// sharp enough, coarsest first, so coarser tiles back-fill while finer ones load.
//
// A level costs 4x the one below it, so both bounds here exist to stop the naive
// rule, take the finest level that isn't too soft, from exhausting graphics
// memory. SHARP_ENOUGH refuses to trade up for less than a tenth of sharpness.
// And a tier is most expensive at the moment it engages, while the viewport is
// still at its widest, at a cost that scales with the window: a tier that
// doesn't fit the memory ceiling is skipped until zooming in shrinks its
// footprint. Costs a little sharpness on a large window for a few tenths of zoom.
const SHARP_ENOUGH = 0.9;      // accept a tier within this fraction of sharp
function levelsFor(want) {
  const levels = [];
  for (const level of TILE_LEVELS) {
    if (levels.length && level / 2 >= want * SHARP_ENOUGH) break;
    levels.push(level);
  }
  // Drop the finest tier while a single frame's tiles wouldn't fit under the
  // ceiling with headroom. Keep the coarsest tier as a loading fallback.
  let cost = levels.reduce((n, l) => n + levelCost(l), 0);
  while (levels.length > 1 && cost * TILE_HEADROOM > TILE_CEIL) {
    cost -= levelCost(levels.pop());
  }
  return levels;
}

// whether every tile this level needs for the viewport has finished decoding
function levelReady(level) {
  const [c0, r0, c1, r1] = tileRange(TILE / level);
  for (let r = r0; r <= r1; r++)
    for (let c = c0; c <= c1; c++)
      if (getTile(level, c, r).state !== "ready") return false;   // also queues the load
  return true;
}

function drawTiles(g) {
  tilesDrawn = 0;
  if (!map) return;
  const want = view.k * DPR;                         // needed px per map px
  let levels = levelsFor(want);
  if (!levels.length) return;
  // Size the budget from what this frame needs *before* touching the cache. A
  // budget that lags demand by a frame spends that frame evicting tiles it is
  // about to ask for again, which is a whole frame of thrash on every zoom.
  let wanted = 0;
  for (const level of levels) wanted += levelCost(level);
  tileDemand = Math.max(wanted, tileDemand * 0.99);  // decaying peak
  // Once the finest level has every tile it needs, the levels beneath it are
  // covered pixel for pixel: drawing them is wasted fill, and keeps their tiles
  // hot in a cache that has better uses for the room.
  const fine = levels[levels.length - 1];
  if (levels.length > 1 && levelReady(fine)) levels = [fine];
  for (const level of levels) {
    const ts = TILE / level;                         // tile size in map px
    const [c0, r0, c1, r1] = tileRange(ts);
    for (let r = r0; r <= r1; r++)
      for (let c = c0; c <= c1; c++) {
        const t = getTile(level, c, r);
        if (t.state === "ready") {
          const b = t.bmp;    // its own size: the last row and column are cropped
          // Shared edges land on the same device pixel, without canvas seams.
          const scale = view.k * DPR;
          const x0 = Math.round((c * ts - view.x) * scale);
          const y0 = Math.round((r * ts - view.y) * scale);
          const x1 = Math.round((c * ts + b.width / level - view.x) * scale);
          const y1 = Math.round((r * ts + b.height / level - view.y) * scale);
          g.drawImage(b, x0 / scale + view.x, y0 / scale + view.y,
                      (x1 - x0) / scale, (y1 - y0) / scale);
          tilesDrawn++;
        }
      }
  }
}

// ---- background compositing ----
// The background changes only when the view moves or a tile finishes loading,
// but vehicles move every frame, so recomposing 200+ scaled tile draws inside
// every repaint is what makes a large window stutter. It is fill cost, not cache
// cost. So compose into an offscreen canvas and blit that: a still view pays for
// the background once instead of 60 times a second.
const bg = document.createElement("canvas");
const bgCtx = bg.getContext("2d");
let bgKey = "", bgDirty = true, bgComposes = 0;

// Whether the browser took the canvases away. A 2D context is lost when the
// process holding its surfaces goes (usually the GPU process), and the browser
// says so with a main-thread event, which these freezes leave running, so this
// either catches one outright or rules it out.
//
// The event is not cancelled, so the browser restores the context itself. What
// it cannot restore is what was drawn, so both caches are invalidated here;
// otherwise a survived loss paints nothing over nothing and looks like the
// freeze it just recovered from.
let ctxLost = 0, ctxRestored = 0, ctxLostAt = 0;
for (const c of [cv, bg]) {
  c.addEventListener("contextlost", () => {
    ctxLost++; ctxLostAt = Math.round(performance.now());
    noteEvent("contextlost");
    console.error("[transit] canvas context lost: the browser took the drawing "
                  + "surfaces away. Recorded; transitFreeze() reads it back.");
  });
  c.addEventListener("contextrestored", () => {
    ctxRestored++;
    noteEvent("contextrestored");
    bgDirty = true;                                  // recompose from scratch
    for (const s of spriteBmp) if (s) s.px = -1;      // and re-raster the fleet
  });
}

function composeBackground() {
  const key = `${view.x}|${view.y}|${view.k}`;
  if (!bgDirty && key === bgKey && bg.width === cv.width && bg.height === cv.height) return;
  bgKey = key; bgDirty = false; bgComposes++;
  if (bg.width !== cv.width || bg.height !== cv.height) {
    bg.width = cv.width; bg.height = cv.height;      // resizing also clears it
  }
  bgCtx.setTransform(DPR, 0, 0, DPR, 0, 0);
  bgCtx.fillStyle = "#cfe3ec";
  bgCtx.fillRect(0, 0, W, H);
  bgCtx.setTransform(DPR * view.k, 0, 0, DPR * view.k,
                     -view.x * DPR * view.k, -view.y * DPR * view.k);
  drawTiles(bgCtx);
}

// Whether the selected detail level covers the viewport.
function tilesCover() {
  if (!map) return false;
  const levels = levelsFor(view.k * DPR);
  if (!levels.length) return false;
  return levelReady(levels[levels.length - 1]);
}

// ---- pan / zoom ----
let dragging = false, lx = 0, ly = 0, downX = 0, downY = 0, pressOnMap = false;
// any press on the map dismisses the filter popover
cv.addEventListener("pointerdown", () => filtersEl.classList.remove("open"));
cv.addEventListener("mousedown", e => {
  dragging = true; lx = e.clientX; ly = e.clientY;
  downX = e.clientX; downY = e.clientY; pressOnMap = true;
  cv.classList.add("drag");
});
addEventListener("mouseup", e => {
  dragging = false; cv.classList.remove("drag");
  // a press that didn't turn into a drag is a click: show/hide a vehicle's path
  if (pressOnMap && Math.hypot(e.clientX - downX, e.clientY - downY) < 5) handleTap(e.clientX, e.clientY);
  pressOnMap = false;
});
addEventListener("mousemove", e => {
  if (!dragging) return;
  if (Math.hypot(e.clientX - downX, e.clientY - downY) >= 5) follow = null;
  view.x -= (e.clientX - lx) / view.k; view.y -= (e.clientY - ly) / view.k;
  lx = e.clientX; ly = e.clientY;

});
function zoomAt(cx, cy, f) {
  const mx = view.x + cx / view.k, my = view.y + cy / view.k;
  view.k = Math.min(8 / DPR, Math.max(0.08, view.k * f));  // cap at deepest tile level's 1:1
  view.x = mx - cx / view.k; view.y = my - cy / view.k;
}
// Trackpad gestures follow Maps.app: two-finger swipe pans, pinch zooms about
// the pointer. macOS keeps sending wheel events through the momentum phase, so
// panning glides to a stop on its own; hand-rolled easing would fight the OS.
//
// A pinch arrives as a ctrlKey wheel event (Chrome, Firefox, Edge); Safari sends
// gesture events instead, handled below, so the two paths can't both fire.
// Telling a real mouse wheel from a two-finger swipe takes a different tell in
// each browser: Firefox delivers a physical wheel in line units and a trackpad
// in pixels, while Chrome and Safari use pixels for both and only the legacy
// wheelDeltaY stays coarse (multiples of 120) for a physical notch. Safari on
// macOS accelerates the wheel into fractional notches, so neither of those
// holds there; its deltaY is a whole multiple of WHEEL_QUANTUM instead, as is
// Chrome's on macOS, and a trackpad's never is.
//
// The test is applied to the first event of a gesture and held for the rest,
// since a hard flick mid-swipe can throw a delta as coarse as a mouse notch, and
// a gesture that changes its mind halfway is worse than one misread throughout.
const WHEEL_NOTCH = 40;      // px of deltaY below which it can't be a mouse notch
const WHEEL_GAP = 150;       // ms of quiet that ends a gesture
const WHEEL_QUANTUM = 4.000244140625;  // px; macOS WebKit/Blink mouse-wheel step
let wheelMode = null, wheelAt = 0;
function isMouseWheel(e) {
  if (e.deltaMode !== 0) return true;            // Firefox sends a wheel in lines
  if (e.deltaY !== 0 && e.deltaY % WHEEL_QUANTUM === 0) return true;
  const wd = e.wheelDeltaY;                      // Blink/WebKit legacy delta: a
  if (wd) return Math.abs(wd) % 120 === 0;       // notch steps by 120, a trackpad
                                                 // reports arbitrary pixels
  return e.deltaX === 0 && Number.isInteger(e.deltaY) && Math.abs(e.deltaY) >= WHEEL_NOTCH;
}
cv.addEventListener("wheel", e => {
  e.preventDefault();
  const now = performance.now();
  if (now - wheelAt > WHEEL_GAP) wheelMode = null;
  wheelAt = now;
  if (e.ctrlKey) {                                   // a pinch identifies itself
    wheelMode = null;
    zoomAt(e.clientX, e.clientY, Math.exp(-e.deltaY * 0.01));
    return;
  }
  if (wheelMode === null) wheelMode = isMouseWheel(e) ? "zoom" : "pan";
  if (wheelMode === "zoom") zoomAt(e.clientX, e.clientY, Math.exp(-e.deltaY * 0.0015));
  else { view.x += e.deltaX / view.k; view.y += e.deltaY / view.k; follow = null; }
}, { passive: false });

// Safari: trackpad pinch as WebKit gesture events, scale being cumulative
let pinchScale = 1;
cv.addEventListener("gesturestart", e => { e.preventDefault(); pinchScale = e.scale || 1; });
cv.addEventListener("gesturechange", e => {
  e.preventDefault();
  if (pinchScale > 0 && e.scale > 0) zoomAt(e.clientX, e.clientY, e.scale / pinchScale);
  pinchScale = e.scale;
});
cv.addEventListener("gestureend", e => e.preventDefault());

// touch: one finger pans, two fingers pinch-zoom around the pinch midpoint
let touches = new Map();
let tapStart = null;   // {x, y} of a candidate single-finger tap, else null
function touchPts(e) { for (const t of e.changedTouches) touches.set(t.identifier, [t.clientX, t.clientY]); }

// Touch momentum. Each move records the gesture's running pan (screen px) and
// zoom (log scale). On release, the rate over the last FLING_WINDOW_MS carries
// on and decays exponentially, so a flick glides to a stop. A finger held still
// before lifting has no recent samples and releases nothing.
const FLING_WINDOW_MS = 100;   // motion this recent sets the release rate
const FLING_MIN_SPAN_MS = 16;  // fewer ms of samples than this is not a rate
const FLING_PAN_TAU = 325;     // ms for pan speed to fall to 1/e
const FLING_ZOOM_TAU = 200;    // ms for zoom rate to fall to 1/e
const FLING_MAX_PAN = 6;       // px/ms
const FLING_MAX_ZOOM = 0.008;  // log-scale per ms
const FLING_STOP_PAN = 0.02;   // px/ms below which the pan stops
const FLING_STOP_ZOOM = 0.0002;// log-scale per ms below which the zoom stops
let fling = null;              // {vx, vy, vz, fx, fy, at} while gliding, else null
let gestPan = [0, 0], gestZoom = 0, gestFocus = [0, 0];
let gestSamples = [];          // [{t, x, y, z}] newest last
function noteGesture() {
  const t = performance.now();
  gestSamples.push({ t, x: gestPan[0], y: gestPan[1], z: gestZoom });
  while (gestSamples.length > 2 && t - gestSamples[1].t > FLING_WINDOW_MS) gestSamples.shift();
}
function startFling() {
  const now = performance.now();
  const recent = gestSamples.filter(s => now - s.t <= FLING_WINDOW_MS);
  if (recent.length < 2) return;
  const a = recent[0], b = recent[recent.length - 1], span = b.t - a.t;
  if (span < FLING_MIN_SPAN_MS) return;
  let vx = (b.x - a.x) / span, vy = (b.y - a.y) / span;
  let vz = Math.max(-FLING_MAX_ZOOM, Math.min(FLING_MAX_ZOOM, (b.z - a.z) / span));
  const pan = Math.hypot(vx, vy);
  if (pan > FLING_MAX_PAN) { vx *= FLING_MAX_PAN / pan; vy *= FLING_MAX_PAN / pan; }
  if (pan < FLING_STOP_PAN) vx = vy = 0;
  if (Math.abs(vz) < FLING_STOP_ZOOM) vz = 0;
  if (vx || vy || vz) fling = { vx, vy, vz, fx: gestFocus[0], fy: gestFocus[1], at: now };
}
// Advance the glide to `now`. Integrating the decay exactly over the frame gap
// keeps the distance covered independent of the frame rate.
function stepFling(now) {
  if (!fling) return;
  const dt = Math.max(0, now - fling.at);
  fling.at = Math.max(fling.at, now);
  const dp = Math.exp(-dt / FLING_PAN_TAU), dz = Math.exp(-dt / FLING_ZOOM_TAU);
  const sx = fling.vx * FLING_PAN_TAU * (1 - dp), sy = fling.vy * FLING_PAN_TAU * (1 - dp);
  view.x -= sx / view.k; view.y -= sy / view.k;
  if (fling.vz) zoomAt(fling.fx + sx, fling.fy + sy, Math.exp(fling.vz * FLING_ZOOM_TAU * (1 - dz)));
  fling.fx += sx; fling.fy += sy;
  fling.vx *= dp; fling.vy *= dp; fling.vz *= dz;
  if (Math.hypot(fling.vx, fling.vy) < FLING_STOP_PAN) fling.vx = fling.vy = 0;
  if (Math.abs(fling.vz) < FLING_STOP_ZOOM) fling.vz = 0;
  if (!fling.vx && !fling.vy && !fling.vz) fling = null;
}

cv.addEventListener("touchstart", e => {
  e.preventDefault();
  // A touch that stops a glide only stops it; it is not a tap on what is under it.
  const stopped = fling !== null;
  fling = null;
  if (touches.size === 0) { gestPan = [0, 0]; gestZoom = 0; gestSamples = []; }
  touchPts(e);
  noteGesture();
  tapStart = e.touches.length === 1 && !stopped ? { x: e.touches[0].clientX, y: e.touches[0].clientY } : null;
}, { passive: false });
cv.addEventListener("touchmove", e => {
  e.preventDefault();
  const prev = new Map(touches);
  touchPts(e);
  const ids = [...touches.keys()];
  if (ids.length === 1 && prev.has(ids[0])) {
    const [px, py] = prev.get(ids[0]), [cx, cy] = touches.get(ids[0]);
    view.x -= (cx - px) / view.k; view.y -= (cy - py) / view.k;
    gestPan[0] += cx - px; gestPan[1] += cy - py; gestFocus = [cx, cy];
    if (Math.hypot(gestPan[0], gestPan[1]) > 8) follow = null;
    noteGesture();
  } else if (ids.length >= 2 && prev.has(ids[0]) && prev.has(ids[1])) {
    const [ax0, ay0] = prev.get(ids[0]), [bx0, by0] = prev.get(ids[1]);
    const [ax1, ay1] = touches.get(ids[0]), [bx1, by1] = touches.get(ids[1]);
    const d0 = Math.hypot(bx0 - ax0, by0 - ay0), d1 = Math.hypot(bx1 - ax1, by1 - ay1);
    const mx = (ax1 + bx1) / 2, my = (ay1 + by1) / 2;
    const dx = mx - (ax0 + bx0) / 2, dy = my - (ay0 + by0) / 2;
    view.x -= dx / view.k; view.y -= dy / view.k;
    if (d0 > 0 && d1 > 0) { zoomAt(mx, my, d1 / d0); gestZoom += Math.log(d1 / d0); }
    gestPan[0] += dx; gestPan[1] += dy; gestFocus = [mx, my];
    noteGesture();
  }
  // any second finger or meaningful drift disqualifies the tap
  if (tapStart) {
    const c = touches.get(ids[0]);
    if (ids.length !== 1 || (c && Math.hypot(c[0] - tapStart.x, c[1] - tapStart.y) > 8)) tapStart = null;
  }
}, { passive: false });
const endTouch = e => {
  if (tapStart && touches.size <= 1) {
    const t = e.changedTouches[0];
    if (t && Math.hypot(t.clientX - tapStart.x, t.clientY - tapStart.y) < 8) handleTap(tapStart.x, tapStart.y);
  }
  tapStart = null;
  for (const t of e.changedTouches) touches.delete(t.identifier);
  if (touches.size === 0 && e.type === "touchend") startFling();
};
cv.addEventListener("touchend", endTouch);
cv.addEventListener("touchcancel", endTouch);

// ---- sprites ----
// Drawn at exactly the size they will occupy in device pixels, so drawImage
// copies 1:1 instead of resampling. A sprite scaled to fit is only clean where
// the scale lands on a whole ratio; between those, sub-pixel motion keeps
// reshuffling which source pixels land where, and the sprite twitches instead
// of gliding.
function drawSprite(g, route, px) {
  const rail = route.rail, R = rail ? 12 : 9.5, half = R + 2;
  const k = px / (half * 2);          // device px per map-unit of sprite
  g.scale(k, k);
  g.beginPath(); g.arc(half, half, R, 0, 7);
  g.fillStyle = route.c; g.fill();
  g.lineWidth = rail ? 2 : 1.2; g.strokeStyle = "rgba(255,255,255,.9)"; g.stroke();
  g.fillStyle = route.t;
  const label = route.n;
  // Character count sets the starting size, then the measured width settles
  // it. Count alone assumes digits: a two-letter designation like WM or SP is
  // half again as wide as "22" at the same size and runs over the disc.
  let fs = label.length <= 2 ? 12 : label.length === 3 ? 9.5 : 7;
  const fit = R * 1.7;             // chord the label has to sit inside
  g.font = `bold ${fs}px -apple-system, Arial`;
  const w = g.measureText(label).width;
  if (w > fit) g.font = `bold ${fs * fit / w}px -apple-system, Arial`;
  g.textAlign = "center"; g.textBaseline = "middle";
  g.fillText(label, half, half + 0.5);
}

// One reused bitmap per route, resized in place when the size it needs changes.
//
// Keyed on the integer pixel size `spriteSize` rounds to, NOT on `view.k`. A
// float key rebuilt every visible route's canvas on every frame of a zoom's
// momentum tail; canvases look tiny to the JS heap while their buffers are
// large, so the buffers outran GC until an allocation failed. Reusing the
// element frees the old buffer synchronously and caps live canvases at one per
// route.
//
// Phases. Safari snaps an unscaled draw at a fractional position to whole
// pixels, so a vehicle moving under a pixel a frame (zoomed out, or in live
// mode) holds still and then jumps a pixel. So the bitmap can grow into a grid
// of spritePhases(px)² copies, each shifted right and down by a fraction of a
// device pixel, in cells one pixel wider than the sprite. A vehicle is copied
// from the cell matching its fractional position to a whole-pixel spot under
// the identity transform, which every browser does as a plain pixel copy.
// Only WebKit (Safari, and every browser on iOS) gets the grid. Chrome and
// Firefox resample a fractional draw smoothly, so they draw the single sprite
// under the map transform; the grid's rounded positions and per-vehicle
// transform changes made them pan and zoom less smoothly.
//
// A size change rasters only the base cell, as a single sprite would, so a
// zoom costs what it did before the grid. A route's whole grid is rastered at
// once, the first time one of its vehicles is drawn after the zoom has held
// for SPRITE_SETTLE_MS, and for at most SPRITE_GRIDS_PER_FRAME routes a frame.
// Until then its vehicles are drawn from the base cell at their exact
// position. Building cells one at a time, or between the steps of a wheel or
// pinch zoom whose next size change discards them, adds several ms a frame.
// Small sprites move in third-pixel steps and large ones in half-pixel steps.
// A 4×4 grid tripled desktop frame cost in Chrome with every route on screen.
const spriteBmp = [];
const SPRITE_GRIDS_PER_FRAME = 8;
const SPRITE_SETTLE_MS = 250;        // zoom must hold this long before grids are built
let spriteGridBudget = 0;            // grids this frame may still raster
let spriteK = 0, spriteKAt = 0;      // the zoom last drawn, and when it changed
const SPRITE_GRID = /AppleWebKit/.test(navigator.userAgent) && !/Chrome|Chromium/.test(navigator.userAgent);
function spritePhases(px) { return px <= 32 ? 3 : 2; }

function rasterCell(s, i, a, b, n) {
  const g = s.cv.getContext("2d"), cell = s.px + 1;
  g.save();
  g.translate(a * cell + a / n, b * cell + b / n);
  drawSprite(g, data.routes[i], s.px);
  g.restore();
}

function spriteAt(i, px) {
  let s = spriteBmp[i];
  if (!s) s = spriteBmp[i] = { cv: document.createElement("canvas"), px: -1, grid: false };
  if (s.px !== px) {
    s.cv.width = s.cv.height = SPRITE_GRID ? px + 1 : px;   // resize in place; frees the old buffer
    s.px = px;
    s.grid = false;
    rasterCell(s, i, 0, 0, 1);
  }
  return s;
}

// Draw route ri's sprite centered on map point (x, y). Leaves the map transform set.
function drawVehicle(ri, x, y, s) {
  const px = spriteSize(sprites[ri].half, s);
  const sp = spriteAt(ri, px), f = DPR * view.k;
  if (!SPRITE_GRID) {
    const sw = px / f;                      // map units that land on exactly px device px
    ctx.drawImage(sp.cv, x - sw / 2, y - sw / 2, sw, sw);
    return;
  }
  const n = spritePhases(px), cell = px + 1;
  const dx = (x - view.x) * f - px / 2, dy = (y - view.y) * f - px / 2;   // top-left, device px
  const qx = Math.round(dx * n), qy = Math.round(dy * n);
  const ix = Math.floor(qx / n), iy = Math.floor(qy / n);
  const a = qx - ix * n, b = qy - iy * n;
  if (!sp.grid && spriteGridBudget > 0) {
    sp.cv.width = sp.cv.height = n * cell;
    for (let bb = 0; bb < n; bb++) for (let aa = 0; aa < n; aa++) rasterCell(sp, ri, aa, bb, n);
    sp.grid = true;
    spriteGridBudget--;
  }
  ctx.setTransform(1, 0, 0, 1, 0, 0);
  if (sp.grid) ctx.drawImage(sp.cv, a * cell, b * cell, cell, cell, ix, iy, cell, cell);
  else ctx.drawImage(sp.cv, 0, 0, cell, cell, dx, dy, cell, cell);
  ctx.setTransform(f, 0, 0, f, -view.x * f, -view.y * f);
}

// geometry only; the bitmap is made on demand at the size the frame needs
function makeSprite(route) {
  const R = route.rail ? 12 : 9.5;
  return { half: R + 2 };
}

// The device-pixel size a sprite occupies this frame.
function spriteSize(half, s) {
  return Math.max(6, Math.round(half * 2 * s * DPR * view.k));
}

// ---- the day on screen ----
// The file carries every trip of the week once, and `tripDays[i]` is a bitmask
// of the weekdays trip i runs on (bit 0 = Sunday). A day is a filter over that
// one list, so the arrival times are built once and the turn of the day costs
// a pass, not a rebuild. Both modes ask for today; a session open across Los
// Angeles midnight is handed the next day's.
let allTrips = [];       // every trip in the file, in draw order
const byDay = new Map(); // weekday -> the trips of `allTrips` running that day
let dayShown = null;     // the weekday now in `trips`

// GTFS times are minute-quantized, so consecutive stops can share a
// timestamp (or sit 1s apart, a scheduler trick to force ordering) while
// the bus travels between them, teleporting the vehicle. Spread each run
// of (near-)tied times over the adjacent gap, proportional to distance.
function detie(times, dist) {
  const n = times.length;
  let i = 0;
  while (i < n - 1) {
    if (times[i+1] - times[i] > 1) { i++; continue; }
    let j = i;
    while (j + 1 < n && times[j+1] - times[j] <= 1) j++;
    if (j + 1 < n) {           // spread [i..j+1] over the gap that follows
      const T = times[i], U = times[j+1], D = dist[j+1] - dist[i];
      if (D > 0) for (let m = i + 1; m <= j; m++)
        times[m] = T + (U - T) * (dist[m] - dist[i]) / D;
    } else if (i > 0) {        // run ends the trip: use the preceding gap
      const T = times[i-1], U = times[j], D = dist[j] - dist[i-1];
      if (D > 0) for (let m = i; m < j; m++)
        times[m] = T + (U - T) * (dist[m] - dist[i-1]) / D;
    }
    i = j;
  }
}
// distance for de-tying: downtown the main map is so compressed that stop
// distances plateau, which would starve inset-moving segments of time, so
// weigh inset movement (at ~1/5 scale, the inset's magnification) too
function effDist(pat) {
  const dd = pat.d, ir = pat.ir, id = pat.id;
  if (!ir) return dd;
  const eff = new Float64Array(dd.length);
  for (let i = 1; i < dd.length; i++) {
    let step = dd[i] - dd[i-1];
    if (ir[i] >= 0 && ir[i] === ir[i-1]) step = Math.max(step, Math.abs(id[i] - id[i-1]) / 5);
    eff[i] = eff[i-1] + step;
  }
  return eff;
}

function buildTrips() {
  const out = data.trips.map((raw, i) => ({
    r: raw[0], p: raw[1], raw, days: data.tripDays[i], times: null,
  }));
  // draw rail last so trains sit on top of the bus swarm
  out.sort((a, b) => (data.routes[a.r].rail ? 1 : 0) - (data.routes[b.r].rail ? 1 : 0));
  return out;
}

const patternDistances = new Map();
function decodeTrip(tr) {
  if (tr.times) return;
  const t = tr.raw, times = new Float64Array(t.length - 2);
  times[0] = t[2];
  for (let i = 3; i < t.length; i++) times[i-2] = times[i-3] + t[i];
  const pat = data.patterns[tr.p];
  if (pat) {
    if (!patternDistances.has(tr.p)) patternDistances.set(tr.p, effDist(pat));
    detie(times, patternDistances.get(tr.p));
  }
  tr.times = times;
  tr.t0 = times[0];
  tr.t1 = times[times.length - 1];
}

// Buckets preserve draw order and include every trip touching their interval.
const TRIP_BUCKET_SEC = 300;
let tripBuckets = [], fadingTrips = new Set();
function indexTrips(rows) {
  const buckets = Array.from({ length: 86400 / TRIP_BUCKET_SEC }, () => []);
  rows.forEach((tr, i) => {
    const first = Math.max(0, Math.floor(tr.t0 / TRIP_BUCKET_SEC));
    const last = Math.min(buckets.length - 1, Math.floor(tr.t1 / TRIP_BUCKET_SEC));
    for (let b = first; b <= last; b++) buckets[b].push(i);
  });
  return buckets;
}
function frameTripIndices(t) {
  const bucket = tripBuckets[Math.floor(t / TRIP_BUCKET_SEC)] || [];
  if (!fadingTrips.size) return bucket;
  return [...new Set([...bucket, ...fadingTrips])].sort((a, b) => a - b);
}

// Play weekday `day`'s timetable.
function showDay(day) {
  if (day === dayShown) return;
  dayShown = day;
  if (!allTrips.length) allTrips = buildTrips();
  if (!byDay.has(day)) byDay.set(day, allTrips.filter(t => t.days >> day & 1));
  trips = byDay.get(day);
  trips.forEach(decodeTrip);
  tripBuckets = indexTrips(trips);
  fadingTrips.clear();
  daySel.value = day;
  vAlpha = new Float32Array(trips.length);   // all hidden; they fade in on the next frame
  pathTrip = -1;                             // trip indices are this day's own
}

// ---- load ----
// Map coordinates match map.png and the tile builder. No full-map bitmap is loaded.
map = { width: 4096, height: 4139 };
fitView(map.width, map.height);
if (qp.get("k")) view.k = +qp.get("k");
if (qp.get("x")) view.x = +qp.get("x");
if (qp.get("y")) view.y = +qp.get("y");
if (Array.isArray(resume?.center) && resume.center.every(Number.isFinite) && resume.center.length === 2
    && Number.isFinite(resume.zoom) && resume.zoom > 0) {
  view.k = Math.min(8 / DPR, resume.zoom);
  view.x = resume.center[0] - W / (2 * view.k);
  view.y = resume.center[1] - H / (2 * view.k);
}
// Load the overview and visible detail alongside the schedule.
const overviewLevel = TILE_LEVELS[0], overviewSpan = TILE / overviewLevel;
for (let r = 0; r < Math.ceil(map.height / overviewSpan); r++)
  for (let c = 0; c < Math.ceil(map.width / overviewSpan); c++) getTile(overviewLevel, c, r);
drawTiles(bgCtx);
fetch(`schedule.json?v=${V_SCHEDULE}`).then(r => {
  if (!r.ok) throw new Error(`Schedule request failed (${r.status})`);
  return r.json();
}).then(d => {
  data = d;

  function toShape(flat) {
    const pts = Float32Array.from(flat);
    const n = flat.length / 2;
    const cum = new Float32Array(n);
    for (let i = 1; i < n; i++) {
      const dx = pts[2*i] - pts[2*i-2], dy = pts[2*i+1] - pts[2*i-1];
      cum[i] = cum[i-1] + Math.hypot(dx, dy);
    }
    return { pts, cum };
  }
  shapes = d.shapes.map(toShape);
  sprites = d.routes.map(makeSprite);
  buildPanel(d.systems || [], d.groups);
  insetRect = d.insetRect;
  insetRuns = (d.insets || []).map(runs => runs && runs.map(toShape));
  insetRanges = d.insetRanges || [];
  showDay(simDay);
  restoreRefreshState();
  armFrame();
  checkVersion();
}, error => {   // download failures only; a fault in the handler above still throws
  stats.textContent = "Could not load schedules. Reload to retry.";
  stats.title = error.message;
  console.error(error);
});

// average speed (map px / sec) of segment i -> i+1; 0 if degenerate
function segSpeed(times, d, i) {
  const span = times[i+1] - times[i];
  return span > 0 ? (d[i+1] - d[i]) / span : 0;
}

// distance along shape at time t within segment [lo, hi], using a monotone
// cubic Hermite over distance-vs-time. Endpoint slopes are the average of the
// adjacent segments' speeds, so velocity is continuous across stop times.
// Per-segment easing (the old smoothstep) made every vehicle pulse to a halt
// at each stop, which read as rhythmic jerking at low speed multipliers.
// `halt` makes the vehicle come to rest at each stop instead of carrying its
// speed through: zero tangents turn the cubic into a smoothstep, so it pulls
// away, runs, and brakes to a standstill at the platform, all within the
// scheduled time. Trains stop at stations you can see on the map, the white
// circles, and gliding through one at line speed reads as wrong; buses call
// at unmarked kerbside stops every couple of blocks, where halting at each
// would just look like a stutter.
function distAt(times, d, lo, hi, t, halt) {
  const span = times[hi] - times[lo];
  if (span <= 0) return d[lo];
  const f = (t - times[lo]) / span;
  const delta = (d[hi] - d[lo]) / span;
  if (delta === 0) return d[lo];
  let m0 = 0, m1 = 0;
  if (!halt) {
    m0 = lo > 0 ? (segSpeed(times, d, lo - 1) + delta) / 2 : delta;
    m1 = hi < times.length - 1 ? (delta + segSpeed(times, d, hi)) / 2 : delta;
    // Fritsch–Carlson clamp keeps the cubic monotone (no backing up / overshoot)
    m0 = Math.min(Math.max(m0 / delta, 0), 3) * delta;
    m1 = Math.min(Math.max(m1 / delta, 0), 3) * delta;
  }
  const f2 = f * f, f3 = f2 * f;
  return (2*f3 - 3*f2 + 1) * d[lo] + (f3 - 2*f2 + f) * span * m0
       + (3*f2 - 2*f3) * d[hi] + (f3 - f2) * span * m1;
}

function posAlong(shape, dist) {
  const { pts, cum } = shape;
  let lo = 0, hi = cum.length - 1;
  if (dist <= 0) return [pts[0], pts[1]];
  if (dist >= cum[hi]) return [pts[2*hi], pts[2*hi+1]];
  while (hi - lo > 1) { const m = (lo + hi) >> 1; (cum[m] <= dist ? lo = m : hi = m); }
  const f = (dist - cum[lo]) / (cum[hi] - cum[lo] || 1);
  return [pts[2*lo] + (pts[2*hi] - pts[2*lo]) * f,
          pts[2*lo+1] + (pts[2*hi+1] - pts[2*lo+1]) * f];
}

// trace a shape's polyline into the current path (used by the path inspector)
function strokeShape(shape) {
  const pts = shape.pts, n = pts.length >> 1;
  if (n < 2) return;
  ctx.beginPath();
  ctx.moveTo(pts[0], pts[1]);
  for (let i = 1; i < n; i++) ctx.lineTo(pts[2*i], pts[2*i+1]);
  ctx.stroke();
}

// on-screen sprite size factor: constant when zoomed out, grows gently with deep zoom
function spriteScale() {
  return 1 / view.k * Math.min(1, view.k * 2.3) * Math.min(2.2, Math.max(1, Math.sqrt(view.k)));
}

// Where a trip is on the clock: the stop pair it is between and how far along
// its shape that puts it, or null if it isn't running. Both the way a vehicle
// is drawn on the main map and the way it is mirrored into the call-out start
// here, and so does the picker: a tap testing a position the renderer didn't
// compute the same way is a tap that lands on nothing.
function tripAt(tr, t) {
  if (t < tr.t0 || t > tr.t1) return null;
  const pat = data.patterns[tr.p];
  if (!pat) return null;
  const times = tr.times, d = pat.d;
  let lo = 0, hi = times.length - 1;
  while (hi - lo > 1) { const m = (lo + hi) >> 1; (times[m] <= t ? lo = m : hi = m); }
  return { pat, lo, hi, dist: distAt(times, d, lo, hi, t, data.routes[tr.r].rail) };
}

// map-px position of a trip's vehicle at time t, or null if it isn't running
function vehiclePos(tr, t) {
  const a = tripAt(tr, t);
  return a && posAlong(shapes[a.pat.s], a.dist);
}

// Place a vehicle on its inset run. Source-distance boundaries keep separate
// visits apart and retain movement before an exit and after a re-entry.
function insetPosAt(pat, lo, hi, dist, tc, times) {
  const ir = pat.ir;
  if (!ir) return null;
  const ra = ir[lo], rb = ir[hi];
  const span = pat.d[hi] - pat.d[lo], tspan = times[hi] - times[lo];
  const fp = Math.min(1, Math.max(0, span > 0 ? (dist - pat.d[lo]) / span
                                  : tspan > 0 ? (tc - times[lo]) / tspan : 0));
  if (ra >= 0 && ra === rb) {
    return posAlong(insetRuns[pat.s][ra], pat.id[lo] + (pat.id[hi] - pat.id[lo]) * fp);
  }
  const ranges = insetRanges[pat.s], u = pat.u;
  if (ranges && u) {
    const at = u[lo] + (u[hi] - u[lo]) * fp;
    for (let run = 0; run < ranges.length; run++) {
      const [start, end] = ranges[run];
      if (at < start || at > end) continue;
      const g = insetRuns[pat.s][run];
      const from = ra === run ? u[lo] : start;
      const to = rb === run ? u[hi] : end;
      const d0 = ra === run ? pat.id[lo] : 0;
      const d1 = rb === run ? pat.id[hi] : g.cum[g.cum.length - 1];
      const f = to > from ? Math.min(1, Math.max(0, (at - from) / (to - from))) : 0;
      return posAlong(g, d0 + (d1 - d0) * f);
    }
    return null;
  }
  // Older schedules have stop assignments but no entry/exit boundaries.
  if (ra < 0 && rb >= 0) return posAlong(insetRuns[pat.s][rb], pat.id[hi] * fp);
  if (ra >= 0 && rb < 0) {
    const g = insetRuns[pat.s][ra];
    return posAlong(g, pat.id[lo] + (g.cum[g.cum.length - 1] - pat.id[lo]) * fp);
  }
  return null;
}

// map-px position of a trip's mirrored vehicle inside the call-out, or null
function insetVehiclePos(tr, t) {
  const a = tripAt(tr, t);
  return a && insetPosAt(a.pat, a.lo, a.hi, a.dist, t, tr.times);
}

// index of the running vehicle under a screen point, or -1 if none is close enough
function pickVehicle(cx, cy) {
  if (!data) return -1;
  const mx = view.x + cx / view.k, my = view.y + cy / view.k;
  const s = spriteScale(), tol = 6 / view.k;   // a few screen px of slack for touch
  // Inside the call-out only the panel's own sprites are drawn. Main-map
  // vehicles passing under it are hidden, so a tap there tests the mirrors only.
  const inPanel = insetRect && mx >= insetRect[0] && mx <= insetRect[2]
                            && my >= insetRect[1] && my <= insetRect[3];
  for (const where of inPanel ? [insetVehiclePos] : [vehiclePos]) {
    let best = -1, bestD = Infinity;
    for (let i = 0; i < trips.length; i++) {
      const tr = trips[i];
      if (!sysOn[data.routes[tr.r].sy]) continue;
      const p = where(tr, simT);
      if (!p) continue;
      const rad = (sprites[tr.r].half + 2) * s + tol;
      const dx = p[0] - mx, dy = p[1] - my, dd = dx*dx + dy*dy;
      if (dd <= rad*rad && dd < bestD) { bestD = dd; best = i; }
    }
    if (best >= 0) return best;
  }
  return -1;
}

// path inspector: tapping a vehicle shows the line it runs; tapping another
// switches to it, tapping empty space hides the path. The selection outlives a
// pause in both directions: pressing play keeps the path up, which is what
// makes it useful for watching a vehicle run its variant rather than only for
// reading a frozen one. Only another tap (or filtering the system out) clears it.
// A second tap on the same vehicle within DOUBLE_TAP_MS follows it.
const DOUBLE_TAP_MS = 350, DOUBLE_TAP_PX = 24;
let lastTap = null;   // {t, x, y, trip} of the previous tap, or null
function handleTap(cx, cy) {
  const now = performance.now();
  pathTrip = pickVehicle(cx, cy);
  findShapes = null;
  const dbl = pathTrip >= 0 && lastTap && lastTap.trip === pathTrip
              && now - lastTap.t < DOUBLE_TAP_MS
              && Math.hypot(cx - lastTap.x, cy - lastTap.y) < DOUBLE_TAP_PX;
  lastTap = dbl ? null : { t: now, x: cx, y: cy, trip: pathTrip };
  if (dbl) startFollow(pathTrip);
}

// ---- find a line ----
// ⌘F / Ctrl+F opens a box over the map. Enter on a designation highlights every
// shape that line runs and flies the view to fit them. The browser's own find
// has nothing to search on a canvas, so the shortcut is taken over.
let findShapes = null;   // shape indices of the found line, or null
let findLabel = "";      // "720 · Metro Bus", for the popover
let findName = "";
let findSy = -1;         // the found line's system
let flight = null;       // {from, to, t0} view animation, or null
const FLY_MS = 700;
const findCss = document.createElement("style");
findCss.textContent = `
  #findbox { position: fixed; top: 14px; left: 50%; transform: translateX(-50%);
             width: min(320px, calc(100vw - 32px)); box-sizing: border-box;
             background: rgba(20,20,25,.92); color: #fff; border-radius: 12px;
             padding: 8px; display: none; backdrop-filter: blur(6px);
             box-shadow: 0 4px 18px rgba(0,0,0,.3); font-size: 14px; }
  #findbox.open { display: block; }
  #find { width: 100%; box-sizing: border-box; background: rgba(255,255,255,.12);
          color: #fff; border: 0; border-radius: 8px; padding: 8px 10px;
          font: inherit; font-size: 16px; outline: none; }
  #find::placeholder { color: rgba(255,255,255,.5); }
  #findbox ul { list-style: none; margin: 6px 0 0; padding: 0; max-height: 40vh;
                overflow-y: auto; }
  #findbox li { padding: 6px 10px; border-radius: 6px; cursor: pointer;
                display: flex; gap: 10px; align-items: baseline; }
  #findbox li b { min-width: 3em; }
  #findbox li span { opacity: .7; font-size: 13px; }
  #findbox li[aria-selected=true] { background: #e8a33d; color: #201800; }
  #findbox li[aria-selected=true] span { opacity: .8; }
  #findbox .none { padding: 6px 10px; opacity: .7; }
`;
document.head.append(findCss);
const findBox = document.createElement("div");
findBox.id = "findbox";
const findInput = document.createElement("input");
findInput.id = "find";
findInput.type = "text";
findInput.placeholder = "Find a line: 720, NH, A…";
findInput.autocomplete = "off";
findInput.spellcheck = false;
const findList = document.createElement("ul");
findBox.append(findInput, findList);
document.body.append(findBox);

// One entry per designation and system. A line the feed splits into several
// routes (a clockwise and a counterclockwise loop) is one entry with the shapes
// of all of them.
let findIndex = null;
function buildFindIndex() {
  const byKey = new Map();
  const routeShapes = data.routes.map(() => new Set());
  for (const t of data.trips) {
    const pat = data.patterns[t[1]];
    if (pat) routeShapes[t[0]].add(pat.s);
  }
  data.routes.forEach((r, i) => {
    const key = `${r.n}\u0000${r.sy}`;
    let e = byKey.get(key);
    if (!e) byKey.set(key, e = { n: r.n, norm: normLine(r.n), sy: r.sy, shapes: new Set() });
    for (const s of routeShapes[i]) e.shapes.add(s);
  });
  findIndex = [...byKey.values()].filter(e => e.shapes.size);
}
function normLine(s) { return s.toUpperCase().replace(/[\s\-]+/g, ""); }

let findHits = [], findSel = 0;
function findMatches(q) {
  const n = normLine(q);
  if (!n || !findIndex) return [];
  // exact designations first, then ones that start with the query; each in the
  // order the systems are listed, so Metro comes before a municipal namesake
  const rank = e => e.norm === n ? 0 : e.norm.startsWith(n) ? 1 : 2;
  return findIndex.filter(e => rank(e) < 2)
    .sort((a, b) => rank(a) - rank(b) || a.sy - b.sy
                    || a.norm.length - b.norm.length || a.norm.localeCompare(b.norm))
    .slice(0, 12);
}
function renderFindList() {
  findList.textContent = "";
  if (!findInput.value.trim()) return;
  if (!findHits.length) {
    const li = document.createElement("li");
    li.className = "none"; li.textContent = "No line with that designation";
    findList.append(li);
    return;
  }
  findHits.forEach((e, i) => {
    const li = document.createElement("li");
    li.setAttribute("aria-selected", String(i === findSel));
    const b = document.createElement("b"); b.textContent = e.n;
    const sp = document.createElement("span"); sp.textContent = data.systems[e.sy];
    li.append(b, sp);
    li.onmousedown = ev => { ev.preventDefault(); chooseFind(e); };
    findList.append(li);
  });
  findList.children[findSel]?.scrollIntoView({ block: "nearest" });
}
findInput.addEventListener("input", () => {
  findHits = findMatches(findInput.value);
  findSel = 0;
  renderFindList();
});
findInput.addEventListener("keydown", e => {
  if (e.key === "ArrowDown" || e.key === "ArrowUp") {
    e.preventDefault();
    if (!findHits.length) return;
    findSel = (findSel + (e.key === "ArrowDown" ? 1 : findHits.length - 1)) % findHits.length;
    renderFindList();
  } else if (e.key === "Enter") {
    e.preventDefault();
    if (findHits[findSel]) chooseFind(findHits[findSel]);
  } else if (e.key === "Escape") {
    e.preventDefault();
    closeFind();
  }
});
findInput.addEventListener("blur", () => closeFind());

function openFind() {
  if (!data) return;
  if (!findIndex) buildFindIndex();
  findBox.classList.add("open");
  findInput.focus();
  findInput.select();
  findHits = findMatches(findInput.value);
  findSel = 0;
  renderFindList();
}
function closeFind() {
  findBox.classList.remove("open");
  if (document.activeElement === findInput) findInput.blur();
}
addEventListener("keydown", e => {
  if ((e.metaKey || e.ctrlKey) && !e.altKey && e.key.toLowerCase() === "f") {
    e.preventDefault();
    openFind();
  } else if (e.key === "Escape" && !findBox.classList.contains("open") && findShapes) {
    findShapes = null;   // a second Escape drops the highlight
  }
});

function chooseFind(e) {
  closeFind();
  // a line whose system is filtered out would highlight nothing; show it
  if (!sysOn[e.sy] && sysBoxes[e.sy]) {
    sysBoxes[e.sy].checked = true;
    sysBoxes[e.sy].dispatchEvent(new Event("change"));
  }
  findShapes = [...e.shapes];
  findSy = e.sy;
  findLabel = `${e.n} · ${data.systems[e.sy]}`;
  findName = e.n;
  pathTrip = -1;
  flyToShapes(findShapes);
}

// Fit the shapes' bounding box in the window, less a margin and the control
// bar, zoomed no deeper than a street-level view.
const FIND_PAD = 48, FIND_BAR = 72, FIND_MAX_K = 3;
function flyToShapes(ids) {
  let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
  for (const s of ids) {
    const p = shapes[s].pts;
    for (let i = 0; i < p.length; i += 2) {
      if (p[i] < x0) x0 = p[i]; if (p[i] > x1) x1 = p[i];
      if (p[i+1] < y0) y0 = p[i+1]; if (p[i+1] > y1) y1 = p[i+1];
    }
  }
  if (!(x1 >= x0)) return;
  const aw = Math.max(1, W - 2 * FIND_PAD), ah = Math.max(1, H - FIND_BAR - 2 * FIND_PAD);
  const k = Math.min(FIND_MAX_K, 8 / DPR, aw / Math.max(1, x1 - x0), ah / Math.max(1, y1 - y0));
  const cx = (x0 + x1) / 2, cy = (y0 + y1) / 2;
  const to = { k, x: cx - W / 2 / k, y: cy - (H - FIND_BAR) / 2 / k };
  flight = { from: { ...view }, to, t0: performance.now() };
  fling = null;
}

// Advance the flight one frame. Zoom is interpolated in log scale, so each
// frame zooms by the same factor, and the center moves in a straight line.
function stepFlight(now) {
  if (!flight) return;
  const { from, to, t0 } = flight;
  const u = Math.min(1, (now - t0) / FLY_MS);
  const e = easeInOut(u);
  const k = from.k * (to.k / from.k) ** e;
  const fcx = from.x + W / 2 / from.k, fcy = from.y + H / 2 / from.k;
  const tcx = to.x + W / 2 / to.k, tcy = to.y + H / 2 / to.k;
  view.k = k;
  view.x = fcx + (tcx - fcx) * e - W / 2 / k;
  view.y = fcy + (tcy - fcy) * e - H / 2 / k;
  if (u >= 1) flight = null;
}
function easeInOut(u) { return u < 0.5 ? 4 * u * u * u : 1 - (-2 * u + 2) ** 3 / 2; }

// ---- follow a vehicle ----
// Double-clicking or double-tapping a vehicle glides the view's center onto it
// over FOLLOW_MS, then holds it there every frame. The glide aims at where the
// vehicle is on each frame, so it lands on a moving target. Zooming keeps the
// follow. A pan ends it, and so does anything that clears or changes pathTrip:
// a tap elsewhere, a find, a day change or the trip's system being filtered out.
const FOLLOW_MS = 600;
let follow = null;   // {trip, fx, fy, t0}: the trip, and the center the glide left from
function startFollow(i) {
  follow = { trip: i, fx: view.x + W / 2 / view.k, fy: view.y + H / 2 / view.k,
             t0: performance.now() };
  flight = null;
  fling = null;
}
function followHolding(now) { return !!follow && now - follow.t0 >= FOLLOW_MS; }
// The ring around a followed vehicle stays FOLLOW_RING_MS from the double-click,
// then fades out over FOLLOW_RING_FADE_MS. The view's center marks the vehicle
// from then on. A ring on a vehicle that is only selected does not fade.
const FOLLOW_RING_MS = 3000, FOLLOW_RING_FADE_MS = 1000;
function pathRingAlpha(now) {
  if (!follow) return 1;
  const t = now - follow.t0 - FOLLOW_RING_MS;
  return t <= 0 ? 1 : Math.max(0, 1 - t / FOLLOW_RING_FADE_MS);
}
function stepFollow(now) {
  if (!follow) return;
  const tr = trips[follow.trip];
  if (follow.trip !== pathTrip || !tr) { follow = null; return; }
  // clamped to the trip window like the drawn sprite, which lingers at the
  // terminal while it fades out
  const p = vehiclePos(tr, Math.min(tr.t1, Math.max(tr.t0, simT)));
  if (!p) return;
  const e = easeInOut(Math.min(1, Math.max(0, (now - follow.t0) / FOLLOW_MS)));
  const cx = follow.fx + (p[0] - follow.fx) * e, cy = follow.fy + (p[1] - follow.fy) * e;
  view.x = cx - W / 2 / view.k;
  view.y = cy - H / 2 / view.k;
}

// Any hand on the map takes the view back.
for (const ev of ["mousedown", "wheel", "touchstart", "gesturestart"])
  cv.addEventListener(ev, () => { flight = null; fling = null; }, { passive: true });

// ---- diagnostics ----
// The next frame is scheduled whatever happens, so a throwing frame is a dropped
// frame rather than the end of the animation, and the reason is reported here.
// This page's memory is almost entirely decoded images, so a failed allocation
// is the likely cause; tiles dominate (see the cache above).
//
// A freeze need not come through here at all: the loop can be fine while the
// content process underneath has run out of image surfaces. So the snapshot
// leads with fps and live megabytes: a log arriving while fps reads 0 means the
// loop stopped, one arriving at 60 over a frozen picture means it didn't.
// resourceStats() is exposed as transitDebug() for reading from the console.
const DEBUG = qp.has("debug");
const SLOW_FRAME_MS = 500;   // a frame this long is thrashing, not drawing
let frameErrors = 0, slowFrames = 0, lastSlowLog = -1e9;
let frames = 0, lastFrameAt = performance.now();
// A stalled compositor and a backgrounded tab both read as `fps: 0`, since rAF
// stops while timers keep firing, so the rAF gap and the document's visibility
// are tracked always rather than under a ?trace flag someone must set first.
let lastRafAt = 0, rafGapMax = 0;
let visibleSince = performance.now(), hiddenInWindow = document.hidden;
// `document.hidden` cannot settle it: on macOS a window behind another window
// reports hidden, so going to the browser to read a snapshot is itself one of
// the things that produces the reading. A flag the observer trips by observing
// decides nothing.
//
// A clock that only advances while the document is visible can. rAF is called
// when the page is visible and not otherwise, so visible time since the last
// frame is exactly "how long the page has been asked to draw and hasn't". A tab
// hidden for an hour contributes none of it. Everything below hangs off this.
let visClock = 0;                                   // ms spent visible, banked
let visSince = document.hidden ? 0 : performance.now();   // 0 while hidden
let frameAtVis = 0;                                 // visibleMs() at the last frame
let stalls = 0, firstStallAt = 0;                   // what the watchdog below found

function visibleMs() {
  return visClock + (visSince ? performance.now() - visSince : 0);
}

// The browser's own frame clock, and the one number that says whose fault a
// stall is. `document.timeline.currentTime` is set once per "update the
// rendering" pass, so reading it from a *timer* asks the browser directly
// whether it is still producing frames. Nothing this file does can move it.
//
// Against `stalledVisibleMs` it splits the freeze in two:
//   climbing, while the page has no frames: the browser is rendering and this
//     page's rAF registration is gone. Re-arming recovers it.
//   frozen: the browser stopped updating the rendering for a visible document.
//     Nothing drawn here can reach the screen. Not fixable from in here.
function renderTick() {
  const t = document.timeline && document.timeline.currentTime;
  return typeof t === "number" ? Math.round(t) : -1;
}

addEventListener("visibilitychange", () => {
  const now = performance.now();
  if (document.hidden) {
    if (visSince) { visClock += now - visSince; visSince = 0; }
  } else if (!visSince) {
    visSince = now;
    // Coming back is not a stall, however long the tab was away: the loop was
    // stopped on purpose and the next callback is due within a frame.
    frameAtVis = visibleMs();
  }
  visibleSince = now;
  // A tab hidden and shown again *between* two snapshots reads as a stall in
  // both fps and rafGapMax while being visible at both ends, so the flag has to
  // survive the round trip rather than being sampled at the end of it.
  if (document.hidden) hiddenInWindow = true;
}, true);
// Baselines for the per-second rates below, refreshed by every snapshot: the
// rates a snapshot reports are since the *previous* snapshot, whoever took it.
let statsAt = 0, statsFrames = 0, statsComposes = 0, statsEvictions = 0, statsDecodes = 0;
let peakDecodeRate = 0, peakEvictRate = 0;
// Reset with the rate baselines below, so these describe the window a snapshot
// covers rather than the whole session.
let frameCostSum = 0, frameCostN = 0, frameCostMax = 0;
// And what the frame spent it on. Frame cost is not flat (3-4 ms zoomed out,
// 10-16 ms past k≈3) and a single average can't say which part grows. The three
// candidates fail differently: the compose is one huge draw and only runs when
// the view moves, the blit is the whole canvas every frame, and the sprites are
// thousands of small draws whose on-screen size grows as sqrt(k). Timed
// separately, a rising cost names its own cause.
let costComposeSum = 0, costBlitSum = 0, costSpriteSum = 0, costComposeMax = 0;
let frameComposeMs = 0, frameBlitMs = 0, spriteDraws = 0;

function resourceStats() {
  let spriteCanvases = 0, spritePx = 0;
  for (const s of spriteBmp) if (s && s.px > 0) { spriteCanvases++; spritePx += s.cv.width * s.cv.height; }
  const mb = px => +(px * 4 / 1048576).toFixed(1);
  const now = performance.now();
  const secs = statsAt ? (now - statsAt) / 1000 : 0;
  const rate = n => secs > 0 ? Math.round(n / secs) : 0;
  const s = {
    // Read fps first. This log and the render loop run off separate clocks, so a
    // log still arriving while fps sits at 0 means frames stopped, and one at 60
    // over a still picture means something below the page is failing to put them
    // on screen.
    fps: rate(frames - statsFrames), sinceFrameMs: Math.round(now - lastFrameAt),
    // Then settle it on this alone: ms spent *visible* since the last frame.
    // Anything beyond a frame or two is the loop failing to be called while the
    // page was asking to draw. Seconds of it is the freeze; `sinceFrameMs` far
    // larger is a backgrounded tab and no fault. Zero until the first frame,
    // since the page spends its load visible and not drawing.
    stalledVisibleMs: frames ? Math.round(visibleMs() - frameAtVis) : 0,
    framesTotal: frames, stalls, firstStallAt,
    // Context for that number, not a substitute. rafGapMax catches a stall the
    // page recovered from, which the live figure no longer shows; slowFrames is
    // the other failure, a loop that ran but ran slowly. visibilityAgeMs dates
    // the last change, or the page load if there hasn't been one.
    hidden: document.hidden, hiddenSinceLast: hiddenInWindow,
    visibilityAgeMs: Math.round(now - visibleSince),
    visibleMs: Math.round(visibleMs()),
    rafGapMax: Math.round(rafGapMax),
    // How many callbacks arrived for a frame already drawn, and how many
    // requests are outstanding. Before the count replaced it, a single dupe was
    // enough to end the animation (see frame()), so a record with dupes on it
    // is a record from a session that used to be one bad frame from a stall.
    rafDupes, rafLive,
    // Whether the *browser* is still producing frames, independent of whether
    // this page is getting any; see renderTick(). Read it second, right after
    // stalledVisibleMs, and it names the culprit outright.
    renderTick: renderTick(),
    // The window against the canvas cut for it. These agree unless a resize
    // event went undelivered, and one that did is worth as much as renderTick:
    // resize steps and animation-frame callbacks are dispatched by the same
    // "update the rendering" pass, so a canvas still cut for a window that has
    // since changed size is the same finding by another route.
    winW: innerWidth, winH: innerHeight, cvW: cv.width, cvH: cv.height,
    // tilesDrawn/tileDemand are per frame: if demand ever approaches the budget
    // the cache is thrashing, and evictions will be climbing by thousands/sec.
    tilesCached: tileCache.size, tilesDrawn, tileDemand: Math.round(tileDemand),
    tileBudget: tileBudget(), tileQueued: tileQueue.length, tileInflight,
    // Every decode is a megabyte allocated, so decodes are the churn that used
    // to run away invisibly. Before tiles owned their surfaces, each one also
    // stayed allocated. Over a still view both rates should fall to zero; if
    // decodesPerSec tracks evictsPerSec instead, the cache is re-fetching tiles
    // it just dropped and the budget is under the working set.
    tileDecodes, decodesPerSec: rate(tileDecodes - statsDecodes),
    tileEvictions, evictsPerSec: rate(tileEvictions - statsEvictions),
    // The rates above are since the last snapshot, so at a freeze they read 0,
    // nothing happening being the point. These are the worst the session
    // ever saw, and are what the churn actually looked like on the way in: the
    // 13:21 freeze was ~48 decodes and ~50 evictions a second, sustained for 26
    // seconds of zooming, while every instantaneous reading looked healthy.
    peakDecodeRate, peakEvictRate,
    // Time inside drawFrame, averaged over this snapshot's window, and the worst
    // one in it. Against fps this says whether the page is the bottleneck.
    frameCostAvg: frameCostN ? +(frameCostSum / frameCostN).toFixed(1) : 0,
    frameCostMax: +frameCostMax.toFixed(1),
    // and where it went: one compose (only when the view moved), one
    // full-canvas blit, and the fleet. costSprites climbing with `zoom` while
    // the other two sit still is the sqrt(k) sprite growth; costCompose is the
    // tile cascade and shows up as a spike in the max rather
    // than in the average, since most frames skip it.
    costCompose: frameCostN ? +(costComposeSum / frameCostN).toFixed(1) : 0,
    costComposeMax: +costComposeMax.toFixed(1),
    costBlit: frameCostN ? +(costBlitSum / frameCostN).toFixed(1) : 0,
    costSprites: frameCostN ? +(costSpriteSum / frameCostN).toFixed(1) : 0,
    spriteDraws,
    // Frames drawn while tile loading was held off because the view was moving.
    tileHoldFrames,
    tileDiscards, tileErrors,
    // bgComposes should sit still while the view is still; climbing at frame
    // rate means the blit cache is missing and every frame recomposites.
    bgComposes, composesPerSec: rate(bgComposes - statsComposes),
    bgMB: mb(bg.width * bg.height),
    tileMB: mb(tilePx), peakTileMB,
    mapMB: 0,  // retained for reports from clients that used a full-map bitmap
    spriteCanvases, spriteMB: mb(spritePx),
    canvasMB: mb(cv.width * cv.height),
    zoom: +view.k.toFixed(3), dpr: DPR, frameErrors, slowFrames,
    // The two ways a rendering pass dies that are not this page's doing: the
    // browser taking the drawing surfaces away, and the process being suspended
    // rather than wedged (see the canvas listeners and CLOCK_SKEW0).
    ctxLost, ctxRestored, ctxLostAt,
    driftMs: Math.round(Date.now() - performance.now() - CLOCK_SKEW0),
    // Which copy of this file the tab is running, so a freeze record names the
    // code that produced it. docModified dates the served file rather than the
    // session; `build` names it exactly once the deploy has stamped one in.
    build: BUILD, docModified: document.lastModified, staleBuild,
  };
  // A true figure, because every decoded surface counted here is held by this
  // page and released when the page releases it.
  s.imageMB = +(s.tileMB + s.bgMB + s.mapMB + s.spriteMB + s.canvasMB).toFixed(1);
  if (s.decodesPerSec > peakDecodeRate) peakDecodeRate = s.decodesPerSec;
  if (s.evictsPerSec > peakEvictRate) peakEvictRate = s.evictsPerSec;
  s.peakDecodeRate = peakDecodeRate; s.peakEvictRate = peakEvictRate;
  statsAt = now; statsFrames = frames; statsComposes = bgComposes;
  statsEvictions = tileEvictions; statsDecodes = tileDecodes;
  frameCostSum = 0; frameCostN = 0; frameCostMax = 0;
  costComposeSum = 0; costBlitSum = 0; costSpriteSum = 0; costComposeMax = 0;
  rafGapMax = 0; hiddenInWindow = document.hidden;
  return s;
}

// A freeze doesn't arrive out of nowhere: frame times climb first, as the
// process starts fighting for image memory. Saying so early gives the cause
// while the tab is still usable, rather than only in the wreckage.
function noteSlowFrame(ms, at) {
  slowFrames++;
  if (slowFrames > 6 || at - lastSlowLog < 3000) return;
  lastSlowLog = at;
  console.warn(`[transit] frame took ${ms | 0} ms. If this keeps climbing the tab is `
             + "thrashing on decoded image memory; check tileMB and decodesPerSec. "
             + "Snapshot:", resourceStats());
}
window.transitDebug = resourceStats;

function noteFrameError(err) {
  frameErrors++;
  if (frameErrors > 3) return;          // a bad frame usually repeats; don't spam
  console.error("[transit] frame aborted; the simulation would have stopped here:", err);
  console.warn("[transit] probable cause: graphics memory exhausted by decoded image "
             + "surfaces. Tiles dominate, so read tileMB and peakTileMB first. "
             + "Snapshot:", resourceStats());
  if (frameErrors === 3) console.warn("[transit] further frame errors suppressed");
}

if (DEBUG) {
  console.log("[transit] debug on. transitDebug() gives live resource stats. "
            + `Tile budget tracks demand, ${TILE_FLOOR}-${TILE_CEIL} tiles at 1 MB each; `
            + "if tileDemand ever reaches tileBudget the cache is thrashing and evictions "
            + "and decodes will run away together.");
  setInterval(() => console.log("[transit]", resourceStats()), 5000);
}

// Without ?debug nothing is logged at all, and running out of image memory
// doesn't announce itself; the frame loop stays clean right up to the freeze.
// So one cheap watchdog runs always and says the only thing worth saying
// beforehand: how much decoded image memory is live, and what is holding it.
// Under ?debug the 5-second log above owns the rate baselines instead.
const MEM_WARN_MB = 480;
let memWarnings = 0;
setInterval(() => {
  if (DEBUG || TRACE || memWarnings >= 3) return;
  const s = resourceStats();
  if (s.imageMB < MEM_WARN_MB) return;
  memWarnings++;
  console.warn(`[transit] ${s.imageMB} MB of decoded images live. Snapshot:`, s);
}, 10000);

// ---- am I the current build? ----
// A tab open across a deploy keeps running the script it loaded, so a freeze
// reported after a fix ships may well be a freeze in the older code. Hence the
// page asks: version.json carries the published build, the query string gets
// past the CDN's ten-minute cache, and no-store keeps it out of the browser's.
//
// A reload carries the view and controls in this tab's history entry. System
// names and line labels survive changes to the schedule's array indices.
const VERSION_POLL_MS = 300000;   // 5 min; a deploy is not an urgent event
let refreshing = false;
const updEl = document.getElementById("upd");
updEl.addEventListener("click", () => refreshForUpdate(staleBuild || BUILD));

function restoreRefreshState() {
  if (!resume) return;
  setLive(false);
  if ([...speedSel.options].some(o => o.value === resume.speed)) speedSel.value = resume.speed;
  setLive(resume.live === true);
  if (!live) {
    if (Number.isFinite(resume.time)) simT = Math.max(0, Math.min(86399, resume.time));
    setPlaying(resume.playing !== false);
  }
  if (Number.isInteger(resume.day) && resume.day >= 0 && resume.day < 7) simDay = resume.day;
  scrub.value = simT | 0;
  if (resume.find) {
    buildFindIndex();
    const hit = findIndex.find(e => e.n === resume.find.name
      && data.systems[e.sy] === resume.find.system && sysOn[e.sy]);
    if (hit) {
      findShapes = [...hit.shapes];
      findSy = hit.sy;
      findName = hit.n;
      findLabel = `${hit.n} · ${data.systems[hit.sy]}`;
    }
  }
  const state = { ...history.state };
  delete state.transitRefresh;
  history.replaceState(state, "");
}

function refreshForUpdate(target) {
  if (!data || refreshing) return;
  try {
    history.replaceState({ ...history.state, transitRefresh: {
      version: 1, build: BUILD, target, at: Date.now(),
      center: [view.x + W / (2 * view.k), view.y + H / (2 * view.k)],
      zoom: view.k,
      systems: Object.fromEntries(data.systems.map((name, i) => [name, sysOn[i]])),
      live, time: simT, day: simDay, playing, speed: live ? speedWas : speedSel.value,
      find: findShapes ? { name: findName, system: data.systems[findSy] } : null,
    } }, "");
    refreshing = true;
    location.reload();
  } catch (e) {
    refreshing = false;
    updEl.hidden = false;
    console.warn("[transit] could not preserve the view for an update:", e);
  }
}

async function checkVersion() {
  if (!DEPLOYED || !data || refreshing || document.hidden) return;
  try {
    const res = await fetch(`version.json?ts=${Date.now()}`, { cache: "no-store" });
    if (!res.ok) return;
    const v = await res.json();
    if (!v.build || v.build === BUILD || refreshing) return;
    staleBuild = v.build;
    // A stale client response must not cause repeated reloads of the same build.
    if (resume?.build === BUILD && resume.target === v.build
        && Date.now() - resume.at < VERSION_POLL_MS) {
      updEl.hidden = false;
      return;
    }
    refreshForUpdate(v.build);
  } catch (e) { /* offline, or the deploy is mid-flight; ask again next time */ }
}
setInterval(checkVersion, VERSION_POLL_MS);
// and whenever the tab is picked up again, which is when a long-open one is
// most likely to have missed something
addEventListener("visibilitychange", () => { if (!document.hidden) checkVersion(); });
checkVersion();

// ---- stall watchdog (always on) ----
// A snapshot read off the console afterwards describes the reading, not the
// fault, and nobody sets a ?trace flag in advance for a bug that shows up once a
// session. So the page watches itself, always, and records the moment.
//
// The condition is the visible clock above: visible and no frame for
// STALL_VISIBLE_MS. There is no legitimate way to sit that long: a slow frame
// is still a frame, a hidden tab doesn't advance the clock, and a frame that
// threw still scheduled its successor.
//
// The record goes to localStorage because the only known cure is closing the
// tab, which takes the console with it. Written once, at detection, so nothing
// touches storage on the hot path. This cannot catch a main thread wedged
// outright, since the timer would be wedged too; that is the ?trace worker's case.
const STALL_VISIBLE_MS = 4000;   // visible, and not drawn, for this long
const STALL_TICK_MS = 1000;      // so the record lands within a second of that
const STALL_KEY = "transit.freeze";
const STALL_PREV_KEY = "transit.freeze.prev";
const STALL_RUNUP = 30;          // cheap liveness samples kept before the stall
// Which run of the page wrote the record. "Keep the first stall of the session"
// needs to know what the session is, and localStorage outlives it. Testing
// "is there a record already" keeps the first freeze ever recorded forever and
// drops every later run's verdict, since neither is written unless this run owns
// the record.
const STALL_SESSION = `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
let stallRunup = [], inStall = false;   // stalls/firstStallAt live with the clock

// What the page was being asked to do on the way in: a ring of the input events
// themselves, which says what no counter reflects, such as a resize, a display change,
// the browser freezing or resuming the page.
//
// Runs of one kind are coalesced, since a pinch is hundreds of wheel events and
// would otherwise be the whole ring, so an entry reads "wheel x214, 41.2s-43.9s".
// Registered passively and in the capture phase, so nothing here changes what the
// page's own handlers see.
const EVENT_KEEP = 24;
const EVENT_JOIN = 1000;     // ms of quiet that ends a run of one kind
const EVENT_STALL_MS = 1000; // not drawn for this long: whatever arrives now is
                             // being aimed at a picture that has already stopped
const stallEvents = [], stallEventsDuring = [];
function noteEvent(kind) {
  // A frozen page gets poked, and the poking was drowning out the run-up: the
  // whole ring of the 21:46 record is twelve pointerdown/pointerup pairs in two
  // seconds, someone clicking at a picture that had stopped, and they had
  // pushed out every event from before the stall, which is the half worth
  // having. The observer tripping the thing it observes, again. So events that
  // arrive while the page is not drawing go to their own ring: the run-up
  // survives, and what was done to the frozen tab is still recorded.
  const ring = frames && visibleMs() - frameAtVis > EVENT_STALL_MS
             ? stallEventsDuring : stallEvents;
  const t = Math.round(performance.now());
  const last = ring[ring.length - 1];
  if (last && last.e === kind && t - last.t1 <= EVENT_JOIN) { last.n++; last.t1 = t; return; }
  ring.push({ e: kind, n: 1, t0: t, t1: t });
  if (ring.length > EVENT_KEEP) ring.shift();
}
for (const ev of ["pointerdown", "pointerup", "wheel", "keydown", "resize",
                  "visibilitychange", "pagehide", "pageshow", "freeze", "resume"]) {
  addEventListener(ev, () => noteEvent(ev), { passive: true, capture: true });
}

// The wall clock against the monotonic one. They diverge when the process is
// suspended rather than wedged, as with a laptop lid, a sleeping machine or a
// tab the browser froze, which reproduces the freeze signature exactly and is the
// first thing to rule out. The ?trace worker has reported this all along and
// the freeze record never has.
const CLOCK_SKEW0 = Date.now() - performance.now();

// One sample per tick, and deliberately not resourceStats(): that resets the
// rate baselines the ?debug log and the memory watchdog read from, so polling it
// would quietly zero everyone else's rates. These are counters already being
// kept, copied.
function stallSample() {
  return { t: Math.round(performance.now()), vis: Math.round(visibleMs()),
           frames, hidden: document.hidden, stalled: Math.round(visibleMs() - frameAtVis),
           // the browser's frame clock beside this page's frame count: the pair
           // is what dates the moment rendering stopped, and says whose it was
           tick: renderTick(), winH: innerHeight, cvH: cv.height,
           tiles: tileCache.size, decodes: tileDecodes, evictions: tileEvictions,
           composes: bgComposes, errors: frameErrors, slow: slowFrames,
           // Tile queue and frame costs before the stall.
           queued: tileQueue.length, hold: tileHoldFrames,
           cost: +(frameCostN ? frameCostSum / frameCostN : 0).toFixed(1),
           // and the same millisecond split three ways, so the run-up says
           // which phase was growing rather than only that the frame was
           k: +view.k.toFixed(3), sprites: spriteDraws,
           cCompose: +(frameCostN ? costComposeSum / frameCostN : 0).toFixed(1),
           cBlit: +(frameCostN ? costBlitSum / frameCostN : 0).toFixed(1),
           cSprites: +(frameCostN ? costSpriteSum / frameCostN : 0).toFixed(1),
           // suspension, and the browser taking the surfaces away: the two
           // explanations for a dead rendering pass that are not this page's
           drift: Math.round(Date.now() - performance.now() - CLOCK_SKEW0),
           lost: ctxLost, dup: rafDupes, live: rafLive };
}

// Whether the stored record is this session's, so the verdict and the recovery
// below attach to the stall they describe rather than to an older one kept for
// its run-up.
let ownsRecord = false, verdictPending = false;
let stallTick = 0, stallFrames = 0, stallAtVis = 0;
const PAGE_TITLE = document.title;

// Amend the stored record in place. The stall is the one time storage is worth
// touching more than once: nothing is drawing, so there is no hot path to stay
// off, and what happens *after* detection is half the evidence.
function amendRecord(fields) {
  if (!ownsRecord) return;
  try {
    const rec = JSON.parse(localStorage.getItem(STALL_KEY) || "null");
    if (rec) localStorage.setItem(STALL_KEY, JSON.stringify(Object.assign(rec, fields)));
  } catch (e) { /* storage full or disabled; the console record still stands */ }
}

setInterval(() => {
  // A resize event that was never delivered leaves the canvas cut for a window
  // that no longer exists, and it stays that way until the next resize, with
  // the drawing buffer the wrong size for the CSS box, which stretches
  // everything drawn into it. That is not hypothetical: the freeze this
  // watchdog caught reported a 2560x1331 canvas in a 2560x1081 window, because
  // resize steps ride the same "update the rendering" pass as rAF and stopped
  // with it. Reconciling here costs two property reads a second and heals it
  // whenever frames come back, whatever ate the event.
  if (innerWidth !== W || innerHeight !== H) resize();

  if (!frames) return;                 // nothing has drawn yet; still loading
  const sample = stallSample();
  stallRunup.push(sample);
  if (stallRunup.length > STALL_RUNUP) stallRunup.shift();

  if (sample.stalled < STALL_VISIBLE_MS) {
    if (inStall) {                     // it came back
      document.title = PAGE_TITLE;
      console.warn(`[transit] frames resumed after ${Math.round(sample.vis - stallAtVis)} ms `
                 + "of visible stall.");
      amendRecord({ recovered: {
        afterVisibleMs: Math.round(sample.vis - stallAtVis),
        framesSince: frames - stallFrames, tickSince: sample.tick - stallTick,
      } });
    }
    inStall = false;
    return;
  }

  if (inStall) {
    // Keep asking for a frame, once a second, for as long as it is stalled. One
    // request at detection only covers a registration dropped at that instant;
    // if the browser stopped delivering and later starts again, whether the loop
    // comes back depends on there being a live request when it does. frame()
    // drops a duplicate callback, so the standing request and this one cannot
    // both take.
    armFrame();
    // One tick after detection, still stalled: the browser's frame clock has
    // had a full second to move, and whether it did is the whole diagnosis.
    // Recorded once; after that there is nothing further to learn by watching.
    if (verdictPending) {
      verdictPending = false;
      const browserRendering = sample.tick > stallTick;
      console.error(browserRendering
        ? "[transit] the browser is still producing frames and this page is not being "
        + "called. The rAF registration was lost. Re-armed; if this line is followed "
        + "by a resume, that was it."
        : "[transit] the browser has produced no frames for a second while this document "
        + "is visible and asking to draw. The stall is below the page: nothing drawn from "
        + "here can reach the screen. Reopen the tab; a reload keeps the same process.");
      amendRecord({ verdict: {
        browserRendering, tickAtStall: stallTick, tickAfter: sample.tick,
        framesAfter: frames - stallFrames, winH: innerHeight, cvH: cv.height,
      // the poking mostly arrives after the record is written, so it rides
      // along with the verdict a tick later rather than being lost
      }, eventsDuring: stallEventsDuring.slice() });
    }
    return;                            // already recorded this one
  }

  inStall = true;
  stalls++;
  if (!firstStallAt) firstStallAt = Math.round(Date.now());
  // The verdict below is written a tick *after* detection, and a stall that
  // recovers inside that second never gets one: the 2026-07-29 record has seven
  // stalls and no verdict at all, because every one of them came back the tick
  // after it was caught. The same comparison is already available at detection,
  // since the run-up's previous sample carries the browser's frame clock from a
  // second ago, so it is taken here too and this one cannot be outrun.
  const prevSample = stallRunup[stallRunup.length - 2];
  const atStall = prevSample ? {
    browserRendering: sample.tick > prevSample.tick,
    tickPrev: prevSample.tick, tick: sample.tick,
    framesPrev: prevSample.frames, frames: sample.frames,
    rafDupes, rafLive,
  } : null;
  // resourceStats() is called here and only here, so the run-up above stays
  // cheap and the snapshot below is the expensive one, taken once.
  const snap = resourceStats();
  stallTick = sample.tick; stallFrames = frames; stallAtVis = sample.vis;
  verdictPending = true;
  console.error(`[transit] the page has been visible and not drawing for `
              + `${sample.stalled} ms. This is the freeze, recorded. `
              + "transitFreeze() reads it back, and survives closing the tab.", snap);
  // The tab strip is painted by the browser, not by this document, so the title
  // still reaches the user when nothing drawn here can. It is the only channel
  // left when the rendering pass itself has stopped, since an overlay would
  // sit in the same dead pass as the canvas.
  document.title = "⚠ frozen: " + PAGE_TITLE;
  // And ask for a frame again. If the loop merely lost its registration this
  // recovers it within a frame and costs one call; if the browser has stopped
  // rendering, it is ignored along with the registration already outstanding.
  // frame() drops a duplicate callback, so recovering cannot leave two loops.
  armFrame();
  try {
    const prior = JSON.parse(localStorage.getItem(STALL_KEY) || "null");
    // Keep the first stall of *this* session: it is the one with the healthy-to-
    // stalled transition in front of it. Later ones in the same session only
    // bump the count. A record from an earlier run is superseded rather than
    // preserved, since a fresh freeze carrying its own run-up and verdict is
    // worth more than an old one, but it steps back one slot first, so
    // nothing that has not been read yet disappears without warning.
    if (prior && prior.session === STALL_SESSION) {
      prior.stalls = stalls;
      prior.lastAt = Date.now();
      localStorage.setItem(STALL_KEY, JSON.stringify(prior));
    } else {
      if (prior) localStorage.setItem(STALL_PREV_KEY, JSON.stringify(prior));
      localStorage.setItem(STALL_KEY, JSON.stringify({
        at: Date.now(), session: STALL_SESSION, stalls, ua: navigator.userAgent,
        screen: [innerWidth, innerHeight, DPR], snapshot: snap, runup: stallRunup,
        events: stallEvents.slice(), eventsDuring: stallEventsDuring.slice(),
        atStall,
      }));
      ownsRecord = true;
    }
  } catch (e) { /* storage full or disabled; the console record still stands */ }
}, STALL_TICK_MS);

// The record from the session that froze, after reopening the tab.
// transitFreeze(1) reaches the run before it, kept so that superseding a record
// nobody has read yet is recoverable rather than final.
window.transitFreeze = (back = 0) => {
  try { return JSON.parse(localStorage.getItem(back ? STALL_PREV_KEY : STALL_KEY) || "null"); }
  catch (e) { return null; }
};

// And say at load that there is one. Reading the record takes knowing to ask for
// it, and the whole reason it is in storage is that the tab it describes is
// gone, so the session after a freeze is exactly when nobody is thinking about
// the console. Announcing it also dates the code: a record from a run older than
// the fix being tested says so, instead of being read as a result of it.
{
  const rec = window.transitFreeze();
  if (rec) console.warn(
    `[transit] a freeze was recorded ${new Date(rec.at).toLocaleString()}`
    + `${rec.session === STALL_SESSION ? "" : " (an earlier run)"}: `
    + `${rec.stalls} stall${rec.stalls === 1 ? "" : "s"}, `
    + `${rec.verdict ? "verdict: " + (rec.verdict.browserRendering
        ? "the page lost its rAF registration"
        : "the browser stopped rendering")
      : "no verdict recorded"}. `
    + "transitFreeze() reads it back; the next freeze supersedes it, and "
    + "transitFreeze(1) reaches the one before.");
}

// ---- black box (?trace) ----
// Everything above reports from inside the page, which is the one place that
// stops reporting when the page is what fails. So under ?trace the page keeps a
// second record on a second thread and ships it out of the process as it goes.
// A Worker has its own event loop, so it keeps running while the main thread is
// wedged and still holds the last snapshot handed to it.
//
// It tells apart the three failures that look identical from inside:
//   - main thread blocked        samples stop, the worker keeps posting
//   - compositor stopped         samples continue, rafGapMax climbs
//   - content process gone       the posts stop too, and the last record is
//                                  the epitaph
//
// scripts/freeze_log.py receives the posts and writes them to
// scratch/freeze-trace.jsonl; scripts/freeze_report.py reads them back. If
// nothing is listening the records still accumulate in localStorage, so
// transitTrace() after reopening the tab gets the tail of them either way.
const TRACE = qp.has("trace");
const TRACE_KEY = "transit.trace";
const TRACE_MS = 500;         // how often the main thread proves it is alive
const TRACE_KEEP = 240;       // records held for the localStorage fallback
// One id per page load. A reload beacons its own last gasp into the same file
// as the run that follows it, so without this the reader interleaves two
// sessions whose clocks both start at zero and reads the seam as a fault.
const TRACE_SID = Math.random().toString(36).slice(2, 10);
let traceSeq = 0, traceRing = [], traceWorker = null;
let frameMs = [], rafGaps = [];   // lastRafAt lives with the diagnostics above
let longTasks = 0, longTaskMs = 0, evWheel = 0, evPointer = 0, canvasesMade = 0;
let lastWall = Date.now(), lastMono = performance.now(), lastTick = performance.now();

// Called from frame(). Two numbers, no allocation beyond the push: the cost of
// the frame itself, and the gap since the previous one, which is the only way
// to see rAF being throttled or dropped, as opposed to running slowly. Both are
// measured in frame() now, since the snapshot reports the gap too; this only
// keeps the distribution the trace records over each interval.
function traceFrame(cost, gap) {
  if (!TRACE) return;
  if (gap) rafGaps.push(gap);
  frameMs.push(cost);
}

function pct(a, p) {
  if (!a.length) return 0;
  const b = Float64Array.from(a).sort();
  return Math.round(b[Math.min(b.length - 1, Math.floor(b.length * p))]);
}

const TRACE_WORKER_SRC = `
// Runs on its own thread. Holds the newest sample, notices when they stop, and
// posts everything it has to the recorder, including and especially while the
// main thread is not answering.
let last = null, lastAt = 0, stalledSince = 0, queue = [], busy = false, tick = 0;
let hidden = false, throttledAt = 0;
const STALL_MS = 1600;        // silence longer than three sample periods
const THROTTLE_EVERY = 15000; // a backgrounded tab is quiet on purpose; say so rarely
function push(r) {
  if (!r) return;               // a throttle report suppressed by its rate limit
  r.sid = SID;
  queue.push(r);
  if (queue.length > 600) queue.splice(0, queue.length - 600);
}
async function flush() {
  if (busy || !queue.length) return;
  busy = true;
  const batch = queue.splice(0, queue.length);
  try {
    await fetch(ENDPOINT, { method: "POST", headers: { "content-type": "application/json" },
                            body: batch.map(r => JSON.stringify(r)).join("\\n") });
  } catch (e) { /* nobody listening; drop rather than grow without bound */ }
  busy = false;
}
onmessage = e => {
  const m = e.data;
  if (typeof m.hidden === "boolean") hidden = m.hidden;
  if (m.t === "vis") return;      // a visibility change, not a sample
  lastAt = performance.now();
  if (stalledSince) {
    push({ t: "resume", at: Date.now(), stalledMs: Math.round(lastAt - stalledSince),
           hidden });
    stalledSince = 0;
  }
  last = m;
  push(m);
  if (m.t === "final") flush();
};
setInterval(() => {
  // The worker's own lateness matters too: if this interval slips, the trouble
  // is the whole process, not one blocked script.
  const now = performance.now();
  const late = tick ? Math.round(now - tick - 1000) : 0;
  tick = now;
  const gap = lastAt ? now - lastAt : 0;
  if (lastAt && gap > STALL_MS) {
    if (!stalledSince) stalledSince = lastAt;
    // A hidden tab is quiet because the browser clamped its timers, not because
    // anything is wrong: Chrome holds a background tab to one wake a second and,
    // after a few minutes, to one a minute. Measured on this page, a backgrounded
    // tab produced 83 "stalls" up to 12.8 s long with the worker never once
    // late, every one of them an artifact. Calling that a blocked main thread would
    // bury a real freeze under noise, so it is reported as what it is.
    push(hidden
      ? (now - throttledAt < THROTTLE_EVERY ? null : (throttledAt = now,
          { t: "throttled", at: Date.now(), silentMs: Math.round(gap), hidden: true }))
      : { t: "stall", at: Date.now(), silentMs: Math.round(gap),
          workerLateMs: late, hidden: false, last });
  } else if (late > 250) {
    push({ t: "workerLate", at: Date.now(), lateMs: late });
  }
  flush();
}, 1000);
`;

function traceRecord(rec) {
  rec.sid = TRACE_SID;
  traceRing.push(rec);
  if (traceRing.length > TRACE_KEEP) traceRing.splice(0, traceRing.length - TRACE_KEEP);
  if (traceWorker) traceWorker.postMessage(rec);
}

function traceSample(kind) {
  const wall = Date.now(), mono = performance.now();
  const s = resourceStats();
  const rec = {
    t: kind, n: ++traceSeq, at: wall, up: Math.round(mono),
    // How late this very sample ran is the cheapest read on main-thread
    // contention there is: it is scheduled every TRACE_MS and nothing else
    // has to cooperate for it to be true.
    tickLateMs: Math.round(mono - lastTick - TRACE_MS),
    // Wall clock minus monotonic clock. They advance together unless the
    // process was suspended or descheduled, so a jump here is the OS or the
    // browser taking the tab away rather than anything the page did.
    driftMs: Math.round((wall - lastWall) - (mono - lastMono)),
    frames: frameMs.length, frameP50: pct(frameMs, 0.5), frameP95: pct(frameMs, 0.95),
    frameMax: Math.round(frameMs.reduce((a, b) => b > a ? b : a, 0)),
    rafGapMax: Math.round(rafGaps.reduce((a, b) => b > a ? b : a, 0)),
    longTasks, longTaskMs: Math.round(longTaskMs),
    wheel: evWheel, pointer: evPointer,
    hidden: document.hidden, playing, speed: +speedSel.value,
    // Canvases are counted as they are *made*, not as they are found. A sprite
    // canvas is never appended to the document, so the DOM knows nothing about
    // it: the DOM count read 1 on a page holding 324 of them. Creation is the
    // number that matters anyway: this page has frozen once before because the
    // sprite cache built a fresh canvas per zoom step and their buffers outran
    // collection, and that shows up here as canvasesMade climbing without end.
    canvasesMade,
    ...s,
  };
  if (performance.memory) {                 // Chrome: JS heap only, but free
    rec.heapMB = +(performance.memory.usedJSHeapSize / 1048576).toFixed(1);
    rec.heapCapMB = +(performance.memory.jsHeapSizeLimit / 1048576).toFixed(1);
  }
  lastTick = mono; lastWall = wall; lastMono = mono;
  frameMs = []; rafGaps = []; longTasks = 0; longTaskMs = 0; evWheel = 0; evPointer = 0;
  traceRecord(rec);
  return rec;
}

if (TRACE) {
  try {
    // The endpoint is baked in absolute, because a worker made from a blob: URL
    // cannot resolve a relative one: its self.location is the blob URL, and
    // resolving "/_trace" against that throws inside URL() and inside fetch().
    // The throw is caught by the worker's own try/catch, so the failure is
    // completely silent: the recorder records nothing, which is the one
    // way this could fail that would waste a whole reproduction.
    traceWorker = new Worker(URL.createObjectURL(new Blob(
      [`const ENDPOINT = ${JSON.stringify(location.origin + "/_trace")};\n`,
       `const SID = ${JSON.stringify(TRACE_SID)};\n`,
       TRACE_WORKER_SRC], { type: "text/javascript" })));
  } catch (e) {
    console.warn("[transit] trace worker unavailable, falling back to localStorage:", e);
  }
  // Counted with capture-phase listeners of their own, so the real handlers
  // stay exactly as they are and a gesture can still be correlated with a
  // freeze that happened during one.
  addEventListener("wheel", () => evWheel++, { passive: true, capture: true });
  addEventListener("pointermove", () => evPointer++, { passive: true, capture: true });
  const makeEl = document.createElement.bind(document);
  document.createElement = (tag, ...rest) => {
    if (String(tag).toLowerCase() === "canvas") canvasesMade++;
    return makeEl(tag, ...rest);
  };
  try {
    new PerformanceObserver(list => {       // Chrome; Firefox reports no longtask
      for (const e of list.getEntries()) { longTasks++; longTaskMs += e.duration; }
    }).observe({ entryTypes: ["longtask"] });
  } catch (e) { /* not supported: tickLateMs covers the same ground more coarsely */ }

  traceRecord({
    t: "open", at: Date.now(), url: location.href, ua: navigator.userAgent,
    dpr: DPR, w: W, h: H, isolated: self.crossOriginIsolated === true,
    cores: navigator.hardwareConcurrency, deviceMemoryGB: navigator.deviceMemory || null,
  });
  setInterval(() => traceSample("sample"), TRACE_MS);
  // Tell the worker the moment visibility changes rather than letting it learn
  // from the next sample: going hidden is exactly when the samples stop, so the
  // news has to travel ahead of the silence it explains.
  addEventListener("visibilitychange", () =>
    traceRecord({ t: "vis", at: Date.now(), hidden: document.hidden }), true);
  // The tail of the record survives the tab even with no server listening.
  setInterval(() => {
    try { localStorage.setItem(TRACE_KEY, JSON.stringify(traceRing.slice(-TRACE_KEEP))); }
    catch (e) { /* quota or private mode; the POSTs are the real channel */ }
  }, 2000);
  // What the tab holds by type. Chrome only, and only when cross-origin-
  // isolated, which is what freeze_log.py's headers are for. Slow, so rarely.
  //
  // Read it next to imageMB, not instead of it: canvas backing stores and
  // decoded image surfaces are outside its scope (27.8 MB reported for a page
  // holding 102 MB of images). The gap is the useful part: this number staying
  // put while the tab dies says the memory is somewhere it cannot see.
  if (performance.measureUserAgentSpecificMemory) {
    setInterval(async () => {
      try {
        const m = await performance.measureUserAgentSpecificMemory();
        traceRecord({ t: "uaMemory", at: Date.now(),
                      totalMB: +(m.bytes / 1048576).toFixed(1),
                      breakdown: m.breakdown.filter(b => b.bytes > 0).map(b => ({
                        mb: +(b.bytes / 1048576).toFixed(1),
                        types: b.types, scopes: b.attribution.map(a => a.scope),
                      })) });
      } catch (e) { /* rejected while the document is hidden, and other refusals */ }
    }, 20000);
  }
  for (const ev of ["pagehide", "visibilitychange", "freeze"]) {
    addEventListener(ev, () => {
      const rec = traceSample("final");
      rec.reason = ev;
      // sendBeacon survives the document going away in a way fetch does not.
      try { navigator.sendBeacon("/_trace", JSON.stringify(rec)); } catch (e) {}
    });
  }
  console.log("[transit] tracing to /_trace and localStorage. transitTrace() "
            + "reads the tail back after a reload, even if the tab was closed.");
}

// The tail of the record, straight from the console, after reopening the tab.
window.transitTrace = () => {
  try { return JSON.parse(localStorage.getItem(TRACE_KEY) || "[]"); }
  catch (e) { return []; }
};

// The next frame is scheduled first, before any of the work, so nothing in the
// body of this function can end the loop, including the reporting that sits
// outside the try, which allocates and so fails exactly when memory is short.
//
// Callbacks registered for the same frame share a timestamp, so a second one for
// a frame already drawn is dropped rather than drawn twice; that is what makes
// the watchdog's re-arm safe. But dropping the *registration* along with the draw
// ends the animation whenever only one request was outstanding. So the loop is
// held by a count of outstanding requests rather than by the timestamp: every
// path out of frame() leaves exactly one live, and a surplus collapses back to
// one on the frame after it arrives.
let lastRafNow = -1, rafLive = 0, rafDupes = 0;
function armFrame() {
  rafLive++;
  requestAnimationFrame(frame);
}
function frame(now) {
  rafLive--;
  if (now === lastRafNow) {            // this frame has already been drawn
    rafDupes++;
    if (rafLive === 0) armFrame();     // ...but the loop does not end here
    return;
  }
  lastRafNow = now;
  armFrame();
  const t0 = performance.now();
  frames++;
  // Liveness, so a snapshot can report real fps, and the gap since the previous
  // callback, which is the one number that separates a loop running slowly from
  // a loop not being called at all.
  const gap = lastRafAt ? t0 - lastRafAt : 0;
  if (gap > rafGapMax) rafGapMax = gap;
  lastRafAt = lastFrameAt = t0;
  frameAtVis = visibleMs();   // the watchdog measures the stall from here
  try {
    drawFrame(now);
  } catch (err) {
    noteFrameError(err);
  }
  const cost = performance.now() - t0;
  // What a frame actually costs this page, as opposed to how often it is called.
  // fps has read ~43 on this display through every freeze, and that is two very
  // different things: a page spending 23 ms a frame is saturating the main
  // thread and the canvas is too big for it, while a page spending 3 ms and
  // still getting 43 callbacks is being given fewer frames than it could use,
  // and its own drawing is not what to look at. slowFrames cannot tell them
  // apart: it only fires past 500 ms, and has read 0 in all seven reports.
  frameCostSum += cost; frameCostN++;
  if (cost > frameCostMax) frameCostMax = cost;
  // The same millisecond, split three ways. Charged after the fact so a frame
  // that threw is still counted whole by the line above: drawFrame sets the two
  // measured phases and the sprites are the remainder, floored at zero in case
  // an exception left last frame's values behind.
  costComposeSum += frameComposeMs; costBlitSum += frameBlitMs;
  costSpriteSum += Math.max(0, cost - frameComposeMs - frameBlitMs);
  if (frameComposeMs > costComposeMax) costComposeMax = frameComposeMs;
  frameComposeMs = frameBlitMs = 0;
  traceFrame(cost, gap);
  if (cost > SLOW_FRAME_MS) noteSlowFrame(cost, t0);
}

// The gap since the previous frame, in seconds, but never more than a beat: the
// first frame after a backgrounded tab carries the whole absence, which at 400x
// advances the simulation by hours and lands the clock outside [0, 86400),
// emptying the map for that frame. Clamping is right rather than wrapping
// properly, since nothing was drawn for the missed time and there is no sense in
// which it should be played.
const MAX_STEP_SEC = 0.25;   // 4 fps; below this, real frame pacing is preserved

function highlightShapes(ids) {
  ctx.globalAlpha = PATH_ALPHA;
  ctx.lineJoin = ctx.lineCap = "round";
  const stroke = shape => {
    ctx.lineWidth = 8 / view.k; ctx.strokeStyle = "rgba(0,0,0,.7)"; strokeShape(shape);
    ctx.lineWidth = 4.5 / view.k; ctx.strokeStyle = PATH_INK; strokeShape(shape);
  };
  for (const s of ids) stroke(shapes[s]);
  if (insetRect && ids.some(s => insetRuns[s])) {
    ctx.save();
    ctx.beginPath();
    ctx.rect(insetRect[0], insetRect[1], insetRect[2] - insetRect[0], insetRect[3] - insetRect[1]);
    ctx.clip();
    for (const s of ids) for (const run of insetRuns[s] || []) if (run) stroke(run);
    ctx.restore();
  }
  ctx.globalAlpha = 1;
}

function drawFrame(now) {
  const dt = Math.min(MAX_STEP_SEC, Math.max(0, (now - lastFrame) / 1000));
  lastFrame = now;
  // Reading the clock rather than integrating dt keeps the clamp above from
  // leaving live behind: a backgrounded tab comes back in step.
  if (live) {
    const t = liveClock();
    // Past midnight in Los Angeles: the next day's timetable. The cached
    // weekday is expired too, so laDay() agrees from this frame on.
    if (t < simT - 3600) { laOffsetAt = -Infinity; simDay = (simDay + 1) % 7; }
    simT = t;
    scrub.value = simT | 0;
  } else if (playing) {
    simT += dt * +speedSel.value;
    if (simT >= 86400) { simT -= 86400; simDay = (simDay + 1) % 7; }
    scrub.value = simT | 0;
  }
  showDay(simDay);
  stepFlight(now);
  stepFling(now);
  stepFollow(now);
  clampView();
  // Whether tiles may be fetched this frame; see getTile. Decided once, here,
  // so every lookup in the frame agrees, and so the moment the view lands can be
  // seen: nothing has changed at that instant, so composeBackground would skip,
  // and the frame that would have asked for the tiles never runs. One forced
  // recompose is what turns "stopped moving" into "fetch what is on screen".
  // A follow that has finished its glide pans every frame at a fixed zoom, so
  // it counts as still while the zoom holds. Without this, detail tiles never
  // load for as long as a vehicle is followed.
  const vkey = followHolding(now) ? `follow|${view.k}` : `${view.x}|${view.y}|${view.k}`;
  if (vkey !== viewSeen) { viewSeen = vkey; viewMovedAt = performance.now(); }
  const still = performance.now() - viewMovedAt >= TILE_SETTLE_MS;
  if (still && !tilesMayLoad) bgDirty = true;
  tilesMayLoad = still;
  if (!still) tileHoldFrames++;
  const tCompose = performance.now();
  composeBackground();
  const tBlit = performance.now();
  ctx.setTransform(1, 0, 0, 1, 0, 0);
  ctx.drawImage(bg, 0, 0);
  ctx.setTransform(DPR * view.k, 0, 0, DPR * view.k, -view.x * DPR * view.k, -view.y * DPR * view.k);
  // The two phases that are one draw each. Everything after this is sprites,
  // and frame() charges it what the frame cost less these two.
  frameComposeMs = tBlit - tCompose;
  frameBlitMs = performance.now() - tBlit;

  // clock centered above the Metro logo (map px: logo x 240-460, y 3640-3900)
  ctx.fillStyle = "#1a1a1a";
  ctx.font = "700 110px -apple-system, 'Helvetica Neue', Arial";
  ctx.textAlign = "center"; ctx.textBaseline = "alphabetic";
  const clock = clock12(simT);
  ctx.fillText(clock, 350, 3590);

  // path inspector: stroke the whole line the selected vehicle runs (and its
  // downtown mirror), so its variant reads against the artwork. A found line
  // is drawn the same way, every shape it runs.
  if (pathTrip >= 0) {
    const tr = trips[pathTrip], pat = tr && data.patterns[tr.p];
    if (pat && sysOn[data.routes[tr.r].sy]) highlightShapes([pat.s]);
    else pathTrip = -1;   // the trip's system was filtered out
  } else if (findShapes) {
    if (sysOn[findSy]) highlightShapes(findShapes);
    else findShapes = null;   // its system was filtered out
  }

  // vehicles
  let active = 0, drawn = 0;
  const t = simT;
  const s = spriteScale();
  const insetDraws = [];
  const ringA = pathRingAlpha(now);
  if (view.k !== spriteK) { spriteK = view.k; spriteKAt = now; }
  spriteGridBudget = now - spriteKAt >= SPRITE_SETTLE_MS ? SPRITE_GRIDS_PER_FRAME : 0;
  const step = dt / FADE_SEC;   // opacity change this frame (real time, not sim time)
  // What the window can actually show, in map px. Culling against the drawn map
  // instead leaves nearly every sprite off-canvas at any real zoom (at k=4 a
  // 2560 px window holds 0.8% of the sheet), and Firefox charges for those
  // rejected draws where Chrome does not, which is why headless measurement
  // missed it. The margin is one generous sprite, so a vehicle straddling the
  // edge still draws.
  const vm = 24 * s;
  const vx0 = view.x - vm, vx1 = view.x + W / view.k + vm;
  const vy0 = view.y - vm, vy1 = view.y + H / view.k + vm;
  // The call-out panel is drawn in map px like everything else, so the mirrored
  // run costs nothing to skip when the panel is off-screen too.
  const insetVisible = !!insetRect && insetRect[0] <= vx1 && insetRect[2] >= vx0
                                   && insetRect[1] <= vy1 && insetRect[3] >= vy0;
  for (const i of frameTripIndices(t)) {
    const tr = trips[i];
    const pat = data.patterns[tr.p];
    // a vehicle is "present" while its trip is running and its system is shown;
    // ease opacity toward that so it fades in on appear and out on disappear
    const present = pat && t >= tr.t0 && t <= tr.t1 && sysOn[data.routes[tr.r].sy];
    let a = vAlpha[i] + (present ? step : -step);
    a = a < 0 ? 0 : a > 1 ? 1 : a;
    vAlpha[i] = a;
    if (a <= 0.01 || !pat) {
      // a trip leaving the candidates stops being stepped, so settle it at 0
      if (!present) vAlpha[i] = 0;
      fadingTrips.delete(i);
      continue;
    }
    fadingTrips.add(i);
    // position from the trip clock, clamped to the trip window so a vehicle
    // fading out past its last stop lingers at the terminal, not at (0,0)
    const tc = t < tr.t0 ? tr.t0 : t > tr.t1 ? tr.t1 : t;
    const times = tr.times, d = pat.d;
    let lo = 0, hi = times.length - 1;
    while (hi - lo > 1) { const m = (lo + hi) >> 1; (times[m] <= tc ? lo = m : hi = m); }
    const dist = distAt(times, d, lo, hi, tc, data.routes[tr.r].rail);
    const [x, y] = posAlong(shapes[pat.s], dist);
    if (x < -15 || x > map.width + 15 || y < 708 || y > map.height + 15) continue;  // off the drawn map (708 = under the title banner)
    // Counted wherever it is: the figure beside the clock is how many vehicles
    // are running on the network, not how many the window happens to frame.
    // Drawn only where it can be seen.
    if (present) active++;
    // The call-out covers this part of the main map, so a vehicle passing
    // under it is hidden there. One straddling the frame is clipped to the
    // part outside it. The panel shows its own mirrors, drawn below.
    const sp = sprites[tr.r];
    const r = (sp.half + 6) * s;   // sprite plus the path ring
    const under = !!insetRect && x + r > insetRect[0] && x - r < insetRect[2]
                              && y + r > insetRect[1] && y - r < insetRect[3];
    const hidden = under && x - r >= insetRect[0] && x + r <= insetRect[2]
                         && y - r >= insetRect[1] && y + r <= insetRect[3];
    if (!hidden && x >= vx0 && x <= vx1 && y >= vy0 && y <= vy1) {
      if (under) {
        ctx.save();
        ctx.beginPath();
        ctx.rect(x - r, y - r, 2 * r, 2 * r);
        ctx.rect(insetRect[0], insetRect[1], insetRect[2] - insetRect[0], insetRect[3] - insetRect[1]);
        ctx.clip("evenodd");
      }
      if (a < 1) ctx.globalAlpha = a;
      drawVehicle(tr.r, x, y, s);
      drawn++;
      if (i === pathTrip && ringA > 0) {   // ring the vehicle whose path is shown
        ctx.globalAlpha = a * ringA;
        ctx.beginPath(); ctx.arc(x, y, (sp.half + 4) * s, 0, 7);
        ctx.lineWidth = 2 * s; ctx.strokeStyle = "#111"; ctx.stroke();
      }
      ctx.globalAlpha = 1;
      if (under) ctx.restore();
    }
    // mirror into the DTLA inset panel; see insetPosAt, which the picker goes
    // through too so a tap in the panel tests the position drawn there
    if (insetVisible) {
      const ip = insetPosAt(pat, lo, hi, dist, tc, times);
      if (ip) insetDraws.push(tr.r, ip[0], ip[1], a, i);
    }
  }
  if (insetDraws.length && insetRect) {
    ctx.save();
    ctx.beginPath();
    ctx.rect(insetRect[0], insetRect[1], insetRect[2] - insetRect[0], insetRect[3] - insetRect[1]);
    ctx.clip();
    for (let k = 0; k < insetDraws.length; k += 5) {
      const ri = insetDraws[k], x = insetDraws[k+1], y = insetDraws[k+2], a = insetDraws[k+3];
      if (a < 1) ctx.globalAlpha = a;
      drawVehicle(ri, x, y, s);
      drawn++;
      if (insetDraws[k+4] === pathTrip && ringA > 0) {   // ring the mirror too, so the
        ctx.globalAlpha = a * ringA;                     // tap that made the selection
        ctx.beginPath();                                 // is marked
        ctx.arc(x, y, (sprites[ri].half + 4) * s, 0, 7);
        ctx.lineWidth = 2 * s; ctx.strokeStyle = "#111"; ctx.stroke();
      }
      ctx.globalAlpha = 1;
    }
    ctx.restore();
  }
  // How many draws the sprite phase above actually made: on-screen ones only
  // since the viewport cull, so this reads as a few dozen at deep zoom against
  // `active` in the thousands. The pair is the cull working, and the number to
  // read `costSprites` against.
  spriteDraws = drawn;
  statsTime.textContent = (live ? "live · " : "") + clock;
  statsCount.textContent = ` · ${active} vehicles`;
  countEl.textContent = `${active} vehicles`;
  if (pathTrip >= 0 && trips[pathTrip]) {
    const rt = data.routes[trips[pathTrip].r];
    showLine(follow ? "Following" : "Path", `${rt.n} · ${data.systems[rt.sy]}`);
  } else {
    showLine("Found", findShapes ? findLabel : "");
  }
  statsExtra.textContent = DEBUG ? ` · tiles:${tilesDrawn}/${tileCache.size}` : "";
}
