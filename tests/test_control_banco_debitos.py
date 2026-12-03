"""
Tests de la desagregación de débitos bancarios (2.7) en `generate_banco_siif`.

Los débitos bancarios (partida 355 SIIF) impactan en 2111-1-1 dentro de
"2.2.2 Pago a Proveedores"; `_desagregar_debitos_bancarios` los pasa a
"2.7 Débitos Bancarios" cruzando contra el control Débitos Bancarios por
nro_original ↔ nro_comprobante (formatos "58" vs "00058/26") + importe.

Tests puros: DataFrames en memoria, sin red.
"""

import pandas as pd
import pytest

from src.automation.analysis import control_banco
from src.automation.analysis.control_banco import (
    Categoria,
    _desagregar_debitos_bancarios,
    _normalizar_nro_comprobante,
)
from src.constants.endpoints import Endpoints
from src.utils import APIResponseError

DEBITOS = Categoria.debitos_bancarios.value
PROVEEDORES = Categoria.proveedores.value


# ──────────────────────────────────────────────
# Normalización de números de comprobante
# ──────────────────────────────────────────────


# -------------------------------------------------
@pytest.mark.parametrize(
    ("valor", "esperado"),
    [
        ("00058/26", "58"),  # formato control con sufijo /aa
        ("00058/00", "58"),
        ("00123/01", "123"),
        ("58", "58"),  # formato nro_original del SIIF
        (58.0, "58"),  # por si viene numérico
        ("00000", "0"),  # vacío tras strip → "0"
        ("0", "0"),
    ],
)
def test_normalizar_nro_comprobante(valor: object, esperado: str) -> None:
    assert _normalizar_nro_comprobante(valor) == esperado


# ──────────────────────────────────────────────
# Casos borde del cruce
# ──────────────────────────────────────────────


# -------------------------------------------------
def test_debitos_vacio_no_modifica() -> None:
    siif = pd.DataFrame(
        {"cta_contable": ["2111-1-1"], "nro_original": ["58"], "saldo": [10.0],
         "clase": [PROVEEDORES]}
    )

    out = _desagregar_debitos_bancarios(siif, pd.DataFrame())

    assert out["clase"].tolist() == [PROVEEDORES]


# -------------------------------------------------
def test_columnas_faltantes_lanza_api_response_error() -> None:
    """Esquema distinto del backend: falla ruidosamente (AGENTS §3)."""
    siif = pd.DataFrame(
        {"cta_contable": ["2111-1-1"], "nro_original": ["58"], "saldo": [10.0],
         "clase": [PROVEEDORES]}
    )
    debitos = pd.DataFrame({"importe": [10.0]})  # falta nro_comprobante

    with pytest.raises(APIResponseError, match="nro_comprobante"):
        _desagregar_debitos_bancarios(siif, debitos)


# ──────────────────────────────────────────────
# Regla principal
# ──────────────────────────────────────────────


# -------------------------------------------------
def test_desagrega_por_nro_e_importe() -> None:
    """Doble clave: nro normalizado + importe (abs, 2 decimales)."""
    siif = pd.DataFrame(
        {
            "cta_contable": [
                "2111-1-1",  # match completo → 2.7
                "2111-1-1",  # nro distinto → sigue en proveedores
                "2111-1-3",  # otra cuenta → no tocar
                "2111-1-1",  # nro OK pero importe distinto → no matchea
                "2111-1-1",  # saldo negativo, matchea por abs → 2.7
            ],
            "nro_original": ["58", "61", "58", "58", "70"],
            "saldo": [366154.85, 1000.0, 366154.85, 999.99, -366154.85],
            "clase": [PROVEEDORES] * 5,
        }
    )
    debitos = pd.DataFrame(
        {
            "nro_comprobante": ["00058/26", "00070/26"],
            "importe": [366154.85, -366154.85],
        }
    )

    out = _desagregar_debitos_bancarios(siif, debitos)

    assert out["clase"].tolist() == [
        DEBITOS,
        PROVEEDORES,
        PROVEEDORES,
        PROVEEDORES,
        DEBITOS,
    ]


# -------------------------------------------------
def test_no_toca_otras_clases_del_df() -> None:
    """Solo 2111-1-1: una fila de honorarios con la misma clave no cambia."""
    siif = pd.DataFrame(
        {
            "cta_contable": ["2111-1-2"],
            "nro_original": ["58"],
            "saldo": [366154.85],
            "clase": [Categoria.contratistas.value],
        }
    )
    debitos = pd.DataFrame(
        {"nro_comprobante": ["00058/26"], "importe": [366154.85]}
    )

    out = _desagregar_debitos_bancarios(siif, debitos)

    assert out["clase"].tolist() == [Categoria.contratistas.value]


# ──────────────────────────────────────────────
# Fetch de los registros SIIF (gto_rpa03g, partida 355)
# ──────────────────────────────────────────────


# -------------------------------------------------
def test_fetch_gtorpa03g_filtra_partida_355(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Solo partida 355: '3550' y '100' quedan fuera; ' 355 ' y 355 entran."""
    registros = pd.DataFrame(
        {
            "partida": ["355", "3550", " 355 ", "100", 355],
            "nro_comprobante": ["a", "b", "c", "d", "e"],
            "importe": [1.0, 2.0, 3.0, 4.0, 5.0],
        }
    )
    captura: dict = {}

    def _fake(endpoint: str, params: dict = None, **kwargs: object) -> pd.DataFrame:
        captura["endpoint"] = endpoint
        captura["params"] = params
        return registros

    monkeypatch.setattr(control_banco, "fetch_dataframe", _fake)

    out = control_banco._fetch_debitos_bancarios_siif(2026)

    assert captura["endpoint"] == Endpoints.SIIF_GTO_RPA03G.value
    assert captura["params"] == {"limit": 0, "ejercicio": 2026}
    assert out["nro_comprobante"].tolist() == ["a", "c", "e"]


# -------------------------------------------------
def test_fetch_sin_columna_partida_lanza(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Esquema sin 'partida': falla ruidosamente (AGENTS §3)."""
    monkeypatch.setattr(
        control_banco,
        "fetch_dataframe",
        lambda *a, **k: pd.DataFrame({"importe": [1.0]}),
    )

    with pytest.raises(APIResponseError, match="partida"):
        control_banco._fetch_debitos_bancarios_siif(2026)


# -------------------------------------------------
def test_fetch_vacio_devuelve_vacio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sin datos (u hoja vacía sin columnas): no levanta error."""
    monkeypatch.setattr(
        control_banco, "fetch_dataframe", lambda *a, **k: pd.DataFrame()
    )

    out = control_banco._fetch_debitos_bancarios_siif(2026)

    assert out.empty