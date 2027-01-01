/* Finds faces and vehicles to cover in a video made for sharing. Runs on the phone; nothing is sent.
 * It finds WHERE a face is, never WHOSE. YuNet (MIT, OpenCV Zoo) and the yolo11s the camera app already uses. */
importScripts('/vendor/ort.wasm.min.js');
ort.env.wasm.wasmPaths = '/vendor/'; ort.env.wasm.numThreads = 1; ort.env.logLevel = 'error';
const C = 320, N = 640, cv = new OffscreenCanvas(N, N), g = cv.getContext('2d', { willReadFrequently: true }); let face, car;
const load = u => ort.InferenceSession.create(u, { executionProviders: ['wasm'], graphOptimizationLevel: 'all' });
function put(b, N) { const k = Math.min(N / b.width, N / b.height), w = b.width * k, h = b.height * k, x = (N - w) / 2, y = (N - h) / 2; g.fillStyle = '#727272'; g.fillRect(0, 0, N, N); g.drawImage(b, x, y, w, h); return { x, y, w, h, d: g.getImageData(0, 0, N, N).data }; }
function nms(L) { L.sort((a, b) => b.s - a.s); const o = []; for (const a of L) if (!o.some(b => { const w = Math.min(a.x + a.w, b.x + b.w) - Math.max(a.x, b.x), h = Math.min(a.y + a.h, b.y + b.h) - Math.max(a.y, b.y); return w > 0 && h > 0 && w * h > 0.45 * (a.w * a.h + b.w * b.h - w * h); })) o.push(a); return o; }
const norm = (L, p) => nms(L).map(b => ({ k: b.k, s: b.s, x: (b.x - p.x) / p.w, y: (b.y - p.y) / p.h, w: b.w / p.w, h: b.h / p.h }));
async function faces(p) {
  const f = new Float32Array(3 * N * N); for (let i = 0; i < N * N; i++) { f[i] = p.d[i * 4 + 2]; f[i + N * N] = p.d[i * 4 + 1]; f[i + 2 * N * N] = p.d[i * 4]; }
  const o = await face.run({ [face.inputNames[0]]: new ort.Tensor('float32', f, [1, 3, N, N]) }), L = [];
  for (const s of [8, 16, 32]) { const c = o['cls_' + s].data, j = o['obj_' + s].data, b = o['bbox_' + s].data, n = N / s;
    for (let i = 0; i < n * n; i++) { const q = Math.sqrt(Math.min(1, Math.max(0, c[i])) * Math.min(1, Math.max(0, j[i]))); if (q < 0.5) continue; const w = Math.exp(b[i * 4 + 2]) * s, h = Math.exp(b[i * 4 + 3]) * s; L.push({ k: 'face', s: q, w, h, x: (i % n + b[i * 4]) * s - w / 2, y: (Math.floor(i / n) + b[i * 4 + 1]) * s - h / 2 }); } }
  return norm(L, p);
}
async function cars(p) { const N = C;   // this model file is fixed at 320 x 320
  const f = new Float32Array(3 * N * N); for (let i = 0; i < N * N; i++) for (let c = 0; c < 3; c++) f[i + c * N * N] = p.d[i * 4 + c] / 255;
  const o = await car.run({ images: new ort.Tensor('float32', f, [1, 3, N, N]) }), t = o[car.outputNames[0]], d = t.data, n = t.dims[2], L = [];
  for (let i = 0; i < n; i++) { let s = 0; for (const c of [2, 3, 5, 7]) s = Math.max(s, d[(4 + c) * n + i]); if (s < 0.3) continue; const w = d[2 * n + i], h = d[3 * n + i]; L.push({ k: 'car', s, w, h, x: d[i] - w / 2, y: d[n + i] - h / 2 }); }
  return norm(L, p);
}
onmessage = async ({ data: m }) => { try { if (!face) face = await load('/vendor/yunet.onnx'); if (m.cars && !car) car = await load('/vendor/yolo11s.onnx');
  const b = await faces(put(m.bmp, N)); if (m.cars) b.push(...await cars(put(m.bmp, C))); m.bmp.close(); postMessage({ id: m.id, boxes: b }); } catch (e) { postMessage({ id: m.id, error: e.message || String(e) }); } };
