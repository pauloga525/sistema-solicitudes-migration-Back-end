"""Base de estudiantes (SUPERADMIN): importar el Excel de secretaría y ver su estado.

Importar no toca a los estudiantes que ya registraron sus datos ni sus solicitudes: solo deja los datos
listos para que cada estudiante nuevo los confirme al ingresar.
"""
from __future__ import annotations

import re

from fastapi import APIRouter, Depends, Request

from app.core.dependencies import AuthUser, require_superadmin
from app.core.exceptions import BadRequest
from app.database.connection import get_database
from app.modules.students import roster as rs
from app.modules.superadmin.common import audit
from app.shared.middleware.memory_multipart import read_files
from app.shared.serialization import to_json

router = APIRouter(prefix="/roster")
MAX_FILE = 15 * 1024 * 1024
XLSX = re.compile(r"\.xlsx$", re.IGNORECASE)


@router.get("")
async def status(_: AuthUser = Depends(require_superadmin)):
    db = get_database()
    last = await db["roster_imports"].find_one({}, sort=[("createdAt", -1)])
    return to_json({"activos": await db["student_roster"].count_documents({"active": True}),
                    "confirmados": await db["student_profiles"].count_documents({"fromRoster": True}),
                    "lastImport": {"at": last["createdAt"], "summary": last.get("summary")} if last else None})


@router.post("/import")
async def import_roster(request: Request, dryRun: bool = False, actor: AuthUser = Depends(require_superadmin)):
    """Con `dryRun=true` solo revisa el archivo y devuelve el resumen (sin datos personales)."""
    files = await read_files(request, ("archivo",), MAX_FILE, XLSX, "Solo se aceptan archivos .xlsx.")
    if not files or "archivo" not in files:
        raise BadRequest("Sube el Excel con la base de estudiantes.")
    parsed = rs.parse_roster(files["archivo"].content)
    if dryRun:
        return to_json({"summary": parsed["summary"]})
    if not parsed["records"]:
        raise BadRequest("El archivo no tiene filas válidas.")
    res = await rs.save_roster(parsed["records"], actor.user_id)
    await audit(actor, request, "ROSTER_IMPORTED", metadata={**res, "filas": parsed["summary"]["filas_validas"]})
    return to_json({"summary": parsed["summary"], "result": res})
