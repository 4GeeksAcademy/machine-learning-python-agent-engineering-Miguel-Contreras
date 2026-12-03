"""Herramientas de Banco Faro disponibles para el asistente."""

from __future__ import annotations

import copy
import json
import logging
from calendar import monthrange
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .rag import buscar


CLIENTE_ACTUAL = "CL-104"
_DATOS_PATH = Path(__file__).resolve().parents[1] / "data" / "raw" / "banco.json"
_datos: dict[str, list[dict[str, Any]]] = {}
_PAGOS: dict[tuple[str, int], dict[str, Any]] = {}
logger = logging.getLogger(__name__)


def recargar_datos() -> None:
    """Recarga los datos bancarios y limpia los comprobantes de la sesión."""
    global _datos
    with _DATOS_PATH.open(encoding="utf-8") as archivo:
        _datos = json.load(archivo)
    _PAGOS.clear()


def _es_mi_prestamo(prestamo: dict[str, Any]) -> bool:
    titularidad = (
        prestamo.get("cliente_id")
        or prestamo.get("cliente")
        or prestamo.get("titular")
        or prestamo.get("titulares")
    )
    if isinstance(titularidad, list):
        return CLIENTE_ACTUAL in titularidad
    return titularidad == CLIENTE_ACTUAL


def _prestamo(codigo: str) -> dict[str, Any] | None:
    return next(
        (
            item
            for item in _datos.get("prestamos", [])
            if (item.get("codigo") or item.get("id")) == codigo
            and _es_mi_prestamo(item)
        ),
        None,
    )


def _fecha_siguiente(primer_vencimiento: str, cuotas_pagadas: int, dia: int) -> str:
    inicial = datetime.fromisoformat(primer_vencimiento).date()
    meses = inicial.year * 12 + inicial.month - 1 + cuotas_pagadas
    year, month = divmod(meses, 12)
    month += 1
    return date(year, month, min(dia, monthrange(year, month)[1])).isoformat()


def buscar_en_documentos(pregunta: str) -> dict[str, Any]:
    """Busca en la documentación de Banco Faro y devuelve fragmentos citables."""
    resultados = buscar(pregunta)
    if resultados:
        return {"fragmentos": resultados}
    return {
        "fragmentos": [],
        "aviso": "No se encontraron documentos relevantes",
    }


def consultar_prestamo(codigo: str) -> dict[str, Any]:
    """Consulta un préstamo del cliente actual y calcula su próxima cuota."""
    prestamo = _prestamo(codigo)
    if prestamo is None:
        return {"error": "no_encontrado"}

    plazo = int(
        prestamo["plazo"] if "plazo" in prestamo else prestamo["plazo_meses"]
    )
    pagadas = int(prestamo["cuotas_pagadas"])
    pendientes = max(0, plazo - pagadas)
    resultado: dict[str, Any] = {
        "codigo": codigo,
        "importe": prestamo["importe"],
        "plazo": plazo,
        "tin": prestamo["tin"],
        "cuota": prestamo["cuota"],
        "cuotas_pagadas": pagadas,
        "cuotas_pendientes": pendientes,
        "estado": "pagado" if pendientes == 0 else prestamo.get("estado", "activo"),
    }
    if pendientes:
        resultado["proxima_cuota"] = {
            "numero": pagadas + 1,
            "fecha_vencimiento": _fecha_siguiente(
                prestamo["primer_vencimiento"], pagadas, int(prestamo["dia_cobro"])
            ),
            "importe": prestamo["cuota"],
        }
    else:
        resultado["proxima_cuota"] = None
    return resultado


def _cuenta_cargo(prestamo: dict[str, Any]) -> dict[str, Any] | None:
    numero = prestamo.get("cuenta_cargo") or prestamo.get("cuenta")
    cuentas = _datos.get("cuentas", [])
    for cuenta in cuentas:
        titulares = (
            cuenta.get("cliente_id")
            or cuenta.get("cliente")
            or cuenta.get("titular")
            or cuenta.get("titulares")
        )
        if isinstance(titulares, list):
            es_del_cliente = CLIENTE_ACTUAL in titulares
        else:
            es_del_cliente = titulares == CLIENTE_ACTUAL
        if not es_del_cliente:
            continue
        identificador = (
            cuenta.get("numero") or cuenta.get("id") or cuenta.get("iban")
        )
        if numero is None or identificador == numero:
            return cuenta
    return None


def pagar_cuota(codigo: str, numero: int) -> dict[str, Any]:
    """Paga la siguiente cuota del préstamo, con comprobante idempotente."""
    prestamo = _prestamo(codigo)
    if prestamo is None:
        return {"error": "no_encontrado"}
    pagadas = int(prestamo["cuotas_pagadas"])
    previo = _PAGOS.get((codigo, numero))
    if numero <= pagadas and previo is not None:
        comprobante = copy.deepcopy(previo)
        comprobante["idempotente"] = True
        return comprobante
    if numero != pagadas + 1:
        return {"error": "cuota_inexistente"}
    cuenta = _cuenta_cargo(prestamo)
    if cuenta is None or float(cuenta["saldo"]) < float(prestamo["cuota"]):
        return {"error": "saldo_insuficiente"}

    cuenta["saldo"] = float(cuenta["saldo"]) - float(prestamo["cuota"])
    prestamo["cuotas_pagadas"] = pagadas + 1
    plazo = (
        prestamo["plazo"] if "plazo" in prestamo else prestamo["plazo_meses"]
    )
    if prestamo["cuotas_pagadas"] >= int(plazo):
        prestamo["estado"] = "pagado"
    comprobante = {
        "codigo": codigo,
        "numero": numero,
        "importe": prestamo["cuota"],
        "fecha": date.today().isoformat(),
        "saldo_nuevo": cuenta["saldo"],
        "estado": prestamo.get("estado", "activo"),
    }
    _PAGOS[(codigo, numero)] = copy.deepcopy(comprobante)
    return comprobante


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "buscar_en_documentos",
            "description": "Busca información normativa y operativa en los documentos de Banco Faro.",
            "parameters": {
                "type": "object",
                "properties": {"pregunta": {"type": "string"}},
                "required": ["pregunta"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "consultar_prestamo",
            "description": "Consulta un préstamo del cliente actual por su código.",
            "parameters": {
                "type": "object",
                "properties": {"codigo": {"type": "string"}},
                "required": ["codigo"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pagar_cuota",
            "description": "Paga una cuota solo después de confirmación explícita del cliente.",
            "parameters": {
                "type": "object",
                "properties": {
                    "codigo": {"type": "string"},
                    "numero": {"type": "integer"},
                },
                "required": ["codigo", "numero"],
                "additionalProperties": False,
            },
        },
    },
]

REGISTRO = {
    "buscar_en_documentos": buscar_en_documentos,
    "consultar_prestamo": consultar_prestamo,
    "pagar_cuota": pagar_cuota,
}

recargar_datos()
