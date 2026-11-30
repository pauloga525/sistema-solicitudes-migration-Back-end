"""Validaciones de identidad (equivalentes a frontend-publico/src/pages/utils/validators.ts).

En el original solo se ejecutaban en el navegador; aquí el backend también las
aplica (requisito 6.11 de la migración), con exactamente el mismo algoritmo.
"""
import re

_LETTERS = re.compile(r"^[a-zA-ZáéíóúüñÁÉÍÓÚÜÑ\s]+$")


def validate_ecuadorian_dni(dni: str) -> bool:
    """Algoritmo módulo 10 del Registro Civil ecuatoriano."""
    if not re.fullmatch(r"\d{10}", dni or ""):
        return False
    province = int(dni[0:2])
    # 01–24: provincias; 30: ecuatorianos registrados en el exterior (Registro Civil).
    if not (1 <= province <= 24 or province == 30):
        return False
    if int(dni[2]) >= 6:
        return False
    coefficients = [2, 1, 2, 1, 2, 1, 2, 1, 2]
    total = 0
    for i in range(9):
        val = int(dni[i]) * coefficients[i]
        if val >= 10:
            val -= 9
        total += val
    check = 0 if total % 10 == 0 else 10 - (total % 10)
    return check == int(dni[9])


def validate_full_name(value: str) -> bool:
    """Al menos un nombre y dos apellidos (≥3 palabras de ≥2 caracteres)."""
    words = [w for w in (value or "").strip().split() if len(w) >= 2]
    return len(words) >= 3


def is_letters_only(value: str) -> bool:
    return bool(_LETTERS.match(value or ""))


def validate_person_name(value: str) -> bool:
    return is_letters_only(value) and validate_full_name(value)


# ── pasaporte (estudiantes y representantes extranjeros) ─────────────────────
DOC_TYPES = ("cedula", "pasaporte")
DOC_LABELS = {"cedula": "Cédula", "pasaporte": "Pasaporte"}


def normalize_passport(value: str) -> str:
    """Mayúsculas, sin espacios ni guiones (así se compara y se guarda)."""
    return re.sub(r"[\s-]", "", value or "").upper()


def validate_passport(value: str) -> bool:
    """De 5 a 20 letras y números (los formatos cambian por país; no hay dígito verificador común).
    Exactamente 10 dígitos se trata como cédula: así una cédula mal escrita no pasa como "pasaporte"."""
    v = normalize_passport(value)
    return bool(re.fullmatch(r"[A-Z0-9]{5,20}", v)) and not re.fullmatch(r"\d{10}", v)


def normalize_identity(value: str, doc_type: str) -> str:
    return normalize_passport(value) if doc_type == "pasaporte" else (value or "").strip()


def validate_identity(value: str, doc_type: str = "cedula") -> bool:
    return validate_passport(value) if doc_type == "pasaporte" else validate_ecuadorian_dni(value)


def validate_any_identity(value: str) -> bool:
    """Cédula ecuatoriana válida o pasaporte (para datos que ya vienen verificados del perfil)."""
    return validate_ecuadorian_dni(value) or validate_passport(value)
