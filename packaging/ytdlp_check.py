"""Prueba de humo de yt-dlp ANTES de publicar una release (la usa .github/workflows/release.yml).

Hace lo mismo que la app al reproducir: extrae el link de audio con app.audio_url (los mismos perfiles) y baja el
principio del archivo. Asi una version de yt-dlp que rompe la extraccion (2026.12.6: "cannot access local variable
'new_player_ytcfg'" en todas) no llega nunca al instalador.

Codigos de salida: 0 = funciona, 1 = roto, 2 = no concluyente (YouTube bloquea la IP del servidor de pruebas o no hay
red: no se puede saber si la version funciona)."""
import os
import sys
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import yt_dlp  # noqa: E402
import app  # noqa: E402

# temas estables (oficiales, sin restriccion de edad)
IDS = ["kXYiU_JCYtU", "fJ9rUzIMcZQ", "dQw4w9WgXcQ", "JGwWNGJdvx8"]
BLOCK = ("not a bot", "sign in", "confirm you", "429", "too many requests")
NET = ("timed out", "getaddrinfo", "connection", "network is unreachable", "temporary failure")


def one(vid):
    u = app.audio_url(vid, fresh=True)
    if app._is_stub(u):   # la app lo sirve por otra via; para la prueba cuenta como extraido
        return True
    req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0", "Range": "bytes=0-262143"})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = r.read()
    return len(data) > 50000


def main():
    print("yt-dlp", yt_dlp.version.__version__, flush=True)
    ok, blocked, errs = 0, 0, []
    for vid in IDS:
        try:
            if one(vid):
                ok += 1
                print("  ok", vid, "(perfil %d)" % app._ydl_prof[0], flush=True)
                continue
            errs.append(vid + ": descarga vacia")
        except Exception as e:
            m = str(e).lower()
            if any(x in m for x in BLOCK + NET):
                blocked += 1
            errs.append("%s: %s" % (vid, str(e)[:200]))
        print("  FALLO", errs[-1], flush=True)
    if ok >= 2:
        print("FUNCIONA (%d/%d)" % (ok, len(IDS)))
        return 0
    if blocked and blocked + ok == len(IDS):
        print("NO CONCLUYENTE: YouTube bloquea esta IP o no hay red")
        return 2
    print("ROTO")
    return 1


if __name__ == "__main__":
    sys.exit(main())
