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
- Materialidad: ``|importe| / base * 100`` con semáforo ✅ < 0,5% ≤
  ⚠️ < 2% ≤ 🔴; la serie ``mensual`` alimenta el gráfico de evolución.
"""

from collections.abc import Callable
from pathlib import Path

import pandas as pd
import pytest

from src.pages.dashboard import (
    CLAVES_CONTROLES,
    CONTROLES,
    FAMILIA_GASTOS,
    MetricaControl,
    PROCESOS,
    _base_control,
    _caption_resumen,
    _materialidad_pct,
    _mensual,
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
    _semaforo,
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
        (_metrica_viaticos, "dif_egreso_total"),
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


# ──────────────────────────────────────────────
# Materialidad y semáforo
# ──────────────────────────────────────────────


# --------------------------------------------------
@pytest.mark.parametrize(
    ("importe", "base", "esperado"),
    [
        (5.0, 1000.0, pytest.approx(0.5)),
        (-5.0, 1000.0, pytest.approx(0.5)),  # usa el valor absoluto
        (0.0, 0.0, None),  # sin base no hay %
        (5.0, None, None),
    ],
)
def test_materialidad_pct(
    importe: float, base: float | None, esperado: object
) -> None:
    """|importe| / |base| * 100; sin base (o nula) → None."""
    assert _materialidad_pct(importe, base) == esperado


# --------------------------------------------------
@pytest.mark.parametrize(
    ("pct", "esperado"),
    [
        (None, "ℹ️"),
        (0.1, "✅"),
        (0.49, "✅"),
        (0.5, "⚠️"),  # el umbral OK es exclusivo
        (1.9, "⚠️"),
        (2.0, "🔴"),  # el umbral ALTO es exclusivo
        (55.0, "🔴"),
    ],
)
def test_semaforo_de_materialidad(pct: float | None, esperado: str) -> None:
    """Semáforo ✅ < 0,5% ≤ ⚠️ < 2% ≤ 🔴 (ℹ️ sin datos)."""
    assert _semaforo(pct) == esperado


# --------------------------------------------------
def test_caption_combina_registros_y_materialidad() -> None:
    """Caption con estado de registros + semáforo y % sobre la base."""
    haberes = next(c for c in CONTROLES if c.clave == "control_haberes")
    resumen = MetricaControl(importe=50.0, registros_con_dif=3)

    caption = _caption_resumen(resumen, haberes, base=1000.0)

    # 50 / 1000 = 5% → 🔴
    assert caption == (
        "⚠️ 3 registros con diferencias · 🔴 5.00% s/ ejecutado SIIF"
    )


# --------------------------------------------------
def test_caption_sin_registros_y_sin_base() -> None:
    """Sin diferencias → solo el estado; sin base no agrega el %."""
    haberes = next(c for c in CONTROLES if c.clave == "control_haberes")

    assert (
        _caption_resumen(MetricaControl(importe=0.0, registros_con_dif=0), haberes, 100.0)
        == "✅ Sin diferencias"
    )
    assert (
        _caption_resumen(MetricaControl(importe=1.0, registros_con_dif=2), haberes, None)
        == "⚠️ 2 registros con diferencias"
    )


# --------------------------------------------------
def test_base_control_suma_columna_base() -> None:
    """Suma la columna base declarada; sin esa columna → None."""
    recursos = next(c for c in CONTROLES if c.clave == "control_recursos")
    df = _df(recursos_siif=[100.0, 250.0], depositos_banco=[0.0, 0.0])

    assert _base_control(df, recursos) == pytest.approx(350.0)
    assert _base_control(_df(otra_columna=[1.0]), recursos) is None


# ──────────────────────────────────────────────
# Serie mensual (gráfico de evolución)
# ──────────────────────────────────────────────


# --------------------------------------------------
def test_metrica_genera_serie_mensual() -> None:
    """La métrica agrega la diferencia por mes (índice ``mes``)."""
    df = pd.DataFrame(
        {"mes": ["01", "01", "02"], "diferencia": [10.0, 5.0, -3.0]}
    )

    resumen = _metrica_columna(df, "diferencia")

    assert resumen is not None
    assert resumen.mensual is not None
    assert resumen.mensual.to_dict() == {"01": 15.0, "02": -3.0}


# --------------------------------------------------
def test_resta_genera_serie_mensual() -> None:
    """La variante de resta también arma la serie por mes."""
    df = _df(mes=["03", "03"], a=[100.0, 50.0], b=[80.0, 50.0])

    resumen = _metrica_resta(df, "a", "b")

    assert resumen is not None
    assert resumen.mensual is not None
    assert resumen.mensual.to_dict() == {"03": 20.0}


# --------------------------------------------------
def test_metrica_sin_mes_no_genera_serie() -> None:
    """Sin columna ``mes`` (p. ej. ICARO Anual) no hay serie mensual."""
    resumen = _metrica_columna(pd.DataFrame({"diferencia": [1.0]}), "diferencia")

    assert resumen is not None
    assert resumen.mensual is None


# --------------------------------------------------
def test_mensual_helper_devuelve_none_sin_mes() -> None:
    """``_mensual`` corta temprano si el control no es mensual."""
    assert _mensual(pd.DataFrame({"diferencia": [1.0]}), pd.Series([1.0])) is None


# ──────────────────────────────────────────────
# Familias (gráfico de participación en gastos)
# ──────────────────────────────────────────────


# --------------------------------------------------
def test_familias_y_bases_declaradas() -> None:
    """Cada control declara familia y base; los gastos son los 6 esperados."""
    familias_permitidas = {"ingresos", "gastos", "fondos", "verificacion", "total"}
    for control in CONTROLES:
        assert control.familia in familias_permitidas
        columna, etiqueta = control.base
        assert columna
        assert etiqueta

    assert [c.titulo for c in CONTROLES if c.familia == FAMILIA_GASTOS] == [
        "Control Obras",
        "Control Haberes",
        "Control Honorarios",
        "Control Viáticos",
        "Débitos Bancarios",
        "Otros Gastos",
    ]
    por_clave = {c.clave: c.familia for c in CONTROLES}
    assert por_clave["control_recursos"] == "ingresos"
    assert por_clave["control_aporte_empresario"] == "ingresos"
    assert por_clave["control_icaro_anual"] == "verificacion"
    assert por_clave["control_escribanos"] == "fondos"
    assert por_clave["control_banco"] == "total"


# ──────────────────────────────────────────────
# Triggers por control (refresco individual)
# ──────────────────────────────────────────────


# --------------------------------------------------
def test_triggers_declarados_cubren_las_paginas() -> None:
    """Cada tarjeta declara los triggers de SU página (o familia).

    El Dashboard usa esos contadores como ``update_trigger``: al
    actualizar un control desde su página, solo su tarjeta hace
    cache-miss. La unión de todos los triggers debe ser exactamente
    CLAVES_CONTROLES (los 20 subreportes).
    """
    for control in CONTROLES:
        assert control.triggers
        for clave in control.triggers:
            assert clave in CLAVES_CONTROLES

    assert {clave for c in CONTROLES for clave in c.triggers} == set(
        CLAVES_CONTROLES
    )

    por_clave = {c.clave: c.triggers for c in CONTROLES}
    # Familias: la tarjeta observa TODAS sus pestañas (cualquiera puede
    # haber disparado la actualización).
    assert set(por_clave["control_banco"]) == {
        "control_banco_cruzado",
        "control_banco_siif",
        "control_banco_sscc",
    }
    assert set(por_clave["control_otros_gastos"]) == {
        "control_otros_gastos_siif",
        "control_otros_gastos_sgf",
        "control_otros_gastos_cruce_resto",
        "control_otros_gastos_cruce_mensual",
    }
    assert por_clave["control_obras"] == ("control_obras",)