"""Stima di dove si trova il fumo visto da una telecamera tarata.

Il punto dell'immagine diventa una direzione (azimut, elevazione); la si segue sul
modello del terreno finche' tocca il suolo. Il terreno viene dalle Terrain Tiles
pubbliche (circa 30 m di dettaglio), tenute in copia su disco.
"""
import io
import json
import math
import os
import threading
from collections import OrderedDict
from pathlib import Path

import numpy as np
import requests
from PIL import Image, ImageDraw

DATI = Path(os.environ.get("CONDIVISI", "/condivisi"))
TARATURE = DATI / "tarature.json"
AGENTE = {"User-Agent": "pyronear-self-hosted/1.0"}
RAGGIO, ZOOM = 6371000.0, 12
CURVA = (1 - 0.13) / (2 * RAGGIO)  # curvatura terrestre, meno la rifrazione
PASSI = np.arange(60.0, 40000.0, 25.0)
_celle: OrderedDict = OrderedDict()
_blocco = threading.Lock()


def scrivi_json(percorso: Path, dati) -> None:
    percorso.parent.mkdir(parents=True, exist_ok=True)
    tmp = percorso.with_name(f".{percorso.name}.{os.getpid()}.{threading.get_ident()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf8") as f:
        json.dump(dati, f, ensure_ascii=False, indent=2)
    os.replace(tmp, percorso)


def leggi_json(percorso: Path, vuoto):
    try:
        return json.loads(percorso.read_text("utf8"))
    except (FileNotFoundError, ValueError):
        return vuoto


# --- Terreno -------------------------------------------------------------------
def _scarica(url: str, copia: Path) -> bytes:
    if copia.exists():
        return copia.read_bytes()
    r = requests.get(url, timeout=8, headers=AGENTE)
    r.raise_for_status()
    copia.parent.mkdir(parents=True, exist_ok=True)
    tmp = copia.with_suffix(f".{threading.get_ident()}")
    tmp.write_bytes(r.content)
    os.replace(tmp, copia)
    return r.content


def _cella(x: int, y: int) -> np.ndarray:
    with _blocco:
        if (x, y) in _celle:
            _celle.move_to_end((x, y))
            return _celle[x, y]
    b = _scarica(f"https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{ZOOM}/{x}/{y}.png",
                 DATI / "terreno" / f"{ZOOM}_{x}_{y}.png")
    a = np.asarray(Image.open(io.BytesIO(b)).convert("RGB"), dtype=np.float32)
    q = a[..., 0] * 256 + a[..., 1] + a[..., 2] / 256 - 32768
    with _blocco:
        _celle[x, y] = q
        if len(_celle) > 64:
            _celle.popitem(last=False)
    return q


def pixel(lat, lon, zoom: int):
    n = 256 * 2.0**zoom
    s = np.sin(np.radians(lat))
    return (np.asarray(lon) + 180) / 360 * n, (0.5 - np.log((1 + s) / (1 - s)) / (4 * math.pi)) * n


def quota(lat, lon) -> np.ndarray:
    px, py = pixel(np.atleast_1d(lat), np.atleast_1d(lon), ZOOM)
    px, py = px - 0.5, py - 0.5
    x0, y0 = np.floor(px).astype(int), np.floor(py).astype(int)
    fx, fy = px - x0, py - y0
    tot = np.zeros(px.shape)
    for dx, dy, peso in ((0, 0, (1 - fx) * (1 - fy)), (1, 0, fx * (1 - fy)), (0, 1, (1 - fx) * fy), (1, 1, fx * fy)):
        x, y = x0 + dx, y0 + dy
        v = np.empty(px.shape)
        for cx, cy in {(int(a), int(b)) for a, b in zip(x // 256, y // 256)}:
            m = (x // 256 == cx) & (y // 256 == cy)
            v[m] = _cella(cx, cy)[y[m] % 256, x[m] % 256]
        tot += peso * v
    return tot


# --- Geometria -----------------------------------------------------------------
def verso(lat: float, lon: float, az, d):
    """Punto a distanza d (m) in direzione az (gradi)."""
    la, lo, az, d = math.radians(lat), math.radians(lon), np.radians(az), np.asarray(d) / RAGGIO
    b = np.arcsin(math.sin(la) * np.cos(d) + math.cos(la) * np.sin(d) * np.cos(az))
    c = lo + np.arctan2(np.sin(az) * np.sin(d) * math.cos(la), np.cos(d) - math.sin(la) * np.sin(b))
    return np.degrees(b), np.degrees(c)


def rotta(lat1, lon1, lat2, lon2) -> tuple[float, float]:
    """(azimut in gradi, distanza in metri) dal primo al secondo punto."""
    a, b, dl = math.radians(lat1), math.radians(lat2), math.radians(lon2 - lon1)
    az = math.degrees(math.atan2(math.sin(dl) * math.cos(b), math.cos(a) * math.sin(b) - math.sin(a) * math.cos(b) * math.cos(dl)))
    h = math.sin((b - a) / 2) ** 2 + math.cos(a) * math.cos(b) * math.sin(dl / 2) ** 2
    return az % 360, 2 * RAGGIO * math.asin(math.sqrt(h))


def differenza(a, b):
    return (np.asarray(a) - b + 180) % 360 - 180


def direzione(t: dict, x: float, y: float) -> tuple[float, float]:
    """Punto dell'immagine (0-1) -> azimut ed elevazione in gradi."""
    k = 2 * math.tan(math.radians(t["campo"]) / 2)
    u, v = (x - 0.5) * k, (0.5 - y) * k / t["aspetto"]
    r, p = math.radians(t.get("rollio", 0)), math.radians(t["inclinazione"])
    u, v = u * math.cos(r) - v * math.sin(r), u * math.sin(r) + v * math.cos(r)
    avanti, su = math.cos(p) - v * math.sin(p), math.sin(p) + v * math.cos(p)
    return (t["azimut"] + math.degrees(math.atan2(u, avanti))) % 360, math.degrees(math.atan2(su, math.hypot(u, avanti)))


def alzo(quota_occhio: float, quota_punto, d):
    return np.degrees(np.arctan2(quota_punto - np.square(d) * CURVA - quota_occhio, d))


def profilo(t: dict, az: float):
    la, lo = verso(t["lat"], t["lon"], az, PASSI)
    return np.maximum.accumulate(alzo(t["quota"], quota(la, lo), PASSI))


# --- Taratura --------------------------------------------------------------------
def tara(lat, lon, palo, aspetto, azimut, campo, punti) -> dict:
    """punti: [{x, y, lat, lon, altezza, cima}] -> taratura, con l'errore di ogni punto."""
    base = {"lat": lat, "lon": lon, "quota": float(quota(lat, lon)[0]) + palo, "palo": palo, "aspetto": aspetto}
    mire = []
    for p in punti:
        la, lo = p["lat"], p["lon"]
        if p.get("cima"):  # il clic sulla mappa non cade mai esattamente sulla vetta
            g = np.linspace(-150, 150, 13)
            gla = la + g / 111320
            glo = lo + g / (111320 * math.cos(math.radians(la)))
            A, B = np.meshgrid(gla, glo, indexing="ij")
            q = quota(A.ravel(), B.ravel())
            i = int(q.argmax())
            la, lo, q = float(A.ravel()[i]), float(B.ravel()[i]), float(q[i])
        else:
            q = float(quota(la, lo)[0]) + p.get("altezza", 0)
        az, d = rotta(lat, lon, la, lo)
        el = float(alzo(base["quota"], q, d))
        prima = PASSI < d - 100
        coperto = bool(prima.any() and profilo(base, az)[prima].max() > el + 0.3)
        mire.append((p["x"], p["y"], az, el, d, coperto))

    def crea(v):
        return base | {"azimut": float(v[0] % 360), "inclinazione": float(v[1]), "campo": float(np.clip(v[2], 2, 170)), "rollio": float(v[3])}

    def scarti(v):
        t, r = crea(v), []
        for x, y, az, el, _, _ in mire:
            a, e = direzione(t, x, y)
            r += [float(differenza(a, az)) * math.cos(math.radians(el)), e - el]
        # Con pochi punti campo visivo e rollio restano vicini ai valori di partenza
        return np.array([*r, (v[2] - campo) * 0.03, v[3] * 0.1])

    a0 = direzione(base | {"azimut": 0, "inclinazione": 0, "campo": campo}, mire[0][0], mire[0][1])
    v = np.array([mire[0][2] - float(differenza(a0[0], 0)), mire[0][3] - a0[1], campo, 0.0])
    for _ in range(60):
        s = scarti(v)
        J = np.stack([(scarti(v + np.eye(4)[i] * 1e-3) - s) / 1e-3 for i in range(4)], axis=1)
        passo = np.clip(np.linalg.lstsq(J, -s, rcond=None)[0], -10, 10)
        v = v + passo
        if np.abs(passo).max() < 1e-6:
            break
    t, s = crea(v), scarti(v)[: 2 * len(mire)].reshape(-1, 2)
    e = np.hypot(s[:, 0], s[:, 1])
    # Uno o due punti non bastano a misurare l'errore: si assume piu' incertezza
    minimo = {1: 1.0, 2: 0.6}.get(len(mire), 0.3)
    return t | {
        "errore": round(max(float(np.sqrt((e**2).mean())), minimo), 2),
        "punti": punti,
        "errori": [round(float(i), 2) for i in e],
        "coperti": [m[5] for m in mire],
        "distanze": [round(m[4]) for m in mire],
    }


def tocca(prof: np.ndarray, el: float) -> float | None:
    i = int(np.searchsorted(prof, el))
    return float(PASSI[i]) if i < len(PASSI) else None


def stima(t: dict, x: float, y: float) -> dict:
    """x, y: base del fumo. Distanze in metri; `lontano` None = oltre l'ultimo crinale visibile."""
    az, el = direzione(t, x, y)
    s = t["errore"]
    prof = profilo(t, az)
    centro, vicino, lontano = tocca(prof, el), tocca(prof, el - s), tocca(prof, el + s)
    crinale = float(PASSI[int(np.searchsorted(prof, prof[-1]))])
    r = {"azimut": az, "elevazione": el, "errore": s, "vicino": min(vicino or crinale, crinale), "lontano": lontano, "distanza": centro, "crinale": crinale}
    if centro is not None:
        la, lo = verso(t["lat"], t["lon"], az, centro)
        r |= {"lat": float(la), "lon": float(lo)}
    return r


# --- Mappina ---------------------------------------------------------------------
def mappa(lat, lon, az, apertura, vicino=None, lontano=None, punto=None, larghezza=900, altezza=700) -> bytes:
    """Telecamera, direzione, zona probabile (vicino-lontano, metri) e punto stimato."""
    fine = lontano or (vicino * 1.6 + 3000 if vicino else 15000)
    if punto:
        fine = max(fine, rotta(lat, lon, *punto)[1] * 1.1)
    bordo = [(lat, lon)] + [tuple(map(float, verso(lat, lon, az + a, fine))) for a in (-apertura, 0, apertura)] + ([punto] if punto else [])
    for z in range(16, 5, -1):
        X, Y = pixel(np.array([b[0] for b in bordo]), np.array([b[1] for b in bordo]), z)
        if np.ptp(X) < larghezza * 0.8 and np.ptp(Y) < altezza * 0.8:
            break
    ox, oy = (X.min() + X.max() - larghezza) / 2, (Y.min() + Y.max() - altezza) / 2
    im = Image.new("RGB", (larghezza, altezza), (225, 225, 225))
    for tx in range(int(ox // 256), int((ox + larghezza) // 256) + 1):
        for ty in range(int(oy // 256), int((oy + altezza) // 256) + 1):
            try:
                b = _scarica(f"https://tile.openstreetmap.org/{z}/{tx}/{ty}.png", DATI / "mappe" / f"{z}_{tx}_{ty}.png")
                im.paste(Image.open(io.BytesIO(b)).convert("RGB"), (int(tx * 256 - ox), int(ty * 256 - oy)))
            except (requests.RequestException, OSError):
                continue

    def xy(la, lo):
        a, b = pixel(la, lo, z)
        return float(a - ox), float(b - oy)

    sopra = Image.new("RGBA", im.size)
    d = ImageDraw.Draw(sopra)
    archi = np.linspace(-apertura, apertura, 15)
    interno = [xy(*verso(lat, lon, az + a, vicino)) for a in archi] if vicino else [xy(lat, lon)]
    d.polygon([xy(*verso(lat, lon, az + a, fine)) for a in archi] + interno[::-1], fill=(255, 60, 40, 70), outline=(220, 30, 20, 200))
    d.line([xy(lat, lon), xy(*verso(lat, lon, az, fine))], fill=(220, 30, 20, 255), width=3)
    x, y = xy(lat, lon)
    d.ellipse((x - 9, y - 9, x + 9, y + 9), fill=(20, 60, 200, 255), outline="white", width=3)
    if punto:
        x, y = xy(*punto)
        d.ellipse((x - 11, y - 11, x + 11, y + 11), outline=(220, 30, 20, 255), width=4)
        d.ellipse((x - 3, y - 3, x + 3, y + 3), fill=(220, 30, 20, 255))
    d.rectangle((larghezza - 168, altezza - 17, larghezza, altezza), fill=(255, 255, 255, 210))
    d.text((larghezza - 163, altezza - 15), "(c) OpenStreetMap contributors", fill="black")
    out = io.BytesIO()
    Image.alpha_composite(im.convert("RGBA"), sopra).convert("RGB").save(out, "JPEG", quality=88)
    return out.getvalue()
