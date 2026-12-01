"""Cupo por nivel (lo configura el SUPERADMIN en Plazos y límites).

Tres niveles: Escuela (1ro a 7mo de Básica), Colegio (8vo a 10mo) y Bachillerato (1ro a 3ro). Para cada uno:
- `materias`: cuántas materias puede pedir un estudiante en el aporte (sumando todas sus solicitudes).
- `solicitudes`: cuántas solicitudes (envíos) puede hacer en el aporte.
Sin configuración guardada rigen los valores del sistema original (4, 4 y 6 materias; las solicitudes igual que las
materias, así que no limitan más que el cupo). Una excepción individual suma materias y solicitudes en ese aporte.
"""
from __future__ import annotations

from typing import Any

from app.database.connection import get_database

DOC_ID = "course_quotas"
GROUPS: dict[str, dict[str, Any]] = {
    "escuela": {"label": "Escuela", "range": "1ro a 7mo de Básica",
                "courses": ("1ro_Basica", "2do_Basica", "3ro_Basica", "4to_Basica", "5to", "6to", "7mo")},
    "colegio": {"label": "Colegio", "range": "8vo a 10mo de Básica", "courses": ("8vo", "9no", "10mo")},
    "bachillerato": {"label": "Bachillerato", "range": "1ro a 3ro de Bachillerato", "courses": ("1ro_Bach", "2do_Bach", "3ro_Bach")},
}
DEFAULTS: dict[str, dict[str, int]] = {"escuela": {"materias": 4, "solicitudes": 4},
                                       "colegio": {"materias": 4, "solicitudes": 4},
                                       "bachillerato": {"materias": 6, "solicitudes": 6}}


def group_of(course: str) -> str:
    return next((g for g, x in GROUPS.items() if course in x["courses"]), "escuela")


async def get_quotas() -> dict[str, dict[str, int]]:
    doc = await get_database()["system_settings"].find_one({"_id": DOC_ID}) or {}
    saved = doc.get("groups") or {}
    return {g: {k: int((saved.get(g) or {}).get(k, DEFAULTS[g][k])) for k in ("materias", "solicitudes")} for g in GROUPS}


async def quota_for(course: str) -> dict[str, int]:
    return (await get_quotas())[group_of(course)]


async def student_extra(student_dni: str, request_type: str, period_key: str | None) -> int:
    """Excepción individual vigente para ese aporte (el SUPERADMIN la da con motivo): suma materias y solicitudes."""
    if not period_key:
        return 0
    from app.shared.crypto.field_encryption import hash_field
    db = get_database()
    prof = await db["student_profiles"].find_one({"cedulaHash": hash_field(student_dni)}, {"userId": 1})
    if not prof:
        return 0
    ex = await db["limit_exceptions"].find_one({"studentUserId": prof["userId"], "requestType": request_type,
                                                "windowKey": f"aporte:{period_key}", "isActive": True})
    return int(ex["extra"]) if ex else 0
