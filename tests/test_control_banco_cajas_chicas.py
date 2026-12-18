"""
Tests de la clasificación de cajas chicas (2.8) vía rfondos04 FAP.

Regla SIIF: en 4112-1-1 (aperturas, pata débito) y 4111-1-1
(cierros/RFP), los ``nro_original`` iguales al ``nro_fondo`` de las
aperturas FAP —sin fondo permanente, glosa "FONDO PERM" excluida como
en el back de control_otros_gastos— pasan a "2.8 Cajas Chicas"; el
resto queda en "2.2.2 Pago a Proveedores". En SSCC, el cod 006 con
concepto "CAJA CHICA" (cierres) también va a 2.8 (regla inline en
generate_banco_sscc).

Tests puros: DataFrames en memoria y ``fetch_dataframe`` mockeado.
"""

import pandas as pd
import pytest

from src.automation.analysis import control_banco
from src.automation.analysis.control_banco import (
    Categoria,
    _marcar_cajas_chicas_siif,
)
from src.constants.endpoints import Endpoints
from src.utils import APIResponseError

CAJAS = Categoria.cajas_chicas.value
PROVEEDORES = Categoria.proveedores.value


# ──────────────────────────────────────────────
# Fetch de rfondos04 (tipo FAP, sin fondo permanente)
# ──────────────────────────────────────────────


# -------------------------------------------------
def test_fetch_pide_fap_y_refiltra_en_cliente(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pedí ``tipoComprobante=FAP`` al back, re-filtro FAP y excluyo
    el fondo permanente (glosa "FONDO PERM") por las dudas."""
    registros = pd.DataFrame(
        {
            "tipo_comprobante": ["FAP", "FAP", "FAP", "PA3", "REV"],
            "nro_fondo": ["00073", "74", "27", "99", "88"],
            "glosa": [
                "APERTURA CAJA CHICA GCIA. ADM.",
                "APERTURA CAJA CHICA",
                "FONDO PERM GENERAL - CTA 106",
                "PA3 VIATICOS",
                "REV",
            ],
        }
    )
    captura: dict = {}

    def _fake(endpoint: str, params: dict = None, **kwargs: object) -> pd.DataFrame:
        captura["endpoint"] = endpoint
        captura["params"] = params
        return registros

    monkeypatch.setattr(control_banco, "fetch_dataframe", _fake)

    out = control_banco._fetch_aperturas_caja_chica_siif(2026)

    assert captura["endpoint"] == Endpoints.SIIF_RFONDOS04.value
    assert captura["params"] == {
        "limit": 0,
        "ejercicio": 2026,
        "tipoComprobante": "FAP",
    }
    # Quedan solo las 2 FAP de caja chica (sin FAP-fondo perm., ni PA3/REV)
    assert out["nro_fondo"].tolist() == ["00073", "74"]


# -------------------------------------------------
def test_fetch_sin_tipo_comprobante_lanza(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        control_banco,
        "fetch_dataframe",
        lambda *a, **k: pd.DataFrame({"nro_fondo": [73]}),
    )

    with pytest.raises(APIResponseError, match="tipo_comprobante"):
        control_banco._fetch_aperturas_caja_chica_siif(2026)


# -------------------------------------------------
def test_fetch_sin_glosa_lanza(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sin glosa no se puede excluir el fondo permanente: falla ruidoso."""
    monkeypatch.setattr(
        control_banco,
        "fetch_dataframe",
        lambda *a, **k: pd.DataFrame(
            {"tipo_comprobante": ["FAP"], "nro_fondo": [73]}
        ),
    )

    with pytest.raises(APIResponseError, match="glosa"):
        control_banco._fetch_aperturas_caja_chica_siif(2026)


# -------------------------------------------------
@pytest.mark.parametrize(
    ("glosa", "esperado"),
    [
        ("FONDO PERMANENTE GENERAL", True),
        ("fondo perm cta 106", True),
        ("APERTURA CAJA CHICA - GCIA. ADM.", False),
        ("CAJA CHICA FUNCIONAMIENTO", False),
        ("", False),
        (None, False),
    ],
)
def test_es_fondo_permanente(glosa: object, esperado: bool) -> None:
    """Regla idéntica a la del back de control_otros_gastos."""
    assert control_banco._es_fondo_permanente(glosa) is esperado


# -------------------------------------------------
def test_fetch_vacio_no_levanta_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        control_banco, "fetch_dataframe", lambda *a, **k: pd.DataFrame()
    )

    assert control_banco._fetch_aperturas_caja_chica_siif(2026).empty


# ──────────────────────────────────────────────
# Regla de marcado 4112-1-2 → 2.8
# ──────────────────────────────────────────────


# -------------------------------------------------
def test_marca_aperturas_y_cierres_fap() -> None:
    """4112-1-1 (aperturas) y 4111-1-1 (cierros) con nro en FAP entran;
    4111-1-1 con nro fuera de FAP, la pata 4112-1-2 y otras ctas no."""
    siif = pd.DataFrame(
        {
            "cta_contable": [
                "4112-1-1",
                "4111-1-1",
                "4111-1-1",
                "4112-1-2",
                "2111-1-1",
            ],
            "nro_original": ["73", "74", "80", "73", "73"],
            "clase": [PROVEEDORES] * 5,
        }
    )
    fap = pd.DataFrame(
        {"nro_fondo": ["00073", "74"], "tipo_comprobante": ["FAP", "FAP"]}
    )

    out = _marcar_cajas_chicas_siif(siif, fap)

    assert out["clase"].tolist() == [
        CAJAS,
        CAJAS,
        PROVEEDORES,
        PROVEEDORES,
        PROVEEDORES,
    ]


# -------------------------------------------------
def test_nro_fondo_numerico_matchea_con_libro() -> None:
    """``73.0`` numérico (excel/back) matchea con ``"73"`` del libro."""
    siif = pd.DataFrame(
        {
            "cta_contable": ["4112-1-1"],
            "nro_original": ["73"],
            "clase": [PROVEEDORES],
        }
    )

    out = _marcar_cajas_chicas_siif(siif, pd.DataFrame({"nro_fondo": [73.0]}))

    assert out["clase"].tolist() == [CAJAS]


# -------------------------------------------------
def test_fap_vacio_no_modifica() -> None:
    siif = pd.DataFrame(
        {
            "cta_contable": ["4112-1-1"],
            "nro_original": ["73"],
            "clase": [PROVEEDORES],
        }
    )

    out = _marcar_cajas_chicas_siif(siif, pd.DataFrame())

    assert out["clase"].tolist() == [PROVEEDORES]


# -------------------------------------------------
def test_fap_sin_nro_fondo_lanza() -> None:
    siif = pd.DataFrame(
        {
            "cta_contable": ["4112-1-1"],
            "nro_original": ["73"],
            "clase": [PROVEEDORES],
        }
    )

    with pytest.raises(APIResponseError, match="nro_fondo"):
        _marcar_cajas_chicas_siif(siif, pd.DataFrame({"importe": [1.0]}))