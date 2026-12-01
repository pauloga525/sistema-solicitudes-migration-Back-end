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
    col = db["student_roster"]
    counts = {k: await col.count_documents({"active": True, "status": k}) for k in ("ingreso", "registrado")}
    counts["sin_ingreso"] = await col.count_documents({"active": True, "status": {"$nin": ["ingreso", "registrado"]}})
    linked_ids = await col.distinct("userId", {"active": True, "userId": {"$ne": None}})
    return to_json({"activos": await col.count_documents({"active": True}),
                    "confirmados": await db["student_profiles"].count_documents({"fromRoster": True}),
                    "estados": counts,
                    # Cuentas de estudiante que no corresponden a nadie de la base (correo o cédula distintos).
                    "cuentasFuera": await db["users"].count_documents({"role": "STUDENT", "_id": {"$nin": linked_ids}}),
                    "lastImport": {"at": last["createdAt"], "summary": last.get("summary")} if last else None})


@router.get("/students")
async def roster_students(request: Request, q: str | None = None, estado: str | None = None, page: int = 1,
                          actor: AuthUser = Depends(require_superadmin)):
    """Estudiantes de la base con su estado y su cuenta (si ya ingresó). Busca por nombre, correo o cédula."""
    import json

    from app.modules.students.service import dec
    from app.modules.superadmin.common import page_args, paged
    db = get_database()
    query: dict = {"active": True}
    if estado in ("ingreso", "registrado"):
        query["status"] = estado
    elif estado == "sin_ingreso":
        query["status"] = {"$nin": ["ingreso", "registrado"]}
    term = rs.normalize_key((q or "").strip())
    if term and re.fullmatch(r"[a-z0-9]{5,20}", term) and any(c.isdigit() for c in term):
        from app.shared.crypto.field_encryption import hash_field
        query["docHash"] = {"$in": [hash_field(term), hash_field(term.upper())]}
        term = ""
    rows = []
    async for d in db["student_roster"].find(query, {"dataEnc": 1, "status": 1, "userId": 1, "statusAt": 1}):
        try:
            x = json.loads(dec(d["dataEnc"]) or "{}")
        except (ValueError, TypeError):
            continue
        name, email = x.get("student", {}).get("names") or "", x.get("email") or ""
        if term and term not in rs.normalize_key(f"{name} {email}"):
            continue
        ref = x.get("ref") or {}
        rows.append({"names": name, "email": email, "cedula": x.get("student", {}).get("cedula"),
                     "docType": x.get("student", {}).get("docType"), "course": ref.get("course"), "paralelo": ref.get("paralelo"),
                     "estado": d.get("status") if d.get("status") in ("ingreso", "registrado") else "sin_ingreso",
                     "estadoLabel": rs.STATUS_LABELS.get(d.get("status") or "sin_ingreso", "No ha ingresado"),
                     "userId": str(d["userId"]) if d.get("userId") else None, "statusAt": d.get("statusAt")})
    rows.sort(key=lambda r: rs.normalize_key(r["names"]))
    p, ps = page_args(page, 25)
    from app.modules.system.service import enforce_rate_limit
    await enforce_rate_limit("SENSITIVE_VIEW", actor.user_id, "Demasiadas consultas seguidas. Espera un momento.")
    return to_json(paged(rows[(p - 1) * ps:p * ps], len(rows), p, ps))


@router.post("/link")
async def link_now(request: Request, actor: AuthUser = Depends(require_superadmin)):
    """Vuelve a asociar todas las cuentas existentes con la base (no crea ni borra cuentas)."""
    res = await rs.link_accounts()
    await audit(actor, request, "ROSTER_LINKED", metadata=res)
    return res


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
