/* Stop Recorder for a FIXED camera (/app): keeps the last half hour of video on this device, and when the map
 * confirms that a car this camera saw was police, seals the minutes before, during and after.
 *
 * The trigger is the map's own answer (`police`: this sighting is on the map as police), never this phone's guess.
 * That answer can come hours after the car has gone, so video that might be needed is held while the sighting is
 * still waiting (`keep`), and ordinary traffic is thrown away. Off until the owner turns it on; sound is a second,
 * separate switch. */
(function () {
  'use strict';
  const C = window.StopCore, T = { SEG: 15000, RECENT: 30 * 60000, GRACE: 15 * 60000, BEFORE: 60000, AFTER: 120000 }, MAX = 1500e6, HOLD = 10 * 24 * 3600e3;
  const pick = l => l.find(m => window.MediaRecorder && MediaRecorder.isTypeSupported(m)) || '';
  const MV = ['video/mp4;codecs=avc1.42E01E', 'video/mp4', 'video/webm;codecs=vp8', 'video/webm'], MA = ['video/mp4;codecs=avc1.42E01E,mp4a.40.2', 'video/mp4', 'video/webm;codecs=vp8,opus', 'video/webm'];
  let W = null, job = Promise.resolve(); const tell = [];
  const opts = () => { try { return JSON.parse(localStorage.getItem('swatch') || '{}'); } catch (e) { return {}; } };
  const set = o => { try { localStorage.setItem('swatch', JSON.stringify(Object.assign(opts(), o))); } catch (e) {} };
  const say = t => tell.forEach(f => f(t));
  const serial = f => (job = job.then(f).catch(e => { say('Saving video: ' + e.message); }));

  // Each segment is a whole file. The next one starts before the last one stops, so nothing falls between them.
  function segment() {
    const w = W; if (!w) return; const old = w.rec, mime = pick(w.mic ? MA : MV);
    let r; try { r = new MediaRecorder(w.rs, { mimeType: mime, videoBitsPerSecond: 1200000, audioBitsPerSecond: 64000 }); } catch (e) { say('This browser cannot record: ' + e.name); return; }
    const t = Date.now(), s = w.stream.getVideoTracks()[0].getSettings(), parts = [];
    r.ondataavailable = e => { if (e.data && e.data.size) parts.push(e.data); };
    r.onstop = () => { const t1 = Date.now(), b = new Blob(parts, { type: mime }); if (!b.size) return; serial(async () => {
      const d = await b.arrayBuffer(); await C.put('ring', { t, t1, mime: r.mimeType || mime, w: s.width || 0, h: s.height || 0, sound: !!w.mic, size: b.size, sha: await C.sha(d), data: b }); await settle(); }); };
    r.onstart = () => { if (old && old.state !== 'inactive') old.stop(); };
    w.rec = r; r.start(); clearTimeout(w.tm); w.tm = setTimeout(segment, T.SEG);
  }
  async function start(stream) {
    if (W || !opts().on || !stream) return; W = { stream, rs: stream }; const w = W;
    if (opts().sound) { try { w.mic = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: false, noiseSuppression: false } }); w.rs = new MediaStream(stream.getVideoTracks().concat(w.mic.getAudioTracks())); } catch (e) { say('No sound: the microphone is not allowed.'); } }
    if (W === w) segment(); else if (w.mic) w.mic.getTracks().forEach(t => t.stop());
  }
  function stop() { const w = W; W = null; if (!w) return; clearTimeout(w.tm); if (w.rec && w.rec.state !== 'inactive') w.rec.stop(); if (w.mic) w.mic.getTracks().forEach(t => t.stop()); }

  const cands = async () => (await C.get('kv', 'watch')) || [];
  const store = l => C.put('kv', l, 'watch');
  /* A crop was sent: this id, seen from a to b. Nothing here says "police"; the map will. */
  const sent = (id, a, b) => { if (opts().on) serial(async () => { const l = await cands(); l.push({ id, a, b, at: Date.now() }); await store(l); }); };
  /* The map's answer for what is still waiting. `keep` null = no usable answer, so nothing may be dropped. */
  const answer = (want, keep) => serial(async () => {
    const l = await cands(), W2 = new Set((want || []).map(String)), K = keep && new Set(keep.map(String)), now = Date.now(); if (!l.length) return;
    const asked = new Set(l.filter(c => !c.yes).map(c => c.id).slice(-300));
    for (const c of l) { if (W2.has(String(c.id))) c.yes = true; else if (K && asked.has(c.id)) c.keep = K.has(String(c.id)); }
    await store(l.filter(c => c.yes || now - c.at < T.GRACE || (now - c.at < HOLD && (c.keep || !K || !asked.has(c.id))))); await settle();
  });
  const wait = async () => (await cands()).filter(c => !c.yes).map(c => c.id).slice(-300);

  /* Save what is confirmed and complete, then drop what nobody can need any more. */
  async function settle() {
    let l = await cands(); const now = Date.now();
    const yes = l.filter(c => c.yes).sort((x, y) => x.a - y.a);
    while (yes.length) {
      const g = [yes.shift()]; let b = g[0].b; while (yes.length && yes[0].a - T.BEFORE < b + T.AFTER) { g.push(yes.shift()); b = Math.max(b, g[g.length - 1].b); }
      if (W && now < b + T.AFTER + T.SEG) continue;                                   // the minutes after are still being filmed
      await save(g, g[0].a, b); const ids = new Set(g.map(c => c.id)); l = l.filter(c => !ids.has(c.id)); await store(l);
    }
    const need = s => s.t1 > now - T.RECENT || l.some(c => s.t1 > c.a - T.BEFORE && s.t < c.b + T.AFTER);
    let left = 0; for (const s of (await C.all('ring')).reverse()) { if (need(s) && (left += s.size) <= MAX) continue; await C.del('ring', s.t); }
  }
  async function save(g, a, b) {
    const S = (await C.all('ring', IDBKeyRange.bound(a - T.RECENT, b + T.AFTER))).filter(s => s.t1 > a - T.BEFORE && s.t < b + T.AFTER); if (!S.length) return say('Police were confirmed, but that video was no longer on this device.');
    const ev = await C.create({ kind: 'watch', t: S[0].t, meta: { title: 'Police at your camera' } }), m = (type, t, x) => C.seal(ev, 'marks', t, t, JSON.stringify(Object.assign({ t, type }, x)) + '\n');
    m('start', S[0].t, { how: 'confirmed' });
    S.forEach((s, i) => { const track = 'fixed-' + (i + 1); m('part', s.t, { track, cam: 'fixed', mime: s.mime, t0: s.t, w: s.w, h: s.h, sha: s.sha, sound: s.sound }); C.seal(ev, track, s.t, s.t1, s.data); });
    for (const c of g) { m('police', c.a, { id: c.id }); m('police-gone', c.b, { id: c.id, after: c.b - c.a }); }
    m('end', S[S.length - 1].t1);
    try { const x = Date.now(), r = await (await C.api('/api/stops/time', { ms: 8000, cache: 'no-store' })).json(), y = Date.now(); m('clock', y, { server_ms: r.ms, phone_ms: Math.round((x + y) / 2), rtt: y - x }); } catch (e) {}
    await m('sealed', Date.now(), {}); await C.close(ev); say('Police confirmed: video saved and sealed. See Saved stops.'); return ev;
  }

  /* The switches on the camera page. Only drawn where the server has the recorder turned on. */
  async function panel(box, stream) {
    try { await C.api('/api/stops/time', { ms: 8000 }); } catch (e) { return; }
    const row = (k, label, note) => { const l = document.createElement('label'), i = document.createElement('input'), s = document.createElement('span'), n = document.createElement('small'); i.type = 'checkbox'; i.checked = !!opts()[k]; i.id = 'sw-' + k; s.textContent = label; n.textContent = note; n.style.cssText = 'display:block;opacity:.75'; s.append(n); l.style.cssText = 'display:flex;gap:12px;align-items:flex-start;margin:12px 0;min-height:44px'; i.style.cssText = 'width:22px;height:22px;flex:none'; l.append(i, s); i.onchange = () => { set({ [k]: i.checked }); stop(); start(stream()); }; box.append(l); };
    row('on', 'Save video when police are confirmed', 'Keeps the last 30 minutes on this device. When the map confirms a police vehicle this camera saw, the minute before, the visit and two minutes after are sealed, encrypted and backed up. Only you can open them.');
    row('sound', 'With sound', 'Off by default. Recording people talking without their knowledge is against the law in many places, even on your own property. Put up a sign, or leave this off.');
    const p = document.createElement('p'), a = document.createElement('a'); a.href = '/stop'; a.textContent = 'Saved stops'; p.setAttribute('role', 'status'); tell.push(t => { p.textContent = t; }); box.append(a, p);
  }
  setInterval(() => serial(settle), 60000);
  window.StopWatch = { start, stop, sent, answer, wait, panel, opts, set, settle: () => serial(settle), T };
})();
