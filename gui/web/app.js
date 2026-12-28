/* HESS GUI browser client (vanilla JS, zero build step).
 *
 * Pure view over the server's SSE feed (`GET /events`) and JSON command API
 * (`POST /api/<command>`):
 *   - `meta`   (once on connect): builds signal pickers, control cards, spans.
 *   - `state`  (on every change): idempotent full re-render via render().
 *   - `sample` (up to 50 Hz):     updates status-bar readouts & pop-up plots.
 *
 * Only per-browser UI state lives locally: selected reference channel, inputs
 * actively being edited, load mode/preset choice, open pop-up plots, and theme.
 */
(() => {
'use strict';

// ---- helpers ----------------------------------------------------------
const $ = id => document.getElementById(id);
const qa = (sel, root = document) => [...root.querySelectorAll(sel)];
const h = (tag, props = {}, ...kids) => {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(props))
    k === 'class' ? e.className = v : k === 'text' ? e.textContent = v : e.setAttribute(k, v);
  e.append(...kids);
  return e;
};
const fmt = (v, d) => v == null ? '--' : v.toFixed(d);
const field = (caption, ...els) => h('label', { class: 'f' }, h('span', { class: 'cap', text: caption }), ...els);
const sub = (cap, path, ...kids) => h('div', { class: 'sub' },
  h('div', { class: 'sub-head' }, h('span', { class: 'cap', text: cap }), h('span', { class: 'hint', text: path })), ...kids);

let M = null;                       // meta: the tables, once
let S = null;                       // the newest state
let SIG = {}, REF = {};             // meta.signals / meta.references by name
const L = {                         // local, per-browser
  ref: null, refSrv: undefined,     // reference channel picked; board value last seen for it
  gainSrv: {},                      // board value last seen per gain box
  mode: null, initMode: false, initSp: false,
  psSrv: {},                        // supply value last seen per box
  run: -1, exportRun: -1, plotN: 0,
};

async function post(name, args = {}) {
  try {
    const r = await fetch('/api/' + name, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(args) });
    if (r.status === 401) location.href = '/login';
    else if (!r.ok) say(`Request failed (${r.status}): ${await r.text()}`, 'error');
  } catch { /* the reconnecting badge already says the server is gone */ }
}
function say(text, level) { $('msg').textContent = text; $('msg').className = 'msg ' + level; }

// A number box about to be sent: refuse empty or out-of-range values, with the
// browser's own bubble. (Not step: 12.3456 in a 0.005-step box is fine.)
function read(el) {
  const v = el.validity;
  if (el.value === '' || v.badInput || v.rangeUnderflow || v.rangeOverflow) { el.focus(); el.reportValidity(); return null; }
  return Number(el.value);
}
// Boxes being typed in are not overwritten by the server's value.
function track(el) {
  el.addEventListener('input', () => el._edit = true);
  el.addEventListener('blur', () => el._edit = false);
  return el;
}
function commit(el, fn) {        // a server-owned number: send on change, then follow the server
  track(el).addEventListener('change', () => { el._edit = false; fn(); });
  return el;
}
const setVal = (el, text) => { if (!el._edit && el.value !== text) el.value = text; };

function setOptions(sel, items) {   // items: [[text, value]]; rebuilt only when they change
  const key = JSON.stringify(items);
  if (sel._key === key) return;
  const keep = sel.value;
  sel.replaceChildren(...items.map(([t, v]) => new Option(t, v)));
  if (items.some(i => i[1] === keep)) sel.value = keep;
  sel._key = key;
}
function seg(el, options, pick) {
  el.replaceChildren(...options.map(([v, text]) => {
    const b = h('button', { type: 'button', text });
    b.dataset.v = v;
    b.onclick = () => pick(v);
    return b;
  }));
}
function setSeg(el, value, enabled, tip = '') {
  for (const b of el.children) {
    b.classList.toggle('on', b.dataset.v === String(value));
    b.disabled = !enabled;
    b.title = tip;
  }
  el.title = tip;
}

// ---- building from meta -----------------------------------------------
const links = {};

// An instrument with no baud rates (the supply, over USBTMC) gets a Device box
// and nothing under it.
function linkCard(root, m, connect, disconnect) {
  const k = {
    virtual: m.virtual,
    port: h('select'),
    go: h('button', { type: 'button', class: 'primary', text: 'CONNECT' }),
    upd: h('button', { type: 'button', text: 'UPDATE', title: 'Refresh available ports' }),
    off: h('button', { type: 'button', text: 'DISCONNECT' }),
  };
  const fields = [field(m.bauds ? 'Port' : 'Device', k.port)];
  if (m.bauds) {
    k.baud = h('select');
    k.baud.append(...m.bauds.map(b => new Option(b, b)));
    k.baud.value = m.baud;
    fields.push(field('Baud rate', k.baud));
  }
  k.go.onclick = () => k.port.value && post(connect, k.baud ? { port: k.port.value, baud: k.baud.value } : { port: k.port.value });
  k.upd.onclick = () => post('refresh_ports');
  k.off.onclick = () => post(disconnect);
  k.row = h('div', { class: 'row' }, k.upd, k.off);
  root.append(h('h2', { text: root.dataset.title }), ...fields, k.go, k.row);
  return k;
}

// FLASH joins the board card's button row; its progress and the image go under it.
function flashControls(k) {
  k.flash = h('button', { type: 'button', text: 'FLASH' });
  k.bar = h('progress', { max: 100 });
  k.phase = h('span', { class: 'hint' });
  k.image = h('span', { class: 'hint' });
  k.progress = h('div', { class: 'flash' }, k.bar, k.phase);
  k.flash.onclick = () => {
    const img = S.flash.image;
    if (confirm(`Write ${img.name} (${img.commit || 'no commit'}, ${img.time}) to the board's flash?\n\n`
      + 'While the FPGA reconfigures, its logic is not running: the PWM switches do nothing '
      + 'and the gate-drive pins float.\n\n'
      + 'Open both PWM switches and de-energize the power stage before going on. '
      + 'The board is disconnected for the write, a minute or two.'))
      post('flash', { confirmed: true });
  };
  k.row.append(k.flash);
  k.row.after(k.progress, k.image);
}

function buildPicker(kind) {
  // One box per converter, headed the way the control card names it. The box
  // says which converter, so the rows carry the short label; the full one is
  // in the tooltip.
  const boxes = new Map();
  for (const s of M.signals) {
    const cb = h('input', { type: 'checkbox' });
    cb.dataset.name = s.name;
    cb.onchange = () => post('select', { kind, name: s.name, on: cb.checked });
    if (!boxes.has(s.heading))      // the converters sit side by side; the shared box spans both
      boxes.set(s.heading, h('div', { class: s.heading === M.control.shared.caption ? 'sub wide' : 'sub' },
        h('div', { class: 'sub-head' }, h('span', { class: 'cap', text: s.heading }))));
    boxes.get(s.heading).append(h('label', { class: 'chk', title: s.label + '\n' + s.tip },
      cb, h('span', { text: s.short })));
  }
  const order = [...M.control.architectures[0].groups.map(g => g.caption), M.control.shared.caption];
  $(kind + '-sigs').append(...[...boxes].sort(([a], [b]) => order.indexOf(a) - order.indexOf(b)).map(([, box]) => box));
}

function buildControl() {
  const C = M.control, archs = C.architectures;
  seg($('arch'), archs.map((a, i) => [i, a.name]), i => post('set_arch', { index: +i }));
  const flag = name => {
    const cb = h('input', { type: 'checkbox' });
    cb.dataset.flag = name;
    cb.onchange = () => post('set_flag', { flag: name, on: cb.checked });
    return h('label', { class: 'chk' }, cb, h('span', { text: C.flags[name].text }));
  };
  const arch = (i, ...kids) => { const d = h('div', { class: 'stack' }, ...kids); d.dataset.arch = i; return d; };
  const shared = [...archs.map((a, i) => arch(i, ...a.shared.map(flag))),    // e.g. DECOUPLING under STC
                  h('div', { class: 'stack' }, ...C.shared.flags.map(flag))];
  const stc = archs.findIndex(a => a.name === 'STC');
  if (stc >= 0) shared.push(arch(stc, gainsWell()));
  $('ctrl-body').append(...archs.map((a, i) => arch(i, ...a.groups.map(g => sub(g.caption, g.path, ...g.flags.map(flag))))),
                   sub(C.shared.caption, C.shared.path, ...shared));
}

function gainsWell() {
  const boxes = M.control.gains.map(g => {
    const i = track(h('input', { type: 'number', min: 0, max: M.control.gain_max, step: 0.1, required: '' }));
    i.dataset.key = g.key;
    i.addEventListener('input', () => markGain(i));
    return i;
  });
  const load = h('button', { type: 'button', class: 'primary', id: 'gains-load', text: 'LOAD', title: 'Write all four gains to the board' });
  load.onclick = () => {
    const values = {};
    for (const i of boxes) {
      const v = i.disabled ? Number(i.value) || 0 : read(i);   // a gain the law owns is skipped by the board
      if (v == null) return;
      values[i.dataset.key] = v;
    }
    post('load_gains', { values });
  };
  return h('div', { class: 'well' }, h('span', { class: 'cap', text: 'Gains' }),
           h('div', { class: 'grid2' }, ...M.control.gains.map((g, k) =>   // λ and α must not be upper-cased
             h('label', { class: 'f' }, h('span', { class: 'hint', text: g.label }), boxes[k]))), load);
}
// Dashed amber means: what is typed here is not what the board has.
function markGain(i) {
  i.classList.toggle('pending', !i.readOnly && !i.disabled && i.value !== ''
                                && Number(i.value).toFixed(4) !== (L.gainSrv[i.dataset.key] ?? ''));
}

function buildReference() {
  $('ref-radios').append(...M.references.map(r => {
    const rd = h('input', { type: 'radio', name: 'ref', value: r.name });
    rd.onchange = () => {
      L.ref = r.name; L.refSrv = undefined;
      $('ref-val').min = r.span[0]; $('ref-val').max = r.span[1];
      $('ref-unit').textContent = r.unit;
      if (S) render();
    };
    return h('label', { class: 'chk' }, rd, h('span', { text: r.label }), h('span', { class: 'unit', text: r.unit }));
  }));
  track($('ref-val'));
  $('ref-load').onclick = () => { const v = read($('ref-val')); if (v != null) post('load_reference', { channel: L.ref, value: v }); };
}

function buildLoad() {
  const LD = M.load;
  seg($('src'), [['manual', 'MANUAL'], ['preset', 'PRESET']], v => post('load_source', { source: v }));
  seg($('lmode'), LD.modes.map(m => [m.name, m.label]), name => { L.mode = name; modeFields(); if (S) render(); });
  $('preset').append(...LD.presets.map(p => new Option(p.name, p.name)));
  $('preset').onchange = () => S && render();
  track($('sp'));
  L.mode = LD.modes[0].name;
  modeFields();
  $('lc-go').onclick = () => {
    const l = S.load;
    if (l.source === 'preset') return l.preset ? post('load_stop') : post('load_preset', { name: $('preset').value });
    const v = read($('sp'));
    if (v != null) post('load_apply', { mode: L.mode, value: v });
  };
  $('lc-in').onclick = () => post('load_input', { on: !S.load.input_on });
}
// The supply's boxes are proposals until SET, like the gains: each follows the
// supply only when the supply's own value changes, and dashed amber means what
// is typed or ticked here is not what the supply holds.
const PS_NUM = ['voltage', 'current', 'ovp', 'ocp'], PS_ON = ['ovp_on', 'ocp_on'];
function buildSupply() {
  for (const k of PS_NUM) {
    const i = track($('ps-' + k));
    [i.min, i.max] = M.supply.spans[k];
    i.addEventListener('input', () => markSupply(i, k));
  }
  for (const k of PS_ON) $('ps-' + k).onchange = () => { protectionBoxes(); markSupplyAll(); };
  $('ps-set').onclick = () => {
    const values = {};
    for (const k of PS_NUM) {          // a protection that is off keeps the value the supply has
      const i = $('ps-' + k), v = i.disabled ? S.supply.settings[k] : read(i);
      if (v == null) return;
      values[k] = v;
    }
    for (const k of PS_ON) values[k] = $('ps-' + k).checked;
    post('supply_apply', { values });
  };
  $('ps-out').onclick = () => post('supply_output', { on: !S.supply.output_on });
  $('ps-clear').onclick = () => post('supply_clear');
}
function markSupply(el, k) {
  const srv = L.psSrv[k], live = S && S.supply.connected;
  el.classList.toggle('pending', !!live && (el.type === 'checkbox' ? el.checked !== srv
    : !el.disabled && el.value !== '' && Number(el.value).toFixed(3) !== srv));
}
const markSupplyAll = () => { for (const k of [...PS_NUM, ...PS_ON]) markSupply($('ps-' + k), k); };
// A protection that is ticked off has no threshold to edit.
function protectionBoxes() {
  for (const k of ['ovp', 'ocp']) $('ps-' + k).disabled = !$(`ps-${k}_on`).checked;
}

// The setpoint box takes the range, step and unit of the mode picked.
function modeFields() {
  const m = M.load.modes.find(m => m.name === L.mode), sp = $('sp');
  sp.min = m.span[0]; sp.max = m.span[1]; sp.step = m.step;
  $('sp-unit').textContent = m.unit;
  sp.title = `${m.hint}\n\n${m.span[0]} to ${m.span[1]} ${m.unit}. Nothing is written until LOAD is pressed.`;
}

const RO = {};
function buildBar() {
  $('readouts').append(...M.readouts.map(n => {
    RO[n] = h('i', { text: '--' });
    return h('span', { class: 'ro', title: SIG[n].label }, h('b', { text: n }), RO[n], h('u', { text: SIG[n].unit }));
  }));
  $('msg').onclick = () => { $('log').hidden = !$('log').hidden; renderLog(); };
}

function build() {
  SIG = Object.fromEntries(M.signals.map(s => [s.name, s]));
  REF = Object.fromEntries(M.references.map(r => [r.name, r]));
  links.board = linkCard($('link-board'), M.board, 'connect', 'disconnect');
  flashControls(links.board);
  links.load = linkCard($('link-load'), M.load, 'load_connect', 'load_disconnect');
  links.supply = linkCard($('link-psu'), M.supply, 'supply_connect', 'supply_disconnect');
  seg($('mode'), [['stream', 'Streaming'], ['export', 'Export']], v => post('set_mode', { mode: v }));
  $('play').onclick = () => post('play');
  $('pause').onclick = () => post('pause');
  buildPicker('stream'); buildPicker('export');
  $('plot').onclick = () => {      // one new window per click
    if (!S || !S.capture.stream.length) return;
    if (openPlot(S.capture.stream, true)) syncPlots();
    else say('The browser blocked the plot window: allow pop-ups for this page', 'error');
  };
  commit($('duration'), () => { const v = read($('duration')); if (v != null) post('export_settings', { duration: v }); });
  commit($('level'), () => { const v = read($('level')); if (v != null) post('export_settings', { level: v }); });
  $('edge').onchange = e => post('export_settings', { edge: e.target.value || null });
  $('channel').onchange = e => post('export_settings', { channel: e.target.value });
  buildControl(); buildReference(); buildLoad(); buildSupply(); buildBar();
}

// ---- rendering a state ------------------------------------------------
function renderLink(k, ports, idle, connected) {
  setOptions(k.port, [...ports, k.virtual]);
  k.port.disabled = k.go.disabled = k.upd.disabled = !idle;
  if (k.baud) k.baud.disabled = !idle;
  k.off.disabled = !connected;
}

function renderFlash(k, f) {
  k.flash.disabled = !f.enabled;
  k.flash.title = f.tip;
  k.progress.hidden = !f.running;
  if (f.percent == null) k.bar.removeAttribute('value');   // indeterminate between bars
  else k.bar.value = f.percent;
  // The loader draws one bar per flash region; a count says how far the write is.
  const pass = f.pass > 0 ? (f.pass <= f.passes ? `${f.pass}/${f.passes} · ` : `${f.pass} · `) : '';
  k.phase.textContent = f.running ? pass + (f.phase || '') + (f.percent == null ? '' : ` ${f.percent.toFixed(0)}%`) : '';
  const img = f.image;
  k.image.textContent = img ? [img.name, img.time, img.commit].filter(Boolean).join(' · ') : 'No firmware image';
  k.image.title = img ? img.path : '';
}

// Run change(), which shows and hides things inside box, and let the box grow
// or shrink to its new height instead of snapping. change() returns the
// elements that just appeared; they fade in. `animate` false (the first
// render) or reduced motion: just change.
function resize(box, change, animate = true) {
  const from = box.offsetHeight, entering = change() || [];
  if (!animate || matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  const to = box.offsetHeight;
  for (const el of entering) { el.classList.remove('enter'); void el.offsetWidth; el.classList.add('enter'); }
  if (from === to) return;
  const token = box._resize = {};
  box.style.height = from + 'px';
  void box.offsetHeight;                    // commit the start height before the end one
  box.classList.add('sizing');
  box.style.height = to + 'px';
  const done = () => {
    if (box._resize !== token) return;      // a newer change owns the box now
    box.classList.remove('sizing'); box.style.height = '';
  };
  box.addEventListener('transitionend', done, { once: true });
  setTimeout(done, 400);                    // if the transition never fires (hidden tab)
}

// Show one pane of the Acquisition card.
let pane = null;
function showPane(kind) {
  if (kind === pane) return;
  const first = pane === null;
  pane = kind;
  resize($('swap'), () => {
    for (const k of ['stream', 'export']) $(k).hidden = k !== kind;
    return [$(kind)];
  }, !first);
}

// Show the groups of one control architecture.
let arch = null;
function showArch(n) {
  if (n === arch) return;
  const first = arch === null;
  arch = n;
  resize($('ctrl-body'), () => {
    const shown = [];
    for (const el of qa('[data-arch]')) {
      const on = +el.dataset.arch === n;
      if (el.hidden && on) shown.push(el);
      el.hidden = !on;
    }
    return shown;
  }, !first);
}

function renderPicker(kind, enabled) {
  $(kind + '-sigs').disabled = !enabled;
  for (const cb of qa('input', $(kind + '-sigs'))) cb.checked = S.capture[kind].includes(cb.dataset.name);
}

function renderExport(c) {
  $('export-set').disabled = c.exporting;
  setVal($('duration'), String(c.duration));
  $('edge').value = c.edge || '';
  $('edge').disabled = !c.trigger_channels.length;
  setOptions($('channel'), c.trigger_channels.map(n => [SIG[n].label, n]));
  if (c.channel) $('channel').value = c.channel;
  $('channel').disabled = $('level').disabled = !c.edge;
  const span = c.channel && M.spans[c.channel];
  $('level').min = span ? span[0] : ''; $('level').max = span ? span[1] : '';
  $('level-unit').textContent = c.channel ? SIG[c.channel].unit : '';
  setVal($('level'), c.level.toFixed(2));
  $('rate').textContent = c.rate ? c.rate.text : '--';
  $('rate').title = c.rate ? c.rate.tip : 'Hardware sampling rate for the ticked signals. Set by the FPGA, not the PC.';

  const ul = $('files'), key = JSON.stringify(c.files);
  if (ul._key === key) return;
  ul._key = key;
  const link = (name, text, cls) => h('a', { href: '/files/' + encodeURIComponent(name), download: '', class: cls || '', text });
  ul.replaceChildren(...(c.files.length ? c.files.map(f => h('li', {},
    link(f.name, f.name),
    h('span', { class: 'muted', text: (f.size / 1000).toFixed(1) + ' kB' }),
    h('span', { class: 'muted', text: f.time }),
    f.meta ? link(f.name.replace(/\.csv$/, '.meta.json'), 'meta') : '')) : [h('li', { class: 'muted', text: 'No captures yet' })]));
}

function renderControl(ctl, connected) {
  setSeg($('arch'), ctl.arch, ctl.arch_enabled, ctl.arch_tip);
  showArch(ctl.arch);
  for (const cb of qa('[data-flag]')) {
    const f = ctl.flags[cb.dataset.flag];
    cb.checked = f.checked;
    cb.disabled = !f.enabled;
    cb.parentNode.title = f.tip;
  }
  for (const i of qa('input[data-key]')) {
    const g = ctl.gains[i.dataset.key], srv = fmt(g.value, 4).replace('--', '');
    i.readOnly = g.adaptive;
    i.disabled = !g.enabled;
    i.title = i.parentNode.title = g.tip;
    if (g.adaptive) i.value = srv;                       // the law's output: always the server's
    else if (L.gainSrv[i.dataset.key] !== srv) setVal(i, srv);
    L.gainSrv[i.dataset.key] = srv;
    markGain(i);
  }
  const load = $('gains-load');
  if (load) load.disabled = !connected;
}

function renderReference(connected) {
  $('ref-radios').disabled = !connected;
  $('ref-val').disabled = $('ref-load').disabled = !(connected && L.ref);
  if (!L.ref) return;
  const srv = fmt(S.refs[L.ref], 3).replace('--', '');
  if (L.refSrv !== srv) { L.refSrv = srv; if (srv) setVal($('ref-val'), srv); }
}

function renderLoad(l) {
  const on = l.connected, running = !!l.preset;
  $('lc').classList.toggle('disabled', !on);
  $('lc-body').disabled = !on;
  if (!on) L.initMode = L.initSp = false;                 // the next load starts from its own mode
  if (l.mode && !L.initMode) { L.initMode = true; L.mode = l.mode; modeFields(); }
  if (l.setpoint != null && !L.initSp) {
    L.initSp = true;
    $('sp').value = l.setpoint.toFixed(M.load.modes.find(m => m.name === L.mode).decimals);
  }
  const mode = M.load.modes.find(m => m.name === L.mode);
  setSeg($('src'), l.source, on && !running, $('src').title);
  setSeg($('lmode'), L.mode, on, mode.hint);
  $('pg-manual').hidden = l.source !== 'manual';
  $('pg-preset').hidden = l.source !== 'preset';
  if (running) $('preset').value = l.preset.name;
  $('preset').disabled = running;
  $('preset-note').textContent = running ? l.preset.text
    : M.load.presets.find(p => p.name === $('preset').value)?.text ?? '';
  $('lc-go').textContent = l.source === 'preset' && running ? 'STOP' : 'LOAD';
  $('lc-go').title = running ? 'Stop the running profile. The setpoint it wrote last stays, and the input is left exactly as it is.'
    : l.source === 'preset' ? 'Start the selected profile. Nothing is drawn until INPUT is on.'
    : 'Write the mode and setpoint to the load. The input is not touched.';
  $('lc-in').textContent = l.input_on ? 'INPUT ON' : 'INPUT OFF';
  $('lc-in').classList.toggle('armed', l.input_on);
  for (const k of ['voltage', 'current', 'power'])
    $('m-' + k).textContent = on && l.reading ? fmt(l.reading[k], 3) : '--';
}

function renderSupply(p) {
  const on = p.connected, s = p.settings;
  $('ps').classList.toggle('disabled', !on);
  $('ps-body').disabled = !on;
  for (const k of PS_NUM) {
    const i = $('ps-' + k), srv = s ? s[k].toFixed(3) : '';
    if (L.psSrv[k] !== srv) { L.psSrv[k] = srv; if (srv) setVal(i, srv); }
  }
  for (const k of PS_ON) {
    const srv = s ? s[k] : null;
    if (L.psSrv[k] !== srv) { L.psSrv[k] = srv; if (s) $('ps-' + k).checked = srv; }
  }
  protectionBoxes();
  markSupplyAll();
  const trips = p.trips;
  $('ps-trips').textContent = trips.length ? 'Tripped: ' + trips.join(', ') : 'No trips';
  $('ps-trips').classList.toggle('error', trips.length > 0);
  $('ps-tripped').hidden = !trips.length;
  $('ps-out').textContent = p.output_on ? 'OUTPUT ON' : 'OUTPUT OFF';
  $('ps-out').classList.toggle('armed', p.output_on);
  const live = on && p.output_on && p.regulation;
  $('ps-mode').textContent = live ? p.regulation : 'OFF';
  $('ps-mode').className = 'chip ' + (live ? 'on' : 'idle');
  $('ps-mode').title = live === 'CC' ? 'Constant current: the current limit is holding the output, below the set voltage.'
    : live ? 'Constant voltage: the output is at the set voltage.' : 'The output is off.';
  for (const k of ['voltage', 'current', 'power'])
    $('ps-m-' + k).textContent = on && p.reading ? fmt(p.reading[k], 3) : '--';
}

function renderLog() {
  if ($('log').hidden || !S) return;
  $('log').replaceChildren(...[...S.log].reverse().map(([t, text, level]) =>
    h('div', { class: level }, h('span', { class: 'muted', text: t }), h('span', { text }))));
}

function renderChips(chips) {
  const el = $('chips'), key = JSON.stringify(chips);
  if (el._key === key) return;
  el._key = key;
  el.replaceChildren(...chips.flatMap((c, i) => {
    const chip = h('span', { class: 'chip ' + c.state, text: c.label, title: c.tip });
    return i ? [chip] : [chip, h('i', { class: 'sep' })];   // the architecture, then a hairline
  }));
}

function render() {
  const B = S.board, c = S.capture, l = S.load;
  $('viewers').hidden = S.viewers <= 1;
  $('viewers').textContent = S.viewers + ' viewers';
  renderLink(links.board, S.ports, !B.connected && !B.connecting && !S.flash.running, B.connected);
  renderFlash(links.board, S.flash);
  renderLink(links.load, S.ports, !l.connected, l.connected);
  renderLink(links.supply, S.supply.devices, !S.supply.connected, S.supply.connected);

  setSeg($('mode'), c.mode, B.connected && !c.exporting);
  showPane(c.mode || 'stream');
  $('play').disabled = !(B.connected && !c.running && c.mode);
  $('pause').disabled = !c.running;
  $('plot').hidden = c.mode === 'export';
  $('plot').disabled = !c.stream.length;
  $('plot').title = c.stream.length ? 'Open a plot showing the ticked signals' : 'Tick a signal to plot';
  renderPicker('stream', B.connected);
  renderPicker('export', !c.exporting);
  renderExport(c);

  renderControl(S.control, B.connected);
  renderReference(B.connected);
  renderLoad(l);
  renderSupply(S.supply);

  say(S.status.text, S.status.level);
  renderLog();
  renderChips(S.control.chips);
  paintReadouts();

  // An export that has just started opens a plot of what it records, if none is open.
  // (A pop-up needs a recent click: if the browser refuses, there is simply no plot.)
  if (c.exporting && c.run !== L.exportRun) {
    L.exportRun = c.run;
    prune();
    if (!plots.length && c.active.length) openPlot(c.active);
  }
}

// ---- readouts ---------------------------------------------------------
const last = {};
let roTimer = 0;
function paintReadouts() {          // at most 8 times a second
  if (roTimer || !M) return;
  roTimer = setTimeout(() => {
    roTimer = 0;
    for (const n of M.readouts) RO[n].textContent = fmt(last[n], 2);
    $('readouts').classList.toggle('stale', !(S && S.capture.running));
  }, 125);
}

// ---- plots ------------------------------------------------------------
// Each plot is a pop-up window. This page keeps its data and draws into the
// pop-up's canvas; the window is the plot's only chrome.
const plots = [];
const WINDOW_S = 10;
let pal = null;

function openPlot(sigs, live = false) {       // null if the browser blocked the pop-up
  // live: a stream plot, whose signals the board keeps sending until its window closes.
  const win = window.open('', '_blank', 'popup,width=720,height=400');
  if (!win) return null;
  const doc = win.document, canvas = doc.createElement('canvas');
  doc.title = (sigs.length === 1 ? sigs[0] : 'Plot ' + (++L.plotN)) + ' - HESS GUI';
  doc.body.style.cssText = 'margin: 0; overflow: hidden';
  canvas.style.cssText = 'display: block; width: 100vw; height: 100vh';
  doc.body.append(canvas);
  const p = { win, canvas, sigs: [...sigs], live, data: Object.fromEntries(sigs.map(s => [s, []])), dirty: false };
  p.ro = new win.ResizeObserver(() => {
    const dpr = win.devicePixelRatio || 1;
    canvas.width = Math.round(canvas.clientWidth * dpr);
    canvas.height = Math.round(canvas.clientHeight * dpr);
    mark();
  });
  p.ro.observe(canvas);
  plots.push(p);
  return p;
}

function prune() {                            // forget the plots whose window was closed
  let closed = false;
  for (let i = plots.length; i--;) if (plots[i].win.closed) { plots[i].ro.disconnect(); plots.splice(i, 1); closed = true; }
  if (closed) syncPlots();
}
setInterval(prune, 500);                      // samples may have stopped: that is what a closed plot ends

let plotKey = '';
function syncPlots() {                        // tell the bench what the open stream plots still draw
  const signals = [...new Set(plots.filter(p => p.live).flatMap(p => p.sigs))].sort();
  const key = signals.join();
  if (key === plotKey) return;
  plotKey = key;
  post('plots', { signals });
}
addEventListener('pagehide', () => plots.forEach(p => p.win.close()));   // their data goes with this page

function onSample(s) {
  prune();
  if (s.run !== L.run) {                      // a fresh run: start every trace again
    L.run = s.run;
    for (const p of plots) for (const n of p.sigs) p.data[n] = [];
  }
  Object.assign(last, s.v);
  for (const p of plots) for (const n of p.sigs) {
    const a = p.data[n];
    if (s.v[n] != null) a.push([s.t, s.v[n]]);   // a signal not in this sample is skipped, never zero
    let k = 0;
    while (k < a.length && a[k][0] < s.t - WINDOW_S) k++;
    if (k) a.splice(0, k);
  }
  paintReadouts();
  mark();
}

function mark() {                             // each pop-up paints on its own frames: this page may be hidden
  for (const p of plots) {
    if (p.dirty) continue;
    p.dirty = true;
    p.win.requestAnimationFrame(() => { p.dirty = false; pal = pal || palette(); draw(p); });
  }
}
function palette() {                          // read from the CSS, so the theme recolours the plots
  const cs = getComputedStyle(document.documentElement), g = n => cs.getPropertyValue(n).trim();
  return { bg: g('--plot-bg'), grid: g('--plot-grid'), axis: g('--plot-axis'), text: g('--text'),
           mono: g('--mono'), s: [0, 1, 2, 3, 4, 5, 6].map(i => g('--s' + i)) };
}

function ticks(a, b, n) {                     // "nice" tick values (1, 2, 5 x 10^k) and their decimals
  const raw = (b - a) / n, mag = 10 ** Math.floor(Math.log10(raw)), f = raw / mag;
  const step = (f < 1.5 ? 1 : f < 3.5 ? 2 : f < 7.5 ? 5 : 10) * mag, out = [];
  for (let k = Math.ceil(a / step); k * step <= b; k++) out.push(k * step);
  return [out, Math.max(0, -Math.floor(Math.log10(step)))];
}

function yLabel(sigs) {
  const units = new Set(sigs.map(n => SIG[n].unit));
  if (units.size !== 1) return 'Signals';
  const u = [...units][0];
  return u === 'A' ? 'Current (A)' : u === 'V' ? 'Voltage (V)' : 'Value';
}

function draw(p) {
  const cv = p.canvas, W = cv.clientWidth, H = cv.clientHeight, ctx = cv.getContext('2d');
  if (!W || !H) return;
  ctx.setTransform(cv.width / W, 0, 0, cv.height / H, 0, 0);
  ctx.fillStyle = pal.bg; ctx.fillRect(0, 0, W, H);
  ctx.font = '11px ' + pal.mono;

  let t0 = Infinity, t1 = -Infinity, lo = Infinity, hi = -Infinity;
  for (const n of p.sigs) {
    const a = p.data[n];
    if (!a.length) continue;
    t0 = Math.min(t0, a[0][0]); t1 = Math.max(t1, a[a.length - 1][0]);
    for (const pt of a) { if (pt[1] < lo) lo = pt[1]; if (pt[1] > hi) hi = pt[1]; }
  }
  if (t0 === Infinity) { t0 = 0; t1 = 0.9; lo = 0; hi = 1; }
  t1 += 0.1;
  const pad = Math.max((hi - lo) * 0.1, 0.05);
  lo -= pad; hi += pad;

  const x0 = 58, x1 = W - 14, y1 = H - 40;
  let lx = 0, row = 0;                          // the legend wraps; the plot starts below it
  const legend = p.sigs.map(n => {
    const w = ctx.measureText(n).width;
    if (lx && x0 + lx + w > x1) { lx = 0; row++; }
    lx += w + 16;
    return [x0 + lx - w - 16, 14 + row * 14];
  });
  const y0 = 16 + (row + 1) * 14;
  const X = t => x0 + (t - t0) / (t1 - t0) * (x1 - x0), Y = v => y1 - (v - lo) / (hi - lo) * (y1 - y0);
  const [xt, xd] = ticks(t0, t1, Math.max(2, (x1 - x0) / 90));
  const [yt, yd] = ticks(lo, hi, Math.max(2, (y1 - y0) / 45));

  ctx.lineWidth = 1; ctx.strokeStyle = pal.grid; ctx.fillStyle = pal.text;
  ctx.setLineDash([3, 4]);
  ctx.beginPath();
  for (const t of xt) { ctx.moveTo(X(t), y0); ctx.lineTo(X(t), y1); }
  for (const v of yt) { ctx.moveTo(x0, Y(v)); ctx.lineTo(x1, Y(v)); }
  ctx.stroke();
  ctx.setLineDash([]);
  ctx.textAlign = 'center'; ctx.textBaseline = 'top';
  for (const t of xt) ctx.fillText(t.toFixed(xd), X(t), y1 + 5);
  ctx.textAlign = 'right'; ctx.textBaseline = 'middle';
  for (const v of yt) ctx.fillText(v.toFixed(yd), x0 - 6, Y(v));

  ctx.strokeStyle = pal.axis;
  ctx.beginPath(); ctx.moveTo(x0, y0); ctx.lineTo(x0, y1); ctx.lineTo(x1, y1); ctx.stroke();
  ctx.fillStyle = pal.text; ctx.font = '12px ' + pal.mono;
  ctx.textAlign = 'center'; ctx.textBaseline = 'bottom';
  ctx.fillText('Time (s)', (x0 + x1) / 2, H - 4);
  ctx.save(); ctx.translate(13, (y0 + y1) / 2); ctx.rotate(-Math.PI / 2); ctx.textBaseline = 'top';
  ctx.fillText(yLabel(p.sigs), 0, -4); ctx.restore();

  ctx.save();
  ctx.beginPath(); ctx.rect(x0, y0, x1 - x0, y1 - y0); ctx.clip();
  ctx.lineWidth = 1.5; ctx.lineJoin = 'round';
  p.sigs.forEach((n, i) => {
    ctx.strokeStyle = pal.s[i % pal.s.length];
    ctx.beginPath();
    p.data[n].forEach(([t, v], k) => k ? ctx.lineTo(X(t), Y(v)) : ctx.moveTo(X(t), Y(v)));
    ctx.stroke();
  });
  ctx.restore();

  ctx.textAlign = 'left'; ctx.textBaseline = 'middle';
  p.sigs.forEach((n, i) => {
    ctx.fillStyle = pal.s[i % pal.s.length];
    ctx.fillText(n, ...legend[i]);
  });
}

// ---- theme ------------------------------------------------------------
const root = document.documentElement;
const light = matchMedia('(prefers-color-scheme: light)');
try { const t = localStorage.getItem('theme'); if (t) root.dataset.theme = t; } catch { /* private mode */ }
const isDark = () => root.dataset.theme ? root.dataset.theme === 'dark' : !light.matches;
function paintTheme() { $('theme').textContent = isDark() ? '☀' : '☾'; pal = null; mark(); }
$('theme').onclick = () => {
  const t = isDark() ? 'light' : 'dark';
  root.dataset.theme = t;
  try { localStorage.setItem('theme', t); } catch { /* private mode */ }
  paintTheme();
};
light.addEventListener('change', paintTheme);
paintTheme();

// ---- the feed ---------------------------------------------------------
const es = new EventSource('/events');
es.addEventListener('meta', e => { if (M) return; M = JSON.parse(e.data); build(); if (S) render(); });
es.addEventListener('state', e => {
  S = JSON.parse(e.data);
  $('reconnect').hidden = true;
  if (M) render();
});
es.addEventListener('sample', e => { if (M) onSample(JSON.parse(e.data)); });
es.onerror = async () => {
  $('reconnect').hidden = false;
  try {                                       // a 401 closes the feed for good: the session is gone
    const r = await fetch('/', { redirect: 'manual' });
    if (r.type === 'opaqueredirect') location.href = '/login';
  } catch { /* still unreachable; EventSource keeps trying */ }
};
})();
