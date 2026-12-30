# -*- coding: utf-8 -*-
"""Resolución de servidores de streaming para AniLinux Terminal.

Replica el flujo de la app oficial de Kawaii Animes (versión de escritorio,
que es la que el servidor acepta sin prueba nativa):

  · Los enlaces nuevos del catálogo vienen como `kp2:<token>`: el token
    lleva el ID real barajado con una permutación derivada de
    HMAC-SHA256(clave del catálogo, "kawaii-link-v2:"+sal) — ver
    CompactCatalogCodec.decodeId / CompactCatalogLink.encode de la app
    oficial.  Aquí se decodifica en Python puro (solo stdlib).
  · La dirección de cada servidor viene como `kce1.<keyId>.server.<n>.embed.
    <nonce>.<ciphertext>`: AES-256-GCM con la misma clave y AAD
    "server:<n>:embed:v1"; al descifrar queda la URL real del servidor
    (p. ej. https://byseraguci.com/).  Los `kce1.decoy-*` que entrega el
    servidor sin las cabeceras de escritorio son señuelos aleatorios y
    nunca deben pisar enlaces buenos ya conocidos.
  · Los enlaces antiguos (planos) están revertidos: la página real es
    {servidor.embed}e/{link invertido}.
  · Delta/Byse (byseraguci.com): captcha PoW + atestación ECDSA P-256 +
    playback AES-256-GCM.
  · Épsilon/Lulu (luplaylu.com): página XUpload con JS empaquetado.
  · Gamma/VOE (brittanytotalunder.com y espejos): la página trae un
    `<script type="application/json">` ofuscado (rot13 + máscaras +
    base64 + desplazamiento) cuyo JSON lleva el campo `source` (m3u8).
  · Alpha/StreamWish (masukestin.com): página XUpload empaquetada.

Devuelve (url_directa, referer, cabeceras_extra) listos para mpv:
    mpv --referrer <referer> --user-agent <UA-iPhone> <url>

IMPORTANTE (probado contra el CDN): Delta/Gamma solo necesitan Referer +
UA-iPhone (más cabeceras pueden dar 403 en su nginx), pero el CDN de
Épsilon/Alpha (tnmr.org) rechaza el m3u8 sin Accept-Language; por eso las
cabeceras extra viajan por servidor y mpv las recibe con
--http-header-fields solo cuando hacen falta.
"""

import base64
import hashlib
import hmac
import json
import re
import secrets
import socket
import urllib.error
import urllib.parse
import urllib.request

from .aesgcm import gcm_decrypt
from .pow import PowTimeout, solve_pow

IOS_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) "
          "AppleWebKit/605.1.15 (KHTML like Gecko) "
          "Version/16.6 Mobile/15E148 Safari/604.1")
ACCEPT_HTML = ("text/html,application/xhtml+xml,application/xml;q=0.9,"
               "image/webp,*/*;q=0.8")
ACCEPT_JSON = "application/json"
ACCEPT_LANG = "es-419,es;q=0.9,en;q=0.8"

TIMEOUT = 15


class ResolveError(Exception):
    """No se pudo resolver el servidor (con mensaje amigable en español)."""


# ------------------------------------------------------------------ URL -- #
def origin_of(url):
    m = re.match(r"^(https?)://([^/?#]+)", url or "", re.I)
    if not m:
        return ""
    return m.group(1).lower() + "://" + m.group(2).lower()


def _hostname(url):
    """Hostname real de una URL (sin userinfo/puerto), en minusculas."""
    try:
        return (urllib.parse.urlparse(url or "").hostname or "").lower()
    except ValueError:
        return ""


def _host_is(host, domain):
    """True si host es exactamente el dominio o un subdominio suyo."""
    return host == domain or host.endswith("." + domain)


def embed_page_url(server_embed, link):
    """URL de la página de reproducción para enlaces antiguos (planos):
    embed + 'e/' + link invertido (los enlaces legacy van revertidos)."""
    link = (link or "").strip()
    if link.startswith("http"):
        return link
    embed = (server_embed or "").strip()
    if not embed:
        raise ResolveError("el servidor no tiene dirección configurada")
    if not embed.endswith("/"):
        embed += "/"
    return embed + "e/" + link[::-1]


# ------------------------------------------------- catálogo protegido -- #
# Clave de contenido del catálogo de producción, tal como la trae empaquetada
# la app oficial de escritorio (PackagedDesktopCatalogMaterial: tres bloques
# XOR de 32 bytes; aquí ya combinados).  Es la misma clave que usa el
# servidor para firmar los embeds `kce1.c2_…` y para barajar los `kp2:`.
CATALOG_KEY_ID = "c2_bd0ac0000a0fdb33f6d738a1"
CATALOG_KEY = bytes.fromhex(
    "96e1f549291ecd02a716ddfc370266c25bde000c86862e3cc7f588d2c8aae133")


def decode_kp2(value):
    """Decodifica un token `kp2:` al ID real (12 caracteres).

    Misma permutación que CompactCatalogCodec.decodeId de la app oficial:
    seed = primeros 4 bytes (big-endian) de
    HMAC-SHA256(CATALOG_KEY, "kawaii-link-v2:" + sal), donde sal son los
    caracteres en las posiciones 0, middle+1 y último del payload; luego
    swaps Fisher-Yates inversos, rotación y weave, y reverso final.
    Levanta ResolveError si el token no tiene la forma esperada."""
    value = (value or "").strip()
    if not value.startswith("kp2:") or len(value) < 7:
        raise ResolveError("enlace kp2 inválido")
    payload = value[4:]
    size = len(payload) - 3
    if size < 0:
        raise ResolveError("enlace kp2 inválido")
    middle = size // 2
    salt = payload[0] + payload[middle + 1] + payload[-1]
    if not all(c.isalnum() and ord(c) < 128 for c in salt):
        raise ResolveError("enlace kp2 inválido")
    mixed = list(payload[1:middle + 1] + payload[middle + 2:-1])
    digest = hmac.new(CATALOG_KEY, ("kawaii-link-v2:" + salt).encode(),
                      hashlib.sha256).digest()
    seed = int.from_bytes(digest[:4], "big")
    swaps = [0] * size
    state = seed or 2654435769
    for i in range(size - 1, 0, -1):
        state = (state ^ (state << 13)) & 0xFFFFFFFF
        state = (state ^ (state >> 17)) & 0xFFFFFFFF
        state = (state ^ (state << 5)) & 0xFFFFFFFF
        swaps[i] = state % (i + 1)
    for i in range(1, size):
        mixed[i], mixed[swaps[i]] = mixed[swaps[i]], mixed[i]
    if size == 0:
        return ""
    rotation = seed % size
    woven = (mixed[-rotation:] + mixed[:-rotation]) if rotation else mixed[:]
    out = [""] * size
    left, right = 0, size - 1
    for i, ch in enumerate(woven):
        if (i + seed) % 2 == 0:
            out[left] = ch
            left += 1
        else:
            out[right] = ch
            right -= 1
    return "".join(reversed(out))


def _b64u_decode(s):
    s = (s or "").strip().replace("-", "+").replace("_", "/")
    return base64.b64decode(s + "=" * (-len(s) % 4))


def decrypt_embed(embed):
    """Descifra un embed `kce1.<keyId>.server.<n>.embed.<nonce>.<ct>`
    (AES-256-GCM, AAD "server:<n>:embed:v1") y devuelve la URL real.
    Levanta ResolveError si no es un embed de producción descifrable
    (señuelo decoy-*, clave de staging desconocida, etc.)."""
    parts = (embed or "").strip().split(".")
    if len(parts) != 7 or parts[0] != "kce1" or parts[2] != "server" \
            or parts[4] != "embed":
        raise ResolveError("embed protegido inválido")
    if parts[1] != CATALOG_KEY_ID:
        raise ResolveError("embed protegido con otra clave")
    if not parts[3].isdigit():
        raise ResolveError("embed protegido inválido")
    try:
        nonce = _b64u_decode(parts[5])
        blob = _b64u_decode(parts[6])
    except Exception:
        raise ResolveError("embed protegido ilegible")
    if len(nonce) != 12 or len(blob) < 16:
        raise ResolveError("embed protegido inválido")
    aad = ("server:%s:embed:v1" % parts[3]).encode()
    try:
        plain = gcm_decrypt(CATALOG_KEY, nonce, blob[:-16], blob[-16:], aad)
    except ValueError:
        raise ResolveError("embed protegido inválido")
    url = plain.decode("utf-8", "replace").strip()
    if not url.startswith("http"):
        raise ResolveError("embed protegido inválido")
    return url


# ----------------------------------------------------------------- red -- #
def _http(url, headers, timeout=TIMEOUT):
    req = urllib.request.Request(url, headers=dict(headers))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise ResolveError("el archivo ya no existe (HTTP 404)")
        raise ResolveError(f"el servidor respondió HTTP {e.code}")
    except (urllib.error.URLError, socket.timeout, OSError) as e:
        raise ResolveError(f"sin conexión con el servidor ({e.__class__.__name__})")


# ------------------------------------------- desempaquetador Dean-Edwards -- #
# eval(function(p,a,c,k,e,d){...}("CODIFICADO",36,233,"a|b|...".split("|"),0,{}))
_RE_PACKED = re.compile(
    r"eval\(function\(p,a,c,k,e,[dj]?\)\{.*?\}\(\s*"
    r"'((?:\\.|[^'\\])+)'\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*"
    r"'((?:\\.|[^'\\])+)'\s*\.split",
    re.S)
_RE_PACKED_DQ = re.compile(
    r'eval\(function\(p,a,c,k,e,[dj]?\)\{.*?\}\(\s*'
    r'"((?:\\.|[^"\\])+)"\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*'
    r'"((?:\\.|[^"\\])+)"\s*\.split',
    re.S)


def _is_packed(text):
    return bool(_RE_PACKED.search(text) or _RE_PACKED_DQ.search(text))

_JS_ESCAPES = {"\\": "\\", "'": "'", '"': '"', "/": "/", "n": "\n",
               "r": "\r", "t": "\t", "b": "\b", "f": "\f"}


def _js_unescape(s):
    out, i = [], 0
    while i < len(s):
        c = s[i]
        if c == "\\" and i + 1 < len(s):
            n = s[i + 1]
            if n in _JS_ESCAPES:
                out.append(_JS_ESCAPES[n])
                i += 2
            elif n == "x" and i + 3 < len(s):
                try:
                    out.append(chr(int(s[i + 2:i + 4], 16)))
                except ValueError:
                    out.append("\\x")
                i += 4
            elif n == "u" and i + 5 < len(s):
                try:
                    out.append(chr(int(s[i + 2:i + 6], 16)))
                except ValueError:
                    out.append("\\u")
                i += 6
            else:
                out.append(n)
                i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _js_radix(n, base):
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    if base <= 10:
        return str(n)
    out = ""
    while n:
        out = digits[n % base] + out
        n //= base
    return out or "0"


def _js_unpack(body):
    m = _RE_PACKED.search(body) or _RE_PACKED_DQ.search(body)
    if not m:
        return None
    payload = _js_unescape(m.group(1))
    a, c = int(m.group(2)), int(m.group(3))
    words = _js_unescape(m.group(4)).split("|")
    # límites JS de boundary (\\w ASCII); reemplazo descendente como en JS
    for idx in range(c - 1, -1, -1):
        if idx >= len(words) or not words[idx]:
            continue
        word = _js_radix(idx, a)
        p = (r"(?<![0-9A-Za-z_$])" + re.escape(word) +
             r"(?![0-9A-Za-z_$])")
        payload = re.sub(p, lambda _m, t=words[idx]: t, payload)
    return payload


# ------------------------------------------------------- patrones de lk4 -- #
_RE_FILE_ANYQ = re.compile(r'file."(.*?m3u8.*?)"')          # genérico de la app
_RE_FILE_DIRECT = re.compile(r'file:"(https://.*?\.m3u8[^"]*)"')
_RE_SCRIPT = re.compile(r"<script[^>]*>(.*?)</script>", re.S | re.I)
_RE_SRC_ANY = re.compile(r'"file"\s*:\s*"([^"]*?\.m3u8[^"]*)"')
_DEAD_HINTS = ("file is no longer", "file not found", "no such file",
               "archivo no encontrado", "file was deleted")


def _find_m3u8(text):
    # Primero la URL directa y validada; el patrón genérico (que acepta
    # cualquier cosa con m3u8) queda como último recurso acotado.
    m = _RE_FILE_DIRECT.search(text)
    if m:
        return m.group(1)
    m = _RE_SRC_ANY.search(text)
    if m:
        return m.group(1)
    m = _RE_FILE_ANYQ.search(text)
    if m:
        u = m.group(1).strip()
        if "m3u8" in u and u.startswith("http"):
            return u
    return None


def resolve_lulu(page_url):
    """XUpload/LuluStream: página /e/{id} con JS empaquetado (patrones lk4)."""
    html = _http(page_url, {
        "User-Agent": IOS_UA,
        "Accept": ACCEPT_HTML,
        "Accept-Language": ACCEPT_LANG,
        "Upgrade-Insecure-Requests": "1",
    })
    low = html.lower()
    if "maintenance mode" in low:
        raise ResolveError("el servidor está en mantenimiento temporal")
    for hint in _DEAD_HINTS:
        if hint in low:
            raise ResolveError("el archivo ya no está disponible en el servidor")

    # primero por script: empaquetado → desempaquetar y desnormalizado (lk4)
    for sb in _RE_SCRIPT.finditer(html):
        t = sb.group(1).strip()
        if not t:
            continue
        if _is_packed(t) or t.startswith("eval"):
            try:
                unpacked = _js_unpack(t)
            except Exception:
                unpacked = None
            if unpacked:
                u = _find_m3u8(unpacked)
                if u:
                    return u, page_url, {"Accept-Language": ACCEPT_LANG}
        u = _find_m3u8(t)
        if u:
            return u, page_url, {"Accept-Language": ACCEPT_LANG}

    # última red de seguridad: página entera
    u = _find_m3u8(html)
    if u:
        return u, page_url, {"Accept-Language": ACCEPT_LANG}
    u = re.search(r'(https?://[^"\']{10,}?\.m3u8[^"\']*)', html)
    if u:
        return u.group(1), page_url, {"Accept-Language": ACCEPT_LANG}
    raise ResolveError("no se encontró el enlace del vídeo en la página")


# ----------------------------------------------------------------- Byse -- #
def _b64u(s):
    s = (s or "").strip().replace("-", "+").replace("_", "/")
    if not s:
        return b""
    return base64.b64decode(s + "=" * (-len(s) % 4))


def _byse_decrypt_playback(pb):
    """Descifra el bloque `playback` AES-256-GCM de Byse."""
    iv_s, payload_s = pb.get("iv"), pb.get("payload")
    parts = pb.get("key_parts") or []
    if not iv_s or not payload_s or not parts:
        raise ResolveError("el API no entregó datos de reproducción")
    try:
        iv = _b64u(iv_s)
        blob = _b64u(payload_s)
    except Exception:
        raise ResolveError("datos de reproducción ilegibles")

    def _key_from(sel):
        key = b""
        try:
            for s in sel:
                key += _b64u(s)
        except Exception:
            return None   # parte no textual / base64 invalido: candidata inutil
        return key if len(key) in (16, 24, 32) else None

    # rotación por versión (yl2): parts[ver-1] + parts[30-ver]; fuera de rango
    # o sin versión → todas las partes concatenadas
    candidates = []
    v_raw = str(pb.get("version") or "").strip()
    if v_raw.isdigit():
        v = int(v_raw)
        if 1 <= v < 21 and len(parts) > v - 1 and len(parts) > 30 - v:
            candidates.append([parts[v - 1], parts[30 - v]])
    candidates.append(parts)

    plain = None
    for sel in candidates:
        key = _key_from(sel)
        if key is None or len(blob) < 16:
            continue
        try:
            plain = gcm_decrypt(key, iv, blob[:-16], blob[-16:])
        except ValueError:
            plain = None
        if plain is not None:
            break
    if plain is None:
        raise ResolveError("no se pudo descifrar el vídeo (clave caducada)")

    try:
        raw = plain.decode("utf-8", "replace").lstrip("\ufeff")
        return json.loads(raw)
    except ValueError:
        raise ResolveError("el descifrado devolvió datos inesperados")


# Atestación de dispositivo de Byse: el reproductor web genera una clave
# ECDSA P-256 en el navegador, firma el nonce del reto y envía la clave
# pública (JWK) junto a datos del cliente.  El servidor devuelve un token
# que luego viaja como `fingerprint` en captcha/playback.  Se implementa en
# Python puro (las curvas P-256 y la firma ECDSA son sencillas).
_BYSE_ACCESS_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/142.0.0.0 Safari/537.36")
_P256_P = 0xffffffff00000001000000000000000000000000ffffffffffffffffffffffff
_P256_A = _P256_P - 3
_P256_G = (
    0x6b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296,
    0x4fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5,
)
_P256_N = 0xffffffff00000000ffffffffffffffffbce6faada7179e84f3b9cac2fc632551


def _p256_add(p1, p2):
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1
    x2, y2 = p2
    if x1 == x2 and (y1 + y2) % _P256_P == 0:
        return None
    if p1 == p2:
        lam = (3 * x1 * x1 + _P256_A) * pow(2 * y1, -1, _P256_P) % _P256_P
    else:
        lam = (y2 - y1) * pow(x2 - x1, -1, _P256_P) % _P256_P
    x3 = (lam * lam - x1 - x2) % _P256_P
    y3 = (lam * (x1 - x3) - y1) % _P256_P
    return x3, y3


def _p256_mul(k, point=_P256_G):
    result = None
    addend = point
    while k:
        if k & 1:
            result = _p256_add(result, addend)
        addend = _p256_add(addend, addend)
        k >>= 1
    return result


def _b64u_encode(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _byse_keypair():
    private = secrets.randbelow(_P256_N - 1) + 1
    x, y = _p256_mul(private)
    jwk = {
        "kty": "EC",
        "crv": "P-256",
        "x": _b64u_encode(x.to_bytes(32, "big")),
        "y": _b64u_encode(y.to_bytes(32, "big")),
    }
    return private, jwk


def _byse_sign(private, message):
    """Firma ECDSA P-256 (SHA-256) en formato crudo r||s, como WebCrypto."""
    digest = int.from_bytes(hashlib.sha256(message).digest(), "big")
    while True:
        k = secrets.randbelow(_P256_N - 1) + 1
        r = _p256_mul(k)[0] % _P256_N
        if not r:
            continue
        s = pow(k, -1, _P256_N) * (digest + r * private) % _P256_N
        if not s:
            continue
        if s > _P256_N // 2:
            s = _P256_N - s
        return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def _byse_client():
    ua = _BYSE_ACCESS_UA

    def digest(text):
        return _b64u_encode(hashlib.sha256(text.encode("utf-8")).digest())

    return {
        "user_agent": ua,
        "architecture": "x86",
        "bitness": "64",
        "platform": "Linux",
        "platform_version": "",
        "model": "",
        "ua_full_version": "142.0.0.0",
        "brand_full_versions": [
            {"brand": "Chromium", "version": "142.0.0.0"},
            {"brand": "Google Chrome", "version": "142.0.0.0"},
            {"brand": "Not_A Brand", "version": "24.0.0.0"},
        ],
        "pixel_ratio": 1,
        "screen_width": 1920,
        "screen_height": 1080,
        "color_depth": 24,
        "languages": ["es-ES", "es", "en"],
        "timezone": "Europe/Madrid",
        "hardware_concurrency": 8,
        "device_memory": 8,
        "touch_points": 0,
        "webgl_vendor": "Google Inc. (Intel)",
        "webgl_renderer": (
            "ANGLE (Intel, Mesa Intel(R) UHD Graphics 620 (KBL GT2), "
            "OpenGL 4.6 (Core Profile) Mesa 24.0.5)"),
        "canvas_hash": digest("byse-access-canvas"),
        "audio_hash": digest("byse-access-audio"),
        "webgl_params_hash": digest("byse-access-webgl"),
        "fonts_hash": digest("Arial,DejaVu Sans,Liberation Sans"),
        "codecs_hash": digest("v:video/mp4=true|a:audio/mpeg=maybe"),
        "media_devices": "ai1ao1vi0",
        "pointer_type": "mouse",
        "extra": {
            "vendor": "Google Inc.",
            "appVersion": ua.split(") ", 1)[-1],
        },
    }


def resolve_byse(page_url):
    """Byse (Delta): captcha PoW + atestación de dispositivo + playback cifrado.

    Flujo del reproductor web:
      GET  /api/videos/{id}/embed/settings
      POST /api/videos/access/challenge           -> challenge_id, nonce
      firmar nonce con ECDSA P-256 y POST /api/videos/access/attest
      POST /api/videos/{id}/embed/captcha         -> nonce, dificultad, token
      resolver nonce con el hash del reproductor (pow.py)
      POST /api/videos/{id}/embed/captcha/verify  -> token de captcha
      POST /api/videos/{id}/embed/playback        con fingerprint y
                                                  X-Captcha-Token
      descifrar `playback` (AES-256-GCM, key_parts rotados por versión)
    """
    origin = origin_of(page_url)
    if not origin:
        raise ResolveError("URL de página inválida")
    # Solo el último segmento del path (sin query/fragmento pegados)
    video_id = urllib.parse.urlparse(page_url).path.rstrip("/").rsplit("/", 1)[-1]
    if not video_id:
        raise ResolveError("URL de página inválida")
    api_base = origin + "/api/videos/" + urllib.parse.quote(video_id, safe="")
    headers = {
        "User-Agent": _BYSE_ACCESS_UA,
        # Debe ser */*: el nginx de Byse devuelve 403 si Accept incluye JSON.
        "Accept": "*/*",
        "Accept-Language": ACCEPT_LANG,
        "Referer": page_url,
        "Origin": origin,
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }

    def send(url, payload=None, extra=None, method=None):
        h = dict(headers)
        if extra:
            h.update(extra)
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            h["Content-Type"] = "application/json"
        method = method or ("POST" if payload is not None else "GET")
        req = urllib.request.Request(url, data=data, headers=h,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                status = r.status
                raw = r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            status = e.code
            try:
                raw = e.read().decode("utf-8", "replace")
            except Exception:
                raw = ""
        except (urllib.error.URLError, socket.timeout, OSError) as e:
            raise ResolveError(
                f"sin conexión con el servidor ({e.__class__.__name__})")
        try:
            obj = json.loads(raw) if raw else {}
        except ValueError:
            obj = {}
        return status, obj

    def api(path, payload=None, extra=None):
        return send(api_base + path, payload, extra)

    def fail_status(status, obj=None, what="el servidor"):
        if (isinstance(obj, dict) and
                obj.get("error") == "automated access blocked"):
            raise ResolveError("el servidor bloqueó el acceso automatizado")
        if status in (404, 410):
            raise ResolveError("el archivo ya no está disponible (HTTP %s)" %
                               status)
        if status == 429:
            raise ResolveError("el servidor está limitando las peticiones; "
                               "intenta de nuevo en unos segundos")
        if status == 428:
            raise ResolveError("el servidor exige una verificación "
                               "anti-bots adicional")
        raise ResolveError(f"{what} respondió HTTP {status}")

    status, settings = api("/embed/settings")
    if status != 200:
        fail_status(status, settings)
    if isinstance(settings, dict) and settings.get("premium_only"):
        raise ResolveError("el vídeo requiere una cuenta premium en Delta")

    def attest_fingerprint():
        status, ch = send(origin + "/api/videos/access/challenge",
                          method="POST")
        if status in (404, 405):
            # Servidor antiguo sin atestación de dispositivo.
            return None
        if status != 200:
            fail_status(status, ch)
        challenge_id = ch.get("challenge_id")
        nonce = ch.get("nonce")
        if not challenge_id or not nonce:
            raise ResolveError("el servidor no entregó el reto de "
                               "verificación del dispositivo")
        private, public_jwk = _byse_keypair()
        signature = _byse_sign(private, str(nonce).encode("utf-8"))
        payload = {
            "purpose": "watch",
            "viewer_id": "",
            "device_id": "",
            "challenge_id": challenge_id,
            "nonce": nonce,
            "signature": _b64u_encode(signature),
            "public_key": public_jwk,
            "client": _byse_client(),
            "storage": {},
            "attributes": {"entropy": "high"},
        }
        status, att = send(origin + "/api/videos/access/attest", payload)
        if status != 200:
            fail_status(status, att)
        token = att.get("token") if isinstance(att, dict) else None
        if not token:
            raise ResolveError("el servidor no pudo verificar el dispositivo "
                               "de reproducción")
        return {
            "token": token,
            "viewer_id": att.get("viewer_id") or "",
            "device_id": att.get("device_id") or "",
            "confidence": att.get("confidence", 0.5),
        }

    def captcha_token(fingerprint):
        body = {"fingerprint": fingerprint} if fingerprint else {}
        status, ch = api("/embed/captcha", body)
        if status != 200:
            fail_status(status, ch)
        nonce = ch.get("pow_nonce")
        pow_token = ch.get("pow_token")
        if not nonce or not pow_token:
            raise ResolveError("el servidor no entregó el desafío anti-bots")
        if ch.get("picture") is True:
            raise ResolveError("el servidor exige un captcha de imagen "
                               "no soportado")
        try:
            difficulty = int(ch.get("pow_difficulty") or 0)
        except (TypeError, ValueError):
            difficulty = 0
        try:
            solution = solve_pow(nonce, difficulty, timeout=20.0)
        except PowTimeout as e:
            raise ResolveError(str(e) or "tiempo agotado resolviendo la "
                               "verificación")
        verify_body = {
            "pow_token": pow_token,
            "solution": str(solution),
        }
        if fingerprint:
            verify_body["fingerprint"] = fingerprint
        status, ver = api("/embed/captcha/verify", verify_body)
        if status != 200:
            fail_status(status, ver)
        token = ver.get("token")
        if ver.get("status") != "ok" or not token:
            reason = ver.get("reason") or ver.get("error") or ""
            if reason == "pow_failed":
                raise ResolveError("el servidor rechazó la prueba "
                                   "anti-bots (pow_failed)")
            raise ResolveError("el servidor rechazó la verificación "
                               "anti-bots")
        return token

    fingerprint = attest_fingerprint()
    token = (captcha_token(fingerprint)
             if settings.get("captcha_required", True) else None)

    def playback(tok, fp):
        body = {"fingerprint": fp} if fp else {"fingerprint": {}}
        extra = {"X-Captcha-Token": tok} if tok else None
        return api("/embed/playback", body, extra)

    status, data = playback(token, fingerprint)
    if status == 428 and token is None:
        # Aunque settings diga que no hace falta, el playback puede exigirlo.
        token = captcha_token(fingerprint)
        status, data = playback(token, fingerprint)
    if status != 200:
        fail_status(status, data)

    pb = data.get("playback") if isinstance(data, dict) else None
    if not isinstance(pb, dict):
        raise ResolveError("el API no entregó datos de reproducción")
    info = _byse_decrypt_playback(pb)
    try:
        sources = info.get("sources") or []
        url = ""
        for src in sources:
            if isinstance(src, dict) and src.get("url"):
                url = src["url"]
                break
    except (AttributeError, TypeError):
        url = ""
    if not url:
        raise ResolveError("la fuente del vídeo no está disponible")
    # El CDN de Delta rechaza el UA de iPhone (404 en el m3u8); mpv debe
    # usar el mismo navegador de escritorio que la atestación.
    return url, origin + "/", {"User-Agent": _BYSE_ACCESS_UA}


# ----------------------------------------------------------------- VOE -- #
# Gamma (VOE): la página final trae un <script type="application/json"> con
# un array cuyo primer elemento es la configuración ofuscada; también puede
# traer `var sources = {...}` con "hls" en base64 o un `MKGMa="..."`.
# Portado de VoeSXExtractor de la app oficial.
_VOE_MASKS = ("@$", "^^", "~@", "%?", "*~", "!!", "#&")
_RE_VOE_SOURCES = re.compile(r"var\s+sources\s*=\s*(\{.*?\})\s*;", re.S)
_RE_VOE_JSONSCRIPT = re.compile(
    r'<script[^>]*type="application/json"[^>]*>(.*?)</script>', re.S | re.I)
_RE_VOE_MKGMA = re.compile(r'MKGMa="([^"]+)"')
_RE_VOE_VAR_SOURCE = re.compile(r"var\s+source\s*=\s*'(https?://[^']+)'")
_RE_JS_REDIRECT = re.compile(
    r"(?:window\.)?location\.href\s*=\s*'(https?://[^']+)'")
_RE_M3U8_URL = re.compile(r"https?://[^\s\"']+\.m3u8[^\s\"']*")


def _voe_b64decode(s):
    try:
        return base64.b64decode(
            (s or "") + "=" * (-len(s or "") % 4)).decode("utf-8", "replace")
    except Exception:
        return ""


def _voe_rot13(s):
    out = []
    for c in s:
        if "A" <= c <= "Z":
            out.append(chr((ord(c) - 65 + 13) % 26 + 65))
        elif "a" <= c <= "z":
            out.append(chr((ord(c) - 97 + 13) % 26 + 97))
        else:
            out.append(c)
    return "".join(out)


def _voe_shift3(s):
    return "".join(chr(ord(c) - 3) for c in s)


def _voe_decode_config(obfuscated, use_masks=True):
    """rot13 → máscaras a '_' → fuera '_' → base64 → -3 → reverso → base64."""
    s = _voe_rot13((obfuscated or "").strip())
    if use_masks:
        for mask in _VOE_MASKS:
            s = s.replace(mask, "_")
    s = s.replace("_", "")
    s = _voe_b64decode(s)
    s = _voe_shift3(s)
    s = s[::-1]
    return _voe_b64decode(s)


def _voe_source_from_config(text):
    try:
        obj = json.loads(text)
    except ValueError:
        return None
    if isinstance(obj, list):
        obj = obj[0] if obj else None
    if isinstance(obj, dict):
        src = obj.get("source")
        if isinstance(src, str) and src.startswith("http"):
            return src
    return None


def resolve_voe(page_url):
    """Gamma/VOE: sigue redirects HTTP y de JS entre espejos, y extrae el
    m3u8 de la configuración ofuscada de la página."""
    url = page_url
    html = ""
    for _ in range(4):
        html = _http(url, {
            "User-Agent": IOS_UA,
            "Accept": ACCEPT_HTML,
            "Accept-Language": ACCEPT_LANG,
            "Upgrade-Insecure-Requests": "1",
        })
        # 1) var sources = {"hls": "<base64 o url>", ...};
        m = _RE_VOE_SOURCES.search(html)
        if m:
            try:
                hls = json.loads(m.group(1)).get("hls") or ""
            except ValueError:
                hls = ""
            if hls:
                decoded = _voe_b64decode(hls) if not hls.startswith("http") \
                    else hls
                if _RE_M3U8_URL.search(decoded):
                    return decoded, url, {}
                if _RE_M3U8_URL.search(hls):
                    return hls, url, {}
        # 2) <script type="application/json"> ofuscado
        m = _RE_VOE_JSONSCRIPT.search(html)
        if m:
            raw = m.group(1).strip()
            try:
                arr = json.loads(raw)
                obf = arr[0] if isinstance(arr, list) and arr else raw
            except ValueError:
                obf = raw
            if isinstance(obf, str) and obf.strip():
                src = _voe_source_from_config(
                    _voe_decode_config(obf, use_masks=True))
                if src:
                    return src, url, {}
        # 3) var source = '...' (descartando el vídeo de prueba)
        m = _RE_VOE_VAR_SOURCE.search(html)
        if m and "test-videos.co.uk" not in m.group(1):
            return m.group(1), url, {}
        # 4) MKGMa="..." dentro de cualquier script
        for sb in _RE_SCRIPT.finditer(html):
            mm = _RE_VOE_MKGMA.search(sb.group(1))
            if mm:
                src = _voe_source_from_config(
                    _voe_decode_config(mm.group(1), use_masks=False))
                if src:
                    return src, url, {}
        # Sin fuente: ¿la página redirige por JS a otro espejo /e/...?
        mm = _RE_JS_REDIRECT.search(html)
        if mm and "/e/" in mm.group(1):
            url = mm.group(1)
            continue
        break
    raise ResolveError("no se encontró el enlace del vídeo en la página")


# --------------------------------------------------------------- despacho -- #
_HOST_MAP = (
    (("luluvdoo.com", "lulustream.com", "luplaylu.com", "luluvdo.com",
      "lulu.st", "lplaygo.com"),
     resolve_lulu, "Epsilon"),
    (("byseraguci.com",), resolve_byse, "Delta"),
    (("masukestin.com",), resolve_lulu, "Alpha"),
    # Espejos VOE de Gamma: dominios «worker» que rotan entre entregas del
    # catálogo; la web oficial de VOE redirige unos a otros.
    (("brittanytotalunder.com", "allisonargueworker.com",
      "caseyseemavoid.com", "juliaeachsomeone.com", "johnfullwonder.com"),
     resolve_voe, "Gamma"),
)

# Extractor por nombre de servidor (como hace la app oficial): manda sobre
# el host, porque los dominios de Gamma/Épsilon rotan entre espejos.
_BY_SERVER = {
    "delta": resolve_byse,
    "epsilon": resolve_lulu,
    "alpha": resolve_lulu,      # StreamWish: misma familia XUpload que Lulu
    "gamma": resolve_voe,
}

# Dominios señuelo que la v4 API entrega en `em` y que NO existen en DNS
# público (verificados el 2026-11-02): el verdadero de cada servidor es el
# canónico de abajo (todos ellos vivos y respondiendo).
# luluvdoo.com se incluye porque dejó de resolver en DNS (2026-12-15);
# su página sigue viva en lulustream.com (redirige a luplaylu.com).
_POISON_HOSTS = ("byseragci.com", "biseraguci.com", "luluvdoq.com",
                 "masukestn.com", "disabled.invalid", "luluvdoo.com")

# Servidor (por nombre) → dominio real de la página de reproducción.
# Valores descifrados de los embeds `kce1.c2_…` actuales
# (brittanytotalunder.com / byseraguci.com / luplaylu.com / masukestin.com);
# los espejos antiguos siguen funcionando vía redirect.
CANONICAL_EMBEDS = {
    "delta": "https://byseraguci.com/",
    "epsilon": "https://luplaylu.com/",
    "alpha": "https://masukestin.com/",
    "gamma": "https://brittanytotalunder.com/",
}


def _is_kce1_decoy(embed):
    parts = (embed or "").strip().split(".")
    return len(parts) > 1 and parts[0] == "kce1" and "decoy" in parts[1]


def canonical_embed(server_name, embed):
    """Devuelve el dominio confiable para ese servidor.

    Un embed `kce1.…` de producción (no señuelo) se conserva tal cual:
    su dominio real sale al descifrarlo (ver decrypt_embed).  Si `embed`
    apunta a un dominio señuelo (o no es una URL útil) y el nombre del
    servidor es conocido, se sustituye por el canónico.  Para servidores
    desconocidos se respeta el embed solo si es una URL."""
    embed = (embed or "").strip()
    if embed.startswith("kce1.") and not _is_kce1_decoy(embed):
        return embed
    host = _hostname(embed)
    usable = bool(host) and not any(_host_is(host, h) for h in _POISON_HOSTS)
    key = (server_name or "").strip().lower()
    if key in CANONICAL_EMBEDS:
        if not usable:
            return CANONICAL_EMBEDS[key]
        return embed or ""
    # servidor desconocido: solo vale si embed es una URL real no señuelo
    return embed if usable and embed else ""


def resolve_embed(player):
    """URL real del servidor: descifra el embed `kce1.` si hace falta y,
    si no se puede (señuelo, clave de staging…), cae al dominio canónico
    por nombre de servidor."""
    embed = (player.get("embed") or "").strip()
    if embed.startswith("kce1.") and not _is_kce1_decoy(embed):
        try:
            return decrypt_embed(embed)
        except ResolveError:
            key = (player.get("server_name") or "").strip().lower()
            return CANONICAL_EMBEDS.get(key, "")
    return canonical_embed(player.get("server_name"), embed)


def page_url_for(player):
    """Página de reproducción de un player (para descargas y similares):
    decodifica el `kp2:` si lo hay; con enlaces planos revierte el enlace
    como siempre.  "" si no se puede construir."""
    link = (player.get("link") or "").strip()
    if not link or link.startswith("kce1."):
        return ""
    try:
        embed = resolve_embed(player)
        if link.startswith("kp2:"):
            if not embed:
                return ""
            return embed.rstrip("/") + "/e/" + decode_kp2(link)
        return embed_page_url(embed, link)
    except ResolveError:
        return ""


def resolve(player):
    """Resuelva un player del catálogo → (url_m3u8, referer).

    player: fila de players_for_episode (necesita `embed`, `link` y
    puede traer `server_name`).
    """
    link = (player.get("link") or "").strip()
    if not link:
        raise ResolveError("el servidor no entregó enlace")

    if link.startswith("kce1."):
        # Un enlace de player `kce1.…` solo llega como señuelo
        # (kce1.decoy-*.player.…): el enlace real de reproducción es el
        # `kp2:` que entrega el sync con cabeceras de escritorio.
        raise ResolveError("este enlace viene protegido (kce1) sin el "
                           "token kp2 real; prueba otro servidor del "
                           "episodio")

    embed = resolve_embed(player)
    if link.startswith("kp2:"):
        # Token del catálogo de producción: se decodifica con la clave
        # empaquetada de la app oficial y el ID va directo (sin revertir).
        page = embed.rstrip("/") + "/e/" + decode_kp2(link) if embed else ""
        if not page:
            raise ResolveError("el servidor no tiene dirección configurada")
    else:
        # Enlace plano antiguo: va revertido (como siempre).
        page = embed_page_url(embed, link)

    # Extractor por nombre de servidor primero (los dominios rotan);
    # luego por host de la página ya construida.
    fn = _BY_SERVER.get((player.get("server_name") or "").strip().lower())
    if fn is not None:
        return fn(page)
    host = _hostname(page)
    for domains, fn, _label in _HOST_MAP:
        # Igualdad exacta/subdominio: nada de substring sobre el origen
        # (userinfo "byseraguci.com@evil.com" clasificaria como Byse).
        if any(_host_is(host, d) for d in domains):
            return fn(page)
    raise ResolveError("servidor sin soporte de reproducción (" +
                       (host or "host desconocido") + ")")


def try_resolve(player, timeout=TIMEOUT):
    """resolve() con tiempo tope — para iterar varios servidores."""
    import threading
    box = {}

    def work():
        try:
            box["ok"] = resolve(player)
        except ResolveError as e:
            box["err"] = str(e)
        except Exception as e:  # red inesperada, etc.
            box["err"] = f"error inesperado ({e.__class__.__name__})"

    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        return None, f"time out tras {timeout}s"
    if "ok" in box:
        return box["ok"], None
    return None, box.get("err", "fallo desconocido")
