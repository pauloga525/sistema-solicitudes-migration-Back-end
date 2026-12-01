"""Base de estudiantes de la institución (Excel de secretaría) para precargar los datos del estudiante.

- El SUPERADMIN sube el Excel (vista previa → confirmar). Cada fila se guarda cifrada en `student_roster`,
  identificada por el hash del correo institucional y del documento. Solo se leen las columnas de identidad,
  curso y representantes; las columnas bancarias o de pago NUNCA se leen.
- El estudiante que ingresa con su correo y todavía no tiene datos ve los suyos ya cargados y solo confirma.
- No toca a los estudiantes que ya registraron sus datos ni sus solicitudes.
"""
from __future__ import annotations

import io
import json
import re
import unicodedata
from typing import Any

from bson import ObjectId

from app.core.exceptions import BadRequest
from app.database.connection import get_database
from app.modules.catalog import BACH_COURSES, paralelos_for, specialty_for_paralelo
from app.shared.crypto.field_encryption import hash_field
from app.shared.utilities.dates import utcnow
from app.shared.validators.cedula import normalize_passport, validate_ecuadorian_dni

BASIC = {"1": "1ro_Basica", "2": "2do_Basica", "3": "3ro_Basica", "4": "4to_Basica", "5": "5to", "6": "6to",
         "7": "7mo", "8": "8vo", "9": "9no", "10": "10mo"}
BACH = {"1": "1ro_Bach", "2": "2do_Bach", "3": "3ro_Bach"}
PHONE = re.compile(r"^0\d{8,9}$")

# Columnas que se leen (por nombre). "Tipo documento" se repite: estudiante, padre y madre, en ese orden.
STUDENT_COLS = ("Nombre", "Primer Apellido", "Segundo Apellido", "Curso", "Num documento", "E-mail")
PARENT_COLS = {
    "Padre": ("Nombre Padre", "Primer Apellido Padre", "Segundo Apellido Padre", "Num documento Padre", "Teléfonos Padre",
              "Mail Padre", "Representante Legal Padre"),
    "Madre": ("Nombre Madre", "Primer Apellido Madre", "Segundo Apellido Madre", "Num documento Madre", "Teléfonos Madre",
              "Mail Madre", "Representante Legal Madre"),
}


def db():
    return get_database()


def _s(v: Any) -> str:
    return re.sub(r"\s+", " ", str(v if v is not None else "")).strip()


def _title(v: str) -> str:
    return " ".join(w[:1].upper() + w[1:].lower() for w in _s(v).split(" ") if w)


def email_hash(email: str) -> str:
    return hash_field(_s(email).lower())


def parse_course(raw: str) -> tuple[str, str, str | None] | None:
    """'EDUCACIÓN GENERAL BÁSICA Básica Media 7 E' → ('7mo', 'E', None);
    'BACHILLERATO Ciencias 1 BGUC F1' → ('1ro_Bach', 'F1', 'Ciencias')."""
    t = _s(raw).split(" ")
    if len(t) < 3:
        return None
    paralelo = t[-1].upper()
    bach = _s(raw).upper().startswith("BACHILLERATO")
    nums = [x for x in t[:-1] if x.isdigit()]
    if not nums:
        return None
    if bach:
        course = BACH.get(nums[-1])
        spec = specialty_for_paralelo(paralelo)
        if not course or not spec:
            return None
        return course, paralelo, spec
    course = BASIC.get(nums[-1])
    if not course or paralelo not in paralelos_for(course):
        return None
    return course, paralelo, None


def _doc(kind: Any, number: Any) -> tuple[str, str] | None:
    n = _s(number)
    if not n:
        return None
    k = _s(kind).upper()
    if k == "CI" or (not k and re.fullmatch(r"\d{10}", n)):
        return "cedula", n
    return "pasaporte", normalize_passport(n)  # PAS, NIE y otros documentos extranjeros


def phones_of(v: Any) -> list[str]:
    """Todos los números de la celda. Separadores: / , ; | o salto de línea ('0984147446/072807260/').
    Dentro de cada parte se quitan espacios y signos ('1 917 3250913' → '19173250913'); si la parte trae varios
    números separados solo por espacios, también se toma cada uno."""
    out: list[str] = []
    for part in re.split(r"[/,;|\n]+", str(v if v is not None else "")):
        whole = re.sub(r"\D", "", part)
        cands = [whole] + [re.sub(r"\D", "", t) for t in part.split()]
        for d in cands:
            if len(d) >= 7 and d not in out:
                out.append(d)
    return out


def _core(v: Any) -> str:
    """Dígitos sin prefijos: +593 / 593 / 0 inicial (0991234567 = +593 99 123 4567 = 991234567)."""
    d = re.sub(r"\D", "", str(v if v is not None else ""))
    if d.startswith("00"):
        d = d[2:]
    if d.startswith("593") and len(d) >= 11:
        d = d[3:]
    return d.lstrip("0")


def phones_match(a: Any, b: Any) -> bool:
    """Mismo número aunque uno tenga prefijo de país o de provincia: iguales, o uno termina en el otro (mín. 7 dígitos).
    Ej.: '2386205' = '072386205'; '19173250913' = '+1 917 325 0913'; '0991234567' = '+593991234567'."""
    x, y = _core(a), _core(b)
    if len(x) < 7 or len(y) < 7:
        return False
    return x == y or x.endswith(y) or y.endswith(x)


def phone_key(v: Any) -> str:
    """Comparación de celulares: últimos 9 dígitos (0991234567 = +593991234567 = 991234567)."""
    d = re.sub(r"\D", "", _s(v))
    return d[-9:] if len(d) >= 9 else d


def _phone(v: Any) -> str | None:
    """'2999999/0999999999/' → el primer celular (09…), o el primer número válido."""
    parts = [re.sub(r"\D", "", p) for p in re.split(r"[/,;\s]+", _s(v)) if p]
    cands = [p for p in parts if PHONE.match(p)]
    cel = [p for p in cands if p.startswith("09")]
    return (cel or cands or [None])[0]


def _header_index(hdr: list[str]) -> dict[str, Any]:
    idx: dict[str, Any] = {}
    for name in STUDENT_COLS + PARENT_COLS["Padre"] + PARENT_COLS["Madre"]:
        if name not in hdr:
            raise BadRequest(f"Al Excel le falta la columna «{name}».")
        idx[name] = hdr.index(name)
    tipos = [i for i, h in enumerate(hdr) if h == "Tipo documento"]
    if len(tipos) < 3:
        raise BadRequest("Al Excel le faltan las columnas «Tipo documento» (estudiante, padre y madre).")
    idx["_tipos"] = tipos[:3]
    return idx


def parse_roster(content: bytes) -> dict[str, Any]:
    """Lee el Excel y devuelve los registros (en memoria) y un resumen sin datos personales."""
    import openpyxl
    try:
        wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001
        raise BadRequest("No se pudo leer el archivo. Debe ser un Excel (.xlsx).") from exc
    ws = wb.worksheets[0]
    rows = ws.iter_rows(values_only=True)
    hdr = [_s(h) for h in (next(rows, None) or [])]
    idx = _header_index(hdr)
    t_est, t_pad, t_mad = idx["_tipos"]
    records: list[dict[str, Any]] = []
    problems = {"sin_correo": 0, "curso_no_reconocido": 0, "sin_documento": 0, "cedula_no_valida": 0,
                "sin_representante": 0, "duplicado": 0}
    seen: set[str] = set()
    for r in rows:
        if not r or not any(r):
            continue
        g = lambda name: r[idx[name]] if idx[name] < len(r) else None  # noqa: E731
        email = _s(g("E-mail")).lower()
        if not email or "@" not in email:
            problems["sin_correo"] += 1
            continue
        if email in seen:
            problems["duplicado"] += 1
            continue
        seen.add(email)
        # El curso y el paralelo los elige el estudiante al confirmar; del Excel solo se toma como referencia.
        course = parse_course(_s(g("Curso")))
        if not course:
            problems["curso_no_reconocido"] += 1
        doc = _doc(r[t_est] if t_est < len(r) else None, g("Num documento"))
        if not doc:
            problems["sin_documento"] += 1
            continue
        if doc[0] == "cedula" and not validate_ecuadorian_dni(doc[1]):
            problems["cedula_no_valida"] += 1  # se importa igual: es el dato oficial de la institución
        first = _title(g("Nombre"))
        last = _title(" ".join(x for x in (_s(g("Primer Apellido")), _s(g("Segundo Apellido"))) if x))
        reps = []
        for rel, cols, tcol in (("Padre", PARENT_COLS["Padre"], t_pad), ("Madre", PARENT_COLS["Madre"], t_mad)):
            pn, pa1, pa2, pdoc, ptel, pmail, plegal = (r[idx[c]] if idx[c] < len(r) else None for c in cols)
            d = _doc(r[tcol] if tcol < len(r) else None, pdoc)
            if not d or not _s(pn):
                continue
            rf, rl = _title(pn), _title(" ".join(x for x in (_s(pa1), _s(pa2)) if x))
            reps.append({"relationship": rel, "firstNames": rf, "lastNames": rl, "names": f"{rf} {rl}".strip(),
                         "docType": d[0], "cedula": d[1], "phone": _phone(ptel), "phones": phones_of(ptel),
                         "email": _s(pmail).lower() or None, "legal": _s(plegal).upper() == "SI"})
        if not reps:
            problems["sin_representante"] += 1
        # Representante principal: quien figura como representante legal; si nadie, la madre; si no, el padre.
        primary = next((x for x in reps if x["legal"]), None) or next((x for x in reps if x["relationship"] == "Madre"), None) \
            or (reps[0] if reps else None)
        for x in reps:
            x["isPrimary"] = x is primary
        records.append({"email": email, "student": {"firstNames": first, "lastNames": last, "names": f"{first} {last}".strip(),
                                                     "docType": doc[0], "cedula": doc[1]},
                        "representatives": reps,
                        # Curso del Excel, solo de referencia (el estudiante elige el suyo al confirmar).
                        "ref": {"course": course[0], "paralelo": course[1], "specialty": course[2]} if course else None})
    return {"records": records, "summary": {"filas_validas": len(records), **problems,
                                            "pasaportes": sum(1 for x in records if x["student"]["docType"] == "pasaporte")}}


async def save_roster(records: list[dict[str, Any]], actor_id: str) -> dict[str, int]:
    """Guarda (cifrado) cada registro. Reimportar actualiza y deja inactivos los que ya no están; no borra nada."""
    from app.modules.students.service import enc
    col = db()["student_roster"]
    now = utcnow()
    import_id = ObjectId()
    created = updated = 0
    for x in records:
        eh = email_hash(x["email"])
        res = await col.update_one(
            {"emailHash": eh},
            {"$set": {"emailHash": eh, "docHash": hash_field(x["student"]["cedula"]),
                      "dataEnc": enc(json.dumps(x, ensure_ascii=False)),
                      "active": True, "importId": import_id, "updatedAt": now},
             "$setOnInsert": {"createdAt": now, "status": "sin_ingreso", "userId": None}}, upsert=True)
        if res.upserted_id:
            created += 1
        else:
            updated += 1
    gone = await col.update_many({"importId": {"$ne": import_id}, "active": True}, {"$set": {"active": False, "updatedAt": now}})
    linked = await link_accounts()
    summary = {"nuevos": created, "actualizados": updated, "inactivados": gone.modified_count, **linked}
    await db()["roster_imports"].insert_one({"importId": import_id, "createdAt": now, "createdBy": actor_id, "summary": summary})
    return summary


# ── vínculo con las cuentas y estado de cada estudiante de la base ───────────
# sin_ingreso: aún no entra al sistema · ingreso: ya entró pero no confirma sus datos · registrado: datos confirmados.
STATUS_LABELS = {"sin_ingreso": "No ha ingresado", "ingreso": "Ingresó, sin confirmar datos", "registrado": "Registrado"}


async def _status_for(user_id: Any) -> str:
    prof = await db()["student_profiles"].find_one({"userId": user_id}, {"completed": 1})
    return "registrado" if prof and prof.get("completed") else "ingreso"


async def sync_user(user_id: Any, email: str | None) -> str | None:
    """Asocia la cuenta del estudiante con su fila de la base (por correo o, si no, por cédula) y actualiza su estado.
    Se llama al ingresar, al registrarse y cada vez que cambian sus datos. No toca la cuenta ni sus solicitudes."""
    col = db()["student_roster"]
    row = await col.find_one({"emailHash": email_hash(email), "active": True}, {"_id": 1, "status": 1, "userId": 1}) if email else None
    if not row:
        prof = await db()["student_profiles"].find_one({"userId": user_id}, {"cedulaHash": 1})
        if prof and prof.get("cedulaHash"):
            row = await col.find_one({"docHash": prof["cedulaHash"], "active": True, "userId": {"$in": [None, user_id]}},
                                     {"_id": 1, "status": 1, "userId": 1})
    if not row:
        return None
    if row.get("userId") not in (None, user_id):
        return row.get("status")  # ya está asociada a otra cuenta: no se cambia (lo revisa el SUPERADMIN)
    status = await _status_for(user_id)
    now = utcnow()
    upd: dict[str, Any] = {"userId": user_id, "status": status, "statusAt": now}
    if row.get("userId") is None:
        upd["linkedAt"] = now
    if status == "registrado" and row.get("status") != "registrado":
        upd["registeredAt"] = now
    await col.update_one({"_id": row["_id"]}, {"$set": upd})
    return status


async def link_accounts() -> dict[str, int]:
    """Asocia todas las cuentas de estudiante que ya existen con la base (las creadas antes de importar el Excel)."""
    # Filas importadas antes de que existiera el estado: empiezan como "no ha ingresado".
    await db()["student_roster"].update_many({"status": {"$exists": False}}, {"$set": {"status": "sin_ingreso", "userId": None}})
    linked = registered = 0
    async for u in db()["users"].find({"role": "STUDENT"}, {"email": 1}):
        st = await sync_user(u["_id"], u.get("email"))
        if st:
            linked += 1
            registered += st == "registrado"
    return {"cuentasVinculadas": linked, "registrados": registered}


async def find_for_email(email: str | None) -> dict[str, Any] | None:
    """Registro de la base para ese correo (descifrado), o None."""
    if not email:
        return None
    doc = await db()["student_roster"].find_one({"emailHash": email_hash(email), "active": True})
    if not doc:
        return None
    from app.modules.students.service import dec
    try:
        return json.loads(dec(doc["dataEnc"]) or "null")
    except (ValueError, TypeError):
        return None


async def roster_active() -> bool:
    return bool(await db()["student_roster"].find_one({"active": True}, {"_id": 1}))


def normalize_key(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn").lower()
