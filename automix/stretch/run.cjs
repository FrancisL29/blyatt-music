/* Estira audio offline con Signalsmith Stretch: cambia el tempo SIN cambiar el tono (como el "key lock" de un DJ).
   node run.cjs job.json
   job = { in: archivo float32 (canales seguidos, cada uno nIn muestras), nIn, ch, sr,
           pos: archivo float64 con la posicion en la entrada (en muestras, puede ser fraccionaria) al principio de
                cada bloque de salida de `block` muestras (K+1 valores para K bloques),
           block, out: archivo float32 de salida (canales seguidos, K*block muestras cada uno) }
   La salida queda alineada: la muestra j de la salida es el contenido de la posicion pos(j) de la entrada. */
"use strict";
const fs = require("fs");
const path = require("path");
const factory = require(path.join(__dirname, "core.cjs"));

(async () => {
  const job = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
  const { ch, sr, nIn, block: B } = job;
  const raw = fs.readFileSync(job.in), inp = [];
  for (let c = 0; c < ch; c++) inp.push(new Float32Array(raw.buffer, raw.byteOffset + c * nIn * 4, nIn));
  const pb = fs.readFileSync(job.pos), pos = new Float64Array(pb.buffer.slice(pb.byteOffset, pb.byteOffset + pb.length));
  const K = pos.length - 1;
  const M = await factory();
  M._presetDefault(ch, sr);
  M._setTransposeSemitones(0, 8000 / sr);
  const inLat = M._inputLatency(), outLat = M._outputLatency();
  // posicion de la entrada en el instante de salida u (muestras), extrapolando con la ultima velocidad
  const rEnd = (pos[K] - pos[K - 1]) / B || 1, r0 = (pos[1] - pos[0]) / B || 1;
  const at = (u) => {
    if (u <= 0) return pos[0] + u * r0;
    const k = Math.floor(u / B);
    if (k >= K) return pos[K] + (u - K * B) * rEnd;
    return pos[k] + (pos[k + 1] - pos[k]) * (u - k * B) / B;
  };
  let maxIn = 0;
  for (let k = 0; k < K; k++) maxIn = Math.max(maxIn, pos[k + 1] - pos[k]);
  const seekLen = inLat + outLat;
  const len = Math.max(seekLen, Math.ceil(maxIn * 1.5) + 8, B);
  const ptr = M._setBuffers(ch, len);
  const heap = () => (M.exports ? M.exports.memory.buffer : M.HEAP8.buffer);
  const bufIn = (c, n) => new Float32Array(heap(), ptr + len * 4 * c, n);
  const bufOut = (c, n) => new Float32Array(heap(), ptr + len * 4 * (c + ch), n);
  // copia la entrada [a, a+n) (redondeada a muestras; fuera del audio = silencio) a los buffers de entrada
  const fill = (a, n) => {
    for (let c = 0; c < ch; c++) {
      const d = bufIn(c, n), src = inp[c];
      for (let i = 0; i < n; i++) { const j = a + i; d[i] = j >= 0 && j < nIn ? src[j] : 0; }
    }
  };
  // la salida emitida va outLat (muestras de salida) por detras de lo procesado y lo procesado va inLat (muestras de
  // entrada) por detras de lo consumido: se arranca outLat antes (y se tira ese trozo) y la entrada se consume hasta
  // pos(u + outLat) + inLat. Medido con rafagas de ruido a velocidad 1, 0.94, 1.06 y en rampa
  const feed = (u) => Math.round(at(u + outLat)) + inLat;
  let consumed = feed(-outLat);
  fill(consumed - seekLen, seekLen);
  M._seek(seekLen, Math.max(.05, r0));
  const total = K * B, out = [];
  for (let c = 0; c < ch; c++) out.push(new Float32Array(total));
  let u = -outLat, w = 0;   // u: instante de salida (muestras) del principio del bloque; w: muestras ya escritas
  while (w < total) {
    const n = B;
    const need = feed(u + n), nIn2 = Math.max(0, Math.min(len, need - consumed));
    fill(consumed, nIn2); consumed += nIn2;
    M._process(nIn2, n);
    for (let c = 0; c < ch; c++) {
      const o = bufOut(c, n);
      for (let i = 0; i < n; i++) { const j = u + i; if (j >= 0 && j < total) out[c][j] = o[i]; }
    }
    u += n; w = Math.max(0, u);
  }
  const ob = Buffer.alloc(total * 4 * ch);
  for (let c = 0; c < ch; c++) Buffer.from(out[c].buffer).copy(ob, c * total * 4);
  fs.writeFileSync(job.out, ob);
})().catch((e) => { console.error(String(e && e.stack || e)); process.exit(1); });
