"""Rutas públicas de sistema: estado de mantenimiento y salud."""
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from app.core.dependencies import AuthUser, client_ip, optional_user, require_superadmin
from app.core.exceptions import BadRequest
from app.modules.audit.service import log_user_event
from app.modules.system import submission_window as sw

from app.database.connection import database, get_database
from app.modules.system.service import get_maintenance

router = APIRouter(tags=["sistema"])


@router.get("/system/maintenance")
async def maintenance():
    m = await get_maintenance()
    return {"enabled": m["enabled"], "message": m["message"]}


@router.get("/health")
async def health():
    try:
        await get_database().command("ping")
        db_ok = True
    except Exception:  # noqa: BLE001
        db_ok = False
    return {"status": "ok" if db_ok else "degraded", "database": db_ok, "transactions": database.supports_transactions}


@router.get("/system/submission-window")
async def submission_window(user: AuthUser | None = Depends(optional_user)):
    """Estado del envío (público: lo usa el formulario). A un estudiante con permiso especial le sale abierto."""
    w = await sw.window_for_user(user.oid) if user and user.role == "STUDENT" else await sw.get_window()
    return {k: w[k] for k in ("configured", "open", "state", "start", "end", "message", "trimestre", "passUntil")}


class WindowIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    start: str | None = Field(None, max_length=40)
    end: str | None = Field(None, max_length=40)
    trimestre: str | None = Field(None, max_length=40)


@router.put("/system/submission-window")
async def set_submission_window(body: WindowIn, request: Request, user: AuthUser = Depends(require_superadmin)):
    """Periodo de envío (solo SUPERADMIN): desde, hasta y el trimestre que aparece en el comprobante."""
    from app.modules.limits.service import parse_local
    if not (body.start and body.end):
        raise BadRequest("Indica desde y hasta cuándo se pueden enviar solicitudes.")
    start, end = parse_local(body.start), parse_local(body.end)
    if start >= end:
        raise BadRequest("La fecha de cierre debe ser posterior a la de inicio.")
    if body.trimestre not in TRIMESTRES:
        raise BadRequest("Elige el trimestre (aparece en el comprobante).")
    w = await sw.set_window(start, end, user.user_id, body.trimestre)
    await log_user_event("SUBMISSION_WINDOW_UPDATED", actor_id=user.user_id, actor_email=user.email or user.username,
                         actor_role=user.role, actor_ip=client_ip(request),
                         metadata={"start": w["start"], "end": w["end"], "trimestre": w["trimestre"]})
    return w


TRIMESTRES = ("Primer trimestre", "Segundo trimestre", "Tercer trimestre")
