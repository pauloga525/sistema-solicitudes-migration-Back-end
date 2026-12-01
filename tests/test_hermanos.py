"""Un representante con varios hijos: cada hijo puede registrarlo/confirmarlo."""
from __future__ import annotations

from tests.conftest import VALID_REP_DNI, Actor, register_student
from tests.test_base_estudiantes import row, xlsx


def test_hermanos_confirman_mismo_representante(client, superadmin, aporte_activo, mongo):
    madre = ("ROSA", "RUIZ", "PAZ", "CI", "0102030400", "0991112223", "rosa@gmail.com", "SI")
    rows = [row("hijo.uno.est@uets.edu.ec", "LUIS", "MORA", "RUIZ", "EDUCACIÓN GENERAL BÁSICA Básica Media 5 B ", "CI", "0105566772", madre=madre),
            row("hijo.dos.est@uets.edu.ec", "ANA", "MORA", "RUIZ", "EDUCACIÓN GENERAL BÁSICA Básica Media 6 B ", "CI", "0109876540", madre=madre)]
    assert superadmin.post("/superadmin/roster/import", files={"archivo": ("b.xlsx", xlsx(rows))}).status_code == 200
    for i, (email, course) in enumerate((("hijo.uno.est@uets.edu.ec", "5to"), ("hijo.dos.est@uets.edu.ec", "6to"))):
        a = Actor(client, f"10.0.1.{i + 1}")
        a.post("/auth/register", json={"email": email, "password": "clave-estudiante-1", "confirmPassword": "clave-estudiante-1"})
        r = a.post("/me/profile/confirm", json={"course": course, "paralelo": "B", "repCedula": "0102030400",
                                                "repEmail": "rosa@gmail.com", "repPhone": "0991112223"})
        assert r.status_code == 200, r.text
    assert mongo.representatives.count_documents({}) == 1
    assert mongo.student_representatives.count_documents({"active": True}) == 2


def test_hermanos_registro_manual_mismo_representante(client, superadmin, aporte_activo, mongo):
    a = register_student(client)
    b = register_student(client, dni="0109876540", ip="10.0.0.9")
    assert mongo.representatives.count_documents({}) == 1
    assert mongo.student_representatives.count_documents({"active": True}) == 2


def test_hermano_confirma_con_representante_ya_registrado_a_mano(client, superadmin, aporte_activo, mongo):
    register_student(client)  # primer hijo, registro manual anterior a la base (representante VALID_REP_DNI)
    madre = ("JUAN CARLOS", "PEREZ", "LOPEZ", "CI", VALID_REP_DNI, "0991112223", "juan@gmail.com", "SI")
    rows = [row("hijo.tres.est@uets.edu.ec", "LUIS", "PEREZ", "MORA", "EDUCACIÓN GENERAL BÁSICA Básica Media 6 B ", "CI", "0109876540", madre=madre)]
    assert superadmin.post("/superadmin/roster/import", files={"archivo": ("b.xlsx", xlsx(rows))}).status_code == 200
    a = Actor(client, "10.0.2.1")
    a.post("/auth/register", json={"email": "hijo.tres.est@uets.edu.ec", "password": "clave-estudiante-1", "confirmPassword": "clave-estudiante-1"})
    body = {"course": "6to", "paralelo": "B", "repCedula": VALID_REP_DNI, "repEmail": "juan@gmail.com", "repPhone": "0991112223"}
    r = a.post("/me/profile/confirm", json=body)
    assert r.status_code == 200, r.text
    r2 = a.post("/me/profile/confirm", json=body)  # reintento (doble clic, red lenta): no falla ni duplica
    assert r2.status_code == 200 and r2.json()["completed"], r2.text
    assert mongo.representatives.count_documents({}) == 1
    assert mongo.student_representatives.count_documents({"active": True}) == 2
    assert mongo.student_profiles.count_documents({}) == 2


def test_confirmacion_a_medias_se_completa(client, superadmin, aporte_activo, mongo):
    """Si el perfil quedó guardado pero falta el vínculo, volver a confirmar lo completa."""
    madre = ("ROSA", "RUIZ", "PAZ", "CI", "0102030400", "0991112223", "rosa@gmail.com", "SI")
    rows = [row("hijo.cuatro.est@uets.edu.ec", "LUIS", "MORA", "RUIZ", "EDUCACIÓN GENERAL BÁSICA Básica Media 5 B ", "CI", "0105566772", madre=madre)]
    assert superadmin.post("/superadmin/roster/import", files={"archivo": ("b.xlsx", xlsx(rows))}).status_code == 200
    a = Actor(client, "10.0.3.1")
    a.post("/auth/register", json={"email": "hijo.cuatro.est@uets.edu.ec", "password": "clave-estudiante-1", "confirmPassword": "clave-estudiante-1"})
    body = {"course": "5to", "paralelo": "B", "repCedula": "0102030400", "repEmail": "rosa@gmail.com", "repPhone": "0991112223"}
    assert a.post("/me/profile/confirm", json=body).status_code == 200
    mongo.student_representatives.update_many({}, {"$set": {"active": False, "isPrimary": False}})  # simula el corte
    r = a.post("/me/profile/confirm", json=body)
    assert r.status_code == 200 and r.json()["completed"] and len(r.json()["representatives"]) == 1, r.text
    # con datos del representante incorrectos sigue rechazando
    assert a.post("/me/profile/confirm", json={**body, "repEmail": "otro@gmail.com"}).status_code == 400


def test_telefonos_del_representante_cualquiera_sirve():
    from app.modules.students.roster import phones_match, phones_of
    assert phones_of("0984111222/072800000/") == ["0984111222", "072800000"]
    assert phones_of("1 917 3250000/") == ["19173250000"] or "19173250000" in phones_of("1 917 3250000/")
    assert phones_of("0996000111/2386000/") == ["0996000111", "2386000"]
    assert "0981000111" in phones_of("0981000111 0985000222") and "0985000222" in phones_of("0981000111 0985000222")
    assert phones_match("0996000111", "+593 99 600 0111") and phones_match("2386000", "072386000")
    assert phones_match("19173250000", "+1 917 325 0000")
    assert not phones_match("0996000111", "0996000112") and not phones_match("123", "123")


def test_confirmar_sin_telefono(client, superadmin, aporte_activo, mongo):
    madre = ("ROSA", "RUIZ", "PAZ", "CI", "0102030400", "0984111222/072800000/1 917 3250000/", "rosa@gmail.com", "SI")
    rows = [row("hijo.cinco.est@uets.edu.ec", "LUIS", "MORA", "RUIZ", "EDUCACIÓN GENERAL BÁSICA Básica Media 5 B ", "CI", "0105566772", madre=madre)]
    assert superadmin.post("/superadmin/roster/import", files={"archivo": ("b.xlsx", xlsx(rows))}).status_code == 200
    a = Actor(client, "10.0.4.1")
    a.post("/auth/register", json={"email": "hijo.cinco.est@uets.edu.ec", "password": "clave-estudiante-1", "confirmPassword": "clave-estudiante-1"})
    body = {"course": "5to", "paralelo": "B", "repCedula": "0102030400", "repEmail": "rosa@gmail.com"}
    # sin teléfono no se puede; con otro número se avisa, y si el estudiante acepta, continúa con ese número
    assert a.post("/me/profile/confirm", json=body).status_code == 400
    r = a.post("/me/profile/confirm", json={**body, "repPhone": "0999999999"})
    assert r.status_code == 409 and r.json()["code"] == "REP_PHONE_DIFFERENT"
    assert "no corresponde con el registrado en la institución" in r.json()["message"]
    assert mongo.student_profiles.count_documents({}) == 0  # el aviso no guarda nada
    r = a.post("/me/profile/confirm", json={**body, "repPhone": "+1 917 325 0000"})  # cualquiera de los registrados
    assert r.status_code == 200, r.text
    assert r.json()["representatives"][0]["phone"] == "+19173250000"


def test_telefono_distinto_aceptado(client, superadmin, aporte_activo, mongo):
    madre = ("ROSA", "RUIZ", "PAZ", "CI", "0102030400", "0984111222/", "rosa@gmail.com", "SI")
    rows = [row("hijo.seis.est@uets.edu.ec", "LUIS", "MORA", "RUIZ", "EDUCACIÓN GENERAL BÁSICA Básica Media 5 B ", "CI", "0105566772", madre=madre)]
    assert superadmin.post("/superadmin/roster/import", files={"archivo": ("b.xlsx", xlsx(rows))}).status_code == 200
    a = Actor(client, "10.0.5.1")
    a.post("/auth/register", json={"email": "hijo.seis.est@uets.edu.ec", "password": "clave-estudiante-1", "confirmPassword": "clave-estudiante-1"})
    body = {"course": "5to", "paralelo": "B", "repCedula": "0102030400", "repEmail": "rosa@gmail.com", "repPhone": "0999999999"}
    assert a.post("/me/profile/confirm", json=body).status_code == 409
    r = a.post("/me/profile/confirm", json={**body, "repPhoneAck": True})
    assert r.status_code == 200, r.text
    assert r.json()["representatives"][0]["phone"] == "0999999999"
    ev = mongo.user_events.find_one({"eventType": "PROFILE_CONFIRMED_FROM_ROSTER"})
    assert ev["metadata"] == {"repPhoneDifferent": True}


def test_no_se_filtran_los_datos_del_representante(client, superadmin, aporte_activo, mongo):
    """Ni la ficha ni los errores al confirmar muestran los datos registrados del representante (solo se comparan en el servidor)."""
    madre = ("ROSA", "RUIZ", "PAZ", "CI", "0102030400", "0984111222/", "rosa.secreta@gmail.com", "SI")
    padre = ("PEDRO", "MORA", "LUNA", "CI", "0111222337", "0977000111/", "pedro.secreto@gmail.com", "NO")
    rows = [row("hijo.siete.est@uets.edu.ec", "LUIS", "MORA", "RUIZ", "EDUCACIÓN GENERAL BÁSICA Básica Media 5 B ", "CI", "0105566772",
                padre=padre, madre=madre)]
    assert superadmin.post("/superadmin/roster/import", files={"archivo": ("b.xlsx", xlsx(rows))}).status_code == 200
    a = Actor(client, "10.0.9.1")
    a.post("/auth/register", json={"email": "hijo.siete.est@uets.edu.ec", "password": "clave-estudiante-1", "confirmPassword": "clave-estudiante-1"})
    secretos = ("0102030400", "0984111222", "rosa.secreta", "0111222337", "0977000111", "pedro.secreto", "Rosa", "Pedro")
    textos = [a.get("/me/profile").text]
    base = {"course": "5to", "paralelo": "B"}
    for b in ({"repCedula": "0111222337", "repEmail": "x@gmail.com", "repPhone": "0990000000"},   # datos del otro padre
              {"repCedula": "0109876540", "repEmail": "x@gmail.com", "repPhone": "0990000000"},   # documento equivocado
              {"repCedula": "0102030400", "repEmail": "x@gmail.com", "repPhone": "0990000000"},   # correo equivocado
              {"repCedula": "0102030400", "repEmail": "rosa.secreta@gmail.com", "repPhone": "0990000000"}):  # teléfono distinto
        textos.append(a.post("/me/profile/confirm", json={**base, **b}).text)
    for t in textos:
        for x in secretos:
            # el estudiante puede ver lo que él mismo escribió, pero nunca lo registrado que no escribió
            if x not in ("0102030400", "rosa.secreta", "0111222337"):
                assert x not in t, (x, t)
    assert "0984111222" not in "".join(textos)
