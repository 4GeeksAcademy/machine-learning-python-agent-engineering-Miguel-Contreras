"""Herramientas de Banco Faro disponibles para el asistente."""

from __future__ import annotations

import copy
import json
import logging
import math
import re
from calendar import monthrange
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .rag import buscar


CLIENTE_ACTUAL = "CL-104"
_DATOS_PATH = Path(__file__).resolve().parents[1] / "data" / "raw" / "banco.json"
_datos: dict[str, list[dict[str, Any]]] = {}
_PAGOS: dict[tuple[str, int], dict[str, Any]] = {}
_TRANSFERENCIAS: dict[str, dict[str, Any]] = {}
_ACUMULADO_DIARIO = 0.0
logger = logging.getLogger(__name__)


def recargar_datos() -> None:
    """Recarga los datos bancarios y limpia los comprobantes de la sesión."""
    global _datos, _ACUMULADO_DIARIO
    with _DATOS_PATH.open(encoding="utf-8") as archivo:
        _datos = json.load(archivo)
    _PAGOS.clear()
    _TRANSFERENCIAS.clear()
    _ACUMULADO_DIARIO = 0.0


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


def _es_cuenta_del_cliente(cuenta: dict[str, Any]) -> bool:
    titulares = (
        cuenta.get("cliente_id")
        or cuenta.get("cliente")
        or cuenta.get("titular")
        or cuenta.get("titulares")
    )
    if isinstance(titulares, list):
        return CLIENTE_ACTUAL in titulares
    return titulares == CLIENTE_ACTUAL


def _iban(cuenta: dict[str, Any]) -> str | None:
    valor = cuenta.get("iban")
    return valor if isinstance(valor, str) else None


def _cuenta_principal() -> dict[str, Any] | None:
    cuentas = [
        cuenta
        for cuenta in _datos.get("cuentas", [])
        if _es_cuenta_del_cliente(cuenta) and _iban(cuenta)
    ]
    for cuenta in cuentas:
        tipo = str(cuenta.get("tipo") or cuenta.get("clase") or "").lower()
        if (
            cuenta.get("principal") is True
            or cuenta.get("es_principal") is True
            or tipo in {"corriente", "cuenta corriente", "principal", "cuenta faro"}
        ):
            return cuenta
    return cuentas[0] if len(cuentas) == 1 else None


def _iban_valido(valor: str) -> bool:
    if not isinstance(valor, str):
        return False
    iban = valor.replace(" ", "").upper()
    if not re.fullmatch(r"[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}", iban):
        return False
    return int(iban[4:] + str(ord(iban[0]) - 55) + str(ord(iban[1]) - 55) + iban[2:4]) % 97 == 1


def transferir(iban_destino: str, importe: float, clave: str) -> dict[str, Any]:
    """Transfiere fondos con límite diario e idempotencia por clave."""
    global _ACUMULADO_DIARIO

    previo = _TRANSFERENCIAS.get(clave)
    if previo is not None:
        comprobante = copy.deepcopy(previo)
        comprobante["idempotente"] = True
        return comprobante

    if (
        isinstance(importe, bool)
        or not isinstance(importe, (int, float))
        or not math.isfinite(importe)
        or importe <= 0
    ):
        return {"error": "importe_invalido"}

    cuenta_origen = _cuenta_principal()
    iban_origen = _iban(cuenta_origen) if cuenta_origen is not None else None
    if (
        not _iban_valido(iban_destino)
        or iban_origen is None
        or iban_destino.replace(" ", "").upper() == iban_origen.replace(" ", "").upper()
    ):
        return {"error": "iban_invalido"}

    iban_destino_normalizado = iban_destino.replace(" ", "").upper()
    cuenta_destino = next(
        (
            cuenta
            for cuenta in _datos.get("cuentas", [])
            if _iban(cuenta) and _iban(cuenta).replace(" ", "").upper() == iban_destino_normalizado
        ),
        None,
    )
    es_cuenta_propia = cuenta_destino is not None and _es_cuenta_del_cliente(cuenta_destino)
    if not es_cuenta_propia and _ACUMULADO_DIARIO + importe > 10000:
        return {"error": "limite_diario_excedido"}
    if cuenta_origen is None or float(cuenta_origen.get("saldo", 0)) < importe:
        return {"error": "saldo_insuficiente"}

    cuenta_origen["saldo"] = float(cuenta_origen["saldo"]) - importe
    if cuenta_destino is not None:
        cuenta_destino["saldo"] = float(cuenta_destino.get("saldo", 0)) + importe
    if not es_cuenta_propia:
        _ACUMULADO_DIARIO += importe
    comprobante = {
        "clave": clave,
        "iban_origen": iban_origen,
        "iban_destino": iban_destino_normalizado,
        "importe": importe,
        "saldo_nuevo": cuenta_origen["saldo"],
        "estado": "ejecutada",
    }
    _TRANSFERENCIAS[clave] = copy.deepcopy(comprobante)
    return comprobante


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
    {
        "type": "function",
        "function": {
            "name": "transferir",
            "description": "Transfiere dinero solo después de confirmación explícita del cliente.",
            "parameters": {
                "type": "object",
                "properties": {
                    "iban_destino": {"type": "string"},
                    "importe": {"type": "number"},
                    "clave": {"type": "string"},
                },
                "required": ["iban_destino", "importe", "clave"],
                "additionalProperties": False,
            },
        },
    },
]

REGISTRO = {
    "buscar_en_documentos": buscar_en_documentos,
    "consultar_prestamo": consultar_prestamo,
    "pagar_cuota": pagar_cuota,
    "transferir": transferir,
}

recargar_datos()
