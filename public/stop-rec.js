/* Stop Recorder: the recording screen. One call, StopRec.start(), from /drive or /stop.
 *
 * TWO CAMERAS. The rear camera opens first, then the front one is tried WHILE the rear keeps running.
 * Some Android phones allow that. iPhone Safari does not: opening the second camera ends or freezes the
 * first. So after trying, both are checked for real moving frames; if the phone refused, the rear one is
 * put back and the screen offers a quick switch instead. Each camera run is its own track in the chain,
 * and a separate sound track runs through the whole recording so a switch never cuts the audio. */
(function () {
  'use strict';
  const C = window.StopCore, SLICE = 2000, now = () => Date.now();
  const pick = l => l.find(m => window.MediaRecorder && MediaRecorder.isTypeSupported(m)) || '';
  const VID = ['video/mp4;codecs=avc1.42E01E,mp4a.40.2', 'video/mp4', 'video/webm;codecs=vp8,opus', 'video/webm'];
  const VIDONLY = ['video/mp4;codecs=avc1.42E01E', 'video/mp4', 'video/webm;codecs=vp8', 'video/webm'];
  const AUD = ['audio/mp4;codecs=mp4a.40.2', 'audio/mp4', 'audio/webm;codecs=opus', 'audio/webm'];
  const CSS = `#srec{position:fixed;inset:0;z-index:2147482000;background:#000;color:#fff;font:16px/1.35 system-ui,sans-serif;display:flex;flex-direction:column}
#srec .cams{position:relative;flex:1;min-height:0;overflow:hidden}#srec video{position:absolute;object-fit:cover;background:#111}
#srec video.big{inset:0;width:100%;height:100%}#srec video.small{right:10px;bottom:10px;width:30%;max-width:190px;aspect-ratio:3/4;border:2px solid #fff;border-radius:10px;z-index:2}
#srec .top{position:absolute;z-index:3;left:0;right:0;top:0;display:flex;gap:10px;align-items:center;padding:max(10px,env(safe-area-inset-top)) 12px 26px;background:linear-gradient(#000c,#0000)}
#srec .dot{width:13px;height:13px;border-radius:50%;background:#ff3b30;animation:srb 1.4s infinite}@keyframes srb{50%{opacity:.25}}
#srec .tm{font:700 22px ui-monospace,monospace}#srec .mph{margin-left:auto;font-weight:700}
#srec .say{padding:8px 14px;background:#14171c;font-size:14px;min-height:1.4em}#srec .say b{color:#8fd19e}
#srec .btns{display:flex;gap:10px;padding:10px 12px max(14px,env(safe-area-inset-bottom));background:#14171c}
#srec button{flex:1;min-height:56px;border:0;border-radius:12px;background:#2a2f38;color:#fff;font:600 16px system-ui}
#srec button.stop{background:#b3261e;position:relative;overflow:hidden}#srec button.stop i{position:absolute;inset:0;width:0;background:#fff4}#srec button.stop.h i{width:100%;transition:width 1.2s linear}
#srec .dark{position:absolute;inset:0;background:#000;z-index:9;display:none;align-items:center;justify-content:center;color:#444;text-align:center}#srec.dim .dark{display:flex}
@media(orientation:landscape){#srec .say{font-size:13px;padding:4px 14px}#srec button{min-height:46px}}`;

  let R = null;
  const el = (t, c, x) => { const e = document.createElement(t); if (c) e.className = c; if (x) e.textContent = x; return e; };

  async function cam(facing) {
    const v = { width: { ideal: 1280 }, height: { ideal: 720 }, frameRate: { ideal: 30, max: 30 } };
    return navigator.mediaDevices.getUserMedia({ video: Object.assign({ facingMode: facing === 'front' ? 'user' : 'environment' }, v) })
      .catch(e => { if (e.name === 'NotAllowedError' || facing === 'front') throw e; return navigator.mediaDevices.getUserMedia({ video: true }); });
  }
  const live = s => { const t = s && s.getVideoTracks()[0]; return !!t && t.readyState === 'live' && !t.muted; };
  async function moving(video, ms) {         // are NEW frames arriving? A frozen camera still says "live".
    const a = video.currentTime; await new Promise(r => setTimeout(r, ms || 900)); return !video.paused && video.currentTime > a; }
  const devOf = s => { const t = s && s.getVideoTracks()[0]; return t && (t.getSettings().deviceId || t.label); };

  function mark(type, x) { const m = Object.assign({ t: now(), type }, x || {}); return C.seal(R.ev, 'marks', m.t, m.t, JSON.stringify(m) + '\n'); }

  /* One MediaRecorder run = one track in the chain. `part` marks carry its format and camera. */
  function recorder(name, cam, stream, mimes, bps) {
    const mime = pick(mimes), rec = new MediaRecorder(stream, Object.assign({ mimeType: mime }, bps));
    const track = name + '-' + (R.parts.filter(p => p.cam === cam).length + 1), p = { track, cam, rec, t0: 0, last: 0 };
    p.done = new Promise(ok => { rec.onstop = ok; });
    rec.ondataavailable = e => { const t = now(); if (e.data && e.data.size) C.seal(R.ev, track, p.last || p.t0, t, e.data).catch(fail); p.last = t; };
    rec.onerror = e => { mark('problem', { what: track + ': ' + ((e.error && e.error.name) || 'recorder error') }); };
    R.parts.push(p); p.t0 = now();
    const s = (stream.getVideoTracks()[0] || { getSettings: () => ({}) }).getSettings();
    mark('part', { track, cam, mime: rec.mimeType || mime, t0: p.t0, w: s.width || 0, h: s.height || 0 });
    rec.start(SLICE); return p;
  }
  const end = async p => { if (p && p.rec.state !== 'inactive') { p.rec.stop(); await p.done; } };
  function fail(e) { R && say('⚠️ Saving on this phone failed: ' + e.message + '. Free some storage.'); }

  const withMic = (s, first) => new MediaStream(s.getVideoTracks().concat(first && R.mic ? R.mic.getAudioTracks().map(t => t.clone()) : []));
  function startCam(which, stream, first) {
    const v = R.vid[which]; R.cam[which] = stream; v.srcObject = stream; v.play().catch(() => {}); v.style.display = '';
    const t = stream.getVideoTracks()[0];
    t.addEventListener('ended', () => { if (R && !R.ending && R.cam[which] === stream) lost(which); });
    return (R.run[which] = recorder(which, which, withMic(stream, first), first && R.mic ? VID : VIDONLY, { videoBitsPerSecond: which === 'rear' ? 1600000 : 800000, audioBitsPerSecond: 64000 }));
  }
  async function dropCam(which) {
    const p = R.run[which], s = R.cam[which]; R.run[which] = null; R.cam[which] = null; await end(p);
    if (s) s.getTracks().forEach(t => t.stop()); R.vid[which].style.display = 'none'; R.vid[which].srcObject = null;
  }
  async function lost(which) { if (R.trying) return; mark('camera-lost', { cam: which }); await dropCam(which); if (!R.cam.rear && !R.cam.front && document.visibilityState === 'visible') reopen(which); }
  async function reopen(which) {
    try { const s = await cam(which); if (!R || R.ending) return s.getTracks().forEach(t => t.stop()); startCam(which, s, true); layout(); mark('camera-back', { cam: which }); }
    catch (e) { say('⚠️ The camera stopped. Sound and location are still recording.'); }
  }

  /* Once a phone has said no, do not ask it again in the middle of a stop: the try costs a second of road video.
   * iPhone browsers are known to say no, so there it is only tried from the test button on /stop. */
  const IOS = /iP(hone|ad|od)/.test(navigator.userAgent) || (/Mac/.test(navigator.platform) && navigator.maxTouchPoints > 1);
  const twoSays = v => { try { if (v) localStorage.setItem('srec-two', v); return localStorage.getItem('srec-two') || (IOS ? 'no' : ''); } catch (e) { return IOS ? 'no' : ''; } };
  async function tryBoth() {
    if (twoSays() === 'no') { mark('two-cameras', { ok: false, why: 'this phone runs one camera at a time' }); return layout(); }
    R.trying = true; try { await tryIt(); } finally { if (R) { R.trying = false; layout(); } }
  }
  async function tryIt() {
    let f = null; const keep = devOf(R.cam.rear);
    try { f = await cam('front'); } catch (e) { mark('two-cameras', { ok: false, why: e.name }); }
    if (!R || R.ending) { f && f.getTracks().forEach(t => t.stop()); return; }
    if (f && devOf(f) === keep) {            // asked for the front one, got the same: is there another camera at all?
      const o = (await navigator.mediaDevices.enumerateDevices().catch(() => [])).filter(d => d.kind === 'videoinput' && d.deviceId && d.deviceId !== keep);
      const d = o.find(x => /front|user|face/i.test(x.label)) || o[0];
      if (d) { f.getTracks().forEach(t => t.stop()); f = await navigator.mediaDevices.getUserMedia({ video: { deviceId: { exact: d.deviceId }, width: { ideal: 1280 }, height: { ideal: 720 } } }).catch(() => null); }
    }
    if (f) {
      const v = R.vid.front; v.srcObject = f; await v.play().catch(() => {});
      const same = devOf(f) === keep, both = !same && live(R.cam.rear) && live(f) && (await Promise.all([moving(R.vid.rear), moving(v)])).every(Boolean);
      if (both) { R.both = true; twoSays('yes'); startCam('front', f, false); mark('two-cameras', { ok: true }); layout(); return; }
      f.getTracks().forEach(t => t.stop()); v.srcObject = null;
      mark('two-cameras', { ok: false, why: same ? 'only one camera' : 'this phone runs one camera at a time' });
      R.one = same; if (!same) twoSays('no');
    }
    if (!R.ending && (!live(R.cam.rear) || !await moving(R.vid.rear, 700))) { await dropCam('rear'); await reopen('rear'); }   // iPhone: the try cost us the rear camera, take it back
    layout();
  }
  async function swap() {
    if (R.swapping) return; R.swapping = true; const from = R.cam.rear ? 'rear' : 'front', to = from === 'rear' ? 'front' : 'rear';
    try { mark('switch', { to }); await dropCam(from); startCam(to, await cam(to), true); R.main = to; }
    catch (e) { await reopen(from); } R.swapping = false; layout();
  }

  /* Red/blue flashing in view. Only ever "possible": a shop sign can do this too. */
  function lights() {
    const v = R.cam.rear ? R.vid.rear : R.vid.front; if (!v || !v.videoWidth) return;
    const g = R.lx; g.drawImage(v, 0, 0, 64, 36); const d = g.getImageData(0, 0, 64, 36).data; let r = 0, b = 0;
    for (let i = 0; i < d.length; i += 4) { if (d[i] > 190 && d[i + 1] < 110 && d[i + 2] < 120) r++; else if (d[i + 2] > 190 && d[i] < 120 && d[i + 1] < 170) b++; }
    const L = R.lamp; L.push([r, b]); if (L.length > 24) L.shift();
    const flips = k => { const a = L.map(x => x[k]), m = Math.max.apply(0, a); if (m < 5) return 0; let n = 0, on = a[0] > m / 2; for (const x of a) { const o = x > m / 2; if (o !== on) { n++; on = o; } } return n; };
    if (L.length === 24 && flips(0) >= 4 && flips(1) >= 4 && now() - (R.lit || 0) > 60000) { R.lit = now(); mark('lights', { possible: true }); say('Possible police lights, time marked.'); }
  }

  function say(t) { if (R && R.say) { R.say.textContent = t; } }
  function layout() {
    const f = !!R.cam.front, r = !!R.cam.rear; if (!(R.main === 'front' ? f : r)) R.main = r ? 'rear' : 'front';
    R.vid[R.main].className = 'big'; R.vid[R.main === 'rear' ? 'front' : 'rear'].className = 'small';
    R.sw.textContent = f && r ? 'Swap view' : 'Switch camera'; R.sw.style.display = R.one ? 'none' : '';
    R.camsay = f && r ? 'Both cameras recording.' : R.one ? '' : 'This phone runs one camera at a time here: use Switch camera.';
  }
  function ui() {
    if (!document.getElementById('srec-css')) { const s = el('style'); s.id = 'srec-css'; s.textContent = CSS; document.head.append(s); }
    const b = el('div'); b.id = 'srec'; b.setAttribute('role', 'dialog'); b.setAttribute('aria-label', 'Recording');
    const cams = el('div', 'cams'), top = el('div', 'top'), btns = el('div', 'btns');
    R.vid = { rear: el('video', 'big'), front: el('video', 'small') };
    for (const k in R.vid) { const v = R.vid[k]; v.muted = v.playsInline = true; v.setAttribute('playsinline', ''); v.style.display = 'none'; cams.append(v); }
    R.tm = el('span', 'tm', '0:00'); R.mph = el('span', 'mph'); top.append(el('span', 'dot'), R.tm, el('span', '', 'Recording'), R.mph); cams.append(top);
    const dark = el('div', 'dark', 'Still recording. Tap to show.'); dark.onclick = () => b.classList.remove('dim'); cams.append(dark);
    R.say = el('div', 'say'); R.say.setAttribute('aria-live', 'polite');
    const m = el('button', '', 'Mark'), d = el('button', '', 'Dark screen'), s = el('button', 'stop'); R.sw = el('button', '', 'Switch camera');
    s.append(el('i'), document.createTextNode('Hold to end'));
    m.onclick = () => { mark('tap', { label: 'Marked by you' }); say('Marked.'); };
    d.onclick = () => b.classList.add('dim'); R.sw.onclick = () => { if (R.cam.front && R.cam.rear) { R.main = R.main === 'rear' ? 'front' : 'rear'; layout(); } else swap(); };
    let h = null; const down = e => { e.preventDefault(); s.classList.add('h'); h = setTimeout(stop, 1200); }, up = () => { s.classList.remove('h'); clearTimeout(h); };
    s.onpointerdown = down; s.onpointerup = s.onpointerleave = s.onpointercancel = up; s.oncontextmenu = e => e.preventDefault();
    s.onkeydown = e => { if ((e.key === 'Enter' || e.key === ' ') && !e.repeat) down(e); }; s.onkeyup = up;
    btns.append(m, R.sw, d, s); b.append(cams, R.say, btns); document.body.append(b); R.box = b;
  }

  async function start(opt) {
    if (R) return R.promise; opt = opt || {};
    R = { parts: [], run: {}, cam: {}, lamp: [], main: 'rear', opt, t: now() };
    R.promise = new Promise(ok => { R.finish = ok; }); const mine = R;
    const c = document.createElement('canvas'); c.width = 64; c.height = 36; R.lx = c.getContext('2d', { willReadFrequently: true });
    ui(); say('Starting…');
    try {
      R.ev = await C.create({ kind: opt.kind || 'stop' });
      mark('start', { how: opt.how || 'tap', ua: navigator.userAgent.slice(0, 160) });
      const pre = await C.Log.take();                                    // lock the minutes BEFORE the tap, first
      const gps = b => { const t = b.fixes.map(f => f.t).concat(b.motion.map(m => m[0])); if (t.length) return C.seal(R ? R.ev : mine.ev, 'gps', Math.min.apply(0, t), Math.max.apply(0, t), JSON.stringify(b) + '\n'); };
      await gps(pre); C.Log.sink = gps; C.Log.start();
      if (!opt.gps && navigator.geolocation) R.watch = navigator.geolocation.watchPosition(p => C.Log.fix(p), e => mark('problem', { what: 'location: ' + e.message }), { enableHighAccuracy: true, maximumAge: 1000, timeout: 20000 });
      clock();
      // Rear camera and microphone in ONE ask where the page has neither: one prompt, not two.
      const have = opt.stream && live(opt.stream) ? opt.stream : null;
      const mic = { echoCancellation: false, noiseSuppression: false, autoGainControl: true };
      if (have) { startPart(have.clone()); try { await addMic(await navigator.mediaDevices.getUserMedia({ audio: mic })); } catch (e) { noMic(e); } }
      else { let s = null;
        try { s = await navigator.mediaDevices.getUserMedia({ audio: mic, video: { facingMode: 'environment', width: { ideal: 1280 }, height: { ideal: 720 }, frameRate: { ideal: 30, max: 30 } } }); } catch (e) {
          try { s = await cam('rear'); } catch (x) { mark('problem', { what: 'camera: ' + x.name }); say('⚠️ No camera: ' + x.name + '. Allow the camera for this site.'); }
          try { R.mic = await navigator.mediaDevices.getUserMedia({ audio: mic }); } catch (x) { noMic(x); } }
        if (s && s.getAudioTracks().length) R.mic = new MediaStream(s.getAudioTracks());
        if (R.mic) recorder('audio', 'audio', R.mic, AUD, { audioBitsPerSecond: 64000 });
        if (s && s.getVideoTracks().length) startPart(new MediaStream(s.getVideoTracks())); }
      if (!R) return; if (navigator.wakeLock) lock();
      R.off = C.onUpload(u => { if (u.error) R.up = navigator.onLine === false ? 'No signal: saved on this phone, sending later.' : 'Saved on this phone. Sending is waiting: ' + u.error; else if (u.id === R.ev.id) R.up = u.up >= R.ev.n - 2 ? 'Saved here and on the server.' : 'Sending: ' + u.up + ' of ' + R.ev.n + ' pieces.'; });
      R.tick = setInterval(tick, 500); R.lt = setInterval(() => { try { lights(); } catch (e) {} }, 125);
      if (!R.cam.rear) return layout();
      if (await new Promise(r => { const v = R.vid.rear; if (v.videoWidth) r(1); v.onplaying = () => r(1); setTimeout(() => r(0), 3000); })) await tryBoth();
    } catch (e) { console.error(e); say('⚠️ ' + e.message); }
    return mine.promise;
  }
  function startPart(s) { startCam('rear', s, !!R.mic); layout(); }
  async function addMic(s) { R.mic = s; recorder('audio', 'audio', s, AUD, { audioBitsPerSecond: 64000 }); }
  function noMic(e) { mark('problem', { what: 'microphone: ' + e.name }); say('⚠️ No sound: the microphone is not allowed.'); }
  async function lock() { try { R.wl = await navigator.wakeLock.request('screen'); } catch (e) {} }
  async function clock() {                   // how far is this phone's clock from the server's? Sealed with the rest.
    try { const a = now(), r = await (await C.api('/api/stops/time', { ms: 8000, cache: 'no-store' })).json(), b = now(); mark('clock', { server_ms: r.ms, phone_ms: Math.round((a + b) / 2), rtt: b - a }); } catch (e) {}
  }
  function tick() {
    if (!R || !R.ev) return; const s = Math.floor((now() - R.t) / 1000), f = C.Log.last;
    R.tm.textContent = Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0');
    R.mph.textContent = f && f.spd != null && now() - f.t < 8000 ? Math.round(f.spd * 2.23694) + ' mph' : '';
    if (now() - (R.shown || 0) > 4000) { R.shown = now(); R.k = (R.k || 0) + 1;
      say(R.k % 4 === 1 ? 'Stay calm. Keep your hands where they can be seen. Do not reach.' : R.k % 4 === 3 && R.camsay ? R.camsay : (R.up || 'Saved on this phone.')); }
  }
  document.addEventListener('visibilitychange', () => {
    if (!R || !R.ev || R.ending) return; mark(document.visibilityState === 'hidden' ? 'app-hidden' : 'app-back');
    if (document.visibilityState === 'visible') { lock(); for (const w of ['rear', 'front']) if (R.cam[w] && !live(R.cam[w])) lost(w); if (!R.cam.rear && !R.cam.front) reopen('rear'); }
  });
  addEventListener('beforeunload', e => { if (R && !R.ending) { e.preventDefault(); e.returnValue = ''; } });

  async function stop() {
    if (!R || R.ending) return; R.ending = true; const me = R; clearInterval(R.tick); clearInterval(R.lt); say('Sealing…');
    for (const p of R.parts) await end(p);
    await C.Log.flush(); C.Log.sink = null; await mark('end');
    for (const s of [R.cam.rear, R.cam.front, R.mic]) if (s) s.getTracks().forEach(t => t.stop());
    if (R.watch != null) navigator.geolocation.clearWatch(R.watch); if (R.wl) R.wl.release().catch(() => {}); if (R.off) R.off();
    await C.close(R.ev); me.box.remove(); R = null; me.finish(me.ev); return me.ev;
  }
  /* The test button on /stop: nothing is recorded. */
  async function testTwo() {
    if (R) return ''; const A = document.createElement('video'), B = document.createElement('video'); let a, b; for (const v of [A, B]) { v.muted = v.playsInline = true; v.style.cssText = 'position:fixed;width:2px;height:2px;opacity:.01;bottom:0'; document.body.append(v); }
    try { a = await cam('rear'); A.srcObject = a; await A.play(); b = await cam('front'); B.srcObject = b; await B.play().catch(() => {});
      const ok = devOf(a) !== devOf(b) && live(a) && live(b) && (await Promise.all([moving(A), moving(B)])).every(Boolean); twoSays(ok ? 'yes' : 'no');
      return ok ? 'Yes: this phone can record both cameras at once.' : 'No: this browser runs one camera at a time. You can switch between them while recording.'; }
    catch (e) { if (a) twoSays('no'); return a ? 'No: this browser runs one camera at a time. You can switch between them while recording.' : 'The camera did not open: ' + e.message; }
    finally { for (const s of [a, b]) if (s) s.getTracks().forEach(t => t.stop()); A.remove(); B.remove(); }
  }
  window.StopRec = { testTwo, start, stop, state: () => R && { ev: R.ev, both: !!R.both, parts: R.parts.map(p => p.track), main: R.main }, active: () => !!R };
})();
