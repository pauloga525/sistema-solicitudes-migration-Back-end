"""Periodo de envío: desde y hasta cuándo los estudiantes pueden enviar solicitudes (lo define el SUPERADMIN).

Es la única fecha que rige el envío (ya no hay calendario de aportes ni ventanas por aporte). Sin fechas
definidas no se puede enviar. El cupo por nivel y "una materia por periodo" se cuentan dentro de estas fechas.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.core.exceptions import AppError
from app.modules.limits.service import _utc, fmt_local, to_local
from app.modules.system.service import get_settings_doc, update_settings
from app.shared.utilities.dates import utcnow


async def active_pass(user_id: Any, now: datetime | None = None) -> dict[str, Any] | None:
    """Permiso especial vigente del estudiante: puede enviar aunque el periodo general esté cerrado."""
    if not user_id:
        return None
    from app.database.connection import get_database
    return await get_database()["submission_passes"].find_one(
        {"studentUserId": user_id, "active": True, "until": {"$gt": now or utcnow()}}, sort=[("until", -1)])


async def get_window(now: datetime | None = None, user_id: Any = None) -> dict[str, Any]:
    s = await get_settings_doc()
    start, end = s.get("submissionStart"), s.get("submissionEnd")
    now = now or utcnow()
    configured = bool(start and end)
    is_open = configured and (_utc(start) <= now <= _utc(end))
    state = "sin_fechas" if not configured else ("abierto" if is_open else ("proximo" if now < _utc(start) else "cerrado"))
    return {"configured": configured, "open": is_open, "state": state,
            "start": to_local(start) if start else None, "end": to_local(end) if end else None,
            "message": None if is_open else (closed_message(start, end, now) if configured else
                                             "La institución todavía no definió las fechas para enviar solicitudes."),
            "trimestre": s.get("submissionTrimestre"), "updatedAt": s.get("submissionUpdatedAt"),
            "passUntil": None}


def closed_message(start: datetime, end: datetime, now: datetime) -> str:
    if now < _utc(start):
        return (f"El envío de solicitudes todavía no está habilitado. Estará disponible del {fmt_local(start)} "
                f"al {fmt_local(end)}.")
    return f"El envío de solicitudes está cerrado. Estuvo habilitado del {fmt_local(start)} al {fmt_local(end)}."


async def window_for_user(user_id: Any) -> dict[str, Any]:
    """Estado del envío para un estudiante: el general o, si está cerrado, su permiso especial."""
    w = await get_window()
    if not w["open"] and w["configured"]:
        p = await active_pass(user_id)
        if p:
            w.update({"open": True, "state": "permiso", "message": None, "passUntil": to_local(p["until"])})
    return w


async def assert_open(user_id: Any = None) -> None:
    w = await window_for_user(user_id) if user_id else await get_window()
    if not w["open"]:
        raise AppError(400, w["message"], code="SUBMISSION_CLOSED")


async def set_window(start: datetime | None, end: datetime | None, actor_id: str, trimestre: str | None = None) -> dict[str, Any]:
    await update_settings({"submissionStart": start, "submissionEnd": end, "submissionTrimestre": trimestre,
                           "submissionUpdatedAt": utcnow(), "submissionUpdatedBy": actor_id})
    return await get_window()
