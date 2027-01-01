/* Stop Recorder: reading a sealed recording back. Loads and checks every piece, works out the timeline,
 * plays all tracks in step, and builds the court packet. No page code here; /stop and the editor use it. */
(function () {
  'use strict';
  const C = window.StopCore, dec = new TextDecoder(), enc = new TextEncoder();
  const MPH = 2.23694, D = Math.PI / 180;
  const dist = (a, b) => { const x = (b.lon - a.lon) * D * Math.cos((a.lat + b.lat) / 2 * D), y = (b.lat - a.lat) * D; return Math.hypot(x, y) * 6371008.8; };
  const clock = t => new Date(t).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit', second: '2-digit' });
  const utc = t => new Date(t).toISOString().replace('T', ' ').replace(/\.\d+Z$/, ' UTC');
  const gap = ms => { const s = Math.round(Math.abs(ms) / 1000), m = Math.floor(s / 60); return m ? m + ' min ' + (s % 60) + ' s' : s + ' s'; };

  async function load(ev, step) {
    const log = await C.links(ev), v = await C.verify(ev, log), R = { ev, log, v, fixes: [], motion: [], marks: [], parts: [], bad: [] };
    const tracks = {}; let n = 0;
    for (const l of log.links) {
      step && step(++n, log.links.length);
      let p; try { p = await C.read(ev, l); } catch (e) { R.bad.push(l.seq); R.v.ok = false; R.v.why = R.v.why || e.message; continue; }
      if (l.track === 'gps' || l.track === 'marks') for (const s of dec.decode(p).split('\n')) { if (!s) continue; const o = JSON.parse(s);
        if (l.track === 'marks') R.marks.push(o); else { R.fixes.push(...o.fixes); R.motion.push(...o.motion); } }
      (tracks[l.track] = tracks[l.track] || { track: l.track, blobs: [], t0: l.t0, t1: l.t1 }).blobs.push(new Blob([p])); tracks[l.track].t1 = Math.max(tracks[l.track].t1, l.t1);
    }
    R.fixes.sort((a, b) => a.t - b.t); R.tracks = Object.values(tracks);
    for (const t of R.tracks) { if (t.track === 'gps' || t.track === 'marks') continue;
      const m = R.marks.find(m => m.type === 'part' && m.track === t.track) || {};
      t.mime = (m.mime || 'video/mp4').split(';')[0]; t.cam = m.cam || t.track.replace(/-\d+$/, ''); t.t0 = m.t0 || t.t0; t.ext = (/webm/.test(t.mime) ? 'webm' : t.cam === 'audio' ? 'm4a' : 'mp4');
      t.blob = new Blob(t.blobs, { type: t.mime }); R.parts.push(t); }
    for (const p of R.parts) p.until = Math.min(Infinity, ...R.parts.filter(q => q.cam === p.cam && q.t0 > p.t0).map(q => q.t0));   // overlapping runs of one camera: the newer one wins
    const s = R.marks.find(m => m.type === 'start'); R.t0 = (s && s.t) || ev.t; if (s && s.how === 'confirmed') ev.kind = 'watch';
    R.t1 = Math.max(R.t0 + 1000, ...R.parts.map(p => p.t1), ...R.marks.filter(m => m.type !== 'sealed' && m.type !== 'clock').map(m => m.t));
    const c = R.marks.find(m => m.type === 'clock'); R.skew = c ? c.server_ms - c.phone_ms : null; R.skewErr = c ? Math.ceil(c.rtt / 2) : null;
    speeds(R); R.timeline = timeline(R); return R;
  }

  /* Two separate measures of speed. `spd` is what the phone's GPS chip reported (it measures Doppler, and the
   * browser gives no error for it). `v2` is distance over time between positions at least 3 s apart, with the
   * worst case its own position error allows. Neither is a certified speed meter, and the packet says so. */
  function speeds(R) {
    const F = R.fixes; let j = 0;
    for (let i = 0; i < F.length; i++) { const f = F[i]; while (j < i && f.t - F[j + 1].t >= 3000) j++; const a = F[j], dt = (f.t - a.t) / 1000;
      if (dt >= 2.5 && dt < 10) { f.v2 = dist(a, f) / dt; f.e2 = Math.hypot(a.acc || 0, f.acc || 0) / dt; } f.v = f.spd != null ? f.spd : f.v2; }
  }
  const at = (R, t) => { const F = R.fixes; let a = 0, b = F.length - 1; if (b < 0 || t < F[0].t) return null; while (a < b) { const m = (a + b + 1) >> 1; if (F[m].t <= t) a = m; else b = m - 1; } return t - F[a].t < 8000 ? F[a] : null; };

  function timeline(R) {
    const L = [], add = (t, kind, text, x) => L.push(Object.assign({ t, kind, text }, x));
    const mph = f => f && f.v != null ? ' (' + Math.round(f.v * MPH) + ' mph)' : '';
    if (R.fixes.length && R.fixes[0].t < R.t0 - 2000) add(R.fixes[0].t, 'log', 'Speed log begins, ' + gap(R.t0 - R.fixes[0].t) + ' before recording');
    add(R.t0, 'rec', (R.ev.kind === 'watch' ? 'Saved video begins' : 'Recording started') + mph(at(R, R.t0)));
    let moving = false, still = 0, stopped = null;
    for (const f of R.fixes) { if (f.v == null) continue;
      if (f.v > 3) { if (stopped) add(f.t, 'go', 'Vehicle moving again after ' + gap(f.t - stopped)); moving = true; still = 0; stopped = null; }
      else if (f.v < 1 && moving) { still = still || f.t; if (f.t - still >= 5000) { add(still, 'stop', 'Vehicle stopped'); R.stopAt = R.stopAt || still; stopped = still; moving = false; } }
      else if (f.v >= 1) still = 0; }
    if (stopped) moving = false;
    for (const m of R.marks) {
      if (m.type === 'lights') add(m.t, 'lights', 'Possible police lights in view' + mph(at(R, m.t)));
      else if (m.type === 'tap') add(m.t, 'mark', m.label || 'Marked');
      else if (m.type === 'police') add(m.t, 'police', m.label || 'Police vehicle came into view');
      else if (m.type === 'police-gone') add(m.t, 'police', m.label || 'Police vehicle left view' + (m.after != null ? ', after ' + gap(m.after) : ''));
      else if (m.type === 'sealed') add(m.t, 'note', 'The map confirmed it was police; the video was taken from this camera\u2019s own buffer and sealed');
      else if (m.type === 'app-hidden') add(m.t, 'note', 'The phone left the recorder; cameras may pause');
      else if (m.type === 'app-back') add(m.t, 'note', 'Back in the recorder');
      else if (m.type === 'switch') add(m.t, 'note', 'Switched to the ' + m.to + ' camera');
      else if (m.type === 'camera-lost') add(m.t, 'note', 'The ' + m.cam + ' camera stopped');
      else if (m.type === 'problem') add(m.t, 'note', 'Problem: ' + m.what);
      else if (m.type === 'end') add(m.t, 'rec', R.ev.kind === 'watch' ? 'Saved video ends' : 'Recording ended'); }
    const base = R.stopAt || R.t0, T = (R.ev.meta && R.ev.meta.words) || [], who = (R.ev.meta && R.ev.meta.who) || {};
    T.forEach((w, i) => { const name = who[w.s] || 'Speaker ' + (w.s + 1), q = /\?\s*$/.test(w.text);
      if (i === 0) add(w.t, 'say', 'First words heard (' + name + ')');
      if (q) add(w.t, 'ask', name + ': “' + w.text + '” ', { after: w.t - base }); });
    R.base = base; return L.sort((a, b) => a.t - b.t);
  }

  /* All tracks in step with one clock. Used for watching AND for making the video to share. */
  class Player {
    constructor(R, make) { this.R = R; this.T = R.t0; this.on = false; this.fn = [];
      this.parts = R.parts.map(p => { const e = make ? make(p) : document.createElement(p.cam === 'audio' ? 'audio' : 'video'); e.preload = 'auto'; e.playsInline = true; e.src = URL.createObjectURL(p.blob); return { p, e, ok: false }; });
      const snd = this.parts.some(x => x.p.cam === 'audio'); this.parts.forEach(x => { x.e.muted = snd && x.p.cam !== 'audio'; });
      this.ready = Promise.all(this.parts.map(x => new Promise(ok => { const done = () => { x.ok = true; ok(); };
        x.e.onerror = () => { x.err = true; ok(); }; setTimeout(ok, 8000);
        x.e.onloadedmetadata = () => { if (isFinite(x.e.duration)) return done();      // recorder files carry no length: ask once for the end
          x.e.ondurationchange = () => { if (isFinite(x.e.duration)) { x.e.ondurationchange = null; x.e.currentTime = 0; done(); } }; x.e.currentTime = 1e7; }; }))).then(() => this.seek(this.T)); }
    live(x) { return this.T >= x.p.t0 && this.T < x.p.until && this.T < x.p.t0 + (isFinite(x.e.duration) && x.e.duration ? x.e.duration * 1000 : x.p.t1 - x.p.t0); }
    cam(c) { return this.parts.find(x => x.p.cam === c && !x.err && this.live(x)); }
    seek(t) { this.T = Math.max(this.R.t0, Math.min(this.R.t1, t)); for (const x of this.parts) if (!x.err && this.live(x)) x.e.currentTime = (this.T - x.p.t0) / 1000; this.emit(); }
    play() { if (this.on) return; if (this.T >= this.R.t1 - 200) this.seek(this.R.t0); this.on = true; this.last = performance.now(); this.step(); this.emit(); }
    pause() { this.on = false; clearTimeout(this.tm); this.parts.forEach(x => x.e.pause()); this.emit(); }
    step() { if (!this.on) return; const n = performance.now(); this.T += Math.min(1000, n - this.last); this.last = n;
      const a = this.parts.find(x => !x.e.muted && !x.err && this.live(x));
      if (a && !a.e.paused && a.e.readyState > 2) { const m = a.p.t0 + a.e.currentTime * 1000; if (Math.abs(m - this.T) < 1500) this.T = m; }      // sound leads, pictures follow
      for (const x of this.parts) { if (x.err) continue; if (!this.live(x)) { if (!x.e.paused) x.e.pause(); continue; } const want = (this.T - x.p.t0) / 1000;
        if (Math.abs(x.e.currentTime - want) > 0.25 && !x.e.seeking) x.e.currentTime = want; if (x.e.paused) x.e.play().catch(() => {}); }
      if (this.T >= (this.end || this.R.t1)) { this.pause(); this.onend && this.onend(); return; }
      this.emit(); this.tm = setTimeout(() => this.step(), 50); }
    emit() { this.fn.forEach(f => f(this.T, this.on)); }
    free() { this.pause(); this.parts.forEach(x => { URL.revokeObjectURL(x.e.src); x.e.removeAttribute('src'); x.e.load(); }); }
  }

  async function pcm(R) {                // the sound as 16 kHz mono, for the transcript
    let P = R.parts.filter(x => x.cam === 'audio'); if (!P.length) P = R.parts.filter(x => x.cam === 'rear' || x.cam === 'fixed');
    if (!P.length) throw new Error('This recording has no sound.');
    P.sort((a, b) => a.t0 - b.t0); const t0 = P[0].t0, o = new Float32Array(Math.ceil((Math.max(...P.map(p => p.t1)) - t0 + 3000) * 16)); let heard = 0;
    for (const p of P) {                 // every run at its own place on the clock, so the words keep their times
      const ac = new OfflineAudioContext(1, 16000, 16000); let b; try { b = await ac.decodeAudioData(await p.blob.arrayBuffer()); } catch (e) { continue; }
      heard++; const at = Math.round((p.t0 - t0) * 16), n = Math.min(b.length, o.length - at, p.until === Infinity ? 1e12 : Math.round((p.until - p.t0) * 16));
      for (let c = 0; c < b.numberOfChannels; c++) { const d = b.getChannelData(c); for (let i = 0; i < n; i++) o[at + i] += d[i] / b.numberOfChannels; } }
    if (!heard) throw new Error('This recording has no sound.');
    return { pcm: o, t0 };
  }

  // ---------- files ----------
  const TB = (() => { const t = new Uint32Array(256); for (let n = 0; n < 256; n++) { let c = n; for (let k = 0; k < 8; k++) c = c & 1 ? 0xEDB88320 ^ (c >>> 1) : c >>> 1; t[n] = c >>> 0; } return t; })();
  async function zip(files) {             // stored, not compressed: video does not shrink, and the files stay byte-identical
    const out = [], dir = []; let off = 0; const d = new Date(), dt = ((d.getFullYear() - 1980) << 9 | (d.getMonth() + 1) << 5 | d.getDate()), tm = (d.getHours() << 11 | d.getMinutes() << 5 | d.getSeconds() >> 1);
    for (const f of files) { const b = f.data instanceof Blob ? f.data : new Blob([f.data]); let c = ~0;
      for (let o = 0; o < b.size; o += 4194304) { const u = new Uint8Array(await b.slice(o, o + 4194304).arrayBuffer()); for (let i = 0; i < u.length; i++) c = TB[(c ^ u[i]) & 255] ^ (c >>> 8); }
      const nm = enc.encode(f.name), h = v => { const x = new DataView(new ArrayBuffer(v.reduce((a, q) => a + q[0], 0))); let p = 0; for (const [s, n] of v) { s === 2 ? x.setUint16(p, n, true) : x.setUint32(p, n >>> 0, true); p += s; } return new Uint8Array(x.buffer); };
      const core = [[2, 20], [2, 0x800], [2, 0], [2, tm], [2, dt], [4, ~c], [4, b.size], [4, b.size], [2, nm.length], [2, 0]];
      out.push(h([[4, 0x04034b50], ...core]), nm, b); dir.push(h([[4, 0x02014b50], [2, 20], ...core, [2, 0], [2, 0], [2, 0], [4, 0], [4, off]]), nm); off += 30 + nm.length + b.size; }
    const n = dir.reduce((a, x) => a + x.length, 0), e = new DataView(new ArrayBuffer(22)); e.setUint32(0, 0x06054b50, true); e.setUint16(8, files.length, true); e.setUint16(10, files.length, true); e.setUint32(12, n, true); e.setUint32(16, off, true);
    return new Blob([...out, ...dir, e.buffer], { type: 'application/zip' });
  }

  /* A small PDF: text, lines and the speed chart. Letter paper, built-in Helvetica. */
  class Pdf {
    constructor() { this.pages = []; this.add(); }
    add() { this.c = []; this.pages.push(this.c); this.y = 740; }
    esc(s) { return String(s).replace(/[“”]/g, '"').replace(/[‘’]/g, "'").replace(/[–—]/g, '-').replace(/±/g, '\xb1').replace(/[^\x20-\x7e\xa0-\xff]/g, '?').replace(/[\\()]/g, '\\$&'); }
    wide(s, z, b) { Pdf.m = Pdf.m || document.createElement('canvas').getContext('2d'); Pdf.m.font = (b ? 'bold ' : '') + z + 'px Helvetica,Arial'; return Pdf.m.measureText(s).width; }
    text(s, o) { o = Object.assign({ z: 10, x: 54, w: 504, b: 0, g: 0 }, o); const L = [];
      for (const para of String(s).split('\n')) { let line = ''; for (let w of para.split(' ')) { while (this.wide(w, o.z, o.b) > o.w) { let k = w.length - 1; while (this.wide(w.slice(0, k), o.z, o.b) > o.w) k--; if (line) { L.push(line); line = ''; } L.push(w.slice(0, k)); w = w.slice(k); } const n = line ? line + ' ' + w : w; if (this.wide(n, o.z, o.b) > o.w) { L.push(line); line = w; } else line = n; } L.push(line); }
      if (o.at != null) this.y = o.at; for (const l of L) { if (this.y < 54) this.add(); this.c.push(`BT /F${o.b ? 2 : 1} ${o.z} Tf ${o.g} g ${o.x} ${this.y.toFixed(1)} Td (${this.esc(l)}) Tj ET`); this.y -= o.z * 1.35; } return this; }
    row(a, b) { if (this.y < 80) this.add(); const y = this.y; this.text(a, { w: 150, b: 1 }); const y1 = this.y; this.text(b, { x: 210, w: 348, at: y }); this.y = Math.min(y1, this.y) - 2; }
    line(p, g, w) { this.c.push(`${g} G ${w} w ` + p.map((q, i) => q[0].toFixed(1) + ' ' + q[1].toFixed(1) + (i ? ' l' : ' m')).join(' ') + ' S'); }
    blob() { const o = ['<</Type/Catalog/Pages 2 0 R>>', '', '<</Type/Font/Subtype/Type1/BaseFont/Helvetica/Encoding/WinAnsiEncoding>>', '<</Type/Font/Subtype/Type1/BaseFont/Helvetica-Bold/Encoding/WinAnsiEncoding>>'], K = [];
      this.pages.forEach((c, i) => { c.push(`BT /F1 8 Tf .4 g 54 32 Td (Page ${i + 1} of ${this.pages.length}) Tj ET`); const s = c.join('\n'); K.push(o.length + 1 + ' 0 R'); o.push(`<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Resources<</Font<</F1 3 0 R/F2 4 0 R>>>>/Contents ${o.length + 2} 0 R>>`, `<</Length ${s.length}>>stream\n${s}\nendstream`); });
      o[1] = `<</Type/Pages/Kids[${K.join(' ')}]/Count ${K.length}>>`; let s = '%PDF-1.4\n'; const x = []; o.forEach((b, i) => { x.push(s.length); s += `${i + 1} 0 obj\n${b}\nendobj\n`; }); const p = s.length;
      s += `xref\n0 ${o.length + 1}\n0000000000 65535 f \n` + x.map(n => String(n).padStart(10, '0') + ' 00000 n \n').join('') + `trailer<</Size ${o.length + 1}/Root 1 0 R>>\nstartxref\n${p}\n%%EOF`;
      return new Blob([Uint8Array.from(s, c => c.charCodeAt(0) & 255)], { type: 'application/pdf' }); }
  }

  function speedFacts(R) {
    const pre = R.fixes.filter(f => f.t <= (R.stopAt || R.t0) && f.t > (R.stopAt || R.t0) - 300000), out = {};
    const a = pre.filter(f => f.spd != null).sort((x, y) => y.spd - x.spd)[0], b = pre.filter(f => f.v2 != null).sort((x, y) => y.v2 - x.v2)[0];
    if (a) out.phone = { mph: a.spd * MPH, t: a.t }; if (b) out.pos = { mph: b.v2 * MPH, err: b.e2 * MPH, t: b.t };
    const A = R.fixes.map(f => f.acc).filter(x => x != null).sort((x, y) => x - y); if (A.length) out.acc = { mid: A[A.length >> 1], worst: A[A.length - 1] };
    return out;
  }
  const speedText = s => (s.phone ? 'Highest speed the phone reported in the 5 minutes before the stop: ' + s.phone.mph.toFixed(0) + ' mph at ' + utc(s.phone.t) + '. ' : 'The phone reported no speed of its own. ') + (s.pos ? 'Highest speed worked out from position and time: ' + s.pos.mph.toFixed(0) + ' mph, ±' + Math.ceil(s.pos.err) + ' mph worst case. ' : '') + (s.acc ? 'Position accuracy reported by the phone: typically ' + s.acc.mid.toFixed(0) + ' m, worst ' + s.acc.worst.toFixed(0) + ' m.' : 'No location was recorded.');

  function pdf(R) {
    const P = new Pdf(), m = R.ev.meta || {}, v = R.v;
    P.text('Traffic stop record', { z: 20, b: 1 }); if (m.title) P.text(m.title, { z: 13 }); P.y -= 6;
    P.row('Recorded', utc(R.t0) + ' to ' + utc(R.t1) + ' (' + gap(R.t1 - R.t0) + ')'); P.row('Local time on phone', new Date(R.t0).toString());
    P.row('Clock check', R.skew == null ? 'The phone had no connection, so its clock was not compared.' : 'Phone clock was ' + Math.abs(R.skew) + ' ms ' + (R.skew >= 0 ? 'behind' : 'ahead of') + ' the server (±' + R.skewErr + ' ms).');
    P.row('Recording number', R.ev.id); P.row('Seal', v.ok ? 'Unbroken: all ' + v.n + ' pieces match their fingerprints and the chain.' : 'NOT INTACT: ' + v.why);
    P.row('Server receipts', v.receipts + ' of ' + v.n + (v.receipts ? '. First ' + utc(v.first) + ', last ' + utc(v.last) : '') + (v.checkedReceipts ? '' : ' (this browser could not check their signatures; the included checker can)'));
    P.row('Final fingerprint', v.head); P.row('Speed', speedText(speedFacts(R))); P.y -= 8;
    const F = R.fixes.filter(f => f.v != null && f.t > R.t0 - 900000); if (F.length > 2) { if (P.y < 190) P.add(); const a = F[0].t, z = F[F.length - 1].t, top = Math.max(20, ...F.map(f => f.v * MPH)) * 1.1, X = t => 84 + (t - a) / (z - a || 1) * 474, b = P.y - 120, Y = q => b + q / top * 105;
      P.text('Speed over time (mph). Dark line: phone. Light line: from position.', { b: 1 }); for (const q of [0, .5, 1]) { P.line([[84, b + q * 105], [558, b + q * 105]], .85, .5); P.text(String(Math.round(top * q)), { z: 8, x: 60, at: b + q * 105 - 3 }); }
      const seg = (k, g) => { let s = []; for (const f of F) { if (f[k] == null || (s.length && f.t - s.t > 10000)) { if (s.length > 1) P.line(s, g, 1); s = []; } if (f[k] != null) { s.push([X(f.t), Y(Math.min(top, f[k] * MPH))]); s.t = f.t; } } if (s.length > 1) P.line(s, g, 1); };
      seg('v2', .7); seg('spd', 0); P.line([[X(R.t0), b], [X(R.t0), b + 105]], .4, .7); P.text('recording starts', { z: 7, x: Math.min(500, X(R.t0) + 2), at: b + 98 }); P.text(clock(a), { z: 8, x: 84, at: b - 10 }); P.text(clock(z), { z: 8, x: 510, at: b - 10 }); P.y = b - 30; }
    P.text('Timeline', { z: 14, b: 1 }); P.text('Times are from the phone clock. "After" counts from ' + (R.stopAt ? 'the vehicle stopping.' : 'the start of recording.'), { z: 9, g: .35 }); P.y -= 3;
    for (const e of R.timeline) P.row(clock(e.t) + (e.t >= R.base ? '   +' + gap(e.t - R.base) : ''), e.text);
    if (m.words && m.words.length) { P.y -= 8; P.text('Transcript (machine draft' + (m.edited ? ', corrected by the owner' : '') + ')', { z: 14, b: 1 }); P.text('Made by software on the phone. It is not part of the sealed recording and can contain mistakes. The recording is the evidence.', { z: 9, g: .35 }); P.y -= 3; for (const w of m.words) P.row(clock(w.t) + '  ' + ((m.who || {})[w.s] || 'Speaker ' + (w.s + 1)), w.text); }
    if (m.notes) { P.y -= 8; P.text('Notes by the owner', { z: 14, b: 1 }); P.text(m.notes); }
    return P.blob();
  }

  async function packet(R) {
    const m = R.ev.meta || {}, name = t => t.track + '.' + (t.track === 'gps' || t.track === 'marks' ? 'jsonl' : t.ext);
    const files = R.tracks.map(t => ({ name: 'original/' + name(t), data: new Blob(t.blobs) }));
    const chain = { format: 'sparrow-stop-1', id: R.ev.id, device_key: R.log.pub, server_key: R.log.server_key || null, files: Object.fromEntries(R.tracks.map(t => [t.track, 'original/' + name(t)])),
      links: R.log.links.map(l => ({ seq: l.seq, track: l.track, t0: l.t0, t1: l.t1, sha: l.sha, csha: l.csha, size: l.size, prev: l.prev, head: l.head, sig: l.sig, recv: l.recv || null, receipt: l.receipt || null })) };
    files.push({ name: 'chain.json', data: JSON.stringify(chain, null, 1) });
    files.push({ name: 'gps.csv', data: 'time_utc,lat,lon,accuracy_m,phone_speed_mph,heading_deg,position_speed_mph,position_speed_error_mph\n' + R.fixes.map(f => [new Date(f.t).toISOString(), f.lat, f.lon, f.acc, f.spd == null ? '' : (f.spd * MPH).toFixed(1), f.hdg, f.v2 == null ? '' : (f.v2 * MPH).toFixed(1), f.v2 == null ? '' : (f.e2 * MPH).toFixed(1)].map(x => x == null ? '' : x).join(',')).join('\n') + '\n' });
    if (m.words && m.words.length) files.push({ name: 'transcript.txt', data: 'MACHINE DRAFT' + (m.edited ? ', corrected by the owner' : '') + '. Not part of the sealed recording.\r\n\r\n' + m.words.map(w => utc(w.t) + '  ' + ((m.who || {})[w.s] || 'Speaker ' + (w.s + 1)) + ': ' + w.text).join('\r\n') + '\r\n' });
    files.push({ name: 'timeline.pdf', data: pdf(R) });
    files.push({ name: 'HOW_THIS_WAS_RECORDED.txt', data: how(R).replace(/\n/g, '\r\n') });
    try { files.push({ name: 'check-this-packet.html', data: await (await C.api('/static/stop-check.html')).blob() }); } catch (e) {}
    return zip(files);
  }
  const how = R => `HOW THIS WAS RECORDED

What made it: the Stop Recorder, a web page on map.sparrowmap.com, running on the owner's ${R.ev.kind === 'watch' ? 'fixed camera' : 'phone'}.
${(R.marks.find(m => m.type === 'start') || {}).ua ? 'Browser: ' + R.marks.find(m => m.type === 'start').ua + '\n' : ''}
Cameras: ${[...new Set(R.parts.map(p => p.cam))].join(', ') || 'none'}. Each camera run is its own file in "original". Nothing in those files was edited.

How the seal works:
 1. About every 2 seconds the recorder took the newest piece of each track and computed its SHA-256 fingerprint.
 2. Each fingerprint was joined with the fingerprint of the piece before it, making a chain, and signed with a key
    that was created on the device and cannot be exported from its browser. Changing, removing, adding or reordering any piece breaks the chain.
 3. Each piece was encrypted on the device and sent to the server while recording went on. The server added its own
    signed time to every piece it received (Ed25519). The server cannot open the recordings.

What the seal shows: these files are the same bytes that were sealed, in the same order, and each piece existed no
later than the server time on its receipt. Pieces recorded with no signal have later receipts, or none.
What the seal does not show: it cannot show what was in front of the camera, and the time BEFORE a receipt rests on the
phone's own clock${R.skew == null ? '' : ' (compared with the server during this recording: ' + R.skew + ' ms difference)'}.

Speed: ${speedText(speedFacts(R))}
Two measures are given. "Phone speed" is what the phone's GPS reported; the browser gives no error figure for it. "Position
speed" is distance divided by time between positions at least 3 seconds apart, with the largest error the reported position
accuracy allows. A phone is not a certified speed meter.

Transcript and speaker names: made by software on the device, possibly corrected by the owner. Not sealed. The recording is the evidence.

To check it: open check-this-packet.html in Chrome, Edge, Firefox or Safari and choose this zip file. Nothing is uploaded.
The same check without our code: for each entry in chain.json, take the next (size - 28) bytes of that track's file and
compare their SHA-256 with "sha"; then SHA-256 of "sparrow-stop-1|id|seq|track|t0|t1|sha|csha|size|prev" must equal "head",
and the next entry's "prev" must equal this "head".
`;
  window.StopData = { load, timeline, Player, pcm, packet, pdf, zip, at, dist, clock, utc, gap, speedFacts, speedText, MPH };
})();
