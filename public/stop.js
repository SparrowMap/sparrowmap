/* /stop: list of recordings, playback, transcript, court packet. */
(function () {
  'use strict';
  const C = window.StopCore, D = window.StopData, $ = id => document.getElementById(id), { clock, gap, MPH } = D;
  const el = (t, c, x) => { const e = document.createElement(t); if (c) e.className = c; if (x != null) e.textContent = x; return e; };
  const busy = t => { $('busy').hidden = !t; $('busy').textContent = t || ''; };
  const save = (blob, name) => { const a = el('a'); a.href = URL.createObjectURL(blob); a.download = name; a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 60000); };
  const day = t => new Date(t).toLocaleString([], { weekday: 'short', month: 'short', day: 'numeric', year: 'numeric', hour: 'numeric', minute: '2-digit' });
  let R = null, P = null, map = null, dot = null, saveT = 0;
  const show = id => { for (const s of ['list', 'one', 'edit']) $(s).hidden = s !== id; scrollTo(0, 0); };
  const name = s => (R.ev.meta.who || {})[s] || 'Speaker ' + (s + 1);

  async function list() {
    if (P) { P.free(); P = null; } R = null; show('list'); const E = await C.events(); $('evs').textContent = ''; $('none').hidden = !!E.length;
    for (const e of E) { const b = el('button'), l = el('span'), t = (e.meta && e.meta.title) || (e.kind === 'watch' ? 'Police at your camera' : 'Traffic stop');
      l.append(el('b', '', t), el('span', 'dim sm', day(e.t))); b.append(l, el('span', 'dim sm', e.del_at ? 'deletes ' + day(e.del_at * 1000) : e.up >= e.n ? 'saved on the server' : navigator.onLine ? 'sending ' + e.up + '/' + e.n : 'on this phone'));
      b.onclick = () => { location.hash = e.id; }; const li = el('li'); li.append(b); $('evs').append(li); }
  }
  async function open(id) {
    const ev = (await C.events()).find(e => e.id === id); if (!ev) return list(); ev.meta = ev.meta || {};
    show('one'); $('title').textContent = ev.meta.title || (ev.kind === 'watch' ? 'Police at your camera' : 'Traffic stop'); $('cams').textContent = ''; busy('Opening and checking…');
    try { R = await D.load(ev, (n, of) => { if (!(n % 10)) busy('Checking piece ' + n + ' of ' + of); }); } catch (e) { busy(); $('cams').append(el('p', '', 'This recording cannot be opened here: ' + e.message)); return; }
    $('when').textContent = day(R.t0) + ', ' + gap(R.t1 - R.t0) + ' long'; $('ttl').value = ev.meta.title || ''; $('notes').value = ev.meta.notes || '';
    seal(); player(); draw(); maps(); words(); delsay(); await P.ready; P.seek(R.t0); busy();
  }
  function seal() {
    const v = R.v, s = $('seal'); s.className = 'seal ' + (v.ok ? 'ok' : 'no'); s.textContent = '';
    s.append(el('b', '', v.ok ? 'Seal unbroken' : 'Seal broken'), el('div', 'sm', v.ok ? 'All ' + v.n + ' pieces match their fingerprints, in order. ' + (v.receipts ? v.receipts + ' have a signed server time' + (v.checkedReceipts ? '.' : ' (this browser cannot check those signatures).') : 'None has reached the server yet.') + (v.unsent ? ' ' + v.unsent + ' still to send.' : '') : v.why + '.'), el('code', '', v.head));
  }
  function player() {
    if (P) P.free(); P = new D.Player(R); const box = $('cams'); box.textContent = ''; const vids = P.parts.filter(x => x.p.cam !== 'audio');
    for (const x of P.parts) { x.e.hidden = x.p.cam !== 'audio'; if (x.p.cam !== 'audio') box.append(x.e); x.e.setAttribute('aria-label', x.p.cam === 'rear' ? 'Road camera' : x.p.cam === 'fixed' ? 'Fixed camera' : 'Cabin camera'); }
    const none = el('p', 'dim', vids.length ? 'No picture at this moment.' : 'No picture in this recording.'); box.append(none);
    $('seek').max = (R.t1 - R.t0) / 1000;
    P.fn.push((t, on) => { let n = 0; for (const x of vids) { const s = P.live(x) && !x.err; x.e.hidden = !s; n += s; } none.hidden = n > 0; box.classList.toggle('two', n > 1);
      $('seek').value = (t - R.t0) / 1000; $('pos').textContent = gap(t - R.t0).replace(' min ', ':').replace(' s', '').replace(/:(\d)$/, ':0$1'); $('play').textContent = on ? 'Pause' : 'Play';
      const f = D.at(R, t); $('now').textContent = clock(t) + (f && f.v != null ? ', ' + Math.round(f.v * MPH) + ' mph' : '') + (t > R.base ? ', ' + gap(t - R.base) + (R.stopAt ? ' after the stop' : ' in') : '');
      if (dot && f) dot.setLatLng([f.lat, f.lon]); cursor(t); hot($('tl'), R.timeline, t); hot($('tr'), R.ev.meta.words || [], t); });
  }
  const hot = (box, L, t) => { let k = -1; L.forEach((e, i) => { if (e.t <= t + 50) k = i; }); [...box.children].forEach((c, i) => c.classList.toggle('on', i === k)); };
  const jump = t => { P.seek(Math.max(R.t0, t)); };
  $('play').onclick = () => P.on ? P.pause() : P.play(); $('seek').oninput = () => P.seek(R.t0 + $('seek').value * 1000);

  function draw() {
    R.timeline = D.timeline(R); const o = $('tl'); o.textContent = '';
    for (const e of R.timeline) { const li = el('li'), b = el('button'); b.append(el('span', 'c', clock(e.t)), el('span', '', e.text)); if (e.t > R.base) b.append(el('span', 'a', '+' + gap(e.t - R.base))); b.onclick = () => jump(e.t); li.append(b); o.append(li); }
    $('tlnote').textContent = (R.stopAt ? 'Times on the right count from the vehicle stopping.' : 'Times on the right count from the start of recording.') + (R.skew != null ? ' This phone’s clock was ' + (Math.abs(R.skew) / 1000).toFixed(1) + ' s ' + (R.skew >= 0 ? 'behind' : 'ahead of') + ' ours.' : '');
    const F = R.fixes.filter(f => f.v != null); $('spd').hidden = !R.fixes.length; $('chart').hidden = F.length < 3; $('spdsay').textContent = D.speedText(D.speedFacts(R)) + ' A phone is not a certified speed meter.'; if (F.length > 2) requestAnimationFrame(chart);
  }
  let base = null;
  function chart() {
    const c = $('chart'), r = devicePixelRatio || 1, W = c.clientWidth, H = 150; if (!W) return; c.width = W * r; c.height = H * r; const g = c.getContext('2d'); g.scale(r, r);
    const F = R.fixes.filter(f => f.v != null), a = Math.min(F[0].t, R.t0), z = Math.max(F[F.length - 1].t, R.t1), top = Math.ceil(Math.max(20, ...F.map(f => f.v * MPH)) / 10) * 10, X = t => 34 + (t - a) / (z - a) * (W - 40), Y = v => H - 22 - v / top * (H - 32);
    g.font = '12px system-ui'; g.fillStyle = '#9fb0c4'; g.strokeStyle = '#263243'; for (const q of [0, top / 2, top]) { g.beginPath(); g.moveTo(34, Y(q)); g.lineTo(W - 6, Y(q)); g.stroke(); g.fillText(q, 4, Y(q) + 4); }
    g.fillText(clock(a), 34, H - 4); g.textAlign = 'right'; g.fillText(clock(z), W - 6, H - 4); g.textAlign = 'left';
    g.fillStyle = '#c6282822'; g.fillRect(X(R.t0), 8, X(R.t1) - X(R.t0), H - 30);
    g.strokeStyle = '#8ab8ff'; g.lineWidth = 2; g.beginPath(); let p = null; for (const f of F) { const x = X(f.t), y = Y(f.v * MPH); p && f.t - p.t < 10000 ? g.lineTo(x, y) : g.moveTo(x, y); p = f; } g.stroke();
    if (R.stopAt) { g.fillStyle = '#e8eef6'; g.fillRect(X(R.stopAt), 8, 1, H - 30); const s = 'stopped', w = g.measureText(s).width; g.fillText(s, Math.min(W - w - 6, X(R.stopAt) + 5), 18); }
    base = { img: g.getImageData(0, 0, c.width, c.height), X, a, z, W, H, r }; if (P) cursor(P.T);
    c.onclick = e => jump(a + (e.offsetX - 34) / (W - 40) * (z - a));
  }
  function cursor(t) { if (!base || $('chart').hidden) return; const g = $('chart').getContext('2d'); g.putImageData(base.img, 0, 0); g.fillStyle = '#fff'; g.fillRect(base.X(t) - 1, 6, 2, base.H - 26); }
  addEventListener('resize', () => R && !$('chart').hidden && chart());

  function maps() {
    if (map) { map.remove(); map = dot = null; } const F = R.fixes; $('map').hidden = !F.length; if (!F.length) return;
    // the view goes in FIRST: without one the map is not built yet, and basemap.js takes that for a failed basemap (Carto after 8 s)
    map = L.map('map', { scrollWheelZoom: false }).fitBounds(L.latLngBounds(F.map(f => [f.lat, f.lon])).pad(0.15), { maxZoom: 17 }); try { window.sparrowBasemap(map, { maxZoom: 19 }); } catch (e) {}
    const q = F.map(f => [f.lat, f.lon]), line = L.polyline(q, { color: '#8ab8ff', weight: 4 }).addTo(map); const s = D.at(R, R.stopAt || R.t0);
    if (s) L.circle([s.lat, s.lon], { radius: s.acc || 5, color: '#ff6b60', weight: 2 }).addTo(map).bindTooltip(R.stopAt ? 'Stopped here' : 'Recording started');
    dot = L.circleMarker(q[0], { radius: 7, color: '#fff', fillColor: '#3b82f6', fillOpacity: 1 }).addTo(map); map.fitBounds(line.getBounds().pad(0.15), { maxZoom: 17 });
  }

  // ---------- transcript ----------
  const keep = () => { clearTimeout(saveT); const ev = R.ev; saveT = setTimeout(() => C.saveMeta(ev.id, ev.meta), 500); };
  function words() {
    const W = R.ev.meta.words; $('trbox').hidden = !W; $('words').textContent = W ? 'Write the transcript again' : 'Write the transcript'; $('words').disabled = !R.parts.length; if (!W) return;
    const n = Math.max(1, ...W.map(w => w.s + 1)), N = $('names'), T = $('tr'); N.textContent = T.textContent = '';
    for (let s = 0; s < n; s++) { const i = el('input'); i.type = 'text'; i.style.width = '170px'; i.value = name(s); i.setAttribute('aria-label', 'Name of speaker ' + (s + 1)); i.onchange = () => { (R.ev.meta.who = R.ev.meta.who || {})[s] = i.value.trim().slice(0, 40); keep(); words(); draw(); }; N.append(i); }
    W.forEach((w, k) => { const d = el('div', 'w s' + w.s), b = el('button', '', name(w.s)), t = el('textarea'); t.rows = 1; t.value = w.text; t.setAttribute('aria-label', 'Said at ' + clock(w.t));
      b.onclick = () => { w.s = (w.s + 1) % Math.min(4, n + 1); R.ev.meta.edited = true; keep(); words(); draw(); }; t.onfocus = () => jump(w.t); t.onchange = () => { w.text = t.value.trim(); R.ev.meta.edited = true; if (!w.text) { W.splice(k, 1); words(); } keep(); draw(); }; d.append(b, t); T.append(d); });
  }
  $('words').onclick = async () => {
    if (R.ev.meta.edited && !confirm('This replaces the transcript and your corrections. Go on?')) return; const me = R; $('words').disabled = true; busy('Getting the sound…');
    try { const { pcm, t0 } = await D.pcm(R), w = new Worker('/static/stop-words.js?v=1', { type: 'module' });
      const out = await new Promise((ok, no) => { w.onerror = e => no(new Error(e.message || 'the speech reader did not start')); w.onmessage = ({ data: m }) => { if (m.error) no(new Error(m.error)); else if (m.words) ok(m.words); else if (m.load) busy('Getting the speech reader (once, 75 MB): ' + Math.round(m.pct || 0) + '%'); else busy('Listening: part ' + m.done + ' of ' + m.of + '. Everything stays on this phone.'); }; w.postMessage({ pcm, model: me.model }, [pcm.buffer]); }).finally(() => w.terminate());
      me.ev.meta.words = out.map(x => ({ t: Math.round(t0 + x.a * 1000), d: Math.round((x.b - x.a) * 1000), s: x.s, text: x.text })); me.ev.meta.edited = false; await C.saveMeta(me.ev.id, me.ev.meta); if (R === me) { words(); draw(); $('trbox').scrollIntoView({ behavior: 'smooth' }); busy(out.length ? '' : 'No speech was found.'); }
    } catch (e) { busy('The transcript did not work: ' + e.message); } $('words').disabled = false; setTimeout(busy, 6000);
  };
  for (const [id, k] of [['ttl', 'title'], ['notes', 'notes']]) $(id).oninput = () => { R.ev.meta[k] = $(id).value; if (k === 'title') $('title').textContent = $(id).value || 'Traffic stop'; keep(); };

  $('packet').onclick = async () => { const me = R; $('packet').disabled = true; busy('Packing the originals…'); try { const z = await D.packet(me); me.packet = z; save(z, 'stop-' + new Date(me.t0).toISOString().slice(0, 16).replace(/[:T]/g, '-') + '-court-packet.zip'); busy('Saved. Keep the zip as it is: opening it is fine, changing it is not.'); } catch (e) { busy('Could not make the packet: ' + e.message); } $('packet').disabled = false; setTimeout(busy, 7000); };
  $('share').onclick = () => { P.pause(); show('edit'); window.StopEdit.open($('edit'), R, { save, busy, back: () => show('one') }); };

  function delsay() { const d = R.ev.del_at; $('del').textContent = d ? 'Keep it after all' : 'Delete this recording'; $('delsay').textContent = d ? 'Will be deleted ' + day(d * 1000) + '.' : ''; }
  $('del').onclick = async () => { const ev = R.ev;
    try { if (ev.del_at) { await C.remove(ev, true); ev.del_at = 0; return delsay(); }
      if (!confirm(ev.reg ? 'Delete this recording? It stays for 72 more hours so nobody can make you erase it on the spot. You can change your mind until then.' : 'Delete this recording? It was never sent, so it is gone at once.')) return;
      const r = await C.remove(ev); if (r.now) { location.hash = ''; return; } ev.del_at = r.del_at; delsay(); } catch (e) { $('delsay').textContent = 'That did not work: ' + e.message; } };

  $('rec').onclick = async () => { const ev = await window.StopRec.start(); if (ev) location.hash = ev.id; };
  $('two').onclick = async () => { $('twosay').textContent = 'Testing…'; $('twosay').textContent = await window.StopRec.testTwo(); };
  $('back').onclick = () => { location.hash = ''; };
  $('showcode').onclick = async () => { $('code').textContent = await C.code(); };
  $('usecode').onclick = async () => { try { await C.useCode($('incode').value); $('codesay').textContent = 'Done. Your recordings are listed above.'; $('incode').value = ''; list(); } catch (e) { $('codesay').textContent = e.message; } };
  C.onUpload(() => { if (!R && !$('list').hidden && !window.StopRec.active()) { clearTimeout(list.t); list.t = setTimeout(list, 800); } });
  const route = () => { window.StopEdit.close(); const id = location.hash.slice(1); return id ? open(id) : list(); };
  addEventListener('hashchange', route); route(); C.Log.start(); C.kick();
  if (new URLSearchParams(location.search).get('go')) { history.replaceState(0, '', '/stop'); $('rec').click(); }
  window.StopPage = { get R() { return R; }, get P() { return P; } };
})();
