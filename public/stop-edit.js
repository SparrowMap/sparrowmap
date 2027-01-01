/* Make a video to share from a sealed recording. Always a NEW file: the sealed original is never touched.
 * Everything happens on the phone. Posting to Police Encounters is a separate, deliberate step. */
(function () {
  'use strict';
  const C = window.StopCore, D = window.StopData, MPH = D.MPH, { gap, clock } = D;
  const el = (t, c, x) => { const e = document.createElement(t); if (c) e.className = c; if (x != null) e.textContent = x; return e; };
  const SIZE = { tall: [1080, 1920, 'Tall: TikTok, Reels, Shorts'], wide: [1920, 1080, 'Wide: YouTube'], square: [1080, 1080, 'Square'] };
  const CSS = `#edit .stage{position:relative;background:#000;border-radius:12px;overflow:hidden;display:flex;justify-content:center}#edit canvas{max-width:100%;max-height:62vh;display:block;touch-action:none}
#edit fieldset{border:1px solid var(--line);border-radius:12px;margin:14px 0;padding:10px 14px}#edit legend{font-weight:700;padding:0 6px}#edit label.c{display:flex;gap:10px;align-items:center;min-height:42px;margin:0}#edit input[type=checkbox]{width:22px;height:22px;flex:none}
#edit .mute{max-height:240px;overflow:auto}`;
  let S = null;

  // ---------- where each camera goes ----------
  function plan(o, cams) {
    const [W, H] = SIZE[o.shape], t = o.shape === 'tall', two = cams.length === 2 && (o.cams === 'both' || o.cams === 'pip'), out = [], top = t ? 200 : 110, low = t ? 1480 : H - 190;
    const pick = two ? cams : [cams.find(c => c.cam === o.cams) || cams[0]].filter(Boolean);
    if (two && o.cams === 'both') { const stack = cams.every(c => c.w >= c.h) ? o.shape !== 'wide' : false; cams.forEach((c, i) => out.push(stack ? { c, x: 0, y: top + i * (low - top + 12) / 2, w: W, h: (low - top - 12) / 2 } : { c, x: i * (W + 10) / 2, y: top, w: (W - 10) / 2, h: low - top })); }
    else if (pick[0]) { out.push(pick[0].w < pick[0].h === (W < H) || o.shape === 'square' ? { c: pick[0], x: 0, y: 0, w: W, h: H } : { c: pick[0], x: 0, y: top, w: W, h: low - top }); if (two) { const w = W * (t ? 0.36 : 0.26); out.push({ c: cams[1], x: W - w - 24, y: top + 10, w, h: w * cams[1].h / cams[1].w, pip: true }); } }
    for (const r of out) { const k = Math.min(r.w / r.c.w, r.h / r.c.h), w = r.c.w * k, h = r.c.h * k; r.v = { x: r.x + (r.w - w) / 2, y: r.y + (r.h - h) / 2, w, h }; }
    return { W, H, out, low };
  }

  // ---------- what gets covered ----------
  function boxes(track, ms) {
    const L = [], M = S.find[track];
    if (M) for (const q of M.things) { if (S.show.has(q.id) || !(q.k === 'face' ? S.o.hide : S.o.cars)) continue; const a = q.at, gapMs = q.k === 'face' ? 700 : 1300; let i = -1; while (i + 1 < a.length && a[i + 1].t <= ms) i++;
      const p = a[i], n = a[i + 1]; if (!p && !(n && n.t - ms < gapMs)) continue; if (p && !n && ms - p.t > gapMs) continue;
      const u = p || n, v = n && p && n.t - p.t < 4000 ? n : u, k = v === u ? 0 : (ms - u.t) / (v.t - u.t), m = f => u[f] + (v[f] - u[f]) * k, pad = 0.18 + (v === u ? 0.12 : 0) + Math.min(0.5, Math.abs(v.x - u.x) / (u.w || 1) * 0.5);
      if (q.k === 'face') L.push({ x: m('x') - m('w') * pad, y: m('y') - m('h') * pad, w: m('w') * (1 + 2 * pad), h: m('h') * (1 + 2 * pad), q }); else L.push({ x: m('x') - m('w') * 0.04, y: m('y') + m('h') * 0.3, w: m('w') * 1.08, h: m('h') * 0.74, q }); }
    for (const b of S.hand) if (b.track === track && ms >= b.a && ms <= b.b) L.push(Object.assign({ hand: b }, b.r));
    return L;
  }
  const tiny = document.createElement('canvas'), tg = tiny.getContext('2d');
  function cover(g, e, r, b) {            // averaged down to a few blocks: the detail is gone, not hidden
    const V = e.videoWidth, H = e.videoHeight, x = Math.max(0, b.x), y = Math.max(0, b.y), w = Math.min(1, b.x + b.w) - x, h = Math.min(1, b.y + b.h) - y; if (w <= 0 || h <= 0) return;
    let cw = Math.max(1, Math.min(64, Math.round(w * V / 2))), ch = Math.max(1, Math.min(64, Math.round(h * H / 2))); tiny.width = 64; tiny.height = 64; tg.imageSmoothingEnabled = true; tg.drawImage(e, x * V, y * H, w * V, h * H, 0, 0, cw, ch);
    const fw = w > h * 2 ? 8 : 5, fh = h > w * 2 ? 8 : 5; while (cw > fw || ch > fh) { const nw = Math.max(fw, cw >> 1), nh = Math.max(fh, ch >> 1); const q = Math.min(cw, nw), z = Math.min(ch, nh); tg.globalCompositeOperation = 'copy'; tg.drawImage(tiny, 0, 0, cw, ch, 0, 0, q, z); tg.globalCompositeOperation = 'source-over'; cw = q; ch = z; }
    g.save(); g.imageSmoothingEnabled = false; g.drawImage(tiny, 0, 0, cw, ch, r.v.x + x * r.v.w, r.v.y + y * r.v.h, w * r.v.w, h * r.v.h); g.restore();
  }

  function pill(g, s, x, y, z, o) { o = o || {}; g.font = (o.w || 700) + ' ' + z + 'px system-ui,sans-serif'; const w = g.measureText(s).width, X = o.right ? x - w - z * 0.9 : x; g.fillStyle = o.bg || '#000b'; g.beginPath(); g.roundRect ? g.roundRect(X, y, w + z * 0.9, z * 1.6, z * 0.35) : g.rect(X, y, w + z * 0.9, z * 1.6); g.fill(); g.fillStyle = o.c || '#fff'; g.textBaseline = 'middle'; g.fillText(s, X + z * 0.45, y + z * 0.84); return w + z * 0.9; }
  function wrap(g, s, w) { const L = []; let l = ''; for (const q of s.split(' ')) { const n = l ? l + ' ' + q : q; if (l && g.measureText(n).width > w) { L.push(l); l = q; } else l = n; } L.push(l); return L; }
  function paint(T, edit) {
    const R = S.R, o = S.o, g = S.g, P = plan(o, S.cams), { W, H } = P; if (S.cv.width !== W || S.cv.height !== H) { S.cv.width = W; S.cv.height = H; } S.P = P;
    g.fillStyle = '#0b0f15'; g.fillRect(0, 0, W, H); S.hit = [];
    for (const r of P.out) { const x = S.pl.parts.find(q => q.p.cam === r.c.cam && !q.err && S.pl.live(q)); if (!x || x.e.readyState < 2) { g.fillStyle = '#151c26'; g.fillRect(r.v.x, r.v.y, r.v.w, r.v.h); continue; }
      const k = Math.min(r.w / x.e.videoWidth, r.h / x.e.videoHeight); r.v = { w: x.e.videoWidth * k, h: x.e.videoHeight * k }; r.v.x = r.x + (r.w - r.v.w) / 2; r.v.y = r.y + (r.h - r.v.h) / 2;
      g.drawImage(x.e, r.v.x, r.v.y, r.v.w, r.v.h); const ms = T - x.p.t0; for (const b of boxes(x.p.track, ms)) { cover(g, x.e, r, b); if (edit) { g.strokeStyle = b.hand ? '#ffd166' : '#8ab8ff'; g.lineWidth = 4; g.strokeRect(r.v.x + b.x * r.v.w, r.v.y + b.y * r.v.h, b.w * r.v.w, b.h * r.v.h); S.hit.push({ r, b, track: x.p.track }); } }
      if (r.pip) { g.strokeStyle = '#fff'; g.lineWidth = 4; g.strokeRect(r.v.x, r.v.y, r.v.w, r.v.h); } r.track = x.p.track; r.t0 = x.p.t0; }
    const t = o.shape === 'tall', m = 36, y0 = t ? 84 : 26, f = D.at(R, T), big = t ? 54 : 44; let x = m;
    if (o.speed && f && f.v != null) x += pill(g, Math.round(f.v * MPH) + ' mph', x, y0, big) + 14;
    if (o.time) pill(g, new Date(T).toLocaleDateString([], { month: 'short', day: 'numeric', year: 'numeric' }) + '  ' + clock(T), x, y0 + big * 0.35, big * 0.6, { w: 600 });
    const ev = o.moments && R.timeline.filter(e => e.kind !== 'note' && e.kind !== 'say' && e.kind !== 'log' && e.kind !== 'ask' && T >= e.t && T < e.t + 4000).pop(); if (ev) pill(g, ev.text, m, y0 + big * 1.9, big * 0.62, { bg: '#b3261eee' });
    else if (o.moments && R.stopAt && T > R.stopAt) pill(g, gap(T - R.stopAt) + ' since stopping', m, y0 + big * 1.9, big * 0.52, { w: 600 });
    const w = o.words && (R.ev.meta.words || []).filter(q => T >= q.t - 100 && T < q.t + Math.max(1400, q.d + 500) && !muted(q.t + q.d / 2)).pop();
    if (w) { const z = t ? 50 : 42; g.font = '600 ' + z + 'px system-ui,sans-serif'; const L = wrap(g, w.text, W - 2 * m - 40), h = z * 1.3, y = (t ? 1500 : H - 74) - (t ? 0 : L.length * h + z), who = (R.ev.meta.who || {})[w.s] || 'Speaker ' + (w.s + 1);
      g.fillStyle = '#000c'; g.fillRect(m, y, W - 2 * m, L.length * h + z * 1.1); g.fillStyle = ['#9cc4ff', '#ffd08a', '#9fe3bf', '#e6b3f0'][w.s % 4]; g.textBaseline = 'middle'; g.font = '700 ' + z * 0.62 + 'px system-ui,sans-serif'; g.fillText(who, m + 20, y + z * 0.55); g.fillStyle = '#fff'; g.font = '600 ' + z + 'px system-ui,sans-serif'; L.forEach((l, i) => g.fillText(l, m + 20, y + z * 0.95 + h * (i + 0.5))); }
    if (o.map && R.fixes.length > 1) track(g, W - m - 260, y0, 260, f);
    g.font = '600 ' + (t ? 30 : 26) + 'px system-ui,sans-serif'; g.textBaseline = 'middle'; g.fillStyle = '#000a'; const s = 'Recorded with SparrowMap · edited copy', q = g.measureText(s).width; g.fillRect(W - q - 40, H - 56, q + 40, 56); g.fillStyle = '#fff'; g.fillText(s, W - q - 20, H - 27);
  }
  function track(g, x, y, z, f) { const F = S.R.fixes, k = Math.cos(F[0].lat * Math.PI / 180), X = F.map(p => p.lon * k), Y = F.map(p => p.lat), a = Math.min(...X), b = Math.max(...X), c = Math.min(...Y), d = Math.max(...Y), q = (z - 40) / Math.max(b - a, d - c, 1e-5), px = p => x + z / 2 + (p.lon * k - (a + b) / 2) * q, py = p => y + z / 2 - (p.lat - (c + d) / 2) * q;
    g.fillStyle = '#000b'; g.fillRect(x, y, z, z); g.strokeStyle = '#8ab8ff'; g.lineWidth = 6; g.beginPath(); F.forEach((p, i) => i ? g.lineTo(px(p), py(p)) : g.moveTo(px(p), py(p))); g.stroke(); if (f) { g.fillStyle = '#fff'; g.beginPath(); g.arc(px(f), py(f), 11, 0, 7); g.fill(); } }
  const muted = t => S.quiet.some(q => t >= q[0] && t <= q[1]);

  // ---------- finding faces and plates ----------
  async function scan() {
    const w = new Worker('/static/stop-hide.js?v=1'), wait = {}; let id = 0; w.onmessage = ({ data: m }) => { const f = wait[m.id]; delete wait[m.id]; m.error ? f[1](new Error(m.error)) : f[0](m.boxes); }; w.onerror = e => { for (const k in wait) wait[k][1](new Error(e.message || 'the finder did not start')); };
    const ask = (bmp, cars) => new Promise((ok, no) => { wait[++id] = [ok, no]; w.postMessage({ id, bmp, cars }, [bmp]); });
    S.stop = false; const used = plan(S.o, S.cams).out.map(r => r.c.cam), L = S.pl.parts.filter(x => x.ok && !x.err && used.includes(x.p.cam)); let done = 0; const len = x => Math.min(x.e.duration, (S.o.b - x.p.t0) / 1000) - Math.max(0, (S.o.a - x.p.t0) / 1000), all = L.reduce((s, x) => s + Math.max(0, len(x)), 0), t0 = performance.now();
    try { for (const x of L) { const e = document.createElement('video'); e.muted = e.playsInline = true; e.src = x.e.src; await new Promise((ok, no) => { e.onloadeddata = ok; e.onerror = () => no(new Error('the video cannot be read')); });
        const a = Math.max(0, (S.o.a - x.p.t0) / 1000), b = Math.min(x.e.duration, (S.o.b - x.p.t0) / 1000), things = []; let n = 0;
        for (let t = a; t < b; t += 0.25) { if (S.stop) throw new Error('stopped'); await new Promise(ok => { const k = setTimeout(ok, 3000); e.onseeked = () => { clearTimeout(k); ok(); }; e.currentTime = Math.min(t + 0.001, x.e.duration - 0.01); });
          const k = Math.min(1, 960 / Math.max(e.videoWidth, e.videoHeight)), cars = S.o.cars && n++ % 4 === 0, B = await ask(await createImageBitmap(e, { resizeWidth: Math.round(e.videoWidth * k), resizeHeight: Math.round(e.videoHeight * k) }), cars);
          for (const q of B) { let best = null, bd = 9; for (const h of things) { const l = h.at[h.at.length - 1]; if (h.k !== q.k || l.t === t * 1000 || t * 1000 - l.t > (q.k === 'car' ? 2300 : 1100)) continue; const d = Math.hypot(l.x + l.w / 2 - q.x - q.w / 2, l.y + l.h / 2 - q.y - q.h / 2) / Math.max(l.w, q.w); if (d < bd) { bd = d; best = h; } }
            if (!best || bd > (q.k === 'car' ? 0.8 : 1.3)) { best = { id: x.p.track + '/' + things.length, k: q.k, at: [] }; things.push(best); } best.at.push({ t: t * 1000, x: q.x, y: q.y, w: q.w, h: q.h }); }
          done += 0.25; const p = Math.min(1, done / all); S.say('Looking for faces' + (S.o.cars ? ' and vehicles' : '') + ': ' + Math.round(p * 100) + '%' + (p > 0.05 ? ', about ' + gap((performance.now() - t0) * (1 - p) / p) + ' left' : '')); }
        S.find[x.p.track] = { a: a * 1000, b: b * 1000, things }; e.removeAttribute('src'); e.load(); }
      S.scanned = [S.o.a, S.o.b, S.o.cars, used.join()]; const T = Object.values(S.find).flatMap(f => f.things); S.say('Covered: ' + T.filter(q => q.k === 'face').length + ' faces, ' + T.filter(q => q.k === 'car').length + ' vehicles (the lower part, where plates are). It can miss some. Watch the whole video before you share it.'); S.nset.hidden = false;
    } finally { w.terminate(); } paint(S.pl.T, true);
  }
  const fresh = () => S.scanned && S.o.a >= S.scanned[0] && S.o.b <= S.scanned[1] && (!S.o.cars || S.scanned[2]) && plan(S.o, S.cams).out.every(r => S.scanned[3].split(',').includes(r.c.cam));

  // ---------- making the file ----------
  async function render() {
    if ((S.o.hide || S.o.cars) && !fresh()) await scan(); S.pl.pause(); S.pl.end = S.o.b; S.pl.seek(S.o.a); await new Promise(r => setTimeout(r, 600));
    const mime = ['video/mp4;codecs=avc1.64002A,mp4a.40.2', 'video/mp4;codecs=avc1.640028,mp4a.40.2', 'video/mp4', 'video/webm;codecs=vp9,opus', 'video/webm;codecs=vp8,opus', 'video/webm'].find(m => MediaRecorder.isTypeSupported(m));
    const ac = S.ac || (S.ac = new AudioContext()); await ac.resume(); const out = ac.createMediaStreamDestination(), gain = ac.createGain(); gain.connect(out);
    const keepAlive = ac.createConstantSource(); keepAlive.offset.value = 0; keepAlive.connect(out); keepAlive.start();
    for (const x of S.pl.parts) if (!x.e.muted) { x.node = x.node || ac.createMediaElementSource(x.e); x.node.disconnect(); x.node.connect(gain); }
    const st = S.cv.captureStream(30); st.addTrack(out.stream.getAudioTracks()[0]); paint(S.pl.T); const rec = new MediaRecorder(st, { mimeType: mime, videoBitsPerSecond: 8e6, audioBitsPerSecond: 128000 }), B = []; rec.ondataavailable = e => e.data.size && B.push(e.data);
    const end = new Promise((ok, no) => { rec.onstop = ok; rec.onerror = () => no(new Error('the phone stopped the encoder')); }); let run = true; S.stop = false; S.rendering = true;
    const hid = () => { if (document.hidden && run) { S.stop = true; S.why = 'The page was hidden, so the video stopped. Keep it on screen until it is done.'; } }; document.addEventListener('visibilitychange', hid);
    const frame = () => { if (!run) return; gain.gain.value = muted(S.pl.T) ? 0 : 1; paint(S.pl.T); S.say('Making the video: ' + Math.round((S.pl.T - S.o.a) / (S.o.b - S.o.a) * 100) + '%. Keep this page open.'); if (S.stop) S.pl.pause(), S.pl.onend(); else requestAnimationFrame(frame); };
    await new Promise(ok => { S.pl.onend = ok; rec.start(1000); S.pl.play(); frame(); }); run = false; S.pl.onend = null; S.pl.end = 0; S.rendering = false; document.removeEventListener('visibilitychange', hid); rec.stop(); await end; st.getTracks().forEach(t => t.stop()); keepAlive.stop();
    for (const x of S.pl.parts) if (x.node) { x.node.disconnect(); x.node.connect(ac.destination); } if (S.stop) throw new Error(S.why || 'stopped');
    const type = (rec.mimeType || mime).split(';')[0]; S.file = new Blob(B, { type }); S.made = JSON.stringify([S.o, S.quiet, [...S.show], S.hand]); return S.file;
  }

  async function post(title, place, say) {
    const f = S.file, ev = S.R.ev, sha = C.hex(await crypto.subtle.digest('SHA-256', await f.arrayBuffer())); const T = S.R.timeline.filter(e => e.t >= S.o.a && e.t <= S.o.b && !['note', 'log', 'rec'].includes(e.kind) && !(e.kind === 'ask' && (!S.o.words || muted(e.t + 300))) && !(e.kind === 'say')).map(e => ({ t: (e.t - S.o.a) / 1000, text: S.o.speed ? e.text : e.text.replace(/ \(\d+ mph\)/, '') }));
    const body = { title, place, mime: f.type, size: f.size, sha, agree: true, dur: (S.o.b - S.o.a) / 1000, at: S.o.time ? S.R.t0 / 1000 : 0, timeline: T }; if (ev.reg) body.orig = { id: ev.id, key: (await C.keys(ev.id)).r };
    const r = await (await C.api('/api/encounters/new', { json: body })).json(); const mine = (await C.get('kv', 'posts')) || []; mine.push({ id: r.id, token: r.token, title, t: Date.now() }); await C.put('kv', mine, 'posts');
    for (let o = 0, tries = 0; o < f.size;) { say('Sending: ' + Math.round(o / f.size * 100) + '%'); try { const q = await (await C.api('/api/encounters/part?p=' + r.id + '&at=' + o, { method: 'POST', body: f.slice(o, o + 3e6), headers: { 'Content-Type': 'application/octet-stream' }, ms: 60000 }, r.token)).json(); o = q.have; tries = 0; } catch (e) { if ((e.status && e.status < 500 && e.status !== 408) || ++tries > 5) throw e; await new Promise(k => setTimeout(k, 2000 * tries)); } }
    return r.id;
  }

  // ---------- the page ----------
  function open(box, R, ctx) {
    close(); if (!document.getElementById('ed-css')) { const s = el('style'); s.id = 'ed-css'; s.textContent = CSS; document.head.append(s); }
    box.textContent = ''; const cv = el('canvas'), cams = []; cv.setAttribute('aria-label', 'Preview of the video to share');
    for (const c of ['rear', 'front', 'fixed']) { const p = R.parts.filter(q => q.cam === c).sort((a, b) => b.blob.size - a.blob.size)[0], m = p && R.marks.find(k => k.type === 'part' && k.track === p.track); if (p) cams.push({ cam: c, w: (m && m.w) || 1280, h: (m && m.h) || 720 }); }
    S = { R, ctx, cams, cv, g: cv.getContext('2d'), pl: new D.Player(R), find: {}, show: new Set(), hand: [], quiet: [], o: { shape: 'tall', cams: cams.length > 1 ? 'both' : cams[0] && cams[0].cam, words: true, speed: true, time: true, moments: true, map: false, hide: true, cars: true, a: R.t0, b: R.t1 } }; const me = S;
    const back = el('button', '', '← Back to the recording'); back.onclick = () => { close(); ctx.back(); }; const p0 = el('p'); p0.append(back); box.append(p0, el('h1', '', 'Make a video to share'), el('p', 'dim', 'This makes a new, edited file. Your sealed recording stays as it is and stays private.'));
    const st = el('div', 'stage'); st.append(cv); box.append(st);
    const bar = el('div', 'bar'), play = el('button', 'main', 'Play'), seek = el('input'), pos = el('span', 't'); seek.type = 'range'; seek.min = 0; seek.step = 0.1; seek.max = (R.t1 - R.t0) / 1000; seek.setAttribute('aria-label', 'Position'); bar.append(play, seek, pos); const row = el('div', 'row'), A = el('button', '', 'Start here'), Z = el('button', '', 'End here'), len = el('span', 'dim sm'); row.append(A, Z, len); box.append(bar, row);
    play.onclick = () => S.pl.on ? S.pl.pause() : S.pl.play(); seek.oninput = () => S.pl.seek(R.t0 + seek.value * 1000); const lens = () => { len.textContent = 'The video will be ' + gap(S.o.b - S.o.a) + ' long.'; dirty(); };
    A.onclick = () => { S.o.a = Math.min(S.pl.T, S.o.b - 1000); lens(); }; Z.onclick = () => { S.o.b = Math.max(S.pl.T, S.o.a + 1000); lens(); };
    S.pl.fn.push((t, on) => { if (S !== me) return; seek.value = (t - R.t0) / 1000; pos.textContent = gap(t - R.t0); play.textContent = on ? 'Pause' : 'Play'; if (!S.rendering) paint(t, true); }); S.pl.parts.forEach(x => { x.e.onseeked = () => S === me && !S.rendering && paint(S.pl.T, true); });
    const set = (name, ...k) => { const f = el('fieldset'); f.append(el('legend', '', name), ...k); box.append(f); return f; }, check = (key, text) => { const l = el('label', 'c'), i = el('input'); i.type = 'checkbox'; i.checked = S.o[key]; i.onchange = () => { S.o[key] = i.checked; dirty(); paint(S.pl.T, true); }; l.append(i, document.createTextNode(text)); return l; };
    const choose = (key, L, label) => { const s = el('select'); s.setAttribute('aria-label', label); for (const [v, t] of L) { const q = el('option', '', t); q.value = v; s.append(q); } s.value = S.o[key]; s.onchange = () => { S.o[key] = s.value; dirty(); paint(S.pl.T, true); }; return s; };
    set('Shape and cameras', choose('shape', Object.entries(SIZE).map(([k, v]) => [k, v[2]]), 'Shape'), ...(cams.length > 1 ? [el('p'), choose('cams', [['both', 'Both cameras side by side'], ['pip', 'Road camera, cabin in the corner'], ['rear', 'Road camera only'], ['front', 'Cabin camera only']], 'Cameras')] : []));
    set('Show on the video', check('words', 'Transcript as captions' + (R.ev.meta.words ? '' : ' (write the transcript first)')), check('speed', 'Speed'), check('time', 'Date and time'), check('moments', 'What happened when'), check('map', 'Shape of the route (can show where you live)'));
    const again = el('button', '', 'Look for faces and plates now'); again.onclick = () => work(again, scan); S.nset = el('p', 'sm', 'Blue boxes are covered. Tap one to uncover it, such as the police car. Drag on the picture to cover something else from that moment on; tap a yellow box to end it there.'); S.nset.hidden = false;
    set('Cover before sharing', check('hide', 'Cover faces'), check('cars', 'Cover plates (the lower part of every vehicle)'), again, S.nset);
    const W = R.ev.meta.words || []; if (W.length) { const d = el('div', 'mute'); W.forEach(w => { const l = el('label', 'c'), i = el('input'), q = [w.t - 150, w.t + w.d + 250]; i.type = 'checkbox'; i.onchange = () => { S.quiet = S.quiet.filter(z => z !== q); if (i.checked) S.quiet.push(q); dirty(); }; l.append(i, document.createTextNode(w.text)); d.append(l); }); set('Silence these lines (names, addresses, birth dates)', d); }
    const say = el('p'); say.setAttribute('role', 'status'); S.say = t => { say.textContent = t; }; const make = el('button', 'main', 'Make the video'), stop = el('button', '', 'Stop'), down = el('button', '', 'Save the video'), toPost = el('button', '', 'Post to Police Encounters'); stop.hidden = down.hidden = toPost.hidden = true; const r2 = el('div', 'row'); r2.append(make, stop, down, toPost); box.append(r2, say); const form = el('fieldset'); form.hidden = true; box.append(form);
    function dirty() { S.file = null; down.hidden = toPost.hidden = true; form.hidden = true; } lens(); S.dirty = dirty;
    async function work(b, fn) { const t = S; b.disabled = make.disabled = true; stop.hidden = false; S.why = ''; try { await fn(); } catch (e) { if (S === t) S.say(e.message === 'stopped' ? 'Stopped.' : 'That did not work: ' + e.message); } if (S === t) { b.disabled = make.disabled = false; stop.hidden = true; } }
    stop.onclick = () => { S.stop = true; }; make.onclick = () => work(make, async () => { dirty(); const f = await render(); down.hidden = toPost.hidden = false; S.say('Done: ' + (f.size / 1e6).toFixed(0) + ' MB, ' + cv.width + '×' + cv.height + '. Watch all of it before you share it.'); });
    down.onclick = () => ctx.save(S.file, 'police-encounter-' + new Date(R.t0).toISOString().slice(0, 10) + (/webm/.test(S.file.type) ? '.webm' : '.mp4'));
    toPost.onclick = () => { form.hidden = false; form.textContent = ''; const t = el('input'), c = el('input'), l1 = el('label', '', 'Title'), l2 = el('label', '', 'City and state (no street)'), ok = el('input'), lo = el('label', 'c'), go = el('button', 'main', 'Send it for review'), q = el('p'); q.setAttribute('role', 'status'); t.type = c.type = 'text'; t.maxLength = 120; c.maxLength = 80; t.id = 'ptitle'; c.id = 'pplace'; l1.htmlFor = t.id; l2.htmlFor = c.id; t.value = (R.ev.meta.title || '').slice(0, 120); ok.type = 'checkbox'; lo.append(ok, document.createTextNode('I recorded this myself, I watched the whole video, and it shows no private details of bystanders. It will be public. I can take it down at any time from this phone.')); form.append(el('legend', '', 'Post to Police Encounters'), l1, t, l2, c, lo, go, q); t.focus();
      go.onclick = async () => { if (!ok.checked || !t.value.trim()) { q.textContent = 'Please give it a title and tick the box.'; return; } go.disabled = true; try { await post(t.value.trim(), c.value.trim(), s => { q.textContent = s; }); q.textContent = 'Sent. A person checks it before it appears on the page. You can remove it there at any time.'; } catch (e) { q.textContent = 'That did not work: ' + e.message; go.disabled = false; } }; };
    // tap = uncover / end, drag = cover
    const at = e => { const b = cv.getBoundingClientRect(); return [(e.clientX - b.left) / b.width * cv.width, (e.clientY - b.top) / b.height * cv.height]; }; let d0 = null;
    cv.onpointerdown = e => { if (S.rendering) return; d0 = at(e); cv.setPointerCapture(e.pointerId); }; cv.onpointermove = e => { if (!d0) return; const p = at(e); paint(S.pl.T, true); S.g.strokeStyle = '#ffd166'; S.g.lineWidth = 5; S.g.strokeRect(d0[0], d0[1], p[0] - d0[0], p[1] - d0[1]); };
    cv.onpointerup = e => { if (!d0) return; const p = at(e), a = d0; d0 = null; dirty(); const T = S.pl.T;
      if (Math.hypot(p[0] - a[0], p[1] - a[1]) < 24) { const h = S.hit.slice().reverse().find(({ r, b }) => a[0] >= r.v.x + b.x * r.v.w && a[0] <= r.v.x + (b.x + b.w) * r.v.w && a[1] >= r.v.y + b.y * r.v.h && a[1] <= r.v.y + (b.y + b.h) * r.v.h); if (h) { if (h.b.hand) { const q = S.P.out.find(r => r.track === h.track); h.b.hand.b = Math.max(h.b.hand.a, T - q.t0 - 1); } else S.show.add(h.b.q.id); } }
      else { const X = Math.min(a[0], p[0]), Y = Math.min(a[1], p[1]), r = S.P.out.slice().reverse().find(r => r.track && X + 5 >= r.v.x && X < r.v.x + r.v.w && Y + 5 >= r.v.y && Y < r.v.y + r.v.h); if (r) S.hand.push({ track: r.track, a: T - r.t0 - 1, b: 1e12, r: { x: (X - r.v.x) / r.v.w, y: (Y - r.v.y) / r.v.h, w: Math.abs(p[0] - a[0]) / r.v.w, h: Math.abs(p[1] - a[1]) / r.v.h } }); }
      paint(T, true); };
    S.pl.ready.then(() => { if (S === me) { S.pl.seek(R.t0); setTimeout(() => S === me && paint(S.pl.T, true), 300); } });
  }
  function close() { if (S) { S.stop = true; S.pl.free(); if (S.ac) S.ac.close(); S = null; } }
  window.StopEdit = { open, close, get S() { return S; } };
})();
