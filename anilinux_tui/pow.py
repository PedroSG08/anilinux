# -*- coding: utf-8 -*-
"""Prueba de trabajo (PoW) del reproductor de Byse/Delta.

El servidor de Delta pide, antes de entregar la configuración de
reproducción, resolver un PoW: encontrar un entero ``s`` tal que

    hash(nonce + ":" + str(s))

tenga al menos ``dificultad`` bits cero a la izquierda.  El hash no es
SHA-256 (aunque el API lo anuncie así): es el mismo que usa el reproductor
web de Byse (``gr`` de pow-*.js): estado de 4 palabras, permutación tipo
ChaCha y 8 palabras de salida.

Se resuelve con un pequeño ayudante en C compilado bajo demanda (mucho
más rápido: ~100 000 hashes/s) y, si no hay compilador disponible, con el
mismo algoritmo en Python puro repartido entre varios procesos (fork).
Solo se usa la biblioteca estándar de Python.
"""

import ctypes
import hashlib
import os
import select
import shutil
import signal
import subprocess
import tempfile
import threading
import time

MASK = 0xFFFFFFFF
_IV = (1779033703, 3144134277, 1013904242, 2773480762)


class PowTimeout(Exception):
    """No se encontró solución del PoW dentro del plazo."""


# ------------------------------------------------------------------ Python -- #
def _rotl(x, n):
    x &= MASK
    return ((x << n) | (x >> (32 - n))) & MASK


def _ye(e):
    e0, e1, e2, e3 = e
    e0 = (e0 + e1) & MASK
    e3 = _rotl(e3 ^ e0, 16)
    e2 = (e2 + e3) & MASK
    e1 = _rotl(e1 ^ e2, 12)
    e0 = (e0 + e1) & MASK
    e3 = _rotl(e3 ^ e0, 8)
    e2 = (e2 + e3) & MASK
    e1 = _rotl(e1 ^ e2, 7)
    return [e0, e1, e2, e3]


def gr(message):
    """Hash de 8 palabras de 32 bits (mismo que ``gr()`` de Byse)."""
    e0, e1, e2, e3 = _IV
    for b in message:
        e0 = _rotl((e0 + b) & MASK, 7)
        e0 = (e0 + e1) & MASK
        e3 = _rotl(e3 ^ e0, 16)
        e2 = (e2 + e3) & MASK
        e1 = _rotl(e1 ^ e2, 12)
        e0 = (e0 + e1) & MASK
        e3 = _rotl(e3 ^ e0, 8)
        e2 = (e2 + e3) & MASK
        e1 = _rotl(e1 ^ e2, 7)
    for _ in range(8):
        e0 = (e0 + e1) & MASK
        e3 = _rotl(e3 ^ e0, 16)
        e2 = (e2 + e3) & MASK
        e1 = _rotl(e1 ^ e2, 12)
        e0 = (e0 + e1) & MASK
        e3 = _rotl(e3 ^ e0, 8)
        e2 = (e2 + e3) & MASK
        e1 = _rotl(e1 ^ e2, 7)
    r = [0] * 512
    for i in range(512):
        e0 = (e0 + e1) & MASK
        e3 = _rotl(e3 ^ e0, 16)
        e2 = (e2 + e3) & MASK
        e1 = _rotl(e1 ^ e2, 12)
        e0 = (e0 + e1) & MASK
        e3 = _rotl(e3 ^ e0, 8)
        e2 = (e2 + e3) & MASK
        e1 = _rotl(e1 ^ e2, 7)
        r[i] = e0 ^ e2
    for _ in range(2):
        for s in range(512):
            a = r[s] & 511
            c = (r[s] + r[a]) & MASK
            c = _rotl(c, 13)
            c = (c ^ ((r[(s + 1) & 511] * 2654435761) & MASK)) & MASK
            r[s] = c
            e0 = (e0 ^ c) & MASK
            e0 = (e0 + e1) & MASK
            e3 = _rotl(e3 ^ e0, 16)
            e2 = (e2 + e3) & MASK
            e1 = _rotl(e1 ^ e2, 12)
            e0 = (e0 + e1) & MASK
            e3 = _rotl(e3 ^ e0, 8)
            e2 = (e2 + e3) & MASK
            e1 = _rotl(e1 ^ e2, 7)
    out = [0] * 8
    for i in range(8):
        e0 = (e0 + e1) & MASK
        e3 = _rotl(e3 ^ e0, 16)
        e2 = (e2 + e3) & MASK
        e1 = _rotl(e1 ^ e2, 12)
        e0 = (e0 + e1) & MASK
        e3 = _rotl(e3 ^ e0, 8)
        e2 = (e2 + e3) & MASK
        e1 = _rotl(e1 ^ e2, 7)
        s = e0
        base = i * 64
        for c in range(64):
            d = r[base + c]
            s = (s + d) & MASK
            s = _rotl(s, 5)
            s = (s ^ ((d * 2246822519) & MASK)) & MASK
        out[i] = (s ^ e2) & MASK
    return out


def leading_zero_bits(words):
    total = 0
    for w in words:
        if w == 0:
            total += 32
        else:
            return total + (32 - w.bit_length())
    return total


def _pow_hash_ok(prefix, s, difficulty):
    return leading_zero_bits(gr(prefix + str(s).encode("ascii"))) >= difficulty


def _pure_worker(prefix, difficulty, start, step, fd):
    s = start
    try:
        while True:
            if _pow_hash_ok(prefix, s, difficulty):
                os.write(fd, str(s).encode("ascii"))
                break
            s += step
    except BaseException:
        pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
        os._exit(0)


def solve_pow_pure(nonce, difficulty, timeout=20.0):
    """Resuelve el PoW en Python puro (varios procesos si es posible)."""
    difficulty = int(difficulty)
    if difficulty <= 0:
        return "0"
    prefix = (nonce + ":").encode("ascii")
    deadline = time.monotonic() + max(0.1, float(timeout))
    workers = 1
    if hasattr(os, "fork"):
        try:
            workers = max(1, min(os.cpu_count() or 1, 8))
        except Exception:
            workers = 1
    if workers <= 1:
        s = 0
        while True:
            if _pow_hash_ok(prefix, s, difficulty):
                return str(s)
            s += 1
            if (s & 255) == 0 and time.monotonic() >= deadline:
                raise PowTimeout("tiempo agotado resolviendo la verificación")
    pipes = []
    pids = []
    try:
        for i in range(workers):
            rfd, wfd = os.pipe()
            pid = os.fork()
            if pid == 0:
                # hijo: cerrar las lecturas heredadas y calcular
                for r_other, _w_other in pipes:
                    try:
                        os.close(r_other)
                    except OSError:
                        pass
                _pure_worker(prefix, difficulty, i, workers, wfd)
            os.close(wfd)
            pipes.append((rfd, pid))
            pids.append(pid)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise PowTimeout("tiempo agotado resolviendo la verificación")
            rlist, _, _ = select.select([r for r, _pid in pipes], [], [],
                                        min(remaining, 0.5))
            for rfd, pid in pipes:
                if rfd not in rlist:
                    continue
                data = os.read(rfd, 64).decode("ascii", "replace").strip()
                if data.isdigit():
                    return data
    finally:
        for rfd, pid in pipes:
            try:
                os.close(rfd)
            except OSError:
                pass
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        for _rfd, pid in pipes:
            try:
                os.waitpid(pid, 0)
            except (OSError, ChildProcessError):
                pass


# -------------------------------------------------------------------- C -- #
_C_SOURCE = r"""
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <time.h>

static inline uint32_t rotl32(uint32_t x, int n) {
    return (x << n) | (x >> (32 - n));
}

static inline void ye(uint32_t e[4]) {
    e[0] = e[0] + e[1];
    e[3] = rotl32(e[3] ^ e[0], 16);
    e[2] = e[2] + e[3];
    e[1] = rotl32(e[1] ^ e[2], 12);
    e[0] = e[0] + e[1];
    e[3] = rotl32(e[3] ^ e[0], 8);
    e[2] = e[2] + e[3];
    e[1] = rotl32(e[1] ^ e[2], 7);
}

static void anilinux_gr(const uint8_t *msg, int len, uint32_t out[8]) {
    uint32_t e[4] = {1779033703u, 3144134277u, 1013904242u, 2773480762u};
    for (int i = 0; i < len; i++) {
        e[0] = e[0] + msg[i];
        e[0] = rotl32(e[0], 7);
        ye(e);
    }
    for (int i = 0; i < 8; i++) ye(e);
    uint32_t r[512];
    for (int i = 0; i < 512; i++) {
        ye(e);
        r[i] = e[0] ^ e[2];
    }
    for (int i = 0; i < 2; i++) {
        for (int s = 0; s < 512; s++) {
            uint32_t a = r[s] & 511u;
            uint32_t c = r[s] + r[a];
            c = rotl32(c, 13);
            c = c ^ (r[(s + 1) & 511] * 2654435761u);
            r[s] = c;
            e[0] = e[0] ^ c;
            ye(e);
        }
    }
    for (int i = 0; i < 8; i++) {
        ye(e);
        uint32_t s = e[0];
        int base = i * 64;
        for (int c = 0; c < 64; c++) {
            uint32_t d = r[base + c];
            s = s + d;
            s = rotl32(s, 5);
            s = s ^ (d * 2246822519u);
        }
        out[i] = s ^ e[2];
    }
}

static int lzbits(const uint32_t h[8]) {
    int total = 0;
    for (int i = 0; i < 8; i++) {
        if (h[i] == 0) { total += 32; continue; }
        return total + __builtin_clz(h[i]);
    }
    return total;
}

long long anilinux_pow_solve_range(const char *nonce, int difficulty,
                                   long long start, long long step,
                                   long long max_ms, int *stop) {
    if (difficulty <= 0) return 0;
    if (step <= 0) step = 1;
    char buf[256];
    int plen = snprintf(buf, sizeof(buf), "%s:", nonce);
    if (plen <= 0 || plen >= (int)sizeof(buf) - 24) return -1;
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    long long t0 = (long long)ts.tv_sec * 1000LL + ts.tv_nsec / 1000000LL;
    long long s = start < 0 ? 0 : start;
    long long iter = 0;
    for (;;) {
        if (stop && *stop) return -2;
        int n = snprintf(buf + plen, sizeof(buf) - plen, "%lld", s);
        uint32_t h[8];
        anilinux_gr((const uint8_t *)buf, plen + n, h);
        if (lzbits(h) >= difficulty) return s;
        s += step;
        iter++;
        if ((iter & 4095) == 0) {
            clock_gettime(CLOCK_MONOTONIC, &ts);
            long long now = (long long)ts.tv_sec * 1000LL
                            + ts.tv_nsec / 1000000LL;
            if (max_ms > 0 && now - t0 >= max_ms) return -1;
        }
    }
}

long long anilinux_pow_solve(const char *nonce, int difficulty,
                             long long start, long long max_ms) {
    return anilinux_pow_solve_range(nonce, difficulty, start, 1, max_ms, 0);
}

void anilinux_pow_hash(const char *msg, int len, uint32_t out[8]) {
    anilinux_gr((const uint8_t *)msg, len, out);
}
"""

_native_checked = False
_native = None
_native_lock = threading.Lock()


def _cache_dirs():
    dirs = []
    xdg = os.environ.get("XDG_CACHE_HOME")
    home = os.path.expanduser("~")
    if xdg:
        dirs.append(os.path.join(xdg, "anilinux-terminal"))
    elif home and home != "~":
        dirs.append(os.path.join(home, ".cache", "anilinux-terminal"))
    dirs.append(os.path.join(tempfile.gettempdir(), "anilinux-terminal"))
    return dirs


def _compile_native():
    compilers = []
    for name in ("cc", "gcc", "clang"):
        path = shutil.which(name)
        if path and path not in compilers:
            compilers.append(path)
    if not compilers:
        return None
    tag = hashlib.sha256(_C_SOURCE.encode()).hexdigest()[:12]
    for d in _cache_dirs():
        so_path = os.path.join(d, "pow-%s.so" % tag)
        try:
            if os.path.isfile(so_path):
                lib = ctypes.CDLL(so_path)
                if _validate_native(lib):
                    return lib
        except OSError:
            pass
        tmp_so = None
        try:
            os.makedirs(d, exist_ok=True)
            src_path = os.path.join(d, "pow-%s.c" % tag)
            tmp_so = os.path.join(d, "pow-%s.%d.tmp.so" % (tag, os.getpid()))
            with open(src_path, "w", encoding="utf-8") as f:
                f.write(_C_SOURCE)
            for cc in compilers:
                try:
                    proc = subprocess.run(
                        [cc, "-O3", "-shared", "-fPIC", src_path,
                         "-o", tmp_so],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        timeout=20)
                except Exception:
                    continue
                if proc.returncode == 0 and os.path.isfile(tmp_so):
                    os.replace(tmp_so, so_path)
                    lib = ctypes.CDLL(so_path)
                    if _validate_native(lib):
                        return lib
        except OSError:
            continue
        finally:
            if tmp_so:
                try:
                    if os.path.exists(tmp_so):
                        os.unlink(tmp_so)
                except OSError:
                    pass
    return None


def _validate_native(lib):
    try:
        lib.anilinux_pow_solve.argtypes = [ctypes.c_char_p, ctypes.c_int,
                                           ctypes.c_longlong,
                                           ctypes.c_longlong]
        lib.anilinux_pow_solve.restype = ctypes.c_longlong
        lib.anilinux_pow_solve_range.argtypes = [
            ctypes.c_char_p, ctypes.c_int, ctypes.c_longlong,
            ctypes.c_longlong, ctypes.c_longlong, ctypes.POINTER(ctypes.c_int)]
        lib.anilinux_pow_solve_range.restype = ctypes.c_longlong
        lib.anilinux_pow_hash.argtypes = [ctypes.c_char_p, ctypes.c_int,
                                          ctypes.POINTER(ctypes.c_uint32)]
        lib.anilinux_pow_hash.restype = None
        out = (ctypes.c_uint32 * 8)()
        lib.anilinux_pow_hash(b"abc:1", 5, out)
        if list(out) != gr(b"abc:1"):
            return False
        sol = lib.anilinux_pow_solve(b"abc", 4, 0, 2000)
        if not (sol >= 0 and _pow_hash_ok(b"abc:", sol, 4)):
            return False
        stop = ctypes.c_int(0)
        sol2 = lib.anilinux_pow_solve_range(b"abc", 4, 0, 1, 2000,
                                            ctypes.byref(stop))
        return sol2 >= 0 and _pow_hash_ok(b"abc:", sol2, 4)
    except Exception:
        return False


def _native_lib():
    global _native_checked, _native
    if _native_checked:
        return _native
    with _native_lock:
        if _native_checked:
            return _native
        _native_checked = True
        if os.environ.get("ANILINUX_DISABLE_NATIVE_POW"):
            return None
        try:
            _native = _compile_native()
        except Exception:
            _native = None
        return _native


def _native_solve_parallel(lib, nonce, difficulty, ms):
    """Reparte la búsqueda entre varios hilos (la libc libera el GIL en
    cada llamada) y para todos en cuanto uno encuentra la solución."""
    try:
        want = int(os.environ.get("ANILINUX_POW_THREADS") or 0)
    except ValueError:
        want = 0
    if want <= 0:
        want = min(os.cpu_count() or 1, 8)
    workers = max(1, min(int(want), 16))
    nonce_b = str(nonce).encode("ascii")
    if difficulty <= 10 or workers == 1:
        return lib.anilinux_pow_solve(nonce_b, difficulty, 0, ms)
    stop = ctypes.c_int(0)
    stop_ptr = ctypes.byref(stop)
    lock = threading.Lock()
    found = [None]
    timed_out = [False]
    done = threading.Event()

    def runner(start):
        sol = lib.anilinux_pow_solve_range(
            nonce_b, difficulty, start, workers, ms, stop_ptr)
        with lock:
            if sol >= 0:
                if found[0] is None:
                    found[0] = sol
                    stop.value = 1
                    done.set()
            elif sol == -1:
                timed_out[0] = True
            # -2: parado por otro hilo; no marca nada
            if (all_done[0] + 1) >= workers or found[0] is not None:
                all_done[0] += 1
                done.set()
            else:
                all_done[0] += 1

    all_done = [0]
    threads = []
    for i in range(workers):
        t = threading.Thread(target=runner, args=(i,), daemon=True)
        t.start()
        threads.append(t)
    done.wait(timeout=max(0.05, ms / 1000.0 + 1.0))
    stop.value = 1
    for t in threads:
        t.join(timeout=0.5)
    if found[0] is not None:
        return int(found[0])
    if timed_out[0]:
        return -1
    # Si el plazo venció antes de que los hilos devolvieran -1:
    return -1


def solve_pow(nonce, difficulty, timeout=15.0):
    """Resuelve el PoW y devuelve la solución como str.

    Usa el ayudante nativo si se pudo compilar; si no, Python puro.
    Levanta PowTimeout si se agota el plazo."""
    difficulty = int(difficulty)
    if difficulty <= 0:
        return "0"
    if difficulty > 30:
        raise PowTimeout("dificultad de verificación inválida")
    lib = _native_lib()
    if lib is not None:
        ms = max(50, int(float(timeout) * 1000))
        sol = _native_solve_parallel(lib, str(nonce),
                                     difficulty, ms)
        if sol >= 0:
            return str(sol)
        raise PowTimeout("tiempo agotado resolviendo la verificación")
    return solve_pow_pure(str(nonce), difficulty, timeout=timeout)
