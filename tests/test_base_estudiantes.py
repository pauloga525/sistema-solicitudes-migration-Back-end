"""Base de estudiantes de la institución: importar el Excel y que el estudiante solo confirme sus datos."""
from __future__ import annotations

import io

import openpyxl
from bson import ObjectId

from tests.conftest import Actor, register_student

HDR = ["Curso Lectivo", "Alumno Id", "Nombre", "Primer Apellido", "Segundo Apellido", "Curso", "Tipo documento", "Num documento",
       "E-mail", "Id Padre", "Nombre Padre", "Primer Apellido Padre", "Segundo Apellido Padre", "Tipo documento",
       "Num documento Padre", "Teléfonos Padre", "Banco Fuera España Padre", "Cuenta Padre", "Pagador Padre",
       "FORMA DE PAGO Padre", "Mail Padre", "Representante Legal Padre", "Id Madre", "Nombre Madre", "Primer Apellido Madre",
       "Segundo Apellido Madre", "Tipo documento", "Num documento Madre", "Teléfonos Madre", "Banco Fuera España Madre",
       "Cuenta Madre", "Pagador Madre", "FORMA DE PAGO Madre", "Mail Madre", "Representante Legal Madre"]


def row(email, nombre, ap1, ap2, curso, tipo, doc, padre=None, madre=None):
    r = {h: None for h in HDR}
    vals = [15, 1, nombre, ap1, ap2, curso, tipo, doc, email]
    out = vals + [None] * (len(HDR) - len(vals))
    if padre:
        out[10:16] = [padre[0], padre[1], padre[2], padre[3], padre[4], padre[5]]
        out[16:20] = ["BANCO", "CUENTA-SECRETA-123", "SI", "DEBITO"]  # columnas bancarias: nunca se leen
        out[20:22] = [padre[6], padre[7]]
    if madre:
        out[23:29] = [madre[0], madre[1], madre[2], madre[3], madre[4], madre[5]]
        out[33:35] = [madre[6], madre[7]]
    del r
    return out


def xlsx(rows) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(HDR)
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


ROWS = [
    row("lucas.silva.est@uets.edu.ec", "LUCAS ANDRES", "SILVA", "MORENO", "EDUCACIÓN GENERAL BÁSICA Básica Media 7 E ",
        "CI", "0109876540",
        padre=("PEDRO", "SILVA", "ROJAS", "CI", "0111222337", "2888888/0991234567/", "pedro@gmail.com", "NO"),
        madre=("ANA", "MORENO", "VERA", "PAS", "X1234567", "0997654321/", "ana@hotmail.com", "SI")),
    row("sofia.extranjera@uets.edu.ec", "SOFIA", "DIAZ", "LOPEZ", "BACHILLERATO Ciencias 1 BGUC F1 ", "NIE", "Y-123456",
        madre=("MARIA", "LOPEZ", "SANZ", "PAS", "PA99887", "0991112223", "maria@gmail.com", "NO")),
]


def test_importar_y_confirmar(client, superadmin, aporte_activo, mongo):
    # un estudiante que ya había registrado sus datos no se toca
    previo = register_student(client)
    prof_antes = mongo.student_profiles.find_one({"userId": ObjectId(previo.user["id"])})
    files = {"archivo": ("base.xlsx", xlsx(ROWS))}
    r = superadmin.post("/superadmin/roster/import?dryRun=true", files=files)
    assert r.status_code == 200, r.text
    s = r.json()["summary"]
    assert s["filas_validas"] == 2 and s["pasaportes"] == 1 and "records" not in r.json()
    assert mongo.student_roster.count_documents({}) == 0  # la vista previa no guarda nada
    r = superadmin.post("/superadmin/roster/import", files=files)
    assert r.status_code == 200 and r.json()["result"]["nuevos"] == 2
    doc = mongo.student_roster.find_one({})
    assert "dataEnc" in doc and "LUCAS" not in str(doc).upper() and "CUENTA-SECRETA" not in str(list(mongo.student_roster.find()))
    assert mongo.student_profiles.find_one({"userId": ObjectId(previo.user["id"])}) == prof_antes
    assert superadmin.get("/superadmin/roster").json()["activos"] == 2

    # el estudiante ingresa: ve sus datos, no puede llenarlos a mano, elige curso y confirma
    a = Actor(client, "10.0.0.7")
    r = a.post("/auth/register", json={"email": "lucas.silva.est@uets.edu.ec", "password": "clave-estudiante-1",
                                       "confirmPassword": "clave-estudiante-1"})
    assert r.status_code == 201
    p = a.get("/me/profile").json()
    assert p["profile"] is None and p["roster"]["student"]["names"] == "Lucas Andres Silva Moreno"
    reps = {x["relationship"]: x for x in p["roster"]["representatives"]}
    assert reps["Madre"]["isPrimary"] and reps["Madre"]["docType"] == "pasaporte" and reps["Padre"]["phone"] == "0991234567"
    assert a.put("/me/profile", json={"firstNames": "Otro", "lastNames": "Nombre Distinto", "cedula": "0109876540",
                                      "course": "7mo", "paralelo": "E"}).status_code == 409
    assert a.post("/me/profile/confirm", json={"course": "7mo", "paralelo": "Z"}).status_code == 400
    r = a.post("/me/profile/confirm", json={"course": "7mo", "paralelo": "E"})
    assert r.status_code == 200, r.text
    assert r.json()["completed"] is True and r.json()["profile"]["cedula"] == "0109876540"
    links = r.json()["representatives"]
    assert len(links) == 2 and next(x for x in links if x["isPrimary"])["relationship"] == "Madre"
    assert a.post("/me/profile/confirm", json={"course": "7mo", "paralelo": "E"}).status_code == 409
    rid = next(x for x in links if x["isPrimary"])["linkId"]
    r = a.post("/me/requests", json={"requestType": "proceso_mejora", "representativeLinkId": rid,
                                     "payload": {"subjects": ["Matemática"]}})
    assert r.status_code == 201, r.text

    # quien no está en la base no puede llenar sus datos hasta que el SUPERADMIN lo permita
    b = Actor(client, "10.0.0.8")
    r = b.post("/auth/register", json={"email": "nuevo.alumno.est@uets.edu.ec", "password": "clave-estudiante-1",
                                       "confirmPassword": "clave-estudiante-1"})
    p = b.get("/me/profile").json()
    assert p["roster"] is None and p["rosterMissing"] and not p["manualAllowed"]
    body = {"firstNames": "Nuevo Juan", "lastNames": "Alumno Perez", "cedula": "0102030400", "course": "5to", "paralelo": "B"}
    assert b.put("/me/profile", json=body).status_code == 403
    uid = r.json()["user"]["id"]
    assert superadmin.post(f"/superadmin/students/{uid}/manual-profile", json={"enabled": True}).status_code == 200
    assert b.get("/me/profile").json()["manualAllowed"] is True
    assert b.put("/me/profile", json=body).status_code == 200


def test_cedula_oficial_que_no_pasa_verificacion_puede_solicitar(client, superadmin, aporte_activo):
    """Datos de la base oficial: aunque la cédula no pase el dígito verificador, el estudiante puede enviar solicitudes."""
    rows = [row("ana.ruiz.est@uets.edu.ec", "ANA", "RUIZ", "", "EDUCACIÓN GENERAL BÁSICA Básica Media 5 B ", "CI", "0107056539",
                madre=("ROSA", "RUIZ", "", "CI", "0102030400", "0991112223", "rosa@gmail.com", "SI"))]
    assert superadmin.post("/superadmin/roster/import", files={"archivo": ("b.xlsx", xlsx(rows))}).status_code == 200
    a = Actor(client, "10.0.0.6")
    a.post("/auth/register", json={"email": "ana.ruiz.est@uets.edu.ec", "password": "clave-estudiante-1",
                                   "confirmPassword": "clave-estudiante-1"})
    r = a.post("/me/profile/confirm", json={"course": "5to", "paralelo": "B"})
    assert r.status_code == 200, r.text
    link = r.json()["representatives"][0]["linkId"]
    r = a.post("/me/requests", json={"requestType": "proceso_mejora", "representativeLinkId": link,
                                     "payload": {"subjects": ["Matemática"]}})
    assert r.status_code == 201, r.text
