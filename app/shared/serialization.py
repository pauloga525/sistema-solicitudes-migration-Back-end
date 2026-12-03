"""Serializa documentos BSON igual que Mongoose `toJSON()` + `JSON.stringify`."""
from __future__ import annotations

import math
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from bson import Binary, Decimal128, ObjectId

from app.shared.utilities.dates import to_js_iso


def to_json(value: Any) -> Any:
    """Convierte cualquier valor de la base a algo que JSON acepta. Un dato con un tipo poco común (p. ej. datos
    migrados del sistema anterior: Decimal128, NaN, binarios) ya no tumba la respuesta con un error 500."""
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return int(value)  # Int64 de BSON incluido
    if isinstance(value, float):
        return value if math.isfinite(value) else None  # NaN / infinito no existen en JSON
    if isinstance(value, dict):
        return {str(k): to_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [to_json(v) for v in value]
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, datetime):
        return to_js_iso(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal128):
        d = value.to_decimal()
        return float(d) if d.is_finite() else None
    if isinstance(value, Decimal):
        return float(value) if value.is_finite() else None
    if isinstance(value, (bytes, bytearray, Binary)):
        return None  # los binarios no se envían al navegador
    return str(value)  # Regex, Timestamp y otros tipos raros: como texto
