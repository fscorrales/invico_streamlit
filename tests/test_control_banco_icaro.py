"""
Tests del cruce frontend ICARO vs SSCC (cuenta corriente 130832-03).

Cubren las funciones puras de
``src.pages.controles.control_banco.control_icaro_sscc`` (sin red, sin
``st.session_state``: DataFrame -> DataFrame):

- ``_filtrar_egresos_sscc``: solo egresos de la cuenta objetivo; se
  excluyen depósitos y otras cuentas.
- ``_filtrar_comprobantes_icaro``: solo CYO/PA6 de la cuenta objetivo;
  REG y otros tipos quedan fuera.
- ``_agregar_retenciones``: el neto de cada comprobante resta sus
  retenciones vinculadas por ``id_carga``, agrupadas por código (un
  pivote ``ret_<CODIGO>`` por código presente).
- ``_cruce_mensual``: join outer por ``ejercicio``/``mes`` con
  ``diferencia = sscc_egresos - icaro_bruto`` recalculada sobre sumas,
  ubicada en la columna inmediatamente después de ``icaro_bruto``.
  No lleva columna ``icaro_comprobantes``.
"""

import pandas as pd
import pytest

from src.pages.controles.control_banco.control_icaro_sscc import (
    _agregar_retenciones,
    _cruce_mensual,
    _filtrar_comprobantes_icaro,
    _filtrar_egresos_sscc,
    _mascara_cta_cte,
)


# ──────────────────────────────────────────────
# Filtros de los dos lados del cruce
# ──────────────────────────────────────────────


# -------------------------------------------------
def test_mascara_cta_cte_acepta_ambos_formatos() -> None:
    """Reconoce el formato SSCC ("130832-03") e ICARO ("130832003")."""
    serie = pd.Series(["130832-03", "130832003", "130832-05", "130832004"])

    mascara = _mascara_cta_cte(serie)

    # La cuenta 130832-XX hermana no debe matchear por contains.
    assert mascara.tolist() == [True, True, False, False]


# -------------------------------------------------
def test_filtrar_egresos_sscc_excluye_depositos_y_absolutiza() -> None:
    """Conserva débitos/cheques de la cuenta; depósitos y otras cuentas, no.

    Los importes vienen con signo negativo en la colección: los egresos
    quedan normalizados a magnitud (abs).
    """
    df = pd.DataFrame(
        {
            "cta_cte": ["130832-03", "130832-03", "130832-05", "130832-03"],
            "movimiento": ["DEBITO", "DEPOSITO", "DEBITO", "12345"],
            "importe": [-100.0, -999.0, -5.0, -200.0],
        }
    )

    out = _filtrar_egresos_sscc(df)

    # El depósito de la propia cuenta y el débito de otra cuenta quedan
    # fuera; el cheque (nro. de movimiento) queda y todos los egresos
    # se expresan en positivo.
    assert out["importe"].tolist() == [100.0, 200.0]


# -------------------------------------------------
def test_filtrar_egresos_sscc_dataframe_vacio_o_sin_cta() -> None:
    """Sin filas o sin columna ``cta_cte`` devuelve una copia sin filtrar."""
    vacio = _filtrar_egresos_sscc(pd.DataFrame())
    assert vacio.empty

    sin_cta = pd.DataFrame({"movimiento": ["DEBITO"], "importe": [1.0]})
    out = _filtrar_egresos_sscc(sin_cta)
    assert out["importe"].tolist() == [1.0]


# -------------------------------------------------
def test_filtrar_comprobantes_icaro_incluye_solo_cyo_pa6() -> None:
    """CYO y PA6 (cualquier caja) de la cuenta; REG y otras cuentas, no.

    La cuenta se reconoce en su formato ICARO ("130832003") y también
    en el unificado ("130832-03").
    """
    df = pd.DataFrame(
        {
            "cta_cte": [
                "130832003",
                "130832003",
                "130832003",
                "130832-03",
                "130832-05",
            ],
            "tipo": ["CYO", "PA6", "REG", "cyo", "CYO"],
            "importe": [10.0, 20.0, 30.0, 40.0, 50.0],
        }
    )

    out = _filtrar_comprobantes_icaro(df)

    # El "cyo" en minúscula se normaliza y el CYO de otra cuenta no entra.
    assert out["tipo"].str.upper().tolist() == ["CYO", "PA6", "CYO"]


# ──────────────────────────────────────────────
# Neto de comprobantes (retenciones por id_carga y por código)
# ──────────────────────────────────────────────


# -------------------------------------------------
def test_agregar_retenciones_netea_y_agrupa_por_codigo() -> None:
    """Resta las retenciones de cada ``id_carga`` agrupadas por código."""
    carga = pd.DataFrame(
        {
            "id_carga": ["00001C", "00002F"],
            "importe": [1000.0, 500.0],
        }
    )
    retenciones = pd.DataFrame(
        {
            # Dos filas del mismo código en el mismo comprobante: se
            # agrupan en una sola columna; el id ajeno se ignora.
            "id_carga": ["00001C", "00001C", "00001C", "00009C"],
            "codigo": ["GCIAS", "GCIAS", "IIBB", "SUSS"],
            "importe": [100.0, 25.0, 50.0, 999.0],
        }
    )

    out = _agregar_retenciones(carga, retenciones)

    fila_1 = out.loc[out["id_carga"] == "00001C"].iloc[0]
    assert fila_1["ret_GCIAS"] == pytest.approx(125.0)
    assert fila_1["ret_IIBB"] == pytest.approx(50.0)
    assert fila_1["total_retenciones"] == pytest.approx(175.0)
    assert fila_1["neto"] == pytest.approx(825.0)

    # Sin retenciones: total en 0 y neto igual al importe.
    fila_2 = out.loc[out["id_carga"] == "00002F"].iloc[0]
    assert fila_2["total_retenciones"] == pytest.approx(0.0)
    assert fila_2["neto"] == pytest.approx(500.0)


# -------------------------------------------------
def test_agregar_retenciones_sin_retenciones_deja_neto_igual_importe() -> None:
    """Colección de retenciones vacía: no crea columnas ``ret_*``."""
    carga = pd.DataFrame({"id_carga": ["00001C"], "importe": [300.0]})

    out = _agregar_retenciones(carga, pd.DataFrame())

    assert not any(col.startswith("ret_") for col in out.columns)
    assert out["total_retenciones"].tolist() == [0.0]
    assert out["neto"].tolist() == [300.0]


# -------------------------------------------------
def test_agregar_retenciones_dataframe_carga_vacio() -> None:
    """Carga vacía: devuelve vacío sin tocar nada."""
    out = _agregar_retenciones(pd.DataFrame(), pd.DataFrame())
    assert out.empty


# ──────────────────────────────────────────────
# Cruce mensual
# ──────────────────────────────────────────────


# -------------------------------------------------
def test_cruce_mensual_join_externo_y_diferencia() -> None:
    """Meses de un solo lado se completan con 0; diferencia = SSCC − neto."""
    df_sscc = pd.DataFrame(
        {
            "ejercicio": [2026, 2026],
            "mes": ["01/2026", "02/2026"],
            "importe": [100.0, 200.0],
        }
    )
    df_icaro = pd.DataFrame(
        {
            "ejercicio": [2026, 2026],
            "mes": ["01/2026", "03/2026"],
            "importe": [150.0, 300.0],
            "neto": [120.0, 300.0],
            "total_retenciones": [30.0, 0.0],
            "ret_GCIAS": [30.0, 0.0],
        }
    )

    cruce = _cruce_mensual(df_sscc, df_icaro).set_index("mes")

    # 01: tiene datos de ambos lados.
    assert cruce.loc["01/2026", "sscc_egresos"] == pytest.approx(100.0)
    assert cruce.loc["01/2026", "icaro_bruto"] == pytest.approx(150.0)
    assert cruce.loc["01/2026", "icaro_retenciones"] == pytest.approx(30.0)
    assert cruce.loc["01/2026", "ret_GCIAS"] == pytest.approx(30.0)
    # Diferencia: egreso SSCC − bruto ICARO (100 − 150), sin usar
    # retenciones ni neto.
    assert cruce.loc["01/2026", "diferencia"] == pytest.approx(100.0 - 150.0)

    # 02: solo SSCC → ICARO en 0 y diferencia igual al egreso.
    assert cruce.loc["02/2026", "icaro_neto"] == pytest.approx(0.0)
    assert cruce.loc["02/2026", "diferencia"] == pytest.approx(200.0)

    # 03: solo ICARO → SSCC en 0 y diferencia igual al bruto ICARO en
    # negativo.
    assert cruce.loc["03/2026", "sscc_egresos"] == pytest.approx(0.0)
    assert cruce.loc["03/2026", "diferencia"] == pytest.approx(-300.0)


# -------------------------------------------------
def test_cruce_mensual_sin_lados_con_datos_devuelve_vacio() -> None:
    """Sin datos de ninguno de los dos lados no hay cruce."""
    assert _cruce_mensual(pd.DataFrame(), pd.DataFrame()).empty


# -------------------------------------------------
def test_cruce_mensual_solo_un_lado_igual_no_explota() -> None:
    """Solo SSCC (o solo ICARO): todas las columnas esperadas existen."""
    df_sscc = pd.DataFrame(
        {"ejercicio": [2026], "mes": ["06/2026"], "importe": [50.0]}
    )

    cruce = _cruce_mensual(df_sscc, pd.DataFrame())

    assert not cruce.empty
    for columna in (
        "sscc_egresos",
        "icaro_bruto",
        "icaro_retenciones",
        "icaro_neto",
        "diferencia",
    ):
        assert columna in cruce.columns, columna
    assert cruce.loc[0, "icaro_neto"] == pytest.approx(0.0)
    assert cruce.loc[0, "diferencia"] == pytest.approx(50.0)


# -------------------------------------------------
def test_cruce_mensual_diferencia_usa_bruto_y_orden_columnas() -> None:
    """La diferencia es egreso − bruto (sin retenciones) y va justo
    después de ``icaro_bruto``, antes del resto de las columnas."""
    df_sscc = pd.DataFrame(
        {"ejercicio": [2026], "mes": ["05/2026"], "importe": [1000.0]}
    )
    df_icaro = pd.DataFrame(
        {
            "ejercicio": [2026],
            "mes": ["05/2026"],
            "importe": [1300.0],
            "neto": [1200.0],
            "total_retenciones": [100.0],
            "ret_GCIAS": [60.0],
            "ret_337": [40.0],
        }
    )

    cruce = _cruce_mensual(df_sscc, df_icaro)

    # Con el neto daría -200; con el bruto da -300, sin importar ret_*.
    assert cruce.loc[0, "diferencia"] == pytest.approx(1000.0 - 1300.0)
    # Orden pedido: diferencia inmediatamente después de icaro_bruto y
    # el resto de las columnas (retenciones, ret_* y neto) después.
    assert list(cruce.columns) == [
        "ejercicio",
        "mes",
        "sscc_egresos",
        "icaro_bruto",
        "diferencia",
        "icaro_retenciones",
        "ret_337",
        "ret_GCIAS",
        "icaro_neto",
    ]
    # Las ret_* y el neto se conservan como columnas del cruce.
    assert cruce.loc[0, "ret_337"] == pytest.approx(40.0)
    assert cruce.loc[0, "icaro_neto"] == pytest.approx(1200.0)