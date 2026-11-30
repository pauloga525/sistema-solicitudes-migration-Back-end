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
