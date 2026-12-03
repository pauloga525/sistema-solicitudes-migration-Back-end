"""Cola de correo ordenada: clasificación de errores de Google, tope diario y pausa sin "quemar" los pendientes."""
from __future__ import annotations

import asyncio
import smtplib
from dataclasses import replace

from tests.test_docentes import importar
from tests.conftest import register_student


def test_clasificacion_de_errores():
    from app.modules.mail.service import _clean, classify
    assert classify(smtplib.SMTPDataError(550, b"5.4.5 Daily user sending limit exceeded."))[0] == "limite_diario"
    assert classify(smtplib.SMTPDataError(421, b"4.7.0 Try again later, closing connection."))[0] == "esperar"
    assert classify(smtplib.SMTPAuthenticationError(535, b"5.7.8 Username and Password not accepted"))[0] == "fallido"
    assert classify(smtplib.SMTPRecipientsRefused({"x@y.com": (550, b"5.1.1 no existe x@y.com")}))[0] == "fallido"
    assert classify(smtplib.SMTPServerDisconnected("se cerró"))[0] == "reintentar"
    assert classify(TimeoutError())[0] == "reintentar"
    assert "@" not in _clean("rechazado juan.perez@uets.edu.ec por política")


def test_tope_diario_y_limite_de_google(client, superadmin, aporte_activo, mongo, monkeypatch):
    from app.core import config
    from app.modules.mail import service as mail
    s = replace(config.get_settings(), mail_smtp_host="smtp.gmail.com", mail_from="notificaciones@uets.edu.ec", mail_daily_limit=1)
    monkeypatch.setattr(mail, "get_settings", lambda: s)
    sent = []
    monkeypatch.setattr(mail, "sender", lambda m: sent.append(m))
    importar(superadmin, exclude=["RUIZ CHACON BYRON GEOVANY"])
    st = register_student(client)
    st.post("/me/requests", json={"requestType": "proceso_mejora", "representativeLinkId": st.link_id,
                                  "payload": {"subjects": ["Matemática"]}})
    for _ in range(60):
        if mongo.email_outbox.find_one({"status": "enviado"}):
            break
        asyncio.run(asyncio.sleep(0.05))
    asyncio.run(asyncio.sleep(0.3))
    # tope de 1 por día: sale uno y el resto espera a mañana (sigue pendiente, no fallido)
    assert len(sent) == 1 and mongo.email_outbox.count_documents({"status": "pendiente"}) >= 1
    assert not mongo.email_outbox.find_one({"status": "fallido"})
    q = superadmin.get("/superadmin/mail/status").json()["queue"]
    assert q["sentToday"] == 1 and q["dailyLimit"] == 1 and q["pausedUntil"] and "Tope diario" in q["pauseReason"]
    assert "@" not in str(q)

    # Google responde "límite diario": el correo vuelve a la cola y no se marca como fallido
    def limite(m):
        raise smtplib.SMTPDataError(550, b"5.4.5 Daily user sending limit exceeded.")
    s2 = replace(s, mail_daily_limit=1000)
    monkeypatch.setattr(mail, "get_settings", lambda: s2)
    monkeypatch.setattr(mail, "sender", limite)
    superadmin.post("/superadmin/mail/retry-failed")  # también reanuda la cola
    for _ in range(60):
        if mongo.email_outbox.find_one({"errorCode": "550"}):
            break
        asyncio.run(asyncio.sleep(0.05))
    doc = mongo.email_outbox.find_one({"errorCode": "550"})
    assert doc and doc["status"] == "pendiente"
    assert "límite diario" in superadmin.get("/superadmin/mail/status").json()["queue"]["pauseReason"]


def test_descartar_avisos_viejos_a_docentes(client, superadmin, mongo):
    from datetime import datetime, timedelta, timezone
    old = datetime.now(timezone.utc) - timedelta(days=5)
    mongo.email_outbox.insert_many([
        {"to": ["d@uets.edu.ec"], "status": "fallido", "context": {"kind": "nueva"}, "createdAt": old},
        {"to": ["r@gmail.com"], "status": "fallido", "context": {"kind": "solicitud_creada"}, "createdAt": old},
        {"to": ["d2@uets.edu.ec"], "status": "fallido", "context": {"kind": "nueva"}, "createdAt": datetime.now(timezone.utc)}])
    assert superadmin.post("/superadmin/mail/discard-teacher-notices", json={"days": 2}).json()["discarded"] == 1
    assert mongo.email_outbox.count_documents({}) == 3  # no se borra nada
    assert mongo.email_outbox.find_one({"to": "d@uets.edu.ec"})["status"] == "descartado"
    assert mongo.email_outbox.find_one({"to": "r@gmail.com"})["status"] == "fallido"
