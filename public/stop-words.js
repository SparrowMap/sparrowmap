/* Speech to text for a saved stop, on the phone itself: the sound is never sent anywhere.
 * Whisper (OpenAI, MIT) through transformers.js (Apache-2.0), both served from this site.
 * Speakers are told apart by voice pitch and tone only, for this one recording. No voice is ever
 * stored or compared with anything else, and the page calls the result a draft. */
import { pipeline, env } from '/vendor/transformers.min.js';
env.allowRemoteModels = false; env.allowLocalModels = true; env.localModelPath = '/vendor/whisper/'; env.useBrowserCache = true;
env.backends.onnx.wasm.wasmPaths = '/vendor/'; env.backends.onnx.wasm.numThreads = 1;
const SR = 16000, HOP = 320;
let asr = null;

// Talk / no talk every 20 ms, against the recording's own noise floor.
function talk(x) {
  const n = Math.floor(x.length / HOP), e = new Float32Array(n);
  for (let i = 0; i < n; i++) { let s = 0, p = x[i * HOP]; for (let j = i * HOP + 1; j < (i + 1) * HOP; j++) { const d = x[j] - 0.9 * p; p = x[j]; s += d * d; } e[i] = 10 * Math.log10(s / HOP + 1e-10); }
  const s = Array.from(e).sort((a, b) => a - b), lo = s[Math.floor(n * 0.15)], hi = s[Math.floor(n * 0.97)], th = lo + Math.max(5, (hi - lo) * 0.3), on = [];
  for (let i = 0; i < n; i++) if (e[i] > th) { const l = on[on.length - 1]; if (l && i - l[1] <= 16) l[1] = i; else on.push([i, i]); }
  return on.filter(r => r[1] - r[0] >= 6).map(r => [Math.max(0, r[0] - 5) * HOP / SR, Math.min(n, r[1] + 7) * HOP / SR]);
}
const MEL = (() => { const f = k => 700 * (Math.exp(k / 1127) - 1), m = 1127 * Math.log(1 + 4000 / 700), P = []; for (let i = 0; i < 26; i++) P.push(Math.round(f(m * i / 25) / (SR / 512))); return P; })();
function voice(x, a, b) {                 // pitch + average tone colour of one stretch of speech
  const F = [], P = []; const re = new Float32Array(257);
  for (let o = Math.floor(a * SR); o + 640 < b * SR && o + 640 < x.length; o += 480) {
    let en = 0; for (let i = 0; i < 640; i++) en += x[o + i] * x[o + i]; if (en / 640 < 1e-6) continue;
    let bl = 0, bv = 0; for (let L = 45; L <= 228; L++) { let c = 0, q = 0; for (let i = 0; i < 400; i++) { c += x[o + i] * x[o + i + L]; q += x[o + i + L] * x[o + i + L]; } let z = 0; for (let i = 0; i < 400; i++) z += x[o + i] * x[o + i]; c /= Math.sqrt(q * z) + 1e-9; if (c > bv + 0.02) { bv = c; bl = L; } }
    if (bv < 0.6) continue; P.push(SR / bl);
    for (let k = 0; k <= 130; k++) { let r = 0, m = 0; for (let i = 0; i < 512; i += 1) { const w = 0.5 - 0.5 * Math.cos(2 * Math.PI * i / 511), t = 2 * Math.PI * k * i / 512; r += x[o + i] * w * COS[(k * i) & 511]; m += x[o + i] * w * COS[(k * i + 128) & 511]; } re[k] = r * r + m * m; }
    const M = []; for (let j = 0; j < 24; j++) { let s = 0; for (let k = MEL[j]; k <= Math.max(MEL[j], MEL[j + 2]); k++) s += re[k] || 0; M.push(Math.log(s + 1e-9)); }
    const C = []; for (let c = 1; c <= 10; c++) { let s = 0; for (let j = 0; j < 24; j++) s += M[j] * Math.cos(Math.PI * c * (j + 0.5) / 24); C.push(s / 24); } F.push(C);
  }
  if (F.length < 4) return null; P.sort((p, q) => p - q);
  return [Math.log2(P[P.length >> 1]) * 3, ...F[0].map((_, i) => F.reduce((s, f) => s + f[i], 0) / F.length * 1.2)];
}
const COS = new Float32Array(512).map((_, i) => Math.cos(2 * Math.PI * i / 512));
function who(x, seg) {
  const V = seg.map(s => voice(x, s.a, s.b)), d = (p, q) => Math.hypot(...p.map((v, i) => v - q[i])); let G = [];
  V.forEach((v, i) => { if (v) G.push({ m: v, w: seg[i].b - seg[i].a, ids: [i] }); });
  const all = G.slice(); 
  for (;;) { let b = [1e9]; for (let i = 0; i < G.length; i++) for (let j = i + 1; j < G.length; j++) { const q = d(G[i].m, G[j].m) * Math.sqrt(2 * G[i].w * G[j].w / (G[i].w + G[j].w)) ** 0.5; if (q < b[0]) b = [q, i, j]; }
    if (G.length <= 1 || (G.length <= 4 && b[0] > 1.5)) break; const [, i, j] = b, A = G[i], B = G[j], w = A.w + B.w; G.splice(j, 1); G[i] = { m: A.m.map((v, k) => (v * A.w + B.m[k] * B.w) / w), w, ids: A.ids.concat(B.ids) }; }
  const out = seg.map(() => -1); G.sort((a, b) => Math.min(...a.ids) - Math.min(...b.ids)).forEach((g, k) => g.ids.forEach(i => { out[i] = k; }));
  return out.map((s, i) => s >= 0 ? s : Math.max(0, out[i - 1] ?? 0));
}
onmessage = async ({ data }) => {
  try {
    if (!asr) asr = await pipeline('automatic-speech-recognition', data.model || 'base.en', { quantized: true, progress_callback: p => p.status === 'progress' && postMessage({ load: p.file, pct: p.progress }) });
    const x = data.pcm; let peak = 0; for (const v of x) peak = Math.max(peak, Math.abs(v)); if (peak > 0.001 && peak < 0.5) for (let i = 0; i < x.length; i++) x[i] *= 0.5 / peak;
    const T = talk(x), W = []; for (const t of T) { const l = W[W.length - 1]; if (l && t[1] - l[0] < 27 && t[0] - l[1] < 3) l[1] = t[1]; else if (t[1] - t[0] > 27) for (let a = t[0]; a < t[1]; a += 27) W.push([a, Math.min(t[1], a + 27)]); else W.push(t.slice()); }
    const S = [];
    for (let i = 0; i < W.length; i++) {
      const [a, b] = W[i], r = await asr(x.slice(Math.floor(a * SR), Math.ceil(b * SR)), { return_timestamps: true, max_new_tokens: 220 });
      for (const c of r.chunks || []) { const text = c.text.trim(); if (!text || /^[\[(].*[\])]$|^[.\s]+$/.test(text)) continue;
        let s = a + (c.timestamp[0] || 0), e = Math.min(b, a + (c.timestamp[1] ?? (b - a))); if (e <= s) e = Math.min(b, s + 1);
        // Two people in one line: cut at the silences when there are as many as there are sentence ends.
        const parts = text.match(/[^.?!]+[.?!]+["']?\s*|[^.?!]+$/g) || [text], runs = T.filter(t => t[1] > s + 0.15 && t[0] < e - 0.15);
        if (parts.length > 1 && runs.length === parts.length) parts.forEach((p, k) => S.push({ a: Math.max(s, runs[k][0]), b: Math.min(e, runs[k][1]), text: p.trim() }));
        else { const len = parts.reduce((n, p) => n + p.length, 0); let q = s; for (const p of parts) { const w = (e - s) * p.length / len; let z = q + w; const g = T.slice(1).map((t, k) => (t[0] + T[k][1]) / 2).find(g => Math.abs(g - z) < 0.9 && g > q); if (g) z = g; S.push({ a: q, b: z, text: p.trim() }); q = z; } } }
      postMessage({ done: i + 1, of: W.length });
    }
    for (const s of S) { const r = T.find(t => t[1] > s.a + 0.1); if (r && r[0] > s.a && r[0] < s.b) s.a = r[0]; }
    const k = who(x, S); postMessage({ words: S.map((s, i) => ({ a: s.a, b: s.b, text: s.text, s: k[i] })) });
  } catch (e) { postMessage({ error: e.message || String(e) }); }
};
