"""Volumen de la voz de la cancion que suena (como "Sing" de Apple Music): de la voz normal a solo la instrumental.

El servidor NO manda audio: manda por bloques de ~12 s la mascara de Spleeter (cuanto de cada frecuencia, en cada
instante, es instrumental). El reproductor la aplica sobre su propio audio ya descodificado (misma STFT) y saca la
voz exacta de sus mismas muestras; la voz se resta de la cancion en sincronia de muestra (Web Audio), asi que al
quitarla del todo no queda eco ni desfase. Una mascara (un canal, 16 niveles, comprimida) ocupa ~100 KB por bloque.

Medido: un bloque tarda ~0.6 s en un PC y ~2 s en el servidor del telefono (Unisoc T606, 6 hilos): de 6 a 20 veces
mas rapido que la cancion. En frio (arrancar el proceso, cargar el modelo, descodificar) el primero tarda 3 s en el
PC y ~7 s en el telefono: por eso el reproductor pide el bloque que suena en cuanto se abre la letra.
Todo en un proceso aparte de prioridad baja (el resto del servidor no se traba) que se cierra solo sin trabajo.
Lo calculado se guarda en disco (DATA/vox/<videoId>/<bloque>.z): la segunda vez es inmediato.
"""
import os
import sys
import threading
import time

APP = None   # app.py
K = None     # karaoke.py (modelos)
N, H, F, T = 4096, 1024, 1024, 512   # STFT y bloque de Spleeter (los mismos que el karaoke)
SR = 44100
LEVELS = 15
MAX_SECS = 12 * 60
IDLE_EXIT = 600   # s sin trabajo: el proceso de IA se cierra (libera ~400 MB); vivo, el primer bloque no espera
CACHE_MB = 400
_LOCK = threading.Lock()
_JOBS = {}         # (vid, b) -> {"ev": Event, "t": cuando se pidio, "r": resultado | Exception}
_LAST = {}         # vid -> cuando se pidio algo de ella por ultima vez (la que suena va primero)
_WAKE = threading.Event()
_WORKER = [None]
_PROC = [None]
_FAIL = {}         # vid -> (hasta, error): audio que no se pudo descodificar


def _dir(vid=None):
    d = os.path.join(APP.DATA, "vox", *([vid] if vid else []))
    os.makedirs(d, exist_ok=True)
    return d


def _models():
    """Spleeter en DATA/models (el mismo del karaoke y de la letra sincronizada); si falta, se descarga una vez."""
    import lyrsync
    if lyrsync.APP is None:
        lyrsync.K, lyrsync.APP = K, APP
    d = os.path.join(APP.DATA, "models", K.SPLEETER["dir"])
    if not os.path.isfile(os.path.join(d, "accompaniment.onnx")):
        lyrsync._models()
    return d


def get(vid, b, wait=40):
    """Mascara comprimida del bloque `b` y cuantos bloques tiene la cancion. Espera a que se calcule."""
    fp = os.path.join(_dir(vid), "%d.z" % b)
    nf = os.path.join(_dir(vid), "n")
    if os.path.isfile(fp) and os.path.isfile(nf):
        try:
            os.utime(fp)
        except OSError:
            pass
        with open(fp, "rb") as f, open(nf) as g:
            return f.read(), int(g.read())
    fail = _FAIL.get(vid)
    if fail and fail[0] > time.time():
        raise fail[1]
    key = (vid, b)
    with _LOCK:
        j = _JOBS.get(key)
        if j is None:
            j = _JOBS[key] = {"ev": threading.Event(), "t": time.time(), "r": None}
        _LAST[vid] = time.time()
        if _WORKER[0] is None:
            _WORKER[0] = threading.Thread(target=_worker, daemon=True)
            _WORKER[0].start()
    _WAKE.set()
    if not j["ev"].wait(wait):
        raise TimeoutError("la voz aun se esta calculando")
    if isinstance(j["r"], Exception):
        raise j["r"]
    return j["r"]


def _next():
    """La cancion pedida mas recientemente y, de ella, el primer bloque pendiente (el que suena antes)."""
    with _LOCK:
        todo = [k for k, j in _JOBS.items() if not j["ev"].is_set() and not j.get("run")]
        if not todo:
            return None
        k = min(todo, key=lambda k: (-_LAST.get(k[0], 0), k[1]))
        _JOBS[k]["run"] = True
        return k


def _worker():
    """Un solo hilo (siempre vivo, casi sin coste): el proceso de IA se cierra solo cuando no tiene trabajo."""
    while True:
        k = _next()
        if k is None:
            _WAKE.wait(30)
            _WAKE.clear()
            continue
        vid, b = k
        j = _JOBS[k]
        t = time.time()
        try:
            fp = APP._audio_file(vid)
            try:
                data, nb = _call(("blk", fp, b, vid))
            except (EOFError, OSError, BrokenPipeError) as e:   # el proceso se cerraba justo entonces: otra vez
                if isinstance(e, IOError) and not isinstance(e, (EOFError, BrokenPipeError, ConnectionError)):
                    raise
                _PROC[0] = None
                data, nb = _call(("blk", fp, b, vid))
            d = _dir(vid)
            with open(os.path.join(d, "%d.z.part" % b), "wb") as f:
                f.write(data)
            os.replace(os.path.join(d, "%d.z.part" % b), os.path.join(d, "%d.z" % b))
            with open(os.path.join(d, "n"), "w") as f:
                f.write(str(nb))
            j["r"] = (data, nb)
            print("[vox] %s #%d: %.2f s (%d KB)" % (vid, b, time.time() - t, len(data) // 1024), flush=True)
        except Exception as e:
            j["r"] = e if isinstance(e, (IndexError, IOError, TimeoutError)) else RuntimeError(str(e)[:200])
            if isinstance(e, IOError) and not isinstance(e, (EOFError, ConnectionError)):
                _FAIL[vid] = (time.time() + 600, j["r"])
            print("[vox] %s #%d: %s" % (vid, b, e), flush=True)
        j["ev"].set()
        threading.Timer(60, lambda key=k: _JOBS.pop(key, None)).start()   # el resultado ya esta en disco
        if b == 0:
            threading.Thread(target=_evict, daemon=True).start()


def _evict():
    """Cache acotada: fuera las canciones usadas hace mas tiempo."""
    try:
        root = _dir()
        songs = []
        for v in os.listdir(root):
            p = os.path.join(root, v)
            fs = [os.path.join(p, f) for f in os.listdir(p)]
            songs.append((max([os.path.getmtime(f) for f in fs] or [0]), sum(os.path.getsize(f) for f in fs), p, fs))
        songs.sort()
        tot = sum(s[1] for s in songs)
        for _, sz, p, fs in songs:
            if tot <= CACHE_MB << 20:
                break
            for f in fs:
                os.remove(f)
            os.rmdir(p)
            tot -= sz
    except OSError:
        pass


def _call(msg):
    p = _PROC[0]
    if p is None or not p[0].is_alive():
        import multiprocessing as mp
        ctx = mp.get_context("spawn")
        a, b = ctx.Pipe()
        pr = ctx.Process(target=_child, args=(b, _models()), daemon=True)
        pr.start()
        p = _PROC[0] = (pr, a)
    p[1].send(msg)
    r = p[1].recv()
    if isinstance(r, Exception):
        raise r
    return r


# ------------------------------------------------------------------ proceso de IA
def _child(conn, spl):
    try:
        if sys.platform == "win32":
            import ctypes
            k32 = ctypes.windll.kernel32
            k32.SetPriorityClass(k32.GetCurrentProcess(), 0x4000)   # BELOW_NORMAL: la pantalla y el audio primero
        else:
            os.nice(5)
    except Exception:
        pass
    m = None
    audio = {}   # fp -> audio descodificado (las dos ultimas canciones)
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
            if m is None:
                m = _Model(spl)
            _, fp, b, vid = msg
            if fp not in audio:
                if len(audio) >= 2:
                    audio.pop(next(iter(audio)))
                audio[fp] = _decode(m.np, fp)
            conn.send(m.block(audio[fp], b))
        except Exception as e:
            conn.send(e if isinstance(e, (IndexError, IOError)) else RuntimeError(str(e)[:300]))


def _decode(np, fp):
    import subprocess
    kw = {"creationflags": 0x08000000} if sys.platform == "win32" else {}
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", fp, "-t", str(MAX_SECS), "-f", "f32le", "-ac", "2", "-ar", str(SR), "-"],
                       capture_output=True, timeout=180, **kw)
    if r.returncode != 0 or not r.stdout:
        raise IOError("no se pudo descodificar el audio")
    x = np.frombuffer(r.stdout, np.float32).reshape(-1, 2).T
    return np.pad(x, ((0, 0), (N // 2, N)))   # el frame f va centrado en la muestra f*H


class _Model:
    def __init__(self, d):
        import numpy as np
        import onnxruntime as ort
        self.np = np
        so = ort.SessionOptions()
        so.log_severity_level = 3
        # PC: la mitad de los nucleos (la pantalla y el resto siguen libres). Telefono-servidor (8 nucleos pequenos, sin
        # pantalla que cuidar): medido, con 4 hilos sin espera activa un bloque tardaba 3.2 s; con 6, 1.4 s
        nc = os.cpu_count() or 4
        so.intra_op_num_threads = max(1, nc // 2) if sys.platform == "win32" else max(2, nc - 2)
        so.add_session_config_entry("session.intra_op.allow_spinning", "0")
        self.v = ort.InferenceSession(os.path.join(d, "vocals.onnx"), so, providers=["CPUExecutionProvider"])
        self.a = ort.InferenceSession(os.path.join(d, "accompaniment.onnx"), so, providers=["CPUExecutionProvider"])
        self.win = (0.5 - 0.5 * np.cos(2 * np.pi * np.arange(N) / N)).astype(np.float32)

    def block(self, xp, b):
        """Mascara de instrumental del bloque b (frames b*T .. b*T+T-1): un canal (media de los dos), 0..15."""
        import zlib
        np = self.np
        n = xp.shape[1] - N // 2 - N
        nfr = n // H + 1
        nb = (nfr + T - 1) // T
        if not 0 <= b < nb:
            raise IndexError("bloque fuera de la cancion")
        f0 = b * T
        k = min(T, nfr - f0)
        idx = np.arange(N)[None, :] + H * (f0 + np.arange(k))[:, None]
        S = np.abs(np.fft.rfft(xp[:, idx] * self.win, axis=-1)[:, :, :F]).astype(np.float32)
        x = np.zeros((2, 1, T, F), np.float32)
        x[:, 0, :k] = S
        v = self.v.run(None, {"x": x})[0][:, 0]
        a = self.a.run(None, {"x": x})[0][:, 0]
        msk = ((a * a + 5e-11) / (v * v + a * a + 1e-10)).mean(axis=0)
        msk[k:] = 1
        q = np.clip(np.rint(msk * LEVELS), 0, LEVELS).astype(np.uint8)
        return zlib.compress(q.tobytes(), 6), nb
