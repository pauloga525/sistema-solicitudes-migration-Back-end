"""Solo Google, correo de estudiante (.est), colaboradores sin acceso y activación del sistema (fechas de envío)."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from tests.conftest import SA_EMAIL, Actor, register_student
from tests.test_google import CLIENT, KEY, token


@pytest.fixture
def alumno(client):
    return register_student(client)


@pytest.fixture
def solo_google(client, monkeypatch):
    """Configuración de producción: Google configurado y sin ingreso por contraseña."""
    from app.core import config
    from app.modules.auth import router as auth_router
    from app.modules.superadmin import users as sa_users

    s = replace(config.get_settings(), google_client_id=CLIENT, allow_password_login=False, staff_temp_password=False)
    monkeypatch.setattr(auth_router, "get_settings", lambda: s)
    monkeypatch.setattr(sa_users, "get_settings", lambda: s)
    client.app.state.google_key_resolver = lambda _t: KEY.public_key()
    yield s
    del client.app.state.google_key_resolver


def test_correo_de_estudiante():
    from app.core.config import get_settings
    s = get_settings()
    assert s.is_student_email("mariaperez.est@uets.edu.ec")
    assert s.is_student_email("Maria.Perez.EST@UETS.edu.ec")
    for e in ("jperezl@uets.edu.ec", ".est@uets.edu.ec", "mariaperez.est@gmail.com", "estudiante@uets.edu.ec", None):
        assert not s.is_student_email(e), e


def test_sin_contrasena_solo_google(client, superadmin, solo_google):
    a = Actor(client)
    sess = a.get("/auth/session").json()
    assert sess["passwordLogin"] is False and sess["passwordRegistration"] is False
    r = a.post("/auth/login", json={"username": SA_EMAIL, "password": "lo-que-sea"})
    assert r.status_code == 403 and r.json()["code"] == "PASSWORD_LOGIN_DISABLED"
    r = a.post("/auth/register", json={"email": "x.est@uets.edu.ec", "password": "clave-larga-1", "confirmPassword": "clave-larga-1"})
    assert r.status_code == 403
    # el SUPERADMIN crea personal sin contraseña temporal: ingresa con Google
    r = superadmin.post("/superadmin/users", json={"email": "jvera@uets.edu.ec", "name": "Jorge Luis Vera Ochoa",
                                                   "cedula": "0912345675", "role": "ADMIN"})
    assert r.status_code == 201 and r.json()["tempPassword"] is None
    uid = r.json()["user"]["id"]
    assert superadmin.post(f"/superadmin/users/{uid}/reset-password").status_code == 400
    r = Actor(client).post("/auth/google", json={"credential": token(email="jvera@uets.edu.ec", sub="g-jv")})
    assert r.status_code == 200 and r.json()["user"]["role"] == "ADMIN"


def test_estudiante_est_se_registra_con_google(client, solo_google, mongo):
    r = Actor(client).post("/auth/google", json={"credential": token(email="anaperez.est@uets.edu.ec", sub="g-ana")})
    assert r.status_code == 200 and r.json()["user"]["role"] == "STUDENT"
    assert r.json()["redirectTo"] == "/estudiante/perfil"


def test_colaborador_queda_registrado_y_superadmin_le_da_acceso(client, superadmin, solo_google, mongo):
    t = token(email="mlopezc@uets.edu.ec", sub="g-doc", name="Maria Lopez Cardenas")
    r = Actor(client).post("/auth/google", json={"credential": t})
    assert r.status_code == 403 and r.json()["code"] == "STAFF_NOT_ENABLED"
    assert "Departamento de Sistemas" in r.json()["message"]
    assert mongo.users.count_documents({"email": "mlopezc@uets.edu.ec"}) == 0  # no se crea cuenta
    Actor(client).post("/auth/google", json={"credential": t})  # segundo intento: no duplica
    req = mongo.access_requests.find_one({"email": "mlopezc@uets.edu.ec"})
    assert req["status"] == "pending" and req["attempts"] == 2 and req["name"] == "Maria Lopez Cardenas"
    assert mongo.user_events.find_one({"eventType": "LOGIN_FAILED", "metadata.reason": "staff_not_enabled"})

    lst = superadmin.get("/superadmin/access-requests").json()
    assert lst["pending"] == 1 and lst["rows"][0]["email"] == "mlopezc@uets.edu.ec"
    rid = lst["rows"][0]["id"]
    assert superadmin.post(f"/superadmin/access-requests/{rid}/grant", json={"role": "ADMIN", "reason": "corto"}).status_code == 400
    r = superadmin.post(f"/superadmin/access-requests/{rid}/grant", json={"role": "ADMIN", "reason": "Autoridad que revisa solicitudes"})
    assert r.status_code == 201
    assert superadmin.post(f"/superadmin/access-requests/{rid}/grant", json={"role": "ADMIN", "reason": "Autoridad que revisa solicitudes"}).status_code == 409
    u = mongo.users.find_one({"email": "mlopezc@uets.edu.ec"})
    assert u["role"] == "ADMIN" and u["passwordHash"] is None
    # ahora ingresa con Google y ve la bandeja
    a = Actor(client)
    r = a.post("/auth/google", json={"credential": t})
    assert r.status_code == 200 and r.json()["user"]["role"] == "ADMIN"
    assert a.get("/requests").status_code == 200
    assert superadmin.get("/superadmin/access-requests").json()["pending"] == 0


def test_descartar_y_permisos(client, superadmin, alumno, solo_google, mongo):
    Actor(client).post("/auth/google", json={"credential": token(email="otro.docente@uets.edu.ec", sub="g-x")})
    rid = superadmin.get("/superadmin/access-requests").json()["rows"][0]["id"]
    st = alumno
    assert st.get("/superadmin/access-requests").status_code == 403
    r = superadmin.post(f"/superadmin/access-requests/{rid}/dismiss", json={"reason": "No corresponde"})
    assert r.status_code == 200
    assert mongo.access_requests.find_one({"email": "otro.docente@uets.edu.ec"})["status"] == "dismissed"
    assert superadmin.get("/superadmin/access-requests", params={"status": "dismissed"}).json()["total"] == 1
    assert superadmin.get("/superadmin/access-requests", params={"status": "x"}).status_code == 400


# ── activación del sistema ───────────────────────────────────────────────────
def _fmt(d: datetime) -> str:
    return d.strftime("%Y-%m-%dT%H:%M")


def test_fechas_de_envio(client, auth, superadmin, aporte_activo, mongo):
    """Un solo periodo de envío (desde / hasta + trimestre del comprobante) que define solo el SUPERADMIN."""
    from app.modules.system.service import reset_settings_cache
    st = register_student(client)
    body = {"requestType": "proceso_mejora", "representativeLinkId": st.link_id, "payload": {"subjects": ["Matemática"]}}
    now = datetime.now()
    ok = lambda a, b: {"start": _fmt(a), "end": _fmt(b), "trimestre": "Segundo trimestre"}  # noqa: E731
    # solo el SUPERADMIN
    assert client.put("/system/submission-window", headers=auth, json=ok(now, now + timedelta(days=1))).status_code == 403
    assert st.put("/system/submission-window", json=ok(now, now + timedelta(days=1))).status_code == 403
    # validaciones
    assert superadmin.put("/system/submission-window", json={"start": _fmt(now), "end": None, "trimestre": "Primer trimestre"}).status_code == 400
    r = superadmin.put("/system/submission-window", json=ok(now, now - timedelta(days=1)))
    assert r.status_code == 400 and "posterior" in r.json()["message"]
    assert superadmin.put("/system/submission-window", json={**ok(now, now + timedelta(days=1)), "trimestre": "Cuarto"}).status_code == 400
    # ya cerrado
    r = superadmin.put("/system/submission-window", json=ok(now - timedelta(days=10), now - timedelta(days=1)))
    assert r.status_code == 200 and r.json()["state"] == "cerrado"
    w = client.get("/system/submission-window").json()
    assert w["open"] is False and "cerrado" in w["message"]
    r = st.post("/me/requests", json=body)
    assert r.status_code == 400 and r.json()["code"] == "SUBMISSION_CLOSED"
    assert st.post("/me/requests/preview", json=body).status_code == 400
    # todavía no abre
    superadmin.put("/system/submission-window", json=ok(now + timedelta(days=1), now + timedelta(days=5)))
    assert "todavía no" in client.get("/system/submission-window").json()["message"]
    assert st.post("/me/requests", json=body).status_code == 400
    # abierto: se envía y la solicitud guarda el trimestre del comprobante
    superadmin.put("/system/submission-window", json=ok(now - timedelta(days=1), now + timedelta(days=5)))
    w = client.get("/system/submission-window").json()
    assert w["open"] is True and w["trimestre"] == "Segundo trimestre"
    r = st.post("/me/requests", json=body)
    assert r.status_code == 201
    assert mongo.requests.find_one({"requestNumber": r.json()["requestNumber"]})["trimestre"] == "Segundo trimestre"
    assert mongo.user_events.count_documents({"eventType": "SUBMISSION_WINDOW_UPDATED"}) == 3
    # sin fechas definidas: no se puede enviar
    mongo.system_settings.update_many({}, {"$unset": {"submissionStart": "", "submissionEnd": ""}})
    reset_settings_cache()
    w = client.get("/system/submission-window").json()
    assert w["state"] == "sin_fechas" and w["open"] is False and "todavía no definió" in w["message"]


def test_estudiante_y_representante_con_pasaporte(client, aporte_activo, mongo):
    """Estudiante o representante extranjero: se registran con pasaporte."""
    from tests.conftest import REP_NAME, split_name
    a = Actor(client, "10.0.0.9")
    r = a.post("/auth/register", json={"email": "extranjero.est@uets.edu.ec", "password": "clave-estudiante-1",
                                       "confirmPassword": "clave-estudiante-1"})
    assert r.status_code == 201, r.text
    base = {**split_name("Lucas Andres Silva Moreno"), "course": "5to", "paralelo": "B"}
    # un pasaporte no pasa como cédula, y un pasaporte con símbolos no se acepta
    assert a.put("/me/profile", json={**base, "cedula": "AB123456"}).status_code == 400
    assert a.put("/me/profile", json={**base, "cedula": "AB#12", "docType": "pasaporte"}).status_code == 400
    r = a.put("/me/profile", json={**base, "cedula": "ab 123-456", "docType": "pasaporte"})
    assert r.status_code == 200, r.text
    assert r.json()["profile"]["cedula"] == "AB123456" and r.json()["profile"]["docType"] == "pasaporte"
    r = a.post("/me/representatives", json={**split_name(REP_NAME), "cedula": "P9876543", "docType": "pasaporte",
                                            "phone": "0998765432", "email": "papa@gmail.com", "relationship": "Padre",
                                            "isPrimary": True})
    assert r.status_code == 201, r.text
    rep = r.json()["representatives"][0]
    assert rep["docType"] == "pasaporte" and rep["cedula"] == "P9876543"
    r = a.post("/me/requests", json={"requestType": "proceso_mejora", "representativeLinkId": rep["linkId"],
                                     "payload": {"subjects": ["Matemática"]}})
    assert r.status_code == 201, r.text
    req = mongo.requests.find_one({"requestNumber": r.json()["requestNumber"]})
    assert req["studentDni"] == "AB123456" and req["representativeDocType"] == "pasaporte"
    assert a.get(f"/me/requests/{r.json()['_id']}/pdf").content[:5] == b"%PDF-"
