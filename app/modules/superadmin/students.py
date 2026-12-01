"""Fichas de estudiantes y representantes, vínculos e inconsistencias (SUPERADMIN).

Los datos personales están cifrados: el listado los descifra en el servidor solo para el SUPERADMIN
y la búsqueda por nombre se hace después de descifrar (volumen escolar). Cada consulta de ficha
queda auditada.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import Field

from app.core.dependencies import AuthUser, require_superadmin
from app.core.exceptions import BadRequest, NotFound
from app.database.connection import get_database
from app.modules.auth.schemas import StrictModel
from app.modules.requests.state_machine import ACTIVE
from app.modules.students import service as st
from app.modules.superadmin.common import audit, page_args, paged
from app.modules.system.service import enforce_rate_limit
from app.shared.crypto.field_encryption import hash_field
from app.shared.serialization import to_json
from app.shared.utilities.dates import utcnow
from app.shared.validators.object_id import parse_object_id

router = APIRouter()


class LinkIn(StrictModel):
    studentUserId: str = Field(min_length=24, max_length=24)
    representativeId: str | None = Field(None, min_length=24, max_length=24)
    cedula: str | None = Field(None, min_length=5, max_length=24)  # cédula o pasaporte
    docType: Literal["cedula", "pasaporte"] = "cedula"
    names: str | None = Field(None, min_length=5, max_length=120)
    phone: str | None = Field(None, pattern=r"^0\d{8,9}$")
    relationship: Literal[st.RELATIONSHIPS]  # type: ignore[valid-type]
    isPrimary: bool = False


class ReasonIn(StrictModel):
    reason: str = Field(min_length=10, max_length=500)


class UnlockIn(StrictModel):
    reason: str = Field(min_length=10, max_length=500)
    scope: Literal["all", "student", "representative"] = "all"


class RepEditIn(StrictModel):
    names: str | None = Field(None, min_length=5, max_length=120)  # compatibilidad: nombre completo en un campo
    firstNames: str | None = Field(None, min_length=2, max_length=60)
    lastNames: str | None = Field(None, min_length=1, max_length=60)
    docType: Literal["cedula", "pasaporte"] | None = None
    cedula: str | None = Field(None, min_length=5, max_length=24)
    phone: str | None = Field(None, pattern=r"^\+?\d[\d ]{6,19}$")
    email: str | None = Field(None, max_length=254)
    isActive: bool | None = None
    reason: str | None = Field(None, min_length=10, max_length=500)


class StudentEditIn(StrictModel):
    firstNames: str = Field(min_length=2, max_length=60)
    lastNames: str = Field(min_length=1, max_length=60)
    docType: Literal["cedula", "pasaporte"] = "cedula"
    cedula: str = Field(min_length=5, max_length=24)
    course: str = Field(min_length=2, max_length=20)
    paralelo: str = Field(min_length=1, max_length=4)
    specialty: str | None = Field(None, max_length=80)
    reason: str = Field(min_length=10, max_length=500)


def _sa_name(first: str, last: str, who: str) -> tuple[str, str, str]:
    """Nombres corregidos por el SUPERADMIN: solo letras. Se acepta un solo apellido (así vienen algunos datos oficiales)."""
    from app.shared.validators.cedula import is_letters_only
    first, last = re.sub(r"\s+", " ", first).strip(), re.sub(r"\s+", " ", last).strip()
    if not first or not is_letters_only(first):
        raise BadRequest(f"Los nombres {who} solo pueden tener letras")
    if not last or not is_letters_only(last):
        raise BadRequest(f"Los apellidos {who} solo pueden tener letras")
    return first, last, f"{first} {last}"


def _fold(s: str | None) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", (s or "").lower()) if unicodedata.category(c) != "Mn")


async def _sensitive(actor: AuthUser, request: Request, what: str, target_id: str | None = None) -> None:
    await enforce_rate_limit("SENSITIVE_VIEW", actor.user_id, "Demasiadas consultas de datos personales. Espera un momento.")
    await audit(actor, request, "SENSITIVE_DATA_VIEWED", metadata={"view": what, "id": target_id})


# ── estudiantes ───────────────────────────────────────────────────────────────
class NewRepIn(StrictModel):
    firstNames: str = Field(min_length=2, max_length=60)
    lastNames: str = Field(min_length=1, max_length=60)
    docType: Literal["cedula", "pasaporte"] = "cedula"
    cedula: str = Field(min_length=5, max_length=24)
    phone: str = Field(pattern=r"^\+?\d[\d ]{6,19}$")
    email: str = Field(min_length=5, max_length=254)
    relationship: str = Field(min_length=3, max_length=40)


class NewStudentIn(StrictModel):
    email: str = Field(min_length=5, max_length=254)
    firstNames: str = Field(min_length=2, max_length=60)
    lastNames: str = Field(min_length=1, max_length=60)
    docType: Literal["cedula", "pasaporte"] = "cedula"
    cedula: str = Field(min_length=5, max_length=24)
    course: str = Field(min_length=2, max_length=20)
    paralelo: str = Field(min_length=1, max_length=4)
    specialty: str | None = Field(None, max_length=80)
    representative: NewRepIn


def _official_doc(num: str, doc_type: str, who: str) -> str:
    """Documento escrito por el SUPERADMIN: cédula de 10 dígitos (sin exigir el dígito verificador: algunas oficiales no
    lo cumplen) o pasaporte."""
    n = re.sub(r"\s+", "", num).upper()
    if doc_type == "cedula":
        if not re.fullmatch(r"\d{10}", n):
            raise BadRequest(f"La cédula {who} debe tener 10 dígitos")
        return n
    return st.assert_identity(n, "pasaporte", f" {who}")


@router.post("/students", status_code=201)
async def create_student(body: NewStudentIn, request: Request, actor: AuthUser = Depends(require_superadmin)):
    """Registra a mano un estudiante con su representante. Al ingresar con su correo institucional (Google) ya tiene
    todo listo para enviar solicitudes. Si ya existe una cuenta de estudiante sin datos con ese correo, se le completan."""
    from app.core.config import get_settings
    from app.core.exceptions import Conflict
    from app.modules.catalog import BACH_COURSES, COURSES, paralelos_for
    from app.modules.students.router import _rep_email
    from app.modules.users import repository as users
    db = get_database()
    email = body.email.strip().lower()
    domain = get_settings().institutional_email_domain
    if not re.fullmatch(r"[a-z0-9._%+-]+@" + re.escape(domain), email):
        raise BadRequest(f"El correo debe ser institucional (@{domain})")
    first, last, names = _sa_name(body.firstNames, body.lastNames, "del estudiante")
    num = _official_doc(body.cedula, body.docType, "del estudiante")
    if body.course not in COURSES:
        raise BadRequest("Curso no válido")
    spec = body.specialty if body.course in BACH_COURSES else None
    if body.course in BACH_COURSES and not spec:
        raise BadRequest("Elige la especialidad")
    if body.paralelo not in paralelos_for(body.course, spec):
        raise BadRequest("El paralelo no corresponde al curso" + (" y la especialidad" if spec else ""))
    rb = body.representative
    rfirst, rlast, rnames = _sa_name(rb.firstNames, rb.lastNames, "del representante")
    rnum = _official_doc(rb.cedula, rb.docType, "del representante")
    if rnum == num:
        raise BadRequest("El documento del representante no puede ser el del estudiante")
    rep_email = _rep_email(rb.email)
    if rb.relationship not in st.RELATIONSHIPS:
        raise BadRequest("Parentesco no válido")
    # Todo validado antes de escribir. Cuenta: nueva, o una de estudiante que entró pero no tiene datos.
    u = await users.find_by_login(email)
    if u and u.get("role") != "STUDENT":
        raise Conflict("Ese correo pertenece a una cuenta del personal, no de estudiante.")
    if u and await st.get_profile(u["_id"]):
        raise Conflict("Ese estudiante ya tiene sus datos registrados: ábrelo y usa «Editar».")
    if await db["student_profiles"].find_one({"cedulaHash": hash_field(num)}, {"_id": 1}):
        raise Conflict("Esa cédula ya pertenece a otro estudiante.")
    created = u is None
    if created:
        u = await users.insert({"role": "STUDENT", "email": email, "username": None, "name": names, "passwordHash": None,
                                "createdBy": actor.user_id, "createdBySuperadmin": True})
    sid = u["_id"]
    await st.save_profile(sid, {"firstNames": first, "lastNames": last, "names": names, "cedula": num, "docType": body.docType,
                                "course": body.course, "paralelo": body.paralelo, "specialty": spec})
    await db["student_profiles"].update_one({"userId": sid}, {"$set": {"createdBySuperadmin": {"at": utcnow(), "by": actor.user_id}}})
    rep, _ = await st.upsert_representative({"firstNames": rfirst, "lastNames": rlast, "names": rnames, "cedula": rnum,
                                             "docType": rb.docType, "phone": re.sub(r"[^\d+]", "", rb.phone), "email": rep_email}, None)
    await st.link(sid, rep["_id"], rb.relationship, True, actor.user_id)
    await db["student_profiles"].update_one({"userId": sid}, {"$set": {"repLocked": True}})
    done = await st.refresh_completion(sid)
    await audit(actor, request, "STUDENT_CREATED_BY_SA", target={"_id": sid, "email": email, "role": "STUDENT"},
                metadata={"cuentaNueva": created, "completo": done})
    return {"id": str(sid), "created": created, "completed": done}


@router.get("/students")
async def list_students(request: Request, q: str | None = None, course: str | None = None, paralelo: str | None = None,
                        padron: str | None = None, profile: str | None = None, status: str | None = None,
                        page: int = 1, pageSize: int | None = None, actor: AuthUser = Depends(require_superadmin)):
    p, size = page_args(page, pageSize)
    db = get_database()
    uq: dict[str, Any] = {"role": "STUDENT"}
    if status in ("active", "inactive"):
        uq["isActive"] = status == "active"
    us = await db["users"].find(uq, {"passwordHash": 0}).sort("createdAt", -1).to_list(None)
    profs = {pr["userId"]: pr async for pr in db["student_profiles"].find({"userId": {"$in": [u["_id"] for u in us]}})}
    nreps: dict[Any, int] = {}
    async for row in db["student_representatives"].aggregate([{"$match": {"active": True}},
                                                              {"$group": {"_id": "$studentUserId", "n": {"$sum": 1}}}]):
        nreps[row["_id"]] = row["n"]
    nreq: dict[Any, int] = {}
    async for row in db["requests"].aggregate([{"$match": {"studentUserId": {"$ne": None}}},
                                               {"$group": {"_id": "$studentUserId", "n": {"$sum": 1}}}]):
        nreq[row["_id"]] = row["n"]
    needle = _fold(q.strip()) if q and q.strip() else None
    needle_hash = hash_field(q.strip()) if q and re.fullmatch(r"\d{10}", q.strip()) else None
    rows = []
    for u in us:
        pr = profs.get(u["_id"])
        if course and (not pr or pr.get("course") != course):
            continue
        if paralelo and (not pr or pr.get("paralelo") != paralelo):
            continue
        if padron in ("yes", "no") and bool(pr and pr.get("padronMatch")) != (padron == "yes"):
            continue
        if profile == "complete" and not (pr and pr.get("completed")):
            continue
        if profile == "incomplete" and pr and pr.get("completed"):
            continue
        name = st.dec(pr.get("namesEnc")) if pr else None
        if needle_hash and not (pr and pr.get("cedulaHash") == needle_hash):
            continue
        if needle and not needle_hash and needle not in _fold(name) and needle not in _fold(u.get("email")):
            continue
        rows.append({"id": str(u["_id"]), "email": u.get("email"), "name": name, "course": pr.get("course") if pr else None,
                     "paralelo": pr.get("paralelo") if pr else None, "padronMatch": bool(pr and pr.get("padronMatch")),
                     "profileCompleted": bool(pr and pr.get("completed")), "isActive": u.get("isActive", True),
                     "representatives": nreps.get(u["_id"], 0), "requests": nreq.get(u["_id"], 0),
                     "lastLoginAt": u.get("lastLoginAt"), "createdAt": u.get("createdAt")})
    await _sensitive(actor, request, "students.list")
    return to_json(paged(rows[(p - 1) * size: p * size], len(rows), p, size))


@router.get("/students/{id_}")
async def student_detail(id_: str, request: Request, actor: AuthUser = Depends(require_superadmin)):
    oid = parse_object_id(id_)
    db = get_database()
    u = await db["users"].find_one({"_id": oid, "role": "STUDENT"}, {"passwordHash": 0})
    if not u:
        raise NotFound("Estudiante no encontrado")
    reqs = await db["requests"].find({"studentUserId": oid}, {"pdfAccessToken": 0}).sort("createdAt", -1).to_list(100)
    by_status: dict[str, int] = {}
    for r in reqs:
        by_status[r["status"]] = by_status.get(r["status"], 0) + 1
    await _sensitive(actor, request, "students.detail", id_)
    prof = await st.get_profile(oid)
    reps = await st.links_of(oid)
    return to_json({"user": {"id": id_, "email": u.get("email"), "isActive": u.get("isActive", True),
                             "lastLoginAt": u.get("lastLoginAt"), "createdAt": u.get("createdAt"),
                             "forcePasswordChange": bool(u.get("forcePasswordChange")),
                             "testAccount": bool(u.get("testAccount")), "allowManualProfile": bool(u.get("allowManualProfile")),
                             "inRoster": bool(await _in_roster(u.get("email")))},
                    "profile": st.profile_out(prof), "representatives": reps,
                    "locks": {"student": st.student_data_locked(prof), "representative": st.rep_data_locked(prof, any(r["isPrimary"] for r in reps)),
                              "unlockedAt": prof and prof.get("unlockedAt"), "unlockReason": prof and prof.get("unlockReason")},
                    "requestsByStatus": by_status,
                    "requests": [{k: r.get(k) for k in ("_id", "requestNumber", "requestType", "status", "createdAt", "dueAt")}
                                 for r in reqs[:20]]})


async def _in_roster(email: str | None) -> bool:
    from app.modules.students.roster import find_for_email
    return bool(await find_for_email(email))


@router.patch("/students/{id_}/profile")
async def edit_student_profile(id_: str, body: StudentEditIn, request: Request, actor: AuthUser = Depends(require_superadmin)):
    """Corrige los datos del estudiante (nombres, documento, curso, paralelo). El nombre se actualiza también en sus
    solicitudes; curso, paralelo y documento quedan como se enviaron (de ellos dependen las materias de cada docente).
    El documento solo se cambia si el estudiante no tiene solicitudes."""
    from pymongo.errors import DuplicateKeyError

    from app.core.exceptions import Conflict
    from app.modules.catalog import BACH_COURSES, COURSES, paralelos_for
    oid = parse_object_id(id_)
    db = get_database()
    if not await db["users"].find_one({"_id": oid, "role": "STUDENT"}, {"_id": 1}):
        raise NotFound("Estudiante no encontrado")
    prof = await st.get_profile(oid)
    if not prof:
        raise BadRequest("El estudiante todavía no registró sus datos: no hay nada que corregir")
    first, last, names = _sa_name(body.firstNames, body.lastNames, "del estudiante")
    if body.course not in COURSES:
        raise BadRequest("Curso no válido")
    spec = body.specialty if body.course in BACH_COURSES else None
    if body.course in BACH_COURSES and not spec:
        raise BadRequest("Elige la especialidad")
    if body.paralelo not in paralelos_for(body.course, spec):
        raise BadRequest("El paralelo no corresponde al curso" + (" y la especialidad" if spec else ""))
    old = st.profile_out(prof) or {}
    fields: dict[str, Any] = {"namesEnc": st.enc(names), "firstNamesEnc": st.enc(first), "lastNamesEnc": st.enc(last),
                              "course": body.course, "paralelo": body.paralelo, "specialty": spec, "updatedAt": utcnow(),
                              "editedBySuperadmin": {"at": utcnow(), "by": actor.user_id, "reason": body.reason.strip()}}
    doc_changed = (body.cedula.strip().upper() != str(old.get("cedula") or "").upper()) or body.docType != old.get("docType")
    if doc_changed:
        if await db["requests"].count_documents({"studentUserId": oid}, limit=1):
            raise BadRequest("El documento no se puede cambiar porque el estudiante ya tiene solicitudes registradas "
                             "(quedan con el documento con que se enviaron).")
        num = st.assert_identity(body.cedula, body.docType, " del estudiante")
        h = hash_field(num)
        fields.update({"cedulaEnc": st.enc(num), "cedulaHash": h, "docType": body.docType,
                       "padronMatch": await st.padron_match(h)})
    try:
        await db["student_profiles"].update_one({"_id": prof["_id"]}, {"$set": fields})
    except DuplicateKeyError as exc:
        raise Conflict("Ese documento ya pertenece a otro estudiante.") from exc
    # El nombre corregido se refleja en sus solicitudes (lo ven el docente, la administración y el PDF) y en la cuenta.
    # Se sincroniza aunque no haya cambiado ahora: guardar de nuevo repara solicitudes con un nombre anterior.
    synced = (await db["requests"].update_many({"studentUserId": oid, "studentName": {"$ne": names}},
                                               {"$set": {"studentName": names}})).modified_count
    await db["users"].update_one({"_id": oid}, {"$set": {"name": names, "updatedAt": utcnow()}})
    changed = sorted([k for k, a, b in (("nombres", old.get("names"), names), ("curso", old.get("course"), body.course),
                                        ("paralelo", old.get("paralelo"), body.paralelo),
                                        ("especialidad", old.get("specialty"), spec)) if a != b] + (["documento"] if doc_changed else []))
    await audit(actor, request, "STUDENT_DATA_EDITED", target={"_id": oid, "role": "STUDENT"},
                metadata={"campos": changed, "motivo": body.reason.strip(), "solicitudesActualizadas": synced})
    return {"ok": True, "campos": changed, "solicitudesActualizadas": synced}


class ManualIn(StrictModel):
    enabled: bool


@router.post("/students/{id_}/manual-profile")
async def set_manual_profile(id_: str, body: ManualIn, request: Request, actor: AuthUser = Depends(require_superadmin)):
    """Estudiante que no está en la base institucional: se le permite llenar sus datos a mano."""
    oid = parse_object_id(id_)
    res = await get_database()["users"].update_one({"_id": oid, "role": "STUDENT"},
                                                   {"$set": {"allowManualProfile": body.enabled, "updatedAt": utcnow()}})
    if not res.matched_count:
        raise NotFound("Estudiante no encontrado")
    u = await get_database()["users"].find_one({"_id": oid}, {"email": 1, "role": 1})
    await audit(actor, request, "MANUAL_PROFILE_ALLOWED", target=u, metadata={"enabled": body.enabled})
    return {"allowManualProfile": body.enabled}


class TestAccountIn(StrictModel):
    enabled: bool


@router.post("/students/{id_}/test-account")
async def set_test_account(id_: str, body: TestAccountIn, request: Request, actor: AuthUser = Depends(require_superadmin)):
    """Marca una cuenta de estudiante como de prueba: puede pedir la "Materia de prueba (sistema)" y sus
    solicitudes quedan marcadas como prueba. No cambia nada más de la cuenta."""
    oid = parse_object_id(id_)
    res = await get_database()["users"].update_one({"_id": oid, "role": "STUDENT"},
                                                   {"$set": {"testAccount": body.enabled, "updatedAt": utcnow()}})
    if not res.matched_count:
        raise NotFound("Estudiante no encontrado")
    u = await get_database()["users"].find_one({"_id": oid}, {"email": 1, "role": 1})
    await audit(actor, request, "STUDENT_TEST_ACCOUNT", target=u, metadata={"enabled": body.enabled})
    return {"testAccount": body.enabled}


@router.post("/students/{id_}/unlock")
async def unlock_profile(id_: str, body: UnlockIn, request: Request, actor: AuthUser = Depends(require_superadmin)):
    """Habilita que el estudiante corrija sus datos (solicitud presencial al Departamento de Sistemas).
    Al guardarlos de nuevo, el sistema los vuelve a bloquear."""
    oid = parse_object_id(id_)
    prof = await st.get_profile(oid)
    if not prof:
        raise BadRequest("El estudiante todavía no registró sus datos: no hay nada que desbloquear")
    fields: dict[str, Any] = {"unlockedAt": utcnow(), "unlockedBy": actor.user_id, "unlockReason": body.reason.strip()}
    if body.scope in ("all", "student"):
        fields["locked"] = False
    if body.scope in ("all", "representative"):
        fields["repLocked"] = False
    await get_database()["student_profiles"].update_one({"_id": prof["_id"]}, {"$set": fields})
    await audit(actor, request, "PROFILE_UNLOCKED", metadata={"studentUserId": id_, "scope": body.scope, "reason": body.reason.strip()})
    return await student_detail(id_, request, actor)


@router.post("/students/{id_}/lock")
async def lock_profile(id_: str, request: Request, actor: AuthUser = Depends(require_superadmin)):
    """Vuelve a bloquear la edición sin esperar a que el estudiante guarde."""
    oid = parse_object_id(id_)
    res = await get_database()["student_profiles"].update_one({"userId": oid}, {"$set": {"locked": True, "repLocked": True}})
    if res.matched_count == 0:
        raise NotFound("Estudiante sin datos registrados")
    await audit(actor, request, "PROFILE_LOCKED", metadata={"studentUserId": id_})
    return await student_detail(id_, request, actor)


# ── representantes ────────────────────────────────────────────────────────────
@router.get("/representatives")
async def list_reps(request: Request, q: str | None = None, linked: str | None = None, page: int = 1,
                    pageSize: int | None = None, actor: AuthUser = Depends(require_superadmin)):
    p, size = page_args(page, pageSize)
    db = get_database()
    counts: dict[Any, int] = {}
    async for row in db["student_representatives"].aggregate([{"$match": {"active": True}},
                                                              {"$group": {"_id": "$representativeId", "n": {"$sum": 1}}}]):
        counts[row["_id"]] = row["n"]
    needle = _fold(q.strip()) if q and q.strip() else None
    needle_hash = hash_field(q.strip()) if q and re.fullmatch(r"\d{10}", q.strip()) else None
    rows = []
    async for r in db["representatives"].find({}).sort("createdAt", -1):
        n = counts.get(r["_id"], 0)
        if linked == "none" and n:
            continue
        if linked == "multiple" and n < 2:
            continue
        name = st.dec(r.get("namesEnc"))
        if needle_hash and r.get("cedulaHash") != needle_hash:
            continue
        if needle and not needle_hash and needle not in _fold(name):
            continue
        rows.append({"id": str(r["_id"]), "name": name, "cedula": st.dec(r.get("cedulaEnc")), "phone": st.dec(r.get("phoneEnc")),
                     "isActive": r.get("isActive", True), "students": n, "createdAt": r.get("createdAt")})
    await _sensitive(actor, request, "representatives.list")
    return to_json(paged(rows[(p - 1) * size: p * size], len(rows), p, size))


@router.get("/representatives/{id_}")
async def rep_detail(id_: str, request: Request, actor: AuthUser = Depends(require_superadmin)):
    oid = parse_object_id(id_)
    db = get_database()
    r = await db["representatives"].find_one({"_id": oid})
    if not r:
        raise NotFound("Representante no encontrado")
    links = await db["student_representatives"].find({"representativeId": oid}).sort("linkedAt", -1).to_list(50)
    profs = {pr["userId"]: pr async for pr in db["student_profiles"].find({"userId": {"$in": [l["studentUserId"] for l in links]}})}
    users = {u["_id"]: u async for u in db["users"].find({"_id": {"$in": [l["studentUserId"] for l in links]}}, {"email": 1, "isActive": 1})}
    await _sensitive(actor, request, "representatives.detail", id_)
    return to_json({**st.rep_out(r), "links": [{
        "linkId": str(l["_id"]), "studentUserId": str(l["studentUserId"]), "active": l.get("active", True),
        "studentName": st.dec(profs.get(l["studentUserId"], {}).get("namesEnc")),
        "studentEmail": users.get(l["studentUserId"], {}).get("email"),
        "studentActive": users.get(l["studentUserId"], {}).get("isActive", True),
        "relationship": l.get("relationship"), "isPrimary": bool(l.get("isPrimary")), "linkedAt": l.get("linkedAt"),
        "unlinkedAt": l.get("unlinkedAt")} for l in links]})


@router.patch("/representatives/{id_}")
async def rep_edit(id_: str, body: RepEditIn, request: Request, actor: AuthUser = Depends(require_superadmin)):
    """Corrige los datos del representante (nombres, documento, teléfono, correo). Cambia para todos los estudiantes
    vinculados a él; las solicitudes ya enviadas conservan los datos con que se enviaron."""
    from pymongo.errors import DuplicateKeyError

    from app.core.exceptions import Conflict
    from app.modules.students.router import _rep_email
    oid = parse_object_id(id_)
    db = get_database()
    r = await db["representatives"].find_one({"_id": oid})
    if not r:
        raise NotFound("Representante no encontrado")
    data = body.model_dump(exclude_none=True)
    reason = (data.pop("reason", None) or "").strip()
    upd: dict[str, Any] = {}
    if "firstNames" in data or "lastNames" in data:
        first, last, names = _sa_name(data.get("firstNames") or st.dec(r.get("firstNamesEnc")) or "",
                                      data.get("lastNames") or st.dec(r.get("lastNamesEnc")) or "", "del representante")
        upd.update({"firstNames": first, "lastNames": last, "names": names})
    elif "names" in data:
        st.assert_person_name(data["names"], "El nombre")
        upd["names"] = re.sub(r"\s+", " ", data["names"]).strip()
    if "phone" in data:
        upd["phone"] = re.sub(r"[^\d+]", "", data["phone"])
    if "email" in data:
        upd["email"] = _rep_email(data["email"]) if data["email"].strip() else None
    if upd:
        await st.update_rep_data(oid, upd, only_if_single_owner=None)
    if "cedula" in data or "docType" in data:
        doc_type = data.get("docType") or r.get("docType") or "cedula"
        num = st.assert_identity(data.get("cedula") or st.dec(r.get("cedulaEnc")) or "", doc_type, " del representante")
        try:
            await db["representatives"].update_one({"_id": oid}, {"$set": {"cedulaEnc": st.enc(num), "cedulaHash": hash_field(num),
                                                                          "docType": doc_type, "updatedAt": utcnow()}})
        except DuplicateKeyError as exc:
            raise Conflict("Ya existe otro representante con ese documento. Vincula ese representante al estudiante en su lugar.") from exc
        upd["documento"] = True
    if "isActive" in data:
        await db["representatives"].update_one({"_id": oid}, {"$set": {"isActive": data["isActive"], "updatedAt": utcnow()}})
    await audit(actor, request, "REPRESENTATIVE_EDITED", metadata={"representativeId": id_, "campos": sorted(set(upd) | ({"isActive"} & set(data))),
                                                                   **({"motivo": reason} if reason else {})})
    return to_json(st.rep_out(await db["representatives"].find_one({"_id": oid})))


# ── vínculos ──────────────────────────────────────────────────────────────────
@router.post("/links", status_code=201)
async def create_link(body: LinkIn, request: Request, actor: AuthUser = Depends(require_superadmin)):
    sid = parse_object_id(body.studentUserId)
    db = get_database()
    if not await db["users"].find_one({"_id": sid, "role": "STUDENT"}, {"_id": 1}):
        raise NotFound("Estudiante no encontrado")
    if body.representativeId:
        rep = await db["representatives"].find_one({"_id": parse_object_id(body.representativeId)})
        if not rep:
            raise NotFound("Representante no encontrado")
    else:
        if not (body.cedula and body.names and body.phone):
            raise BadRequest("Indica un representante existente o sus datos (nombres, cédula y teléfono)")
        num = st.assert_identity(body.cedula, body.docType, " del representante")
        st.assert_person_name(body.names, "El nombre del representante")
        rep, _ = await st.upsert_representative({"names": body.names, "cedula": num, "phone": body.phone,
                                                 "docType": body.docType}, None)
    ln = await st.link(sid, rep["_id"], body.relationship, body.isPrimary, actor.user_id)
    await audit(actor, request, "LINK_CREATED", metadata={"linkId": str(ln["_id"]), "studentUserId": body.studentUserId})
    return to_json({"representatives": await st.links_of(sid)})


@router.post("/links/{id_}/primary")
async def link_primary(id_: str, request: Request, actor: AuthUser = Depends(require_superadmin)):
    ln = await st.set_primary(parse_object_id(id_))
    await audit(actor, request, "LINK_PRIMARY_SET", metadata={"linkId": id_})
    return to_json({"representatives": await st.links_of(ln["studentUserId"])})


@router.post("/links/{id_}/unlink")
async def link_remove(id_: str, body: ReasonIn, request: Request, actor: AuthUser = Depends(require_superadmin)):
    ln = await st.unlink(parse_object_id(id_), actor.user_id)
    await audit(actor, request, "LINK_REMOVED", metadata={"linkId": id_, "reason": body.reason})
    return to_json({"representatives": await st.links_of(ln["studentUserId"])})


# ── inconsistencias ───────────────────────────────────────────────────────────
@router.get("/inconsistencies")
async def inconsistencies(_: AuthUser = Depends(require_superadmin)):
    db = get_database()
    students = await db["users"].find({"role": "STUDENT"}, {"email": 1, "isActive": 1, "createdAt": 1}).to_list(None)
    profs = {p["userId"]: p async for p in db["student_profiles"].find({})}
    active_links = await db["student_representatives"].find({"active": True}).to_list(None)
    by_student: dict[Any, list] = {}
    for l in active_links:
        by_student.setdefault(l["studentUserId"], []).append(l)
    reps = {r["_id"]: r async for r in db["representatives"].find({})}
    users_by_id = {u["_id"]: u for u in students}

    def srow(u: dict, note: str) -> dict:
        p = profs.get(u["_id"])
        return {"id": str(u["_id"]), "email": u.get("email"), "name": st.dec(p.get("namesEnc")) if p else None, "note": note}

    no_profile = [srow(u, "Registrado sin datos personales") for u in students if u["_id"] not in profs]
    no_rep = [srow(u, "Sin representante vinculado") for u in students if u["_id"] in profs and not by_student.get(u["_id"])]
    no_primary = [srow(u, "Sin representante principal") for u in students
                  if by_student.get(u["_id"]) and not any(l.get("isPrimary") for l in by_student[u["_id"]])]
    multi_primary = [srow(u, "Más de un representante principal") for u in students
                     if sum(1 for l in by_student.get(u["_id"], []) if l.get("isPrimary")) > 1]
    not_in_padron = [srow(u, "La cédula no está en el padrón") for u in students
                     if u["_id"] in profs and not profs[u["_id"]].get("padronMatch")]
    linked_rep_ids = {l["representativeId"] for l in active_links}
    orphan_reps = [{"id": str(r["_id"]), "name": st.dec(r.get("namesEnc")), "note": "Representante sin estudiantes"}
                   for rid, r in reps.items() if rid not in linked_rep_ids]
    inactive_links = [{"linkId": str(l["_id"]), "studentUserId": str(l["studentUserId"]),
                       "name": st.dec(profs.get(l["studentUserId"], {}).get("namesEnc")),
                       "note": "Vínculo activo con estudiante desactivado" if not users_by_id.get(l["studentUserId"], {}).get("isActive", True)
                       else "Vínculo activo con representante inactivo"}
                      for l in active_links
                      if not users_by_id.get(l["studentUserId"], {}).get("isActive", True)
                      or not reps.get(l["representativeId"], {}).get("isActive", True)]
    legacy = await db["requests"].count_documents({"studentUserId": {"$exists": False}})
    overdue = await db["requests"].count_documents({"status": {"$in": list(ACTIVE)}, "dueAt": {"$lt": utcnow()}})
    groups = [
        {"key": "no_profile", "label": "Estudiantes sin datos personales", "rows": no_profile},
        {"key": "no_rep", "label": "Estudiantes sin representante", "rows": no_rep},
        {"key": "no_primary", "label": "Estudiantes sin representante principal", "rows": no_primary},
        {"key": "multi_primary", "label": "Estudiantes con más de un principal", "rows": multi_primary},
        {"key": "not_in_padron", "label": "Cédula no encontrada en el padrón", "rows": not_in_padron},
        {"key": "orphan_reps", "label": "Representantes sin estudiantes", "rows": orphan_reps},
        {"key": "inactive_links", "label": "Vínculos con cuentas o representantes inactivos", "rows": inactive_links},
    ]
    return to_json({"groups": groups, "legacyRequests": legacy, "overdueRequests": overdue,
                    "total": sum(len(g["rows"]) for g in groups)})
