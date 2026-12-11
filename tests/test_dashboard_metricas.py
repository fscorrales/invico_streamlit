"""
Tests de las métricas del Dashboard (importe total de diferencias).

Cada control del Dashboard tiene una función ``_metrica_*`` que recibe el
snapshot (``DataFrame``) y devuelve ``MetricaControl(importe,
registros_con_dif)``. Tests puros: DataFrames en memoria, sin red, sin
ejecutar ``render()`` ni tocar ``st.session_state`` (solo se importan
las definiciones del módulo de la página).

Reglas de cálculo que se blindan acá:

- Recursos / Aporte Empresario / Banco: resta ``columna_a - columna_b``
  (fila a fila; el total coincide con ``total_a - total_b``).
- ICARO: el importe EXCLUYE la estructura ``01-00-00-03-354``.
- Otros Gastos (Fondos Permanentes): ``dif_acum`` de la ÚLTIMA fila
  (es acumulado, no se suma).
- Tolerancia: solo cuentan como "con diferencias" los registros con
  ``|dif| > 0,01``.
- Importes: aceptan número crudo o cadena formateada (``parse_moneda_ar``).
"""

from collections.abc import Callable
from pathlib import Path

import pandas as pd
import pytest

from src.pages.dashboard import (
    CONTROLES,
    MetricaControl,
    PROCESOS,
    _metrica_aporte_empresario,
    _metrica_banco,
    _metrica_columna,
    _metrica_debitos_bancarios,
    _metrica_escribanos,
    _metrica_haberes,
    _metrica_honorarios,
    _metrica_icaro_anual,
    _metrica_obras,
    _metrica_otros_gastos,
    _metrica_recursos,
    _metrica_resta,
    _metrica_viaticos,
    _normalizar_mensajes,
)

# Raíz del proyecto: los paths de ``pagina`` son relativos a ella
# (pytest puede correr con cwd en ``tests/``).
RAIZ = Path(__file__).resolve().parents[1]


# --------------------------------------------------
def _df(**columnas: list) -> pd.DataFrame:
    """Snapshot mínimo en memoria con las columnas indicadas."""
    return pd.DataFrame(columnas)


# ──────────────────────────────────────────────
# Restas (Recursos, Banco y helper genérico)
# ──────────────────────────────────────────────


# --------------------------------------------------
def test_resta_total_y_registros_con_diferencia() -> None:
    """Total = suma de las restas por fila; 0 exacto no cuenta."""
    df = _df(a=[100.0, 200.0, 300.0], b=[90.0, 200.0, 350.0])

    resumen = _metrica_resta(df, "a", "b")

    assert resumen is not None
    assert resumen.importe == pytest.approx(-40.0)  # +10 + 0 - 50
    assert resumen.registros_con_dif == 2


# --------------------------------------------------
def test_resta_falta_columna_devuelve_none() -> None:
    """Sin la columna requerida no hay métrica (la tarjeta muestra —)."""
    assert _metrica_resta(_df(a=[1.0]), "a", "b") is None


# --------------------------------------------------
def test_metrica_recursos_total_sin_clasificar() -> None:
    """Control Recursos: importe total sin separar por grupo."""
    df = _df(
        grupo=["FONAVI", "OTROS", "FONAVI"],
        recursos_siif=[100.0, 200.0, 300.0],
        depositos_banco=[90.0, 200.0, 350.0],
    )

    resumen = _metrica_recursos(df)

    assert resumen is not None
    assert resumen.importe == pytest.approx(-40.0)  # 600 - 640
    assert resumen.registros_con_dif == 2


# --------------------------------------------------
def test_metrica_banco_total_siif_menos_sscc() -> None:
    """Control Banco: diferencia entre total SIIF y total SSCC."""
    df = _df(siif_importe=[100.0, 200.0], sscc_importe=[150.0, 140.0])

    resumen = _metrica_banco(df)

    assert resumen is not None
    assert resumen.importe == pytest.approx(10.0)  # 300 - 290
    assert resumen.registros_con_dif == 2  # -50 y +60


# ──────────────────────────────────────────────
# Aporte Empresario (signo de la retención)
# ──────────────────────────────────────────────


# --------------------------------------------------
def test_aporte_empresario_misma_formula_que_la_pagina() -> None:
    """``total_recurso - (total_retencion * -1)``: la retención viene negativa."""
    df = _df(recurso=[100.0, 200.0], retencion=[-80.0, -200.0])

    resumen = _metrica_aporte_empresario(df)

    assert resumen is not None
    # 300 - (280) = 20; por fila: +20 y 0 → 1 registro con diferencia.
    assert resumen.importe == pytest.approx(20.0)
    assert resumen.registros_con_dif == 1


# ──────────────────────────────────────────────
# ICARO (exclusión de estructura)
# ──────────────────────────────────────────────


# --------------------------------------------------
def test_icaro_anual_excluye_estructura_354() -> None:
    """Solo entra ``diferencia`` de las estructuras distintas a 01-00-00-03-354."""
    df = _df(
        estructura=["01-00-00-03-354", "01-00-00-01-100", "01-00-00-03-354"],
        diferencia=[999.0, 10.0, -5.0],
    )

    resumen = _metrica_icaro_anual(df)

    assert resumen is not None
    assert resumen.importe == pytest.approx(10.0)
    assert resumen.registros_con_dif == 1


# ──────────────────────────────────────────────
# Suma directa de la columna de diferencias
# ──────────────────────────────────────────────


# --------------------------------------------------
@pytest.mark.parametrize(
    ("metrica", "columna"),
    [
        (_metrica_obras, "diferencia"),
        (_metrica_haberes, "diferencia"),
        (_metrica_debitos_bancarios, "diferencia"),
        (_metrica_honorarios, "dif_importe_bruto"),
        (_metrica_viaticos, "dif_gasto_total"),
        (_metrica_escribanos, "dif_importe_neto"),
    ],
)
def test_suma_columna_diferencias(
    metrica: Callable[[pd.DataFrame], MetricaControl | None], columna: str
) -> None:
    """Suma la columna indicada y aplica la tolerancia de 0,01."""
    df = pd.DataFrame({columna: [5.0, -2.0, 0.005]})

    resumen = metrica(df)

    assert resumen is not None
    assert resumen.importe == pytest.approx(3.005)
    assert resumen.registros_con_dif == 2  # 0,005 no supera la tolerancia


# ──────────────────────────────────────────────
# Otros Gastos (acumulado)
# ──────────────────────────────────────────────


# --------------------------------------------------
def test_otros_gastos_toma_dif_acum_de_la_ultima_fila() -> None:
    """Fondos Permanentes: el acumulado NO se suma; se lee el último mes."""
    df = _df(
        mes=["01", "02", "03"],
        dif_mes=[10.0, -4.0, 0.0],
        dif_acum=[10.0, 6.0, 6.0],
    )

    resumen = _metrica_otros_gastos(df)

    assert resumen is not None
    assert resumen.importe == pytest.approx(6.0)  # NO 22 (=10-4+6)
    assert resumen.registros_con_dif == 2  # meses 01 y 02


# ──────────────────────────────────────────────
# Casos borde: sin datos y formatos
# ──────────────────────────────────────────────


# --------------------------------------------------
@pytest.mark.parametrize(
    "metrica",
    [
        _metrica_recursos,
        _metrica_aporte_empresario,
        _metrica_icaro_anual,
        _metrica_obras,
        _metrica_haberes,
        _metrica_honorarios,
        _metrica_viaticos,
        _metrica_escribanos,
        _metrica_debitos_bancarios,
        _metrica_otros_gastos,
        _metrica_banco,
    ],
)
def test_metrica_devuelve_none_con_df_vacio(
    metrica: Callable[[pd.DataFrame], MetricaControl | None],
) -> None:
    """Snapshot vacío → None (la tarjeta muestra «—» con su caption)."""
    assert metrica(pd.DataFrame()) is None


# --------------------------------------------------
def test_metrica_columna_acepta_importes_formateados() -> None:
    """Los string con formato AR/US pasan por ``parse_moneda_ar``."""
    df = pd.DataFrame({"diferencia": ["1.234,56", "$ -2.000,00"]})

    resumen = _metrica_columna(df, "diferencia")

    assert resumen is not None
    assert resumen.importe == pytest.approx(-765.44)
    assert resumen.registros_con_dif == 2


# ──────────────────────────────────────────────
# Estructura del Dashboard
# ──────────────────────────────────────────────


# --------------------------------------------------
def test_dashboard_define_11_controles_y_11_procesos() -> None:
    """Una tarjeta y un proceso de actualización por control, en el mismo orden."""
    assert len(CONTROLES) == 11
    assert len(PROCESOS) == 11
    assert [control.titulo for control in CONTROLES] == [
        proceso.titulo for proceso in PROCESOS
    ]


# --------------------------------------------------
def test_paginas_de_controles_existen_en_disco() -> None:
    """Los links «Ver control» apuntan a archivos registrados en app.py."""
    for control in CONTROLES:
        assert (RAIZ / control.pagina).is_file(), control.pagina


# --------------------------------------------------
def test_normalizar_mensajes_de_retornos_heterogeneos() -> None:
    """Los módulos devuelven list, None o str; todo queda como texto."""
    assert _normalizar_mensajes(None) == []
    assert _normalizar_mensajes(["ok", 1]) == ["ok", "1"]
    assert _normalizar_mensajes("proceso finalizado") == ["proceso finalizado"]