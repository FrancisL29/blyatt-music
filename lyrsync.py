"""Letra solo texto -> letra palabra a palabra, para cualquier cancion.

Algunas canciones solo tienen la letra sin tiempos en todas las fuentes (LRCLIB "plainLyrics"): se veia como una
lista de texto sin sincronia. Aqui se sincroniza con la propia cancion, como hace el karaoke: la voz se separa con
Spleeter (ONNX) y wav2vec2 (CTC, ONNX) dice cuando suena cada letra; un alineado forzado de toda la letra a la vez
coloca cada palabra. El resultado se guarda en disco (DATA/lyrsync/<videoId>.json): se calcula una sola vez.

Todo en un proceso aparte de prioridad baja (la pantalla y el servidor no se traban) que se cierra solo cuando no
tiene trabajo. Mismos modelos que el karaoke (DATA/models): si faltan se descargan una vez (~165 MB).
"""
import hashlib
import json
import os
import queue
import shutil
import subprocess
import sys
import tarfile
import threading
import time

APP = None   # app.py
K = None     # karaoke.py (modelos, alineado CTC)
_Q = queue.Queue()
_ST = {}          # vid -> "queued" | "run" | ("fail", hasta) ; lo hecho esta en disco
_LOCK = threading.Lock()
_WORKER = [None]
_PROC = [None]    # (proceso, conexion)
IDLE_EXIT = 120   # s sin trabajo: el proceso de IA se cierra (libera ~400 MB)
MAX_SECS = 12 * 60


def _dir():
    d = os.path.join(APP.DATA, "lyrsync")
    os.makedirs(d, exist_ok=True)
    return d


def sig(lyr):
    """Huella del texto: si la fuente cambia la letra, se vuelve a sincronizar."""
    txt = "\n".join((l.get("text") or "") for l in lyr.get("lines") or [])
    return hashlib.sha1(txt.encode("utf-8")).hexdigest()[:16]


def _path(vid):
    return os.path.join(_dir(), vid + ".json")


def get(vid, lyr):
    """La version sincronizada (o None). Sin bloquear: si aun no esta, se pone en cola."""
    s = sig(lyr)
    try:
        with open(_path(vid), encoding="utf-8") as f:
            d = json.load(f)
        if d.get("sig") == s:
            return d.get("lyrics")
    except (OSError, ValueError):
        pass
    with _LOCK:
        st = _ST.get(vid)
        if isinstance(st, tuple) and time.time() < st[1]:
            return None   # fallo hace poco (sin voz que alinear, sin red...): no se reintenta en bucle
        if st in ("queued", "run"):
            return None
        _ST[vid] = "queued"
    _Q.put((vid, lyr, s))
    if not (_WORKER[0] and _WORKER[0].is_alive()):
        _WORKER[0] = threading.Thread(target=_worker, daemon=True)
        _WORKER[0].start()
    return None


def pending(vid):
    return _ST.get(vid) in ("queued", "run")


def _models():
    """Rutas de los modelos (descargandolos si faltan; bloquea: solo lo llama el hilo de trabajo)."""
    md = os.path.join(APP.DATA, "models")
    spl = os.path.join(md, K.SPLEETER["dir"])
    if not os.path.isfile(os.path.join(spl, "accompaniment.onnx")):
        tb, got = K._download(K.SPLEETER, None), []
        with tarfile.open(tb, "r:bz2") as t:
            for mem in t.getmembers():
                name = os.path.basename(mem.name)
                if mem.isfile() and name in ("vocals.onnx", "accompaniment.onnx"):
                    os.makedirs(spl, exist_ok=True)
                    out = os.path.join(spl, name)
                    with t.extractfile(mem) as src, open(out + ".part", "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    got.append(out)
        for out in sorted(got, key=lambda x: x.endswith("accompaniment.onnx")):
            K._retry(os.replace, out + ".part", out)
        try:
            os.remove(tb)
        except OSError:
            pass
    return {"spl": spl, "w2v": K._download(K.W2V, None)}


def _call(paths, msg):
    """Trabajo en el proceso de IA (se arranca si no esta)."""
    p = _PROC[0]
    if p is None or not p[0].is_alive():
        import multiprocessing as mp
        ctx = mp.get_context("spawn")
        a, b = ctx.Pipe()
        pr = ctx.Process(target=_child, args=(b, paths), daemon=True)
        pr.start()
        p = _PROC[0] = (pr, a)
    p[1].send(msg)
    r = p[1].recv()
    if isinstance(r, Exception):
        raise r
    return r


def _worker():
    while True:
        try:
            vid, lyr, s = _Q.get(timeout=IDLE_EXIT)
        except queue.Empty:
            p = _PROC[0]
            if p and p[0].is_alive():
                try:
                    p[1].send(None)
                except Exception:
                    pass
            _PROC[0] = None
            if _Q.empty():
                return
            continue
        with _LOCK:
            _ST[vid] = "run"
        t = time.time()
        try:
            out = _sync(vid, lyr)
            with open(_path(vid) + ".part", "w", encoding="utf-8") as f:
                json.dump({"sig": s, "lyrics": out, "t": int(time.time()), "secs": round(time.time() - t, 1)}, f)
            os.replace(_path(vid) + ".part", _path(vid))
            with _LOCK:
                _ST.pop(vid, None)
            print("[lyrsync] %s: %d lineas en %.0f s" % (vid, len(out["lines"]), time.time() - t), flush=True)
        except Exception as e:
            with _LOCK:
                _ST[vid] = ("fail", time.time() + (6 * 3600 if isinstance(e, ValueError) else 600))
            print("[lyrsync] %s: %s" % (vid, e), flush=True)


def _sync(vid, lyr):
    lines = [l for l in lyr.get("lines") or [] if (l.get("text") or "").strip()]
    texts = [l["text"].strip() for l in lines]
    if sum(1 for x in texts if K._toks(x)) < max(3, .6 * len(texts)):
        raise ValueError("letra sin texto alineable (otro alfabeto)")
    paths = _models()
    fp = APP._audio_file(vid)
    times = _call(paths, ("align", fp, texts))
    if not times:
        raise ValueError("no se pudo alinear")
    out = []
    for txt, tw in zip(texts, times):
        ws = K._words_of(txt)
        if not tw:
            continue
        syl = K._syllabus(ws, tw)
        out.append({"time": syl[0]["time"], "duration": syl[-1]["time"] + syl[-1]["duration"] - syl[0]["time"],
                    "text": txt, "syllabus": syl})
    if len(out) < .8 * len(lines):
        raise ValueError("alineado incompleto")
    return {"type": "Word", "lines": out, "source": lyr.get("source"), "auto": True}


# ------------------------------------------------------------------ proceso de IA
def _child(conn, paths):
    try:
        if sys.platform == "win32":
            import ctypes
            k32 = ctypes.windll.kernel32
            k32.SetPriorityClass(k32.GetCurrentProcess(), 0x40)   # IDLE: la pantalla y el audio primero
        else:
            os.nice(15)
    except Exception:
        pass
    import karaoke as k
    m = {}
    while True:
        try:
            if not conn.poll(IDLE_EXIT + 30):
                return
            msg = conn.recv()
        except (EOFError, OSError):
            return
        if msg is None:
            return
        try:
            if "spl" not in m:
                m["spl"] = _Spl2(k, paths["spl"])
                m["w2v"] = _sess(paths["w2v"])
            conn.send(_align(k, m, *msg[1:]))
        except Exception as e:
            conn.send(RuntimeError(str(e)[:300]))


def _sess(path):
    import onnxruntime as ort
    so = ort.SessionOptions()
    so.log_severity_level = 3
    so.intra_op_num_threads = max(1, (os.cpu_count() or 4) // 2)   # la mitad: el resto sigue libre
    so.add_session_config_entry("session.intra_op.allow_spinning", "0")
    return ort.InferenceSession(path, so, providers=["CPUExecutionProvider"])


class _Spl2:
    def __init__(self, k, d):
        import numpy as np
        self.np, self.k = np, k
        self.v = _sess(os.path.join(d, "vocals.onnx"))
        self.a = _sess(os.path.join(d, "accompaniment.onnx"))
        self.win = (0.5 - 0.5 * np.cos(2 * np.pi * np.arange(k.SP_N) / k.SP_N)).astype(np.float32)

    run = None   # se toma prestado el de karaoke._Spl (misma STFT y mascara)


def _decode(np, fp, sr):
    kw = {"creationflags": 0x08000000} if sys.platform == "win32" else {}
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", fp, "-t", str(MAX_SECS), "-f", "f32le", "-ac", "2", "-ar", str(sr), "-"],
                       capture_output=True, timeout=180, **kw)
    if r.returncode != 0 or not r.stdout:
        raise IOError("no se pudo decodificar el audio")
    return np.frombuffer(r.stdout, np.float32).reshape(-1, 2).T.copy()


def _align(k, m, fp, texts):
    import numpy as np
    spl = m["spl"]
    mix = _decode(np, fp, k.SR)
    N = mix.shape[1]
    if N < k.SR * 10:
        raise ValueError("audio demasiado corto")
    N2, H, T = k.SP_N // 2, k.SP_H, k.SP_T
    xpad = np.pad(mix, ((0, 0), (N2, N2 + T * H)), mode="constant")
    xpad[:, :N2] = mix[:, N2:0:-1]
    nfr = 1 + N // H
    win2 = ((0.5 - 0.5 * np.cos(2 * np.pi * np.arange(k.SP_N) / k.SP_N)) ** 2).astype(np.float32)
    env = np.zeros(xpad.shape[1], np.float32)
    for q in range(k.SP_N // H):
        env[q * H: q * H + nfr * H] += np.tile(win2[q * H:(q + 1) * H], nfr)
    out = np.zeros_like(xpad)
    for f0 in range(0, nfr, T):
        f1 = min(nfr, f0 + T)
        ola = k._Spl.run(spl, xpad[:, f0 * H: (f1 - 1) * H + k.SP_N], f1 - f0)
        out[:, f0 * H: f0 * H + ola.shape[1]] += ola
    ins = out[:, N2:N2 + N] / np.maximum(env[N2:N2 + N], 1e-6)
    voc = (mix - ins).mean(axis=0)
    del out, xpad, ins, mix
    v16 = k._to16(np, voc, 0)[1]
    E = np.concatenate([k._emis(m["w2v"], v16[a:a + 30 * 16000]) for a in range(0, len(v16), 30 * 16000)
                        if len(v16[a:a + 30 * 16000]) > 1600])
    words = [w for x in texts for w in k._words_of(x)]
    times = k._place(np, E, 0, words, [], k.ALIGN_BIAS_SPL)
    if not times:
        return None
    res, i = [], 0
    for x in texts:
        n = len(k._words_of(x))
        res.append([(round(a, 3), round(b, 3)) for a, b in times[i:i + n]])
        i += n
    return res
