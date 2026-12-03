"""Correo saliente con bandeja de salida (`email_outbox`).

Cada correo se registra primero en la base y luego se envía en segundo plano por SMTP (Google Workspace:
smtp.gmail.com:587 con STARTTLS o :465 con SSL, y una contraseña de aplicación). Si el SMTP no está configurado, el correo queda
registrado con estado "sin_configurar" y no se envía: así el sistema funciona igual y se puede revisar qué se
habría enviado. Un fallo de correo nunca interrumpe la acción que lo originó.
"""
from __future__ import annotations

import asyncio
import html
import logging
import re
import smtplib
import ssl
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from email.message import EmailMessage
from email.utils import formataddr
from typing import Any, Callable

from app.core.config import get_settings
from app.database.connection import get_database
from app.shared.utilities.dates import utcnow

log = logging.getLogger("app.mail")

# Las pruebas reemplazan esto para no abrir conexiones reales.
Sender = Callable[[EmailMessage], None]


_conn: smtplib.SMTP | None = None
_conn_lock = threading.Lock()


def _open() -> smtplib.SMTP:
    s = get_settings()
    ctx = ssl.create_default_context()
    # 465: SSL directo (SMTPS). Otro puerto (587): conexión normal + STARTTLS.
    conn = (smtplib.SMTP_SSL(s.mail_smtp_host, s.mail_smtp_port, timeout=30, context=ctx) if s.mail_smtp_port == 465
            else smtplib.SMTP(s.mail_smtp_host, s.mail_smtp_port, timeout=30))
    if s.mail_smtp_port != 465:
        conn.starttls(context=ctx)
    if s.mail_smtp_user and s.mail_smtp_password:
        conn.login(s.mail_smtp_user, s.mail_smtp_password)
    return conn


def _close() -> None:
    global _conn
    if _conn is not None:
        try:
            _conn.quit()
        except Exception:  # noqa: BLE001
            pass
        _conn = None


def _smtp_send(msg: EmailMessage) -> None:
    """Envía reutilizando la conexión: iniciar sesión en Google para cada correo hacía que Google bloqueara los envíos."""
    global _conn
    with _conn_lock:
        for attempt in (1, 2):
            if _conn is None:
                _conn = _open()
            try:
                _conn.send_message(msg)
                return
            except (smtplib.SMTPServerDisconnected, ConnectionError, OSError):
                _close()  # la conexión se cerró por inactividad: se abre otra una vez
                if attempt == 2:
                    raise


sender: Sender = _smtp_send
_tasks: set[asyncio.Task] = set()


def render_html(title: str, paragraphs: list[str], action: tuple[str, str] | None = None) -> str:
    """Correo sencillo con la identidad institucional (azul marino y dorado). El texto se escapa."""
    body = "".join(f'<p style="margin:0 0 12px;line-height:1.5">{html.escape(p)}</p>' for p in paragraphs)
    btn = ""
    if action:
        label, url = action
        btn = (f'<p style="margin:20px 0 0"><a href="{html.escape(url, quote=True)}" style="background:#002753;color:#fff;'
               f'padding:10px 18px;border-radius:8px;text-decoration:none;font-weight:600">{html.escape(label)}</a></p>')
    return (
        '<div style="font-family:Arial,Helvetica,sans-serif;color:#1a1c1e;max-width:560px;margin:0 auto">'
        '<div style="border-bottom:3px solid #fdd000;padding:16px 0;margin-bottom:16px">'
        '<strong style="color:#002753;font-size:16px">UETS · Sistema de Solicitudes</strong></div>'
        f'<h1 style="font-size:18px;color:#002753;margin:0 0 12px">{html.escape(title)}</h1>{body}{btn}'
        '<p style="margin:24px 0 0;font-size:12px;color:#6f7480">Este es un mensaje automático; por favor no respondas a este correo.</p>'
        '</div>'
    )


async def queue_email(to: list[str], subject: str, title: str, paragraphs: list[str], *, cc: list[str] | None = None,
                      action: tuple[str, str] | None = None, context: dict[str, Any] | None = None) -> str | None:
    """Registra el correo y, si el SMTP está configurado, lo envía en segundo plano. Devuelve el id del registro."""
    to = sorted({a.strip().lower() for a in to if a and "@" in a})
    cc = sorted({a.strip().lower() for a in (cc or []) if a and "@" in a} - set(to))
    if not to:
        return None
    s = get_settings()
    text = "\n\n".join([title, *paragraphs] + ([f"{action[0]}: {action[1]}"] if action else []))
    doc = {"to": to, "cc": cc, "subject": subject, "text": text, "html": render_html(title, paragraphs, action),
           "status": "pendiente" if s.mail_enabled else "sin_configurar", "error": None, "attempts": 0,
           "context": context or {}, "createdAt": utcnow(), "sentAt": None}
    doc["priority"] = priority_of((context or {}).get("kind"))
    doc["nextAttemptAt"] = None
    try:
        res = await get_database()["email_outbox"].insert_one(doc)
    except Exception:  # noqa: BLE001 — el correo nunca interrumpe la acción principal
        log.exception("No se pudo registrar el correo")
        return None
    if s.mail_enabled:
        wake()
    return str(res.inserted_id)


# ── cola de envío ordenada ───────────────────────────────────────────────────
# Un solo trabajador envía los pendientes de a uno, con una pausa entre correos y un tope diario. Si Google responde
# que se llegó al límite o que hay que esperar, el trabajador se pausa y los correos siguen pendientes (no "fallidos").
TZ = ZoneInfo("America/Guayaquil")
MAX_ATTEMPTS = 6
# Los correos a estudiantes y representantes salen antes que los avisos a docentes (que ven todo en su panel).
PRIORITY = {"programada": 0, "negada": 0, "solicitud_creada": 1, "nueva": 2}
_worker: asyncio.Task | None = None
_wake: asyncio.Event | None = None
_pause = {"until": None, "reason": None}


def priority_of(kind: str | None) -> int:
    return PRIORITY.get(kind or "", 1)


def _today_start(now: datetime) -> datetime:
    local = now.astimezone(TZ)
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def _next_day(now: datetime) -> datetime:
    return _today_start(now) + timedelta(days=1, minutes=10)


def _clean(text: str) -> str:
    """Texto del error sin direcciones de correo (no se guardan datos personales en el registro del error)."""
    return re.sub(r"[\w.+-]+@[\w.-]+", "[correo]", text)[:180]


def classify(exc: Exception) -> tuple[str, str | None, str | None]:
    """→ (acción, código, texto). Acción: 'limite_diario' | 'esperar' | 'fallido' | 'reintentar'."""
    code = text = None
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        first = next(iter(exc.recipients.values()), (None, b""))
        code, text = str(first[0]), _clean(first[1].decode(errors="replace") if isinstance(first[1], bytes) else str(first[1]))
        return "fallido", code, text
    if isinstance(exc, smtplib.SMTPResponseException):
        code = str(exc.smtp_code)
        text = _clean(exc.smtp_error.decode(errors="replace") if isinstance(exc.smtp_error, bytes) else str(exc.smtp_error))
        low = text.lower()
        if "5.4.5" in text or "daily user sending limit" in low or "daily sending quota" in low:
            return "limite_diario", code, text
        if isinstance(exc, smtplib.SMTPAuthenticationError) or exc.smtp_code == 535:
            return "fallido", code, text  # clave o cuenta: hay que corregir el .env
        if 400 <= exc.smtp_code < 500 or "4.7." in text or "rate" in low or "too many" in low:
            return "esperar", code, text
        return "fallido", code, text
    return "reintentar", None, _clean(str(exc)) or None  # desconexión, red, tiempo de espera


def wake() -> None:
    """Despierta (o arranca) el trabajador de envío en el bucle actual."""
    global _worker, _wake
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if _wake is None or _worker is None or _worker.done() or _worker.get_loop() is not loop:
        _wake = asyncio.Event()
        _worker = loop.create_task(_run())
        _tasks.add(_worker)
        _worker.add_done_callback(_tasks.discard)
    _wake.set()


async def _sleep_or_wake(seconds: float) -> None:
    assert _wake is not None
    _wake.clear()
    try:
        await asyncio.wait_for(_wake.wait(), timeout=max(0.0, seconds))
    except asyncio.TimeoutError:
        pass


async def _run() -> None:
    col = get_database()["email_outbox"]
    loop = asyncio.get_running_loop()
    idle_rounds = 0
    while True:
        s = get_settings()
        if not s.mail_enabled:
            return
        now = utcnow()
        if _pause["until"] and _pause["until"] > now:
            await _sleep_or_wake((_pause["until"] - now).total_seconds())
            continue
        _pause.update(until=None, reason=None)
        sent_today = await col.count_documents({"status": "enviado", "sentAt": {"$gte": _today_start(now)}})
        if sent_today >= s.mail_daily_limit:
            _pause.update(until=_next_day(now), reason=f"Tope diario alcanzado ({s.mail_daily_limit} correos). Sigue mañana.")
            continue
        doc = await col.find_one_and_update(
            {"status": "pendiente", "$or": [{"nextAttemptAt": None}, {"nextAttemptAt": {"$lte": now}}]},
            {"$set": {"status": "enviando", "claimedAt": now}},
            sort=[("priority", 1), ("createdAt", 1)])
        if not doc:
            # Nada listo: se cierra la conexión y, si quedan con espera, se duerme hasta el próximo.
            await loop.run_in_executor(None, _close_quietly)
            nxt = await col.find_one({"status": "pendiente", "nextAttemptAt": {"$gt": now}}, sort=[("nextAttemptAt", 1)])
            if not nxt:
                idle_rounds += 1
                if idle_rounds > 1:
                    return  # se vuelve a arrancar con el próximo correo (wake)
                await _sleep_or_wake(1)
                continue
            await _sleep_or_wake((nxt["nextAttemptAt"].replace(tzinfo=timezone.utc) - now).total_seconds())
            continue
        idle_rounds = 0
        await _deliver(doc)
        if s.mail_send_interval:
            await asyncio.sleep(s.mail_send_interval)


def _close_quietly() -> None:
    with _conn_lock:
        _close()


def _build(doc: dict[str, Any], content: tuple[str, str] | None = None) -> EmailMessage:
    s = get_settings()
    msg = EmailMessage()
    msg["Subject"] = doc["subject"]
    msg["From"] = formataddr((s.mail_from_name, s.mail_from))
    msg["To"] = ", ".join(doc["to"])
    if s.mail_reply_to:
        msg["Reply-To"] = s.mail_reply_to
    if doc.get("cc"):
        msg["Cc"] = ", ".join(doc["cc"])
    msg.set_content(content[0] if content else doc["text"])
    msg.add_alternative(content[1] if content else doc["html"], subtype="html")
    return msg


async def _deliver(doc: dict[str, Any]) -> None:
    col = get_database()["email_outbox"]
    oid = doc["_id"]
    try:
        await asyncio.get_running_loop().run_in_executor(None, sender, _build(doc))
        await col.update_one({"_id": oid}, {"$set": {"status": "enviado", "sentAt": utcnow(), "error": None, "errorCode": None,
                                                     "errorText": None}, "$inc": {"attempts": 1}})
        return
    except Exception as exc:  # noqa: BLE001
        action, code, text = classify(exc)
        name = type(exc).__name__
    now = utcnow()
    attempts = int(doc.get("attempts") or 0) + 1
    base = {"error": name, "errorCode": code, "errorText": text, "lastErrorAt": now}
    log.warning("Correo no enviado (%s %s): %s", name, code or "", action)
    if action == "limite_diario":
        # No es culpa del correo: vuelve a la cola y se pausa hasta mañana.
        _pause.update(until=_next_day(now), reason="Google indicó que se alcanzó el límite diario de envío de la cuenta. Sigue mañana.")
        await col.update_one({"_id": oid}, {"$set": {**base, "status": "pendiente", "nextAttemptAt": None}})
    elif action == "esperar" and attempts < MAX_ATTEMPTS:
        _pause.update(until=now + timedelta(minutes=15), reason="Google pidió esperar antes de seguir enviando (envío temporalmente limitado).")
        await col.update_one({"_id": oid}, {"$set": {**base, "status": "pendiente", "nextAttemptAt": now + timedelta(minutes=15)},
                                            "$inc": {"attempts": 1}})
    elif action == "reintentar" and attempts < MAX_ATTEMPTS:
        await col.update_one({"_id": oid}, {"$set": {**base, "status": "pendiente",
                                                     "nextAttemptAt": now + timedelta(minutes=2 ** attempts)}, "$inc": {"attempts": 1}})
    else:
        await col.update_one({"_id": oid}, {"$set": {**base, "status": "fallido"}, "$inc": {"attempts": 1}})
        if name == "SMTPAuthenticationError":
            # Si la clave está mal, fallarán todos: se pausa para no insistir.
            _pause.update(until=now + timedelta(minutes=30), reason="Google rechazó la cuenta o la clave (revisa el .env y reinicia).")


async def stop() -> None:
    """Apagado: detiene el trabajador; lo que esté en curso vuelve a "pendiente" al próximo arranque."""
    if _worker and not _worker.done():
        _worker.cancel()
        await asyncio.gather(_worker, return_exceptions=True)
    _close_quietly()


KIND_LABELS = {"nueva": "Avisos a docentes", "solicitud_creada": "Confirmaciones al representante",
               "programada": "Evaluaciones programadas", "negada": "Materias negadas"}


async def queue_status() -> dict[str, Any]:
    """Resumen para el panel: enviados hoy frente al tope, pausa, pendientes por tipo y causas de los fallidos."""
    s = get_settings()
    col = get_database()["email_outbox"]
    now = utcnow()
    sent_today = await col.count_documents({"status": "enviado", "sentAt": {"$gte": _today_start(now)}})
    by_kind = [{"kind": d["_id"] or "otro", "label": KIND_LABELS.get(d["_id"] or "", "Otros"), "status": d["st"], "n": d["n"]}
               async for d in col.aggregate([{"$match": {"status": {"$in": ["pendiente", "fallido", "enviando"]}}},
                                             {"$group": {"_id": {"k": "$context.kind", "s": "$status"}, "n": {"$sum": 1}}},
                                             {"$project": {"_id": "$_id.k", "st": "$_id.s", "n": 1}}])]
    errors = [{"error": d["_id"]["e"], "code": d["_id"]["c"], "hint": error_hint(d["_id"]["e"]), "n": d["n"]}
              async for d in col.aggregate([{"$match": {"status": "fallido"}},
                                            {"$group": {"_id": {"e": "$error", "c": "$errorCode"}, "n": {"$sum": 1}}},
                                            {"$sort": {"n": -1}}, {"$limit": 8}])]
    pending = await col.count_documents({"status": {"$in": ["pendiente", "enviando"]}})
    if s.mail_enabled and pending and (_worker is None or _worker.done()):
        wake()  # por si el trabajador no estaba activo
    paused = _pause["until"] if _pause["until"] and _pause["until"] > now else None
    return {"sentToday": sent_today, "dailyLimit": s.mail_daily_limit, "interval": s.mail_send_interval,
            "pending": pending, "pausedUntil": paused, "pauseReason": _pause["reason"] if paused else None,
            "daysToFinish": -(-pending // s.mail_daily_limit) if pending and s.mail_daily_limit else 0,
            "byKind": by_kind, "errors": errors}


# Causa probable de cada tipo de error (se guarda solo el tipo, nunca credenciales).
ERROR_HINTS = {
    "SMTPAuthenticationError": "Google rechazó el usuario o la clave. Revisa MAIL_SMTP_USER y que MAIL_SMTP_PASSWORD sea una "
                               "contraseña de aplicación vigente de esa cuenta (16 letras, sin espacios).",
    "SMTPSenderRefused": "Google no permite enviar con ese remitente. MAIL_FROM debe ser la misma cuenta de MAIL_SMTP_USER "
                         "(o un alias autorizado de ella).",
    "SMTPRecipientsRefused": "El servidor rechazó la dirección del destinatario (correo inexistente o mal escrito).",
    "SMTPDataError": "Google no aceptó el mensaje. Si el código es 550 o 421 con 5.4.5/4.7.0, se alcanzó el límite de envío de la "
                     "cuenta: la cola espera y sigue sola al día siguiente.",
    "SMTPResponseException": "El servidor de correo respondió con un error temporal; la cola lo reintenta.",
    "SMTPNotSupportedError": "El servidor no acepta ese modo de conexión. Con el puerto 465 se usa SSL; con 587, STARTTLS.",
    "SMTPServerDisconnected": "El servidor cerró la conexión. Revisa que el puerto (465 o 587) corresponda al servidor.",
    "SSLError": "Falló la conexión segura. Con smtp.gmail.com usa el puerto 465 (SSL) o 587 (STARTTLS).",
    "gaierror": "No se encontró el servidor de correo: revisa MAIL_SMTP_HOST o la conexión a internet del servidor.",
    "TimeoutError": "No hubo respuesta del servidor de correo: la red o el firewall pueden estar bloqueando el puerto.",
    "timeout": "No hubo respuesta del servidor de correo: la red o el firewall pueden estar bloqueando el puerto.",
    "ConnectionRefusedError": "El servidor de correo rechazó la conexión en ese puerto.",
    "OSError": "No se pudo conectar con el servidor de correo (red o firewall).",
}


def error_hint(error: str | None) -> str | None:
    if not error:
        return None
    return ERROR_HINTS.get(error, f"Error de envío ({error}).")


def config_summary() -> dict[str, Any]:
    s = get_settings()
    return {"enabled": s.mail_enabled, "host": s.mail_smtp_host, "port": s.mail_smtp_port, "user": s.mail_smtp_user,
            "passwordSet": bool(s.mail_smtp_password), "from": s.mail_from, "fromName": s.mail_from_name,
            "replyTo": s.mail_reply_to, "mode": "SSL" if s.mail_smtp_port == 465 else "STARTTLS"}


async def send_test(to: str) -> dict[str, Any]:
    """Envía un correo de prueba en el momento y devuelve el resultado (para la página de Configuración)."""
    s = get_settings()
    if not s.mail_enabled:
        return {"ok": False, "error": "sin_configurar", "hint": "Falta MAIL_SMTP_HOST o MAIL_FROM en el .env del backend."}
    msg = EmailMessage()
    msg["Subject"] = "Correo de prueba · Sistema de Solicitudes UETS"
    msg["From"] = formataddr((s.mail_from_name, s.mail_from))
    msg["To"] = to
    if s.mail_reply_to:
        msg["Reply-To"] = s.mail_reply_to
    paragraphs = ["Si recibes este mensaje, el envío de correos del sistema está bien configurado."]
    msg.set_content("\n\n".join(["Correo de prueba", *paragraphs]))
    msg.add_alternative(render_html("Correo de prueba", paragraphs), subtype="html")
    try:
        await asyncio.get_running_loop().run_in_executor(None, sender, msg)
    except Exception as exc:  # noqa: BLE001
        name = type(exc).__name__
        log.warning("Correo de prueba no enviado (%s)", name)
        return {"ok": False, "error": name, "hint": error_hint(name)}
    return {"ok": True}


async def retry_failed() -> int:
    """Devuelve a la cola los correos que fallaron: salen de a uno, con el tope diario (no todos a la vez)."""
    if not get_settings().mail_enabled:
        return 0
    col = get_database()["email_outbox"]
    q = {"status": {"$in": ["fallido", "sin_configurar"]}}
    n = await col.count_documents(q)
    if n:
        for kind, pr in PRIORITY.items():
            await col.update_many({**q, "context.kind": kind}, {"$set": {"priority": pr}})
        await col.update_many({**q, "priority": None}, {"$set": {"priority": 1}})
        await col.update_many(q, {"$set": {"status": "pendiente", "nextAttemptAt": None, "attempts": 0, "error": None}})
    _pause.update(until=None, reason=None)
    wake()
    return n


async def discard_old_teacher_notices(days: int = 2) -> int:
    """Avisos a docentes ("nueva solicitud") de hace más de N días que no salieron: se marcan como descartados (no se
    borran). Los docentes ya ven esas solicitudes y sus avisos en su panel."""
    col = get_database()["email_outbox"]
    res = await col.update_many({"context.kind": "nueva", "status": {"$in": ["fallido", "pendiente", "sin_configurar"]},
                                 "createdAt": {"$lt": utcnow() - timedelta(days=days)}},
                                {"$set": {"status": "descartado", "discardedAt": utcnow()}})
    return res.modified_count


async def recover_stuck() -> None:
    """Al arrancar: los que quedaron "enviando" (reinicio a mitad de un envío) vuelven a la cola."""
    col = get_database()["email_outbox"]
    await col.update_many({"status": "enviando"}, {"$set": {"status": "pendiente"}})
    if get_settings().mail_enabled and await col.find_one({"status": "pendiente"}, {"_id": 1}):
        wake()


async def drain() -> None:
    """Espera los envíos en curso (pruebas y apagado ordenado)."""
    if _tasks:
        await asyncio.gather(*list(_tasks), return_exceptions=True)
