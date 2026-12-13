#!/usr/bin/env python3
"""Buscador de YouTube Music sin API key. Proxy + estaticos en stdlib."""
import array
import base64
import concurrent.futures
import difflib
import hashlib
import hmac
import html
import ipaddress
import json
import math
import os
import re
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, urlencode, urljoin
from yt_dlp import YoutubeDL

try:
    import ytmusicapi
    from ytmusicapi import YTMusic
except ImportError:   # login con Google opcional: la app funciona sin ytmusicapi
    YTMusic = None

# IPv4 primero (IPv6 queda de respaldo): si la red pierde la salida IPv6 pero el DNS sigue dando AAAA,
# urllib/yt-dlp prueban cada IPv6 con su timeout entero antes de llegar a la IPv4 -> todo se colgaba
# (paso en el telefono servidor en nov-2026: la app se quedaba en "Comprobando sesion...")
_getaddrinfo = socket.getaddrinfo
socket.getaddrinfo = lambda *a, **k: sorted(_getaddrinfo(*a, **k), key=lambda x: x[0] != socket.AF_INET)

# app instalada (.exe de PyInstaller): los archivos del programa son de solo lectura (se reemplazan en
# cada actualizacion) -> sesiones, cache y perfil del WebView van a %LOCALAPPDATA%\Blyatt
FROZEN = bool(getattr(sys, "frozen", False))
BASE = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "Blyatt") if FROZEN else BASE
try:
    from _build_version import VERSION   # lo genera packaging/build.ps1 con el tag de la release
except ImportError:
    VERSION = "dev"
if FROZEN:   # ffmpeg y node van dentro del instalador
    os.environ["PATH"] = os.path.join(BASE, "bin") + os.pathsep + os.environ.get("PATH", "")

# cache TTL en memoria (proceso unico, app local). ponytail: sin tope; añadir LRU si la RAM importa.
_CACHE = {}
def cached(key, ttl, producer):
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    val = producer()
    _CACHE[key] = (time.time(), val)
    return val

# Clave "innertube" publica del cliente web de YT Music (igual para todos, no es una API key de Google Cloud).
YTM_KEY = "AIzaSyC9XL3ZjWddXya6X74dJoCTL-WEYFDNX30"
YTM_URL = "https://music.youtube.com/youtubei/v1/search?key=" + YTM_KEY
YTB_URL = "https://music.youtube.com/youtubei/v1/browse?key=" + YTM_KEY
YTN_URL = "https://music.youtube.com/youtubei/v1/next?key=" + YTM_KEY
CTX = {"client": {"clientName": "WEB_REMIX", "clientVersion": "1.20240101.01.00", "hl": "es"}}


def _find_video_id(node):
    # ponytail: la respuesta anida el videoId en varios sitios; busqueda recursiva en vez de rutas fijas fragiles.
    if isinstance(node, dict):
        we = node.get("watchEndpoint")
        if isinstance(we, dict) and we.get("videoId"):
            return we["videoId"]
        for v in node.values():
            r = _find_video_id(v)
            if r:
                return r
    elif isinstance(node, list):
        for v in node:
            r = _find_video_id(v)
            if r:
                return r
    return None


def _find_str(node, key):
    if isinstance(node, dict):
        v = node.get(key)
        if isinstance(v, str):
            return v
        for vv in node.values():
            r = _find_str(vv, key)
            if r:
                return r
    elif isinstance(node, list):
        for vv in node:
            r = _find_str(vv, key)
            if r:
                return r
    return ""


def _mv_type(item):
    # ATV = "art track" (audio con caratula); OMV/UGC = music video
    mt = _find_str(item, "musicVideoType")
    return "atv" if mt.endswith("ATV") else ("video" if mt else "")


def _is_explicit(node):
    # badge "Explicit": musicInlineBadgeRenderer con icon MUSIC_EXPLICIT_BADGE
    if isinstance(node, dict):
        if node.get("icon", {}).get("iconType") == "MUSIC_EXPLICIT_BADGE":
            return True
        for v in node.values():
            if _is_explicit(v):
                return True
    elif isinstance(node, list):
        for v in node:
            if _is_explicit(v):
                return True
    return False


def _parse_item(item):
    vid = _find_video_id(item)
    cols = item.get("flexColumns", [])
    def runs(i):
        try:
            return cols[i]["musicResponsiveListItemFlexColumnRenderer"]["text"]["runs"]
        except (IndexError, KeyError, TypeError):
            return []
    title = "".join(r.get("text", "") for r in runs(0))
    # artistas = runs del subtitulo que enlazan a una pagina (descarta separadores/tipo/duracion)
    artists, album = [], None
    for r in runs(1):
        bid = ((r.get("navigationEndpoint") or {}).get("browseEndpoint") or {}).get("browseId", "")
        if bid.startswith("UC"):
            artists.append({"name": r.get("text", ""), "id": bid})
        elif (bid.startswith("MPRE") or bid.startswith("VL")) and not album:
            album = {"name": r.get("text", ""), "id": bid}
    if not album:   # canciones de un artista: el album va en su propia columna (la 4a), no en el subtitulo
        for ci in range(2, len(cols)):
            for r in runs(ci):
                bid = ((r.get("navigationEndpoint") or {}).get("browseEndpoint") or {}).get("browseId", "")
                if bid.startswith("MPRE"):
                    album = {"name": r.get("text", ""), "id": bid}
                    break
            if album:
                break
    artist = ", ".join(a["name"] for a in artists)
    if not artist:
        # sin runs enlazados (YT a veces no linkea al artista): primer run del subtitulo que no sea
        # separador, tipo, duracion ni reproducciones
        for r in runs(1):
            t = (r.get("text") or "").strip()
            if (not t or t in ("•", "·") or t.lower() in ("song", "canción", "cancion", "video", "álbum", "album")
                    or re.fullmatch(r"\d{1,2}:\d{2}(?::\d{2})?", t)
                    or "eproduc" in t or "lays" in t or "stream" in t.lower()):
                continue
            artist = t
            break
    try:
        thumbs = item["thumbnail"]["musicThumbnailRenderer"]["thumbnail"]["thumbnails"]
    except (KeyError, TypeError):
        thumbs = []
    cover = thumbs[-1]["url"] if thumbs else ""
    dur = ""
    for fc in item.get("fixedColumns", []):
        try:
            r = fc["musicResponsiveListItemFixedColumnRenderer"]["text"].get("runs", []) or []
            dur = "".join(x.get("text", "") for x in r) or dur
        except (KeyError, TypeError):
            pass
    if not dur:
        import re as _re
        for ci in range(len(cols)):
            for r in runs(ci):
                t = r.get("text", "") or ""
                if _re.fullmatch(r"\d{1,2}:\d{2}(?::\d{2})?", t.strip()):
                    dur = t.strip(); break
            if dur: break
    plays = ""
    for ci in range(len(cols)):
        t = "".join(r.get("text", "") for r in runs(ci))
        if "eproduc" in t or "lays" in t or "stream" in t.lower():   # "reproducciones" / "plays" / "streams"
            plays = t.strip(); break
    if vid and title:
        out = {"id": vid, "title": title, "artist": artist, "cover": cover, "type": _mv_type(item)}
        if artists: out["artists"] = artists
        if album: out["album"] = album
        if dur: out["duration"] = dur
        if plays:
            out["plays"] = plays
            pn = _plays_num(plays)
            if pn:
                out["plays_n"], out["plays_u"] = pn
        if _is_explicit(item): out["explicit"] = True
        return out
    return None


def _collect_items(node, acc):
    # ponytail: la estructura varia (musicShelf / musicCardShelf); recolecta los items en orden de aparicion.
    if isinstance(node, dict):
        it = node.get("musicResponsiveListItemRenderer")
        if isinstance(it, dict):
            acc.append(it)
        for v in node.values():
            _collect_items(v, acc)
    elif isinstance(node, list):
        for v in node:
            _collect_items(v, acc)


def parse_results(data):
    items = []
    _collect_items(data, items)
    seen, out = set(), []
    for it in items:
        r = _parse_item(it)
        if r and r["id"] not in seen:
            seen.add(r["id"])
            out.append(r)
    return out


def _find_browse_id(node):
    if isinstance(node, dict):
        be = node.get("browseEndpoint")
        if isinstance(be, dict) and be.get("browseId"):
            return be["browseId"]
        for v in node.values():
            r = _find_browse_id(v)
            if r:
                return r
    elif isinstance(node, list):
        for v in node:
            r = _find_browse_id(v)
            if r:
                return r
    return None


def _parse_browse_item(item, kind):
    cols = item.get("flexColumns", [])
    def runs(i):
        try:
            return cols[i]["musicResponsiveListItemFlexColumnRenderer"]["text"]["runs"]
        except (IndexError, KeyError, TypeError):
            return []
    title = "".join(r.get("text", "") for r in runs(0))
    subtitle = "".join(r.get("text", "") for r in runs(1))
    # el browseId propio (album=MPRE, playlist=VL) esta en el nav de nivel superior; _find_browse_id cogeria el del artista
    bid = item.get("navigationEndpoint", {}).get("browseEndpoint", {}).get("browseId") or _find_browse_id(item)
    try:
        thumbs = item["thumbnail"]["musicThumbnailRenderer"]["thumbnail"]["thumbnails"]
    except (KeyError, TypeError):
        thumbs = []
    cover = thumbs[-1]["url"] if thumbs else ""
    if bid and title:
        out = {"browseId": bid, "title": title, "subtitle": subtitle, "cover": cover, "kind": kind}
        if _is_explicit(item): out["explicit"] = True
        return out
    return None


def parse_browse(data, kind):
    items, seen, out = [], set(), []
    _collect_items(data, items)
    for it in items:
        r = _parse_browse_item(it, kind)
        if r and r["browseId"] not in seen:
            seen.add(r["browseId"])
            out.append(r)
    return out


# params de filtro de YouTube Music (verificados contra el endpoint real)
_FILTERS = {
    "songs": "EgWKAQIIAWoKEAkQBRAKEAMQBA==",
    "artists": "EgWKAQIgAWoKEAkQChAFEAMQBA==",
    "albums": "EgWKAQIYAWoKEAkQChAFEAMQBA==",
    "playlists": "EgWKAQIoAWoKEAkQChAFEAMQBA==",
    "profiles": "EgWKAQJYAWoKEAkQChAFEAMQBA==",
}
_BROWSE_KINDS = ("artists", "albums", "playlists", "profiles")


def search(query, filt=""):
    # no cachear vacios: una busqueda transitoriamente vacia no debe quedar pegada 5 min.
    key = "s:%s:%s" % (filt, query.lower().strip())
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < 300:
        return hit[1]
    val = _search(query, filt)
    if val and (not isinstance(val, dict) or val.get("sections")):
        _CACHE[key] = (time.time(), val)
    return val


def suggest(query):
    """Sugerencias mientras se escribe (las de YT Music): textos de busqueda + algunos resultados directos
    (canciones, artistas, albumes). Cache 10 min por texto."""
    q = (query or "").strip()
    if not q:
        return {"q": [], "items": []}
    key = "sug:" + q.lower()
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    req = urllib.request.Request(YTM_URL.replace("/search?", "/music/get_search_suggestions?"),
                                 data=json.dumps({"context": CTX, "input": q}).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=8) as r:
        d = json.loads(r.read())
    texts, items = [], []
    for sec in d.get("contents", []):
        for c in (sec.get("searchSuggestionsSectionRenderer") or {}).get("contents", []):
            sr = c.get("searchSuggestionRenderer")
            if sr:
                t = "".join(x.get("text", "") for x in (sr.get("suggestion") or {}).get("runs", []))
                if t and t not in texts:
                    texts.append(t)
                continue
            it = c.get("musicResponsiveListItemRenderer")
            if it:
                try:
                    v = _parse_any(it)
                except Exception:
                    v = None
                if v:
                    items.append(v)
    val = {"q": texts[:7], "items": items[:5]}
    _CACHE[key] = (time.time(), val)
    return val


def _ytm_search_raw(query, params=None):
    body = {"context": CTX, "query": query}
    if params:
        body["params"] = params
    req = urllib.request.Request(YTM_URL, data=json.dumps(body).encode(), headers={
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0",
    })
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())


_VIDEOS_FILTER = "EgWKAQIQAWoKEAkQChAFEAMQBA=="
DJSET_MIN = 20 * 60   # una sesion de DJ real: mas de 20 min (los "mixes" de 3 min y los temas sueltos fuera)


def _secs_of(d):
    try:
        p = [int(x) for x in str(d or "").split(":")]
    except ValueError:
        return 0
    return p[0] * 3600 + p[1] * 60 + p[2] if len(p) == 3 else p[0] * 60 + p[1] if len(p) == 2 else 0


def dj_sets(query):
    """Sesiones de DJ reales del genero/artista buscado: videos largos (Boiler Room, Cercle, festivales...).
    Dos busquedas en paralelo ("<q> dj set" y "<q> live set") y solo lo que dura mas de 20 minutos."""
    q = (query or "").strip()
    qs = [(q + " dj set").strip(), (q + " live set").strip(), (q + " boiler room").strip()] if q else ["dj set", "boiler room", "live set"]
    with concurrent.futures.ThreadPoolExecutor(3) as ex:
        res = list(ex.map(lambda x: _safe(lambda: parse_results(_ytm_search_raw(x, _VIDEOS_FILTER)), []), qs))
    out, seen = [], set()
    for i in range(max(len(r) for r in res) if res else 0):   # intercaladas: lo mejor de cada busqueda arriba
        for r in res:
            if i < len(r):
                it = r[i]
                if it.get("id") and it["id"] not in seen and _secs_of(it.get("duration")) >= DJSET_MIN:
                    seen.add(it["id"]); it["wide"] = True; it["type"] = "video"; out.append(it)
    return out


def _safe(fn, default):
    try:
        return fn()
    except Exception:
        return default


def _search(query, filt):
    if filt == "djsets":
        return dj_sets(query)
    if not filt:
        return search_all(query)   # "Todo": secciones priorizadas por coincidencia
    data = _ytm_search_raw(query, _FILTERS.get(filt))
    return parse_browse(data, filt) if filt in _BROWSE_KINDS else parse_results(data)


def _kind_of_browse(bid):
    if bid.startswith("UC"):
        return "artists"
    if bid.startswith("MPRE"):
        return "albums"
    if bid.startswith("VL") or bid.startswith("PL"):
        return "playlists"
    return ""


def _parse_any(item):
    # fila de shelf sin filtro: cancion (videoId) o artista/album/playlist (browseId)
    if _find_video_id(item):
        return _parse_item(item)
    bid = item.get("navigationEndpoint", {}).get("browseEndpoint", {}).get("browseId") or ""
    kind = _kind_of_browse(bid)
    return _parse_browse_item(item, kind) if kind else None


def _parse_card(cs):
    # musicCardShelfRenderer = "Mejor resultado" (el propio YT decide si es artista/cancion/album)
    title = _runs_text(cs.get("title"))
    if not title:
        return None
    out = {"title": title, "subtitle": _runs_text(cs.get("subtitle")),
           "cover": _largest_thumb(cs.get("thumbnail", {}))}
    if _is_explicit(cs.get("subtitle")) or _is_explicit(cs.get("subtitleBadges")):
        out["explicit"] = True
    nav = cs.get("title", {}).get("runs", [{}])[0].get("navigationEndpoint", {}) or cs.get("onTap", {})
    vid = nav.get("watchEndpoint", {}).get("videoId")
    bid = nav.get("browseEndpoint", {}).get("browseId", "")
    if vid:
        out["id"] = vid
        # subtitle tipo "Cancion • The Weeknd • 4:23": artista = segmentos sin tipo ni duracion
        parts = [p.strip() for p in out["subtitle"].split("•")]
        skip = {"cancion", "canción", "song", "video", "vídeo"}
        stats = ("visualizac", "views", "reproducc", "streams", "suscriptor", "subscriber")
        arts = [p for p in parts if p and p.lower() not in skip
                and not any(w in p.lower() for w in stats)
                and not re.fullmatch(r"\d{1,2}:\d{2}(?::\d{2})?", p)]
        out["artist"] = ", ".join(arts)
        dur = next((p for p in parts if re.fullmatch(r"\d{1,2}:\d{2}(?::\d{2})?", p)), "")
        if dur:
            out["duration"] = dur
        return out
    kind = _kind_of_browse(bid)
    if kind:
        out["browseId"] = bid
        out["kind"] = kind
        return out
    return None


def _find_card(node):
    if isinstance(node, dict):
        cs = node.get("musicCardShelfRenderer")
        if cs:
            return cs
        for v in node.values():
            r = _find_card(v)
            if r:
                return r
    elif isinstance(node, list):
        for v in node:
            r = _find_card(v)
            if r:
                return r
    return None


def _enrich_card_songs(card, songs):
    """La tarjeta "Mejor resultado" trae sus canciones solo con titulo y duracion (YouTube no pone artista, album
    ni explicit en esas filas). Se completan con la busqueda de canciones (mismo id) o, si no esta, buscando
    "titulo + artista de la tarjeta"; en ultimo caso el artista es el de la tarjeta."""
    items = card.get("items") or []
    head = items[0] if items else {}
    a_name = head.get("title") if head.get("kind") == "artists" else ""
    a_id = head.get("browseId") if head.get("kind") == "artists" else ""
    by_id = {x.get("id"): x for x in songs if x.get("id")}
    need = [x for x in items if x.get("id") and not x.get("artist")]
    if not need:
        return

    def find(x):
        m = by_id.get(x["id"])
        if m:
            return m
        try:
            res = search(("%s %s" % (x.get("title", ""), a_name)).strip(), "songs") or []
        except Exception:
            return None
        m = next((r for r in res if r.get("id") == x["id"]), None)
        nt = _norm_title(x.get("title"))
        return m or next((r for r in res[:5] if _norm_title(r.get("title")) == nt
                          and (not a_name or a_name.lower() in (r.get("artist") or "").lower())), None)

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        found = list(ex.map(find, need))
    for x, m in zip(need, found):
        if m:
            for k in ("artist", "artists", "album", "type"):
                if m.get(k) and not x.get(k):
                    x[k] = m[k]
            if m.get("explicit"):
                x["explicit"] = True
        if not x.get("artist") and a_name:
            x["artist"] = a_name
            if a_id:
                x["artists"] = [{"name": a_name, "id": a_id}]


def search_all(query):
    # "Todo": card "Mejor resultado" (relevancia de YT) + songs/artists/albums/playlists en paralelo.
    # La busqueda de canciones de YT Music tambien matchea por LETRA (query = frase de la letra funciona).
    def top_card():
        try:
            cs = _find_card(_ytm_search_raw(query))
            if not cs:
                return None
            items = []
            c = _parse_card(cs)
            if c:
                items.append(c)
            extra = []
            _collect_items(cs.get("contents"), extra)
            items += [x for x in (_parse_any(i) for i in extra) if x]
            return {"title": "Mejor resultado", "items": items} if items else None
        except Exception:
            return None

    kinds = ("songs", "artists", "albums", "playlists")
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
        f_card = ex.submit(top_card)
        futs = {k: ex.submit(search, query, k) for k in kinds}
        card = f_card.result()
        res = {}
        for k in kinds:
            try:
                res[k] = futs[k].result() or []
            except Exception:
                res[k] = []

    if card:   # las canciones de la tarjeta "Mejor resultado" vienen sin artista ni album: se completan
        _enrich_card_songs(card, res.get("songs") or [])
    nq = _norm_title(query)

    def score(items):
        # mejor coincidencia query<->titulo entre los primeros 3 (asi "blinding lights" pone Canciones arriba)
        return max((difflib.SequenceMatcher(None, nq, _norm_title(x.get("title"))).ratio()
                    for x in items[:3]), default=0)

    titles = {"songs": "Canciones", "artists": "Artistas", "albums": "Álbumes", "playlists": "Playlists"}
    secs = []
    if card:
        secs.append(card)
    top_ids = {x.get("id") or x.get("browseId") for x in (card["items"] if card else [])}
    filtered = {k: [x for x in res[k] if (x.get("id") or x.get("browseId")) not in top_ids][:8] for k in kinds}
    for k in sorted(kinds, key=lambda k: -score(filtered[k])):
        if filtered[k]:
            secs.append({"title": titles[k], "items": filtered[k]})
    return {"sections": secs}


# ---------- pagina de artista (browse) ----------
def _runs_text(obj):
    try:
        return "".join(r.get("text", "") for r in obj["runs"])
    except (KeyError, TypeError):
        return ""


def _largest_thumb(node):
    # busca recursivamente el primer array de thumbnails y devuelve la url mas grande
    if isinstance(node, dict):
        th = node.get("thumbnails")
        if isinstance(th, list) and th and isinstance(th[-1], dict) and th[-1].get("url"):
            return th[-1]["url"]
        for v in node.values():
            r = _largest_thumb(v)
            if r:
                return r
    elif isinstance(node, list):
        for v in node:
            r = _largest_thumb(v)
            if r:
                return r
    return ""


def _parse_tworow(it):
    title = _runs_text(it.get("title"))
    subtitle = _runs_text(it.get("subtitle"))
    cover = _largest_thumb(it.get("thumbnailRenderer", {}))
    vid = _find_video_id(it)
    out = {"title": title, "subtitle": subtitle, "cover": cover}
    if _is_explicit(it.get("subtitleBadges")): out["explicit"] = True
    if vid:
        out["id"] = vid
        # videos: la miniatura es 16:9 (se muestra entera al reproducir) y el subtitulo mezcla artista y
        # visualizaciones ("The Weeknd • 3,3 M de visualizaciones"): el artista va aparte
        if "16_9" in str(it.get("aspectRatio") or ""):
            out["wide"] = True
        arts = [{"name": r.get("text", ""), "id": ((r.get("navigationEndpoint") or {}).get("browseEndpoint") or {}).get("browseId")}
                for r in (it.get("subtitle") or {}).get("runs", [])
                if str(((r.get("navigationEndpoint") or {}).get("browseEndpoint") or {}).get("browseId", "")).startswith("UC")]
        if arts:
            out["artists"] = arts
            out["artist"] = ", ".join(a["name"] for a in arts)
    else:
        bid = _find_browse_id(it)
        if not bid:
            return None
        out["browseId"] = bid
    return out if title else None


def _yt_browse(browse_id, params=None):
    body = {"context": CTX, "browseId": browse_id}
    if params:
        body["params"] = params
    req = urllib.request.Request(YTB_URL, data=json.dumps(body).encode(), headers={
        "Content-Type": "application/json", "User-Agent": "Mozilla/5.0",
    })
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())


def _find_renderer(node, key):
    if isinstance(node, dict):
        if isinstance(node.get(key), dict):
            return node[key]
        for v in node.values():
            r = _find_renderer(v, key)
            if r:
                return r
    elif isinstance(node, list):
        for v in node:
            r = _find_renderer(v, key)
            if r:
                return r
    return None


def _plays_num(text):
    """'3367 M reproducciones' / '1,5 M' / '850 mil' / '3.3B plays' / '8492' -> (valor, precision).
    YT solo da el total REDONDEADO (suma de todas las versiones de la cancion): la precision dice cuanto
    puede diferir el valor real (sirve para aceptar un conteo exacto que caiga dentro)."""
    m = re.match(r"\s*([\d.,\s\u00a0\u202f]*\d)\s*(mil\s*M|MM|B|M|mil|k|K)?", text or "")
    if not m or not re.search(r"\d", m.group(1)):
        return None
    num = re.sub(r"[\s\u00a0\u202f]", "", m.group(1)); unit = re.sub(r"\s", "", m.group(2) or "")   # "mil\xa0M"
    mult = {"": 1, "k": 1000, "K": 1000, "mil": 1000, "M": 10 ** 6, "milM": 10 ** 9, "MM": 10 ** 9, "B": 10 ** 9}[unit]
    if mult == 1:
        return (int(re.sub(r"[.,]", "", num)), 1)
    if "," in num and "." in num:
        num = num.replace(".", "").replace(",", ".")   # 1.234,5 (es)
    else:
        num = num.replace(",", ".")                    # 1,5 (es) / 3.3 (en)
    dec = len(num.split(".")[1]) if "." in num else 0
    try:
        return (round(float(num) * mult), mult // (10 ** dec) or 1)
    except ValueError:
        return None


def viewcounts(ids):
    """Conteo EXACTO de reproducciones del video (player de YT Music, sin sesion; ~0.4s en paralelo).
    Ojo: es de ESE video; el total de la pagina del artista suma todas las versiones."""
    ids = [i for i in ids if re.fullmatch(r"[\w-]{6,20}", i or "")][:10]

    def one(vid):
        hit = _CACHE.get("vc:" + vid)
        if hit and time.time() - hit[0] < 86400:
            return vid, hit[1]
        try:
            body = {"videoId": vid, "context": CTX}
            req = urllib.request.Request("https://music.youtube.com/youtubei/v1/player?key=" + YTM_KEY,
                                         data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0",
                                                  "Origin": "https://music.youtube.com"})
            with urllib.request.urlopen(req, timeout=10) as r:
                vc = int((json.loads(r.read().decode()).get("videoDetails") or {}).get("viewCount") or 0)
        except Exception:
            return vid, None
        _CACHE["vc:" + vid] = (time.time(), vc)
        return vid, vc
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        return {v: c for v, c in ex.map(one, ids) if c}


def artist(browse_id):
    return cached("art:" + browse_id, 600, lambda: _artist(browse_id))


def _artist(browse_id):
    data = _yt_browse(browse_id)
    hd = data.get("header", {}) or {}
    hdr = hd.get("musicImmersiveHeaderRenderer") or {}
    vis = hd.get("musicVisualHeaderRenderer") or {}   # perfiles de usuario: otra cabecera (avatar aparte del banner)
    if not hdr and vis:
        hdr = vis
    name = _runs_text(hdr.get("title"))
    image = (_largest_thumb(vis.get("foregroundThumbnail")) if vis else "") or _largest_thumb(hdr)
    subtitle = _runs_text(hdr.get("monthlyListenerCount"))   # "89,2 M usuarios mensuales"
    description = _runs_text(hdr.get("description"))
    try:
        sl = data["contents"]["singleColumnBrowseResultsRenderer"]["tabs"][0][
            "tabRenderer"]["content"]["sectionListRenderer"]["contents"]
    except (KeyError, IndexError, TypeError):
        sl = []
    sections = []
    for s in sl:
        if "musicShelfRenderer" in s:
            sh = s["musicShelfRenderer"]
            items = [_parse_item(c["musicResponsiveListItemRenderer"])
                     for c in sh.get("contents", []) if "musicResponsiveListItemRenderer" in c]
            items = [x for x in items if x]
            if items:
                # "ver todas": la playlist con todas sus canciones populares (en el titulo o abajo del todo)
                be = (((sh.get("title") or {}).get("runs") or [{}])[0].get("navigationEndpoint") or sh.get("bottomEndpoint") or {}).get("browseEndpoint") or {}
                more = {"id": be["browseId"]} if str(be.get("browseId", "")).startswith("VL") else None
                sections.append({"title": _runs_text(sh.get("title")), "kind": "songs", "items": items, "more": more})
        elif "musicCarouselShelfRenderer" in s:
            cs = s["musicCarouselShelfRenderer"]
            hd = cs.get("header", {}).get("musicCarouselShelfBasicHeaderRenderer", {})
            title = _runs_text(hd.get("title"))
            # endpoint "Mas" (catalogo completo) si existe: en el titulo o en moreContentButton
            src = ((hd.get("title", {}).get("runs", [{}]) or [{}])[0].get("navigationEndpoint")
                   or hd.get("moreContentButton", {}).get("buttonRenderer", {}).get("navigationEndpoint"))
            more = None
            be = (src or {}).get("browseEndpoint")
            if be and be.get("browseId"):
                more = {"id": be["browseId"], "params": be.get("params", "")}
            items = [_parse_tworow(c["musicTwoRowItemRenderer"])
                     for c in cs.get("contents", []) if "musicTwoRowItemRenderer" in c]
            items = [x for x in items if x]
            if items and not title:
                # carrusel sin titulo arriba de todo = la promo de YT Music ("Ver el nuevo video musical (con ...)"):
                # seccion "Nuevo lanzamiento" con el titulo REAL del video (el de la promo es un reclamo)
                for x in items:
                    m = video_meta(x["id"]) if x.get("id") else None
                    if m and m.get("title"):
                        x["title"] = m["title"]
                        x["subtitle"] = "Vídeo musical • " + (x.get("artist") or m.get("artist") or "")
                        for k in ("artist", "artists", "duration"):
                            if m.get(k) and not x.get(k):
                                x[k] = m[k]
                sections.append({"title": "Nuevo lanzamiento", "kind": "items", "items": items, "more": None, "promo": True})
            elif items:
                sections.append({"title": title, "kind": "items", "items": items, "more": more})
    return {"name": name, "image": image, "subtitle": subtitle, "description": description, "sections": sections}


def _fold(s):
    s = unicodedata.normalize("NFD", str(s or "").lower())
    return "".join(c for c in s if unicodedata.category(c) != "Mn").strip()


def _feat_mine(a, browse_id, n):
    return a.get("id") == browse_id or _fold(a.get("name")) == n


def _feat_cover(x):
    """portada cuadrada y nitida: la del album si la de la cancion es la miniatura 16:9 de un video"""
    c = x.get("cover") or ""
    al = (x.get("album") or {}).get("id") or ""
    if ("i.ytimg.com" in c or not c) and al.startswith("MPRE"):
        c = _safe(lambda: collection(al).get("cover"), "") or c
    x["cover"] = re.sub(r"=w\d+-h\d+", "=w400-h400", c)
    x.pop("wide", None)
    return x


def _feat_fast(browse_id, name):
    """colaboraciones rapidas (~2 s): las de su playlist de populares de YT Music + varias busquedas de canciones"""
    n = _fold(name)
    pat = re.compile(r"[(\[](?:con|feat\.?|ft\.?|with|featuring)\s[^)\]]*" + re.escape(n))
    def pl():
        a = artist(browse_id)
        sec = next((x for x in a.get("sections") or [] if x.get("kind") == "songs" and x.get("more")), None)
        return collection(sec["more"]["id"]).get("tracks") or [] if sec else []
    qs = [name, name + " feat", "ft " + name, "feat. " + name, "con " + name, name + " remix", name + " colaboracion"]
    jobs = [pl] + [(lambda q=q: search(q, "songs")) for q in qs]
    with concurrent.futures.ThreadPoolExecutor(len(jobs)) as ex:
        res = list(ex.map(lambda f: _safe(f, []), jobs))
    out = []
    for lst in res:
        for x in lst if isinstance(lst, list) else []:
            arts = x.get("artists") or []
            if not x.get("id") or not arts or _feat_mine(arts[0], browse_id, n):
                continue   # suya: no es una colaboracion
            if any(_feat_mine(a, browse_id, n) for a in arts[1:]) or pat.search(_fold(x.get("title"))):
                out.append(x)
    return out


def _genius_feats(name):
    """canciones PUBLICADAS de otros en las que el artista va acreditado (principal junto a otro, o invitado) segun
    Genius, por visitas. Genius tambien lista lo que solo compuso o produjo: eso no cuenta"""
    res = _genius("search/multi", per_page=5, q=name)
    arts = [h["result"] for sec in res.get("sections", []) if sec.get("type") == "artist" for h in sec.get("hits", [])]
    nn = _norm(name)
    art = next((a for a in arts if _norm(a.get("name")) == nn), None)
    if not art:
        return []
    aid, songs, page = art["id"], {}, 1
    with concurrent.futures.ThreadPoolExecutor(10) as ex:
        while page <= 40:   # tope 2000 canciones
            got = list(ex.map(lambda p: _safe(lambda: _genius("artists/%d/songs" % aid, sort="popularity", per_page=50, page=p), {}),
                              range(page, page + 10)))
            for o in got:
                for x in o.get("songs") or []:
                    ids = [a.get("id") for a in (x.get("featured_artists") or []) + (x.get("primary_artists") or [])]
                    if (x.get("primary_artist") or {}).get("id") == aid or aid not in ids:
                        continue
                    if not x.get("release_date_for_display") or x.get("instrumental"):
                        continue
                    songs[x["id"]] = x
            if not got or not got[-1].get("next_page"):
                break
            page += 10
    lst = sorted(songs.values(), key=lambda x: -((x.get("stats") or {}).get("pageviews") or 0))
    return [{"gid": x["id"], "title": x.get("title") or "", "artist": (x.get("primary_artist") or {}).get("name") or ""}
            for x in lst[:250]]


def _feat_resolve(g, browse_id, name):
    """la cancion de Genius en YT Music: mismo titulo, de otro artista y con este acreditado (si no, no se pone)"""
    n = _fold(name)
    core = _core(g["title"])
    if len(core) < 2:
        return None
    base = re.sub(r"\s*[(\[][^)\]]*[)\]]", "", g["title"]).strip() or g["title"]
    second = None
    for it in (search(g["artist"] + " " + base, "songs") or [])[:6]:
        arts = it.get("artists") or []
        c2 = _core(it.get("title"))
        if not it.get("id") or not arts or not c2 or not (core == c2 or core in c2 or c2 in core):
            continue
        if _feat_mine(arts[0], browse_id, n):
            continue
        if any(_feat_mine(a, browse_id, n) for a in arts[1:]) or n in _fold(it.get("title")):
            return it
        # YT no acredita al invitado (pasa a menudo): vale si es el mismo titulo y el mismo artista principal que en Genius
        if not second and c2 == core and _norm(arts[0].get("name")) == _norm(g["artist"]):
            second = it
    return second


def artist_features(browse_id, name, fast=False):
    """canciones de OTROS artistas en las que sale este (colaboraciones). fast: solo lo rapido (~2 s); si no, ademas
    todas las de Genius verificadas en YT Music (la primera vez ~15-25 s; cache 3 dias)"""
    name = (name or "").strip()
    if not name or not browse_id:
        return []
    def merge(*lists):
        out, ids, keys = [], set(), set()
        for lst in lists:
            for x in lst:
                if not x:
                    continue
                k = (_core(x.get("title")), _fold(((x.get("artists") or [{}])[0]).get("name")))
                if x["id"] in ids or k in keys:
                    continue
                ids.add(x["id"]); keys.add(k); out.append(dict(x))
        with concurrent.futures.ThreadPoolExecutor(8) as ex:
            return list(ex.map(_feat_cover, out))
    fk = "featf:" + browse_id
    hit = _CACHE.get(fk)
    if hit and time.time() - hit[0] < 86400:
        quick = hit[1]
    else:
        quick = merge(_feat_fast(browse_id, name))
        if quick:
            _CACHE[fk] = (time.time(), quick)
    if fast:
        return quick
    key = "feat:" + browse_id
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < 3 * 86400:
        return hit[1]
    gl = _safe(lambda: _genius_feats(name), [])
    with concurrent.futures.ThreadPoolExecutor(10) as ex:
        got = list(ex.map(lambda g: _safe(lambda: cached("fres:%s:%s" % (browse_id, g["gid"]), 3 * 86400,
                                                          lambda: _feat_resolve(g, browse_id, name)), None), gl))
    val = merge([x for x in got if x], quick)
    if val:
        _CACHE[key] = (time.time(), val)
    return val


_TR_URL = "https://translate.googleapis.com/translate_a/single"
_TR5_URL = "https://clients5.google.com/translate_a/t"   # el de la extension de Chrome: una linea por q, idioma por linea


def _tr_post(url, params, body):
    req = urllib.request.Request(url + "?" + urlencode(params), data=urlencode(body).encode(),
                                 headers={"User-Agent": "Mozilla/5.0",
                                          "Content-Type": "application/x-www-form-urlencoded;charset=utf-8"})
    with urllib.request.urlopen(req, timeout=12) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _tr_lines5(ls, to):
    """[(traduccion, idioma)] por linea, en una peticion"""
    d = _tr_post(_TR5_URL, {"client": "dict-chrome-ex", "sl": "auto", "tl": to}, [("q", l) for l in ls])
    if ls and isinstance(d, list) and d and isinstance(d[0], str):
        d = [d]   # una sola linea: viene sin envolver
    if not isinstance(d, list) or len(d) != len(ls):
        raise ValueError("respuesta inesperada")
    return [(x[0], x[1]) if isinstance(x, list) else (str(x), "") for x in d]


def _tr_lines_gtx(ls, to):
    """respaldo: todo junto con saltos de linea (un idioma para el trozo); si no cuadra, linea a linea"""
    def one(text):
        d = _tr_post(_TR_URL, {"client": "gtx", "sl": "auto", "tl": to, "dt": "t", "dj": "1"}, {"q": text})
        return "".join((x.get("trans") or "") for x in d.get("sentences") or []), d.get("src") or ""
    txt, src = one("\n".join(ls))
    parts = txt.split("\n")
    if len(parts) != len(ls):
        parts = [one(l)[0].replace("\n", " ") for l in ls]
    return [(p, src) for p in parts]


def translate_lines(lines, to):
    """traduce la letra (lineas) a `to`: {src, same, lines}. same = la cancion ya esta en ese idioma (no se traduce).
    Por trozos (~3500 letras); idioma de la cancion = el de la mayoria del texto."""
    to = re.sub(r"[^a-zA-Z-]", "", str(to or ""))[:10] or "es"
    lines = [str(x or "").replace("\n", " ")[:500] for x in (lines or [])][:400]
    key = "tr:" + to + ":" + hashlib.sha1("\n".join(lines).encode("utf-8")).hexdigest()
    hit = _CACHE.get(key)
    if hit:
        return hit[1]
    idx = [i for i, l in enumerate(lines) if l.strip()]
    chunks, cur, size = [], [], 0
    for i in idx:
        if cur and (size + len(lines[i]) > 3500 or len(cur) >= 120):
            chunks.append(cur); cur, size = [], 0
        cur.append(i); size += len(lines[i]) + 1
    if cur:
        chunks.append(cur)
    def do(ch):
        ls = [lines[i] for i in ch]
        try:
            return ch, _tr_lines5(ls, to)
        except Exception:
            return ch, _tr_lines_gtx(ls, to)
    res, votes = [""] * len(lines), {}
    with concurrent.futures.ThreadPoolExecutor(4) as ex:
        for ch, out in ex.map(do, chunks):
            for i, (tr, src) in zip(ch, out):
                res[i] = (tr or "").strip()
                if src:
                    votes[src] = votes.get(src, 0) + len(lines[i])
    src = max(votes, key=votes.get) if votes else ""
    same = bool(src) and src.split("-")[0].lower() == to.split("-")[0].lower()
    val = {"src": src, "same": same, "lines": [] if same else res}
    _CACHE[key] = (time.time(), val)
    return val


def home_artists(items):
    """Inicio (escritorio): foto grande (cabecera) de los artistas escuchados hace poco. items = [[id, nombre]];
    sin id (historial viejo) se resuelve con la busqueda de artistas."""
    def one(it):
        try:
            bid, name = (str(it[0] or ""), str(it[1] or "")) if isinstance(it, list) and len(it) == 2 else ("", "")
            if not bid and name:
                r = search(name, "artists")
                bid = (r[0].get("browseId") or "") if isinstance(r, list) and r else ""
            if not re.fullmatch(r"UC[\w-]{10,40}", bid):
                return None
            def go():
                d = artist(bid)
                return {"id": bid, "name": d.get("name") or name, "image": d.get("image") or ""}
            return cached("himg:" + bid, 86400, go)
        except Exception:
            return None
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(6) as ex:
        out = list(ex.map(one, items[:10]))
    seen = set()
    return [x for x in out if x and x["image"] and not (x["id"] in seen or seen.add(x["id"]))]


_ACAT_LOCK = threading.Lock()
_ACAT_BUSY = {}


def artist_catalog(browse_id):
    """todas las canciones del artista (sus albumes, singles y EPs, sin repetir): el buscador de su pagina. La primera
    vez son unas decenas de peticiones (una por lanzamiento, en paralelo); luego queda en memoria un dia. Dos busquedas
    a la vez no lo piden dos veces: la segunda espera a la primera."""
    key = "acat:" + browse_id
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < 86400:
        return hit[1]
    with _ACAT_LOCK:
        ev = _ACAT_BUSY.get(key)
        mine = ev is None
        if mine:
            ev = _ACAT_BUSY[key] = threading.Event()
    if not mine:
        ev.wait(90)
        hit = _CACHE.get(key)
        return hit[1] if hit else []
    try:
        val = _artist_catalog(browse_id)
        if val:
            _CACHE[key] = (time.time(), val)
        return val
    finally:
        with _ACAT_LOCK:
            _ACAT_BUSY.pop(key, None)
        ev.set()


def _artist_catalog(browse_id):
    d = artist(browse_id)
    rels = []
    for s in d.get("sections") or []:
        if s.get("kind") != "items" or s.get("promo"):
            continue
        if not re.match(r"(álbumes|albumes|albums|singles)", (s.get("title") or "").strip().lower()):
            continue
        items = s.get("items") or []
        m = s.get("more") or {}
        if m.get("id"):
            try:
                full = artist_list(m["id"], m.get("params", ""))
                if isinstance(full, list) and full:
                    items = full
            except Exception:
                pass
        rels += [x for x in items if str(x.get("browseId", "")).startswith("MPRE")]
    seen = set()
    rels = [x for x in rels if not (x["browseId"] in seen or seen.add(x["browseId"]))][:150]

    def one(r):
        try:
            return r, (collection(r["browseId"]) or {}).get("tracks") or []
        except Exception:
            return r, []
    with concurrent.futures.ThreadPoolExecutor(10) as ex:
        res = list(ex.map(one, rels))
    out, ids, titles = [], set(), set()
    for r, tracks in res:   # albumes primero: si una cancion sale tambien como single, se queda la del album
        for t in tracks:
            vid, title = t.get("id"), (t.get("title") or "").strip()
            k = re.sub(r"\s+", " ", title.lower())
            if not vid or not title or vid in ids or k in titles:
                continue
            ids.add(vid); titles.add(k)
            x = {"id": vid, "title": title, "artist": t.get("artist") or d.get("name") or "",
                 "cover": t.get("cover") or r.get("cover") or "", "album": {"name": r.get("title") or "", "id": r["browseId"]}}
            for f in ("artists", "duration", "explicit", "type"):
                if t.get(f):
                    x[f] = t[f]
            out.append(x)
    return out


def artist_list(browse_id, params):
    return cached("alist:%s:%s" % (browse_id, params), 600, lambda: _artist_list(browse_id, params))


def _artist_list(browse_id, params):
    data = _yt_browse(browse_id, params or None)
    items = []
    def walk(x):
        if isinstance(x, dict):
            if "musicTwoRowItemRenderer" in x:
                r = _parse_tworow(x["musicTwoRowItemRenderer"])
                if r:
                    items.append(r)
            else:
                for v in x.values():
                    walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    walk(data)
    return items


# ---------- album / playlist (browse) ----------
def _parse_col_track(it):
    cols = it.get("flexColumns", [])
    def col_runs(i):
        try:
            return cols[i]["musicResponsiveListItemFlexColumnRenderer"]["text"].get("runs", []) or []
        except (IndexError, KeyError, TypeError):
            return []
    def fx(i):
        return "".join(r.get("text", "") for r in col_runs(i))
    title = fx(0)
    vid = (it.get("playlistItemData", {}) or {}).get("videoId") or _find_video_id(it)
    if not (vid and title):
        return None
    artists, album = [], None
    for r in col_runs(1):
        bid = ((r.get("navigationEndpoint") or {}).get("browseEndpoint") or {}).get("browseId", "")
        if bid.startswith("UC"):
            artists.append({"name": r.get("text", ""), "id": bid})
    for r in col_runs(2):
        bid = ((r.get("navigationEndpoint") or {}).get("browseEndpoint") or {}).get("browseId", "")
        if (bid.startswith("MPRE") or bid.startswith("VL")) and not album:
            album = {"name": r.get("text", ""), "id": bid}
    dur = ""
    for fc in it.get("fixedColumns", []):
        dur = _runs_text(fc.get("musicResponsiveListItemFixedColumnRenderer", {}).get("text")) or dur
    # sin "type": las pistas de album/playlist son la grabacion correcta y NO deben reemplazarse por un art track
    out = {"index": _runs_text(it.get("index")), "title": title, "artist": fx(1),
           "extra": fx(2), "duration": dur, "id": vid, "cover": _largest_thumb(it.get("thumbnail", {}))}
    if artists: out["artists"] = artists
    if album: out["album"] = album
    if _is_explicit(it): out["explicit"] = True
    return out


def _use_album_audio(hdr, tracks):
    # la lista de audio del album (OLAK5uy_) tiene cada tema como audio (ATV); reemplazamos el id por titulo
    import re
    m = re.search(r'"playlistId":\s*"(OLAK5uy_[\w-]+)"', json.dumps(hdr))
    if not m:
        return
    try:
        ad = _yt_browse("VL" + m.group(1))
    except Exception:
        return
    aitems = []
    _collect_items(ad, aitems)
    by_title = {}
    for x in aitems:
        a = _parse_col_track(x)
        if a:
            by_title.setdefault(a["title"].strip().lower(), a["id"])
    for t in tracks:
        aid = by_title.get(t["title"].strip().lower())
        if aid:
            t["id"] = aid


def collection(browse_id):
    # con sesion el contenido depende de la cuenta (playlists privadas): clave por sesion
    key = _sk("col:" + browse_id) if ytm() else "col:" + browse_id
    return cached(key, 600, lambda: _collection(browse_id))


def _int_or_none(v):   # 116 / "116" / "1.234" / match de regex -> int
    if hasattr(v, "group"):
        v = v.group(1)
    try:
        return int(re.sub(r"[^\d]", "", str(v))) if v is not None and re.search(r"\d", str(v)) else None
    except ValueError:
        return None


def _raw_list_ids(y, browse_id, max_pages=40):
    """shape innertube 2025: videoId ya no viene en playlistItemData (ytmusicapi 1.12 lo parsea None
    en TODAS las pistas) sino en el watchEndpoint de cada fila. Se pagina la lista a mano y se devuelven
    los ids EN ORDEN (None si la fila no es reproducible) para alinear por indice con ytmusicapi."""
    def scan(o, ids, tok):
        if isinstance(o, dict):
            if "musicResponsiveListItemRenderer" in o:
                m, vid = o["musicResponsiveListItemRenderer"], [None]

                def fw(x):
                    if isinstance(x, dict):
                        if "watchEndpoint" in x and x["watchEndpoint"].get("videoId"):
                            vid[0] = vid[0] or x["watchEndpoint"]["videoId"]
                        for v in x.values():
                            fw(v)
                    elif isinstance(x, list):
                        for v in x:
                            fw(v)
                fw(m)
                ids.append(vid[0])
                return
            if "continuationCommand" in o:
                tok[0] = o["continuationCommand"].get("token") or tok[0]
            for v in o.values():
                scan(v, ids, tok)
        elif isinstance(o, list):
            for v in o:
                scan(v, ids, tok)
    ids, pages = [], 0
    r = y._send_request("browse", {"browseId": browse_id})
    while True:
        tok = [None]
        scan(r, ids, tok)
        pages += 1
        if not tok[0] or pages >= max_pages:
            break
        r = y._send_request("browse", {"continuation": tok[0]})
    return ids


def _collection_auth(pid):
    # playlists con sesion: get_playlist autenticado (las PRIVADAS son invisibles al browse anonimo)
    y = ytm()
    if not y:
        return None
    d = y.get_playlist(pid, limit=5000)   # tope de YouTube: 5000 (antes 500 cortaba las grandes)
    raw = d.get("tracks") or []
    if raw and sum(1 for t in raw if t.get("videoId")) < len(raw) / 2:
        # shape nuevo (p.ej. playlists oficiales RDCLAK...): ytmusicapi las da SIN videoId -> 0 canciones
        try:
            ids = _raw_list_ids(y, "VL" + pid, 60)
            if len(ids) >= len(raw):
                for t, vid in zip(raw, ids):
                    t["videoId"] = t.get("videoId") or vid
        except Exception:
            pass
    tracks = []
    for t in raw:
        if not t.get("videoId"):
            continue
        tr = {"index": "", "title": t.get("title", ""), "artist": _yt_artists(t),
              "extra": (t.get("album") or {}).get("name", ""), "duration": t.get("duration") or "",
              "id": t["videoId"], "cover": _yt_thumb(t)}
        arts = [{"name": a.get("name", ""), "id": a.get("id")} for a in (t.get("artists") or []) if a.get("name")]
        if arts:
            tr["artists"] = arts
        if t.get("album") and t["album"].get("id"):
            tr["album"] = {"name": t["album"].get("name", ""), "id": t["album"]["id"]}
        if t.get("isExplicit"):
            tr["explicit"] = True
        tracks.append(tr)
    priv = {"PRIVATE": "Playlist privada", "UNLISTED": "Playlist no listada", "PUBLIC": "Playlist pública"}
    n = d.get("trackCount")
    meta = " • ".join(x for x in [("%s canciones" % n) if n else "", d.get("duration") or ""] if x)
    au = d.get("author") or {}
    return {"kind": "playlist", "title": d.get("title", ""), "subtitle": priv.get(d.get("privacy"), "Playlist"),
            "creator": au.get("name", ""), "creatorId": au.get("id"), "meta": meta, "count": _int_or_none(n),
            "description": d.get("description") or "", "cover": _yt_thumb(d), "tracks": tracks,
            "editable": bool(d.get("owned"))}


def _collection(browse_id):
    kind = "album" if browse_id.startswith("MPRE") else "playlist"
    if kind == "playlist":
        try:
            r = _collection_auth(browse_id[2:] if browse_id.startswith("VL") else browse_id)
            if r is not None:
                return r
        except Exception:
            pass   # sin sesion o fallo: cae al browse anonimo (playlists publicas)
    data = _yt_browse(browse_id)
    hdr = _find_renderer(data, "musicResponsiveHeaderRenderer") or {}
    items = []
    _collect_items(data, items)
    tracks, seen = [], set()
    for it in items:
        t = _parse_col_track(it)
        if t and t["id"] not in seen:
            seen.add(t["id"])
            tracks.append(t)
    if kind == "album":
        _use_album_audio(hdr, tracks)   # reemplaza music videos por el audio (ATV) de la lista de audio del album
    creator = _runs_text(hdr.get("straplineTextOne"))
    creator_id = next((((r.get("navigationEndpoint") or {}).get("browseEndpoint") or {}).get("browseId", "")
                       for r in (hdr.get("straplineTextOne", {}) or {}).get("runs", [])
                       if ((r.get("navigationEndpoint") or {}).get("browseEndpoint") or {}).get("browseId", "").startswith("UC")), "")
    if not creator:   # playlists de usuarios: el autor va en la "facepile" (avatar + nombre -> su perfil)
        fp = ((hdr.get("facepile") or {}).get("avatarStackViewModel") or {})
        creator = (fp.get("text") or {}).get("content", "") or ""
        creator_id = (((((fp.get("rendererContext") or {}).get("commandContext") or {}).get("onTap") or {})
                       .get("innertubeCommand") or {}).get("browseEndpoint") or {}).get("browseId", "") or creator_id
    return {
        "kind": kind,
        "title": _runs_text(hdr.get("title")),
        "subtitle": _runs_text(hdr.get("subtitle")),       # "Album . 2013" / "Lista de reproduccion"
        "creator": creator,  # artista o autor
        "creatorId": creator_id if creator_id.startswith("UC") else "",
        "meta": _runs_text(hdr.get("secondSubtitle")),     # "10 canciones . 44 min"
        "count": _int_or_none(re.match(r"\s*([\d.,]+)", _runs_text(hdr.get("secondSubtitle")) or "")),
        "description": _runs_text(hdr.get("description")),
        "cover": _largest_thumb(hdr.get("thumbnail", {})),
        "explicit": _is_explicit(hdr),
        "tracks": tracks,
    }


def _find_all_renderers(node, key, acc):
    if isinstance(node, dict):
        if isinstance(node.get(key), dict):
            acc.append(node[key])
        for v in node.values():
            _find_all_renderers(v, key, acc)
    elif isinstance(node, list):
        for v in node:
            _find_all_renderers(v, key, acc)
    return acc


def album_versions(browse_id):
    return cached("ver:" + browse_id, 1800, lambda: _album_versions(browse_id))


def _header_text(node):
    # texto de cualquier cabecera de carrusel (estructura varia: title.runs en sub-renderers)
    for t in _find_all_renderers(node, "musicCarouselShelfBasicHeaderRenderer", []):
        s = _runs_text(t.get("title"))
        if s:
            return s
    return ""


def _tworow_browse_id(it):
    # el browseId propio del item esta en su navigationEndpoint de nivel superior (no recursivo: cogeria el del artista)
    bid = (((it.get("navigationEndpoint") or {}).get("browseEndpoint") or {}).get("browseId"))
    if bid:
        return bid
    tc = (it.get("title", {}) or {}).get("runs", [{}])
    if tc:
        bid = (((tc[0].get("navigationEndpoint") or {}).get("browseEndpoint") or {}).get("browseId"))
    return bid


def _album_versions(browse_id):
    # "Other versions" del album: carrusel cuyo header menciona "version", items = musicTwoRowItemRenderer (albumes MPRE)
    data = _yt_browse(browse_id)
    out, seen = [], set()
    for sh in _find_all_renderers(data, "musicCarouselShelfRenderer", []):
        if "version" not in _header_text(sh).lower():
            continue
        for c in sh.get("contents", []):
            it = c.get("musicTwoRowItemRenderer")
            if not it:
                continue
            bid = _tworow_browse_id(it)
            if not bid or not bid.startswith("MPRE") or bid == browse_id or bid in seen:
                continue
            seen.add(bid)
            out.append({"browseId": bid, "title": _runs_text(it.get("title")),
                        "subtitle": _runs_text(it.get("subtitle")),
                        "cover": _largest_thumb(it.get("thumbnailRenderer", {})),
                        "explicit": _is_explicit(it.get("subtitleBadges"))})
    return out


def trending():
    """Canciones en tendencia ahora (estante "Tendencias" de Explorar en YouTube Music, del pais de la cuenta)."""
    return cached("trend", 1800, _trending)


def _trending():
    data = _yt_browse("FEmusic_explore")
    for sh in _find_all_renderers(data, "musicCarouselShelfRenderer", []):
        hd = (sh.get("header") or {}).get("musicCarouselShelfBasicHeaderRenderer") or {}
        title = _runs_text(hd.get("title"))
        items = [c.get("musicResponsiveListItemRenderer") for c in (sh.get("contents") or [])]
        items = [x for x in items if x]
        if items and re.search(r"tenden|trend", title, re.I):
            out, seen = [], set()
            for it in items:
                r = _parse_item(it)
                if r and r.get("id") and r["id"] not in seen:
                    seen.add(r["id"]); out.append(r)
            return out
    return []


# ---------- canciones sin publicar (unreleased) de un artista ----------
# No estan en el catalogo: las suben fans a YouTube (filtraciones, snippets). Se buscan videos con "unreleased" en
# el titulo y el nombre del artista, de duracion de cancion (1-9 min: fuera recopilatorios de una hora), sin
# reacciones, "type beats", tutoriales ni karaokes. El titulo se limpia (sin el artista ni la etiqueta)
_UNREL_BAD = re.compile(r"type beat|reaction|reacts?|tutorial|karaoke|how to|lyrics? breakdown|podcast|interview|"
                        r"\bmix\b|megamix|compilation|playlist|full album|all unreleased|top \d+|ranking|"
                        r"\bai\b|\bia\b|a\.i\.|suno|udio|#\w|\bfake\b|\bconcept\b|\bfan[ -]?made\b|extended|sped up|slowed", re.I)
_UNREL_TAG = re.compile(r"\s*[\(\[\{]?\s*(?:\*\s*)?(?:unreleased|leaked?|snippet|cdq|hq|og|full(?: song)?|new)"
                        r"(?:\s+(?:song|track|version|snippet|leak))?\s*(?:\*\s*)?[\)\]\}]?", re.I)


def _unrel_title(t, name):
    t2 = re.sub(r"^\s*" + re.escape(name) + r"\s*[-–—:|]\s*", "", t, flags=re.I)
    t2 = _UNREL_TAG.sub(" ", t2)
    t2 = re.sub(r"[\(\[\{]\s*[\)\]\}]", " ", t2)
    t2 = re.sub(r"\s*/\s*(?:leak|snippet)\b", " ", t2, flags=re.I)
    for o, c in ("()", "[]", "{}"):   # parentesis que se quedaron cojos al quitar la etiqueta
        while t2.count(c) > t2.count(o) and c in t2:
            i = t2.rfind(c); t2 = t2[:i] + t2[i + 1:]
        while t2.count(o) > t2.count(c) and o in t2:
            i = t2.rfind(o); t2 = t2[:i] + t2[i + 1:]
    t2 = re.sub(r"\s{2,}", " ", t2).strip(" -–—|:/")
    return t2 or t


def unreleased(name):
    """{songs, albums} sin publicar del artista. Los NOMBRES salen de Genius (la comunidad documenta ahi las
    filtraciones, demos y snippets: canciones del artista sin fecha de lanzamiento) y cada uno se busca despues en
    YouTube; se completa con subidas que dicen "unreleased" en el titulo. Albumes: playlists de YouTube que las
    recopilan (unreleased / leaks / vault). Todo cacheado unas horas: la primera vez tarda unos segundos"""
    name = (name or "").strip()
    if not name:
        return {"songs": [], "albums": []}
    key = "unrel2:" + name.lower()
    with _id_lock("unrel", name.lower()):   # la fase rapida ya pudo lanzarla: se espera a esa, no se repite
        return cached(key, 6 * 3600, lambda: _unreleased2(name))


def unreleased_fast(name):
    """Primera tanda en ~2 s: las playlists que los recopilan y las subidas con "unreleased" en el titulo. A la vez
    arranca en segundo plano la busqueda completa (Genius + YouTube), que el cliente pide a continuacion."""
    name = (name or "").strip()
    if not name:
        return {"songs": [], "albums": []}
    hit = _CACHE.get("unrel2:" + name.lower())
    if hit and time.time() - hit[0] < 6 * 3600:
        return hit[1]
    threading.Thread(target=lambda: _safe(lambda: unreleased(name), None), daemon=True).start()
    return cached("unrelf:" + name.lower(), 6 * 3600, lambda: _unreleased_fast(name))


def _unreleased_fast(name):
    nn = _norm(name)
    with concurrent.futures.ThreadPoolExecutor(3) as ex:
        pl_f = ex.submit(lambda: _safe(lambda: parse_browse(_ytm_search_raw(name + " unreleased", _FILTERS["playlists"]), "playlists"), []))
        ex_f = ex.submit(lambda: _safe(lambda: _unreleased(name), []))
        pls = [dict(p, kind="playlists") for p in pl_f.result() if p.get("browseId") and nn in _norm(p.get("title"))
               and re.search(r"unreleased|leak|vault|snippet|scrapped|unrel", p.get("title") or "", re.I)]
        songs = ex_f.result()
    return {"songs": songs[:30], "albums": pls[:12], "more": [], "partial": True}


_GENIUS_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/124.0 Safari/537.36", "Accept": "application/json"}
_UNREL_SKIP = re.compile(r"discography|tracklist|\[.*list\]|annotated|interview|concert|\btour\b|\bedit\)|"
                         r"\blive\b|instrumental|acapella|a cappella", re.I)
_norm = lambda x: re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKD", x or "").encode("ascii", "ignore").decode().lower())


def _genius(path, **q):
    u = "https://genius.com/api/" + path + ("?" + urlencode(q) if q else "")
    with urllib.request.urlopen(urllib.request.Request(u, headers=_GENIUS_UA), timeout=12) as r:
        return json.loads(r.read()).get("response") or {}


def _genius_unreleased(name):
    """Canciones del artista en Genius sin fecha de lanzamiento (las publicadas siempre la tienen), por visitas."""
    res = _genius("search/multi", per_page=5, q=name)
    arts = [h["result"] for sec in res.get("sections", []) if sec.get("type") == "artist" for h in sec.get("hits", [])]
    if not arts:
        return []
    nn = _norm(name)
    art = next((a for a in arts if _norm(a.get("name")) == nn), arts[0])
    if _norm(art.get("name")) != nn and nn not in _norm(art.get("name")):
        return []
    aid = art["id"]
    # todas las paginas del artista (los inéditos son poco visitados: en artistas con mucho material, como Kanye
    # West, quedaban fuera de las primeras 500), en tandas paralelas hasta que se acaben (tope 80 = 4000 canciones)
    jobs = [("search/song", dict(per_page=20, page=p, q=name + " " + w))
            for w in ("unreleased", "leak", "snippet", "demo", "unreleased version") for p in (1, 2, 3)]
    outs = []
    with concurrent.futures.ThreadPoolExecutor(12) as ex:
        outs += list(ex.map(lambda j: _safe(lambda: _genius(j[0], **j[1]), {}), jobs))
        page = 1
        while page <= 80:
            batch = list(range(page, min(page + 16, 81)))
            got = list(ex.map(lambda p: _safe(lambda: _genius("artists/%d/songs" % aid, sort="popularity", per_page=50, page=p), {}), batch))
            outs += got
            if not got or not got[-1].get("next_page"):
                break
            page += 16
    songs = {}
    for o in outs:
        lst = o.get("songs") or [h["result"] for sec in o.get("sections", []) for h in sec.get("hits", [])]
        for x in lst:
            if (x.get("primary_artist") or {}).get("id") != aid or x.get("release_date_for_display") or x.get("instrumental"):
                continue
            if _UNREL_SKIP.search(x.get("title") or ""):
                continue
            songs[x["id"]] = x
    lst = sorted(songs.values(), key=lambda x: -((x.get("stats") or {}).get("pageviews") or 0))
    return [{"title": re.sub(r"\s*\*+\s*", " ", x["title"]).strip(), "cover": x.get("song_art_image_thumbnail_url") or "",
             "gid": x["id"]} for x in lst]


def _yt_unreleased(name, title):
    """La subida de YouTube de una cancion sin publicar (por su nombre de Genius)."""
    core = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", title).strip() or title
    nc, nn = _norm(core), _norm(name)
    if len(nc) < 2:
        return None
    for q in (name + " " + core + " unreleased", name + " " + core):
        for it in _safe(lambda: parse_results(_ytm_search_raw(q, _VIDEOS_FILTER)), [])[:8]:
            t = it.get("title") or ""
            if not it.get("id") or _UNREL_BAD.search(t) or nc not in _norm(t):
                continue
            if nn not in _norm(t) and nn not in _norm(it.get("artist")):
                continue
            if not 60 <= _secs_of(it.get("duration")) <= 10 * 60:
                continue
            return {"id": it["id"], "title": title, "artist": name, "cover": it.get("cover", ""),
                    "duration": it.get("duration", ""), "wide": True, "type": "video", "unreleased": True,
                    "uploader": it.get("artist", "")}
    return None


_core = lambda t: _norm(re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", t or "")) or _norm(t)


def _unreleased2(name):
    """Fuentes, de mas a menos fiable:
      1. Genius: canciones del artista sin fecha de lanzamiento (todo su catalogo), por visitas; las primeras se
         buscan ya en YouTube y el resto viaja como lista de nombres ("more") que se busca al tocarla
      2. playlists de YouTube que recopilan sus inéditos (sus canciones se suman tambien como canciones)
      3. subidas sueltas con "unreleased" en el titulo"""
    nn = _norm(name)
    try:
        gen = _genius_unreleased(name)[:600]
    except Exception as e:
        print("[unreleased] genius", name, e)
        gen = []
    with concurrent.futures.ThreadPoolExecutor(12) as ex:
        pl_f = ex.submit(lambda: _safe(lambda: parse_browse(_ytm_search_raw(name + " unreleased", _FILTERS["playlists"]), "playlists"), []))
        pl2_f = ex.submit(lambda: _safe(lambda: parse_browse(_ytm_search_raw(name + " leaks", _FILTERS["playlists"]), "playlists"), []))
        extra_f = ex.submit(lambda: _safe(lambda: _unreleased(name), []))
        found = list(ex.map(lambda g: _safe(lambda: _yt_unreleased(name, g["title"]), None), gen[:40]))
        pls, seenp = [], set()
        for p in pl_f.result() + pl2_f.result():
            if p.get("browseId") and p["browseId"] not in seenp and nn in _norm(p.get("title")) \
                    and re.search(r"unreleased|leak|vault|snippet|scrapped|unrel", p.get("title") or "", re.I):
                seenp.add(p["browseId"]); pls.append(dict(p, kind="playlists"))
        # las canciones de las 3 primeras recopilaciones tambien cuentan como canciones
        cols = list(ex.map(lambda p: _safe(lambda: collection(p["browseId"]), {}), pls[:3]))
        extra = extra_f.result()
    songs, seen_id, seen_t = [], set(), set()

    def add(s):
        k = _core(s["title"])
        if s["id"] in seen_id or (k and k in seen_t):
            return
        seen_id.add(s["id"]); seen_t.add(k); songs.append(s)
    for s in [x for x in found if x]:
        add(s)
    for c in cols:
        for tr in (c or {}).get("tracks") or []:
            t = tr.get("title") or ""
            if not tr.get("id") or _UNREL_BAD.search(t) or not 60 <= _secs_of(tr.get("duration")) <= 10 * 60:
                continue
            if nn not in _norm(t) and nn not in _norm(tr.get("artist")) and nn not in _norm(c.get("title")):
                continue
            add({"id": tr["id"], "title": _unrel_title(t, name), "artist": name, "cover": tr.get("cover") or c.get("cover", ""),
                 "duration": tr.get("duration", ""), "wide": True, "type": "video", "unreleased": True})
    for s in extra:
        add(s)
    # el resto de nombres de Genius: sin buscar todavia (se busca en YouTube al tocarlo)
    more = []
    for g in gen[40:]:
        k = _core(g["title"])
        if k and k not in seen_t:
            seen_t.add(k); more.append({"title": g["title"], "cover": g["cover"], "gid": g["gid"]})
    return {"songs": songs[:120], "albums": pls[:12], "more": more}


def unreleased_resolve(name, title):
    """Busca en YouTube un inédito de la lista de Genius (al tocarlo). Cacheado por nombre."""
    name, title = (name or "").strip()[:80], (title or "").strip()[:160]
    if not name or not title:
        return {}
    return cached("unrelr:" + name.lower() + "|" + title.lower(), 24 * 3600, lambda: _yt_unreleased(name, title) or {})


def _unreleased(name):
    qs = [name + " unreleased", name + " unreleased song", name + " unreleased leak"]
    with concurrent.futures.ThreadPoolExecutor(3) as ex:
        res = list(ex.map(lambda q: _safe(lambda: parse_results(_ytm_search_raw(q, _VIDEOS_FILTER)), []), qs))
    norm = lambda x: re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKD", x or "").encode("ascii", "ignore").decode().lower())
    nn = norm(name)
    out, seen = [], set()
    for i in range(max((len(r) for r in res), default=0)):
        for r in res:
            if i >= len(r):
                continue
            it = r[i]
            t = it.get("title") or ""
            if not it.get("id") or it["id"] in seen or not re.search(r"\bunreleased\b", t, re.I) or _UNREL_BAD.search(t):
                continue
            if nn and nn not in norm(t) and nn not in norm(it.get("artist")):
                continue
            if not 90 <= _secs_of(it.get("duration")) <= 9 * 60:
                continue
            seen.add(it["id"])
            out.append({"id": it["id"], "title": _unrel_title(t, name), "artist": name, "cover": it.get("cover", ""),
                        "duration": it.get("duration", ""), "wide": True, "type": "video", "unreleased": True,
                        "uploader": it.get("artist", "")})
    return out[:40]


def new_releases():
    return cached("newrel", 1800, _new_releases)


def _new_releases():
    # nuevos lanzamientos (albumes/singles): browse FEmusic_new_releases_albums -> carruseles de musicTwoRowItemRenderer
    data = _yt_browse("FEmusic_new_releases_albums")
    out, seen = [], set()
    for sh in _find_all_renderers(data, "musicTwoRowItemRenderer", []):
        bid = _tworow_browse_id(sh)
        title = _runs_text(sh.get("title"))
        if not bid or not title or bid in seen:
            continue
        seen.add(bid)
        out.append({"browseId": bid, "title": title,
                    "subtitle": _runs_text(sh.get("subtitle")),
                    "cover": _largest_thumb(sh.get("thumbnailRenderer", {})),
                    "kind": "albums",
                    "explicit": _is_explicit(sh.get("subtitleBadges"))})
    return out


# huella del certificado con el que se firma el APK (publica: es lo que comprueba Android en assetlinks.json).
# Keystore de release propio desde Wave 2.4 (antes se firmaba con la clave debug)
ANDROID_CERT = "6A:3B:2C:FF:E7:93:44:40:BE:E8:DF:A3:D8:9A:21:62:52:84:63:A4:F7:AA:F7:B8:E8:29:FE:F1:DB:F3:65:41"


# ---------- enlaces compartidos (/s/<tipo>/<id>) ----------
# La ruta /s/ es publica (bypass en Cloudflare Access) para que WhatsApp, Telegram... lean la vista previa: titulo,
# descripcion y portada (Open Graph). Solo devuelve datos publicos de YouTube Music. A una persona la manda a la app
# (/?open=...), que si pide el login de Access
_SHARE_RE = re.compile(r"/s/(song|album|playlist|artist|user)/([\w.-]{2,80})")
_BOT_RE = re.compile(r"bot|crawler|spider|preview|facebookexternalhit|whatsapp|telegram|slack|discord|skype|"
                     r"linkedin|embedly|vkshare|pinterest|snapchat|signal|line/|kakaotalk|viber|redditbot", re.I)


def _og_img(u):
    # portada grande (las de googleusercontent llevan el tamano en la url); las de ytimg ya vienen en alta
    u = u or ""
    u = re.sub(r"=w\d+-h\d+", "=w800-h800", u)
    return re.sub(r"=s\d+(?=-|$)", "=s800", u)


def share_meta(kind, sid):
    """Titulo, descripcion y portada de lo compartido (todo cacheado por las funciones de siempre)."""
    title, desc, img, otype = "", "", "", "website"
    try:
        if kind == "song" and re.fullmatch(r"[\w-]{11}", sid):
            v = video_meta(sid) or {}
            title, desc = v.get("title", ""), v.get("artist", "")
            img = v.get("cover") or "https://i.ytimg.com/vi/%s/hqdefault.jpg" % sid
            otype = "music.song"
        elif kind in ("album", "playlist"):
            c = collection(sid) or {}
            title = c.get("title", "")
            desc = " · ".join(x for x in ("Álbum" if kind == "album" else "Playlist", c.get("creator", "")) if x)
            img = c.get("cover", "")
            otype = "music.album" if kind == "album" else "music.playlist"
        else:
            a = artist(sid) or {}
            title, desc, img = a.get("name", ""), ("Artista" if kind == "artist" else "Perfil"), a.get("image", "")
            otype = "profile"
    except Exception:
        pass
    return {"title": title, "desc": desc, "img": _og_img(img), "type": otype}


def video_meta(video_id):
    """Titulo, artista y duracion reales de un video (endpoint next). La promo del artista solo trae un reclamo."""
    def go():
        body = {"context": CTX, "videoId": video_id, "isAudioOnly": True}
        req = urllib.request.Request(YTN_URL, data=json.dumps(body).encode(), headers={
            "Content-Type": "application/json", "User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=12) as r:
            data = json.loads(r.read())
        for it in _find_all_renderers(data, "playlistPanelVideoRenderer", []):
            if it.get("videoId") != video_id:
                continue
            arts = []
            for rr in (it.get("longBylineText") or {}).get("runs", []):
                b = ((rr.get("navigationEndpoint") or {}).get("browseEndpoint") or {}).get("browseId", "")
                if b.startswith("UC"):
                    arts.append({"name": rr.get("text", ""), "id": b})
            byline = (_runs_text(it.get("shortBylineText")) or _runs_text(it.get("longBylineText"))).split(" • ")[0].strip()
            return {"title": _runs_text(it.get("title")), "artist": ", ".join(a["name"] for a in arts) or byline,
                    "artists": arts, "duration": _runs_text(it.get("lengthText")),
                    "cover": _largest_thumb(it.get("thumbnail")), "type": _mv_type(it)}
        return {}
    try:
        return cached("vmeta2:" + video_id, 86400, go)
    except Exception:
        return {}


def radio(video_id):
    return cached("radio:" + video_id, 1800, lambda: _radio(video_id))


def _radio(video_id):
    # radio/recomendaciones de YTM (endpoint next con playlist RDAMVM<id>): canciones similares a la semilla
    body = {"context": CTX, "videoId": video_id, "playlistId": "RDAMVM" + video_id,
            "isAudioOnly": True, "params": "wAEB"}
    req = urllib.request.Request(YTN_URL, data=json.dumps(body).encode(), headers={
        "Content-Type": "application/json", "User-Agent": "Mozilla/5.0",
    })
    with urllib.request.urlopen(req, timeout=15) as r:
        data = json.loads(r.read())
    out, seen = [], {video_id}
    for it in _find_all_renderers(data, "playlistPanelVideoRenderer", []):
        vid = it.get("videoId")
        title = _runs_text(it.get("title"))
        if not vid or not title or vid in seen:
            continue
        seen.add(vid)
        artist = _runs_text(it.get("shortBylineText")) or _runs_text(it.get("longBylineText"))
        artist = artist.split(" • ")[0].strip()
        song = {"id": vid, "title": title, "artist": artist,
                "cover": _largest_thumb(it.get("thumbnail", {})),
                "duration": _runs_text(it.get("lengthText"))}
        arts = []
        for r in (it.get("longBylineText") or {}).get("runs", []):
            b = ((r.get("navigationEndpoint") or {}).get("browseEndpoint") or {}).get("browseId", "")
            if b.startswith("UC"):
                arts.append({"name": r.get("text", ""), "id": b})
        if arts:
            song["artists"] = arts
        out.append(song)
    return out


def _find_browse_prefix(node, prefix):
    if isinstance(node, dict):
        be = node.get("browseEndpoint")
        if isinstance(be, dict) and str(be.get("browseId", "")).startswith(prefix):
            return be["browseId"]
        for v in node.values():
            r = _find_browse_prefix(v, prefix)
            if r:
                return r
    elif isinstance(node, list):
        for v in node:
            r = _find_browse_prefix(v, prefix)
            if r:
                return r
    return None


def related(video_id):
    return cached("rel:" + video_id, 1800, lambda: _related(video_id))


def _related(video_id):
    # pestana "Relacionado" del next (browseId MPTRt...): artistas similares + albumes/playlists recomendados
    body = {"context": CTX, "videoId": video_id, "isAudioOnly": True}
    req = urllib.request.Request(YTN_URL, data=json.dumps(body).encode(), headers={
        "Content-Type": "application/json", "User-Agent": "Mozilla/5.0",
    })
    with urllib.request.urlopen(req, timeout=15) as r:
        data = json.loads(r.read())
    bid = _find_browse_prefix(data, "MPTRt")
    if not bid:
        return {"artists": [], "albums": []}
    rdata = _yt_browse(bid)
    artists, albums, seen = [], [], set()
    for it in _find_all_renderers(rdata, "musicTwoRowItemRenderer", []):
        b = _tworow_browse_id(it)
        if not b or b in seen:
            continue
        seen.add(b)
        item = {"browseId": b, "title": _runs_text(it.get("title")),
                "subtitle": _runs_text(it.get("subtitle")),
                "cover": _largest_thumb(it.get("thumbnailRenderer", {})),
                "explicit": _is_explicit(it.get("subtitleBadges"))}
        if b.startswith("UC"):
            item["kind"] = "artists"; artists.append(item)
        elif b.startswith("MPRE"):
            item["kind"] = "albums"; albums.append(item)
    return {"artists": artists, "albums": albums}


def _get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())


_LRC_TS = re.compile(r"\[(\d+):(\d+(?:\.\d+)?)\]")
_LRC_WORD = re.compile(r"<(\d+):(\d+(?:\.\d+)?)>")
_USPACE = re.compile("[%s%s-%s%s]" % (chr(0xA0), chr(0x2000), chr(0x200B), chr(0x3000)))   # NetEase separa con espacios unicode (U+2005)
# lineas de creditos (NetEase las mete en la letra: "作词 : ...", "Produced by ...")
_CREDIT = re.compile(r"^\s*(作词|作曲|编曲|制作|混音|母带|监制|和声|吉他|贝斯|鼓|录音|出品|发行|词|曲|OP|SP|Lyricist|Composer|"
                     r"Producer|Produced by|Written by|Arranger|Mixing|Mastering)\s*[:：]", re.I)


def _lrc_to_lines(lrc):
    """LRC -> lineas {time, duration, text, syllabus} (ms). Con "enhanced LRC" (<mm:ss.xx> por palabra)
    rellena syllabus; si no, va vacio y el cliente estima las palabras."""
    items = []
    for raw in lrc.split("\n"):
        stamps = _LRC_TS.findall(raw)
        body = _USPACE.sub(" ", _LRC_TS.sub("", raw)).strip()
        if not stamps or _CREDIT.search(body):
            continue
        words = []
        if _LRC_WORD.search(body):
            parts = _LRC_WORD.split(body)   # [texto, m, s, texto, m, s, texto...]
            for i in range(1, len(parts) - 2, 3):
                txt = parts[i + 2]
                if txt.strip():
                    words.append({"time": int((int(parts[i]) * 60 + float(parts[i + 1])) * 1000), "text": txt})
            body = _LRC_WORD.sub("", body)
        for m, sec in stamps:
            items.append({"time": int((int(m) * 60 + float(sec)) * 1000), "duration": 0, "text": body.strip(),
                          "syllabus": [dict(w) for w in words]})
    items.sort(key=lambda x: x["time"])
    for i, it in enumerate(items):
        nxt = items[i + 1]["time"] if i + 1 < len(items) else it["time"] + 5000
        it["duration"] = max(0, nxt - it["time"])
        sy = it["syllabus"]
        for j, w in enumerate(sy):   # enhanced LRC solo marca el inicio: fin = inicio de la siguiente
            w["duration"] = max(80, (sy[j + 1]["time"] if j + 1 < len(sy) else min(nxt, w["time"] + 900)) - w["time"])
    while items and not items[-1]["text"]:
        items.pop()
    return items


def _yrc_to_lines(yrc):
    """Letra palabra a palabra de NetEase: "[inicio,dur](t,d,0)palabra(t,d,0)palabra..." (ms)."""
    lines = []
    for raw in yrc.split("\n"):
        m = re.match(r"\[(\d+),(\d+)\](.*)", raw.strip())
        if not m:
            continue   # "{...}" = creditos en JSON
        words = [{"time": int(t), "duration": int(d), "text": _USPACE.sub(" ", txt)}
                 for t, d, txt in re.findall(r"\((\d+),(\d+),\d+\)([^(]*)", m.group(3)) if txt]
        text = "".join(w["text"] for w in words).strip()
        if not text or _CREDIT.search(text):
            continue
        lines.append({"time": int(m.group(1)), "duration": int(m.group(2)), "text": text, "syllabus": words})
    return lines


def _yrc_spaces(lines, ref):
    """yrc a veces pierde espacios ("how" + "to " -> "howto"): se recolocan con la LRC de la misma cancion."""
    for ln in lines:
        key = re.sub(r"\s+", "", ln["text"])
        r = next((x for x in ref if abs(x["time"] - ln["time"]) < 2500 and re.sub(r"\s+", "", x["text"]) == key), None)
        if not r:
            continue
        txt, i = r["text"], 0
        for w in ln["syllabus"]:
            core = w["text"].strip()
            j = txt.find(core, i) if core else -1
            if j < 0:
                break
            i = j + len(core)
            w["text"] = core + (" " if i < len(txt) and txt[i] == " " else "")
        ln["text"] = "".join(w["text"] for w in ln["syllabus"]).strip()


def _ne_get(path, params):
    req = urllib.request.Request("https://music.163.com" + path + "?" + urlencode(params),
                                 headers={"User-Agent": "Mozilla/5.0", "Referer": "https://music.163.com/"})
    with urllib.request.urlopen(req, timeout=8) as r:
        return json.loads(r.read())


def _ne_lyrics(title, artist, dur):
    """NetEase Cloud Music: la mayor fuente abierta de letra POR PALABRA (yrc). Solo si la cancion coincide
    (titulo + artista + duracion): otra version desincronizaria la letra."""
    res = (_ne_get("/api/search/get", {"s": "%s %s" % (title, artist), "type": 1, "limit": 10}).get("result") or {})
    nt, na = _mnorm(title), _mnorm(artist)
    best = None
    for sg in res.get("songs") or []:
        if _mnorm(sg.get("name")) != nt:
            continue
        names = [_mnorm(a.get("name")) for a in sg.get("artists") or []]
        if na and not any(n and (n in na or na in n) for n in names):
            continue
        if dur and sg.get("duration") and abs(sg["duration"] / 1000 - dur) > 4:
            continue
        best = sg
        break
    if not best:
        return None
    d = _ne_get("/api/song/lyric/v1", {"id": best["id"], "lv": 1, "yv": 1, "tv": -1, "rv": -1, "kv": -1})
    yrc = (d.get("yrc") or {}).get("lyric") or ""
    lrc = (d.get("lrc") or {}).get("lyric") or ""
    if yrc:
        lines = _yrc_to_lines(yrc)
        if len(lines) > 3:
            _yrc_spaces(lines, _lrc_to_lines(lrc) if lrc else [])
            return {"type": "Word", "lines": lines, "source": "netease"}
    lines = _lrc_to_lines(lrc) if lrc else []
    return {"type": "Line", "lines": lines, "source": "netease"} if len(lines) > 3 else None


_LYR_UA = {"User-Agent": "Blyatt/1.1 (+https://github.com/FrancisL29/blyatt-music)"}


def _lhttp(url, data=None, hdr=None, timeout=8, raw=False):
    req = urllib.request.Request(url, data=data, headers=dict(_LYR_UA, **(hdr or {})))
    with urllib.request.urlopen(req, timeout=timeout) as r:
        b = r.read()
    return b if raw else json.loads(b)


_MG_CLEAN = re.compile(r"\s*[\(\[][^\)\]]*(feat|ft\.|con |with |remaster|version|versión|video|official|oficial|"
                       r"lyric|audio|live|en vivo|edit|mix)[^\)\]]*[\)\]]", re.I)


_AMX = None


def automix():
    """Motor del Automix (paquete automix/: numpy + scipy). Se carga al primer uso; None si falta algo (la app
    usa entonces su mezcla en el navegador)"""
    global _AMX
    if _AMX is None:
        try:
            from automix import service
            service.configure(sys.modules[__name__], os.path.join(CACHE_DIR, "automix"))
            _AMX = service
        except Exception as e:   # sin scipy, etc.
            print("[automix] no disponible:", e, flush=True)
            _AMX = False
    return _AMX or None


def mix_genre(title, artist):
    """Generos del album en Deezer (publico, sin clave): "Techno/House", "Rap/Hip Hop", "Latin Music", "Pop"...
    El analisis del audio a veces confunde (hard techno con bombo distorsionado -> pop); esto lo corrige."""
    t = _MG_CLEAN.sub("", title or "").strip()[:120]
    a = (artist or "").split(",")[0].split("&")[0].strip()[:80]
    if not t:
        return {"genres": []}

    def prod():
        try:
            res = _lhttp("https://api.deezer.com/search?" + urlencode({"q": 'artist:"%s" track:"%s"' % (a, t), "limit": 3})).get("data") or []
            if not res:
                res = _lhttp("https://api.deezer.com/search?" + urlencode({"q": "%s %s" % (t, a), "limit": 3})).get("data") or []
            for hit in res[:2]:
                alb = (hit.get("album") or {}).get("id")
                if not alb:
                    continue
                g = [x.get("name") for x in ((_lhttp("https://api.deezer.com/album/%s" % alb) or {}).get("genres") or {}).get("data", []) if x.get("name")]
                if g:
                    return {"genres": g[:4]}
        except Exception:
            pass
        return {"genres": []}
    return cached("mixgenre:" + t.lower() + "|" + a.lower(), 30 * 86400, prod)


def _lmatch(t, a, d, ht, ha, hd, tol=3.5):
    """Es la misma grabacion? Titulo normalizado igual y duracion +-tol s (otra version desincroniza la letra).
    El artista suma pero no es obligatorio: algunos catalogos lo traen en otro alfabeto (バッド・バニー)."""
    if not ht or _mnorm(ht) != _mnorm(t):
        return 0
    if d and hd and abs(float(hd) - d) > tol:
        return 0
    na, nh = _mnorm(a), _mnorm(ha or "")
    if na and nh and (na in nh or nh in na or any(x in nh for x in na.split() if len(x) > 3)):
        return 3 if d and hd else 2
    return 1 if d and hd and abs(float(hd) - d) <= 1.5 else 0


def _respace(text, words):
    """Coloca los espacios entre palabras segun el texto de la linea (algunas fuentes los pierden)."""
    if any(w["text"][-1:].isspace() for w in words[:-1]):
        return
    i = 0
    for w in words:
        core = w["text"].strip()
        j = text.find(core, i) if core else -1
        if j < 0:
            return
        i = j + len(core)
        w["text"] = core + (" " if i < len(text) and text[i] == " " else "")


def _tt(v):
    """Tiempo TTML ("9.050", "1:02.300", "00:01:02.300", "12.5s") -> ms"""
    v = (v or "0").strip().rstrip("s")
    sec = 0.0
    for part in v.split(":"):
        sec = sec * 60 + float(part or 0)
    return int(round(sec * 1000))


def _ttml_lines(xml):
    """TTML de letras (formato Apple/lrc.red): palabra a palabra, coros de fondo (x-bg), duetos (ttm:agent),
    compositores. -> (type, lines, writers)"""
    import xml.etree.ElementTree as ET
    root = ET.fromstring(xml)
    timing = next((v for k, v in root.attrib.items() if k.endswith("timing")), "Line").lower()
    TTM = "{http://www.w3.org/ns/ttml#metadata}"
    writers = [e.text.strip() for e in root.iter() if e.tag.endswith("songwriter") and e.text and e.text.strip()]
    word = timing in ("word", "syllable")

    def words_of(el):
        out = []
        for sp in el:
            if not sp.tag.endswith("span") or sp.get(TTM + "role") == "x-bg" or sp.get("begin") is None:
                continue
            txt = _USPACE.sub(" ", "".join(sp.itertext()))
            if not txt.strip():
                continue
            b = _tt(sp.get("begin"))
            out.append({"time": b, "duration": max(0, _tt(sp.get("end")) - b),
                        "text": txt.strip() + (" " if (sp.tail or "")[:1].isspace() else "")})
        return out

    lines = []
    for pe in (e for e in root.iter() if e.tag == "p" or e.tag.endswith("}p")):   # con o sin namespace TTML
        b = _tt(pe.get("begin"))
        main = words_of(pe) if word else []
        bg = []
        if word:
            for sp in pe:
                if sp.get(TTM + "role") == "x-bg":
                    bg += words_of(sp)
        if main:
            text = "".join(w["text"] for w in main).strip()
        else:   # por linea: el texto sin los coros de fondo
            parts = [pe.text or ""] + [("" if c.get(TTM + "role") == "x-bg" else "".join(c.itertext())) + (c.tail or "") for c in pe]
            text = _USPACE.sub(" ", "".join(parts)).strip()
        if not text and not bg:
            continue
        ln = {"time": b, "duration": max(0, _tt(pe.get("end")) - b), "text": text, "syllabus": main}
        if bg:
            ln["bg"] = bg
        ag = pe.get(TTM + "agent")
        if ag:
            ln["agent"] = ag
        lines.append(ln)
    lines.sort(key=lambda x: x["time"])
    return ("Word" if word and any(ln["syllabus"] for ln in lines) else "Line"), lines, writers


def _lyricsfile(y):
    """Lyricsfile 1.0 (YAML de LRCLIB / lrc.red): lineas con palabras (start_ms/end_ms). Parser minimo
    para esta estructura fija (sin dependencia de PyYAML)."""
    def val(v):
        v = v.strip()
        if v.startswith('"'):
            try:
                return json.loads(v)
            except ValueError:
                return v.strip('"')
        if v.startswith("'"):
            return v[1:-1].replace("''", "'")
        return v
    lines, cur, w, line_ind, in_lines, in_words = [], None, None, None, False, False
    for raw in y.splitlines():
        st = raw.strip()
        if not st:
            continue
        ind = len(raw) - len(raw.lstrip())
        if st == "lines:":
            in_lines = True
            continue
        if not in_lines:
            continue
        if st == "words:":
            in_words = True
            continue
        item = st.startswith("- ")
        if item:
            st = st[2:]
        m = re.match(r"(text|start_ms|end_ms):\s*(.*)$", st)
        if not m:
            continue
        key, v = m.group(1), val(m.group(2))
        if item and line_ind is None:
            line_ind = ind
        if item and ind == line_ind:   # nueva linea (las palabras pueden ir a la misma sangria que "words:")
            cur = {"text": "", "start_ms": 0, "end_ms": 0, "words": []}
            lines.append(cur)
            w, in_words = None, False
        elif item and cur is not None:   # nueva palabra
            w = {"text": "", "start_ms": 0, "end_ms": 0}
            cur["words"].append(w)
        target = w if (in_words and w is not None) else cur
        if target is None:
            continue
        target[key] = v if key == "text" else int(float(v or 0))
    out = []
    for ln in lines:
        ws = [{"time": x["start_ms"], "duration": max(0, x["end_ms"] - x["start_ms"]), "text": _USPACE.sub(" ", x["text"])}
              for x in ln["words"] if str(x["text"]).strip()]
        text = _USPACE.sub(" ", str(ln["text"])).strip()
        if ws:
            _respace(text, ws)
        if text:
            out.append({"time": ln["start_ms"], "duration": max(0, ln["end_ms"] - ln["start_ms"]), "text": text, "syllabus": ws})
    return out


def _lrclib(title, artist, dur):
    """LRCLIB (abierto): lyricsfile palabra a palabra si hasWordSync; si no LRC por linea o texto plano."""
    from urllib.parse import quote
    q = "track_name=%s&artist_name=%s" % (quote(title), quote(artist))
    d = None
    try:
        d = _lhttp("https://lrclib.net/api/get?" + q + ("&duration=%d" % round(dur) if dur else ""))
    except Exception:
        pass
    if not (d and (d.get("syncedLyrics") or d.get("plainLyrics"))):
        try:
            res = _lhttp("https://lrclib.net/api/search?" + q) or \
                _lhttp("https://lrclib.net/api/search?q=%s" % quote((title + " " + artist).strip()))
            ok = [x for x in res if not dur or not x.get("duration") or abs(x["duration"] - dur) <= 4] or res
            d = next((x for x in ok if x.get("hasWordSync")), None) or \
                next((x for x in ok if x.get("syncedLyrics")), ok[0] if ok else None)
        except Exception:
            d = None
    if d and d.get("hasWordSync") and d.get("lyricsfile"):
        try:
            lines = _lyricsfile(d["lyricsfile"])
            if len(lines) > 3 and sum(1 for ln in lines if ln["syllabus"]) > len(lines) / 2:
                return {"type": "Word", "lines": lines, "source": "lrclib"}
        except Exception:
            pass
    if d and d.get("syncedLyrics"):
        lines = _lrc_to_lines(d["syncedLyrics"])
        word = bool(lines) and all(ln["syllabus"] for ln in lines if ln["text"])
        return {"type": "Word" if word else "Line", "lines": lines, "source": "lrclib"}
    if d and d.get("plainLyrics"):
        return {"type": "Static", "source": "lrclib",
                "lines": [{"time": 0, "duration": 0, "text": x, "syllabus": []} for x in d["plainLyrics"].split("\n")]}
    return None


# --- Deezer (sesion anonima de su web): busqueda -> ISRC + letra palabra a palabra / por linea ---
_DZ = {"jwt": None, "t": 0}
_DZQ = ("query L($id: String!) { track(trackId: $id) { lyrics { synchronizedLines { line milliseconds duration } "
        "synchronizedWordByWordLines { start end words { start end word } } } } }")


def _dz_jwt(fresh=False):
    if fresh or not _DZ["jwt"] or time.time() - _DZ["t"] > 1800:
        _DZ["jwt"] = _lhttp("https://auth.deezer.com/login/anonymous?jo=p&rto=c").get("jwt")
        _DZ["t"] = time.time()
    return _DZ["jwt"]


def _dz_find(t, a, d):
    res = _lhttp("https://api.deezer.com/search?" + urlencode({"q": "%s %s" % (t, a), "limit": 10})).get("data") or []
    sc, hit = max(((_lmatch(t, a, d, x.get("title_short") or x.get("title"), (x.get("artist") or {}).get("name"),
                            x.get("duration")), x) for x in res), key=lambda z: z[0], default=(0, None))
    return hit if sc else None


def _dz_lyrics(tid):
    body = json.dumps({"query": _DZQ, "variables": {"id": str(tid)}}).encode()
    for fresh in (False, True):
        try:
            r = _lhttp("https://pipe.deezer.com/api", body, {"Content-Type": "application/json",
                                                              "Authorization": "Bearer " + (_dz_jwt(fresh) or "")})
            break
        except urllib.error.HTTPError as e:
            if e.code != 401 or fresh:
                raise
    ly = ((r.get("data") or {}).get("track") or {}).get("lyrics") or {}
    ww = [ln for ln in ly.get("synchronizedWordByWordLines") or [] if ln.get("words")]
    if len(ww) > 3:
        lines = []
        for ln in ww:
            ws = [{"time": x["start"], "duration": max(0, x["end"] - x["start"]),
                   "text": _USPACE.sub(" ", x["word"]).strip() + " "} for x in ln["words"] if x.get("word")]
            if ws:
                ws[-1]["text"] = ws[-1]["text"].strip()
                lines.append({"time": ln["start"], "duration": max(0, ln["end"] - ln["start"]),
                              "text": "".join(w["text"] for w in ws), "syllabus": ws})
        return {"type": "Word", "lines": lines, "source": "deezer"}
    sl = [x for x in ly.get("synchronizedLines") or [] if (x.get("line") or "").strip()]
    if len(sl) > 3:
        return {"type": "Line", "source": "deezer", "lines": [
            {"time": int(x["milliseconds"]), "duration": int(x.get("duration") or 0), "text": _USPACE.sub(" ", x["line"]).strip(),
             "syllabus": []} for x in sl]}
    return None


# --- lrc.red (API publica y gratuita, por ISRC): TTML palabra a palabra con coros de fondo y duetos ---
def _lrcred(isrc):
    try:
        xml = _lhttp("https://lrc.red/s/%s.ttml" % isrc, raw=True).decode("utf8", "replace")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise
    typ, lines, writers = _ttml_lines(xml)
    return {"type": typ, "lines": lines, "writers": writers, "source": "lrcred"} if len(lines) > 3 else None


def _lrcred_search(t, a, d):
    for q in ("%s %s" % (t, a), t):
        hits = _lhttp("https://lrc.red/search.json?" + urlencode({"q": q})).get("hits") or []
        sc, hit = max(((_lmatch(t, a, d, h.get("title"), h.get("artist"), h.get("duration")), h) for h in hits),
                      key=lambda z: z[0], default=(0, None))
        if sc:
            return _lrcred(hit["isrc"])
    return None


def _dz_chain(t, a, d):
    """Deezer da el ISRC exacto de la grabacion -> lrc.red por ISRC (sin falsos positivos) + letra de Deezer."""
    hit = _dz_find(t, a, d)
    if not hit:
        return {}
    isrc = (_lhttp("https://api.deezer.com/track/%s" % hit["id"]) or {}).get("isrc")
    with concurrent.futures.ThreadPoolExecutor(2) as ex:
        fl = ex.submit(_lrcred, isrc) if isrc else None
        fd = ex.submit(_dz_lyrics, hit["id"])
        out = {}
        for k, f in (("lrcred", fl), ("deezer", fd)):
            try:
                out[k] = f.result() if f else None
            except Exception:
                out[k] = None
    return out


# --- Unison (comunidad de Better Lyrics, datos ODbL; atribucion obligatoria): por videoId de YouTube ---
def _unison(vid, t, a, d):
    qs = ([{"v": vid}] if vid else []) + [dict({"song": t, "artist": a}, **({"duration": int(d)} if d else {}))]
    for q in qs:
        try:
            j = _lhttp("https://unison.betterlyrics.org/lyrics?" + urlencode(q))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                continue
            raise
        dd = j.get("data") or {}
        txt, fmt = dd.get("lyrics") or "", (dd.get("format") or "").lower()
        if not txt:
            continue
        low = dd.get("confidence") == "low"
        if fmt == "ttml":
            typ, lines, writers = _ttml_lines(txt)
            return {"type": typ, "lines": lines, "writers": writers, "source": "unison", "low": low}
        if fmt == "lrc":
            lines = _lrc_to_lines(txt)
            return {"type": "Word" if lines and all(x["syllabus"] for x in lines) else "Line", "lines": lines,
                    "source": "unison", "low": low}
        return {"type": "Static", "source": "unison", "low": low,
                "lines": [{"time": 0, "duration": 0, "text": x, "syllabus": []} for x in txt.split("\n")]}
    return None


# ---------- letra desalineada: desfase entre el video que suena y la grabacion del catalogo ----------
# Las letras sincronizadas (palabra a palabra o por linea) vienen cronometradas contra la grabacion del catalogo
# (Deezer, lrc.red, NetEase... por ISRC). Si lo que suena es el videoclip u otra subida (intro, silencio, dialogo)
# toda la letra va adelantada o atrasada. Se busca la cancion del catalogo en YouTube Music (el "art track"), se
# comparan los ataques de energia de los dos audios (correlacion cruzada, primero a 100 ms y luego a 20 ms) y se
# devuelve cuanto hay que mover la letra. Solo se aplica si la coincidencia es clara. Resultado guardado en disco.
_ALIGN_FILE = os.path.join(DATA, "cache", "lyralign3.json")
_ALIGN_LOCK = threading.Lock()
try:
    with open(_ALIGN_FILE, encoding="utf8") as _f:
        _ALIGN = json.load(_f)
except Exception:
    _ALIGN = {}


def _align_save():
    try:
        with _ALIGN_LOCK:
            items = sorted(_ALIGN.items(), key=lambda kv: kv[1].get("t", 0))[-3000:]
            tmp = _ALIGN_FILE + ".tmp"
            with open(tmp, "w", encoding="utf8") as f:
                json.dump(dict(items), f)
            os.replace(tmp, _ALIGN_FILE)
    except Exception:
        pass


def _audio_file(vid):
    fp = _audio_path(vid)
    with _id_lock("dl", vid):
        if os.path.isfile(fp) and not _mp4_ok(fp):
            os.remove(fp)
        if os.path.isfile(fp):
            os.utime(fp)
        else:
            audio_fetch(vid)
    return fp


def _onsets(fp):
    """Ataques de energia cada 20 ms (subidas del logaritmo de la energia), de los primeros 12 minutos."""
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", fp, "-t", "720", "-vn", "-ac", "1", "-ar", "4000",
                        "-f", "s16le", "-"], capture_output=True, timeout=180,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    a = array.array("h")
    a.frombytes(r.stdout[:len(r.stdout) // 2 * 2])
    if sys.byteorder == "big":
        a.byteswap()
    F = 80   # 20 ms a 4 kHz
    lg = [math.log1p(sum(map(abs, a[i:i + F]))) for i in range(0, len(a) - F, F)]
    return [0.0] + [max(0.0, lg[i] - lg[i - 1]) for i in range(1, len(lg))]


def _xcorr(ref, vid, lags):
    """Correlacion normalizada de ref[i] con vid[i + lag] para cada lag (listas ya centradas)."""
    out = []
    n1, n2 = len(ref), len(vid)
    for L in lags:
        i0, i1 = max(0, -L), min(n1, n2 - L)
        if i1 - i0 < 50:
            out.append(0.0)
            continue
        out.append(sum(map(float.__mul__, ref[i0:i1], vid[i0 + L:i1 + L])) / (i1 - i0))
    return out


def _center(x):
    m = sum(x) / (len(x) or 1)
    return [v - m for v in x]


def _offset_ms(ref_fp, vid_fp, max_s=60):
    o_r, o_v = _onsets(ref_fp), _onsets(vid_fp)
    if len(o_r) < 500 or len(o_v) < 500:
        return 0, 0.0
    # 1) grueso: tramos de 100 ms, +-60 s
    dec = lambda o: _center([sum(o[i:i + 5]) for i in range(0, len(o) - 5, 5)])
    cr, cv = dec(o_r), dec(o_v)
    lags = list(range(-max_s * 10, max_s * 10 + 1))
    c = _xcorr(cr, cv, lags)
    k = max(range(len(c)), key=c.__getitem__)
    mean = sum(c) / len(c)
    sd = math.sqrt(sum((v - mean) ** 2 for v in c) / len(c)) or 1e-9
    z = (c[k] - mean) / sd
    far = [v for j, v in enumerate(c) if abs(j - k) > 15]   # el segundo mejor, lejos del primero (> 1,5 s)
    ratio = c[k] / max(max(far) if far else 0, 1e-9)
    if z < 8 or ratio < 1.3:
        return 0, round(z, 1)
    # 2) fino: tramos de 20 ms alrededor del grueso
    fr, fv = _center(o_r), _center(o_v)
    base = lags[k] * 5
    fl = list(range(base - 8, base + 9))
    f = _xcorr(fr, fv, fl)
    best = fl[max(range(len(f)), key=f.__getitem__)]
    return best * 20, round(z, 1)


# ---- letra contra la VOZ de la propia cancion (para cualquier cancion, tambien del catalogo) ----
# Donde suena la voz se estima sin IA: la voz va casi siempre al centro de la mezcla y en la banda de 300-4000 Hz,
# asi que por cada trozo de 20 ms se mide la energia de esa banda que esta en el centro (medio menos 2x lateral,
# bin a bin del espectro) frente al total. La letra dice cuando se canta (palabras, o lineas con su duracion
# estimada): se prueba cada desfase de -12 a +12 s (cada 20 ms, con sumas acumuladas: barato) y gana el que mas voz
# deja dentro de lo cantado. Un segundo detector (ataques de la voz frente al inicio de cada palabra) tiene que
# preferir tambien el desfase nuevo al actual. Solo se mueve con un pico claro y unico: medido con 15 canciones y 5
# desfases artificiales cada una (75 casos), corrige 4 de cada 10 desfases y no se equivoca en ninguno; en la duda
# deja la letra como esta. Necesita numpy (escritorio; en el servidor del movil, pkg install python-numpy)
_VSR, _VHOP, _VFFT, _VLAG = 16000, 320, 1024, 12000


def _voice_feats(fp):
    import numpy as np
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", fp, "-t", "720", "-vn", "-ar", str(_VSR), "-ac", "2",
                        "-f", "s16le", "-"], capture_output=True, timeout=180,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    x = np.frombuffer(r.stdout[:len(r.stdout) // 4 * 4], dtype="<i2").astype(np.float32).reshape(-1, 2) / 32768
    mid, side = (x[:, 0] + x[:, 1]) * .5, (x[:, 0] - x[:, 1]) * .5
    nfr = (len(mid) - _VFFT) // _VHOP
    if nfr < 1000:
        return None, None
    win = np.hanning(_VFFT).astype(np.float32)
    f = np.fft.rfftfreq(_VFFT, 1 / _VSR)
    vb, ab = (f >= 300) & (f <= 4000), (f >= 60) & (f <= 7500)
    voice, flux, prev = np.zeros(nfr, np.float32), np.zeros(nfr, np.float32), None
    for c0 in range(0, nfr, 1500):
        c1 = min(nfr, c0 + 1500)
        idx = np.arange(c0, c1)[:, None] * _VHOP + np.arange(_VFFT)[None, :]
        M = np.abs(np.fft.rfft(mid[idx] * win, axis=1)) ** 2
        S = np.abs(np.fft.rfft(side[idx] * win, axis=1)) ** 2
        C = np.maximum(0, M[:, vb] - 2 * S[:, vb])
        voice[c0:c1] = C.sum(1) / (M[:, ab].sum(1) + 1e-7)
        L = np.log1p(C * 1e4)
        L2 = np.vstack([(prev if prev is not None else L[0])[None, :], L])
        flux[c0:c1] = np.maximum(0, np.diff(L2, axis=0)).sum(1)
        prev = L[-1]
    loud = np.log10(np.maximum(1e-9, (mid[:nfr * _VHOP].reshape(nfr, _VHOP) ** 2).mean(1)))
    quiet = loud < np.percentile(loud, 8) + .5
    voice[quiet] = 0; flux[quiet] = 0
    voice = np.convolve(voice, np.ones(5) / 5, "same"); voice -= np.median(voice)
    flux = np.maximum(0, flux - np.convolve(flux, np.ones(50) / 50, "same"))
    return voice, np.convolve(flux, np.ones(3) / 3, "same")


def _sung(lyr):
    """Tramos cantados (ms): cada palabra, o cada linea con una duracion estimada por su numero de palabras."""
    lines = [l for l in (lyr.get("lines") or []) if (l.get("text") or "").strip()]
    iv = []
    for j, l in enumerate(lines):
        syl = l.get("syllabus") or []
        if lyr.get("type") == "Word" and syl:
            iv += [(w["time"], w["time"] + max(80, w.get("duration") or 0)) for w in syl if w.get("time") is not None]
        else:
            nxt = lines[j + 1]["time"] if j + 1 < len(lines) else l["time"] + 5000
            est = 300 * max(1, len(l["text"].split())) + 400
            iv.append((l["time"], min(nxt, l["time"] + est, l["time"] + (l.get("duration") or est))))
    return iv


def _voice_offset(fp, lyr):
    import numpy as np
    voice, flux = _voice_feats(fp)
    if voice is None:
        return 0, 0.0
    n = len(voice)
    iv = [(a, b) for a, b in _sung(lyr) if a - _VLAG >= 0 and b + _VLAG <= n * 20]   # mismos tramos en todo desfase
    if len(iv) < 20:
        return 0, 0.0
    lags = np.arange(-_VLAG, _VLAG + 1, 20)
    P = np.concatenate([[0.0], np.cumsum(voice, dtype=np.float64)])
    s0, e0 = np.array([a for a, _ in iv]) / 20., np.array([b for _, b in iv]) / 20.
    tot = P[-1] / n
    sc = np.empty(len(lags))
    on = np.empty(len(lags))
    for j, L in enumerate(lags):
        a, b = (s0 + L / 20).astype(int), (e0 + L / 20).astype(int)
        c = (b - a).sum()
        sc[j] = (P[b] - P[a]).sum() / c - tot if c else 0
        on[j] = flux[np.clip(a, 0, n - 1)].mean()
    k = int(sc.argmax())
    z = (sc[k] - sc.mean()) / (sc.std() + 1e-12)
    far = np.abs(lags - lags[k]) > 1500
    p2 = sc[far].max() if far.any() else 0
    best = int(lags[k])
    i0 = len(lags) // 2
    ok = z >= 2.2 and p2 > 0 and sc[k] / p2 >= 1.2 and on[max(0, k - 10):k + 11].max() > on[i0 - 10:i0 + 11].max()
    return (best if ok and abs(best) >= 250 else 0), round(float(z), 2)


def _lyr_sig(lyr):
    ln = lyr.get("lines") or []
    return "%s:%s:%d:%s" % (lyr.get("source"), lyr.get("type"), len(ln), ln[0].get("time") if ln else "")


def lyrics_align(vid, title, artist, src="", dur=0):
    """Cuantos ms hay que mover la letra de `vid` (0 = ya cuadra o no se sabe con seguridad).
    Solo para VIDEOS (videoclip, lyric video, subidas): una cancion del catalogo (art track) es la misma grabacion
    contra la que esta cronometrada la letra; compararla con "otra" version (single/album/remaster) daba desfases
    falsos. Y nunca con letras de una fuente atada a ese video (unison): esas ya van con su audio"""
    if not re.fullmatch(r"[\w-]{11}", vid or "") or src == "unison":
        return {"offset": 0}
    try:
        lyr = lyrics(title, artist, dur, vid)   # la misma letra (y cache) que reciben los clientes
    except Exception:
        lyr = {}
    if lyr.get("type") not in ("Word", "Line") or lyr.get("source") == "unison" or lyr.get("auto"):   # auto: ya va con este audio
        return {"offset": 0}
    sig = _lyr_sig(lyr)
    fresh = lambda h: h and h.get("sig") == sig and (h.get("ok") or time.time() - h.get("t", 0) < 6 * 3600)
    hit = _ALIGN.get(vid)
    if fresh(hit):
        return {"offset": hit.get("off", 0), "conf": hit.get("z", 0), "how": hit.get("how", ""), "cached": True}
    with _id_lock("align", vid):
        hit = _ALIGN.get(vid)
        if fresh(hit):
            return {"offset": hit.get("off", 0), "conf": hit.get("z", 0), "how": hit.get("how", ""), "cached": True}
        off, z, ref, ok, how = 0, 0.0, "", True, ""
        try:
            is_video = (video_meta(vid) or {}).get("type") == "video"
            ref = song_id(_qtitle(title), artist) if (title and is_video) else ""
            if ref and ref != vid and (video_meta(ref) or {}).get("type") == "atv":
                off, z = _offset_ms(_audio_file(ref), _audio_file(vid))
                if abs(off) < 250 or abs(off) > 45000:   # minimo: no se nota; enorme: sospechoso (otra cancion)
                    off = 0
                if off:
                    how = "catalog"
            if not off:   # cancion del catalogo (o video sin desfase claro): la letra contra la voz
                try:
                    import numpy   # noqa: F401
                    off, z = _voice_offset(_audio_file(vid), lyr)
                    how = "voice" if off else ""
                except ImportError:
                    pass
        except Exception as e:
            ok = False   # fallo puntual (red, descarga): se reintenta mas tarde
            print("[align]", vid, e)
        with _ALIGN_LOCK:
            _ALIGN[vid] = {"off": off, "z": z, "ref": ref, "t": time.time(), "ok": ok, "sig": sig, "how": how}
        _align_save()
        return {"offset": off, "conf": z, "how": how}


def lyrics(title, artist, dur=0, vid=""):
    """Una sola respuesta por cancion (clave = videoId): todos los dispositivos ven la MISMA letra. Palabra a
    palabra se guarda 1 dia; algo peor (por linea/texto, p. ej. por un fallo puntual de lrc.red) solo 20 min,
    para que el siguiente intento pueda conseguir la mejor."""
    key = "l4:" + (vid or "%s|%s|%d" % (title.lower(), artist.lower(), round(dur or 0)))
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < hit[2]:
        return _autosync(hit[1], vid)
    d = _lyrics(title, artist, dur, vid)
    _CACHE[key] = (time.time(), d, 86400 if d.get("type") == "Word" else 1200)
    return _autosync(d, vid)


def _autosync(d, vid):
    """Letra solo texto (ninguna fuente la tiene sincronizada): se sincroniza con la voz de la propia cancion
    (lyrsync.py, una vez por cancion y en segundo plano). Mientras tanto sale el texto con pending=True y el
    cliente vuelve a preguntar."""
    if d.get("type") != "Static" or not d.get("lines") or not re.fullmatch(r"[\w-]{11}", vid or ""):
        return d
    try:
        import lyrsync
        if lyrsync.APP is None:
            lyrsync.K = _kara()
            lyrsync.APP = sys.modules[__name__]
        got = lyrsync.get(vid, d)
        if got:
            return got
        if lyrsync.pending(vid):
            return dict(d, pending=True)
    except ImportError:   # sin numpy / onnxruntime: el texto tal cual
        pass
    except Exception as e:
        print("[lyrsync]", vid, e)
    return d


def _qtitle(t):
    """Titulo para BUSCAR: sin "(feat. X)" / "(con X)" / "- Remastered 2011" (los catalogos no lo ponen igual)."""
    t = re.sub(r"\s*[\(\[](feat|ft|with|con|prod)\.?\s[^\)\]]*[\)\]]", "", t or "", flags=re.I)
    t = re.sub(r"\s+-\s+.*\b(remaster(ed)?|version|edit|mix|mono|stereo|live|en vivo|acoustic)\b.*$", "", t, flags=re.I)
    return t.strip() or t


def _lyrics(title, artist, dur=0, vid=""):
    """{type: Word|Line|Static, lines:[{time,duration,text,syllabus,bg?,agent?}], writers?, source} en ms.
    Todas las fuentes en paralelo; gana la mejor sincronia:
      palabra:  lrc.red (por ISRC de Deezer o por busqueda) > Deezer > NetEase > Unison > LRCLIB (lyricsfile)
      linea:    LRCLIB > Deezer > NetEase > lrc.red > Unison   (el cliente estima las palabras)
      texto:    LRCLIB > Unison"""
    title = _qtitle(title)
    # todas arrancan a la vez, pero se responde en cuanto la mejor opcion posible esta lista (lrc.red suele
    # tenerla en ~1 s): no se espera a las fuentes lentas (NetEase ~2 s) si ya no pueden ganar
    ex = concurrent.futures.ThreadPoolExecutor(5)
    f = {"chain": ex.submit(_dz_chain, title, artist, dur), "lrsearch": ex.submit(_lrcred_search, title, artist, dur),
         "ne": ex.submit(_ne_lyrics, title, artist, dur), "lrclib": ex.submit(_lrclib, title, artist, dur),
         "un": ex.submit(_unison, vid, title, artist, dur)}
    memo = {}

    def res(k):
        if k not in memo:
            try:
                memo[k] = f[k].result(timeout=15)
            except Exception:
                memo[k] = None
        return memo[k]

    def kind(d, k):
        return d if d and d.get("type") == k and len(d.get("lines") or []) > 3 else None
    lrc = lambda: (res("chain") or {}).get("lrcred") or res("lrsearch")
    dz = lambda: (res("chain") or {}).get("deezer")
    un_ok = lambda: res("un") if res("un") and not res("un").get("low") else None
    order = [lambda: kind(lrc(), "Word"), lambda: kind(dz(), "Word"), lambda: kind(res("ne"), "Word"),
             lambda: kind(un_ok(), "Word"), lambda: kind(res("lrclib"), "Word"),
             lambda: kind(res("lrclib"), "Line"), lambda: kind(dz(), "Line"), lambda: kind(res("ne"), "Line"),
             lambda: kind(lrc(), "Line"), lambda: kind(res("un"), "Word"), lambda: kind(res("un"), "Line"),
             lambda: res("lrclib") if res("lrclib") and res("lrclib").get("lines") else None,
             lambda: res("un") if res("un") and res("un").get("lines") else None]
    try:
        for get in order:
            d = get()
            if d:
                d.pop("low", None)
                return d
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    return {"type": "Static", "lines": [], "source": None}


class _SilentLogger:
    # los fallos ya viajan como excepciones; sin esto yt-dlp spamea ERROR en consola por cada intento
    def debug(self, msg): pass
    def warning(self, msg): pass
    def error(self, msg): pass


_YDL_OPTS = {
    "format": "bestaudio[ext=m4a]/bestaudio/best", "quiet": True, "no_warnings": True, "skip_download": True,
    "logger": _SilentLogger(),
    # SOLO android: es el cliente fiable (web exige PO token) y pedir dos clientes duplica la
    # latencia (yt-dlp los consulta en serie: ~3.2s vs ~1.5s). Fallback a web en _extract.
    # player_skip: android no necesita la pagina web, los configs ni el JS del player (no firma).
    # Medido en el Tecno: 1.5s -> ~1s por extraccion (y sin la pagina web, una peticion menos)
    "extractor_args": {"youtube": {"player_client": ["visionos"], "player_skip": ["js"]}},
    "noplaylist": True,
}
# FORMATO (sep-2026): YouTube sirve el audio-solo (140/251) del cliente android SOLO por SABR ->
# bestaudio cae al itag 18 (mp4 360p con audio, ~1.7x mas bytes). android_vr SI lista el 140
# pero sin PO token googlevideo da 403 pasado el primer MB (probado con range). Se queda el 18.

# instancias YoutubeDL reutilizables (crear una por extraccion cuesta ~0.3-0.5s en el Tecno).
# ThreadingHTTPServer abre un hilo por peticion -> pool compartido, una instancia por uso a la vez
import queue as _queue
_ydl_pool = _queue.LifoQueue()


# perfiles de extraccion por orden de rapidez (todos android: sin PO token ni JS). Si una version de yt-dlp rompe el
# rapido (2026.12.6: con player_skip=configs TODA extraccion fallaba con un error interno, "cannot access local
# variable 'new_player_ytcfg'") se prueba el siguiente y el que funciona se queda para el resto de la sesion
# dic-2026: android ya no lista NINGUN formato ("Requested format is not available": no sonaba nada). visionos (el que
# usa yt-dlp por defecto) da el m4a de audio (itag 140) sin PO token ni JS; necesita la pagina (con player_skip=webpage
# YouTube pide "confirmar que no eres un bot"). Sus links van lentisimos de una tirada (~32 KB/s): se bajan por trozos
# con Range (ver _audio_fetch1)
_YDL_PROFILES = [
    {"player_client": ["visionos"], "player_skip": ["js"]},
    {"player_client": ["visionos"]},
    {"player_client": ["android"], "player_skip": ["webpage", "configs", "js"]},
    {"player_client": ["android"], "player_skip": ["webpage", "js"]},
    {"player_client": ["android"], "player_skip": ["js"]},
    {"player_client": ["android"]},
]
_ydl_prof = [0]
_NET_ERR = ("timed out", "timeout", "getaddrinfo", "connection", "network is unreachable", "unable to download api",
            "temporary failure", "ssl")


def _ydl_use_profile(i):
    _ydl_prof[0] = i
    _YDL_OPTS["extractor_args"] = {"youtube": dict(_YDL_PROFILES[i])}
    while True:   # las instancias del pool tienen las opciones del perfil anterior
        try:
            _ydl_pool.get_nowait()
        except _queue.Empty:
            break


def _extract_with(video_id, cookies_browser=None, clients=None, cookiefile=None):
    if clients or cookies_browser or cookiefile:
        return _extract_once(video_id, cookies_browser, clients, cookiefile)
    cur = _ydl_prof[0]
    try:
        return _extract_once(video_id)
    except Exception as e:
        m = str(e).lower()
        # tema restringido o sin red: otro perfil no lo arregla
        if any(x in m for x in _RESTRICTED) or any(x in m for x in _NET_ERR):
            raise
        first = e
    for i in range(len(_YDL_PROFILES)):
        if i == cur:
            continue
        _ydl_use_profile(i)
        try:
            u = _extract_once(video_id)
            print("[yt-dlp] perfil %d en uso (el %d fallo: %s)" % (i, cur, str(first)[:120]), flush=True)
            return u
        except Exception:
            pass
    _ydl_use_profile(cur)
    raise first


def _extract_once(video_id, cookies_browser=None, clients=None, cookiefile=None):
    url = "https://music.youtube.com/watch?v=" + video_id
    if clients or cookies_browser or cookiefile:   # variantes raras (fallback/age-gate): instancia propia
        opts = dict(_YDL_OPTS)
        if clients:
            opts["extractor_args"] = {"youtube": {"player_client": list(clients)}}
        if cookies_browser:
            opts["cookiesfrombrowser"] = (cookies_browser,)   # cookies del navegador para sortear el age-gate
        if cookiefile:
            # con cuenta los clientes validos (web_music/tv) firman los links con el JS del player:
            # hace falta un runtime JS (node/deno) + el paquete yt-dlp-ejs; android no admite cookies
            opts["cookiefile"] = cookiefile
            opts["js_runtimes"] = {"deno": {}, "node": {}}
        with YoutubeDL(opts) as y:
            info = y.extract_info(url, download=False)
    else:
        try:
            y = _ydl_pool.get_nowait()
        except _queue.Empty:
            y = YoutubeDL(dict(_YDL_OPTS))
        try:
            info = y.extract_info(url, download=False)
        finally:
            _ydl_pool.put(y)
    return (info.get("url") or (info.get("requested_formats") or [{}])[0].get("url")
            or info["formats"][-1]["url"])


def _norm_title(t):
    # sin parentesis/corchetes (Official Video, Audio...) ni signos; minusculas alfanumericas
    t = re.sub(r"[\(\[][^\)\]]*[\)\]]", " ", (t or "").lower())
    return re.sub(r"[^a-z0-9]+", "", t)


_ALT_BAD = ("slowed", "sped", "reverb", "8d", "live", "cover", "remix", "mashup",
            "instrumental", "karaoke", "nightcore", "loop", "hour", "fanmade", "concert")


def _dur_secs(s):
    try:
        out = 0
        for v in str(s).split(":"):
            out = out * 60 + int(v)
        return out or None
    except Exception:
        return None


def _alt_ids(video_id):
    # age-gated: busca el MISMO tema en subida alternativa NO restringida (Art Track / audio/lyrics de YouTube)
    try:
        req = urllib.request.Request(
            "https://www.youtube.com/oembed?url=https%3A%2F%2Fwww.youtube.com%2Fwatch%3Fv%3D" + video_id + "&format=json",
            headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as r:
            d = json.loads(r.read().decode())
        title = d.get("title", "")
        author = d.get("author_name", "").replace(" - Topic", "").strip()
        if not title:
            return []
        want = _norm_title(title)
        na = _norm_title(author)

        def sim(t):
            nt = _norm_title(t)
            if na:
                if nt.startswith(na):
                    nt = nt[len(na):]
                elif nt.endswith(na):
                    nt = nt[:-len(na)]
            return difflib.SequenceMatcher(None, want, nt).ratio()

        base = re.sub(r"[\(\[][^\)\]]*[\)\]]", " ", title).strip()

        def _ytsearch():
            with YoutubeDL({"quiet": True, "no_warnings": True, "logger": _SilentLogger(),
                            "extract_flat": True, "skip_download": True}) as y:
                return y.extract_info("ytsearch12:" + (author + " " + base).strip(), download=False)

        # YT Music (songs) y YouTube normal en paralelo
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            f_res = ex.submit(search, (base + " " + author).strip(), "songs")
            f_yd = ex.submit(_ytsearch)
            res = f_res.result()
            try:
                yd = f_yd.result()
            except Exception:
                yd = {}
        exp = None   # duracion esperada segun YT Music (el propio id restringido aparece en songs)
        for x in res:
            if x.get("id") == video_id:
                exp = _dur_secs(x.get("duration"))
                break
        cand = [(sim(x.get("title")), x["id"]) for x in res[:8]
                if x.get("id") and x["id"] != video_id and sim(x.get("title")) >= 0.85]
        # YouTube normal: canales lyric/audio suelen tener el tema sin restriccion
        try:
            for e in yd.get("entries") or []:
                t = e.get("title") or ""
                if not e.get("id") or e["id"] == video_id or any(b in t.lower() for b in _ALT_BAD):
                    continue
                s = sim(t)
                dur = e.get("duration")
                if s >= 0.85 and not (exp and dur and abs(dur - exp) > 5):
                    cand.append((s, e["id"]))
        except Exception:
            pass
        seen, out = set(), []
        for s, i in sorted(cand, key=lambda z: -z[0]):
            if i not in seen:
                seen.add(i)
                out.append(i)
        return out[:5]
    except Exception:
        return []


def _session_files():
    """Sesiones de YouTube guardadas (auth/browser*.json). Primero la del dispositivo que pide;
    luego cualquier otra (solo se usan para sacar el audio de temas restringidos/rotos)."""
    own = getattr(_REQ, "bid", "")
    return sorted((os.path.join(AUTH_DIR, n) for n in os.listdir(AUTH_DIR)
                   if re.fullmatch(r"browser(_[0-9a-f]{16})?\.json", n)) if os.path.isdir(AUTH_DIR) else [],
                  key=lambda p: not (own and p.endswith("_%s.json" % own)))


def _session_cookiefiles():
    """Las mismas sesiones en formato Netscape (cookiefile de yt-dlp)."""
    out = []
    for src in _session_files():
        dst = src[:-5] + ".ytdlp.txt"
        try:
            if not os.path.isfile(dst) or os.path.getmtime(dst) < os.path.getmtime(src):
                with open(src, encoding="utf8") as f:
                    ck = {k.lower(): v for k, v in json.load(f).items()}.get("cookie", "")
                rows = ["# Netscape HTTP Cookie File"]
                for p in ck.split(";"):
                    k, _, v = p.strip().partition("=")
                    if k and v:
                        rows.append("\t".join((".youtube.com", "TRUE", "/", "TRUE", "2147483647", k, v)))
                if len(rows) == 1:
                    continue
                with open(dst, "w", encoding="utf8") as f:
                    f.write("\n".join(rows) + "\n")
            out.append(dst)
        except Exception:
            continue
    return out


_RESTRICTED = ("age", "sign in", "error code: 152", "inappropriate", "confirm your")


# YouTube pide "confirmar que no eres un bot" a esta IP (demasiadas extracciones seguidas, p. ej. descargando una
# biblioteca entera). No es una restriccion del tema: no se marca como gated. Mientras dura, las descargas offline no
# tocan YouTube (429) para que la IP se enfrie; la reproduccion sigue intentandolo con sus alternativas
_BOT = {"until": 0.0}
_BOT_COOL = 900


class _BotBlocked(RuntimeError):
    pass


class _Restricted(RuntimeError):
    """Explicita / restriccion de edad: el cliente android no la da; audio_fetch va por la sesion."""


def _extract(video_id):
    gated = _CACHE.get("gated:" + video_id)   # ya se sabe restringido: sin el intento android (~1s)
    if gated and time.time() - gated[0] < 7 * 86400:
        raise _Restricted("age")
    try:
        return _extract_with(video_id)
    except Exception as e:
        if not any(s in str(e).lower() for s in _RESTRICTED):
            return _extract_with(video_id, clients=["default"])   # raro: los perfiles fallaron sin age-gate
        if "not a bot" in str(e).lower():
            _BOT["until"] = time.time() + _BOT_COOL
            raise _Restricted(str(e))
        _CACHE["gated:" + video_id] = (time.time(), 1)
        raise _Restricted(str(e))


# ---------- via rapida con la sesion: player de web_safari directo + HLS ----------
# Para temas explicitos (android no los da) y para los de itag 18 roto. yt-dlp tarda ~14s en el Tecno
# (pide pagina, configs, otro cliente y lanza node en frio para resolver el reto "n"); aqui: 1 POST
# a /player (~0.7s) + el reto "n" del manifest en un node PERSISTENTE que ya tiene el player
# preprocesado (~0.2s) + segmentos en paralelo + ffmpeg solo remuxa el audio.
_JSCW_JS = r"""
const vm = require("vm"), rl = require("readline").createInterface({ input: process.stdin });
let ready = false;
rl.on("line", (l) => {
  let out;
  try {
    const m = JSON.parse(l);
    if (!ready) { vm.runInThisContext(m.lib + "\nObject.assign(globalThis, lib);\n" + m.core); ready = true; out = { type: "ready" }; }
    else out = globalThis.jsc(m);
  } catch (e) { out = { type: "error", error: String(e && e.stack || e) }; }
  process.stdout.write(JSON.stringify(out) + "\n");
});
"""
_PLAYER = {"t": 0, "pid": None, "url": None, "sts": None, "js": None}
_player_lock = threading.Lock()


def _yt_get(url, ua="Mozilla/5.0", timeout=15):
    if not re.match(r"https://([\w-]+\.)*(youtube\.com|googlevideo\.com)/", url):   # solo YouTube (anti-SSRF)
        raise IOError("host no permitido")
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": ua}), timeout=timeout) as r:
        return r.read()


def _player_info():
    """id del player JS vigente + su signatureTimestamp (se revisa cada 6h; cambia ~semanal)."""
    with _player_lock:
        if time.time() - _PLAYER["t"] < 6 * 3600 and _PLAYER["sts"]:
            return dict(_PLAYER)
        ifr = _yt_get("https://www.youtube.com/iframe_api").decode()
        pid = re.search(r"/s/player/([0-9a-fA-F]{8})/", ifr.replace("\\/", "/")).group(1)
        if pid != _PLAYER["pid"] or not _PLAYER["sts"]:
            # variante "tv" del player (como yt-dlp desde 2026.11.23): con la principal (base.js) los players nuevos
            # (b485e332...) rompen el preprocesado de yt-dlp-ejs ("a.addOnDisposeCallback is not a function").
            # El reto n es el mismo para todos los clientes; el STS va truncado a 5 cifras (igual que yt-dlp)
            url = "https://www.youtube.com/s/player/%s/tv-player-ias.vflset/tv-player-ias.js" % pid
            js = _yt_get(url, timeout=30).decode()
            _PLAYER.update(pid=pid, url=url, js=js,
                           sts=int(re.search(r"(?:signatureTimestamp|sts)\s*:\s*(\d{5,})", js).group(1)[:5]))
        _PLAYER["t"] = time.time()
        return dict(_PLAYER)


class _JscWorker:
    """node persistente (sandbox --permission: sin disco ni red) con el solver de yt-dlp-ejs."""
    def __init__(self):
        self.p, self.lock, self.pre = None, threading.Lock(), {}

    def _call(self, o):
        self.p.stdin.write(json.dumps(o) + "\n")
        self.p.stdin.flush()
        line = self.p.stdout.readline()
        if not line:
            raise IOError("solver cerrado")
        return json.loads(line)

    def _start(self):
        import shutil
        import yt_dlp_ejs.yt.solver as ejs_solver
        node = shutil.which("node")
        if not node:
            raise IOError("sin node")
        path = os.path.join(CACHE_DIR, "jscw.js")
        with open(path, "w", encoding="utf8") as f:
            f.write(_JSCW_JS)
        # --allow-fs-read solo del propio script: algunas versiones de node (Windows, 22.x) no dejan leer ni el de entrada
        self.p = subprocess.Popen([node, "--permission", "--allow-fs-read=" + path, path], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True, encoding="utf8")
        self._call({"lib": ejs_solver.lib(), "core": ejs_solver.core()})

    def _preprocessed(self, pi):
        pre = self.pre.get(pi["pid"])
        if pre:
            return pre
        fp = os.path.join(CACHE_DIR, "jsc_tv_%s.js" % pi["pid"])   # sobrevive reinicios (~4MB, solo el vigente)
        if os.path.isfile(fp):
            with open(fp, encoding="utf8") as f:
                pre = f.read()
        else:
            js = pi["js"] or _yt_get(pi["url"], timeout=30).decode()
            r = self._call({"type": "player", "player": js, "requests": [], "output_preprocessed": True})
            pre = r.get("preprocessed_player")
            if not pre:
                raise IOError("preprocesado: %s" % str(r)[:200])
            for n in os.listdir(CACHE_DIR):
                if n.startswith("jsc_") and n.endswith(".js"):
                    os.remove(os.path.join(CACHE_DIR, n))
            with open(fp, "w", encoding="utf8") as f:
                f.write(pre)
            _PLAYER["js"] = None   # ya no hace falta en memoria
        self.pre = {pi["pid"]: pre}
        return pre

    def solve_n(self, pi, challenge):
        with self.lock:
            try:
                if not self.p or self.p.poll() is not None:
                    self._start()
                r = self._call({"type": "preprocessed", "preprocessed_player": self._preprocessed(pi),
                                "requests": [{"type": "n", "challenges": [challenge]}]})
                res = (r.get("responses") or [{}])[0]
                if res.get("type") != "result":
                    raise IOError("reto n: %s" % str(r)[:200])
                return res["data"][challenge]
            except Exception:
                if self.p:
                    self.p.kill()
                self.p = None
                raise


_jsc = _JscWorker()


def _jsc_warm():
    # al arrancar el server: player + node + preprocesado listos -> el 1er tema restringido no los paga
    try:
        _jsc.solve_n(_player_info(), "aaaaaaaaaaaaaaaa")
    except Exception:
        pass


def _web_hls_url(video_id, session_file):
    """hlsManifestUrl del cliente web_safari con la sesion (explicitas incluidas), reto n resuelto."""
    try:
        from yt_dlp.extractor.youtube._base import INNERTUBE_CLIENTS
        client = dict(INNERTUBE_CLIENTS["web_safari"]["INNERTUBE_CONTEXT"]["client"])   # version al dia con yt-dlp
    except Exception:
        client = {"clientName": "WEB", "clientVersion": "2.20250925.01.00", "userAgent":
                  "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/15.5 Safari/605.1.15,gzip(gfe)"}
    with open(session_file, encoding="utf8") as f:
        h = {k.lower(): v for k, v in json.load(f).items()}
    ck = h.get("cookie", "")
    m = re.search(r"(?:^|;\s*)(?:__Secure-3PAPISID|SAPISID)=([^;]+)", ck)
    if not m:
        raise IOError("sesion sin SAPISID")
    pi = _player_info()
    origin, ts, ua = "https://www.youtube.com", str(int(time.time())), client.get("userAgent") or "Mozilla/5.0"
    auth = "SAPISIDHASH %s_%s" % (ts, hashlib.sha1(("%s %s %s" % (ts, m.group(1), origin)).encode()).hexdigest())
    body = {"context": {"client": dict(client, hl="es")}, "videoId": video_id, "contentCheckOk": True, "racyCheckOk": True,
            "playbackContext": {"contentPlaybackContext": {"html5Preference": "HTML5_PREF_WANTS",
                                                           "signatureTimestamp": pi["sts"]}}}
    hdrs = {"Content-Type": "application/json", "Cookie": ck, "Authorization": auth, "X-Origin": origin,
            "Origin": origin, "X-Goog-AuthUser": "0", "User-Agent": ua, "X-Youtube-Client-Name": "1",
            "X-Youtube-Client-Version": client.get("clientVersion", "")}
    if h.get("x-goog-visitor-id"):
        hdrs["X-Goog-Visitor-Id"] = h["x-goog-visitor-id"]
    req = urllib.request.Request(origin + "/youtubei/v1/player?prettyPrint=false", data=json.dumps(body).encode(), headers=hdrs)
    with urllib.request.urlopen(req, timeout=15) as r:
        d = json.loads(r.read())
    hls = (d.get("streamingData") or {}).get("hlsManifestUrl")
    if not hls:
        raise IOError("sin HLS: %s" % (d.get("playabilityStatus") or {}).get("status"))
    n = re.search(r"/n/([^/]+)/", urlparse(hls).path)
    if n:
        hls = hls.replace("/n/%s/" % n.group(1), "/n/%s/" % _jsc.solve_n(pi, n.group(1)), 1)
    return hls, ua, time.time() + _ad_wait(d)


def _ad_wait(d):
    """Cuenta sin Premium: con anuncio previo googlevideo da 403 a los segmentos hasta que el anuncio
    se podria saltar (~5s desde la peticion al player). Mismo calculo que yt-dlp (available_at)."""
    rends = []
    for p in d.get("adPlacements") or []:
        c = (p.get("adPlacementRenderer") or {})
        if ((c.get("config") or {}).get("adPlacementConfig") or {}).get("kind") == "AD_PLACEMENT_KIND_START":
            rends.append((c.get("renderer") or {}).get("instreamVideoAdRenderer"))
    for sl in d.get("adSlots") or []:
        r = sl.get("adSlotRenderer") or {}
        if (r.get("adSlotMetadata") or {}).get("triggerEvent") != "SLOT_TRIGGER_EVENT_BEFORE_CONTENT":
            continue
        rc = ((((r.get("fulfillmentContent") or {}).get("fulfilledLayout") or {})
               .get("playerBytesAdLayoutRenderer") or {}).get("renderingContent") or {})
        rends.append(rc.get("instreamVideoAdRenderer"))
        for lay in (rc.get("playerBytesSequentialLayoutRenderer") or {}).get("sequentialLayouts") or []:
            rends.append(((lay.get("playerBytesAdLayoutRenderer") or {}).get("renderingContent") or {})
                         .get("instreamVideoAdRenderer"))
    wait = 0.0
    for r in rends:
        if not isinstance(r, dict):
            continue
        if r.get("skipOffsetMilliseconds") is not None:
            wait += float(r["skipOffsetMilliseconds"]) / 1000
        else:
            try:
                wait += int(parse_qs(r.get("playerVars") or "")["length_seconds"][-1])
            except Exception:
                pass
    return min(wait, 60)


def _hls_download(master, ua, available_at, dst):
    """Variante 360p (AAC-LC 128k, el mismo audio del itag 18) -> segmentos en paralelo -> ffmpeg
    se queda con el audio sin recodificar. Las playlists se pueden pedir ya; los segmentos, cuando
    pase el anuncio (available_at)."""
    lines = _yt_get(master, ua).decode().splitlines()
    vars_ = [l for l in lines if l.startswith("http")]
    var = next((v for it in ("93", "94", "92", "91", "95") for v in vars_ if "/itag/%s/" % it in v), None)
    if not var:
        raise IOError("sin variante")
    segs = [urljoin(var, l) for l in _yt_get(var, ua).decode().splitlines() if l and not l.startswith("#")]
    if not segs or len(segs) > 2000:
        raise IOError("playlist rara")
    wait = available_at - time.time()
    if wait > 0:
        time.sleep(wait + 0.5)
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        data = list(ex.map(lambda u: _yt_get(u, ua, timeout=30), segs))
    if sum(map(len, data)) > 4 * AUDIO_MAX_MB * 1024 * 1024:
        raise IOError("demasiado grande")
    ts = dst + ".ts"
    try:
        with open(ts, "wb") as f:
            for b in data:
                f.write(b)
        del data
        r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", ts, "-vn", "-c:a", "copy",
                            "-movflags", "+faststart", "-f", "mp4", dst], capture_output=True, timeout=120)
        if r.returncode:
            raise IOError("ffmpeg: %s" % r.stderr[-200:])
    finally:
        try:
            os.remove(ts)
        except OSError:
            pass


def song_id(title, artist):
    # devuelve el videoId del "art track" (audio) para reemplazar un music video
    res = search((title + " " + artist).strip(), "songs")
    return res[0]["id"] if res else ""


# ---------- cache de audio: links (con su caducidad real) + bytes en disco ----------
# Links de googlevideo: persistidos en cache/urls.json con el `expire` que trae la propia URL (~6h)
# menos un margen; sobreviven a reinicios del server. Bytes: cache/audio/<id>.mp4 (LRU por mtime,
# tope en MB) -> una cancion repetida no toca YouTube (ni extraccion ni descarga).
CACHE_DIR = os.path.join(DATA, "cache")
AUDIO_DIR = os.path.join(CACHE_DIR, "audio")
os.makedirs(AUDIO_DIR, exist_ok=True)
_URLS_FILE = os.path.join(CACHE_DIR, "urls.json")
_URL_MARGIN = 900   # no servir links a <15min de caducar: la descarga podria cortarse a mitad
AUDIO_MAX_MB = 60   # una cancion en itag 18 ~4-10MB; mas que esto no es musica (o es abuso)
AUDIO_CACHE_MB = int(os.environ.get("BLYATT_AUDIO_CACHE_MB") or (2048 if os.environ.get("BLYATT_HOST") else 1024))

# ajustes de la app de escritorio (Configuracion): los lee tambien main.py (bandeja, atajos, arranque)
SETTINGS_FILE = os.path.join(DATA, "settings.json")
SETTINGS_HOOK = None   # main.py: aplica en caliente lo que cambia (bandeja, atajos)
_SET_DEF = {"tray": False, "start_min": False, "hotkeys": False, "auto_update": True, "cache_mb": AUDIO_CACHE_MB}
_SET_CACHE = (512, 1024, 2048, 4096, 8192)
_set_lock = threading.Lock()


def settings():
    try:
        with open(SETTINGS_FILE, encoding="utf8") as f:
            d = json.load(f)
    except Exception:
        d = {}
    return {k: d.get(k, v) if type(d.get(k, v)) is type(v) else v for k, v in _SET_DEF.items()}


def settings_set(d):
    with _set_lock:
        cur = settings()
        for k, v in (d or {}).items():
            if k in _SET_DEF and type(v) is type(_SET_DEF[k]) and (k != "cache_mb" or v in _SET_CACHE):
                cur[k] = v
        tmp = SETTINGS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf8") as f:
            json.dump(cur, f)
        os.replace(tmp, SETTINGS_FILE)
    if SETTINGS_HOOK:
        SETTINGS_HOOK(cur)
    if "cache_mb" in (d or {}):
        threading.Thread(target=_audio_evict, daemon=True).start()   # al bajar el tope se recorta ya
    return cur


def audio_cache(clear=False):
    """Uso de la cache de canciones (y vaciarla). Lo que se esta sirviendo ahora no se puede borrar: se queda."""
    used = 0
    try:
        for n in os.listdir(AUDIO_DIR):
            fp = os.path.join(AUDIO_DIR, n)
            if clear and not n.endswith(".part"):
                try:
                    os.remove(fp)
                    continue
                except OSError:
                    pass
            used += os.path.getsize(fp)
    except OSError:
        pass
    return {"mb": round(used / 1048576), "cap": settings()["cache_mb"]}
_urls_lock = threading.Lock()
_id_locks, _id_locks_lock = {}, threading.Lock()


def _id_lock(kind, vid):   # un lock por (tipo, cancion): play + precarga de la misma no duplican trabajo
    with _id_locks_lock:
        return _id_locks.setdefault((kind, vid), threading.Lock())


def _url_expiry(u):
    try:
        return int(parse_qs(urlparse(u).query)["expire"][0])
    except Exception:
        return int(time.time()) + 3 * 3600


def _load_urls():
    try:
        with open(_URLS_FILE, encoding="utf8") as f:
            now = time.time()
            return {k: tuple(v) for k, v in json.load(f).items() if v[1] - _URL_MARGIN > now}
    except Exception:
        return {}


_URLS = _load_urls()


def _save_urls():
    with _urls_lock:
        now = time.time()
        for k in [k for k, v in _URLS.items() if v[1] - _URL_MARGIN <= now]:
            _URLS.pop(k, None)
        data = dict(_URLS)
    try:
        tmp = _URLS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf8") as f:
            json.dump(data, f)
        os.replace(tmp, _URLS_FILE)
    except Exception:
        pass


def audio_url(video_id, fresh=False):
    # fresh=True: la URL guardada fallo (403/410: caducada o de otra IP) -> se purga y se re-extrae
    if fresh:
        _URLS.pop(video_id, None)
    hit = _URLS.get(video_id)
    if hit and hit[1] - _URL_MARGIN > time.time():
        return hit[0]
    with _id_lock("url", video_id):
        hit = _URLS.get(video_id)
        if hit and hit[1] - _URL_MARGIN > time.time():
            return hit[0]
        u = _extract(video_id)
        _URLS[video_id] = (u, _url_expiry(u))
    _save_urls()
    return u


def _audio_path(vid):
    return os.path.join(AUDIO_DIR, re.sub(r"[^\w-]", "_", vid) + ".mp4")


def _audio_evict():
    try:
        files = []
        for n in os.listdir(AUDIO_DIR):
            fp = os.path.join(AUDIO_DIR, n)
            if n.endswith(".part"):
                if time.time() - os.path.getmtime(fp) > 3600:   # restos de descargas cortadas
                    os.remove(fp)
                continue
            st = os.stat(fp)
            files.append((st.st_mtime, st.st_size, fp))
        total, cap = sum(f[1] for f in files), settings()["cache_mb"] * 1024 * 1024
        for _, size, fp in sorted(files):   # mas antiguo (menos usado) primero
            if total <= cap:
                break
            os.remove(fp)
            total -= size
    except Exception:
        pass


def _mp4_ok(path):
    # un mp4 reproducible tiene datos (mdat/moof) ademas de la cabecera (moov): los "stubs" no
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            if f.read(8)[4:] != b"ftyp":
                return True   # no es mp4 (webm...): no se juzga
            f.seek(0)
            while True:
                pos = f.tell()
                h = f.read(8)
                if len(h) < 8:
                    return False
                n, t = struct.unpack(">I4s", h)
                if n == 1:
                    n = struct.unpack(">Q", f.read(8))[0] - 8
                if t == b"moof":
                    return True
                if t == b"mdat":   # el stub declara un mdat de MB pero el archivo acaba en su cabecera
                    return size - pos > 4096 and (n == 0 or size - pos >= n)
                if n < 8:
                    return False
                f.seek(n - 8, 1)
    except Exception:
        return False


def _is_stub(u):
    # sep-2026: en algunos temas YouTube sirve el itag 18 SOLO con la cabecera (~130KB para 4 min,
    # sin audio: ese audio ya solo va por SABR) -> "Unable to decode audio data" en el cliente.
    # El link trae clen (bytes) y dur (s): un mp4 real ronda 16KB/s
    try:
        q = parse_qs(urlparse(u).query)
        clen, dur = int(q["clen"][0]), float(q["dur"][0])
        return dur > 0 and clen / dur < 4000
    except Exception:
        return False


def _hls_audio(video_id, dst):
    """Audio del tema via la sesion guardada: primero la via rapida (~5s), si falla yt-dlp (~14s)."""
    for sf in _session_files()[:2]:
        try:
            _hls_download(*_web_hls_url(video_id, sf), dst)
            if _mp4_ok(dst):
                return True
        except Exception:
            pass
    for cf in _session_cookiefiles()[:2]:
        try:
            opts = dict(_YDL_OPTS)
            opts.update(format="93/94/92/91/95/96", cookiefile=cf, js_runtimes={"deno": {}, "node": {}},
                        extractor_args={"youtube": {"player_client": ["web_safari"]}})
            with YoutubeDL(opts) as y:   # www: con music.youtube.com yt-dlp consulta ademas web_music (+2.5s)
                m3u8 = y.extract_info("https://www.youtube.com/watch?v=" + video_id, download=False)["url"]
            r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", m3u8, "-vn", "-c:a", "copy",
                                "-movflags", "+faststart", "-f", "mp4", dst], capture_output=True, timeout=240)
            if r.returncode == 0 and _mp4_ok(dst):
                return True
        except Exception:
            pass
    return False


def _stub_fallback(vid, part):
    """Tema restringido o con itag 18 roto. Devuelve un link alternativo, o None si ya dejo el
    audio en `part` (via HLS con la sesion)."""
    if _hls_audio(vid, part):
        return None
    alts = _alt_ids(vid)[:4]   # sin sesion/node/ffmpeg: otra subida del mismo tema, en paralelo
    if alts:
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(alts)) as ex:
            futs = [ex.submit(_extract_with, a) for a in alts]
            for f in futs:
                try:
                    u = f.result()
                    if not _is_stub(u):
                        return u
                except Exception:
                    continue
    for br in ("edge", "chrome", "firefox", "brave"):   # escritorio: sesion del navegador del usuario
        try:
            u = _extract_with(vid, br)
            if not _is_stub(u):
                return u
        except Exception:
            continue
    raise IOError("audio no disponible")


class _Partial(IOError):
    pass


_AUDIO_CHUNK = 2 * 1024 * 1024


def audio_fetch(vid, on_start=None, on_chunk=None):
    """Ver _audio_fetch1. Si googlevideo solo entrega el principio (el itag 18 de algunos temas trae la cabecera y
    nada mas, sin que el link lo delate como _is_stub), el tema queda marcado y se baja por la via alternativa (HLS con
    la sesion / otra subida). Una descarga sin cliente esperando (precarga, descargas offline) lo hace en el acto."""
    try:
        return _audio_fetch1(vid, on_start, on_chunk)
    except _Partial:
        if on_start or on_chunk:
            raise IOError("descarga incompleta")
        return _audio_fetch1(vid)


def _audio_fetch1(vid, on_start=None, on_chunk=None):
    """Baja el audio a la cache de disco reenviando cada trozo a on_chunk (streaming al cliente).
    on_start(ctype, length) se llama antes del primer trozo. Si el link guardado da 403/410 se
    re-extrae una vez. Si el cliente se va a mitad (on_chunk lanza) se termina igual la descarga:
    la siguiente vez sale de disco."""
    fp = _audio_path(vid)
    part = fp + ".%d.part" % threading.get_ident()
    for attempt in range(2):
        try:
            src = audio_url(vid, fresh=attempt > 0)
        except _Restricted:
            src = None
        if src is None or _is_stub(src) or _CACHE.get("stub:" + vid):
            src = _stub_fallback(vid, part)
            if src is None:   # HLS ya en disco: se sirve desde ahi
                os.replace(part, fp)
                _audio_evict()
                if on_start:
                    on_start("audio/mp4", os.path.getsize(fp))
                if on_chunk:
                    with open(fp, "rb") as f:
                        for chunk in iter(lambda: f.read(262144), b""):
                            on_chunk(chunk)
                return fp
        try:
            # por trozos: de una tirada googlevideo estrangula algunos links (visionos: ~32 KB/s); con Range cada
            # trozo llega en ~0,2 s
            up = urllib.request.urlopen(urllib.request.Request(src, headers={"User-Agent": "Mozilla/5.0",
                                                                             "Range": "bytes=0-%d" % (_AUDIO_CHUNK - 1)}), timeout=30)
            break
        except urllib.error.HTTPError as e:
            if e.code not in (403, 410) or attempt:
                raise
    with up:
        ctype = up.headers.get("Content-Type", "audio/mp4")
        clen = up.headers.get("Content-Length")
        cr = up.headers.get("Content-Range") or ""   # "bytes 0-2097151/3264188": el tamano real va tras la barra
        if up.status == 206 and re.fullmatch(r"bytes \d+-\d+/\d+", cr.strip()):
            clen = cr.strip().rsplit("/", 1)[1]
        if clen and int(clen) > AUDIO_MAX_MB * 1024 * 1024:
            raise IOError("demasiado grande")
        client_ok = True
        if on_start:
            on_start(ctype, clen)
        got = 0
        try:
            with open(part, "wb") as f:
                def pump(resp):
                    nonlocal got, client_ok
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        f.write(chunk)
                        got += len(chunk)
                        if got > AUDIO_MAX_MB * 1024 * 1024:   # sin Content-Length fiable: corta igual
                            raise IOError("demasiado grande")
                        if client_ok and on_chunk:
                            try:
                                on_chunk(chunk)
                            except Exception:
                                client_ok = False
                try:
                    pump(up)
                except IOError as e:
                    if "grande" in str(e) or not clen:
                        raise
                except Exception:   # conexion cortada / timeout: se retoma abajo
                    if not clen:
                        raise
                # googlevideo a veces corta la respuesta a mitad (p. ej. el videoclip de "How Long": SIEMPRE se quedaba
                # a medias y la cancion no se podia ni descargar ni oir): se retoma desde el ultimo byte con Range
                # (y el resto por trozos con Range, como el primero)
                fails = 0
                while clen and got < int(clen) and fails < 10:
                    before = got
                    try:
                        end = min(got + _AUDIO_CHUNK, int(clen)) - 1
                        rq = urllib.request.Request(src, headers={"User-Agent": "Mozilla/5.0", "Range": "bytes=%d-%d" % (got, end)})
                        with urllib.request.urlopen(rq, timeout=30) as up2:
                            if up2.status != 206:
                                break
                            pump(up2)
                    except IOError as e:
                        if "grande" in str(e):
                            raise
                    except Exception:
                        pass
                    fails = 0 if got > before else fails + 1
            if clen and got != int(clen):
                _CACHE["stub:" + vid] = (time.time(), 1)   # la proxima vez, directo a la via alternativa
                raise _Partial("descarga incompleta")
            if not _mp4_ok(part):   # cabecera sin audio: no se cachea (el cliente no la puede decodificar)
                raise IOError("audio sin datos")
        except Exception:
            try:
                os.remove(part)   # incompleta: no se cachea
            except OSError:
                pass
            raise
    os.replace(part, fp)
    _audio_evict()
    return fp


# Descargas offline en dos fases: si el servidor no tiene la cancion, la baja en segundo plano y la peticion responde
# 202 ("aun no") a los ~25 s: la app vuelve a preguntar. Antes la respuesta esperaba a tener el archivo entero y las
# largas o lentas de bajar pasaban de los 100 s de Cloudflare (524): fallaban SIEMPRE, por mas que se reintentara
_dl_pool = concurrent.futures.ThreadPoolExecutor(max_workers=2)
_dl_bg = {}   # id -> {"t", "done", "err": None | "bot" | "fail"}
_dl_bg_lock = threading.Lock()


def _dl_bg_start(vid):
    with _dl_bg_lock:
        st = _dl_bg.get(vid)
        if st and (not st["done"] or (st["err"] and time.time() - st["t"] < 60)):
            return st   # en marcha, o fallo hace nada (no se reintenta en bucle)
        st = _dl_bg[vid] = {"t": time.time(), "done": False, "err": None}
        for k in [k for k, v in _dl_bg.items() if v["done"] and time.time() - v["t"] > 3600]:
            _dl_bg.pop(k, None)

    def job():
        try:
            with _id_lock("dl", vid):
                fp = _audio_path(vid)
                if os.path.isfile(fp) and not _mp4_ok(fp):
                    os.remove(fp)
                if not os.path.isfile(fp):
                    if time.time() < _BOT["until"]:
                        raise _BotBlocked()
                    try:
                        audio_url(vid)
                    except _Restricted:
                        if time.time() < _BOT["until"]:
                            raise _BotBlocked()
                    audio_fetch(vid)
        except _BotBlocked:
            st["err"] = "bot"
        except Exception:
            st["err"] = "fail"
        st["done"] = True
    _dl_pool.submit(job)
    return st


def audio_only(vid):
    """Solo la pista de audio, sin el video que trae el itag 18 (~25 % del archivo de media; en los videoclips mas
    de la mitad): para las descargas del modo offline, que no lo usan. Remux sin recodificar (~0.3 s en el movil).
    None si ffmpeg falla (se sirve el archivo tal cual). _BotBlocked si YouTube esta limitando a esta IP: una descarga
    no espera los rodeos lentos de la reproduccion (minutos) ni insiste."""
    fd, out = tempfile.mkstemp(suffix=".m4a")
    os.close(fd)
    try:
        with _id_lock("dl", vid):
            fp = _audio_path(vid)
            if os.path.isfile(fp) and not _mp4_ok(fp):
                os.remove(fp)
            if os.path.isfile(fp):
                os.utime(fp)
            else:
                if time.time() < _BOT["until"]:
                    raise _BotBlocked()
                try:
                    audio_url(vid)   # deja el link listo para audio_fetch; aqui se ve si YouTube nos frena
                except _Restricted:
                    if time.time() < _BOT["until"]:
                        raise _BotBlocked()
                audio_fetch(vid)
            r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", fp, "-map", "0:a:0", "-c", "copy",
                                "-movflags", "+faststart", out], capture_output=True, timeout=90)
        if r.returncode == 0 and os.path.getsize(out) > 20000:
            with open(out, "rb") as f:
                return f.read()
    except _BotBlocked:
        raise
    except Exception:
        pass
    finally:
        try:
            os.remove(out)
        except OSError:
            pass
    return None


_prewarm_pool = concurrent.futures.ThreadPoolExecutor(max_workers=2)
_prewarm_seen = {}


def prewarm(ids):
    """Precarga en segundo plano (link + bytes a disco) de las proximas canciones de la cola.
    No gasta datos del tunel (server <-> googlevideo). Dedup 10min por id."""
    now = time.time()
    for vid in ids[:4]:
        if not re.fullmatch(r"[\w-]{6,20}", vid or "") or os.path.isfile(_audio_path(vid)):
            continue
        if now - _prewarm_seen.get(vid, 0) < 600:
            continue
        _prewarm_seen[vid] = now

        def job(v=vid):
            with _id_lock("dl", v):
                if not os.path.isfile(_audio_path(v)):
                    try:
                        audio_fetch(v)
                    except Exception:
                        pass
        _prewarm_pool.submit(job)


# ---------- login con Google (headers de music.youtube.com via ytmusicapi) ----------
# OAuth device-flow descartado: YouTube rechaza tokens de cliente TV en la API interna de
# YT Music (HTTP 400 en todos los endpoints desde finales de 2024). Los headers del navegador
# son la via soportada por ytmusicapi y la cookie dura anios.
AUTH_DIR = os.path.join(DATA, "auth")
BROWSER_FILE = os.path.join(AUTH_DIR, "browser.json")
WEBLOGIN = None   # main.py (pywebview) inyecta aqui el launcher de la ventana de login de Google
WEBLOGOUT = None  # main.py: borra las cookies de Google del perfil WebView2 (para poder cambiar de cuenta)

# --- sesiones por dispositivo (modo servidor) ---
# Cada dispositivo lleva una cookie "bid"; si existe auth/browser_<bid>.json esa es SU sesion.
# Sin sesion propia cae a BROWSER_FILE (la sesion "de la casa", que escribe el weblogin de escritorio).
SERVER_MODE = bool(os.environ.get("BLYATT_HOST"))
_REQ = threading.local()
_ytm_by = {}   # ruta de archivo -> instancia YTMusic


def _bid_path(bid):
    return os.path.join(AUTH_DIR, "browser_%s.json" % bid)


def _bid_file():
    b = getattr(_REQ, "bid", "")
    if b and re.fullmatch(r"[0-9a-f]{16}", b):
        p = _bid_path(b)
        if os.path.exists(p):
            return p
    if SERVER_MODE:
        # sin sesion propia = invitado: en servidor NO se cae a browser.json (esa cuenta es solo del escritorio)
        return _bid_path(b or "anon")
    return BROWSER_FILE


def _purge_session(file):
    # todo lo cacheado con esa sesion (ytlib, acct, sess_alive, col:<playlist privada>...): prefijo "<archivo>|"
    pre = file + "|"
    for k in [k for k in list(_CACHE) if isinstance(k, str) and k.startswith(pre)]:
        _CACHE.pop(k, None)


def _sk(key, file=None):
    # clave de cache ligada a la sesion efectiva (los datos con sesion no se comparten entre cuentas)
    return "%s|%s" % (file or _bid_file(), key)


def _probe_session(cookie_header, user_agent):
    # browse crudo con SAPISIDHASH propio: devuelve (logged_in, visitorData reales de la sesion)
    import hashlib
    try:
        sapisid = next(p.split("=", 1)[1] for p in cookie_header.split("; ") if p.startswith("SAPISID="))
    except StopIteration:
        return False, ""
    origin = "https://music.youtube.com"
    ts = str(int(time.time()))
    sash = hashlib.sha1((ts + " " + sapisid + " " + origin).encode()).hexdigest()
    body = {"context": CTX, "browseId": "FEmusic_liked_playlists"}
    req = urllib.request.Request(
        "https://music.youtube.com/youtubei/v1/browse?prettyPrint=false",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Cookie": cookie_header, "Origin": origin,
                 "X-Origin": origin, "X-Goog-AuthUser": "0",
                 "Authorization": "SAPISIDHASH %s_%s" % (ts, sash), "User-Agent": user_agent})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            d = json.loads(r.read())
    except Exception:
        return False, ""
    rc = d.get("responseContext", {})
    logged = any(p.get("key") == "logged_in" and p.get("value") == "1"
                 for s in rc.get("serviceTrackingParams", []) for p in s.get("params", []))
    return logged, rc.get("visitorData", "")



# ---------- Blyatt Connect: dispositivos (como Spotify Connect) ----------
# Hub por CUENTA de Google (todos los dispositivos con la misma cuenta = un grupo), en memoria del server
# publico (el telefono). El dispositivo ACTIVO reproduce y publica su estado; el resto lo muestra y le manda
# ordenes. Los clientes esperan cambios con long-poll (/connect/poll). La app de escritorio tiene su propio
# server local: reenvia /connect/* al hub remoto (cx_relay) con la cookie de Cloudflare Access de su login.
CONNECT_REMOTE = os.environ.get("BLYATT_CONNECT_REMOTE", "https://blyatt.stream")
CONNECTLOGIN = None   # main.py: ventana para iniciar sesion en Cloudflare Access (escritorio)
UPDATER = None        # main.py (app instalada): modulo updater (releases de GitHub)
UPDATE_RESTART = None  # main.py: instala la version descargada y reinicia la app
WINCTL = None          # main.py: botones de la barra de titulo propia (min / max / close) -> {"max": bool}
AUTOSTART = None       # main.py: abrir al iniciar Windows; AUTOSTART() lee, AUTOSTART(True/False) cambia
_CX = {}
_cx_cond = threading.Condition()
_CX_ONLINE = 40   # s sin sondear = desconectado
_CX_PREP = 25     # s maximos que se espera a que el destino de una transferencia cargue la cancion
_CX_CMDS = {"play", "pause", "next", "prev", "seek", "load", "queue", "shuffle", "repeat"}


def _cx_key():
    """Identidad estable de la cuenta de Google de esta sesion (nombre + foto de la cuenta)."""
    hdr = getattr(_REQ, "acct_hdr", "") or ""
    if re.fullmatch(r"[0-9a-f]{40}", hdr):   # relay del escritorio (ya paso por Cloudflare Access)
        return hdr
    f = _bid_file()
    if not os.path.isfile(f):
        return None
    try:
        info = _acct_cached()
    except Exception:
        info = {}
    kf = f + ".cx"   # ultima identidad conocida de esta sesion
    if not info.get("name"):
        # la sesion de YouTube caduco (o YouTube no respondio): la cuenta sigue siendo la misma. Antes Dispositivos
        # devolvia "no_account" y este equipo desaparecia del grupo sin avisar (el movil no veia la PC sonando)
        try:
            with open(kf, encoding="utf8") as fh:
                k = fh.read().strip()
            return k if re.fullmatch(r"[0-9a-f]{40}", k) else None
        except OSError:
            return None
    photo = re.sub(r"=[^/]*$", "", info.get("photo") or "")   # sin el sufijo de tamano
    k = hashlib.sha1(("%s|%s" % (info["name"], photo)).encode()).hexdigest()
    try:
        with open(kf, encoding="utf8") as fh:
            same = fh.read().strip() == k
    except OSError:
        same = False
    if not same:
        try:
            with open(kf, "w", encoding="utf8") as fh:
                fh.write(k)
        except OSError:
            pass
    return k


def _acct_cached():
    """Nombre y foto de la cuenta (1 h). Un fallo (sesion caducada, YouTube sin responder) no se guarda una hora:
    se vuelve a intentar en la siguiente consulta"""
    v = cached(_sk("acct"), 3600, _account_info) or {}
    if not v.get("name"):
        _CACHE.pop(_sk("acct"), None)
    return v


def _cx_bump(h):
    h["ver"] += 1
    _cx_cond.notify_all()


def _cx_online(h, now):
    return {d for d, v in h["devices"].items() if now - v["seen"] < _CX_ONLINE}


def _cx_expire(h, now):
    on = _cx_online(h, now)
    changed = on != h.get("osig")
    h["osig"] = on
    if h["active"] and h["active"] not in on:   # el que sonaba se fue (app cerrada / sin red)
        # la musica paro cuando dejo de dar senal, no ahora: se extrapola solo hasta su ultimo sondeo
        gone = (h["devices"].get(h["active"]) or {}).get("seen", now)
        st = _cx_extrap(h["state"], min(now, gone))
        if st:
            st["playing"] = False
            h["state"] = st
        h["active"] = None
        changed = True
    x = h.get("xfer")
    if x and now - x["at"] > _CX_PREP:   # el destino no termino de cargar: se entrega igual (sin fundido)
        _cx_xfer_go(h, now, False)
    if changed:
        _cx_bump(h)


def _cx_xfer_go(h, now, fade):
    """Transferencia preparada: el destino ya cargo la cancion, el activo le entrega su estado exacto."""
    x = h.pop("xfer", None)
    cur = h["active"]
    if not x or (cur and cur != x["from"]):   # mientras tanto empezo a sonar otro dispositivo
        return
    if cur and cur in _cx_online(h, now):
        _cx_cmd(h, cur, {"type": "handoff", "to": x["to"], "fade": fade})
    else:
        h["active"] = x["to"]
        _cx_cmd(h, x["to"], {"type": "take", "state": _cx_extrap(h["state"], now)})
    _cx_bump(h)


def _cx_extrap(st, now):
    if not st:
        return None
    st = dict(st)
    if st.get("playing"):
        st["pos"] = min(float(st.get("pos") or 0) + (now - st["ts"]), float(st.get("dur") or 1e9))
    st["ts"] = now
    return st


def _cx_cmd(h, dev, c):
    q = h["cmds"].setdefault(dev, [])
    q.append(c)
    del q[:-20]


def _cx_song(x):
    if not isinstance(x, dict) or not re.fullmatch(r"[\w-]{6,20}", str(x.get("id") or "")):
        return None
    o = {k: x[k] for k in ("id", "title", "artist", "cover", "duration", "explicit") if k in x}
    if x.get("rec"):
        o["rec"] = True
    if x.get("wide"):
        o["wide"] = True
    for k in ("title", "artist", "cover", "duration"):
        if k in o:
            o[k] = str(o[k])[:500]
    if isinstance(x.get("artists"), list):
        o["artists"] = [{"name": str(a.get("name", ""))[:120], "id": a.get("id")} for a in x["artists"][:8] if isinstance(a, dict)]
    if isinstance(x.get("album"), dict):
        o["album"] = {"name": str(x["album"].get("name", ""))[:200], "id": x["album"].get("id")}
    return o


def _cx_clean(st, dev, now):
    st = st if isinstance(st, dict) else {}
    q = [y for y in (_cx_song(x) for x in (st.get("queue") or [])[:400]) if y]
    return {"track": _cx_song(st.get("track")), "pos": max(0.0, float(st.get("pos") or 0)),
            "dur": max(0.0, float(st.get("dur") or 0)), "playing": bool(st.get("playing")), "queue": q,
            "qi": max(0, min(int(st.get("qi") or 0), max(0, len(q) - 1))), "shuffle": bool(st.get("shuffle")),
            "repeat": st.get("repeat") if st.get("repeat") in ("off", "all", "one") else "off", "ts": now, "dev": dev,
            # silencio inicial que se salta el motor del que suena: la letra del mando a distancia lo suma
            "lead": max(0.0, min(3.0, float(st.get("lead") or 0)))}


def _cx_snap(h, dev, now, take_cmds=False):
    on = _cx_online(h, now)
    st = h["state"]
    snap_st = dict(st, age=round(now - st["ts"], 3)) if st else None
    cmds = h["cmds"].pop(dev, []) if take_cmds else []
    for c in cmds:
        if c["type"] == "take" and c.get("fade"):   # el anterior sigue sonando: la posicion de ahora mismo
            c["state"] = _cx_extrap(c["state"], now)
    return {"ver": h["ver"], "me": dev, "active": h["active"], "state": snap_st,
            "devices": [{"id": d, "name": v["name"], "type": v["type"], "online": d in on}
                        for d, v in sorted(h["devices"].items(), key=lambda kv: -kv[1]["seen"])],
            # solo el sondeo entrega las ordenes: si las devolviera cualquier respuesta (p.ej. la del
            # /connect/transfer del propio activo) se perderian y el "handoff" nunca llegaria
            "cmds": cmds, "lib": h.get("lib")}


_prefs_lock = threading.Lock()


def _cx_prefs(acct, d):
    """Organizacion de la biblioteca por cuenta, guardada en el hub: el PC y el movil ven las mismas carpetas,
    fijados y orden. Sin "data" (GET) devuelve lo guardado; con "data" (POST) gana el cambio mas reciente (ts)."""
    f = os.path.join(AUTH_DIR, "prefs", acct + ".json")
    with _prefs_lock:
        try:
            with open(f, encoding="utf8") as fh:
                cur = json.load(fh)
        except (OSError, ValueError):
            cur = {"ts": 0, "data": None}
        data, ts = d.get("data"), d.get("ts")
        if data is None:
            return cur
        if not isinstance(data, dict) or not isinstance(ts, (int, float)) or isinstance(ts, bool):
            return {"error": "?"}
        if not all(isinstance(k, str) and len(k) < 40 and isinstance(v, str) for k, v in data.items()) \
                or len(json.dumps(data)) > 256 * 1024:
            return {"error": "?"}
        if ts >= (cur.get("ts") or 0):
            cur = {"ts": ts, "data": data}
            os.makedirs(os.path.dirname(f), exist_ok=True)
            tmp = f + ".tmp"
            with open(tmp, "w", encoding="utf8") as fh:
                json.dump(cur, fh)
            os.replace(tmp, f)
        return cur


def connect_api(path, qs, d):
    if path == "/connect/time":   # para medir la latencia (ida y vuelta) y compensar la posicion remota
        return {"t": time.time()}
    if path == "/connect/lyrics":   # letra compartida: escritorio y movil usan la misma (misma cache del servidor)
        g0 = lambda k: (qs.get(k) or [""])[0]
        try:
            ldur = float(g0("dur") or 0)
        except ValueError:
            ldur = 0
        vid = g0("id")
        try:
            return lyrics(g0("title"), g0("artist"), ldur, vid if re.fullmatch(r"[\w-]{6,20}", vid) else "")
        except Exception as e:
            return {"error": str(e)[:200]}
    if path == "/connect/lyrics/align":   # alineacion de esa misma letra (la calcula el servidor)
        g0 = lambda k: (qs.get(k) or [""])[0]
        try:
            return lyrics_align(g0("id"), g0("title"), g0("artist"), g0("src"), float(g0("dur") or 0))
        except Exception as e:
            return {"offset": 0, "error": str(e)[:200]}
    acct = _cx_key()
    if not acct:
        return {"error": "no_account"}
    if path == "/connect/prefs":   # organizacion de la biblioteca de la cuenta (carpetas, fijados, orden)
        return _cx_prefs(acct, d)
    g = lambda k: (qs.get(k) or [""])[0]
    dev = str(d.get("dev") or g("dev"))
    if not re.fullmatch(r"[\w-]{6,40}", dev):
        return {"error": "dev"}
    now = time.time()
    with _cx_cond:
        h = _CX.setdefault(acct, {"devices": {}, "active": None, "state": None, "ver": 1, "cmds": {}})
        name = str(d.get("name") or g("name") or "Dispositivo")[:40]
        typ = str(d.get("type") or g("type") or "web")[:12]
        old = h["devices"].get(dev)
        # xf: el cliente sabe precargar y fundir en las transferencias (las versiones viejas no)
        h["devices"][dev] = {"name": name, "type": typ, "seen": now, "xf": bool(d.get("xf") or g("xf"))}
        if not old or old["name"] != name:
            _cx_bump(h)
        if len(h["devices"]) > 20:   # tope: fuera los desconectados mas antiguos
            for k, _ in sorted(h["devices"].items(), key=lambda kv: kv[1]["seen"])[:len(h["devices"]) - 20]:
                if k != h["active"]:
                    h["devices"].pop(k, None)
        _cx_expire(h, now)
        if path == "/connect/poll":
            try:
                ver = int(g("ver") or -1)
            except ValueError:
                ver = -1
            end = now + 20
            while h["ver"] == ver and not h["cmds"].get(dev):
                left = end - time.time()
                if left <= 0:
                    break
                _cx_cond.wait(min(left, 5))
                h["devices"][dev]["seen"] = time.time()
                _cx_expire(h, time.time())
            return _cx_snap(h, dev, time.time(), take_cmds=True)
        if path == "/connect/state":   # el que suena publica su estado; claim = empezo a sonar aqui
            if h["active"] != dev:
                if not d.get("claim"):
                    return _cx_snap(h, dev, now)
                if h["active"]:
                    _cx_cmd(h, h["active"], {"type": "release"})   # el anterior se calla
                h["active"] = dev
                h.pop("xfer", None)
            if d.get("claim") and h.get("leaving") and h["leaving"] != dev:
                _cx_cmd(h, h.pop("leaving"), {"type": "fadeout"})   # el nuevo ya suena: el anterior se funde
            h["state"] = _cx_clean(d.get("state"), dev, now)
            _cx_bump(h)
        elif path == "/connect/cmd":   # mando a distancia -> al activo
            c = d.get("cmd") if isinstance(d.get("cmd"), dict) else {}
            if c.get("type") in _CX_CMDS and h["active"] and h["active"] != dev:
                if c["type"] in ("load", "queue"):
                    c = {"type": c["type"], "index": int(c.get("index") or 0), "qi": int(c.get("qi") or 0),
                         "queue": [y for y in (_cx_song(x) for x in (c.get("queue") or [])[:400]) if y]}
                _cx_cmd(h, h["active"], c)
                st = h["state"]
                if st and c["type"] in ("play", "pause", "seek"):   # optimista: todos lo ven ya
                    st = _cx_extrap(st, now)
                    if c["type"] == "seek":
                        st["pos"] = max(0.0, float(c.get("pos") or 0))
                    else:
                        st["playing"] = c["type"] == "play"
                    h["state"] = st
                _cx_bump(h)
        elif path == "/connect/transfer":   # cambiar el dispositivo que suena
            to = str(d.get("to") or "")
            if to not in h["devices"]:
                return {"error": "Dispositivo no encontrado"}
            cur = h["active"]
            if cur != to:
                h.pop("xfer", None)
                on = _cx_online(h, now)
                if cur and cur in on and to in on and h["devices"][to].get("xf"):
                    # primero el destino carga la cancion (la musica sigue sonando aqui); con su "listo"
                    # (/connect/ready) el activo entrega el estado y los dos se funden
                    h["xfer"] = {"to": to, "from": cur, "at": now}
                    _cx_cmd(h, to, {"type": "prep", "state": _cx_extrap(h["state"], now)})
                elif cur and cur in on:
                    _cx_cmd(h, cur, {"type": "handoff", "to": to})   # entrega su estado EXACTO (handoff)
                else:
                    h["active"] = to
                    _cx_cmd(h, to, {"type": "take", "state": _cx_extrap(h["state"], now)})
                _cx_bump(h)
        elif path == "/connect/handoff":   # el activo se pausa y entrega su estado al destino
            to = str(d.get("to") or "")
            if h["active"] == dev and to in h["devices"]:
                fade = bool(d.get("fade"))   # sigue sonando hasta que el destino arranque ("fadeout")
                h["state"] = _cx_clean(d.get("state"), to, now)
                h["active"] = to
                h["leaving"] = dev if fade else None
                _cx_cmd(h, to, {"type": "take", "state": dict(h["state"]), "fade": fade})
                _cx_bump(h)
        elif path == "/connect/ready":   # el destino ya cargo la cancion: ahora si se entrega
            x = h.get("xfer")
            if x and x["to"] == dev:
                _cx_xfer_go(h, now, bool(d.get("ok")))
        elif path == "/connect/lib":   # este dispositivo cambio la biblioteca (like, playlist...): el resto re-sincroniza
            pl = str(d.get("pl") or "")
            h["lib"] = {"n": (h.get("lib") or {}).get("n", 0) + 1, "by": dev,
                        "pl": pl if re.fullmatch(r"[\w-]{2,80}", pl) else ""}
            _cx_bump(h)
        return _cx_snap(h, dev, now)


# --- escritorio: relay al hub remoto con la sesion de Cloudflare Access ---
_CX_ACCESS_FILE = os.path.join(DATA, "auth", "connect.json")


def _cx_access():
    try:
        with open(_CX_ACCESS_FILE, encoding="utf8") as f:
            return json.load(f).get("cf", "")
    except Exception:
        return ""


def _cx_access_exp():
    """Caducidad (epoch) del pase de Cloudflare Access del escritorio; 0 = no hay. Dura ~30 dias: la app avisa antes."""
    try:
        p = _cx_access().split(".")[1]
        return int(json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4))).get("exp") or 0)
    except Exception:
        return 0


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None   # Access sin sesion redirige al login: se trata como "hace falta iniciar sesion"


_cx_opener = urllib.request.build_opener(_NoRedirect)


def _is_dev(email):
    """cuentas de desarrollo (Cloudflare Access firma el correo): lista privada fuera del repositorio"""
    email = (email or "").strip().lower()
    if not email:
        return False
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "dev_emails.txt"), encoding="utf8") as f:
            return email in {x.strip().lower() for x in f if x.strip() and not x.startswith("#")}
    except OSError:
        return False


def cx_relay(method, path_qs, body, acct, tok=None):
    tok = tok or _cx_access()
    if not tok:
        return 200, {"error": "need_access"}
    req = urllib.request.Request(CONNECT_REMOTE + path_qs, data=body if method == "POST" else None, method=method,
                                 headers={"Cookie": "CF_Authorization=" + tok, "X-Blyatt-Acct": acct,
                                          "Content-Type": "application/json", "User-Agent": "BlyattDesktop/1.0"})
    try:
        with _cx_opener.open(req, timeout=35) as r:
            return 200, json.loads(r.read().decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as e:
        if e.code in (301, 302, 303, 307, 401, 403):
            return 200, {"error": "need_access"}
        return 200, {"error": "hub %s" % e.code}
    except Exception as e:
        return 200, {"error": "hub: %s" % str(e)[:80]}


def connect_set_access(cf):
    """main.py entrega la cookie CF_Authorization tras el login de Access; se valida contra el hub."""
    acct = _cx_key() or "0" * 40
    code, d = cx_relay("GET", "/connect/ping", None, acct, tok=cf)
    if d.get("error") == "need_access" or "pong" not in d:
        return False
    os.makedirs(os.path.dirname(_CX_ACCESS_FILE), exist_ok=True)
    with open(_CX_ACCESS_FILE, "w", encoding="utf8") as f:
        json.dump({"cf": cf}, f)
    return True

# ---------- vincular dispositivo (iPhone / navegador: Safari no puede capturar la cookie de Google) ----------
# Un dispositivo con sesion propia genera un codigo de 6 cifras (10 min, un solo uso); el otro lo
# introduce y recibe una COPIA de esa sesion en su propio archivo (cerrar sesion en uno no afecta al otro).
_LINKS, _link_lock, _link_fails = {}, threading.Lock(), []


def _link_add(src):
    import secrets
    now = time.time()
    with _link_lock:
        for c in [c for c, v in _LINKS.items() if v[0] < now or v[1] == src]:   # caducados + el anterior de este
            _link_drop(_LINKS.pop(c))
        code = "%06d" % secrets.randbelow(10 ** 6)
        while code in _LINKS:
            code = "%06d" % secrets.randbelow(10 ** 6)
        _LINKS[code] = (now + 600, src)
    return {"code": code, "expires": 600}


def _link_drop(v):
    if os.path.basename(v[1]).startswith("link_"):   # copia que subio una PC: solo existe para este codigo
        try:
            os.remove(v[1])
        except OSError:
            pass


def link_new():
    if not SERVER_MODE:   # escritorio: el iPhone entra en blyatt.stream, asi que el codigo se crea alli
        try:
            with open(BROWSER_FILE, encoding="utf8") as f:
                h = json.load(f)
        except Exception:
            h = {}
        if "SAPISID" not in h.get("cookie", ""):
            return {"error": "Inicia sesión con Google en esta PC primero"}
        code, d = cx_relay("POST", "/auth/link/push",
                           json.dumps({"cookie": h["cookie"], "ua": h.get("user-agent")}).encode(), _cx_key() or "0" * 40)
        return d
    src = _bid_file()
    if not os.path.isfile(src) or src == BROWSER_FILE:
        return {"error": "Este dispositivo no tiene una sesión propia que compartir"}
    return _link_add(src)


def link_push(d):
    """La sesion de una PC (relay de link_new) queda en un archivo propio hasta que un iPhone use el codigo."""
    ck, ua = str(d.get("cookie") or ""), str(d.get("ua") or "") or None
    if not SERVER_MODE or "SAPISID=" not in ck:
        return {"error": "No disponible"}
    with _link_lock:
        if len(_LINKS) >= 30:
            return {"error": "Demasiados códigos pendientes. Espera unos minutos."}
    import glob
    for f in glob.glob(os.path.join(AUTH_DIR, "link_*.json")):   # huerfanos de un reinicio del server
        try:
            if time.time() - os.path.getmtime(f) > 900:
                os.remove(f)
        except OSError:
            pass
    logged, visitor = _probe_session(ck, ua or "Mozilla/5.0")
    if not logged:
        return {"error": "YouTube no reconoce la sesión de esta PC: vuelve a iniciar sesión con Google"}
    src = os.path.join(AUTH_DIR, "link_%s.json" % os.urandom(8).hex())
    _write_session(src, ck, ua or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/126.0.0.0 Safari/537.36", visitor)
    return _link_add(src)


def link_use(code):
    code, now = re.sub(r"\D", "", str(code or "")), time.time()
    b = getattr(_REQ, "bid", "")
    if not SERVER_MODE or not re.fullmatch(r"[0-9a-f]{16}", b or ""):
        return {"error": "No disponible"}
    with _link_lock:
        _link_fails[:] = [t for t in _link_fails if now - t < 600]
        if len(_link_fails) >= 20:   # 1e6 codigos, 20 fallos/10min en TOTAL: fuerza bruta inviable
            return {"error": "Demasiados intentos. Espera unos minutos."}
        v = _LINKS.pop(code, None) if len(code) == 6 else None
        if not v or v[0] < now or not os.path.isfile(v[1]):
            _link_fails.append(now)
            if v:
                _link_drop(v)
            return {"error": "Código inválido o caducado"}
    tgt = _bid_path(b)
    if os.path.abspath(tgt) != os.path.abspath(v[1]):
        import shutil
        shutil.copyfile(v[1], tgt)
        _ytm_by.pop(tgt, None)
        _purge_session(tgt)
    _link_drop(v)
    return {"ok": True}


def save_browser_cookie(cookie_header, user_agent=None, target=None):
    # cookies frescas extraidas del perfil WebView2 -> browser.json; devuelve True si la sesion vale.
    # CRITICO: guardar x-goog-visitor-id REAL de la sesion; si falta, ytmusicapi inyecta uno anonimo
    # (get_visitor_id sin auth) y YouTube trata todo como deslogueado (logged_in=0).
    ua = user_agent or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    logged = visitor = None
    for _ in range(3):   # YT responde logged_in=0 esporadicamente para cookies validas: reintentar
        logged, visitor = _probe_session(cookie_header, ua)
        if logged:
            break
        time.sleep(1.5)
    if not logged:
        return False
    tgt = target or BROWSER_FILE
    _write_session(tgt, cookie_header, ua, visitor)
    _ytm_by.pop(tgt, None)
    _purge_session(tgt)   # puede ser OTRA cuenta en el mismo archivo: nada de la anterior debe sobrevivir
    return _session_alive()


def _write_session(tgt, cookie_header, ua, visitor):
    os.makedirs(AUTH_DIR, exist_ok=True)
    hdrs = {
        # "authorization" DEBE existir: ytmusicapi.is_browser exige {authorization, cookie} o trata
        # el archivo como oauth. El valor real (SAPISIDHASH) lo recalcula en cada request; este placeholder solo marca el tipo.
        "authorization": "SAPISIDHASH",
        "cookie": cookie_header,
        "user-agent": ua,
        "origin": "https://music.youtube.com",
        "x-origin": "https://music.youtube.com",
        "x-goog-authuser": "0",
        "accept": "*/*",
        "accept-language": "es-419,es;q=0.9",
        "content-type": "application/json",
    }
    if visitor:
        hdrs["x-goog-visitor-id"] = visitor
    with open(tgt, "w", encoding="utf8") as f:
        json.dump(hdrs, f, indent=1)


def ytm():
    f = _bid_file()
    y = _ytm_by.get(f)
    if y:
        return y
    if not (YTMusic and os.path.exists(f)):
        return None
    try:
        _ytm_by[f] = YTMusic(f, language="es")
    except Exception:
        return None
    return _ytm_by.get(f)


_ALIVE_LAST = {}   # archivo de sesion -> ultimo estado CONOCIDO (True/False)


def _session_alive():
    # las cookies pueden morir cuando Google las rota: el flag logged_in del responseContext no miente.
    # True/False = respuesta real de YouTube; None = no se pudo saber (sin red, timeout, PC recien despierta).
    # Antes un fallo de red contaba como "sesion muerta": la app se deslogueaba sola tras horas abierta
    y = ytm()
    if not y:
        return False
    try:
        r = y._send_request("browse", {"browseId": "FEmusic_liked_playlists"})
        for s in r.get("responseContext", {}).get("serviceTrackingParams", []):
            for p in s.get("params", []):
                if p.get("key") == "logged_in":
                    return p.get("value") == "1"
        return False
    except Exception:
        return None


def _alive_now(f):
    """Estado de la sesion de este archivo: lo desconocido (None) se resuelve con el ultimo estado conocido."""
    v = cached(_sk("sess_alive"), 300, _session_alive)
    if v is None:
        _CACHE.pop(_sk("sess_alive"), None)   # no se fija lo desconocido 5 min: la proxima consulta reintenta
        return _ALIVE_LAST.get(f, True)
    _ALIVE_LAST[f] = v
    return v


def session_keepalive():
    """Escritorio (hilo de main.py): mantiene viva la sesion de Google aunque la app pase dias abierta.
    El perfil de WebView2 rota las cookies solo, como un navegador; las de browser.json no. Cada 20 min se
    comprueba la sesion y, si YouTube dice que murio, se recogen cookies frescas del perfil en una ventana
    oculta. Ademas se refrescan cada 6 h aunque sigan vivas, para no llegar a perderla."""
    last_fix = time.time() - 3600
    first = True
    while True:
        time.sleep(90 if first else 20 * 60)   # la primera, al poco de abrir: una sesion caducada se arregla ya
        first = False
        try:
            if not (WEBLOGIN and os.path.exists(BROWSER_FILE)):
                continue
            _CACHE.pop(_sk("sess_alive", BROWSER_FILE), None)
            v = _session_alive()
            if v is not None:
                _ALIVE_LAST[BROWSER_FILE] = v
            if (v is False and time.time() - last_fix > 10 * 60) or time.time() - last_fix > 6 * 3600:
                last_fix = time.time()
                WEBLOGIN(True)
        except Exception:
            pass


def _account_info():
    y = ytm()
    try:
        i = y.get_account_info()
        return {"name": i.get("accountName", ""), "photo": i.get("accountPhotoUrl", "")}
    except Exception:   # el parser de account_menu se rompe a veces con cuentas sin canal
        return {"name": "", "photo": ""}


def auth_status():
    f = _bid_file()
    has_file = os.path.exists(f)
    alive = bool(has_file and _alive_now(f))
    st = {"logged_in": alive, "stale": has_file and not alive, "available": YTMusic is not None,
          # propia del dispositivo (o escritorio, donde el global ES del usuario); false = compartida de la casa
          "own": (not SERVER_MODE) or f != BROWSER_FILE}
    if alive:
        st.update(_acct_cached())
    return st


def _headers_from_any(raw):
    # acepta: headers crudos (Firefox), "Copy as cURL" cmd/bash (Chromium) y "Copy as fetch"
    t = raw.strip()
    if t.lower().startswith("curl") or re.search(r"-H\s+['\"]", t):
        s = re.sub(r"\^\s*\n", "\n", t).replace("^", "")   # des-escapa la variante cmd (^ de continuacion/escape)
        hdrs = [m[1] for m in re.findall(r"-H\s+(['\"])(.*?)\1", s, re.S)]
        mb = re.search(r"(?:-b|--cookie)\s+(['\"])(.*?)\1", s, re.S)
        if mb and not any(h.lower().startswith("cookie:") for h in hdrs):
            hdrs.append("cookie: " + mb.group(2))
        if hdrs:
            return "\n".join(hdrs)
    if "fetch(" in t and '"headers"' in t:
        m = re.search(r'"headers"\s*:\s*(\{.*?\})', t, re.S)
        if m:
            try:
                h = json.loads(m.group(1))
                return "\n".join("%s: %s" % (k, v) for k, v in h.items())
            except Exception:
                pass
    return t


def auth_set_headers(raw):
    if not YTMusic:
        return {"error": "ytmusicapi no instalado"}
    os.makedirs(AUTH_DIR, exist_ok=True)
    b = getattr(_REQ, "bid", "")
    # en modo servidor cada dispositivo escribe SU archivo; en escritorio se mantiene el global
    tgt = _bid_path(b) if (SERVER_MODE and b) else BROWSER_FILE
    try:
        ytmusicapi.setup(filepath=tgt, headers_raw=_headers_from_any(raw))
        _ytm_by.pop(tgt, None)
        _CACHE.pop(_sk("sess_alive", tgt), None)
        if not _session_alive():   # valida contra el flag logged_in real, no solo formato
            raise ValueError("YouTube no reconoce la sesión (headers viejos o de una petición sin login)")
        _CACHE.pop(_sk("ytlib", tgt), None)
        return {"ok": True}
    except Exception as e:
        _ytm_by.pop(tgt, None)
        try:
            os.remove(tgt)
        except OSError:
            pass
        return {"error": "Headers inválidos o sesión caducada: " + str(e)[:120]}


def auth_logout():
    f = _bid_file()
    if SERVER_MODE and f == BROWSER_FILE:
        # dispositivo sin sesion propia: no puede borrar la sesion de la casa (compartida)
        return {"ok": True, "shared": True}
    _ytm_by.pop(f, None)
    _purge_session(f)
    if not SERVER_MODE and WEBLOGOUT:
        WEBLOGOUT()
    for x in (f, f + ".cx"):   # la sesion y su cuenta recordada (Dispositivos)
        try:
            os.remove(x)
        except OSError:
            pass
    return {"ok": True}


def lib_save(bid, kind, save):
    # guardar/quitar album, playlist o artista en la biblioteca de YT Music del usuario
    y = ytm()
    if not y:
        return {"error": "Sin sesión de Google"}
    if kind == "artists":
        (y.subscribe_artists if save else y.unsubscribe_artists)([bid])
    elif kind == "albums":
        pid = (y.get_album(bid) or {}).get("audioPlaylistId")   # rate_playlist necesita la lista OLAK5uy_, no el MPRE
        if not pid:
            return {"error": "Álbum sin audioPlaylistId"}
        y.rate_playlist(pid, "LIKE" if save else "INDIFFERENT")
    else:
        y.rate_playlist(bid[2:] if bid.startswith("VL") else bid, "LIKE" if save else "INDIFFERENT")
    _CACHE.pop(_sk("ytlib"), None)
    return {"ok": True}


def pl_create(title, desc, privacy):
    # crea playlist REAL en la cuenta de YT Music (privacy: PRIVATE|UNLISTED|PUBLIC)
    y = ytm()
    if not y:
        return {"error": "Sin sesión de Google"}
    pid = y.create_playlist(title, desc or "", privacy_status=privacy or "PRIVATE")
    if not isinstance(pid, str):
        return {"error": "YT Music rechazó la creación"}
    _CACHE.pop(_sk("ytlib"), None)
    return {"id": pid}


def pl_edit(pid, title, desc, privacy):
    y = ytm()
    if not y:
        return {"error": "Sin sesión de Google"}
    y.edit_playlist(pid, title=title or None, description=desc if desc is not None else None,
                    privacyStatus=privacy or None)
    _CACHE.pop(_sk("ytlib"), None)
    _CACHE.pop(_sk("col:VL" + pid), None)
    return {"ok": True}


def pl_delete(pid):
    y = ytm()
    if not y:
        return {"error": "Sin sesión de Google"}
    y.delete_playlist(pid)
    _CACHE.pop(_sk("ytlib"), None)
    return {"ok": True}


def pl_add(pid, vid):
    y = ytm()
    if not y:
        return {"error": "Sin sesión de Google"}
    r = y.add_playlist_items(pid, [vid], duplicates=False)
    st = (r or {}).get("status", "")
    if "SUCCEEDED" not in str(st):
        return {"error": "Ya está en la playlist" if "FAILED" in str(st) else "No se pudo añadir"}
    _CACHE.pop(_sk("ytlib"), None)
    _CACHE.pop(_sk("col:VL" + pid), None)
    out = {"ok": True}
    try:
        # consistencia eventual de YT (~1-3s): espera a que la pista aparezca antes de leer la cover fresca
        for _ in range(4):
            d = y.get_playlist(pid, limit=50) or {}
            if any(t.get("videoId") == vid for t in d.get("tracks") or []):
                break
            time.sleep(1)
        th = d.get("thumbnails") or []
        if th:
            out["cover"] = th[-1]["url"]
        _CACHE.pop(_sk("col:VL" + pid), None)   # re-purga: el fetch de arriba pudo repoblar via /collection concurrente
    except Exception:
        pass
    return out


def _find_key(node, key):
    # busqueda recursiva en respuestas innertube (shape no documentado)
    if isinstance(node, dict):
        if key in node:
            return node[key]
        for v in node.values():
            r = _find_key(v, key)
            if r is not None:
                return r
    elif isinstance(node, list):
        for v in node:
            r = _find_key(v, key)
            if r is not None:
                return r
    return None


def pl_collab(pid, on):
    # activa/desactiva colaboracion; al activar YT devuelve joinCollaborationToken -> enlace de invitacion
    y = ytm()
    if not y:
        return {"error": "Sin sesión de Google"}
    r = y.edit_playlist(pid, collaboration=on)
    _CACHE.pop(_sk("ytlib"), None)
    _CACHE.pop(_sk("col:VL" + pid), None)
    if not on:
        return {"ok": True}
    tok = _find_key(r, "joinCollaborationToken") if isinstance(r, (dict, list)) else None
    if not tok:
        return {"error": "YT no devolvió token de invitación (¿playlist privada? Colaboración requiere No listada o Pública)"}
    return {"ok": True, "link": "https://music.youtube.com/playlist?list=%s&jct=%s" % (pid, tok)}


def pl_join(link):
    # unirse a playlist colaborativa con enlace de invitacion (list=<pid>&jct=<token>)
    y = ytm()
    if not y:
        return {"error": "Sin sesión de Google"}
    qs = parse_qs(urlparse(link).query)
    pid, tok = qs.get("list", [""])[0], qs.get("jct", [""])[0]
    if not pid or not tok:
        return {"error": "Enlace inválido: falta list= o jct="}
    y.join_collaborative_playlist(pid, tok)
    _CACHE.pop(_sk("ytlib"), None)
    d = {}
    try:
        d = y.get_playlist(pid, limit=1) or {}
    except Exception:
        pass
    th = d.get("thumbnails") or []
    return {"ok": True, "id": pid, "title": d.get("title", "Playlist colaborativa"),
            "cover": th[-1]["url"] if th else "",
            "creator": (d.get("author") or {}).get("name", "")}


def pl_remove(pid, vid):
    # remove necesita setVideoId: lo buscamos en la playlist
    y = ytm()
    if not y:
        return {"error": "Sin sesión de Google"}
    d = y.get_playlist(pid, limit=None)
    hit = next((t for t in d.get("tracks") or [] if t.get("videoId") == vid and t.get("setVideoId")), None)
    if not hit:
        return {"error": "Pista no encontrada en la playlist"}
    y.remove_playlist_items(pid, [{"videoId": vid, "setVideoId": hit["setVideoId"]}])
    _CACHE.pop(_sk("ytlib"), None)
    _CACHE.pop(_sk("col:VL" + pid), None)
    return {"ok": True}


# ---------- importacion desde Spotify ----------
# Sin API key. main.py abre el web player, el usuario inicia sesion y extraemos la cookie sp_dc
# (via get_cookies, API oficial de pywebview). Con sp_dc generamos el access token nosotros:
# Spotify exige un TOTP (time-based) en /api/token -> lo calculamos en Python (algoritmo del web
# player). sp_dc dura ~1 anio -> se persiste y regeneramos el token bajo demanda: LOGIN PERSISTENTE,
# sin re-loguear entre reinicios. El token de acceso vive ~1h y se refresca solo desde sp_dc.
SPOT_API = "https://api.spotify.com/v1/"
SPOT_FILE = os.path.join(AUTH_DIR, "spotify.json")
# El secreto TOTP del web player ROTA cada pocos dias -> se carga de una fuente remota mantenida
# (auto-actualiza) con fallback local. Formato {version: cifrado[]}. Se elige la version mas alta.
SPOT_SECRETS_URL = "https://raw.githubusercontent.com/xyloflake/spot-secrets-go/refs/heads/main/secrets/secretDict.json"
SPOT_SECRET_FALLBACK = {"61": [44, 55, 47, 42, 70, 40, 34, 114, 76, 74, 50, 111, 120, 97, 75, 76, 94, 102, 43, 69, 49, 120, 118, 80, 64, 78]}
SPOTLOGIN = None
_spot_tok = ""
_spot_exp = 0.0   # epoch de caducidad del access token (~1h)
_spot_dc = ""     # cookie sp_dc (LEGACY: Spotify devuelve 429 permanente a tokens web-player en /v1)
_spot_cid = ""    # client_id de la app Spotify del usuario (OAuth PKCE, metodo exportify)
_spot_rt = ""     # refresh_token OAuth: renueva el access token sin re-login
_spot_pkce = {}   # verifier/state del flujo authorize en curso
_imp_prog = {"active": False, "label": "", "done": 0, "total": 0}
_imp_cancel = False   # /spot/cancel lo activa; los bucles de import lo consultan y abortan

# OAuth PKCE (metodo exportify): el DEV registra UNA app en developer.spotify.com (gratis) y pone
# su Client ID aqui -> los usuarios solo inician sesion, exactamente como exportify (que tambien
# lleva el client_id de su dev en el codigo). Redirect URI de la app: http://127.0.0.1:8000/spot/callback
SPOT_CLIENT_ID = ""
SPOT_REDIRECT = "http://127.0.0.1:8000/spot/callback"
SPOT_SCOPES = "user-library-read user-follow-read playlist-read-private playlist-read-collaborative"


def _spot_load():
    global _spot_tok, _spot_exp, _spot_cid, _spot_rt
    _spot_cid = SPOT_CLIENT_ID
    try:
        with open(SPOT_FILE, encoding="utf-8") as f:
            d = json.load(f)
        _spot_cid = d.get("client_id") or SPOT_CLIENT_ID
        _spot_rt = d.get("refresh_token", "") or ""
        # tokens legacy (sp_dc/web-player) se IGNORAN: Spotify les da 429 permanente en /v1
        if _spot_rt and d.get("token") and float(d.get("exp", 0)) > time.time() + 60:
            _spot_tok, _spot_exp = d["token"], float(d["exp"])
    except Exception:
        pass


def _spot_save():
    try:
        os.makedirs(AUTH_DIR, exist_ok=True)
        with open(SPOT_FILE, "w", encoding="utf-8") as f:
            json.dump({"token": _spot_tok, "exp": _spot_exp,
                       "client_id": _spot_cid, "refresh_token": _spot_rt}, f)
    except Exception:
        pass


def _b64url(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _spot_token_post(data):
    req = urllib.request.Request("https://accounts.spotify.com/api/token",
                                 data=urlencode(data).encode(),
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


def spot_set_client(cid):
    global _spot_cid
    cid = (cid or "").strip()
    if not re.fullmatch(r"[0-9a-f]{32}", cid):
        return {"error": "Client ID inválido (32 caracteres hexadecimales)"}
    _spot_cid = cid
    _spot_save()
    return {"ok": True}


def spot_login():
    # abre el navegador del sistema en accounts.spotify.com (misma UX que exportify: si ya hay
    # sesion en el navegador, autoriza con un click). El callback vuelve a este server local.
    if not _spot_cid:
        return {"error": "need_client"}
    verifier = _b64url(os.urandom(48))
    _spot_pkce.update(verifier=verifier, state=_b64url(os.urandom(12)))
    url = "https://accounts.spotify.com/authorize?" + urlencode({
        "client_id": _spot_cid, "response_type": "code", "redirect_uri": SPOT_REDIRECT,
        "scope": SPOT_SCOPES, "state": _spot_pkce["state"],
        "code_challenge_method": "S256",
        "code_challenge": _b64url(hashlib.sha256(verifier.encode()).digest())})
    webbrowser.open(url)
    return {"ok": True}


def spot_callback(code, state):
    global _spot_tok, _spot_exp, _spot_rt
    if not code or state != _spot_pkce.get("state"):
        return False, "Estado OAuth inválido: reintenta desde Wave"
    try:
        d = _spot_token_post({"grant_type": "authorization_code", "code": code,
                              "redirect_uri": SPOT_REDIRECT, "client_id": _spot_cid,
                              "code_verifier": _spot_pkce.get("verifier", "")})
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")[:200]
        except Exception:
            pass
        _spot_dbg("callback HTTP %s: %s" % (e.code, body))
        return False, "Spotify rechazó el código (HTTP %s). Verifica que la Redirect URI de tu app sea exactamente %s" % (e.code, SPOT_REDIRECT)
    except Exception as e:
        return False, str(e)[:150]
    if not d.get("access_token"):
        return False, "Sin access_token en la respuesta"
    _spot_tok = d["access_token"]
    _spot_exp = time.time() + int(d.get("expires_in", 3600)) - 60
    _spot_rt = d.get("refresh_token", "") or _spot_rt
    _spot_save()
    _spot_dbg("OAUTH OK -> sesion Spotify lista (PKCE)")
    return True, ""


def _spot_refresh():
    global _spot_tok, _spot_exp, _spot_rt
    if not (_spot_rt and _spot_cid):
        return False
    try:
        d = _spot_token_post({"grant_type": "refresh_token", "refresh_token": _spot_rt,
                              "client_id": _spot_cid})
        if d.get("access_token"):
            _spot_tok = d["access_token"]
            _spot_exp = time.time() + int(d.get("expires_in", 3600)) - 60
            _spot_rt = d.get("refresh_token", "") or _spot_rt
            _spot_save()
            return True
    except Exception as e:
        _spot_dbg("refresh err: " + str(e)[:100])
    return False


def _spot_secrets():
    # {version: cifrado[]} desde la fuente remota (cache 1h) con fallback local si falla la descarga
    def fetch():
        req = urllib.request.Request(SPOT_SECRETS_URL, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            d = json.loads(r.read())
        return d if isinstance(d, dict) and d else SPOT_SECRET_FALLBACK
    try:
        return cached("spot_secrets", 3600, fetch) or SPOT_SECRET_FALLBACK
    except Exception:
        return SPOT_SECRET_FALLBACK


def _spot_totp(ts, cipher):
    # TOTP del web player de Spotify: XOR del cifrado -> clave HMAC-SHA1, 6 digitos, ventana 30s
    key = "".join(str(e ^ ((i % 33) + 9)) for i, e in enumerate(cipher)).encode()
    h = hmac.new(key, struct.pack(">Q", int(ts) // 30), hashlib.sha1).digest()
    o = h[-1] & 15
    return "%06d" % ((int.from_bytes(h[o:o + 4], "big") & 0x7fffffff) % 1000000)


def _spot_cookie_get(url, sp_dc):
    req = urllib.request.Request(url, headers={
        "Cookie": "sp_dc=" + sp_dc, "User-Agent": "Mozilla/5.0",
        "Accept": "application/json", "App-Platform": "WebPlayer",
        "Referer": "https://open.spotify.com/",
    })
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())


def _spot_token_from_dc(sp_dc):
    # genera un access token a partir de sp_dc + TOTP (mismo flujo que el web player)
    secrets = _spot_secrets()
    ver = max(secrets.keys(), key=lambda x: int(x))   # version mas alta = la vigente
    cipher = secrets[ver]
    try:
        st = _spot_cookie_get("https://open.spotify.com/server-time", sp_dc)
        ts = int((st or {}).get("serverTime") or time.time())
    except Exception:
        ts = int(time.time())
    otp = _spot_totp(ts, cipher)
    url = ("https://open.spotify.com/api/token?reason=transport&productType=web-player"
           "&totp=%s&totpServer=%s&totpVer=%s" % (otp, otp, ver))
    d = _spot_cookie_get(url, sp_dc)
    return (d or {}).get("accessToken", ""), (d or {}).get("accessTokenExpirationTimestampMs", 0)


def _spot_dbg(msg):
    # diagnostico del flujo sp_dc -> token (auth/spot_debug.log). Se puede borrar cuando funcione.
    try:
        os.makedirs(AUTH_DIR, exist_ok=True)
        with open(os.path.join(AUTH_DIR, "spot_debug.log"), "a", encoding="utf-8") as f:
            f.write(time.strftime("%H:%M:%S ") + str(msg) + "\n")
    except Exception:
        pass


def spot_set_dc(sp_dc):
    # main.py entrega la cookie sp_dc extraida de la ventana de login; genera y valida el token
    global _spot_tok, _spot_exp, _spot_dc
    if not sp_dc:
        _spot_dbg("sp_dc vacio (login aun no completo)")
        return False
    try:
        tok, exp_ms = _spot_token_from_dc(sp_dc)
        if not tok:
            _spot_dbg("api/token no devolvio accessToken")
            return False
        # token de api/token ya es valido; NO validar con /me (el poll cada 2s spammea -> 429)
        _spot_tok = tok
        _spot_exp = (exp_ms / 1000.0) if exp_ms else (time.time() + 3300)
        _spot_dc = sp_dc
        _spot_save()
        _spot_dbg("TOKEN OK -> sesion Spotify lista")
        return True
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")[:120]
        except Exception:
            pass
        _spot_dbg("HTTP %s en flujo token: %s" % (e.code, body))
    except Exception as e:
        _spot_dbg("err: " + str(e)[:120])
    return False


def _spot_ensure():
    # asegura un access token OAuth vivo (refresh_token -> login persistente sin re-autorizar).
    # Tokens derivados de sp_dc NO cuentan: Spotify les devuelve 429 permanente en /v1.
    if not _spot_rt:
        return False
    if _spot_tok and _spot_exp > time.time() + 30:
        return True
    return _spot_refresh()


def _spot_req(path, tok=None):
    # con reintento en 429 (Retry-After) al estilo exportify: biblioteca completa sin fallar por rate limit
    url = SPOT_API + path if not path.startswith("http") else path
    for _ in range(3):
        req = urllib.request.Request(url, headers={
            "Authorization": "Bearer " + (tok or _spot_tok),
            "User-Agent": "Mozilla/5.0", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code != 429:
                try:
                    e.spot_body = e.read().decode("utf-8", "replace")[:300]   # spot_lib lo usa para explicar el error
                except Exception:
                    e.spot_body = ""
                _spot_dbg("req %s HTTP %s: %s" % (path[:30], e.code, e.spot_body[:100]))
                raise
            ra = int(e.headers.get("Retry-After") or 2)
            time.sleep(min(ra, 60) + 3)   # esperar el RA COMPLETO: insistir antes lo re-arma a 60s
    raise RuntimeError("Spotify rate limit persistente")


def spot_status():
    ok = _spot_ensure()
    _spot_dbg("status logged_in=%s tok=%s" % (ok, bool(_spot_tok)))
    return {"logged_in": bool(ok), "name": ""}   # sin /me (429 lo cuelga)


def _spot_all(path, key=None, cap=100000):
    out, url = [], path
    while url and len(out) < cap and not _imp_cancel:
        d = _spot_req(url)
        if key:
            d = d.get(key) or {}
        out += d.get("items") or []
        url = d.get("next") or None
    return out[:cap]


def _spot_img(x):
    im = (x or {}).get("images") or []
    return im[-1]["url"] if im else ""


def spot_lib():
    if not _spot_ensure():
        return {"error": "Sin sesión de Spotify"}
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
        fpl = ex.submit(_spot_all, "me/playlists?limit=50")
        fal = ex.submit(_spot_all, "me/albums?limit=50")
        far = ex.submit(_spot_all, "me/following?type=artist&limit=50", "artists")
        fli = ex.submit(_spot_req, "me/tracks?limit=1")
    out = {"playlists": [], "albums": [], "artists": [], "liked": 0}
    errs = []
    for f in (fpl, fal, far, fli):
        e = f.exception()
        if e is not None:
            errs.append(e)
    if errs and len(errs) == 4:
        body = ""
        body = getattr(errs[0], "spot_body", "") or str(errs[0])
        if "premium" in body.lower():
            # 2026: Spotify exige Premium al DUENO de la app de desarrollador para usar su API
            return {"error": "premium", "detail": "Spotify exige que la cuenta dueña de la app de desarrollador tenga Premium"}
        return {"error": "Spotify rechazó la petición: " + (body or repr(errs[0]))[:160]}
    try:
        # shape dev-mode 2025: el total viaja en "items.total" (ya no existe "tracks" en me/playlists)
        out["playlists"] = [{"id": p["id"], "title": p.get("name") or "(sin nombre)", "cover": _spot_img(p),
                             "count": ((p.get("tracks") or p.get("items") or {}).get("total", 0)),
                             "public": bool(p.get("public")),
                             "owner": (p.get("owner") or {}).get("display_name", "")}
                            for p in fpl.result() if p and p.get("id")]
    except Exception as e:
        _spot_dbg("lib playlists err: " + repr(e)[:150])
    try:
        out["albums"] = [{"id": a["album"]["id"], "title": a["album"].get("name", ""),
                          "cover": _spot_img(a["album"]),
                          "count": a["album"].get("total_tracks", 0),
                          "artist": ", ".join(x.get("name", "") for x in a["album"].get("artists") or [])}
                         for a in fal.result() if a and a.get("album", {}).get("id")]
    except Exception:
        pass
    try:
        out["artists"] = [{"id": a["id"], "title": a.get("name", ""), "cover": _spot_img(a)}
                          for a in far.result() if a and a.get("id")]
    except Exception:
        pass
    try:
        out["liked"] = (fli.result() or {}).get("total", 0)
    except Exception:
        pass
    return out


def _mnorm(t):
    # comparable: sin acentos, sin "(feat. X)" / "- Remastered 2011" / "(Radio Edit)", solo alfanumerico
    import unicodedata
    t = unicodedata.normalize("NFKD", t or "").encode("ascii", "ignore").decode().lower()
    t = re.sub(r"[\(\[](feat|ft|with|con|prod)\.?\s[^\)\]]*[\)\]]", " ", t)
    t = re.sub(r"\s-\s.*\b(remaster(ed)?|version|edit|mix|mono|stereo|live|en vivo|acoustic)\b.*$", " ", t)
    t = re.sub(r"[\(\[][^\)\]]*\b(remaster(ed)?|version|edit|mono|stereo)\b[^\)\]]*[\)\]]", " ", t)
    return re.sub(r"[^a-z0-9]+", " ", t).strip()


def _spot_match(y, title, artists, dur_ms=None):
    """Mejor match de YT Music para una pista de Spotify/CSV. Usa la busqueda PROPIA de la app: desde
    2026 ytmusicapi (search con sesion) devuelve videoId=None y el album como artista -> 0 matches.
    Puntua titulo (similitud normalizada) + artista principal + duracion si el CSV la trae.
    Devuelve {id,title,artist,cover,duration} o None (el resolutor manual muestra lo elegido)."""
    want_t = _mnorm(title)
    want_a = [_mnorm(x) for x in re.split(r"\s*[,;&]\s*|\s+(?:feat\.?|ft\.?|x)\s+", artists or "") if x.strip()]
    first = (artists or "").split(",")[0].split(";")[0].strip()

    def score(r):
        rt = _mnorm(r.get("title"))
        sc = difflib.SequenceMatcher(None, want_t, rt).ratio()
        if want_t and (want_t in rt or rt in want_t):
            sc = max(sc, .85)
        names = [_mnorm(a.get("name", "")) for a in r.get("artists") or []] or [_mnorm(r.get("artist"))]
        if want_a and any(w and (w == n or w in n or n in w) for w in want_a for n in names if n):
            sc += .3
        elif want_a:
            sc -= .35   # mismo titulo de OTRO artista: no (el resolutor deja elegirlo a mano)
        rd, cd = _dur_secs(r.get("duration")), (dur_ms or 0) / 1000.0
        if rd and cd:
            sc += .15 if abs(rd - cd) <= 4 else (-.25 if abs(rd - cd) > 20 else 0)
        return sc

    best, bs = None, 0.0
    for q in ((title + " " + first).strip(), (title + " " + (artists or "")).strip(), title):
        try:
            res = [r for r in (search(q, "songs") or [])[:6] if r.get("id")]
        except Exception:
            res = []
        for r in res:
            sc = score(r)
            if sc > bs:
                bs, best = sc, r
        if bs >= 1.0:   # titulo + artista claros: no hace falta otra busqueda
            break
    if not best or bs < .75:
        return None
    return {"id": best["id"], "title": best.get("title", ""), "artist": best.get("artist", ""),
            "cover": best.get("cover", ""), "duration": best.get("duration") or ""}


def _spot_pl_items(sid):
    # /playlists/{id}/tracks devuelve 403 a apps dev-mode nuevas (restriccion Spotify 2025).
    # El meta endpoint SI trae las pistas embebidas de playlists PROPIAS, en shape nuevo:
    # top-level "items" = paging cuyas entradas llevan "item" (no "track"). Las ajenas vienen sin pistas.
    d = _spot_req("playlists/" + sid)
    pg = d.get("tracks") or d.get("items") or {}
    items = list(pg.get("items") or [])
    nxt = pg.get("next")
    while nxt:
        try:
            d = _spot_req(nxt)
        except urllib.error.HTTPError as e:
            _spot_dbg("paginacion de playlist %s bloqueada (HTTP %s) tras %d pistas" % (sid, e.code, len(items)))
            break
        pg = d.get("tracks") or d.get("items") or d
        items += pg.get("items") or []
        nxt = pg.get("next")
    if not items:
        raise RuntimeError("Spotify oculta las pistas de esta playlist a apps en modo desarrollo (solo playlists creadas por ti son legibles)")
    return items


def _spot_tracks_of(kind, sid):
    # biblioteca COMPLETA: paginacion sin tope (429 manejado en _spot_req)
    if kind == "liked":
        items = _spot_all("me/tracks?limit=50")
    elif kind == "playlist":
        items = _spot_pl_items(sid)
    else:
        return []
    out = []
    for it in items:
        t = (it or {}).get("track") or (it or {}).get("item") or {}
        if t.get("name"):
            out.append((t["name"], ", ".join(a.get("name", "") for a in t.get("artists") or [])))
    return out


def _match_all(y, pairs):
    # matching en paralelo conservando el ORDEN ORIGINAL; actualiza _imp_prog.
    # Devuelve el reporte completo: [{title, artists, match: {...}|None}] (el resolutor lo pinta entero)
    rep = [None] * len(pairs)
    def work(i):
        if _imp_cancel:
            _imp_prog["done"] += 1
            return
        rep[i] = _spot_match(y, pairs[i][0], pairs[i][1], pairs[i][2] if len(pairs[i]) > 2 else None)
        _imp_prog["done"] += 1
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        list(ex.map(work, range(len(pairs))))
    return [{"title": pairs[i][0], "artists": pairs[i][1], "match": rep[i]} for i in range(len(pairs))]   # (pares con 3er elem = ms)


def _import_liked(y, vids):
    """Da "me gusta" a vids en la cuenta. YT descarta rate_song en silencio bajo cuota (rafagas
    pierden ~90%). Estrategia: pasadas convergentes — likear lo pendiente (3 workers, pausa corta),
    esperar a que YT materialice (consistencia eventual, espera creciente), re-verificar contra la
    cuenta y repetir SOLO lo que falta. Re-import reanuda gratis (skip de ya-likeados)."""
    def _liked_now():
        # ids leidos del browse crudo: get_liked_songs (shape innertube 2025) los da None y la verificacion
        # nunca convergia (re-likeaba TODO en cada pasada)
        try:
            return {v for v in _raw_list_ids(y, "VLLM", 100) if v}
        except Exception:
            return None
    have = _liked_now() or set()
    todo = [v for v in vids if v not in have]
    after = have

    def like(v):
        if not _imp_cancel:
            try:
                y.rate_song(v, "LIKE")
            except Exception:
                pass
            _imp_prog["done"] += 1
            time.sleep(0.1)
    for pase in range(1, 7):
        if not todo or _imp_cancel:
            break
        _imp_prog.update(done=0, total=len(todo))
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
            list(ex.map(like, todo))
        time.sleep(min(5 * pase, 20))   # deja materializar antes de verificar
        chk = _liked_now()
        if chk is None:
            break
        after = chk
        remaining = [v for v in todo if v not in after]
        if len(remaining) == len(todo):   # pase sin avance: cuota dura, enfriar y reintentar
            time.sleep(40)
            after = _liked_now() or after
            remaining = [v for v in todo if v not in after]
            if len(remaining) == len(todo):
                break
        todo = remaining
    # purga ytlib de TODAS las sesiones del mismo usuario: el proximo sync de cualquier
    # dispositivo (movil incluido) ve el estado final, no una foto a mitad de import
    for k in [k for k in list(_CACHE) if str(k).endswith("|ytlib")]:
        _CACHE.pop(k, None)
    return sum(1 for v in vids if v in after or v in have)


def spot_import(kind, sid, title, cover=""):
    global _imp_cancel
    y = ytm()
    if not y:
        return {"error": "Sin sesión de Google"}
    if not _spot_ensure():
        return {"error": "Sin sesión de Spotify"}
    _imp_cancel = False
    _imp_prog.update(active=True, label=title or kind, done=0, total=0)
    try:
        if kind == "artist":
            bid = next((r.get("browseId") for r in search(title, "artists") or [] if r.get("browseId")), None)
            if not bid:
                return {"error": "No encontrado en YT Music: " + title}
            y.subscribe_artists([bid])
            _CACHE.pop(_sk("ytlib"), None)
            return {"ok": True, "added": 1, "missed": []}
        if kind == "album":
            bid = next((r.get("browseId") for r in search(title, "albums") or [] if r.get("browseId")), None)
            if not bid:
                return {"error": "No encontrado en YT Music: " + title}
            lib_save(bid, "albums", True)
            return {"ok": True, "added": 1, "missed": []}
        pairs = _spot_tracks_of(kind, sid)
        if not pairs:
            return {"error": "Sin canciones que importar"}
        _imp_prog.update(total=len(pairs))
        report = _match_all(y, pairs)
        if _imp_cancel:
            return {"error": "Importación cancelada"}
        vids = [t["match"]["id"] for t in report if t["match"]]
        pid = None
        added = len(vids)
        if kind == "liked":
            added = _import_liked(y, vids)
        else:
            if not vids:
                return {"error": "Ninguna canción encontrada en YT Music"}
            pid = _yt_make_playlist(y, title or "Importada de Spotify", vids)
            if cover:
                try:
                    img, mime = _cover_from_url(cover)
                    pl_set_cover(pid, img, mime)   # portada original de Spotify tambien en YT
                except Exception as e:
                    _spot_dbg("cover upload err: " + str(e)[:100])
        _CACHE.pop(_sk("ytlib"), None)
        return {"ok": True, "added": added, "missed": len(report) - len(vids),
                "tracks": report, "playlist_id": pid,
                "title": title or ("Me gusta" if kind == "liked" else "Importada de Spotify")}
    finally:
        _imp_prog.update(active=False)


def pl_set_cover(pid, img, mime):
    # portada CUSTOM real en YT Music (protocolo del web player, ytmusicapi PR #866 no mergeado):
    # 1) handshake resumable a playlist_image_upload -> X-Goog-Upload-URL, 2) binario -> blobId,
    # 3) browse/edit_playlist con ACTION_SET_CUSTOM_THUMBNAIL. Reusa sesion/SAPISIDHASH de ytmusicapi.
    y = ytm()
    if not y:
        return {"error": "Sin sesión de Google"}
    up = "https://music.youtube.com/playlist_image_upload/playlist_custom_thumbnail"
    h = dict(y.headers)
    h.update({"Content-Type": "text/plain; charset=utf-8", "origin": "https://music.youtube.com",
              "X-Goog-Upload-Command": "start", "X-Goog-Upload-Header-Content-Length": str(len(img)),
              "X-Goog-Upload-Protocol": "resumable", "x-goog-authuser": "0"})
    r = y._session.post(up, data="playlistId=" + pid, headers=h, cookies=y.cookies, proxies=y.proxies)
    real = r.headers.get("X-Goog-Upload-URL")
    if not real:
        return {"error": "YT rechazó el upload de portada (HTTP %s)" % r.status_code}
    h2 = dict(y.headers)
    h2.update({"Content-Type": mime or "image/jpeg", "X-Goog-Upload-Command": "upload, finalize",
               "X-Goog-Upload-Offset": "0", "x-goog-authuser": "0"})
    r2 = y._session.post(real, data=img, headers=h2, cookies=y.cookies, proxies=y.proxies)
    try:
        d = r2.json()
    except Exception:
        d = {}
    blob = d.get("playlistScottyEncryptedBlobId") or d.get("encryptedBlobId")
    if not blob:
        return {"error": "Upload sin blobId (HTTP %s): %s" % (r2.status_code, str(d)[:120])}
    y._send_request("browse/edit_playlist", {"playlistId": pid, "actions": [{
        "action": "ACTION_SET_CUSTOM_THUMBNAIL",
        "addedCustomThumbnail": {
            "imageKey": {"type": "PLAYLIST_IMAGE_TYPE_CUSTOM_THUMBNAIL", "name": "studio_square_thumbnail"},
            "playlistScottyEncryptedBlobId": blob}}]})
    _CACHE.pop(_sk("ytlib"), None)
    _CACHE.pop(_sk("col:VL" + pid), None)
    return {"ok": True}


# ---------- descargas de URLs que vienen del cliente (anti-SSRF) ----------
# El server es publico (blyatt.stream): una URL controlada por el visitante no debe poder hacer que el
# telefono pida paginas de la red de casa (router, PC...). Solo https, solo dominios exactos permitidos
# (sufijo con punto: "x-ytimg.com" NO pasa), IP resuelta publica, sin redirecciones y con tope de tamano.
IMG_HOSTS = ("ytimg.com", "ggpht.com", "googleusercontent.com")
COVER_HOSTS = IMG_HOSTS + ("scdn.co", "spotifycdn.com")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None   # una redireccion podria apuntar a la red interna


_safe_opener = urllib.request.build_opener(_NoRedirect)


def _host_allowed(host, allowed):
    host = (host or "").lower().rstrip(".")
    return any(host == d or host.endswith("." + d) for d in allowed)


def _public_host(host):
    try:
        for info in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP):
            ip = ipaddress.ip_address(info[4][0])
            if not ip.is_global:   # privada, loopback, link-local, reservada...
                return False
        return True
    except Exception:
        return False


def safe_fetch(url, allowed, timeout=15, max_bytes=8 * 1024 * 1024):
    """(bytes, content-type) de una URL externa validada; ValueError si no es aceptable."""
    pu = urlparse(url or "")
    if pu.scheme != "https" or not _host_allowed(pu.hostname, allowed) or not _public_host(pu.hostname):
        raise ValueError("URL no permitida")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with _safe_opener.open(req, timeout=timeout) as r:
        if r.status != 200:
            raise ValueError("respuesta %s" % r.status)
        data = r.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError("demasiado grande")
        return data, r.headers.get_content_type() or "image/jpeg"


def _cover_from_url(url):
    # descarga una portada externa (p.ej. i.scdn.co de Spotify) para subirla a YT
    return safe_fetch(url, COVER_HOSTS, timeout=20)


def imp_replace(pid, vids):
    # reescribe la playlist con la lista final del resolutor manual, en el ORDEN ORIGINAL de la
    # fuente (add_playlist_items solo apendiza: para respetar orden hay que vaciar y re-anadir)
    y = ytm()
    if not y:
        return {"error": "Sin sesión de Google"}
    if not (pid and vids):
        return {"error": "Sin datos"}
    pl = y.get_playlist(pid, limit=None) or {}
    old = [{"videoId": t.get("videoId"), "setVideoId": t.get("setVideoId")}
           for t in pl.get("tracks") or [] if t.get("setVideoId")]
    if old:
        y.remove_playlist_items(pid, old)
    for i in range(0, len(vids), 100):
        y.add_playlist_items(pid, vids[i:i + 100], duplicates=True)
    _CACHE.pop(_sk("ytlib"), None)
    _CACHE.pop(_sk("col:VL" + pid), None)
    return {"ok": True, "count": len(vids)}


def _yt_make_playlist(y, title, vids):
    # playlists grandes: crear con el primer lote y anadir el resto en tandas de 100 (YT rechaza creates enormes)
    pid = y.create_playlist(title, "Importada", privacy_status="PRIVATE", video_ids=vids[:100])
    if not isinstance(pid, str):
        raise RuntimeError("YT Music rechazó la creación")
    for i in range(100, len(vids), 100):
        try:
            y.add_playlist_items(pid, vids[i:i + 100], duplicates=True)
        except Exception:
            pass
    return pid


def import_csv(body):
    # CSV de exportify (o compatible): {title, tracks:[[titulo, artistas], ...]} -> playlist en YT Music
    y = ytm()
    if not y:
        return {"error": "Sin sesión de Google"}
    try:
        d = json.loads(body)
        title = (d.get("title") or "Importada").strip()
        liked = bool(d.get("liked"))
        pairs = [(str(t[0]), str(t[1]) if len(t) > 1 else "", _int_or_none(t[2]) if len(t) > 2 else None)
                 for t in d.get("tracks") or [] if t and t[0]][:10000]
    except Exception:
        return {"error": "CSV inválido"}
    if not pairs:
        return {"error": "Sin canciones en el CSV"}
    global _imp_cancel
    _imp_cancel = False
    _imp_prog.update(active=True, label=title, done=0, total=len(pairs))
    try:
        report = _match_all(y, pairs)
        if _imp_cancel:
            return {"error": "Importación cancelada"}
        vids = [t["match"]["id"] for t in report if t["match"]]
        if not vids:
            return {"error": "Ninguna canción encontrada en YT Music"}
        if liked:
            added = _import_liked(y, vids)
            _CACHE.pop(_sk("ytlib"), None)
            return {"ok": True, "added": added, "missed": len(report) - len(vids),
                    "tracks": report, "playlist_id": None, "title": "Me gusta"}
        pid = _yt_make_playlist(y, title, vids)
        _CACHE.pop(_sk("ytlib"), None)
        return {"ok": True, "added": len(vids), "missed": len(report) - len(vids),
                "tracks": report, "playlist_id": pid, "title": title}
    finally:
        _imp_prog.update(active=False)


# --- me gusta de VIDEOS: YT Music solo lista en "Me gusta" las canciones; un video (subido por usuarios,
# lyric video...) con like se va a los "me gusta" de YouTube y desaparecia de Blyatt en la siguiente
# sincronizacion. Se guardan ademas en una playlist privada propia y Blyatt la une a "Me gusta".
VLIKES_TITLE = "Me gusta (videos) · Blyatt"


def _music_type(y, vid):
    key = "mvt:" + vid
    if key in _CACHE:
        return _CACHE[key][1]
    try:
        t = ((y.get_song(vid) or {}).get("videoDetails") or {}).get("musicVideoType") or ""
    except Exception:
        return ""
    _CACHE[key] = (time.time(), t)
    return t


def _vlikes_pid(y, create=False, key=None):
    key = key or _sk("vlikes")   # en hilos auxiliares no hay sesion del request: la clave llega calculada
    hit = _CACHE.get(key)
    if hit and hit[1]:
        return hit[1]
    pid = next((p.get("playlistId") for p in (y.get_library_playlists(limit=None) or [])
                if (p.get("title") or "") == VLIKES_TITLE and p.get("playlistId")), None)
    if not pid and create:
        pid = y.create_playlist(VLIKES_TITLE, "Videos marcados con me gusta en Blyatt (YouTube Music no los guarda "
                                              "en tus Me gusta). Blyatt los muestra junto a tus Me gusta.", "PRIVATE")
        if not isinstance(pid, str):
            pid = None
    if pid:
        _CACHE[key] = (time.time(), pid)
    return pid


def _vlikes_items(y, pid):
    """[(videoId, setVideoId, track)] de la playlist de videos (con el rescate de videoId del shape nuevo)."""
    try:
        d = y.get_playlist(pid, limit=5000)
    except Exception:
        # ytmusicapi falla al leer una playlist VACIA (recien creada): si el browse crudo confirma que no
        # tiene nada es [] ; cualquier otro fallo se propaga (quien llama decide, p.ej. no reconciliar bajas)
        if not _raw_list_ids(y, "VL" + pid, 2):
            return []
        raise
    raw = d.get("tracks") or []
    if raw and sum(1 for t in raw if t.get("videoId")) < len(raw) / 2:
        try:
            ids = _raw_list_ids(y, "VL" + pid, 60)
            if len(ids) >= len(raw):
                for t, vid in zip(raw, ids):
                    t["videoId"] = t.get("videoId") or vid
        except Exception:
            pass
    return [(t["videoId"], t.get("setVideoId"), t) for t in raw if t.get("videoId")]


def rate_song(video_id, like):
    # like en la app -> me gusta en la cuenta de YT Music del usuario
    y = ytm()
    if not y:
        return {"error": "Sin sesión de Google"}
    y.rate_song(video_id, "LIKE" if like else "INDIFFERENT")
    try:
        if like:
            if _music_type(y, video_id) not in ("", "MUSIC_VIDEO_TYPE_ATV"):   # video: tambien a la playlist propia
                pid = _vlikes_pid(y, create=True)
                if pid:
                    try:
                        have = {v for v, _, _ in _vlikes_items(y, pid)}
                    except Exception:
                        have = set()   # sin poder leerla se anade igual (duplicates=False evita repetirlo)
                    if video_id not in have:
                        y.add_playlist_items(pid, [video_id], duplicates=False)
        else:
            pid = _vlikes_pid(y)
            if pid:
                rm = [{"videoId": v, "setVideoId": sv} for v, sv, _ in _vlikes_items(y, pid) if v == video_id and sv]
                if rm:
                    y.remove_playlist_items(pid, rm)
    except Exception:
        pass   # el like normal ya se aplico; la playlist de videos es un extra
    _CACHE.pop(_sk("ytlib"), None)   # la biblioteca cambio: proximo /ytlib re-fetch
    return {"ok": True}


def _yt_thumb(x):
    th = x.get("thumbnails") or []
    return th[-1]["url"] if th else ""


def _yt_artists(x):
    return ", ".join(a.get("name", "") for a in (x.get("artists") or []) if a.get("name"))


def yt_library(parts=None):
    # biblioteca real de YT Music del usuario: me gusta + playlists + artistas + albumes (en paralelo).
    # parts (carga por etapas tras iniciar sesion): "lib" = playlists+artistas+albumes (~1s en el Tecno);
    # "head" = solo los ~100 me gusta mas recientes (siempre marcado parcial); "liked" = todos (~10s).
    # Sin parts = todo, como siempre.
    want = {"liked", "playlists", "artists", "albums"}
    if parts:
        want = set()
        if "lib" in parts:
            want |= {"playlists", "artists", "albums"}
        want |= {p for p in parts if p in ("liked", "head")}
    y = ytm()
    if not y:
        return {"error": "Sin sesión de Google"}

    # nombre de cuenta ANTES del executor: _sk/_REQ son del hilo de la request, no de los workers
    acct_name = ""
    try:
        acct_name = (cached(_sk("acct"), 3600, _account_info) or {}).get("name", "")
    except Exception:
        pass

    truncated = []
    vkey = _sk("vlikes")   # calculada aqui: los hilos de abajo no tienen la sesion del request

    def liked(head=False):
        # En el server la sesion suele recibir el shape nuevo (videoId en null): el paginado crudo del
        # rescate corre EN PARALELO con ytmusicapi en vez de despues (Tecno: ~20s -> ~10s)
        rescue = None
        if SERVER_MODE:
            rescue = concurrent.futures.ThreadPoolExecutor(max_workers=1).submit(_raw_list_ids, y, "VLLM", 1 if head else 40)
        d = None
        if head:
            d = y.get_liked_songs(limit=100)
            truncated.append("liked")   # solo la cabeza: nunca reconciliar bajas con ella
        else:
            for _ in range(3):   # TODOS los likes (paginado por continuations; fallan esporadicamente)
                try:
                    d = y.get_liked_songs(limit=None)
                    break
                except Exception:
                    time.sleep(1)
            if d is None:
                d = y.get_liked_songs(limit=200)   # ultimo recurso: mejor 200 que nada
                truncated.append("liked")   # lista INCOMPLETA: el frontend no debe reconciliar bajas con ella
        tracks = d.get("tracks") or []
        if tracks and sum(1 for t in tracks if t.get("videoId")) < len(tracks) / 2:
            try:
                ids = rescue.result() if rescue else _raw_list_ids(y, "VLLM", 1 if head else 40)
                if head:
                    tracks = tracks[:len(ids)]   # la 1a pagina cruda trae ~100: se alinea el prefijo
                if len(ids) == len(tracks):
                    for t, vid in zip(tracks, ids):
                        t["videoId"] = t.get("videoId") or vid
                else:
                    truncated.append("liked")   # no se pudo alinear: no reconciliar bajas
            except Exception:
                truncated.append("liked")
        if not head:   # videos con like (playlist propia): se unen a los Me gusta, marcados como video
            try:
                pid = _vlikes_pid(y, key=vkey)
                if pid:
                    have = {t.get("videoId") for t in tracks}
                    tracks = tracks + [dict(t, _v=True) for v, _, t in reversed(_vlikes_items(y, pid)) if v not in have]
            except Exception:
                truncated.append("liked")   # sin poder leerla: no reconciliar bajas (se perderian los videos)
        out = []
        for t in tracks:
            if not t.get("videoId"):
                continue
            s = {"id": t["videoId"], "title": t.get("title", ""), "artist": _yt_artists(t),
                 "cover": _yt_thumb(t), "duration": t.get("duration") or ""}
            arts = [{"name": a.get("name", ""), "id": a.get("id")}
                    for a in (t.get("artists") or []) if a.get("name")]
            if arts:
                s["artists"] = arts
            if t.get("album") and t["album"].get("id"):
                s["album"] = {"name": t["album"].get("name", ""), "id": t["album"]["id"]}
            if t.get("isExplicit"):
                s["explicit"] = True
            if t.get("_v"):
                s["v"] = True
            out.append(s)
        return out

    def playlists():
        acct = acct_name
        out = []
        for p in y.get_library_playlists(limit=50):
            pid = p.get("playlistId", "")
            if not pid or pid in ("LM", "SE"):   # LM = me gusta (seccion propia), SE = episodios
                continue
            if (p.get("title") or "") == VLIKES_TITLE:   # es parte de "Me gusta", no una playlist mas
                continue
            n = p.get("count")
            aus = p.get("author") or []
            if isinstance(aus, dict):
                aus = [aus]
            # propia si no expone autor o el autor es la cuenta; ajenas guardadas -> editable False
            own = not aus or any((a.get("name") or "") == acct for a in aus if isinstance(a, dict))
            creator = ", ".join(a.get("name", "") for a in aus if isinstance(a, dict) and a.get("name")) or acct
            out.append({"browseId": "VL" + pid, "kind": "playlists", "title": p.get("title", ""),
                        "subtitle": ("%s canciones" % n) if n else "Playlist", "cover": _yt_thumb(p),
                        "editable": own, "creator": creator})
        return out

    def artists():
        return [{"browseId": a["browseId"], "kind": "artists", "title": a.get("artist", ""),
                 "subtitle": a.get("subscribers", "") or "Artista", "cover": _yt_thumb(a)}
                for a in y.get_library_subscriptions(limit=50) if a.get("browseId")]

    def albums():
        return [{"browseId": a["browseId"], "kind": "albums", "title": a.get("title", ""),
                 "subtitle": _yt_artists(a) or str(a.get("year", "")), "cover": _yt_thumb(a),
                 "creator": _yt_artists(a)}
                for a in y.get_library_albums(limit=50) if a.get("browseId")]

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        jobs = [(k, f) for k, f in (("liked", liked), ("playlists", playlists), ("artists", artists),
                                    ("albums", albums)) if k in want]
        if "head" in want and "liked" not in want:
            jobs.append(("liked", lambda: liked(True)))
        futs = {k: ex.submit(f) for k, f in jobs}
        out = {}
        for k, f in futs.items():
            try:
                out[k] = f.result()
            except Exception:
                out[k] = []
                out.setdefault("_partial", []).append(k)   # señal: NO cachear; el frontend sabe QUE fallo
    for k in truncated:
        if k not in out.get("_partial", []):
            out.setdefault("_partial", []).append(k)
    # todo vacio: o la cuenta no tiene nada o la sesion murio (YouTube responde vacio, sin error). Si murio, error:
    # el cliente no debe tomarlo como "lo borraste todo en otro dispositivo" (se vaciaba la biblioteca entera)
    if not any(out.get(k) for k in ("liked", "playlists", "artists", "albums")):
        v = _session_alive()
        if v is False:
            return {"error": "Sin sesión de Google"}
        if v is None:
            out["_partial"] = sorted(set(out.get("_partial", [])) | {"liked", "playlists", "artists", "albums"})
    return out


def _kara():
    """Modo karaoke (karaoke.py): se carga al usarlo por primera vez (numpy/onnxruntime solo entonces)."""
    import karaoke
    if karaoke.APP is None:
        karaoke.APP = sys.modules[__name__]
    return karaoke


def _vox():
    """Volumen de la voz (vox.py): mascara de Spleeter por bloques para el reproductor."""
    import vox
    if vox.APP is None:
        vox.K = _kara()
        vox.APP = sys.modules[__name__]
    return vox


def _dj():
    """DJ de radio (dj.py)."""
    import dj
    if dj.APP is None:
        dj.APP = sys.modules[__name__]
    return dj


def _alexa():
    """Skill de Alexa (alexa.py)."""
    import alexa
    if alexa.APP is None:
        alexa.APP = sys.modules[__name__]
    return alexa


class H(BaseHTTPRequestHandler):
    def _party(self, u, method):
        # fiesta online del karaoke (party.py): PCs de otras redes; sin cookies ni Cloudflare Access, las llaves
        # son el codigo de la sala y la clave de cada participante
        if not SERVER_MODE:
            return self._json({"error": "?"}, 404)
        import party
        d = {}
        if method == "POST":
            n = int(self.headers.get("Content-Length") or 0)
            if n > 256 * 1024:
                return self._json({"error": "demasiado grande"}, 413)
            try:
                d = json.loads(self.rfile.read(n).decode("utf-8", "replace") or "{}")
            except ValueError:
                d = {}
        ip = self.headers.get("CF-Connecting-IP") or self.client_address[0]
        return self._json(party.api(u.path, parse_qs(u.query), d if isinstance(d, dict) else {}, ip))

    def _dj(self, u, method):
        # DJ de radio (dj.py): bloques de canciones, guion y voz de Salome. Cada cuenta con sus gustos (los manda
        # el dispositivo) y su memoria de frases; la clave de la API solo la pone el dueno (escritorio)
        D = _dj()
        m = re.fullmatch(r"/dj/a/([0-9a-f]{20})\.mp3", u.path)
        if method == "GET" and m:
            fp = D.audio_path(m.group(1))
            if not fp:
                return self._json({"error": "?"}, 404)
            with open(fp, "rb") as f:
                b = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Cache-Control", "max-age=86400")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
            return
        if u.path == "/dj/status":
            return self._json(D.status())
        if method != "POST":
            return self._json({"error": "?"}, 404)
        n = int(self.headers.get("Content-Length") or 0)
        if n > 512 * 1024:
            return self._json({"error": "demasiado grande"}, 413)
        try:
            d = json.loads(self.rfile.read(n).decode("utf-8", "replace") or "{}")
        except ValueError:
            d = {}
        d = d if isinstance(d, dict) else {}
        try:
            if u.path == "/dj/plan":
                return self._json(D.plan(d))
            if u.path == "/dj/say":
                return self._json(D.say(d, _bid_file()))
            if u.path == "/dj/script":   # solo el guion (la app de escritorio sin clave propia; la voz la hace ella)
                acct = self.headers.get("X-Blyatt-Acct", "")
                return self._json(D.script(d, acct if re.fullmatch(r"[0-9a-f]{40}", acct) else _bid_file()))
            if u.path == "/dj/config":   # misma regla que /app/settings: solo la propia app de escritorio
                if not WINCTL or self.headers.get("X-Blyatt") != "1":
                    return self._json({"error": "Solo en la app de escritorio"}, 403)
                return self._json(D.set_config(d))
        except Exception as e:
            return self._json({"error": str(e)[:200]}, 500)
        return self._json({"error": "?"}, 404)

    def _alexa(self, u, method):
        # lo usan el Echo y los servidores de Amazon, sin cookies ni Cloudflare Access: la firma de Amazon
        # (peticiones) y la firma HMAC de cada pista (audio) son las llaves
        A = _alexa()
        if method == "POST" and u.path == "/alexa":
            n = int(self.headers.get("Content-Length") or 0)
            if n > 64 * 1024:
                return self._json({"error": "demasiado grande"}, 413)
            code, res = A.handle(self.rfile.read(n), self.headers, self.headers.get("Host") or "blyatt.stream")
            return self._json(res, code)
        m = re.fullmatch(r"/alexa/a/([\w-]{6,20})\.m4a", u.path)
        if method != "GET" or not m:
            return self._json({"error": "?"}, 404)
        try:
            fp = A.audio_path(m.group(1), parse_qs(u.query).get("t", [""])[0])
        except Exception:
            fp = None
            code = 502
        else:
            code = 403
        if not fp:
            self.send_response(code); self.send_header("Content-Length", "0"); self.end_headers()
            return
        size = os.path.getsize(fp)
        a, b = 0, size - 1
        rng = re.fullmatch(r"bytes=(\d*)-(\d*)", (self.headers.get("Range") or "").strip())
        if rng and (rng.group(1) or rng.group(2)):
            if rng.group(1):
                a = int(rng.group(1))
                b = min(int(rng.group(2)), size - 1) if rng.group(2) else size - 1
            else:   # los ultimos N bytes
                a = max(0, size - int(rng.group(2)))
            if a > b or a >= size:
                self.send_response(416); self.send_header("Content-Range", "bytes */%d" % size)
                self.send_header("Content-Length", "0"); self.end_headers()
                return
        self.send_response(206 if rng and (rng.group(1) or rng.group(2)) else 200)
        self.send_header("Content-Type", "audio/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "max-age=86400")
        if rng and (rng.group(1) or rng.group(2)):
            self.send_header("Content-Range", "bytes %d-%d/%d" % (a, b, size))
        self.send_header("Content-Length", str(b - a + 1))
        self.end_headers()
        try:
            with open(fp, "rb") as f:
                f.seek(a)
                left = b - a + 1
                while left > 0:
                    chunk = f.read(min(262144, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except OSError:
            pass   # el Echo corto (salto, pausa): normal

    def _kara(self, u, method):
        # solo la app de escritorio, desde el propio PC (los moviles usan el servidor LAN de karaoke.py)
        if SERVER_MODE or self.client_address[0] not in ("127.0.0.1", "::1"):
            return self._json({"error": "Solo en la app de escritorio"}, 403)
        try:
            K = _kara()
        except ImportError as e:
            return self._json({"error": "Falta el motor de karaoke: %s" % e}, 500)
        qs = parse_qs(u.query)
        if u.path == "/kara/pcm":
            vid = qs.get("id", [""])[0]
            try:
                n = int(qs.get("n", ["0"])[0])
            except ValueError:
                n = -1
            b = K.pcm(vid, n) if re.fullmatch(r"[\w-]{6,20}", vid) and n >= 0 else None
            if b is None:
                return self._json({"error": "no listo"}, 404)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
            return
        d, raw = {}, b""
        if method == "POST":
            n = int(self.headers.get("Content-Length") or 0)
            if n > 262144:
                return self._json({"error": "demasiado grande"}, 413)
            raw = self.rfile.read(n)
            if u.path != "/kara/audio":   # el audio del micro llega en binario
                try:
                    d = json.loads(raw.decode("utf-8", "replace") or "{}")
                except ValueError:
                    d = {}
        try:
            res, code = K.host_api(method, u.path, qs, d if isinstance(d, dict) else {}, raw,
                                   {"X-T": self.headers.get("X-T")}), 200
        except Exception as e:
            res, code = {"error": str(e)[:200]}, 500
        try:
            return self._json(res, code)
        except OSError:   # la pagina ya no espera (recargada, cerrada): nada que contestar
            return

    def _json(self, obj, status=200):
        payload = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _connect(self, u, method):
        body = b""
        if method == "POST":
            n = int(self.headers.get("Content-Length") or 0)
            if n > 512 * 1024:
                return self._json({"error": "demasiado grande"}, 413)
            body = self.rfile.read(n)
        if u.path == "/connect/ping":
            return self._json({"pong": True})
        if not SERVER_MODE:   # escritorio: el hub vive en el server publico
            if u.path == "/connect/access":
                return self._json({"exp": _cx_access_exp()})
            if u.path == "/connect/login":
                if CONNECTLOGIN:
                    CONNECTLOGIN()
                    return self._json({"ok": True})
                return self._json({"error": "No disponible"})
            acct = _cx_key()
            if not acct:
                return self._json({"error": "no_account"})
            code, d = cx_relay(method, self.path, body, acct)
            return self._json(d, code)
        if u.path == "/connect/whoami":   # herramientas de prueba: solo las cuentas de dev_emails.txt (no se sube)
            return self._json({"dev": _is_dev(self.headers.get("Cf-Access-Authenticated-User-Email", ""))})
        _REQ.acct_hdr = self.headers.get("X-Blyatt-Acct", "")
        try:
            d = json.loads(body.decode("utf-8", "replace") or "{}") if body else {}
        except Exception:
            d = {}
        return self._json(connect_api(u.path, parse_qs(u.query), d if isinstance(d, dict) else {}))

    def do_GET(self):
        u = urlparse(self.path)
        if u.path.startswith("/s/"):   # enlace compartido: publico (Access lo deja pasar) y sin tocar sesiones
            return self._share_page(u)
        self._setup_bid()
        if u.path == "/update/status":
            return self._json(dict(UPDATER.status(), enabled=True) if UPDATER else {"enabled": False, "version": VERSION})
        if u.path == "/app/info":   # la pagina se sabe dentro de la app de escritorio (barra propia, ajustes)
            if not WINCTL:
                return self._json({"desktop": False})
            try:
                auto = AUTOSTART() if AUTOSTART else None
            except Exception:
                auto = None
            return self._json(dict(WINCTL("state"), desktop=True, autostart=auto, version=VERSION,
                                   settings=settings(), cache=audio_cache()))
        if u.path.startswith("/connect/"):
            return self._connect(u, "GET")
        if u.path.startswith("/kara/"):
            return self._kara(u, "GET")
        if u.path.startswith("/party/"):
            return self._party(u, "GET")
        if u.path.startswith("/dj/"):
            return self._dj(u, "GET")
        if u.path.startswith("/alexa/"):
            return self._alexa(u, "GET")
        if u.path.startswith("/auth/") or u.path.startswith("/pl") or u.path.startswith("/spot/") or u.path.startswith("/imp/") or u.path in ("/ytlib", "/rate", "/libsave"):
            try:
                if u.path == "/auth/status":
                    if parse_qs(u.query).get("fresh"):
                        _CACHE.pop(_sk("sess_alive"), None)   # el poll post-login necesita el estado real, no el cacheado
                    return self._json(auth_status())
                if u.path == "/auth/weblogin":
                    if not WEBLOGIN:
                        return self._json({"error": "Solo disponible en la app de escritorio de Wave"})
                    WEBLOGIN(parse_qs(u.query).get("silent", ["0"])[0] == "1")
                    return self._json({"ok": True})
                if u.path == "/auth/logout":
                    return self._json(auth_logout())
                if u.path == "/ytlib":
                    parts = [p for p in parse_qs(u.query).get("parts", [""])[0].split(",") if p]
                    if parts:   # carga por etapas (primer login): siempre fresca, no toca la cache completa
                        return self._json(yt_library(parts))
                    k = _sk("ytlib")
                    if parse_qs(u.query).get("fresh"):
                        _CACHE.pop(k, None)   # abrir "Me gusta" fuerza re-fetch real de la cuenta
                    hit = _CACHE.get(k)
                    if hit and time.time() - hit[0] < 300:
                        return self._json(hit[1])
                    d = yt_library()
                    if not d.get("error") and not d.get("_partial"):
                        _CACHE[k] = (time.time(), d)
                    return self._json(d)
                if u.path == "/rate":
                    qs = parse_qs(u.query)
                    return self._json(rate_song(qs.get("id", [""])[0],
                                                qs.get("like", ["1"])[0] == "1"))
                if u.path == "/libsave":
                    qs = parse_qs(u.query)
                    return self._json(lib_save(qs.get("id", [""])[0],
                                               qs.get("kind", [""])[0],
                                               qs.get("save", ["1"])[0] == "1"))
                if u.path == "/imp/progress":
                    return self._json(_imp_prog)
                if u.path == "/imp/cancel":
                    globals()["_imp_cancel"] = True
                    return self._json({"ok": True})
                if u.path.startswith("/spot/") and SERVER_MODE:
                    # la sesion de Spotify es GLOBAL (auth/spotify.json), no por dispositivo: en el server
                    # publico cualquiera podria configurarla o usarla. El import de Spotify es de escritorio
                    if u.path == "/spot/status":
                        return self._json({"logged_in": False, "disabled": True})
                    return self._json({"error": "Importar de Spotify solo está disponible en la app de escritorio"}, 403)
                if u.path.startswith("/spot/"):
                    qs = parse_qs(u.query)
                    g = lambda k: qs.get(k, [""])[0]
                    if u.path == "/spot/login":
                        return self._json(spot_login())
                    if u.path == "/spot/setclient":
                        return self._json(spot_set_client(g("id")))
                    if u.path == "/spot/callback":
                        ok, err = spot_callback(g("code"), g("state"))
                        page = ("<html><body style='font-family:sans-serif;background:#0b0b0f;color:#eee;"
                                "display:grid;place-items:center;height:100vh'><div style='text-align:center'>"
                                + ("<h2>Spotify conectado</h2><p>Vuelve a Wave, esta pestaña ya puede cerrarse.</p>"
                                   if ok else "<h2>Error</h2><p>%s</p>" % err)
                                + "</div></body></html>").encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "text/html; charset=utf-8")
                        self.send_header("Content-Length", str(len(page)))
                        self.end_headers()
                        self.wfile.write(page)
                        return
                    if u.path == "/spot/status":
                        return self._json(spot_status())
                    if u.path == "/spot/lib":
                        return self._json(spot_lib())
                    if u.path == "/spot/cancel":
                        globals()["_imp_cancel"] = True
                        return self._json({"ok": True})
                    if u.path == "/spot/progress":
                        return self._json(_imp_prog)
                    if u.path == "/spot/import":
                        return self._json(spot_import(g("kind"), g("id"), g("title"), g("cover")))
                if u.path.startswith("/pl"):
                    qs = parse_qs(u.query)
                    g = lambda k: qs.get(k, [""])[0]
                    if u.path == "/plcreate":
                        return self._json(pl_create(g("title"), g("desc"), g("privacy")))
                    if u.path == "/pledit":
                        return self._json(pl_edit(g("id"), g("title"),
                                                  qs.get("desc", [None])[0], g("privacy")))
                    if u.path == "/pldelete":
                        return self._json(pl_delete(g("id")))
                    if u.path == "/pladd":
                        return self._json(pl_add(g("id"), g("vid")))
                    if u.path == "/plremove":
                        return self._json(pl_remove(g("id"), g("vid")))
                    if u.path == "/plcollab":
                        return self._json(pl_collab(g("id"), g("on") == "1"))
                    if u.path == "/pljoin":
                        return self._json(pl_join(g("link")))
            except Exception as e:
                return self._json({"error": str(e)}, 502)
        if u.path == "/suggest":
            try:
                return self._json(suggest(parse_qs(u.query).get("q", [""])[0]))
            except Exception as e:
                return self._json({"error": str(e)}, 502)
        if u.path == "/search":
            qs = parse_qs(u.query)
            q = qs.get("q", [""])[0]
            filt = qs.get("filter", [""])[0]
            try:
                payload = json.dumps(search(q, filt)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
            except Exception as e:
                payload = json.dumps({"error": str(e)}).encode()
                self.send_response(502)
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers(); self.wfile.write(payload); return
        elif u.path == "/homeartists":
            try:
                items = json.loads(parse_qs(u.query).get("a", ["[]"])[0])
            except Exception:
                items = []
            return self._json(home_artists(items if isinstance(items, list) else []))
        elif u.path == "/related":
            try:
                payload = json.dumps(related(parse_qs(u.query).get("id", [""])[0])).encode()
                self.send_response(200); self.send_header("Content-Type", "application/json")
            except Exception as e:
                payload = json.dumps({"error": str(e)}).encode()
                self.send_response(502); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers(); self.wfile.write(payload); return
        elif u.path == "/radio":
            try:
                payload = json.dumps(radio(parse_qs(u.query).get("id", [""])[0])).encode()
                self.send_response(200); self.send_header("Content-Type", "application/json")
            except Exception as e:
                payload = json.dumps({"error": str(e)}).encode()
                self.send_response(502); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers(); self.wfile.write(payload); return
        elif u.path == "/unreleased/resolve":
            qa = parse_qs(u.query)
            try:
                return self._json(unreleased_resolve(qa.get("artist", [""])[0], qa.get("title", [""])[0]))
            except Exception as e:
                return self._json({"error": str(e)[:200]})
        elif u.path in ("/trending", "/unreleased"):
            try:
                qa = parse_qs(u.query)
                art = qa.get("artist", [""])[0][:80]
                d = trending() if u.path == "/trending" else (unreleased_fast(art) if qa.get("fast") else unreleased(art))
                return self._json(d)
            except Exception as e:
                return self._json({"error": str(e)[:200]})
        elif u.path == "/newreleases":
            try:
                payload = json.dumps(new_releases()).encode()
                self.send_response(200); self.send_header("Content-Type", "application/json")
            except Exception as e:
                payload = json.dumps({"error": str(e)}).encode()
                self.send_response(502); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers(); self.wfile.write(payload); return
        elif u.path == "/img":
            # proxy de caratulas: mismo origen para poder leer el color promedio en canvas sin taint de CORS.
            src = parse_qs(u.query).get("u", [""])[0]
            if not _host_allowed(urlparse(src).hostname, COVER_HOSTS):   # + Spotify (playlists importadas)
                self.send_response(403); self.end_headers(); return
            try:
                payload, ctype = safe_fetch(src, IMG_HOSTS, timeout=10, max_bytes=4 * 1024 * 1024)
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "max-age=86400")
            except Exception:
                self.send_response(502); self.send_header("Content-Type", "text/plain")
                payload = b""
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        elif u.path == "/lyrics/align":   # desfase de la letra del video que suena (ver lyrics_align)
            qa = parse_qs(u.query)
            g = lambda k: qa.get(k, [""])[0]
            try:
                return self._json(lyrics_align(g("id"), g("title"), g("artist"), g("src"), float(g("dur") or 0)))
            except Exception as e:
                return self._json({"offset": 0, "error": str(e)})
        elif u.path == "/automix/prep":   # transicion A -> B del Automix: se calcula aqui en segundo plano
            qa = parse_qs(u.query)
            g = lambda k: qa.get(k, [""])[0]
            amx = automix()
            if not amx:
                return self._json({"state": "off"})
            songs = []
            for s_ in ("a", "b"):
                vid = g(s_)
                if not re.fullmatch(r"[\w-]{6,20}", vid):
                    return self._json({"state": "error", "error": "id"}, 400)
                try:
                    dur = float(g(s_ + "dur") or 0)
                except ValueError:
                    dur = 0
                songs.append({"id": vid, "title": g(s_ + "title")[:200], "artist": g(s_ + "artist")[:200], "dur": dur})
            try:
                return self._json(amx.prep(*songs))
            except Exception as e:
                return self._json({"state": "error", "error": str(e)[:200]})
        elif u.path == "/automix/drop":   # el reproductor ya no la quiere (salto): fuera de la cola
            amx = automix()
            k = parse_qs(u.query).get("k", [""])[0]
            if amx and re.fullmatch(r"[0-9a-f]{16}", k):
                amx.drop(k)
            return self._json({"ok": True})
        elif u.path == "/automix/clip":   # el audio de esa transicion (solo la mezcla)
            amx = automix()
            fp = amx.clip_path(parse_qs(u.query).get("k", [""])[0]) if amx else None
            if not fp:
                self.send_response(404); self.end_headers(); return
            with open(fp, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "audio/mp4" if fp.endswith(".m4a") else "audio/wav")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "private, max-age=86400")
            self.end_headers(); self.wfile.write(data); return
        elif u.path == "/mixgenre":   # genero de catalogo (Deezer) para el Automix: segunda opinion junto al audio
            qa = parse_qs(u.query)
            return self._json(mix_genre(qa.get("title", [""])[0], qa.get("artist", [""])[0]))
        elif u.path == "/songmeta":   # enlace compartido de una cancion: titulo, artista y portada por su id
            vid = parse_qs(u.query).get("id", [""])[0]
            m = video_meta(vid) if re.fullmatch(r"[\w-]{11}", vid or "") else {}
            payload = json.dumps(m or {}).encode()
            self.send_response(200); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers(); self.wfile.write(payload); return
        elif u.path == "/.well-known/assetlinks.json":   # Android: los enlaces /s/ de este dominio abren la app
            payload = json.dumps([{"relation": ["delegate_permission/common.handle_all_urls"],
                                   "target": {"namespace": "android_app", "package_name": "com.blyatt.app",
                                              "sha256_cert_fingerprints": [ANDROID_CERT]}}]).encode()
            self.send_response(200); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers(); self.wfile.write(payload); return
        elif u.path == "/songid":
            sq = parse_qs(u.query)
            try:
                payload = json.dumps({"id": song_id(sq.get("title", [""])[0], sq.get("artist", [""])[0])}).encode()
                self.send_response(200); self.send_header("Content-Type", "application/json")
            except Exception as e:
                payload = json.dumps({"error": str(e)}).encode()
                self.send_response(502); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers(); self.wfile.write(payload); return
        elif u.path == "/artist":
            try:
                payload = json.dumps(artist(parse_qs(u.query).get("id", [""])[0])).encode()
                self.send_response(200); self.send_header("Content-Type", "application/json")
            except Exception as e:
                payload = json.dumps({"error": str(e)}).encode()
                self.send_response(502); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers(); self.wfile.write(payload); return
        elif u.path == "/artist/features":
            qs = parse_qs(u.query)
            try:
                return self._json(artist_features(qs.get("id", [""])[0], qs.get("name", [""])[0], qs.get("fast", [""])[0] == "1"))
            except Exception as e:
                return self._json({"error": str(e)}, 502)
        elif u.path == "/artistcatalog":
            try:
                return self._json(artist_catalog(parse_qs(u.query).get("id", [""])[0]))
            except Exception as e:
                return self._json({"error": str(e)})
        elif u.path == "/artistlist":
            aq = parse_qs(u.query)
            try:
                payload = json.dumps(artist_list(aq.get("id", [""])[0], aq.get("params", [""])[0])).encode()
                self.send_response(200); self.send_header("Content-Type", "application/json")
            except Exception as e:
                payload = json.dumps({"error": str(e)}).encode()
                self.send_response(502); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers(); self.wfile.write(payload); return
        elif u.path == "/collection":
            try:
                cid = parse_qs(u.query).get("id", [""])[0]
                if parse_qs(u.query).get("fresh") and ytm():   # otro dispositivo la cambio: sin la cache de 10 min
                    _CACHE.pop(_sk("col:" + cid), None)
                payload = json.dumps(collection(cid)).encode()
                self.send_response(200); self.send_header("Content-Type", "application/json")
            except Exception as e:
                payload = json.dumps({"error": str(e)}).encode()
                self.send_response(502); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers(); self.wfile.write(payload); return
        elif u.path == "/versions":
            try:
                payload = json.dumps(album_versions(parse_qs(u.query).get("id", [""])[0])).encode()
                self.send_response(200); self.send_header("Content-Type", "application/json")
            except Exception as e:
                payload = json.dumps({"error": str(e)}).encode()
                self.send_response(502); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers(); self.wfile.write(payload); return
        elif u.path == "/lyrics":
            qs = parse_qs(u.query)
            try:
                try:
                    ldur = float(qs.get("dur", ["0"])[0])
                except ValueError:
                    ldur = 0
                lvid = qs.get("id", [""])[0]
                payload = json.dumps(lyrics(qs.get("title", [""])[0], qs.get("artist", [""])[0], ldur,
                                            lvid if re.fullmatch(r"[\w-]{6,20}", lvid) else "")).encode()
                self.send_response(200); self.send_header("Content-Type", "application/json")
            except Exception as e:
                payload = json.dumps({"error": str(e)}).encode()
                self.send_response(502); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers(); self.wfile.write(payload); return
        elif u.path == "/vox":
            # volumen de la voz (como "Sing" de Apple Music): mascara de instrumental de un bloque de ~12 s
            qs = parse_qs(u.query)
            vid = qs.get("id", [""])[0]
            try:
                b = int(qs.get("b", ["-1"])[0])
            except ValueError:
                b = -1
            if not re.fullmatch(r"[\w-]{6,20}", vid) or not 0 <= b < 400:
                self.send_response(400); self.send_header("Content-Length", "0"); self.end_headers(); return
            hd = {}
            try:
                data, nb = _vox().get(vid, b)
                code, hd = 200, {"Content-Type": "application/octet-stream", "X-Vox-Blocks": str(nb),
                                 "Cache-Control": "max-age=2592000, immutable"}
            except IndexError:
                code, data = 404, b""
            except TimeoutError:
                code, data, hd = 202, b"", {"Retry-After": "1"}
            except Exception as e:
                code, data, hd = 503, json.dumps({"error": str(e)[:200]}).encode(), {"Content-Type": "application/json", "Retry-After": "20"}
            self.send_response(code)
            for k, v in hd.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except Exception:
                pass
            return
        elif u.path == "/stream":
            # proxy de los bytes de audio (mismo origen) para decodificar con Web Audio (gapless real).
            # Cache en disco: repetida = lectura local; si no, se baja a disco reenviando por trozos
            vid = parse_qs(u.query).get("id", [""])[0]
            if not re.fullmatch(r"[\w-]{6,20}", vid):
                self.send_response(400); self.end_headers(); return
            if parse_qs(u.query).get("a", [""])[0] == "1":   # descarga offline: solo el audio
                cached = os.path.isfile(_audio_path(vid))
                if not cached:   # se baja en segundo plano; esta peticion espera como mucho ~25 s
                    st = _dl_bg_start(vid)
                    end = time.time() + 25
                    while not st["done"] and time.time() < end:
                        time.sleep(0.25)
                    if not st["done"]:
                        self.send_response(202)
                        self.send_header("Retry-After", "3")
                        self.send_header("X-Pending", "1")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    if st["err"] == "bot" or (not os.path.isfile(_audio_path(vid)) and time.time() < _BOT["until"]):
                        self.send_response(429)
                        self.send_header("Retry-After", str(max(60, int(_BOT["until"] - time.time()))))
                        self.send_header("X-Blocked", "bot")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    if not os.path.isfile(_audio_path(vid)):
                        self.send_response(502); self.send_header("Content-Length", "0"); self.end_headers()
                        return
                try:
                    data = audio_only(vid)
                except _BotBlocked:
                    self.send_response(429)
                    self.send_header("Retry-After", str(max(60, int(_BOT["until"] - time.time()))))
                    self.send_header("X-Blocked", "bot")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if not data and not os.path.isfile(_audio_path(vid)):   # no se pudo bajar: sin reintentar aqui
                    self.send_response(502); self.send_header("Content-Length", "0"); self.end_headers()
                    return
                if data:
                    self.send_response(200)
                    self.send_header("Content-Type", "audio/mp4")
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("X-Audio-Only", "1")
                    self.send_header("X-Cached", "1" if cached else "0")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    try:
                        self.wfile.write(data)
                    except Exception:
                        pass
                    return
            fp = _audio_path(vid)
            sent = [False]

            def start(ctype, clen):
                self.send_response(200)
                self.send_header("Content-Type", ctype or "audio/mp4")
                self.send_header("Cache-Control", "max-age=86400")
                if clen:
                    self.send_header("Content-Length", str(clen))
                self.end_headers()
                sent[0] = True
            try:
                with _id_lock("dl", vid):   # si la precarga ya la esta bajando, espera y sale de disco
                    if os.path.isfile(fp) and not _mp4_ok(fp):   # stub cacheado antes del fix: se re-baja
                        os.remove(fp)
                    if os.path.isfile(fp):
                        os.utime(fp)   # LRU: usada ahora
                        start("audio/mp4", os.path.getsize(fp))
                        with open(fp, "rb") as f:
                            while True:
                                chunk = f.read(262144)
                                if not chunk:
                                    break
                                self.wfile.write(chunk)
                    else:
                        audio_fetch(vid, start, self.wfile.write)
            except Exception:
                if not sent[0]:
                    try:
                        self.send_response(502); self.end_headers()
                    except Exception:
                        pass
            return
        elif u.path == "/viewcounts":
            payload = json.dumps(viewcounts(parse_qs(u.query).get("ids", [""])[0].split(","))).encode()
            self.send_response(200); self.send_header("Content-Type", "application/json")
        elif u.path == "/prewarm":
            prewarm([x for x in parse_qs(u.query).get("ids", [""])[0].split(",") if x])
            payload = b'{"ok": true}'
            self.send_response(200); self.send_header("Content-Type", "application/json")
        elif u.path == "/audio":
            aqs = parse_qs(u.query)
            vid = aqs.get("id", [""])[0]
            fresh = aqs.get("fresh", [""])[0] == "1"
            try:
                payload = json.dumps({"url": audio_url(vid, fresh)}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
            except Exception as e:
                payload = json.dumps({"error": str(e)}).encode()
                self.send_response(502)
                self.send_header("Content-Type", "application/json")
        elif u.path == "/salud":   # comprobacion ligera: la pantalla "sin conexion" y el aviso de la app
            payload = b'{"ok": true}'
            self.send_response(200); self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
        elif u.path == "/sw.js":   # service worker (raiz: alcance toda la app): pantalla propia si el servidor cae
            with open(os.path.join(BASE, "assets", "sw.js"), "rb") as f:
                payload = f.read()
            self.send_response(200); self.send_header("Content-Type", "text/javascript; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
        elif u.path.startswith("/assets/"):
            fp = os.path.normpath(os.path.join(BASE, u.path.lstrip("/")))
            if not fp.startswith(os.path.join(BASE, "assets") + os.sep) or not os.path.isfile(fp):  # evita path traversal
                self.send_response(404); self.end_headers(); return
            ctype = {".css": "text/css", ".woff2": "font/woff2", ".woff": "font/woff",
                     ".js": "text/javascript", ".png": "image/png", ".svg": "image/svg+xml",
                     ".json": "application/manifest+json", ".html": "text/html; charset=utf-8"}.get(
                         os.path.splitext(fp)[1], "application/octet-stream")
            with open(fp, "rb") as f:
                payload = f.read()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "max-age=604800")
        else:
            with open(os.path.join(BASE, "index.html"), "rb") as f:
                payload = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            if getattr(self, "_new_bid", ""):   # identidad del dispositivo para sesiones independientes
                self.send_header("Set-Cookie", "bid=%s; Path=/; Max-Age=63072000; SameSite=Lax" % self._new_bid)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _share_page(self, u):
        m = _SHARE_RE.fullmatch(u.path)
        target = "/?open=" + urllib.parse.quote(u.path if m else "/", safe="/")
        ua = self.headers.get("User-Agent", "")
        if not _BOT_RE.search(ua):   # una persona: directo a la app (pedira el login de Access si hace falta)
            self.send_response(302); self.send_header("Location", target)
            self.send_header("Cache-Control", "no-store"); self.send_header("Content-Length", "0"); self.end_headers()
            return
        md = share_meta(*m.groups()) if m else {"title": "", "desc": "", "img": "", "type": "website"}
        e = lambda x: html.escape(x or "", quote=True)
        title = md["title"] or "Wave"
        desc = md["desc"] or "Escúchalo en Wave"
        tags = [
            '<meta property="og:site_name" content="Wave">',
            '<meta property="og:type" content="%s">' % e(md["type"]),
            '<meta property="og:title" content="%s">' % e(title),
            '<meta property="og:description" content="%s">' % e(desc),
            '<meta property="og:url" content="%s">' % e("https://blyatt.stream" + u.path),
            '<meta name="twitter:card" content="summary_large_image">',
            '<meta name="twitter:title" content="%s">' % e(title),
            '<meta name="twitter:description" content="%s">' % e(desc),
        ]
        if md["img"]:
            tags += ['<meta property="og:image" content="%s">' % e(md["img"]),
                     '<meta property="og:image:alt" content="%s">' % e(title),
                     '<meta name="twitter:image" content="%s">' % e(md["img"])]
        page = ('<!doctype html><html lang="es"><head><meta charset="utf-8"><title>%s · Wave</title>'
                '<meta name="viewport" content="width=device-width, initial-scale=1">%s</head>'
                '<body style="background:#07090c;color:#f2f5f8;font-family:system-ui,sans-serif">'
                '<p><a href="%s" style="color:#8fd3ff">%s</a></p></body></html>'
                % (e(title), "".join(tags), e(target), e(title)))
        payload = page.encode("utf8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "public, max-age=3600")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers(); self.wfile.write(payload)

    def _setup_bid(self):
        _REQ.acct_hdr = ""
        m = re.search(r"(?:^|;\s*)bid=([0-9a-f]{16})", self.headers.get("Cookie") or "")
        self._new_bid = "" if m else os.urandom(8).hex()
        _REQ.bid = m.group(1) if m else self._new_bid

    def do_POST(self):
        self._setup_bid()
        u = urlparse(self.path)
        if u.path in ("/update/check", "/update/apply"):
            if not UPDATER:
                return self._json({"error": "Solo en la app de escritorio instalada"})
            if u.path == "/update/check":
                return self._json(UPDATER.check_async())
            if not UPDATER.status().get("ready"):
                return self._json({"error": "No hay ninguna actualización descargada"})
            threading.Timer(0.3, UPDATE_RESTART).start()   # primero la respuesta, luego cerrar la app
            return self._json({"ok": True})
        if u.path.startswith("/connect/"):
            return self._connect(u, "POST")
        if u.path.startswith("/kara/"):
            return self._kara(u, "POST")
        if u.path.startswith("/win/") or u.path == "/app/settings":
            # solo la propia app: una cabecera propia obliga a un preflight CORS que nadie aprueba (otra web
            # abierta en el navegador no puede cerrar la ventana ni activar el inicio automatico)
            if not WINCTL or self.headers.get("X-Blyatt") != "1":
                return self._json({"error": "Solo en la app de escritorio"}, 403)
            if u.path == "/app/settings":
                n = int(self.headers.get("Content-Length") or 0)
                try:
                    d = json.loads(self.rfile.read(min(n, 4096)).decode("utf-8", "replace") or "{}")
                except Exception:
                    d = {}
                try:
                    if isinstance(d.get("autostart"), bool) and AUTOSTART:
                        AUTOSTART(d["autostart"])
                    st = settings_set({k: v for k, v in d.items() if k != "autostart"})
                    return self._json({"autostart": AUTOSTART() if AUTOSTART else None, "settings": st,
                                       "cache": audio_cache(bool(d.get("clear_cache")))})
                except OSError as e:
                    return self._json({"error": "No se pudo cambiar: %s" % e})
            return self._json(WINCTL(u.path[5:]))
        if u.path == "/translate":
            n = int(self.headers.get("Content-Length") or 0)
            try:
                d = json.loads(self.rfile.read(min(n, 400000)).decode("utf-8", "replace") or "{}")
                return self._json(translate_lines(d.get("lines") or [], d.get("to") or "es"))
            except Exception as e:
                return self._json({"error": str(e)}, 502)
        if u.path.startswith("/party/"):
            return self._party(u, "POST")
        if u.path.startswith("/dj/"):
            return self._dj(u, "POST")
        if u.path == "/alexa":
            return self._alexa(u, "POST")
        if u.path == "/auth/alexa/code":   # desde la app (con Cloudflare Access): codigo para vincular Alexa
            src = _bid_file()
            if not SERVER_MODE or not os.path.isfile(src) or src == BROWSER_FILE:
                return self._json({"error": "Inicia sesión con Google en este dispositivo para conectar Alexa"})
            return self._json(_alexa().pair_new(src))
        if u.path == "/auth/headers":
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n).decode("utf-8", "replace")
            return self._json(auth_set_headers(raw))
        if u.path == "/auth/link/new":
            return self._json(link_new())
        if u.path == "/auth/link/push":
            n = int(self.headers.get("Content-Length") or 0)
            if n > 64 * 1024:
                return self._json({"error": "demasiado grande"}, 413)
            try:
                d = json.loads(self.rfile.read(n).decode("utf-8", "replace") or "{}")
            except Exception:
                d = {}
            return self._json(link_push(d))
        if u.path == "/auth/link/use":
            n = int(self.headers.get("Content-Length") or 0)
            if n > 1024:
                return self._json({"error": "demasiado grande"}, 413)
            try:
                d = json.loads(self.rfile.read(n).decode("utf-8", "replace") or "{}")
            except Exception:
                d = {}
            if self._new_bid:   # sin cookie bid el dispositivo no sabria que sesion es la suya
                return self._json({"error": "Recarga la página e inténtalo de nuevo"})
            return self._json(link_use(d.get("code")))
        if u.path == "/auth/cookie":
            # login nativo (app Capacitor): el WebView captura la cookie de music.youtube.com y la manda aqui
            n = int(self.headers.get("Content-Length") or 0)
            try:
                d = json.loads(self.rfile.read(n).decode("utf-8", "replace"))
                b = getattr(_REQ, "bid", "")
                tgt = _bid_path(b) if (SERVER_MODE and b) else BROWSER_FILE
                os.makedirs(AUTH_DIR, exist_ok=True)
                ok = save_browser_cookie(d.get("cookie") or "", d.get("ua") or None, target=tgt)
                if not ok:
                    try: os.remove(tgt)
                    except OSError: pass
                return self._json({"ok": bool(ok)} if ok else {"error": "YouTube no reconoce la sesión"})
            except Exception as e:
                return self._json({"error": str(e)[:120]}, 502)
        if u.path == "/plcover":
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n).decode("utf-8", "replace")
            try:
                d = json.loads(raw)
                head, b64 = (d.get("data") or "").split(",", 1)
                mime = head.split(":")[1].split(";")[0] if ":" in head else "image/jpeg"
                return self._json(pl_set_cover(d.get("id") or "", base64.b64decode(b64), mime))
            except Exception as e:
                return self._json({"error": str(e)}, 502)
        if u.path == "/implace":
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n).decode("utf-8", "replace")
            try:
                d = json.loads(raw)
                return self._json(imp_replace(d.get("id") or "", d.get("vids") or []))
            except Exception as e:
                return self._json({"error": str(e)}, 502)
        if u.path == "/impcsv":
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n).decode("utf-8", "replace")
            try:
                return self._json(import_csv(raw))
            except Exception as e:
                return self._json({"error": str(e)}, 502)
        self.send_response(404)
        self.end_headers()

    def log_message(self, *a):
        pass


# ThreadingHTTPServer: la extraccion con yt-dlp tarda; sin hilos una reproduccion bloquearia las busquedas.
def serve(port=8000):
    _spot_load()   # restaura el token de Spotify persistido (si sigue vivo)
    # host configurable: escritorio usa 127.0.0.1 (privado); en servidor BLYATT_HOST=0.0.0.0 lo expone
    host = os.environ.get("BLYATT_HOST", "127.0.0.1")

    def _warm():   # la 1a extraccion carga los extractores de yt-dlp (+~1s): que no la pague el usuario
        try:
            automix()   # el motor del Automix (numpy/scipy) cargado de antemano
        except Exception:
            pass
        try:
            _ydl_pool.put(YoutubeDL(dict(_YDL_OPTS)))
            _extract_with("jNQXAC9IVRw")
        except Exception:
            pass
        _audio_evict()
        if _session_files():   # con cuenta: solver JS listo para explicitas / itag 18 roto
            _jsc_warm()
    threading.Thread(target=_warm, daemon=True).start()
    return ThreadingHTTPServer((host, port), H)


if __name__ == "__main__":
    print("http://localhost:8000")
    serve().serve_forever()
