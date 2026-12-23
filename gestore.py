"""Servizio della pagina "Gestione telecamere" (solo amministratori).

Ogni richiesta porta il token del sito: l'API di Pyronear conferma che e' di un
amministratore. Le password delle telecamere restano in data/credentials.json e
non vengono mai restituite.
"""
import base64
import io
import ipaddress
import json
import logging
import os
import re
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote, urlsplit

import geo
import requests
from fastapi import Depends, FastAPI, Header, HTTPException, Response
from PIL import Image
from pydantic import BaseModel, Field, model_validator
from pyro_camera_api.camera.adapters.reolink import ReolinkCamera
from pyro_camera_api.camera.registry import build_camera_object
from riconosci import NonAutorizzata, riconosci

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("gestore")

API = os.environ["API_URL"].rstrip("/") + "/api/v1"
ORGANIZZAZIONE = os.environ["ORGANIZZAZIONE"]
CREDENZIALI = Path("/usr/src/app/data/credentials.json")
RINNOVO_GIORNI = 60
blocco = threading.Lock()
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


def errore(stato: int, codice: str) -> HTTPException:
    return HTTPException(stato, detail=codice)


def api(metodo: str, percorso: str, token: str, **kw) -> requests.Response:
    try:
        return requests.request(metodo, API + percorso, headers={"Authorization": f"Bearer {token}"}, timeout=20, **kw)
    except requests.RequestException:
        raise errore(502, "api_non_raggiungibile") from None


def amministratore(authorization: Annotated[str, Header()] = "") -> str:
    token = authorization.removeprefix("Bearer ").strip()
    if not token:
        raise errore(401, "non_autorizzato")
    r = api("GET", "/users/", token)  # l'API la concede solo agli amministratori
    if r.status_code != 200:
        raise errore(401 if r.status_code == 401 else 403, "non_autorizzato")
    return token


Admin = Annotated[str, Depends(amministratore)]


class Collegamento(BaseModel):
    marca: Literal["hikvision", "reolink", "linovision", "ctronics", "rtsp", "url"]
    tipo: Literal["static", "ptz"] = "static"
    indirizzo: str = Field(min_length=1, max_length=500)
    utente: str = Field("", max_length=100)
    password: str = Field("", max_length=200)
    porta: int | None = Field(None, ge=1, le=65535)
    protocollo: Literal["http", "https"] | None = None

    @model_validator(mode="after")
    def controlla(self):
        self.indirizzo = self.indirizzo.strip()
        if self.marca in ("rtsp", "url"):
            schemi = ("rtsp",) if self.marca == "rtsp" else ("http", "https")
            u = urlsplit(self.indirizzo)
            if u.scheme not in schemi or not u.hostname or "@" in u.netloc:
                raise ValueError("indirizzo_non_valido")
            if self.tipo == "ptz":
                raise ValueError("solo_fissa")
            if self.marca == "url" and re.search(r"[/?#\s]", self.utente + self.password):
                raise ValueError("password_caratteri")
        elif not re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?", self.indirizzo):
            raise ValueError("indirizzo_non_valido")
        return self

    def configurazione(self) -> dict:
        if self.marca == "url" and not self.utente:  # pubblica: passa da /webcam, qui sotto
            return {"adapter": "rest", "marca": "url", "type": "static", "sorgente": self.indirizzo, "timeout": 40}
        c = {"adapter": self.marca, "marca": self.marca, "type": self.tipo, "username": self.utente, "password": self.password}
        if self.marca in ("rtsp", "url"):
            schema, resto = self.indirizzo.split("://", 1)
            if self.utente:
                f = (lambda s: quote(s, safe="")) if self.marca == "rtsp" else str
                resto = f"{f(self.utente)}:{f(self.password)}@{resto}"
            c["rtsp_url" if self.marca == "rtsp" else "url"] = f"{schema}://{resto}"
        else:
            schema = self.protocollo or ("https" if self.marca == "reolink" else "http")
            porta = self.porta or (443 if schema == "https" else 80)
            c["protocol"] = schema
            if self.marca == "ctronics":
                c |= {"ip_address": self.indirizzo, "port": porta}
            else:
                solita = porta == (443 if schema == "https" else 80)
                c["ip_address"] = self.indirizzo if solita else f"{self.indirizzo}:{porta}"
        return c


class DaRiconoscere(BaseModel):
    indirizzo: str = Field(pattern=r"^\s*[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?\s*$", max_length=253)
    porta: int | None = Field(None, ge=1, le=65535)
    utente: str = Field("", max_length=100)
    password: str = Field("", max_length=200)


class Posa(BaseModel):
    preset: int = Field(ge=0, le=255)
    azimut: float = Field(ge=0, lt=360)


class Telecamera(Collegamento):
    nome: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{2,59}$")
    lat: float = Field(gt=-90, lt=90)
    lon: float = Field(gt=-180, lt=180)
    altitudine: float = Field(gt=0, lt=10000)
    campo_visivo: float = Field(gt=0, le=360)
    pose: list[Posa] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def controlla_pose(self):
        if self.tipo == "static" and len(self.pose) != 1:
            raise ValueError("pose_non_valide")
        if len({p.preset for p in self.pose}) != len(self.pose):
            raise ValueError("preset_ripetuti")
        return self


def leggi() -> dict:
    try:
        return json.loads(CREDENZIALI.read_text("utf8"))
    except FileNotFoundError:
        return {}


def scrivi(d: dict) -> None:
    tmp = CREDENZIALI.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf8") as f:
        json.dump(d, f, indent=2, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, CREDENZIALI)


def leggi_preset(cam) -> list[int]:
    """Preset salvati nella telecamera, se la marca li sa elencare."""
    try:
        dati = cam.get_ptz_preset()
        if isinstance(dati, str):  # ISAPI (Hikvision, Linovision)
            riservati = getattr(cam, "reserved_preset_ids", frozenset())
            riservati = riservati() if callable(riservati) else riservati
            trovati = []
            for p in ET.fromstring(dati).iter():
                if p.tag.rsplit("}", 1)[-1] != "PTZPreset":
                    continue
                v = {f.tag.rsplit("}", 1)[-1]: (f.text or "").strip() for f in p}
                if v.get("enabled", "true") == "true" and v.get("id", "").isdigit() and int(v["id"]) not in riservati:
                    trovati.append(int(v["id"]))
        else:
            trovati = [
                int(p.get("id", p.get("token")))
                for p in dati or []
                if p.get("enable", 1) and str(p.get("id", p.get("token"))).isdigit()
            ]
        return sorted(set(trovati))[:32]
    except Exception as e:
        log.warning("Preset non leggibili: %s", type(e).__name__)
        return []


def fotografa(c: Collegamento) -> tuple[str, list[int]]:
    conf = c.configurazione()
    cam = None
    try:
        if "sorgente" in conf:
            foto = Image.open(io.BytesIO(scarica(conf["sorgente"]) or b""))
            foto.load()
        else:
            cam = build_camera_object("prova", conf)
        if isinstance(cam, ReolinkCamera):
            cam.username, cam.password, cam.protocol = c.utente, c.password, conf["protocol"]
        if cam is not None:
            foto = cam.capture()
    except Exception as e:
        log.warning("Prova fallita: %s", type(e).__name__)
        foto = None
    if foto is None:
        raise errore(422, "telecamera_non_risponde")
    foto = foto.convert("RGB")
    foto.thumbnail((960, 960))
    b = io.BytesIO()
    foto.save(b, "JPEG", quality=80)
    preset = leggi_preset(cam) if c.tipo == "ptz" else []
    return base64.b64encode(b.getvalue()).decode(), preset


def organizzazione(token: str) -> int:
    r = api("GET", "/organizations/", token)
    for o in r.json() if r.ok else []:
        if o["name"] == ORGANIZZAZIONE:
            return o["id"]
    raise errore(500, "organizzazione_mancante")


@app.get("/salute")
def salute():
    return {"ok": True}


@app.get("/telecamere")
def elenco(token: Admin):
    r = api("GET", "/cameras/?include_non_trustable=true", token)
    if not r.ok:
        raise errore(502, "api_non_raggiungibile")
    locali = {c["id"]: c for c in leggi().values()}
    tarate = geo.leggi_json(geo.TARATURE, {})
    return [
        {
            "id": c["id"],
            "nome": c["name"],
            "marca": locali.get(c["id"], {}).get("marca"),
            "tipo": locali.get(c["id"], {}).get("type"),
            "indirizzo": locali.get(c["id"], {}).get("indirizzo"),
            "pose": [
                {"id": p["id"], "preset": p["patrol_id"], "azimut": p["azimuth"], "errore": tarate.get(str(p["id"]), {}).get("errore")}
                for p in c["poses"] or []
            ],
            "ultimo_contatto": c["last_active_at"],
        }
        for c in r.json()
    ]


@app.post("/prova")
def prova(c: Collegamento, token: Admin):
    foto, preset = fotografa(c)
    return {"foto": foto, "preset": preset}


@app.post("/riconosci")
def riconoscimento(d: DaRiconoscere, token: Admin):
    host = d.indirizzo.strip()
    try:
        ris, raggiungibile = riconosci(host, d.porta, d.utente, d.password)
    except NonAutorizzata as e:
        raise errore(422, f"credenziali_errate:{e.marca or ''}") from None
    if not raggiungibile:
        raise errore(422, "indirizzo_non_raggiungibile")
    if ris is None:
        raise errore(422, "non_riconosciuta")
    ris = {"porta": None, "protocollo": None, "girevole_non_gestita": False} | ris
    c = Collegamento(
        marca=ris["marca"], tipo=ris["tipo"], indirizzo=ris["indirizzo"], utente=d.utente,
        password=d.password, porta=ris["porta"], protocollo=ris["protocollo"],
    )
    foto, preset = fotografa(c)
    return ris | {"foto": foto, "preset": preset}


@app.post("/telecamere", status_code=201)
def aggiungi(t: Telecamera, token: Admin):
    with blocco:
        cred = leggi()
        # Piu' telecamere possono stare dietro lo stesso indirizzo con porte diverse
        chiave = t.nome if t.marca in ("rtsp", "url") or t.indirizzo in cred else t.indirizzo
        nuova = t.configurazione()
        if "sorgente" in nuova:
            nuova["url"] = f"http://gestore:5060/webcam/{t.nome}.jpg"
        punto = lambda c: c.get("sorgente") or c.get("rtsp_url") or c.get("url") or (c.get("ip_address"), c.get("port"))  # noqa: E731
        if chiave in cred or any(punto(c) == punto(nuova) for c in cred.values()):
            raise errore(409, "indirizzo_gia_usato")
        fotografa(t)
        r = api(
            "POST", "/cameras/", token,
            json={
                "organization_id": organizzazione(token), "name": t.nome, "angle_of_view": t.campo_visivo,
                "elevation": t.altitudine, "lat": t.lat, "lon": t.lon, "is_trustable": True,
            },
        )
        if r.status_code == 409:
            raise errore(409, "nome_gia_usato")
        if not r.ok:
            log.error("Creazione rifiutata: %s %s", r.status_code, r.text[:300])
            raise errore(502, "api_errore")
        cid = r.json()["id"]
        try:
            pose_ids = []
            for p in t.pose:
                r = api("POST", "/poses/", token, json={"camera_id": cid, "azimuth": p.azimut, "patrol_id": p.preset})
                r.raise_for_status()
                pose_ids.append(r.json()["id"])
            r = api("POST", f"/cameras/{cid}/token", token)
            r.raise_for_status()
            conf = nuova | {
                "id": cid, "name": t.nome, "indirizzo": t.indirizzo, "bbox_mask_url": "",
                "pose_ids": pose_ids, "token": r.json()["access_token"],
            }
            if t.tipo == "ptz":
                conf["poses"] = [p.preset for p in t.pose]
            scrivi(cred | {chiave: conf})
        except Exception as e:
            log.error("Registrazione annullata: %s", type(e).__name__)
            api("DELETE", f"/cameras/{cid}", token)
            raise errore(502, "api_errore") from None
    log.info("Aggiunta telecamera %s (%s)", t.nome, cid)
    return {"id": cid}


@app.delete("/telecamere/{cid}")
def togli(cid: int, token: Admin):
    with blocco:
        r = api("DELETE", f"/cameras/{cid}", token)
        if not r.ok and r.status_code != 404:
            raise errore(502, "api_errore")
        cred = leggi()
        scrivi({k: c for k, c in cred.items() if c["id"] != cid})
        pose = {str(p) for c in cred.values() if c["id"] == cid for p in c["pose_ids"]}
        tar = geo.leggi_json(geo.TARATURE, {})
        if pose & set(tar):
            geo.scrivi_json(geo.TARATURE, {k: v for k, v in tar.items() if k not in pose})
    log.info("Tolta telecamera %s", cid)
    return {"ok": True}


# --- Webcam e dirette pubbliche ---------------------------------------------------
# Il motore chiede un'immagine ogni 30 s. Le webcam pubbliche si aggiornano ogni
# qualche minuto: ai loro siti ne chiediamo una ogni 2 minuti. Le dirette (.m3u8) e
# gli indirizzi della rete locale seguono invece il ritmo del motore.
VECCHIA = 1800
copie: dict[str, tuple[float, bytes]] = {}
tentativi: dict[str, float] = {}
blocchi: dict[str, threading.Lock] = defaultdict(threading.Lock)


def diretta(url: str) -> bool:
    return urlsplit(url).path.lower().endswith(".m3u8")


def attesa(url: str) -> int:
    if diretta(url):
        return 25
    try:
        return 25 if ipaddress.ip_address(urlsplit(url).hostname).is_private else 120
    except ValueError:
        return 120


def scarica(url: str) -> bytes | None:
    try:
        if diretta(url):
            r = subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-protocol_whitelist", "http,https,tcp,tls,crypto",
                 "-rw_timeout", "8000000", "-i", url, "-an", "-frames:v", "1", "-q:v", "3", "-f", "image2pipe",
                 "-c:v", "mjpeg", "-"],
                capture_output=True, timeout=20, check=False,
            )
            return r.stdout or None
        r = requests.get(url, timeout=8, headers={"User-Agent": "Mozilla/5.0"})
        return r.content if r.ok and r.headers.get("Content-Type", "").startswith("image/") else None
    except (requests.RequestException, subprocess.TimeoutExpired) as e:
        log.warning("Webcam %s: %s", urlsplit(url).hostname, type(e).__name__)
        return None


@app.get("/webcam/{nome}.jpg")
def webcam(nome: str):
    url = next((c["sorgente"] for c in leggi().values() if c["name"] == nome and "sorgente" in c), None)
    if url is None:
        raise errore(404, "non_trovata")
    with blocchi[nome]:
        ora = time.time()
        if ora - tentativi.get(url, 0) >= attesa(url):
            tentativi[url] = ora
            if nuova := scarica(url):
                copie[url] = (ora, nuova)
        presa, foto = copie.get(url, (0, b""))
    if ora - presa > VECCHIA:
        raise errore(502, "webcam_non_disponibile")
    return Response(foto, media_type="image/jpeg")


# --- Taratura --------------------------------------------------------------------
class Punto(BaseModel):
    x: float = Field(ge=0, le=1)
    y: float = Field(ge=0, le=1)
    lat: float = Field(gt=-85, lt=85)
    lon: float = Field(gt=-180, lt=180)
    altezza: float = Field(0, ge=0, le=500)
    cima: bool = False


class Taratura(BaseModel):
    palo: float = Field(gt=0, le=300)
    aspetto: float = Field(gt=0.3, lt=5)
    punti: list[Punto] = Field(min_length=1, max_length=20)
    salva: bool = False


def telecamera(cid: int, token: str) -> dict:
    r = api("GET", f"/cameras/{cid}", token)
    if not r.ok:
        raise errore(404, "non_trovata")
    return r.json()


def da_config(c: dict):
    """Foto dal vivo con i dati gia' salvati della telecamera."""
    if "sorgente" in c:
        return Image.open(io.BytesIO(scarica(c["sorgente"]) or b""))
    cam = build_camera_object("prova", c)
    if isinstance(cam, ReolinkCamera):
        cam.username, cam.password, cam.protocol = c["username"], c["password"], c["protocol"]
    return cam.capture()


@app.get("/taratura/{cid}/{posa}")
def leggi_taratura(cid: int, posa: int, token: Admin):
    cam = telecamera(cid, token)
    c = next((c for c in leggi().values() if c["id"] == cid), None)
    if c is None or posa not in c["pose_ids"]:
        raise errore(404, "non_trovata")
    try:
        foto = da_config(c)
        aspetto = foto.width / foto.height
        if c["type"] == "ptz":  # adesso puo' guardare altrove: serve la foto di quella posizione
            chiave = next(k for k, v in leggi().items() if v["id"] == cid)
            r = requests.get(
                "http://camera-api:8081/cameras/latest_image",
                params={"camera_ip": chiave, "pose": c["poses"][c["pose_ids"].index(posa)]}, timeout=15,
            )
            foto = Image.open(io.BytesIO(r.content)) if r.ok else None
    except Exception as e:
        log.warning("Foto per la taratura: %s", type(e).__name__)
        foto = None
    if foto is None:
        raise errore(422, "foto_non_disponibile")
    foto = foto.convert("RGB").resize((1280, round(1280 / aspetto)))
    b = io.BytesIO()
    foto.save(b, "JPEG", quality=88)
    t = geo.leggi_json(geo.TARATURE, {}).get(str(posa))
    return {
        "foto": base64.b64encode(b.getvalue()).decode(), "aspetto": aspetto, "lat": cam["lat"], "lon": cam["lon"],
        "taratura": t and {"palo": t["palo"], "punti": t["punti"]},
    }


@app.post("/taratura/{cid}/{posa}")
def calcola_taratura(cid: int, posa: int, d: Taratura, token: Admin):
    cam = telecamera(cid, token)
    p = next((p for p in cam["poses"] or [] if p["id"] == posa), None)
    if p is None:
        raise errore(404, "non_trovata")
    try:
        t = geo.tara(cam["lat"], cam["lon"], d.palo, d.aspetto, p["azimuth"], cam["angle_of_view"], [x.model_dump() for x in d.punti])
    except requests.RequestException:
        raise errore(502, "terreno_non_disponibile") from None
    if d.salva:
        r = api("PATCH", f"/poses/{posa}", token, json={"azimuth": round(t["azimut"], 1) % 360})
        if r.ok and len(cam["poses"]) == 1:
            r = api("PATCH", f"/cameras/{cid}/angle_of_view", token, json={"angle_of_view": round(t["campo"], 1)})
        if not r.ok:
            raise errore(502, "api_errore")
        with blocco:
            geo.scrivi_json(geo.TARATURE, geo.leggi_json(geo.TARATURE, {}) | {str(posa): t})
    return {k: t[k] for k in ("azimut", "inclinazione", "campo", "rollio", "quota", "errore", "errori", "coperti", "distanze")}


# --- Bot Telegram ----------------------------------------------------------------
TG, TG_RICHIESTE = geo.DATI / "telegram.json", geo.DATI / "telegram_richieste.json"
TG_BASE = {"token": "", "destinatari": [], "foto": True, "mappa": True, "sicurezza_minima": 0, "silenziate": []}


class Destinatario(BaseModel):
    id: int
    classifica: bool = False


class OpzioniTelegram(BaseModel):
    destinatari: list[Destinatario] = Field(max_length=100)
    foto: bool
    mappa: bool
    sicurezza_minima: int = Field(ge=0, le=95)
    silenziate: list[int] = Field(max_length=1000)


class TokenTelegram(BaseModel):
    token: str = Field(pattern=r"^\s*\d{5,15}:[A-Za-z0-9_-]{30,60}\s*$")


def telegram(token: str, metodo: str, **dati) -> dict | None:
    try:
        d = requests.post(f"https://api.telegram.org/bot{token}/{metodo}", json=dati, timeout=10).json()
        return d["result"] if d.get("ok") else None
    except (requests.RequestException, ValueError):
        return None


def tg_config() -> dict:
    return TG_BASE | geo.leggi_json(TG, {})


@app.get("/telegram")
def stato_telegram(token: Admin):
    c = tg_config()
    bot = telegram(c["token"], "getMe") if c["token"] else None
    esempi = {n: len(list((geo.DATI / "esempi" / n).glob("*/completo"))) for n in ("wildfire_smoke", "other_smoke", "other")}
    del c["token"]
    return c | {"bot": bot and bot["username"], "richieste": geo.leggi_json(TG_RICHIESTE, []), "esempi": esempi}


@app.put("/telegram")
def salva_telegram(o: OpzioniTelegram, token: Admin):
    with blocco:
        c, richieste = tg_config(), geo.leggi_json(TG_RICHIESTE, [])
        noti = {d["id"]: d for d in [*richieste, *c["destinatari"]]}
        if any(d.id not in noti for d in o.destinatari):
            raise errore(422, "destinatario_sconosciuto")
        scelti = {d.id: {"id": d.id, "nome": noti[d.id]["nome"], "classifica": d.classifica} for d in o.destinatari}
        nuovi = set(scelti) - {d["id"] for d in c["destinatari"]}
        geo.scrivi_json(TG, c | o.model_dump() | {"destinatari": list(scelti.values())})
        geo.scrivi_json(TG_RICHIESTE, [r for r in richieste if r["id"] not in scelti])
    for i in nuovi:
        telegram(c["token"], "sendMessage", chat_id=i, text="✅ Sei stato approvato: qui riceverai gli allarmi fumo di Pyronear.")
    return {"ok": True}


@app.delete("/telegram/richieste/{chat}")
def rifiuta(chat: int, token: Admin):
    with blocco:
        geo.scrivi_json(TG_RICHIESTE, [r for r in geo.leggi_json(TG_RICHIESTE, []) if r["id"] != chat])
    return {"ok": True}


@app.post("/telegram/token")
def cambia_token(t: TokenTelegram, token: Admin):
    bot = telegram(t.token.strip(), "getMe")
    if bot is None:
        raise errore(422, "token_non_valido")
    with blocco:
        geo.scrivi_json(TG, tg_config() | {"token": t.token.strip()})
    return {"bot": bot["username"]}


@app.post("/telegram/prova/{chat}")
def prova_telegram(chat: int, token: Admin):
    c = tg_config()
    if not any(d["id"] == chat for d in c["destinatari"]):
        raise errore(404, "destinatario_sconosciuto")
    if telegram(c["token"], "sendMessage", chat_id=chat, text="✅ Messaggio di prova da Pyronear: il collegamento funziona.") is None:
        raise errore(502, "telegram_non_inviato")
    return {"ok": True}


def scadenza(token: str) -> float:
    corpo = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(corpo + "=" * (-len(corpo) % 4)))["exp"]


def rinnova() -> None:
    """I permessi delle telecamere scadono dopo un anno: rinnovo automatico."""
    with blocco:
        cred = leggi()
        limite = time.time() + RINNOVO_GIORNI * 86400
        vecchie = [c for c in cred.values() if scadenza(c["token"]) < limite]
        if not vecchie:
            return
        r = requests.post(
            API + "/login/creds",
            data={"username": os.environ["SUPERADMIN_LOGIN"], "password": os.environ["SUPERADMIN_PWD"]},
            timeout=20,
        )
        r.raise_for_status()
        for c in vecchie:
            n = api("POST", f"/cameras/{c['id']}/token", r.json()["access_token"])
            n.raise_for_status()
            c["token"] = n.json()["access_token"]
        scrivi(cred)
        log.info("Rinnovati i permessi di %d telecamere", len(vecchie))


def ciclo_rinnovo() -> None:
    while True:
        try:
            rinnova()
        except Exception as e:
            log.error("Rinnovo non riuscito: %s", type(e).__name__)
        time.sleep(86400)


threading.Thread(target=ciclo_rinnovo, daemon=True).start()
