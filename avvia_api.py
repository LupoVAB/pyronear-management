"""API di Pyronear con il bot Telegram personalizzato: allarmi in italiano con foto,
posizione stimata e pulsanti per classificare; raccolta degli esempi classificati.

Si sostituisce il solo invio a Telegram, webhook e Slack restano quelli originali.
La configurazione (/condivisi/telegram.json) si modifica dal sito, pagina Telegram.
"""
import asyncio
import io
import json
import logging
import shutil
from contextlib import asynccontextmanager
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import geo
import requests
from anyio import to_thread
from app.api.api_v1.endpoints.detections import _extract_bbox_strings, _parse_bbox
from app.core.config import settings
from app.core.security import create_access_token
from app.crud import AlertCRUD, CameraCRUD, DetectionCRUD, SequenceCRUD
from app.db import session_factory
from app.main import app
from app.models import Camera, Detection, Sequence, User, UserRole
from app.services import validation
from app.services.storage import s3_service
from PIL import Image, ImageDraw
from sqlmodel import select

log = logging.getLogger("uvicorn.error")
CONFIG, RICHIESTE, ESEMPI = (geo.DATI / n for n in ("telegram.json", "telegram_richieste.json", "esempi"))
ROSSO = (255, 40, 40)
PUNTI = ["nord", "nord-est", "est", "sud-est", "sud", "sud-ovest", "ovest", "nord-ovest"]
ETICHETTE = {
    "i": ("wildfire_smoke", "🔥 Incendio"), "a": ("other_smoke", "💨 Altro fumo"), "f": ("other", "❌ Falso allarme"),
}
MASSIMO_ESEMPI = 10  # foto per ogni allarme
originale = validation._notify_for_sequence
svegliare_esempi = asyncio.Event()


def config() -> dict:
    return {"token": "", "destinatari": [], "foto": True, "mappa": True, "sicurezza_minima": 0, "silenziate": []} | geo.leggi_json(CONFIG, {})


def telegram(token: str, metodo: str, attesa: float = 20, **kw) -> dict | None:
    """Risposta di Telegram. Nei log mai l'indirizzo, che contiene il token."""
    try:
        r = requests.post(f"https://api.telegram.org/bot{token}/{metodo}", timeout=attesa, **kw)
        d = r.json()
        if d.get("ok"):
            return d
        log.error("Telegram %s: %s %s", metodo, r.status_code, d.get("description"))
    except (requests.RequestException, ValueError) as e:
        log.error("Telegram %s: %s", metodo, type(e).__name__)
    return None


# --- Foto ------------------------------------------------------------------------
def scarica(organizzazione: int, chiave: str) -> bytes:
    b = s3_service.get_bucket(s3_service.resolve_bucket_name(organizzazione))
    return b._s3.get_object(Bucket=b.name, Key=chiave)["Body"].read()


def riquadro(bbox: str) -> tuple[float, float, float, float]:
    return _parse_bbox(_extract_bbox_strings(bbox)[0])[:4]


def disegna(dati: bytes, bbox: str) -> bytes:
    """Riquadro sul fumo e, nell'angolo opposto, il suo ingrandimento."""
    im = Image.open(io.BytesIO(dati)).convert("RGB")
    w, h = im.size
    x0, y0, x1, y1 = riquadro(bbox)
    x0, x1, y0, y1 = x0 * w, x1 * w, y0 * h, y1 * h
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    lato = min(max(x1 - x0, y1 - y0, w * 0.06) * 2, h)
    a, b = min(max(cx - lato / 2, 0), w - lato), min(max(cy - lato / 2, 0), h - lato)
    zoom = im.crop((int(a), int(b), int(a + lato), int(b + lato)))
    spessore, z = max(3, w // 320), int(h * 0.42)
    m = spessore * 2
    ImageDraw.Draw(im).rectangle((x0 - m, y0 - m, x1 + m, y1 + m), outline=ROSSO, width=spessore)
    if lato < h * 0.8:
        angolo = (0 if cx > w / 2 else w - z, 0 if cy > h / 2 else h - z)
        im.paste(zoom.resize((z, z), Image.Resampling.LANCZOS), angolo)
        ImageDraw.Draw(im).rectangle((*angolo, angolo[0] + z - 1, angolo[1] + z - 1), outline=ROSSO, width=spessore)
    out = io.BytesIO()
    im.save(out, "JPEG", quality=88)
    return out.getvalue()


# --- Posizione -------------------------------------------------------------------
def km(m: float) -> str:
    return f"{m / 1000:.1f}".replace(".", ",") if m < 9950 else f"{m / 1000:.0f}"


def posizione(cam, seq, det, allarme) -> tuple[float | None, list[str], dict | None]:
    """(azimut, righe del messaggio, dati per la mappina)."""
    az, lat, lon = seq.sequence_azimuth, cam.lat, cam.lon
    incrocio = (allarme.lat, allarme.lon) if allarme and allarme.lat is not None else None
    t = geo.leggi_json(geo.TARATURE, {}).get(str(det.pose_id))
    s = None
    if t:
        x0, _, x1, y1 = riquadro(det.bbox)
        try:
            s = geo.stima(t, (x0 + x1) / 2, y1)
            az, lat, lon = s["azimut"], t["lat"], t["lon"]
        except Exception as e:  # terreno non scaricabile: si avvisa lo stesso
            log.error("Posizione non calcolata: %s", type(e).__name__)
    if az is None:
        return None, [], None
    aperto = max(1.0, (seq.cone_angle or 0) / 2, s["errore"] if s else 0)
    disegno = {"lat": lat, "lon": lon, "az": az, "apertura": aperto}
    if incrocio:
        return az, [f"📌 {incrocio[0]:.5f}, {incrocio[1]:.5f} (incrocio di più telecamere)",
                    f"https://maps.google.com/?q={incrocio[0]:.5f},{incrocio[1]:.5f}"], disegno | {"punto": incrocio}
    if s is None:
        return az, ["📌 Posizione non stimata: " + ("terreno non disponibile" if t else "telecamera non tarata")], disegno
    disegno |= {"vicino": s["vicino"], "lontano": s["lontano"]}
    if s["distanza"] is None:
        return az, [f"📌 Dietro l'ultimo crinale visibile: a più di {km(s['vicino'])} km"], disegno
    fino = f"tra {km(s['vicino'])} e {km(s['lontano'])} km" if s["lontano"] else f"a più di {km(s['vicino'])} km"
    return az, [f"📌 {s['lat']:.5f}, {s['lon']:.5f} (stima da una telecamera, {fino})",
                f"https://maps.google.com/?q={s['lat']:.5f},{s['lon']:.5f}"], disegno | {"punto": (s["lat"], s["lon"])}


# --- Invio -----------------------------------------------------------------------
def tastiera(seq_id: int, scelta: str | None = None) -> str:
    return json.dumps({"inline_keyboard": [[
        {"text": ("✅ " if k == scelta else "") + n, "callback_data": f"e:{seq_id}:{k}"} for k, (_, n) in ETICHETTE.items()
    ]]})


def spedisci(c: dict, testo: str, seq_id: int, immagine: tuple | None, disegno: dict | None) -> None:
    foto = None
    if immagine:
        try:
            foto = disegna(scarica(*immagine[:2]), immagine[2])
        except Exception as e:  # la foto non deve mai impedire l'avviso
            log.error("Foto dell'allarme: %s", type(e).__name__)
    arrivati = []
    for d in c["destinatari"]:
        base = {"chat_id": d["id"]} | ({"reply_markup": tastiera(seq_id)} if d.get("classifica") else {})
        r = telegram(c["token"], "sendPhoto", 30, data=base | {"caption": testo}, files={"photo": ("allarme.jpg", foto, "image/jpeg")}) if foto else None
        r = r or telegram(c["token"], "sendMessage", data=base | {"text": testo})
        if r:
            arrivati.append((d["id"], r["result"]["message_id"]))
    if disegno and c["mappa"] and arrivati:  # dopo, per non ritardare l'allarme
        try:
            m = geo.mappa(**disegno)
        except Exception as e:
            log.error("Mappina: %s", type(e).__name__)
            return
        for chat, messaggio in arrivati:
            telegram(c["token"], "sendPhoto", 30, data={"chat_id": chat, "reply_to_message_id": messaggio, "disable_notification": True},
                     files={"photo": ("mappa.jpg", m, "image/jpeg")})


async def avvisa(sequence_id: int, organization_id: int, alert_id: int | None) -> None:
    c = await to_thread.run_sync(config)
    if not c["token"] or not c["destinatari"]:
        return
    try:
        async with session_factory() as sessione:
            seq = await SequenceCRUD(sessione).get(sequence_id)
            det = await DetectionCRUD(sessione).get_latest_with_bbox(sequence_id)
            cam = await CameraCRUD(sessione).get(seq.camera_id) if seq else None
            allarme = await AlertCRUD(sessione).get(alert_id) if alert_id else None
            if not (seq and det and cam) or seq.completion_suppress_notifications:
                return
            if cam.id in c["silenziate"] or (seq.max_conf or 0) * 100 < c["sicurezza_minima"]:
                log.info("Allarme %s non inviato a Telegram per configurazione", sequence_id)
                return
            az, righe_pos, disegno = await to_thread.run_sync(posizione, cam, seq, det, allarme)
            ora = det.created_at.replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo("Europe/Rome"))
            righe = ["🔥 Possibile fumo rilevato", f"📷 {cam.name}", f"🕒 {ora:%d/%m/%Y %H:%M:%S}"]
            if az is not None:
                righe.append(f"🧭 Direzione {az:.0f}° ({PUNTI[round(az / 45) % 8]})")
            righe += righe_pos
            if seq.max_conf is not None:
                righe.append(f"📊 Sicurezza {seq.max_conf:.0%}")
            righe.append(f"🔎 {settings.PLATFORM_URL.rstrip('/')}/" + (f"alert/{alert_id}" if alert_id else ""))
            immagine = (organization_id, det.bucket_key, det.bbox) if c["foto"] else None
        await to_thread.run_sync(spedisci, c, "\n".join(righe), sequence_id, immagine, disegno)
    except Exception:
        log.exception("Avviso Telegram fallito per la sequenza %s", sequence_id)


async def notifica(sequence_id: int, organization_id: int, alert_id: int | None) -> None:
    await avvisa(sequence_id, organization_id, alert_id)
    await originale(sequence_id, organization_id, alert_id)


validation._notify_for_sequence = notifica
validation.telegram_client = SimpleNamespace(is_enabled=False)  # gia' inviato qui sopra


# --- Ascolto: pulsanti e richieste di iscrizione ------------------------------------
async def etichetta(seq_id: int, valore: str) -> bool:
    """Passa dall'API, che aggiorna anche gli allarmi collegati."""
    async with session_factory() as s:
        u = (await s.exec(select(User).where(User.role == UserRole.ADMIN))).first()
    token = create_access_token({"sub": str(u.id), "scopes": ["admin"], "organization_id": u.organization_id}, 2)
    r = await to_thread.run_sync(lambda: requests.patch(
        f"http://127.0.0.1:5050{settings.API_V1_STR}/sequences/{seq_id}/label",
        json={"is_wildfire": valore}, headers={"Authorization": f"Bearer {token}"}, timeout=20))
    if not r.ok:
        log.error("Classificazione %s rifiutata: %s", seq_id, r.status_code)
    return r.ok


async def pulsante(c: dict, q: dict) -> None:
    m = q.get("message") or {}
    chat = (m.get("chat") or {}).get("id")
    d = next((d for d in c["destinatari"] if d["id"] == chat), None)
    parti = str(q.get("data")).split(":")
    if not d or not d.get("classifica") or len(parti) != 3 or parti[0] != "e" or not parti[1].isdigit() or parti[2] not in ETICHETTE:
        risposta = "Non sei autorizzato a classificare."
    else:
        valore, testo = ETICHETTE[parti[2]]
        if await etichetta(int(parti[1]), valore):
            risposta = f"Salvato: {testo}"
            svegliare_esempi.set()
            await to_thread.run_sync(lambda: telegram(c["token"], "editMessageReplyMarkup", data={
                "chat_id": chat, "message_id": m["message_id"], "reply_markup": tastiera(int(parti[1]), parti[2])}))
        else:
            risposta = "Non salvato: l'allarme non esiste più."
    await to_thread.run_sync(lambda: telegram(c["token"], "answerCallbackQuery", data={"callback_query_id": q["id"], "text": risposta}))


def messaggio(c: dict, m: dict) -> None:
    chat = m["chat"]
    if not str(m.get("text", "")).startswith("/start"):
        return
    if any(d["id"] == chat["id"] for d in c["destinatari"]):
        testo = "Sei già collegato: qui ricevi gli allarmi fumo."
    else:
        r = geo.leggi_json(RICHIESTE, [])
        if any(x["id"] == chat["id"] for x in r) or len(r) >= 50:
            return
        nome = chat.get("title") or " ".join(filter(None, (chat.get("first_name"), chat.get("last_name"))))
        geo.scrivi_json(RICHIESTE, [*r, {"id": chat["id"], "nome": nome[:80], "tipo": chat["type"]}])
        testo = "Richiesta ricevuta. Un amministratore deve approvarla dal sito."
    telegram(c["token"], "sendMessage", data={"chat_id": chat["id"], "text": testo})


async def ascolta() -> None:
    ultimo, token = 0, ""
    while True:
        try:
            c = await to_thread.run_sync(config)
            if c["token"] != token:
                ultimo, token = 0, c["token"]
            if not token:
                await asyncio.sleep(10)
                continue
            r = await to_thread.run_sync(lambda: telegram(token, "getUpdates", 40, json={
                "offset": ultimo, "timeout": 25, "allowed_updates": ["message", "callback_query"]}))
            if r is None:
                await asyncio.sleep(15)
                continue
            c = await to_thread.run_sync(config)  # puo' essere cambiata durante l'attesa
            for u in r["result"]:
                ultimo = u["update_id"] + 1
                try:
                    if "callback_query" in u:
                        await pulsante(c, u["callback_query"])
                    elif "message" in u:
                        await to_thread.run_sync(messaggio, c, u["message"])
                except Exception as e:
                    log.error("Messaggio Telegram ignorato: %s", type(e).__name__)
        except Exception as e:
            log.error("Ascolto Telegram: %s", type(e).__name__)
            await asyncio.sleep(15)


# --- Esempi per un futuro addestramento ----------------------------------------------
def salva_esempi(seq_id: int, cartella: str, organizzazione: int, foto: list[tuple[str, str]]) -> None:
    """esempi/<etichetta>/<sequenza>/: immagini e riquadri in formato YOLO (vuoti = niente fumo)."""
    qui = ESEMPI / cartella / str(seq_id)
    for altra in ESEMPI.glob(f"*/{seq_id}"):
        if altra != qui:
            shutil.rmtree(altra)
    if (qui / "completo").exists():
        return
    qui.mkdir(parents=True, exist_ok=True)
    for i, (chiave, bbox) in enumerate(foto):
        dati = scarica(organizzazione, chiave)
        x0, y0, x1, y1 = riquadro(bbox)
        (qui / f"{i:02}.jpg").write_bytes(dati)
        etichette = "" if cartella == "other" else f"0 {(x0 + x1) / 2:.6f} {(y0 + y1) / 2:.6f} {x1 - x0:.6f} {y1 - y0:.6f}\n"
        (qui / f"{i:02}.txt").write_text(etichette)
        (qui / f"{i:02}.rilevato").write_text(bbox)
    (qui / "completo").touch()


async def raccogli() -> None:
    while True:
        try:
            async with session_factory() as s:
                for seq, org in (await s.exec(select(Sequence, Camera.organization_id).join(Camera, Camera.id == Sequence.camera_id)
                                              .where(Sequence.is_wildfire.is_not(None)))).all():
                    cartella = getattr(seq.is_wildfire, "value", seq.is_wildfire)
                    if (ESEMPI / cartella / str(seq.id) / "completo").exists():
                        continue
                    det = (await s.exec(select(Detection.bucket_key, Detection.bbox).where(Detection.sequence_id == seq.id)
                                        .where(Detection.bbox != "[]").order_by(Detection.created_at))).all()
                    passo = max(1, -(-len(det) // MASSIMO_ESEMPI))
                    await to_thread.run_sync(salva_esempi, seq.id, cartella, org, [tuple(d) for d in det[::passo]])
        except Exception as e:
            log.error("Raccolta esempi: %s", type(e).__name__)
        svegliare_esempi.clear()
        try:
            await asyncio.wait_for(svegliare_esempi.wait(), 600)
        except TimeoutError:
            pass


ciclo_originale = app.router.lifespan_context


@asynccontextmanager
async def ciclo(a):
    async with ciclo_originale(a) as stato:
        compiti = [asyncio.create_task(ascolta()), asyncio.create_task(raccogli())]
        try:
            yield stato
        finally:
            for t in compiti:
                t.cancel()


app.router.lifespan_context = ciclo
