/* Stop Recorder core: keys, the sealed chain, the offline store, the uploader, the rolling speed log.
 * Used by /drive, /stop and the fixed-camera page. Nothing here draws anything.
 *
 * Every piece (2 s of video, a few GPS fixes, a mark) is hashed, encrypted with a key that never leaves
 * this phone, chained to the piece before it, and signed. The server checks the link, adds its own signed
 * time and can read none of it. Written to the phone FIRST, uploaded second: no signal loses nothing. */
(function () {
  'use strict';
  const enc = new TextEncoder(), dec = new TextDecoder();
  const hex = b => Array.from(new Uint8Array(b), x => x.toString(16).padStart(2, '0')).join('');
  const b64 = b => { let s = ''; b = new Uint8Array(b); for (let i = 0; i < b.length; i += 8192) s += String.fromCharCode.apply(null, b.subarray(i, i + 8192)); return btoa(s); };
  const unb64 = s => Uint8Array.from(atob(s), c => c.charCodeAt(0));
  const b64u = s => btoa(s).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
  const sha = async b => hex(await crypto.subtle.digest('SHA-256', typeof b === 'string' ? enc.encode(b) : b));
  const A32 = 'abcdefghijklmnopqrstuvwxyz234567';
  function b32(buf) { let v = 0, n = 0, o = ''; for (const x of buf) { v = (v << 8) | x; n += 8; while (n >= 5) { o += A32[(v >>> (n - 5)) & 31]; n -= 5; } v &= (1 << n) - 1; } if (n) o += A32[(v << (5 - n)) & 31]; return o; }
  function unb32(s) { let v = 0, n = 0; const o = []; for (const c of s.toLowerCase().replace(/[^a-z2-7]/g, '')) { v = (v << 5) | A32.indexOf(c); n += 5; if (n >= 8) { o.push((v >>> (n - 8)) & 255); n -= 8; } v &= (1 << n) - 1; } return new Uint8Array(o); }

  // ---------- store ----------
  let dbp = null;
  function db() {
    return dbp || (dbp = new Promise((ok, no) => {
      const r = indexedDB.open('sparrow-stops', 1);
      r.onupgradeneeded = () => { const d = r.result;
        d.createObjectStore('kv'); d.createObjectStore('events', { keyPath: 'id' });
        d.createObjectStore('pieces', { keyPath: ['eid', 'seq'] });
        d.createObjectStore('log', { keyPath: 't' }); d.createObjectStore('ring', { keyPath: 't' }); };
      r.onsuccess = () => { r.result.onversionchange = () => r.result.close(); ok(r.result); };
      r.onerror = () => { dbp = null; no(r.error); };
    }));
  }
  async function tx(store, mode, fn) {
    const d = await db();
    return new Promise((ok, no) => { const t = d.transaction(store, mode); let q;
      try { q = fn(t.objectStore(store)); } catch (e) { return no(e); }
      t.oncomplete = () => ok(q && q.result); t.onerror = t.onabort = () => no(t.error || new Error('storage')); });
  }
  const get = (s, k) => tx(s, 'readonly', o => o.get(k)), put = (s, v, k) => tx(s, 'readwrite', o => k === undefined ? o.put(v) : o.put(v, k));
  const all = (s, r) => tx(s, 'readonly', o => o.getAll(r)), del = (s, k) => tx(s, 'readwrite', o => o.delete(k));

  // ---------- keys ----------
  let idp = null;
  function identity() {
    return idp || (idp = (async () => {
      let m = await get('kv', 'master'), dk = await get('kv', 'device');
      if (!m) { m = crypto.getRandomValues(new Uint8Array(32)); await put('kv', m, 'master'); }
      if (!dk) {                       // the private half cannot be exported, even by this page
        dk = await crypto.subtle.generateKey({ name: 'ECDSA', namedCurve: 'P-256' }, false, ['sign', 'verify']);
        await put('kv', dk, 'device');
      }
      if (navigator.storage && navigator.storage.persist) navigator.storage.persist().catch(() => {});
      const pub = b64(await crypto.subtle.exportKey('spki', dk.publicKey));
      return { m, dk, pub, owner: hex(await derive(m, 'owner')) };
    })().catch(e => { idp = null; throw e; }));
  }
  async function derive(m, info) {
    const k = await crypto.subtle.importKey('raw', m, 'HKDF', false, ['deriveBits']);
    return crypto.subtle.deriveBits({ name: 'HKDF', hash: 'SHA-256', salt: enc.encode('sparrow-stop-1'), info: enc.encode(info) }, k, 256);
  }
  const kc = {};
  async function keys(eid) {
    if (kc[eid]) return kc[eid];
    const { m } = await identity();
    return (kc[eid] = { enc: await crypto.subtle.importKey('raw', await derive(m, 'enc|' + eid), 'AES-GCM', false, ['encrypt', 'decrypt']),
      w: hex(await derive(m, 'write|' + eid)), r: hex(await derive(m, 'read|' + eid)) });
  }
  async function encrypt(eid, aad, bytes) {
    const iv = crypto.getRandomValues(new Uint8Array(12));
    const c = new Uint8Array(await crypto.subtle.encrypt({ name: 'AES-GCM', iv, additionalData: enc.encode(aad) }, (await keys(eid)).enc, bytes));
    const o = new Uint8Array(12 + c.length); o.set(iv); o.set(c, 12); return o;
  }
  async function decrypt(eid, aad, b) {
    b = new Uint8Array(b);
    return new Uint8Array(await crypto.subtle.decrypt({ name: 'AES-GCM', iv: b.subarray(0, 12), additionalData: enc.encode(aad) }, (await keys(eid)).enc, b.subarray(12)));
  }
  const aadOf = (eid, seq, track) => eid + '|' + seq + '|' + track;
  const code = async () => b32((await identity()).m).toUpperCase().match(/.{1,4}/g).join(' ');
  async function useCode(s) {
    const m = unb32(s); if (m.length !== 32) throw new Error('That code is not complete.');
    await put('kv', m, 'master'); idp = null; for (const k in kc) delete kc[k];
  }

  // ---------- the chain ----------
  const linkText = (l) => ['sparrow-stop-1', l.eid, l.seq, l.track, l.t0, l.t1, l.sha, l.csha, l.size, l.prev].join('|');
  const queue = {};           // one promise chain per event: pieces are sealed strictly in order
  async function create(info) {
    const id = b32(crypto.getRandomValues(new Uint8Array(16)));
    const ev = Object.assign({ id, n: 0, up: 0, head: '0'.repeat(64), t: Date.now(), t1: 0, closed: false, meta: {}, bytes: 0 }, info || {});
    await put('events', ev); return ev;
  }
  function seal(ev, track, t0, t1, data) {
    const job = async () => {
      const plain = data instanceof Blob ? new Uint8Array(await data.arrayBuffer()) : typeof data === 'string' ? enc.encode(data) : data;
      if (!plain.length) return null;
      const { dk } = await identity(), seq = ev.n;
      const l = { eid: ev.id, seq, track, t0: Math.round(t0), t1: Math.round(t1), prev: ev.head };
      l.sha = await sha(plain);
      const ct = await encrypt(ev.id, aadOf(ev.id, seq, track), plain);
      l.csha = await sha(ct); l.size = ct.length;
      const text = linkText(l); l.head = await sha(text);
      l.sig = b64(await crypto.subtle.sign({ name: 'ECDSA', hash: 'SHA-256' }, dk.privateKey, enc.encode(text)));
      // Blob, not ArrayBuffer: keeps the piece on disk, not in memory. One transaction with the event row, so
      // a crash between the two can never leave a chain that disagrees with itself.
      const d = await db(), next = { n: seq + 1, head: l.head, bytes: ev.bytes + l.size, t1: Math.max(ev.t1 || 0, l.t1) };
      await new Promise((ok, no) => { const t = d.transaction(['pieces', 'events'], 'readwrite');
        t.objectStore('pieces').put(Object.assign({ data: new Blob([ct]) }, l));
        const o = t.objectStore('events'), g = o.get(ev.id);
        g.onsuccess = () => o.put(Object.assign(g.result || ev, next));
        t.oncomplete = ok; t.onerror = t.onabort = () => no(t.error); });
      Object.assign(ev, next); kick(); return l;
    };
    const p = (queue[ev.id] || Promise.resolve()).then(job);
    queue[ev.id] = p.catch(e => { Core.onerror && Core.onerror(e); });
    return p;
  }
  const settled = ev => queue[ev.id] || Promise.resolve();
  async function patch(id, fields) {
    const d = await db();
    return new Promise((ok, no) => { const t = d.transaction('events', 'readwrite'), o = t.objectStore('events'), g = o.get(id);
      g.onsuccess = () => { if (g.result) o.put(Object.assign(g.result, fields)); }; t.oncomplete = ok; t.onerror = () => no(t.error); });
  }

  // ---------- upload ----------
  async function api(path, opt, key) {
    opt = opt || {}; opt.headers = Object.assign(key ? { 'X-Stop-Key': key } : {}, opt.json ? { 'Content-Type': 'application/json' } : {}, opt.headers || {});
    if (opt.json) { opt.method = 'POST'; opt.body = JSON.stringify(opt.json); delete opt.json; }
    const ac = new AbortController(), to = setTimeout(() => ac.abort(), opt.ms || 30000); opt.signal = ac.signal;
    try { const r = await fetch(path, opt);
      if (!r.ok) { const e = new Error((await r.json().catch(() => ({}))).error || 'server ' + r.status); e.status = r.status; throw e; }
      return r; } finally { clearTimeout(to); }
  }
  let busy = false, again = false, wait = 0, timer = null;
  const ups = new Set();
  function kick() { if (busy) { again = true; return; } clearTimeout(timer); timer = setTimeout(run, wait); }
  async function run() {
    if (busy) return; busy = true; again = false;
    try {
      const go = async () => { for (const ev of (await all('events')).sort((a, b) => b.t - a.t)) if (!ev.remote && !ev.held) await push(ev.id); };
      if (navigator.locks) await navigator.locks.request('sparrow-stop-upload', go); else await go();
      wait = 0;
    } catch (e) { wait = Math.min(30000, (wait || 1000) * 2); again = true; ups.forEach(f => f({ error: e.message, status: e.status })); }
    busy = false; if (again) kick();
  }
  async function push(id) {
    let ev = await get('events', id); if (!ev || (ev.up >= ev.n && (!ev.closed || ev.sent) && !ev.dirty)) return;
    const { pub, owner } = await identity(), k = await keys(id);
    if (!ev.reg) {
      const r = await (await api('/api/stops/new', { json: { id, owner: await sha(owner), wkey: await sha(k.w), rkey: await sha(k.r), pub } })).json();
      await patch(id, { reg: true, up: r.n, server_key: r.server_key });
    }
    for (;;) {
      ev = await get('events', id); if (!ev || ev.up >= ev.n) break;
      const p = await get('pieces', [id, ev.up]); if (!p) { await patch(id, { held: 'a piece is missing on this phone' }); return; }
      const m = {}; for (const f of ['seq', 'track', 't0', 't1', 'sha', 'csha', 'size', 'prev', 'sig']) m[f] = p[f];
      try {
        const r = await (await api('/api/stops/piece?e=' + id + '&m=' + b64u(JSON.stringify(m)), { method: 'POST', body: p.data, headers: { 'Content-Type': 'application/octet-stream' } }, k.w)).json();
        if (r.head !== p.head) throw new Error('the server answered for a different piece');
        p.recv = r.recv; p.receipt = r.receipt; await put('pieces', p); await patch(id, { up: p.seq + 1 }); wait = 0;
      } catch (e) {
        if (e.status === 409) { await patch(id, { reg: false }); throw e; }      // ask the server where it is, then go on
        if (e.status === 507) { await patch(id, { held: e.message }); return; }
        throw e;
      }
      ups.forEach(f => f({ id, up: p.seq + 1, n: ev.n }));
    }
    ev = await get('events', id);
    if (ev && (ev.dirty || (ev.closed && !ev.sent))) {
      const meta = b64(await encrypt(id, id + '|meta', enc.encode(JSON.stringify(ev.meta || {}))));
      await api('/api/stops/close', { json: { id, meta, closed: !!ev.closed } }, k.w);
      await patch(id, { sent: !!ev.closed, dirty: false });
    }
  }
  async function close(ev) { await settled(ev); ev.closed = true; await patch(ev.id, { closed: true }); kick(); }
  async function saveMeta(id, meta) { await patch(id, { meta, dirty: true }); kick(); }

  // ---------- reading back ----------
  async function events() {
    const mine = {}; for (const e of await all('events')) mine[e.id] = e;
    try {
      const { owner } = await identity(), r = await (await api('/api/stops/list', { ms: 8000 }, owner)).json();
      for (const s of r.events) {
        const e = mine[s.id];
        if (e) { e.del_at = s.del_at; if (!e.up && s.n) e.up = s.n; continue; }
        let meta = {}; try { if (s.meta) meta = JSON.parse(dec.decode(await decrypt(s.id, s.id + '|meta', unb64(s.meta)))); } catch (x) {}
        const n = { id: s.id, n: s.n, up: s.n, head: s.head, t: s.created * 1000, bytes: s.bytes, closed: !!s.closed, meta, remote: true, reg: true, sent: true, del_at: s.del_at, server_key: r.server_key };
        mine[s.id] = n;
      }
    } catch (e) { /* no signal: show what is on the phone */ }
    return Object.values(mine).sort((a, b) => b.t - a.t);
  }
  async function links(ev) {
    if (!ev.remote) { const { pub } = await identity();
      return { pub, server_key: ev.server_key, links: (await all('pieces', IDBKeyRange.bound([ev.id, 0], [ev.id, 1e9]))) }; }
    const r = await (await api('/api/stops/log/' + ev.id, {}, (await keys(ev.id)).r)).json();
    r.links.forEach(l => { l.eid = ev.id; }); return r;
  }
  async function read(ev, l) {
    const ct = l.data ? await l.data.arrayBuffer() : await (await api('/api/stops/piece/' + ev.id + '/' + l.seq, {}, (await keys(ev.id)).r)).arrayBuffer();
    if (await sha(ct) !== l.csha) throw new Error('piece ' + l.seq + ' does not match its seal');
    const p = await decrypt(ev.id, aadOf(ev.id, l.seq, l.track), ct);
    if (await sha(p) !== l.sha) throw new Error('piece ' + l.seq + ' does not match its seal');
    return p;
  }
  /* Checks the chain itself. Returns {ok, n, receipts, unsent, why, time}. Contents are checked in read(). */
  async function verify(ev, log) {
    const imp = (raw, alg) => crypto.subtle.importKey(raw[0], raw[1], alg, false, ['verify']);
    const out = { ok: true, n: log.links.length, receipts: 0, unsent: 0, checkedReceipts: true };
    const bad = w => { out.ok = false; out.why = out.why || w; };
    const pk = await imp(['spki', unb64(log.pub)], { name: 'ECDSA', namedCurve: 'P-256' });
    let sk = null; try { sk = await imp(['raw', unb64(log.server_key)], { name: 'Ed25519' }); } catch (e) { out.checkedReceipts = false; }
    let prev = '0'.repeat(64), i = 0;
    for (const l of log.links) {
      const text = linkText(l);
      if (l.seq !== i || l.prev !== prev || await sha(text) !== l.head) bad('the chain is broken at piece ' + i);
      else if (!await crypto.subtle.verify({ name: 'ECDSA', hash: 'SHA-256' }, pk, unb64(l.sig), enc.encode(text))) bad('the signature on piece ' + i + ' is wrong');
      if (l.receipt) { out.receipts++; out.first = out.first || l.recv; out.last = l.recv;
        if (sk && !await crypto.subtle.verify('Ed25519', sk, unb64(l.receipt), enc.encode(['sparrow-stop-receipt-1', ev.id, l.seq, l.head, l.recv].join('|')))) bad('the server receipt for piece ' + i + ' is wrong');
      } else out.unsent++;
      prev = l.head; i++;
    }
    out.head = prev; return out;
  }
  async function remove(ev, undo) {
    if (ev.reg) return (await api('/api/stops/delete', { json: { id: ev.id, undo: !!undo } }, (await keys(ev.id)).w)).json();
    for (const p of await all('pieces', IDBKeyRange.bound([ev.id, 0], [ev.id, 1e9]))) await del('pieces', [p.eid, p.seq]);
    await del('events', ev.id); return { ok: true, now: true };
  }
  async function forget(id) {          // the server finished a waited-out deletion: drop the phone's copy too
    for (const p of await tx('pieces', 'readonly', o => o.getAllKeys(IDBKeyRange.bound([id, 0], [id, 1e9])))) await del('pieces', p);
    await del('events', id);
  }

  // ---------- rolling speed log: the last 15 minutes, on this phone only ----------
  const KEEP = 15 * 60000;
  const Log = { on: false, fixes: [], motion: [], sink: null, last: null, acc: null,
    fix(pos) {
      const c = pos.coords, n = v => v == null || isNaN(v) ? null : v, r = (v, d) => v == null ? null : +v.toFixed(d);
      const f = { t: Math.round(pos.timestamp), lat: r(c.latitude, 7), lon: r(c.longitude, 7), acc: r(n(c.accuracy), 1), spd: r(n(c.speed), 2), hdg: r(n(c.heading), 1), alt: r(n(c.altitude), 1) };
      if (this.last && f.t <= this.last.t) return; this.last = f; this.fixes.push(f);
    },
    start() {
      if (this.on) return; this.on = true; let lt = 0;
      addEventListener('devicemotion', e => { const a = e.accelerationIncludingGravity, t = Date.now(); if (!a || a.x == null || t - lt < 190) return; lt = t;
        this.motion.push([t, +a.x.toFixed(2), +a.y.toFixed(2), +a.z.toFixed(2)]); });
      setInterval(() => this.flush(), 4000); addEventListener('pagehide', () => this.flush());
    },
    async flush() {
      if (!this.fixes.length && !this.motion.length) return;
      const b = { t: Date.now(), fixes: this.fixes, motion: this.motion }; this.fixes = []; this.motion = [];
      if (this.sink) return this.sink(b);
      try { await put('log', b); await tx('log', 'readwrite', o => o.delete(IDBKeyRange.upperBound(Date.now() - KEEP))); } catch (e) {}
    },
    async take() {               // lock the buffer: everything before the tap
      await this.flush(); const rows = await all('log').catch(() => []);
      await tx('log', 'readwrite', o => o.clear()).catch(() => {});
      const cut = Date.now() - KEEP;
      return { pre: true, fixes: [].concat(...rows.map(r => r.fixes)).filter(f => f.t > cut).sort((a, b) => a.t - b.t), motion: [].concat(...rows.map(r => r.motion)).filter(m => m[0] > cut) };
    } };

  const Core = window.StopCore = { sha, hex, b64, unb64, linkText, identity, code, useCode, keys, create, seal, settled, close, saveMeta, patch, events, links, read, verify, remove, forget, api, kick, get, put, all, del, tx, Log, onUpload: f => { ups.add(f); return () => ups.delete(f); } };
  addEventListener('online', () => { wait = 0; kick(); });
  // an upload the server had no room for is tried again on the next visit
  setTimeout(async () => { try { for (const e of await all('events')) if (e.held && !/missing/.test(e.held)) await patch(e.id, { held: null }); } catch (x) {} kick(); }, 3000);              // finish what an earlier page could not send
})();
