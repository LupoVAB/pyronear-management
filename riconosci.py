"""Riconosce marca, modello e tipo di una telecamera dal suo indirizzo.

Prima si identifica senza credenziali, poi si prova l'accesso: al primo rifiuto
ci si ferma, perche' molte telecamere si bloccano dopo pochi tentativi sbagliati.
"""
import base64
import hashlib
import logging
import os
import re
import socket
import subprocess
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit
from xml.sax.saxutils import escape

import requests
import urllib3
from requests.auth import HTTPDigestAuth

urllib3.disable_warnings()
log = logging.getLogger("gestore")

PORTE = [80, 443, 8080, 8000, 8443, 8899, 2020, 554, 8554]
MASSIMO = 1_000_000  # byte letti da una risposta


class NonAutorizzata(Exception):
    def __init__(self, marca: str | None = None):
        self.marca = marca


def aperte(host: str, porte: list[int]) -> list[int]:
    def prova(p):
        try:
            with socket.create_connection((host, p), 2):
                return True
        except OSError:
            return False

    with ThreadPoolExecutor(len(porte)) as ex:
        return [p for p, si in zip(porte, ex.map(prova, porte)) if si]


def http(metodo: str, url: str, **kw):
    """Risposta (stato, testo, intestazioni), o None. Non segue i rinvii ad altri indirizzi."""
    try:
        with requests.request(
            metodo, url, timeout=(3, 6), verify=False, allow_redirects=False, stream=True, **kw
        ) as r:
            corpo = r.raw.read(MASSIMO, decode_content=True)
            return r.status_code, corpo.decode("utf8", "replace"), r.headers
    except (requests.RequestException, urllib3.exceptions.HTTPError, OSError):
        return None


def xml(testo: str):
    if "<!DOCTYPE" in testo or "<!ENTITY" in testo:
        return None
    try:
        return ET.fromstring(testo)
    except ET.ParseError:
        return None


def nome(e) -> str:
    return e.tag.rsplit("}", 1)[-1]


def valore(radice, *nomi: str) -> str:
    for e in radice.iter() if radice is not None else []:
        if nome(e) in nomi and (e.text or "").strip():
            return e.text.strip()
    return ""


def protocolli(porta: int) -> list[str]:
    return ["https", "http"] if porta in (443, 8443) else ["http", "https"]


# --- Reolink -----------------------------------------------------------------
def reolink(base: str, utente: str, password: str) -> dict | None:
    import json

    url = base + "/cgi-bin/api.cgi?cmd="

    def chiama(cmd, credenziali=""):
        r = http("POST", url + cmd + credenziali, json=[{"cmd": cmd, "action": 0, "param": {"channel": 0}}])
        try:
            d = json.loads(r[1])[0]
            return d if d.get("cmd") and "code" in d else None
        except (TypeError, ValueError, LookupError, AttributeError):
            return None

    if chiama("GetDevInfo") is None:
        return None
    if not utente:
        raise NonAutorizzata("reolink")
    acc = f"&user={quote(utente, safe='')}&password={quote(password, safe='')}"
    info = chiama("GetDevInfo", acc) or {}
    codice = (info.get("error") or {}).get("rspCode")
    if info.get("code") != 0 and codice in (-1, -5, -6, -7, -27, -28):
        raise NonAutorizzata("reolink")
    dev = ((info.get("value") or {}).get("DevInfo")) or {}
    p = chiama("GetPtzPreset", acc) or {}
    return {
        "marca": "reolink", "produttore": "Reolink", "modello": dev.get("model") or "",
        "tipo": "ptz" if p.get("code") == 0 else "static",
    }


# --- Hikvision e Linovision (ISAPI) --------------------------------------------
def isapi(base: str, utente: str, password: str) -> dict | None:
    url = base + "/ISAPI/System/deviceInfo"
    r = http("GET", url)
    if r is None or r[0] not in (200, 401):
        return None
    sfida = r[2].get("WWW-Authenticate", "")
    if r[0] == 401 and not sfida:
        return None
    if r[0] == 401:
        # Molti apparecchi chiedono la password per qualsiasi pagina: un indirizzo
        # inventato distingue chi ha davvero ISAPI
        finto = http("GET", base + "/pagina-inesistente-0")
        if finto is not None and finto[0] == 401:
            return None
        if not utente:
            raise NonAutorizzata("hikvision")
        r = http("GET", url, auth=HTTPDigestAuth(utente, password))
        if r is None:
            return None
        if r[0] in (401, 403):
            raise NonAutorizzata("hikvision")
    radice = xml(r[1])
    if radice is None or nome(radice) != "DeviceInfo":
        return None
    linovision = "std-cgi.com" in radice.tag
    ptz = http("GET", base + "/ISAPI/PTZCtrl/channels/1/capabilities", auth=HTTPDigestAuth(utente, password))
    gira = ptz is not None and ptz[0] == 200 and "AbsolutePanTiltPositionSpace" in ptz[1]
    return {
        "marca": "linovision" if linovision else "hikvision",
        "produttore": valore(radice, "manufacturer") or ("Linovision" if linovision else "Hikvision"),
        "modello": valore(radice, "model"), "tipo": "ptz" if gira else "static",
    }


# --- ONVIF: lo standard comune a quasi tutte le altre marche -------------------
class Onvif:
    def __init__(self, base: str, utente: str, password: str):
        self.base, self.utente, self.password, self.scarto = base, utente, password, None

    def chiama(self, percorso: str, corpo: str, accesso: bool = True):
        testa = ""
        if accesso:
            nonce = os.urandom(16)
            ora = datetime.now(timezone.utc)
            if self.scarto is not None:  # orologio della telecamera, spesso sbagliato
                ora += self.scarto
            creato = ora.strftime("%Y-%m-%dT%H:%M:%SZ")
            digest = base64.b64encode(
                hashlib.sha1(nonce + creato.encode() + self.password.encode()).digest()
            ).decode()
            w = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-"
            testa = (
                f'<s:Header><Security s:mustUnderstand="1" xmlns="{w}wssecurity-secext-1.0.xsd"><UsernameToken>'
                f"<Username>{escape(self.utente)}</Username>"
                f'<Password Type="{w}username-token-profile-1.0#PasswordDigest">{digest}</Password>'
                f'<Nonce EncodingType="{w}soap-message-security-1.0#Base64Binary">{base64.b64encode(nonce).decode()}</Nonce>'
                f'<Created xmlns="{w}wssecurity-utility-1.0.xsd">{creato}</Created>'
                "</UsernameToken></Security></s:Header>"
            )
        busta = (
            '<?xml version="1.0" encoding="UTF-8"?><s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope" '
            'xmlns:tt="http://www.onvif.org/ver10/schema">' + testa + f"<s:Body>{corpo}</s:Body></s:Envelope>"
        )
        r = http(
            "POST", self.base + percorso, data=busta.encode(),
            headers={"Content-Type": "application/soap+xml; charset=utf-8"},
            auth=HTTPDigestAuth(self.utente, self.password) if accesso and self.utente else None,
        )
        if r is None:
            return None
        radice = xml(r[1])
        if accesso and (r[0] == 401 or re.search(r"NotAuthorized|FailedAuthentication", r[1])):
            raise NonAutorizzata()
        return radice if radice is not None and nome(radice) == "Envelope" and r[0] == 200 else None


DEV = 'xmlns="http://www.onvif.org/ver10/device/wsdl"'
MED = 'xmlns="http://www.onvif.org/ver10/media/wsdl"'


def onvif(base: str, host: str, utente: str, password: str) -> dict | None:
    o = Onvif(base, utente, password)
    dev = "/onvif/device_service"
    ora = o.chiama(dev, f"<GetSystemDateAndTime {DEV}/>", accesso=False)
    if ora is None or not any(nome(e) == "GetSystemDateAndTimeResponse" for e in ora.iter()):
        return None
    utc = next((e for e in ora.iter() if nome(e) == "UTCDateTime"), None)
    try:
        v = [int(valore(utc, n)) for n in ("Year", "Month", "Day", "Hour", "Minute", "Second")]
        o.scarto = datetime(*v, tzinfo=timezone.utc) - datetime.now(timezone.utc)
    except (ValueError, TypeError):
        pass
    info = o.chiama(dev, f"<GetDeviceInformation {DEV}/>")
    cap = o.chiama(dev, f"<GetCapabilities {DEV}><Category>All</Category></GetCapabilities>")
    media, gira = "/onvif/media_service", False
    for e in cap.iter() if cap is not None else []:
        if nome(e) == "Media" and valore(e, "XAddr"):
            media = urlsplit(valore(e, "XAddr")).path or media  # solo il percorso: l'host resta quello indicato
        if nome(e) == "PTZ" and valore(e, "XAddr"):
            gira = True
    profili = o.chiama(media, f"<GetProfiles {MED}/>")
    tokens = [e.get("token") for e in profili.iter() if nome(e) == "Profiles"] if profili is not None else []
    # Il servizio PTZ puo' esistere anche sulle fisse: conta se un profilo lo usa
    gira = gira and any(nome(e) == "PTZConfiguration" for e in profili.iter()) if profili is not None else False
    rtsp = ""
    if tokens and tokens[0]:
        r = o.chiama(
            media,
            f"<GetStreamUri {MED}><StreamSetup><tt:Stream>RTP-Unicast</tt:Stream><tt:Transport>"
            f"<tt:Protocol>RTSP</tt:Protocol></tt:Transport></StreamSetup>"
            f"<ProfileToken>{escape(tokens[0])}</ProfileToken></GetStreamUri>",
        )
        u = urlsplit(valore(r, "Uri"))
        if u.scheme == "rtsp":
            rtsp = f"rtsp://{host}:{u.port or 554}{u.path or '/'}" + (f"?{u.query}" if u.query else "")
    return {
        "marca": "rtsp", "produttore": valore(info, "Manufacturer"), "modello": valore(info, "Model"),
        "tipo": "static", "indirizzo": rtsp, "girevole_non_gestita": gira,
    }


# --- Solo video RTSP: percorsi usati dalle marche piu' diffuse ------------------
PERCORSI = [
    "/Streaming/Channels/101", "/h264Preview_01_main", "/cam/realmonitor?channel=1&subtype=0", "/stream1",
    "/axis-media/media.amp", "/live/ch00_0", "/live/main", "/live", "/11", "/",
]


def con_accesso(url: str, utente: str, password: str) -> str:
    if not utente:
        return url
    return url.replace("rtsp://", f"rtsp://{quote(utente, safe='')}:{quote(password, safe='')}@", 1)


def rtsp(host: str, porta: int, utente: str, password: str) -> dict | None:
    try:
        with socket.create_connection((host, porta), 3) as s:
            s.settimeout(3)
            s.sendall(f"OPTIONS rtsp://{host}:{porta}/ RTSP/1.0\r\nCSeq: 1\r\n\r\n".encode())
            if not s.recv(200).startswith(b"RTSP/"):
                return None
    except OSError:
        return None
    for p in PERCORSI:
        url = f"rtsp://{host}:{porta}{p}"
        try:
            r = subprocess.run(
                ["ffprobe", "-v", "error", "-rtsp_transport", "tcp", "-show_entries", "stream=codec_type",
                 "-of", "csv=p=0", con_accesso(url, utente, password)],
                capture_output=True, text=True, timeout=6, check=False,
            )
        except subprocess.TimeoutExpired:
            continue
        if "video" in r.stdout:
            return {"marca": "rtsp", "produttore": "", "modello": "", "tipo": "static", "indirizzo": url}
        if "401" in r.stderr or "403" in r.stderr:
            raise NonAutorizzata()
    return {"marca": "rtsp", "produttore": "", "modello": "", "tipo": "static", "indirizzo": ""}


def riconosci(host: str, porta: int | None, utente: str, password: str) -> tuple[dict | None, bool]:
    """(risultato, raggiungibile). Solleva NonAutorizzata se utente o password sono rifiutati."""
    porte = aperte(host, [porta] if porta else PORTE)
    if not porte:
        return None, False
    # Prima i protocolli delle marche gestite del tutto, poi ONVIF, poi il solo video
    web = [p for p in porte if p not in (554, 8554)]
    basi = []
    for p in web:
        for s in protocolli(p):
            if http("GET", f"{s}://{host}:{p}/") is not None:
                basi.append((s, p))
                break
    parziale = None
    for cerca in (reolink, isapi, onvif):
        for schema, p in basi:
            base = f"{schema}://{host}:{p}"
            ris = cerca(base, host, utente, password) if cerca is onvif else cerca(base, utente, password)
            if ris is None:
                continue
            log.info("Riconosciuta %s %s su %s:%s", ris["produttore"], ris["modello"], host, p)
            if cerca is not onvif:
                return ris | {"indirizzo": host, "porta": p, "protocollo": schema}, True
            if ris["indirizzo"]:
                return ris, True
            parziale = ris
    # Con ONVIF che non da' il video si cerca comunque sulle porte RTSP
    for p in [x for x in porte if x in (554, 8554) or x == porta] or aperte(host, [554, 8554]):
        ris = rtsp(host, p, utente, password)
        if ris and ris["indirizzo"]:
            return (parziale or {}) | {k: v for k, v in ris.items() if v} | {"modello": (parziale or {}).get("modello", ""), "produttore": (parziale or {}).get("produttore", "")}, True
    return None, True
