/* Rivanna GPU availability: front-end only.
   Reads rivanna.json, published every 10 minutes by the scrontab collector.

   The collector precomputes availability per GPU type over the default
   partitions, so with untouched settings this file sums nothing: it renders
   `snap.types` straight through. Change a partition or GPU-type toggle and
   `rollup()` below reproduces the same shape from the node rows. */

import { gpuInfo, perfScore } from './catalog.js';

// ── config ───────────────────────────────────────────────────────────────
const LS = 'rivanna-monitor:v2';
const SNAPSHOT_URL = './rivanna.json';

const DEFAULTS = {
  partitionsOn: null,      // null = adopt the snapshot's default_partitions
  gpuHidden: [],           // GPU type keys you never want counted
  cpuPerGpu: null,         // null = adopt the snapshot's headroom rule
  memPerGpu: null,         // GB
  showUnhealthy: false,
  idleOnly: false,
  refreshSec: 60,
  theme: 'dark',
  sort: { key: 'free', dir: 'desc' },
};

let cfg = load();
let snap = null;
let filterText = '';
let timer = null;

function load() {
  try {
    return { ...DEFAULTS, ...JSON.parse(localStorage.getItem(LS) || '{}') };
  } catch {
    return { ...DEFAULTS };
  }
}
function save() {
  try { localStorage.setItem(LS, JSON.stringify(cfg)); } catch { /* private mode */ }
}

// ── tiny helpers ─────────────────────────────────────────────────────────
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const clamp = (n, lo, hi) => Math.max(lo, Math.min(hi, n));
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) =>
  ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

const now = () => Math.floor(Date.now() / 1000);

function fmtDur(sec) {
  if (sec == null || !isFinite(sec)) return '—';
  const s = Math.abs(Math.round(sec));
  if (s < 60) return `${s}s`;
  const d = Math.floor(s / 86400);
  const h = Math.floor((s % 86400) / 3600);
  const m = Math.floor((s % 3600) / 60);
  if (d) return `${d}d ${h}h`;
  if (h) return `${h}h ${String(m).padStart(2, '0')}m`;
  return `${m}m`;
}
function fmtRel(ts) {
  if (!ts) return '—';
  const dt = ts - now();
  return dt >= 0 ? `in ${fmtDur(dt)}` : `${fmtDur(dt)} ago`;
}
function fmtGB(mb) {
  if (!mb) return '0';
  const gb = mb / 1024;
  return gb >= 100 ? Math.round(gb).toString() : gb.toFixed(gb < 10 ? 1 : 0);
}
function fmtNum(n, digits = 0) {
  return Number(n).toLocaleString('en-US', { maximumFractionDigits: digits });
}
function bar(frac, kind) {
  const pct = clamp(Math.round(frac * 100), 0, 100);
  return `<div class="bar bar--${kind}"><i style="width:${pct}%"></i></div>`;
}

// ── data ─────────────────────────────────────────────────────────────────
async function fetchJSON(url) {
  const res = await fetch(url, { cache: 'no-store' });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

async function refresh({ silent = false } = {}) {
  if (!silent) setPulse('loading', 'fetching…');
  try {
    snap = await fetchJSON(SNAPSHOT_URL);
  } catch (err) {
    // The snapshot is replaced in place every 10 minutes, and the web host has
    // been observed serving a torn read of it mid-swap: the body arrives cut off
    // at the *previous* file's length and JSON.parse throws. The collector
    // already writes via chmod-then-rename, so this is the server's attribute
    // cache, not a half-written file, and it clears on the next poll.
    //
    // Losing one poll is no reason to blank a page that is already showing good
    // numbers, so an established snapshot survives a failed refresh.
    if (snap) {
      setPulse('stale', 'refresh failed, showing last good data');
      return;
    }
    try {
      snap = await fetchJSON('./snapshot.demo.json');
      snap.demo = true;
    } catch {
      setPulse('error', 'no data');
      $('#heroCaption').textContent =
        `Could not load ${SNAPSHOT_URL} (${err.message}). The collector may not have published yet.`;
      return;
    }
  }

  // First run adopts whatever the collector says the default scope is, so the
  // page never hardcodes a partition name.
  if (!Array.isArray(cfg.partitionsOn)) {
    cfg.partitionsOn = [...(snap.default_partitions || [])];
    save();
  }

  // Same idea for headroom: the boxes start at whatever rule the collector used,
  // so the page never hardcodes "1 CPU and 8 GB" either.
  if (cfg.cpuPerGpu == null || cfg.memPerGpu == null) syncHeadroom();

  renderPartitionList();
  renderGpuFilterList();
  render();
}

// ── derivation ───────────────────────────────────────────────────────────
const sameSet = (a, b) => {
  const A = new Set(a || []), B = new Set(b || []);
  return A.size === B.size && [...A].every((x) => B.has(x));
};

/** The headroom rule in force: what a node must be able to hand over alongside a
 *  GPU before that GPU counts as free. Unset settings mean "whatever the
 *  collector used", so the page follows the collector rather than hardcoding it. */
function headroom() {
  const h = snap?.headroom || {};
  const dflt = { cpu: h.cpu_per_gpu ?? 1, memGb: h.mem_gb_per_gpu ?? 8 };
  return {
    cpu: cfg.cpuPerGpu == null ? dflt.cpu : Math.max(0, Number(cfg.cpuPerGpu) || 0),
    memGb: cfg.memPerGpu == null ? dflt.memGb : Math.max(0, Number(cfg.memPerGpu) || 0),
    dflt,
  };
}
const headroomIsDefault = () => {
  const h = headroom();
  return h.cpu === h.dflt.cpu && h.memGb === h.dflt.memGb;
};

/** Re-derive one node's per-GPU availability under a headroom the collector did
 *  not use. Mirrors the `grantable` / `blocked` block in slurmsnap.py; it only
 *  runs when the dial has been moved, and it needs nothing the snapshot does not
 *  already publish, since per-node CPU and RAM are in there for the node table. */
function regrant(node, g, h) {
  const healthy = node.healthy !== false;
  const held = !!node.reserved;
  const byCpu = h.cpu ? Math.floor(node.cpu_free / h.cpu) : Infinity;
  const byMem = h.memGb ? Math.floor(node.mem_free_mb / (h.memGb * 1024)) : Infinity;
  const grantable = (healthy && !held) ? Math.max(0, Math.min(g.free, byCpu, byMem)) : 0;
  let blocked = null;
  if (!healthy) blocked = 'offline';
  else if (held) blocked = 'reserved';
  else if (g.free > 0 && grantable < g.free) blocked = byCpu <= byMem ? 'cpu' : 'mem';
  return { grantable, blocked };
}

/** True when the settings still describe exactly what the collector computed,
 *  which is the common case, and means this file does no arithmetic at all. */
const scopeIsDefault = () =>
  !(cfg.gpuHidden || []).length && sameSet(cfg.partitionsOn, snap.default_partitions)
  && headroomIsDefault();

/** Every GPU type key in the snapshot -> total cards. Ignores the filters on
 *  purpose: a type you hid must stay listed in settings or you could never
 *  bring it back. */
function snapshotGpuTypes() {
  const seen = new Map();
  for (const node of snap?.nodes || []) {
    for (const g of node.gpus || []) {
      const key = g.variant || g.type;
      seen.set(key, (seen.get(key) || 0) + g.total);
    }
  }
  return seen;
}

/** Reproduce the collector's per-type rollup for a narrowed scope.
 *
 *  This mirrors `rollup()` in slurmsnap.py and is the one place the two sides
 *  duplicate logic. It exists so the partition and GPU-type toggles keep
 *  working without a round-trip; with default settings it never runs. */
function rollup(rows, on) {
  const groups = new Map();
  for (const r of rows) {
    let g = groups.get(r.type);
    if (!g) {
      g = {
        type: r.type, gres: r.gres, variant: r.variant, mig: r.mig, su: r.su,
        total: 0, used: 0, free: 0, grantable: 0, nodes: 0,
        partitions: [], next: null,
        queued_gpus: 0, queued_jobs: 0, queued_start: null, untyped_gpus: 0,
      };
      groups.set(r.type, g);
    }
    g.total += r.total;
    g.used += r.used;
    g.free += (r.healthy && !r.reserved) ? r.free : 0;
    g.grantable += r.grantable;
    g.nodes += 1;
    if (r.su != null) g.su = r.su;
    for (const p of r.partitions) if (!g.partitions.includes(p)) g.partitions.push(p);
    if (r.healthy && !r.reserved && r.free_at && (!g.next || r.free_at < g.next[0])) {
      g.next = [r.free_at, r.free_at_n];
    }
  }

  const overlaps = (g, parts) => parts.some((p) => g.partitions.includes(p));
  for (const d of snap.demand || []) {
    const parts = (d.partitions || []).filter((p) => on.has(p));
    if (!parts.length) continue;
    for (const g of groups.values()) {
      if (g.gres !== d.type || !overlaps(g, parts)) continue;
      g.queued_gpus += d.gpus;
      g.queued_jobs += d.jobs;
      if (d.est_start && (!g.queued_start || d.est_start < g.queued_start)) g.queued_start = d.est_start;
    }
  }
  for (const row of (snap.untyped?.rows) || []) {
    const parts = (row.partitions || []).filter((p) => on.has(p));
    if (!parts.length) continue;
    for (const g of groups.values()) if (overlaps(g, parts)) g.untyped_gpus += row.gpus;
  }

  return [...groups.values()].sort((a, b) =>
    (a.mig === b.mig ? 0 : (a.mig ? 1 : -1)) || b.grantable - a.grantable || b.total - a.total);
}

const TYPE_COLORS = ['#c9f24a', '#7fb0ff', '#f5a742', '#5ed3b0', '#c39bff', '#ff8f6e', '#d9cfa3', '#8b98a6'];
let typeColor = new Map();

function derive() {
  const on = new Set(cfg.partitionsOn);
  const hiddenTypes = new Set(cfg.gpuHidden || []);
  const h = headroom();
  const asPublished = headroomIsDefault();
  const rows = [];
  let hiddenByFilter = 0;

  for (const node of snap.nodes || []) {
    const parts = (node.partitions || []).filter((p) => on.has(p));
    if (!parts.length) continue;
    for (const g0 of node.gpus || []) {
      const g = asPublished ? g0 : { ...g0, ...regrant(node, g0, h) };
      const key = g.variant || g.type;
      if (hiddenTypes.has(key)) { hiddenByFilter += g.grantable; continue; }
      rows.push({
        node: node.name, partitions: parts, state: node.state, flags: node.flags || [],
        healthy: node.healthy !== false, reserved: !!node.reserved,
        type: key, gres: g.type, variant: g.variant || null, mig: !!g.mig, su: g.su,
        info: gpuInfo(key),
        total: g.total, used: g.used, free: g.free,
        grantable: g.grantable, blocked: g.blocked,
        cpu_free: node.cpu_free, cpu_total: node.cpu_total,
        mem_free_mb: node.mem_free_mb, mem_total_mb: node.mem_total_mb,
        // Preserve the next running-job release even on a partially idle node.
        // The table separately uses r.free to show and sort "now".
        free_at: node.free_at, free_at_n: node.free_at_n || 0,
      });
    }
  }

  // The whole point of precomputing: with untouched settings, take the answer.
  const raw = scopeIsDefault() ? (snap.types || []) : rollup(rows, on);

  // Join the catalog in here rather than in the collector: GPU specs are
  // static reference data that has no business travelling in every snapshot.
  const all = raw.map((g) => {
    const info = gpuInfo(g.type);
    return { ...g, info, perf: perfScore(info), su: g.su != null ? g.su : info.su,
      nodeRows: rows.filter((r) => r.type === g.type) };
  }).sort((a, b) => {
    if (a.info.mig !== b.info.mig) return a.info.mig ? 1 : -1;   // MIG always last
    return (b.perf ?? -1) - (a.perf ?? -1);
  });

  typeColor = new Map();
  all.forEach((g, i) => {
    const color = TYPE_COLORS[i % TYPE_COLORS.length];
    typeColor.set(g.type, color);
    if (!typeColor.has(g.gres)) typeColor.set(g.gres, color);
  });

  // Summed from the rows rather than taken from `snap.untyped`, which is the
  // cluster-wide total: printing that under a scoped queue list made the
  // untyped figure sit still while every number beside it moved with the
  // partition toggles. Each row is one distinct partition set, so a row that
  // overlaps the scope counts once and nothing is double counted.
  const untyped = { jobs: 0, gpus: 0, held_jobs: 0, held_gpus: 0 };
  for (const row of (snap.untyped?.rows) || []) {
    if (!(row.partitions || []).some((p) => on.has(p))) continue;
    untyped.jobs += row.jobs;
    untyped.gpus += row.gpus;
    untyped.held_jobs += row.held_jobs || 0;
    untyped.held_gpus += row.held_gpus || 0;
  }

  return {
    groups: all,
    free: all.filter((g) => g.grantable > 0),
    rows,
    hiddenByFilter,
    untyped,
    totalGrantable: all.reduce((n, g) => n + (g.info.mig ? 0 : g.grantable), 0),
    totalGrantableMig: all.reduce((n, g) => n + (g.info.mig ? g.grantable : 0), 0),
  };
}

// ── render ───────────────────────────────────────────────────────────────
function render() {
  if (!snap) return;
  const d = derive();

  $('#clusterName').textContent = snap.cluster || 'cluster';
  renderFreshness();
  renderHero(d);
  renderCards(d);
  renderQueue(d);
  renderTable(d);
  renderHeadroomNote();

  const c = snap.counts || {};
  const h = headroom();
  $('#footMeta').textContent =
    `${d.rows.length} gpu node-groups · ${fmtNum(c.running_jobs || 0)} running · ` +
    `${fmtNum(c.pending_gpu_jobs || 0)} gpu jobs queued` +
    (c.pending_gpu_jobs_held ? ` (+${fmtNum(c.pending_gpu_jobs_held)} held)` : '') +
    ` · free = ${h.cpu} cpu + ` +
    `${h.memGb} GB spare per GPU` + (headroomIsDefault() ? '' : ' (yours)') +
    (snap.demo ? ' · DEMO DATA' : '');
  $('#footSource').textContent = snap.demo ? 'bundled demo snapshot'
    : `${snap.cluster || 'cluster'} · aggregate only, hostnames hashed`;
}

function setPulse(state, text) {
  $('#pulse').dataset.state = state;
  if (text) $('#freshness').textContent = text;
}

function renderFreshness() {
  const age = now() - (snap.generated_at || 0);
  const interval = Number(snap.interval_s) || 600;
  const left = (snap.generated_at || 0) + interval - now();
  // Late by more than one whole interval means the scrontab job is not running.
  const stale = left < -interval;
  const next = left > 0 ? `next in ${fmtDur(left)}` : `next due ${fmtDur(-left)} ago`;
  setPulse(snap.demo ? 'stale' : (stale ? 'stale' : 'live'),
    snap.demo ? 'demo data' : `updated ${fmtDur(age)} ago · ${next}`);
}

/* ── which GPU to actually ask for ────────────────────────────────────────
 * Not perf-per-SU. That metric crowns whatever card has the biggest FLOPS
 * number: a B200 wins it on paper and is then unrentable in practice, because
 * there are eight of them, they are always busy, and 76 SU/GPU-hr burns an
 * allocation in days. What decides a real pick is, in order: can I get one,
 * what does an hour cost, and is it fast enough to bother.
 *
 * So speed is a ceiling, not a race. Past FAST_ENOUGH the extra FLOPS earn
 * nothing; below it they are punished. Availability is a strong tiebreak rather
 * than the whole story, and a MIG slice is discounted because it cannot be
 * merged into a whole card.
 */
const FAST_ENOUGH = 175;    // perf index (V100=100) that already counts as fast: an A100 40GB
const SPEED_EXP = 1.25;     // how hard being slower than that is punished
const AVAIL_EXP = 0.2;      // free-count matters, but sub-linearly
const SU_FLOOR = 5;         // a 0-SU card still costs you a queue slot
const MIG_DISCOUNT = 0.28;  // ~the slice fraction: enough to rank a slice below a
                            // whole A100 but above the cards that cost 50+ SU/hr
const SOON_S = 600;         // "I can have it now" in practice: a 10-minute wait

/** GPUs of this type you could realistically be running on within SOON_S: free
 *  this second, or freeing soon enough that queueing is not really waiting. */
function obtainable(g) {
  if (g.grantable > 0) return g.grantable;
  const wait = g.next ? g.next[0] - now() : null;
  if (wait != null && wait >= 0 && wait <= SOON_S) return g.next[1];
  return 0;
}

function rentScore(g) {
  const n = obtainable(g);
  if (!n) return 0;
  const perf = g.perf ?? FAST_ENOUGH / 2;              // unknown card: assume mid-range
  const speed = Math.pow(clamp(perf / FAST_ENOUGH, 0, 1), SPEED_EXP);
  const cost = Math.max(g.su ?? 25, SU_FLOOR);
  return (speed * Math.pow(n, AVAIL_EXP) / cost) * (g.info.mig ? MIG_DISCOUNT : 1);
}

const suLabel = (g) => (g.su == null ? 'unpriced'
  : g.su === 0 ? '0 SU/GPU-hr' : `${fmtNum(g.su, 2)} SU/GPU-hr`);
const tfLabel = (g) => (g.perf ? `perf ${fmtNum(g.perf)} (V100=100)` : 'unknown perf');

/** Four recommendations along genuinely different axes.
 *
 *  The first three are all things you can be running on inside ten minutes,
 *  that is the whole point of them. "most powerful" is the deliberate
 *  exception: it answers "what is the biggest chip here" for the rare job that
 *  needs one, and it is separate precisely because the answer is usually a card
 *  that is eye-wateringly expensive and almost never free. */
function picks(d) {
  const pool = d.groups.filter((g) => obtainable(g) > 0);
  const whole = pool.filter((g) => !g.info.mig);
  const priced = whole.filter((g) => g.su != null);
  const idle = whole.filter((g) => g.grantable > 0);
  // Match the README: inventory in scope, independent of the ten-minute window.
  const hardware = d.groups.filter((g) => !g.info.mig && g.perf != null);

  const orders = [
    { key: 'best', label: 'best pick', from: pool,
      rank: (a, b) => rentScore(b) - rentScore(a),
      why: (g) => `${availPhrase(g)} · ${suLabel(g)} · ${tfLabel(g)}` },
    // Whole cards only below. MIG bills at 0 SU so it wins "cheapest" every
    // single time and tells you nothing, and a slice is never the answer to
    // "what is the biggest chip here".
    { key: 'cheap', label: 'cheapest', from: priced,
      rank: (a, b) => (a.su ?? 1e9) - (b.su ?? 1e9) || rentScore(b) - rentScore(a),
      why: (g) => `${g.su ? `${fmtNum(g.su, 2)} SU per GPU-hr` : 'no SU charge'} · ${availPhrase(g)}` },
    // "fastest" as in fastest to actually be running, not fastest silicon.
    { key: 'soonest', label: 'fastest to get', from: idle,
      rank: (a, b) => b.grantable - a.grantable || rentScore(b) - rentScore(a),
      why: (g) => `${g.grantable} idle right now: least likely to be raced for` },
    { key: 'power', label: 'most powerful', from: hardware,
      rank: (a, b) => (b.perf ?? -1) - (a.perf ?? -1),
      why: (g) => `${tfLabel(g)} · ${g.info.mem_gb ?? '?'} GB · ${suLabel(g)}` },
  ];

  // An absolute label must retain its winner even if another label picked it.
  const out = [];
  for (const o of orders) {
    if (!o.from.length) continue;
    const [g] = [...o.from].sort(o.rank);
    const shared = out.find((p) => p.g === g);
    if (shared) shared.labels.push(o.label);
    else out.push({ ...o, g, labels: [o.label] });
  }
  return out;
}

/** "9 free now" vs "4 free in 6m": a pick has to say which it is. */
function availPhrase(g) {
  if (g.grantable > 0) return `${g.grantable} free now`;
  const wait = g.next ? g.next[0] - now() : null;
  if (wait == null) return 'none free';
  return wait < 0 ? 'release estimate passed' : `${g.next[1]} due in ${fmtDur(wait)}`;
}

function heroChip(cls, value, label) {
  return `<span class="chip ${cls}"><b>${value}</b>${esc(label)}</span>`;
}

function submitCmd(g) {
  const part = (g.partitions || [])[0] || 'gpu';
  return `-p ${part} --gres=gpu:${g.gres}:1` + (g.variant ? ` -C ${g.variant}` : '');
}

function renderHero(d) {
  const fig = $('#heroFigure');
  const cap = $('#heroCaption');
  const side = $('#heroSide');

  const recommendations = picks(d);

  if (d.totalGrantable > 0) {
    fig.className = 'hero__figure mono';
    fig.innerHTML = `${d.totalGrantable}<span class="unit">gpus free</span>`;
    const best = recommendations.find((p) => p.key === 'best');
    cap.innerHTML = best
      ? `Ask for <b>${esc(best.g.info.label)}</b>: ${esc(availPhrase(best.g))} at ` +
        `${esc(suLabel(best.g))}, ${esc(tfLabel(best.g))}. Ranked by what you can actually ` +
        `get within ten minutes: availability, then SU cost, then whether it is fast enough.`
      : 'Whole GPUs are free right now.';
  } else {
    const soonest = d.groups
      .filter((g) => !g.info.mig && g.next)
      .sort((a, b) => a.next[0] - b.next[0])[0];
    fig.className = 'hero__figure mono is-zero';
    if (soonest) {
      fig.innerHTML = `${esc(fmtDur(soonest.next[0] - now()))}<span class="unit">to next gpu</span>`;
      cap.innerHTML = `Nothing free under your filters. Next release: <b>${soonest.next[1]}× ` +
        `${esc(soonest.info.label)}</b>, ${esc(fmtRel(soonest.next[0]))}${
          soonest.queued_gpus ? `, but ${soonest.queued_gpus} GPU(s) are already queued for it.` : '.'}`;
    } else {
      fig.innerHTML = `0<span class="unit">gpus free</span>`;
      cap.textContent = 'Nothing free, and no running job has a known end time. Widen the partitions or filters in settings.';
    }
  }

  const chips = [];
  if (d.totalGrantableMig > 0) {
    chips.push(heroChip('chip--warm', d.totalGrantableMig, ' MIG slices (fractional)'));
  }
  if (d.hiddenByFilter) chips.push(heroChip('', d.hiddenByFilter, ' free but filtered out'));

  const pickRows = recommendations.map((p) => {
    const g = p.g;
    const why = p.labels.length > 1
      ? `${suLabel(g)} · ${tfLabel(g)} · ${g.info.mem_gb ?? '?'} GB`
      : p.why(g);
    const best = g.nodeRows.filter((n) => n.grantable > 0)
      .sort((a, b) => b.grantable - a.grantable || b.cpu_free - a.cpu_free)[0];
    return `<div class="pick ${p.key === 'best' ? 'pick--lead' : ''}">
      <div class="pick__rank micro">${p.labels.map(esc).join('<br>')}</div>
      <div class="pick__body">
        <div class="pick__name">${esc(g.info.label)}
          <span class="pick__free mono">${esc(availPhrase(g))}</span></div>
        <div class="pick__why mono">${esc(why)}${
          best ? ` · ${esc(best.node)} has ${best.cpu_free} cpu / ${fmtGB(best.mem_free_mb)} GB spare` : ''}</div>
        ${g.info.mig ? '<div class="pick__warn mono">a fixed slice: slices cannot be merged</div>' : ''}
        ${g.info.note ? `<div class="pick__warn mono">${esc(g.info.note)}</div>` : ''}
        <button class="cmd mono" data-copy="${esc(submitCmd(g))}" title="click to copy">${esc(submitCmd(g))}</button>
      </div>
    </div>`;
  }).join('');

  side.innerHTML = (pickRows || '') + (chips.length ? `<div class="pick__chips">${chips.join('')}</div>` : '');
}

function sparkline(type) {
  const history = snap.history || [];
  if (history.length < 4) return '';
  const pts = history.slice(-64).map((p) => (p.f && p.f[type]) || 0);
  const max = Math.max(1, ...pts);
  const w = 92, h = 20;
  const step = w / Math.max(1, pts.length - 1);
  const path = pts.map((v, i) => `${i ? 'L' : 'M'}${(i * step).toFixed(1)},${(h - (v / max) * (h - 2) - 1).toFixed(1)}`).join(' ');
  return `<svg class="spark" width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" aria-hidden="true">
    <path d="${path}" fill="none" stroke="currentColor" stroke-width="1.1" opacity=".55"/>
  </svg>`;
}

function pipStrip(grp) {
  const pips = [];
  for (const n of grp.nodeRows) {
    for (let i = 0; i < n.total; i++) {
      let cls = 'pip--used';
      if (!n.healthy || n.reserved) cls = 'pip--down';
      else if (i < n.grantable) cls = 'pip--free';
      else if (i < n.free) cls = 'pip--blocked';
      pips.push(`<span class="pip ${cls}"></span>`);
    }
    if (pips.length > 220) break;
  }
  return `<div class="pips" title="one square per GPU">${pips.join('')}</div>`;
}

function bestNodes(grp) {
  return grp.nodeRows
    .filter((n) => n.grantable > 0)
    .sort((a, b) => b.grantable - a.grantable || b.cpu_free - a.cpu_free)
    .slice(0, 4)
    .map((n) => `<div class="nodeline">
        <b class="is-alias">${esc(n.node)}</b>
        <span class="n">${n.grantable} free</span>
        <span class="rest">${n.cpu_free} cpu · ${fmtGB(n.mem_free_mb)} GB · ${esc(n.partitions[0])}</span>
      </div>`).join('');
}

function renderCards(d) {
  const host = $('#availableCards');
  $('#availableNote').textContent = d.hiddenByFilter
    ? `${d.hiddenByFilter} free GPU(s) hidden by filters`
    : `${d.groups.length} GPU type(s) in scope`;

  $('#availableLegend').hidden = !d.free.length;
  if (!d.free.length) {
    host.innerHTML = `<div class="empty">No GPU is instantly available under the current filters. See <b>Next up</b> below.</div>`;
    host.classList.remove('cards');
    return;
  }
  host.classList.add('cards');

  host.innerHTML = d.free.map((g) => {
    const i = g.info;
    const blockedNodes = g.nodeRows.filter((n) => n.blocked === 'cpu' || n.blocked === 'mem');
    const suffix = g.su === 0 ? 'free' : (g.su == null ? 'n/a' : fmtNum(g.su, 2));
    const cmd = submitCmd(g);
    return `<article class="card ${i.mig ? 'card--mig' : ''}">
      <div class="card__top">
        <div>
          <div class="card__name">${esc(i.label)}</div>
          <div class="card__meta">${esc(i.arch)}${i.sm ? ' · ' + esc(i.sm) : ''} · gpu:${esc(g.gres)} · ${
            esc((g.partitions || []).join(' '))}</div>
        </div>
        <div class="card__count"><b>${g.grantable}</b><span>free now</span></div>
      </div>

      ${pipStrip(g)}

      <div class="spec">
        <div title="rough composite of BF16, FP32 and memory bandwidth: V100 = 100"><div class="k">perf index</div><div class="v">${g.perf ? fmtNum(g.perf) : '—'}<small> v100=100</small></div></div>
        <div><div class="k">vram</div><div class="v">${i.mem_gb ?? '—'}<small> GB</small></div></div>
        <div><div class="k">su / gpu-hr</div><div class="v">${suffix}</div></div>
      </div>

      <div class="card__nodes">${bestNodes(g)}</div>

      <button class="cmd mono" data-copy="${esc(cmd)}" title="click to copy">${esc(cmd)}</button>

      ${i.mig ? `<p class="note">A ${esc(i.fraction || 'MIG')} slice: ${i.mem_gb} GB and ${g.perf ? `perf ${fmtNum(g.perf)}` : 'a fraction'} of its parent card. Slices cannot be merged: treat as a smoke-test resource, not a training GPU.</p>` : ''}
      ${i.note ? `<p class="note">${esc(i.note)}</p>` : ''}

      <div class="card__foot">
        ${i.mig ? '<span class="tag tag--mig">fractional</span>' : ''}
        ${g.queued_gpus ? `<span class="tag">${g.queued_gpus} queued</span>` : ''}
        ${blockedNodes.length ? `<span class="tag tag--warn">${blockedNodes.length} node(s) cpu/mem-bound</span>` : ''}
        <span class="rest">${sparkline(g.type)}</span>
      </div>
    </article>`;
  }).join('');
}

/** "plus 84 held behind a limit": jobs a freed GPU would not start, named so
 *  the queue is not read as deeper than it is. */
function heldNote(held_gpus, held_jobs) {
  if (!held_gpus) return '';
  return ` <span class="held">plus ${held_gpus} GPU(s) in ${held_jobs} job(s)`
    + ` held behind a dependency or a usage limit, which an idle GPU will not start</span>`;
}

function renderQueue(d) {
  const host = $('#queueList');
  const waiting = d.groups
    .filter((g) => g.grantable === 0)
    .map((g) => ({ g, t: g.next ? g.next[0] : null }))
    .sort((a, b) => (a.t ?? Infinity) - (b.t ?? Infinity));

  $('#queueLegend').hidden = !waiting.length;
  if (!waiting.length) {
    host.innerHTML = `<div class="empty">Every GPU type in scope has something free right now.${
      d.untyped.gpus ? ` (${d.untyped.gpus} GPU(s) queued without a type preference.)` : ''}${
      heldNote(d.untyped.held_gpus, d.untyped.held_jobs)}</div>`;
    return;
  }

  const horizon = 6 * 3600;
  host.innerHTML = waiting.map(({ g, t }) => {
    const eta = t ? t - now() : null;
    const pressure = g.queued_gpus ? clamp(g.queued_gpus / Math.max(1, g.total), 0, 1) : 0;
    const why = !g.nodeRows.some((n) => n.healthy && !n.reserved)
      ? 'all nodes drained / reserved'
      : (g.free > 0 ? `${g.free} idle but cpu/mem-bound` : 'fully allocated');
    return `<div class="qrow">
      <div class="qrow__gpu">
        ${esc(g.info.label)}
        ${g.info.mig ? '<span class="tag tag--mig">mig</span>' : ''}
        ${g.perf != null ? `<span class="tag">${g.perf}</span>` : ''}
      </div>
      <div class="qrow__eta ${eta == null ? 'is-unknown' : ''}" ${t ? `data-ts="${t}"` : ''}>
        ${eta == null ? 'no eta' : fmtDur(eta)}
      </div>
      <div class="qrow__detail">
        ${t ? `${g.next[1]}× frees first · ` : ''}
        <em>${esc(why)}</em> · ${g.used}/${g.total} in use
        ${g.queued_gpus ? ` · <b>${g.queued_gpus}</b> GPU(s) in ${g.queued_jobs} queued job(s) ahead`
          : (g.untyped_gpus ? ` · no job pins this type, but <b>${g.untyped_gpus}</b> untyped queued GPU(s) could land here`
            : ' · nothing queued for it')}
        ${g.queued_start ? ` · scheduler estimates the first of those starts ${esc(fmtRel(g.queued_start))}` : ''}
      </div>
      <div class="qbar"><i style="width:${(eta == null ? 100 : clamp(100 - (eta / horizon) * 100, 4, 100)).toFixed(0)}%;
        background:${pressure > .5 ? 'var(--down)' : 'var(--warm)'}"></i></div>
    </div>`;
  }).join('');

  if (d.untyped.gpus || d.untyped.held_gpus) {
    host.insertAdjacentHTML('beforeend', `<div class="qrow"><div class="qrow__detail" style="grid-column:1/-1">
      ${d.untyped.gpus
        ? `<em>plus</em> <b>${d.untyped.gpus}</b> GPU(s) queued in ${d.untyped.jobs} job(s) that did not pin a card type,
           those will take whichever of the above frees first.`
        : ''}${heldNote(d.untyped.held_gpus, d.untyped.held_jobs)}</div></div>`);
  }
}

const SORTERS = {
  name: (r) => r.node,
  type: (r) => r.info.label,
  free: (r) => r.grantable * 1000 + r.free,
  cpu: (r) => r.cpu_free,
  mem: (r) => r.mem_free_mb,
  state: (r) => r.state,
  free_at: (r) => (r.free > 0 ? 0 : (r.free_at ?? Infinity)),
};

function stateClass(r) {
  if (!r.healthy) return 'state--down';
  if (r.reserved) return 'state--resv';
  if (r.state === 'IDLE') return 'state--idle';
  if (r.state === 'MIXED') return 'state--mixed';
  return 'state--alloc';
}

function renderTable(d) {
  const body = $('#nodeBody');
  const q = filterText.trim().toLowerCase();

  const rows = d.rows.filter((r) => {
    if (!cfg.showUnhealthy && !r.healthy) return false;
    if (cfg.idleOnly && r.free === 0) return false;
    if (!q) return true;
    return (r.node + ' ' + r.type + ' ' + r.info.label + ' ' +
            r.partitions.join(' ') + ' ' + r.state).toLowerCase().includes(q);
  });

  const { key, dir } = cfg.sort;
  const sorter = SORTERS[key] || SORTERS.free;
  rows.sort((a, b) => {
    const va = sorter(a), vb = sorter(b);
    const cmp = typeof va === 'string' ? va.localeCompare(vb) : va - vb;
    return dir === 'asc' ? cmp : -cmp;
  });

  const h = headroom();

  body.innerHTML = rows.map((r) => {
    // A cpu/mem-bound node has idle GPUs it cannot grant *under this headroom
    // rule*, which is not the same as having none: a job that asks for less can
    // still land on one. Printing 0 there states something the cluster would
    // disprove, so the count of idle cards is shown instead, greyed, with the
    // cpu/mem marker saying why it is not a number you can take for granted.
    const bound = r.grantable === 0 && r.free > 0 && (r.blocked === 'cpu' || r.blocked === 'mem');
    const freeCls = r.grantable > 0 ? 'free-yes' : 'free-no';
    const freeTitle = bound
      ? `${r.free} idle, but the node cannot spare ${h.cpu} CPU and ${h.memGb} GB alongside each. `
        + `It has ${r.cpu_free} cpu and ${fmtGB(r.mem_free_mb)} GB left: a smaller request could still land here.`
      : (r.grantable > 0 && r.free > r.grantable
        ? `${r.grantable} of ${r.free} idle cards fit the headroom rule; the rest need a smaller request.`
        : '');
    const stateLabel = r.healthy
      ? (r.reserved ? 'reserved' : r.state.toLowerCase())
      : `${r.state.toLowerCase()}${r.flags.length ? '+' + r.flags[0].toLowerCase() : ''}`;
    const freesAt = r.free > 0
      ? '<span class="free-yes">now</span>'
      : (r.free_at ? `<span data-ts="${r.free_at}">${esc(fmtDur(r.free_at - now()))}</span> <small style="color:var(--ink-3)">+${r.free_at_n}</small>` : '—');
    return `<tr class="${r.healthy ? '' : 'is-dim'}" title="${esc(r.partitions.join(', '))}">
      <td class="name"><span class="is-alias">${esc(r.node)}</span><small style="color:var(--ink-3)"> ${
        esc(r.partitions[0] || '')}</small></td>
      <td>${esc(r.info.label)}${r.info.mig ? ' <span class="tag tag--mig">mig</span>' : ''}</td>
      <td class="num ${freeCls}"${freeTitle ? ` title="${esc(freeTitle)}"` : ''}>${
        bound ? r.free : r.grantable}<small style="color:var(--ink-3)">/${r.total}</small>${
        r.blocked === 'cpu' || r.blocked === 'mem' ? `<small style="color:var(--warm)"> ${r.blocked}</small>` : ''}</td>
      <td class="bars">${bar(r.total ? (r.total - r.used) / r.total : 0, 'gpu')}</td>
      <td class="num">${r.cpu_free}<small style="color:var(--ink-3)">/${r.cpu_total}</small></td>
      <td class="bars">${bar(r.cpu_total ? r.cpu_free / r.cpu_total : 0, 'cpu')}</td>
      <td class="num">${fmtGB(r.mem_free_mb)}<small style="color:var(--ink-3)">/${fmtGB(r.mem_total_mb)}G</small></td>
      <td class="bars">${bar(r.mem_total_mb ? r.mem_free_mb / r.mem_total_mb : 0, 'mem')}</td>
      <td><span class="state ${stateClass(r)}">${esc(stateLabel)}</span></td>
      <td>${freesAt}</td>
    </tr>`;
  }).join('') || `<tr><td colspan="10" style="color:var(--ink-3);padding:1.2rem">no nodes match</td></tr>`;

  const wrap = $('.tablewrap');
  const scrollable = wrap && $('#nodeTable').scrollWidth > wrap.clientWidth + 2;
  const bound = rows.filter((r) => r.grantable === 0 && r.free > 0 &&
    (r.blocked === 'cpu' || r.blocked === 'mem')).length;
  $('#nodeNote').textContent =
    `${rows.length} shown of ${d.rows.length} · "free" already subtracts nodes without ` +
    `${h.cpu} CPU and ${h.memGb} GB of headroom per GPU` +
    (bound ? ` · grey on ${bound} row(s): those cards are idle but headroom-bound, so ` +
      `only a smaller --cpus-per-task / --mem gets one` : '') +
    (cfg.showUnhealthy ? '' : ' · drained/down hidden') +
    ' · hostnames are keyed digests, stable between refreshes' +
    (scrollable ? ' · table scrolls sideways →' : '');

  $$('#nodeTable thead th[data-sort]').forEach((th) => {
    if (th.dataset.sort === key) th.setAttribute('aria-sort', dir === 'asc' ? 'ascending' : 'descending');
    else th.removeAttribute('aria-sort');
  });
}

// ── settings ─────────────────────────────────────────────────────────────
/** One toggle per partition the snapshot carries. The collector has already
 *  dropped the hidden per-card routing queues and anything lab-private, so
 *  whatever arrives here is a queue you could plausibly type. */
function renderPartitionList() {
  const host = $('#partitionToggles');
  const listed = (snap.partitions || []).map((p) => p.name);

  host.innerHTML = listed.map((name) => {
    const p = (snap.partitions || []).find((x) => x.name === name);
    const on = cfg.partitionsOn.includes(name);
    const gpus = (snap.nodes || [])
      .filter((n) => (n.partitions || []).includes(name))
      .reduce((s, n) => s + (n.gpus || []).reduce((t, g) => t + g.total, 0), 0);
    const title = [p?.max_time, p?.restricted ? 'restricted: you need an allocation on it' : null]
      .filter(Boolean).join(' · ');
    return `<button class="ptog" data-part="${esc(name)}" aria-pressed="${on}" title="${esc(title)}">
      ${esc(name)}<small>${gpus || '·'}${p?.restricted ? ' ×' : ''}</small></button>`;
  }).join('');

  $$('#partitionToggles .ptog').forEach((btn) => {
    btn.onclick = () => {
      const name = btn.dataset.part;
      const on = new Set(cfg.partitionsOn);
      on.has(name) ? on.delete(name) : on.add(name);
      cfg.partitionsOn = [...on];
      btn.setAttribute('aria-pressed', String(on.has(name)));
      save(); render();
    };
  });

  const off = (snap.default_partitions || []).filter((p) => !cfg.partitionsOn.includes(p));
  $('#partitionNote').textContent = off.length
    ? `${off.join(', ')} switched off: those GPUs no longer count anywhere on this page.`
    : 'Marked × are restricted: they only help if you already have an allocation on them.';
}

/** One toggle per GPU type the snapshot carries, fastest first. Pressed =
 *  counted. Hiding a type removes it from every count, pick and list. */
function renderGpuFilterList() {
  const host = $('#gpuToggles');
  const entries = [...snapshotGpuTypes().entries()]
    .map(([key, total]) => ({ key, total, info: gpuInfo(key) }))
    .sort((a, b) => {
      if (a.info.mig !== b.info.mig) return a.info.mig ? 1 : -1;
      return (perfScore(b.info) ?? -1) - (perfScore(a.info) ?? -1);
    });

  host.innerHTML = entries.map(({ key, total, info }) => {
    const on = !cfg.gpuHidden.includes(key);
    const bits = [info.arch];
    const score = perfScore(info);
    if (score) bits.push(`perf ${fmtNum(score)} (V100=100)`);
    bits.push(info.su == null ? 'unpriced' : `${fmtNum(info.su, 2)} SU/GPU-hr`);
    return `<button class="ptog" data-gpu="${esc(key)}" aria-pressed="${on}"
      title="${esc(bits.join(' · '))}">${esc(info.label)}<small>${total}</small></button>`;
  }).join('');

  $$('#gpuToggles .ptog').forEach((btn) => {
    btn.onclick = () => {
      const key = btn.dataset.gpu;
      const hidden = new Set(cfg.gpuHidden);
      hidden.has(key) ? hidden.delete(key) : hidden.add(key);
      cfg.gpuHidden = [...hidden];
      save(); renderGpuFilterList(); render();
    };
  });

  $('#gpuFilterNote').textContent = cfg.gpuHidden.length
    ? `${cfg.gpuHidden.length} type(s) hidden: they no longer count anywhere on this page.`
    : 'All GPU types are counted.';
}

/** The headroom boxes show the rule actually in force, which before any edit is
 *  the collector's. Skips a field being typed into, since a silent auto-refresh
 *  must not rewrite what someone is halfway through entering. */
function syncHeadroom(force = false) {
  const h = headroom();
  for (const [sel, v] of [['#optCpuPerGpu', h.cpu], ['#optMemPerGpu', h.memGb]]) {
    const el = $(sel);
    if (force || el !== document.activeElement) el.value = v;
  }
}

function renderHeadroomNote() {
  const h = headroom();
  $('#headroomNote').textContent = headroomIsDefault()
    ? 'Matching the collector, so the counts on this page are the ones it published.'
    : `Recomputed in your browser from the per-node CPU and RAM in the snapshot. ` +
      `The collector publishes at ${h.dflt.cpu} CPU and ${h.dflt.memGb} GB per GPU.`;
}

function syncSettings() {
  $('#optUnhealthy').checked = cfg.showUnhealthy;
  $('#optIdleOnly').checked = cfg.idleOnly;
  $('#optRefresh').value = cfg.refreshSec;
  syncHeadroom();
}

function bind(id, key, { number = false, reload = false, blankIsNull = false } = {}) {
  const el = $(id);
  el.addEventListener('change', () => {
    const blank = blankIsNull && el.value.trim() === '';
    cfg[key] = el.type === 'checkbox' ? el.checked
      : blank ? null
      : (number ? Number(el.value) : el.value.trim());
    save();
    if (blank) syncHeadroom(true);
    if (reload) { schedule(); refresh(); } else render();
  });
}

function schedule() {
  clearInterval(timer);
  const s = Number(cfg.refreshSec) || 0;
  if (s >= 15) timer = setInterval(() => refresh({ silent: true }), s * 1000);
}

function openSettings(open) {
  $('#settings').hidden = !open;
  $('#scrim').hidden = !open;
  $('#settingsBtn').setAttribute('aria-expanded', String(open));
}

function applyTheme() {
  document.documentElement.dataset.theme = cfg.theme;
}

// live relative times without re-rendering the whole page
setInterval(() => {
  const t = now();
  $$('[data-ts]').forEach((el) => {
    const dt = Number(el.dataset.ts) - t;
    el.textContent = dt <= 0 ? 'now' : fmtDur(dt);
  });
  if (snap) renderFreshness();
}, 1000);

// ── boot ─────────────────────────────────────────────────────────────────
applyTheme();
syncSettings();

$('#themeBtn').onclick = () => { cfg.theme = cfg.theme === 'dark' ? 'light' : 'dark'; save(); applyTheme(); };
$('#refreshBtn').onclick = () => refresh();
$('#settingsBtn').onclick = () => openSettings(true);
$('#closeSettings').onclick = () => openSettings(false);
$('#scrim').onclick = () => openSettings(false);
$('#resetBtn').onclick = () => {
  if (!confirm('Reset all dashboard settings?')) return;
  localStorage.removeItem(LS);
  cfg = { ...DEFAULTS, partitionsOn: null, gpuHidden: [], cpuPerGpu: null, memPerGpu: null };
  syncSettings(); applyTheme(); schedule(); refresh();
};
// click-to-copy on the submit hints (delegated: cards re-render constantly)
document.addEventListener('click', (e) => {
  if (e.target.closest?.('[data-open-settings]')) { openSettings(true); return; }
  const btn = e.target.closest?.('.cmd[data-copy]');
  if (!btn) return;
  navigator.clipboard?.writeText(btn.dataset.copy).then(() => {
    btn.classList.add('is-copied');
    setTimeout(() => btn.classList.remove('is-copied'), 1200);
  }).catch(() => {});
});

$('#nodeFilter').addEventListener('input', (e) => { filterText = e.target.value; if (snap) render(); });
$$('#nodeTable thead th[data-sort]').forEach((th) => {
  th.tabIndex = 0;
  const go = () => {
    const key = th.dataset.sort;
    cfg.sort = { key, dir: cfg.sort.key === key && cfg.sort.dir === 'desc' ? 'asc' : 'desc' };
    save(); render();
  };
  th.onclick = go;
  th.onkeydown = (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); go(); } };
});
// Layout-dependent bits (which table columns fit, the sideways-scroll hint) are
// computed during render, so a resize has to re-render to stay truthful.
let resizeTimer = null;
window.addEventListener('resize', () => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(() => { if (snap) render(); }, 150);
});

document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') openSettings(false);
  if (e.key === 'r' && !e.metaKey && !e.ctrlKey && document.activeElement.tagName !== 'INPUT') refresh();
});

bind('#optUnhealthy', 'showUnhealthy');
bind('#optIdleOnly', 'idleOnly');
bind('#optRefresh', 'refreshSec', { number: true, reload: true });
bind('#optCpuPerGpu', 'cpuPerGpu', { number: true, blankIsNull: true });
bind('#optMemPerGpu', 'memPerGpu', { number: true, blankIsNull: true });

schedule();
refresh();
