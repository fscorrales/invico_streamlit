"""
Tests del relleno de nulos antes del POST al snapshot (asiento 16411).

El modelo del back ControlBancoSIIFDocument exige str NO nulos: un
cta_cte/desc nulo hacía que Pydantic descartara el documento en
silencio. Además compute_control_cruzado debe rellenar ANTES del
groupby (dropna=True descarta claves NaN en silencio).
"""

import math

import pandas as pd

from src.automation.analysis.control_banco import (
    CTA_SIN_MAPEAR,
    _rellenar_nulos_snapshot,
)


# ──────────────────────────────────────────────
# Relleno para el snapshot
# ──────────────────────────────────────────────


# -------------------------------------------------
def test_rellena_cta_cte_y_desc_nulos() -> None:
    """cta_cte nulo → sentinel; desc/aux nulos → ""; numéricos intactos."""
    df = pd.DataFrame(
        {
            "cta_cte": [None, "130832-05"],
            "desc_cta_contable": [None, "CUENTA"],
            "auxiliar_1": [None, "310"],
            "clase": ["2.2.1 Pago a Contratistas", "2.1.1 Pago al Personal"],
            "saldo": [3817696859.2, -10.0],
        }
    )

    out = _rellenar_nulos_snapshot(df)

    assert out["cta_cte"].tolist() == [CTA_SIN_MAPEAR, "130832-05"]
    assert out["desc_cta_contable"].tolist() == ["", "CUENTA"]
    assert out["auxiliar_1"].tolist() == ["", "310"]
    # clase y numéricos no se tocan
    assert out["clase"].tolist() == ["2.2.1 Pago a Contratistas", "2.1.1 Pago al Personal"]
    assert out["saldo"].tolist() == [3817696859.2, -10.0]
    # sin nulos en ninguna columna object
    for col in out.select_dtypes(include="object").columns:
        assert not out[col].isna().any(), col


# -------------------------------------------------
def test_groupby_del_cruce_no_pierde_filas() -> None:
    """La fila con cta_cte nulo SOBREVIVE al groupby del cruce."""
    df = pd.DataFrame(
        {
            "ejercicio": [2026],
            "mes": ["12/2026"],
            "fecha": ["09/12/2026"],
            "clase": ["2.2.1 Pago a Contratistas"],
            "cta_cte": [None],
            "saldo": [-3817696859.2],
        }
    )
    df = _rellenar_nulos_snapshot(df)
    df["saldo"] = df["saldo"] * -1

    g = df.groupby(["ejercicio", "mes", "fecha", "clase", "cta_cte"])[
        "saldo"
    ].sum().reset_index()

    assert len(g) == 1  # sin el relleno, groupby(dropna=True) la tiraba
    assert g["cta_cte"].iloc[0] == CTA_SIN_MAPEAR
    assert math.isclose(g["saldo"].iloc[0], 3817696859.2)