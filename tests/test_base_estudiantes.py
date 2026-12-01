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
    # los datos de los padres no se muestran: el estudiante los escribe y se comparan en el servidor
    assert "representatives" not in p["roster"] and p["roster"]["hasRepresentative"] is True
    assert "X1234567" not in str(p) and "ana@hotmail.com" not in str(p)
    assert a.put("/me/profile", json={"firstNames": "Otro", "lastNames": "Nombre Distinto", "cedula": "0109876540",
                                      "course": "7mo", "paralelo": "E"}).status_code == 409
    base = {"course": "7mo", "paralelo": "E"}
    assert a.post("/me/profile/confirm", json={**base, "paralelo": "Z"}).status_code == 400
    assert a.post("/me/profile/confirm", json=base).status_code == 400  # faltan los datos del representante
    madre = {"repDocType": "pasaporte", "repCedula": "x1234567", "repEmail": "ANA@hotmail.com ", "repPhone": "+593 99 765 4321"}
    # datos del padre, pero la representante legal es la madre
    r = a.post("/me/profile/confirm", json={**base, "repDocType": "cedula", "repCedula": "0111222337",
                                            "repEmail": "pedro@gmail.com", "repPhone": "0991234567"})
    assert r.status_code == 400 and r.json()["code"] == "REP_NOT_LEGAL" and "la madre" in r.json()["message"]
    r = a.post("/me/profile/confirm", json={**base, **madre, "repEmail": "otra@gmail.com"})
    assert r.status_code == 400 and r.json()["message"] == "El correo del representante registrado en la institución no coincide con el ingresado."
    r = a.post("/me/profile/confirm", json={**base, **madre, "repPhone": "0990000000"})
    assert r.status_code == 409 and r.json()["code"] == "REP_PHONE_DIFFERENT"
    r = a.post("/me/profile/confirm", json={**base, "repDocType": "cedula", "repCedula": "0102030400",
                                            "repEmail": "x@gmail.com", "repPhone": "0991112223"})
    assert r.status_code == 400 and r.json()["code"] == "REP_DOC_MISMATCH"
    assert mongo.student_profiles.count_documents({}) == 1  # los intentos fallidos no guardan nada (solo el estudiante previo)
    r = a.post("/me/profile/confirm", json={**base, **madre})
    assert r.status_code == 200, r.text
    assert r.json()["completed"] is True and r.json()["profile"]["cedula"] == "0109876540"
    links = r.json()["representatives"]
    assert len(links) == 1 and links[0]["isPrimary"] and links[0]["relationship"] == "Madre"  # solo la representante legal
    r = a.post("/me/profile/confirm", json={**base, **madre, "course": "5to", "paralelo": "B"})  # reintento: no duplica ni cambia
    assert r.status_code == 200 and len(r.json()["representatives"]) == 1 and r.json()["profile"]["course"] == "7mo"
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
    r = a.post("/me/profile/confirm", json={"course": "5to", "paralelo": "B", "repCedula": "0102030400",
                                            "repEmail": "rosa@gmail.com", "repPhone": "0991112223"})
    assert r.status_code == 200, r.text
    # Formulario (rutas /requests): vista previa y envío con la cédula oficial, nombres tomados del servidor
    form = {"requestType": "proceso_mejora", "representativeName": "Rosa Ruiz", "representativeDni": "0102030400",
            "studentName": "Ana Ruiz", "studentDni": "0107056539", "course": "5to", "paralelo": "B",
            "payload": {"subjects": ["Matemática"]}}
    r = a.post("/requests/preview", json=form)
    assert r.status_code == 201 and r.headers["content-type"] == "application/pdf", r.text
    assert a.post("/requests/preview", json={**form, "studentDni": "0109876540"}).status_code in (400, 403)  # identidad ajena
    assert a.post("/requests/preview", json={**form, "studentDni": "<x>"}).status_code == 400
    assert a.post("/requests", json={**form, "studentName": "Otro Nombre"}).status_code == 400  # solo datos del servidor
    r = a.post("/requests", json={**form, "studentName": " ana  ruiz "})
    assert r.status_code == 201, r.text
    link = a.get("/me/profile").json()["representatives"][0]["linkId"]
    r = a.post("/me/requests", json={"requestType": "proceso_mejora", "representativeLinkId": link,
                                     "payload": {"subjects": ["Inglés"]}})
    assert r.status_code == 201, r.text


def test_estado_en_la_base_y_vinculo_de_cuentas(client, superadmin, admin, aporte_activo, mongo):
    """Cada estudiante de la base queda asociado a su cuenta con un estado: no ha ingresado → ingresó → registrado."""
    from tests.conftest import register_student
    antes = register_student(client)  # cuenta creada antes de importar el Excel (registro manual, datos completos)
    rows = [row(antes.user["email"], "MARIA", "PEREZ", "LOPEZ", "EDUCACIÓN GENERAL BÁSICA Básica Media 5 B ", "CI", "0105566772",
                madre=("ROSA", "RUIZ", "PAZ", "CI", "0102030400", "0991112223", "rosa@gmail.com", "SI")),
            row("nuevo.uno.est@uets.edu.ec", "LUIS", "MORA", "RUIZ", "EDUCACIÓN GENERAL BÁSICA Básica Media 6 A ", "CI", "0109876540",
                madre=("ROSA", "RUIZ", "PAZ", "CI", "0102030400", "0991112223", "rosa@gmail.com", "SI")),
            row("nunca.entra.est@uets.edu.ec", "ANA", "VERA", "SOLIS", "BACHILLERATO Ciencias 1 BGUC F1 ", "CI", "0912345675")]
    r = superadmin.post("/superadmin/roster/import", files={"archivo": ("b.xlsx", xlsx(rows))})
    assert r.status_code == 200 and r.json()["result"]["cuentasVinculadas"] == 1 and r.json()["result"]["registrados"] == 1
    st = superadmin.get("/superadmin/roster").json()
    assert st["estados"] == {"ingreso": 0, "registrado": 1, "sin_ingreso": 2} and st["cuentasFuera"] == 0
    # el estudiante nuevo entra: queda "ingresó"; al confirmar sus datos, "registrado"
    a = Actor(client, "10.0.7.1")
    a.post("/auth/register", json={"email": "nuevo.uno.est@uets.edu.ec", "password": "clave-estudiante-1", "confirmPassword": "clave-estudiante-1"})
    assert superadmin.get("/superadmin/roster").json()["estados"]["ingreso"] == 1
    r = a.post("/me/profile/confirm", json={"course": "6to", "paralelo": "A", "repCedula": "0102030400",
                                            "repEmail": "rosa@gmail.com", "repPhone": "0991112223"})
    assert r.status_code == 200, r.text
    assert superadmin.get("/superadmin/roster").json()["estados"] == {"ingreso": 0, "registrado": 2, "sin_ingreso": 1}
    # lista con estado y cuenta, búsqueda por nombre y por cédula; solo SUPERADMIN
    lst = superadmin.get("/superadmin/roster/students").json()
    assert lst["total"] == 3
    luis = next(x for x in lst["rows"] if x["email"] == "nuevo.uno.est@uets.edu.ec")
    assert luis["estado"] == "registrado"
    assert luis["userId"] == str(mongo.users.find_one({"email": "nuevo.uno.est@uets.edu.ec"})["_id"])
    assert luis["course"] == "6to" and luis["paralelo"] == "A"
    assert superadmin.get("/superadmin/roster/students", params={"q": "vera"}).json()["rows"][0]["estado"] == "sin_ingreso"
    assert superadmin.get("/superadmin/roster/students", params={"q": "0912345675"}).json()["total"] == 1
    assert superadmin.get("/superadmin/roster/students", params={"estado": "sin_ingreso"}).json()["total"] == 1
    assert admin.get("/superadmin/roster/students").status_code == 403
    # una cuenta que no está en la base se cuenta aparte; vincular de nuevo no cambia nada ni crea cuentas
    # cuenta con otro correo pero la cédula de Ana (registro manual habilitado por el SUPERADMIN)
    o = Actor(client, "10.0.7.2")
    uid = o.post("/auth/register", json={"email": "ana.otra.est@uets.edu.ec", "password": "clave-estudiante-1",
                                         "confirmPassword": "clave-estudiante-1"}).json()["user"]["id"]
    assert superadmin.get("/superadmin/roster").json()["cuentasFuera"] == 1
    assert superadmin.post(f"/superadmin/students/{uid}/manual-profile", json={"enabled": True}).status_code == 200
    assert o.put("/me/profile", json={"firstNames": "Ana", "lastNames": "Vera Solis", "cedula": "0912345675",
                                      "course": "1ro_Bach", "paralelo": "F1", "specialty": "Ciencias"}).status_code == 200
    assert o.post("/me/representatives", json={"firstNames": "Rosa", "lastNames": "Ruiz Paz", "cedula": "0102030400", "phone": "0991112223",
                                               "email": "rosa@gmail.com", "relationship": "Madre", "isPrimary": True}).status_code == 201
    users_before = mongo.users.count_documents({})
    r = superadmin.post("/superadmin/roster/link")
    assert r.status_code == 200 and mongo.users.count_documents({}) == users_before
    st = superadmin.get("/superadmin/roster").json()
    assert st["estados"]["registrado"] == 3  # Ana quedó asociada por su cédula


def test_superadmin_registra_estudiante_a_mano(client, superadmin, admin, aporte_activo, mongo, monkeypatch):
    """El SUPERADMIN registra al estudiante con su representante; al ingresar con Google ya puede enviar solicitudes."""
    from dataclasses import replace

    from app.core import config
    from app.modules.auth import router as auth_router
    from tests.test_google import CLIENT, KEY, token
    body = {"email": "Nuevo.Manual.est@uets.edu.ec", "firstNames": "Carlos", "lastNames": "Mena", "docType": "cedula",
            "cedula": "0107056539", "course": "1ro_Bach", "paralelo": "F1", "specialty": "Ciencias",
            "representative": {"firstNames": "Lucia", "lastNames": "Mena Paz", "docType": "cedula", "cedula": "0102030400",
                               "phone": "0991112223", "email": "lucia@gmail.com", "relationship": "Madre"}}
    assert admin.post("/superadmin/students", json=body).status_code == 403
    assert superadmin.post("/superadmin/students", json={**body, "email": "x@gmail.com"}).status_code == 400
    assert superadmin.post("/superadmin/students", json={**body, "paralelo": "A"}).status_code == 400
    r = superadmin.post("/superadmin/students", json=body)  # cédula oficial que no pasa el verificador: se acepta
    assert r.status_code == 201 and r.json()["created"] and r.json()["completed"], r.text
    sid = r.json()["id"]
    assert superadmin.post("/superadmin/students", json=body).status_code == 409  # ya tiene datos
    assert mongo.user_events.find_one({"eventType": "STUDENT_CREATED_BY_SA"})
    # ingresa con Google: va directo a su panel, con datos completos, y envía la solicitud
    s = replace(config.get_settings(), google_client_id=CLIENT)
    monkeypatch.setattr(auth_router, "get_settings", lambda: s)
    client.app.state.google_key_resolver = lambda _t: KEY.public_key()
    try:
        st = Actor(client, "10.0.8.1")
        r = st.post("/auth/google", json={"credential": token(email="nuevo.manual.est@uets.edu.ec", sub="g-nuevo")})
        assert r.status_code == 200, r.text
        assert r.json()["user"]["id"] == sid and r.json()["redirectTo"] == "/estudiante"
    finally:
        del client.app.state.google_key_resolver
    me = st.get("/me/profile").json()
    assert me["profile"]["completed"] and me["representatives"][0]["isPrimary"]
    r = st.post("/requests/preview", json={"requestType": "proceso_mejora", "representativeName": "Lucia Mena Paz",
                                           "representativeDni": "0102030400", "studentName": "Carlos Mena", "studentDni": "0107056539",
                                           "course": "1ro_Bach", "paralelo": "F1", "payload": {"subjects": ["Matemática"]}})
    assert r.status_code == 201, r.text
    # cuenta que entró sin datos: el SUPERADMIN se los completa
    o = Actor(client, "10.0.8.2")
    o.post("/auth/register", json={"email": "sin.datos.est@uets.edu.ec", "password": "clave-estudiante-1", "confirmPassword": "clave-estudiante-1"})
    r = superadmin.post("/superadmin/students", json={**body, "email": "sin.datos.est@uets.edu.ec", "cedula": "0109876540"})
    assert r.status_code == 201 and not r.json()["created"] and r.json()["completed"]
    assert len(mongo.representatives.distinct("_id")) == 1  # la misma madre: un solo registro, dos hijos
