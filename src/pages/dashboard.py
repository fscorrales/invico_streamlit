"""
Dashboard — Primera página que se ve tras iniciar sesión.

Muestra el importe total de las diferencias encontradas en cada uno de
los 11 controles, con la misma cabecera que el resto de las páginas
(título, filtro de ejercicio y botón Actualizar). El contenido se
organiza en 3 pestañas: métricas (grilla de 3 columnas), evolución
mensual de la diferencia y participación en la ejecución de gastos.

El botón "Actualizar" abre el modal de credenciales con las dos rutas
habituales:

- **Ejecutar**: descarga secuencial de todos los reportes (SIIF, SSCC y
  SGF) y recálculo de los 11 cruces.
- **Omitir**: saltea la descarga y recalcula los cruces con los datos ya
  presentes en la API.

Ambas rutas fijan ``ejercicios_<clave>`` en el ``session_state`` con el
ejercicio elegido en el filtro y delegan en el ``run_automation`` /
``run_skip`` de cada módulo de control: no se duplica lógica de
descarga ni de cómputo. El detalle de cada proceso (✅/❌ por control)
queda en ``dashboard_ultimo_proceso`` y se muestra bajo la cabecera.

Cada tarjeta muestra además el % de materialidad de la diferencia
(|importe| / base de ejecución del control, con semáforo). Los dos
gráficos de contexto se calculan con los DataFrames ya fetcheados en
la pestaña de métricas (``@st.cache_data``): sin llamadas extra a la
API.

Cada tarjeta usa como ``update_trigger`` el contador de SU página de
control (``{clave}_uploader_iteration``), de modo que al actualizar un
control desde su propia página (Ejecutar u Omitir) solo esa métrica se
refresca en el Dashboard; el Actualizar global queda para recalcular
los 11 cruces de una sola vez.
"""

from collections.abc import Callable
from typing import Any, Literal, NamedTuple

import pandas as pd
import streamlit as st

from src.components import control_metric_card
from src.pages.controles import (
    control_debitos_bancarios,
    control_haberes,
    control_obras,
    control_viaticos,
)
from src.pages.controles.control_banco import control_banco
from src.pages.controles.control_escribanos import control_escribanos
from src.pages.controles.control_honorarios import control_honorarios
from src.pages.controles.control_icaro import control_icaro
from src.pages.controles.control_icaro.control_anual import get_control_icaro_anual
from src.pages.controles.control_otros_gastos import control_otros_gastos
from src.pages.controles.control_recursos import (
    control_aporte_empresario,
    control_recursos,
)
from src.services import (
    get_control_aporte_empresario,
    get_control_banco_cruzado,
    get_control_debitos_bancarios,
    get_control_haberes,
    get_control_obras,
    get_control_otros_gastos_cruce_mensual,
    get_control_recursos,
    get_control_sgf_vs_slave,
    get_control_sgf_vs_sscc,
    get_control_viaticos,
    get_ejercicios_list,
)
from src.utils import APIConnectionError, APIResponseError
from src.utils.transform_data import formato_moneda_us, parse_moneda_ar
from src.views import (
    report_template,
    request_siif_sscc_and_sgf_credentials_modal,
)

REPORTE: str = "dashboard"
# Estructura excluida del Control Anual de ICARO en el resumen del
# Dashboard (pedido explícito: no entra en el importe total).
ESTRUCTURA_EXCLUIDA_ICARO: str = "01-00-00-03-354"
# Tolerancia para contar una fila/mes con diferencias: un centavo
# (misma usada en control_sgf_vs_sscc.py y control_viaticos.py).
TOLERANCIA: float = 0.01
# Semáforo de materialidad de la diferencia (% sobre la base del
# control): menor a UMBRAL_MATERIALIDAD_OK → ✅, menor a
# UMBRAL_MATERIALIDAD_ALTO → ⚠️, resto → 🔴.
UMBRAL_MATERIALIDAD_OK: float = 0.5
UMBRAL_MATERIALIDAD_ALTO: float = 2.0
# Familia contable de los controles de GASTO (≈95% de la ejecución:
# Obras ≈70%, Honorarios + Haberes ≈25%, resto ≈5%). Es la familia que
# alimenta el gráfico de participación.
FAMILIA_GASTOS: str = "gastos"
# Cantidad de tarjetas por fila: 3 columnas (11 tarjetas = 3+3+3+2).
NUM_COLUMNAS: int = 3
# Clave del resumen de la última actualización en session_state.
CLAVE_ULTIMO_PROCESO: str = "dashboard_ultimo_proceso"
# Claves ``ejercicios_<clave>`` de los subreportes (pestañas incluidas)
# de los 11 controles del Dashboard: se sincronizan con el ejercicio
# elegido en el filtro para que los run_automation/run_skip encuentren
# rango y para que las páginas de control abran con el mismo filtro.
CLAVES_CONTROLES: tuple[str, ...] = (
    "control_recursos",
    "control_aporte_empresario",
    "control_icaro_anual",
    "control_icaro_comprobantes",
    "control_icaro_pa6",
    "control_obras",
    "control_haberes",
    "control_viaticos",
    "control_debitos_bancarios",
    "control_sgf_vs_slave",
    "control_siif_vs_slave",
    "control_sgf_vs_sscc",
    "control_siif_vs_sgf",
    "control_otros_gastos_siif",
    "control_otros_gastos_sgf",
    "control_otros_gastos_cruce_resto",
    "control_otros_gastos_cruce_mensual",
    "control_banco_cruzado",
    "control_banco_siif",
    "control_banco_sscc",
)


# --------------------------------------------------
class MetricaControl(NamedTuple):
    """Resultado del cálculo de un control del Dashboard.

    Attributes:
        importe: Importe total de las diferencias (puede ser negativo).
        registros_con_dif: Filas/meses con |diferencia| > tolerancia.
        mensual: Diferencia agregada por mes (índice ``mes``), cuando el
            control tiene esa granularidad; ``None`` si no hay columna
            ``mes``. Alimenta el gráfico de evolución mensual.
    """

    importe: float
    registros_con_dif: int
    mensual: pd.Series | None = None


# --------------------------------------------------
class ControlResumen(NamedTuple):
    """Descriptor de una tarjeta del Dashboard.

    Attributes:
        clave: REPORTE del subreporte (ej. ``control_recursos``).
        titulo: Nombre visible en la tarjeta.
        icono: Emoji del título.
        pagina: Path de la página del control (link "Ver control").
        detalle: Explicación del cálculo (tooltip del ``st.metric``).
        familia: Agrupación conceptual: ``ingresos`` (Recursos y Aporte
            Empresario), ``gastos`` (Obras, Honorarios, Haberes,
            Viáticos, Débitos y Otros Gastos), ``fondos`` (Escribanos,
            erogación bancaria sin ser ejecución de gastos),
            ``verificacion`` (ICARO: SIIF ↔ cargas propias) y ``total``
            (Control Banco, que engloba a los demás).
        base: ``(columna, etiqueta)`` de la base de ejecución sobre la
            que se calcula el % de materialidad de la diferencia.
        triggers: Claves ``{clave}_uploader_iteration`` cuyo contador
            gobierna el ``update_trigger`` del fetch de esta tarjeta
            (la de su página, o las de toda su familia).
        fetch: Función de servicios que trae el snapshot del control.
        metrica: Función que calcula la métrica desde el DataFrame.
    """

    clave: str
    titulo: str
    icono: str
    pagina: str
    detalle: str
    familia: Literal["ingresos", "gastos", "fondos", "verificacion", "total"]
    base: tuple[str, str]
    triggers: tuple[str, ...]
    fetch: Callable[..., pd.DataFrame]
    metrica: Callable[[pd.DataFrame], MetricaControl | None]


# --------------------------------------------------
def _valores(serie: pd.Series) -> pd.Series:
    """Convierte una columna monetaria a ``float`` con ``parse_moneda_ar``.

    Acepta tanto el número crudo de la API como una cadena ya formateada.

    Args:
        serie: Columna monetaria del DataFrame.

    Returns:
        Serie numérica (los nulos se tratan como 0.0 por
        ``parse_moneda_ar``).
    """
    return serie.apply(parse_moneda_ar)


# --------------------------------------------------
def _metrica_columna(df: pd.DataFrame, columna: str) -> MetricaControl | None:
    """Suma la columna de diferencias y cuenta filas con |dif| > tolerancia.

    Args:
        df: Snapshot del control.
        columna: Columna de diferencias (ej. ``diferencia``).

    Returns:
        La métrica calculada; ``None`` si falta la columna o el
        DataFrame está vacío.
    """
    if columna not in df.columns or df.empty:
        return None
    valores = _valores(df[columna])
    return MetricaControl(
        importe=float(valores.sum()),
        registros_con_dif=int((valores.abs() > TOLERANCIA).sum()),
        mensual=_mensual(df, valores),
    )


# --------------------------------------------------
def _metrica_resta(
    df: pd.DataFrame, columna_a: str, columna_b: str
) -> MetricaControl | None:
    """Calcula ``columna_a - columna_b`` y suma las diferencias por fila.

    Se resta por fila (no sobre los totales) para poder contar además
    los registros con diferencia material; algebraicamente el total
    coincide con ``total_a - total_b``.

    Args:
        df: Snapshot del control.
        columna_a: Columna minuendo (ej. ``recursos_siif``).
        columna_b: Columna sustraendo (ej. ``depositos_banco``).

    Returns:
        La métrica calculada; ``None`` si falta alguna columna o el
        DataFrame está vacío.
    """
    if not {columna_a, columna_b}.issubset(df.columns) or df.empty:
        return None
    diferencia = _valores(df[columna_a]) - _valores(df[columna_b])
    return MetricaControl(
        importe=float(diferencia.sum()),
        registros_con_dif=int((diferencia.abs() > TOLERANCIA).sum()),
        mensual=_mensual(df, diferencia),
    )


# --------------------------------------------------
def _mensual(df: pd.DataFrame, diferencias: pd.Series) -> pd.Series | None:
    """Agrega las diferencias por ``mes`` para el gráfico de evolución.

    Args:
        df: Snapshot del control (misma indexación que ``diferencias``).
        diferencias: Serie de diferencias por fila.

    Returns:
        Serie con índice ``mes`` y la suma de diferencias de cada mes;
        ``None`` si el control no tiene granularidad mensual.
    """
    if "mes" not in df.columns or df.empty:
        return None
    return diferencias.groupby(df["mes"]).sum()


# --------------------------------------------------
def _metrica_recursos(df: pd.DataFrame) -> MetricaControl | None:
    """Control Recursos: ``recursos_siif - depositos_banco`` sin agrupar."""
    return _metrica_resta(df, "recursos_siif", "depositos_banco")


# --------------------------------------------------
def _metrica_aporte_empresario(df: pd.DataFrame) -> MetricaControl | None:
    """Control Aporte Empresario: Recurso 3% vs Retención 337.

    Misma fórmula que la franja de la página
    (``_render_totales_control_aporte_empresario``):
    ``total_recurso - (total_retencion * -1)``. El signo se aplica por
    fila para poder contar también los registros con diferencia.
    """
    if not {"recurso", "retencion"}.issubset(df.columns) or df.empty:
        return None
    diferencia = _valores(df["recurso"]) - (_valores(df["retencion"]) * -1)
    return MetricaControl(
        importe=float(diferencia.sum()),
        registros_con_dif=int((diferencia.abs() > TOLERANCIA).sum()),
        mensual=_mensual(df, diferencia),
    )


# --------------------------------------------------
def _metrica_icaro_anual(df: pd.DataFrame) -> MetricaControl | None:
    """Control ICARO (Anual): suma de ``diferencia`` sin la estructura ``01-00-00-03-354``."""
    if "diferencia" not in df.columns or df.empty:
        return None
    vista = df
    if "estructura" in df.columns:
        estructuras = df["estructura"].astype(str).str.strip()
        vista = df[estructuras != ESTRUCTURA_EXCLUIDA_ICARO]
    if vista.empty:
        # Todas las filas quedaron fuera de la exclusión: no hay
        # diferencias que reportar para este ejercicio.
        return MetricaControl(importe=0.0, registros_con_dif=0)
    return _metrica_columna(vista, "diferencia")


# --------------------------------------------------
def _metrica_obras(df: pd.DataFrame) -> MetricaControl | None:
    """Control Obras: suma de la columna ``diferencia``."""
    return _metrica_columna(df, "diferencia")


# --------------------------------------------------
def _metrica_haberes(df: pd.DataFrame) -> MetricaControl | None:
    """Control Haberes: suma de la columna ``diferencia``."""
    return _metrica_columna(df, "diferencia")


# --------------------------------------------------
def _metrica_honorarios(df: pd.DataFrame) -> MetricaControl | None:
    """Control Honorarios (SGF vs Slave): suma de ``dif_importe_bruto``."""
    return _metrica_columna(df, "dif_importe_bruto")


# --------------------------------------------------
def _metrica_viaticos(df: pd.DataFrame) -> MetricaControl | None:
    """Control Viáticos: suma de la columna ``dif_gasto_total``."""
    return _metrica_columna(df, "dif_gasto_total")


# --------------------------------------------------
def _metrica_escribanos(df: pd.DataFrame) -> MetricaControl | None:
    """Control Escribanos (SGF vs SSCC): suma de ``dif_importe_neto``."""
    return _metrica_columna(df, "dif_importe_neto")


# --------------------------------------------------
def _metrica_debitos_bancarios(df: pd.DataFrame) -> MetricaControl | None:
    """Control Débitos Bancarios: suma de la columna ``diferencia``."""
    return _metrica_columna(df, "diferencia")


# --------------------------------------------------
def _metrica_otros_gastos(df: pd.DataFrame) -> MetricaControl | None:
    """Otros Gastos — Cruce Fondos Permanentes: ``dif_acum`` del último mes.

    Los acumulados NO se suman (son acumulados): se toma el valor de la
    última fila, igual que la franja "Dif. Acumulada" de la página. El
    caption cuenta los meses con ``|dif_mes| > tolerancia``.
    """
    if "dif_acum" not in df.columns or df.empty:
        return None
    importe = float(parse_moneda_ar(df["dif_acum"].iloc[-1]))
    registros = 0
    mensual = None
    if "dif_mes" in df.columns:
        dif_mes = _valores(df["dif_mes"])
        registros = int((dif_mes.abs() > TOLERANCIA).sum())
        mensual = _mensual(df, dif_mes)
    return MetricaControl(
        importe=importe,
        registros_con_dif=registros,
        mensual=mensual,
    )


# --------------------------------------------------
def _metrica_banco(df: pd.DataFrame) -> MetricaControl | None:
    """Control Banco (Cruzado): ``siif_importe - sscc_importe``."""
    return _metrica_resta(df, "siif_importe", "sscc_importe")


# --------------------------------------------------
# Fuente única de verdad del resumen: un descriptor por tarjeta. El
# orden define el orden de lectura de la grilla (filas de a
# ``NUM_COLUMNAS``).
CONTROLES: tuple[ControlResumen, ...] = (
    ControlResumen(
        clave="control_recursos",
        titulo="Control Recursos",
        icono="💰",
        pagina="src/pages/controles/control_recursos/main_tabs.py",
        detalle=(
            "Importe total de diferencias: recursos SIIF - depósitos "
            "en el banco, sin clasificar por grupo."
        ),
        familia="ingresos",
        base=("recursos_siif", "recursos SIIF"),
        triggers=("control_recursos",),
        fetch=get_control_recursos,
        metrica=_metrica_recursos,
    ),
    ControlResumen(
        clave="control_aporte_empresario",
        titulo="Aporte Empresario",
        icono="🧾",
        pagina="src/pages/controles/control_recursos/main_tabs.py",
        detalle=(
            "Importe total de diferencias: Recurso 3% (rci02) - "
            "Retención 337 (rcocc31)."
        ),
        familia="ingresos",
        base=("recurso", "recurso 3%"),
        triggers=("control_aporte_empresario",),
        fetch=get_control_aporte_empresario,
        metrica=_metrica_aporte_empresario,
    ),
    ControlResumen(
        clave="control_icaro_anual",
        titulo="Control ICARO",
        icono="🏗️",
        pagina="src/pages/controles/control_icaro/control_icaro.py",
        detalle=(
            "Importe total de diferencias del Control Anual, excluyendo "
            f"la estructura {ESTRUCTURA_EXCLUIDA_ICARO}."
        ),
        familia="verificacion",
        base=("ejecucion_siif", "ejecución SIIF"),
        triggers=(
            "control_icaro_anual",
            "control_icaro_comprobantes",
            "control_icaro_pa6",
        ),
        fetch=get_control_icaro_anual,
        metrica=_metrica_icaro_anual,
    ),
    ControlResumen(
        clave="control_obras",
        titulo="Control Obras",
        icono="🔨",
        pagina="src/pages/controles/control_obras.py",
        detalle=(
            "Importe total de diferencias: ejecución ICARO - bruto SGF."
        ),
        familia="gastos",
        base=("ejecutado_icaro", "ejecución ICARO"),
        triggers=("control_obras",),
        fetch=get_control_obras,
        metrica=_metrica_obras,
    ),
    ControlResumen(
        clave="control_haberes",
        titulo="Control Haberes",
        icono="👷‍♂️",
        pagina="src/pages/controles/control_haberes.py",
        detalle="Importe total de diferencias: ejecutado SIIF - pagado SSCC.",
        familia="gastos",
        base=("ejecutado_siif", "ejecutado SIIF"),
        triggers=("control_haberes",),
        fetch=get_control_haberes,
        metrica=_metrica_haberes,
    ),
    ControlResumen(
        clave="control_honorarios",
        titulo="Control Honorarios",
        icono="⛓️",
        pagina="src/pages/controles/control_honorarios/control_honorarios.py",
        detalle=(
            "Importe total de diferencias en importe bruto "
            "(SGF vs Slave): dif_importe_bruto."
        ),
        familia="gastos",
        base=("sgf_importe_bruto", "bruto SGF"),
        triggers=("control_sgf_vs_slave", "control_siif_vs_slave"),
        fetch=get_control_sgf_vs_slave,
        metrica=_metrica_honorarios,
    ),
    ControlResumen(
        clave="control_viaticos",
        titulo="Control Viáticos",
        icono="🚗",
        pagina="src/pages/controles/control_viaticos.py",
        detalle="Importe total de diferencias: dif_gasto_total.",
        familia="gastos",
        base=("siif_gasto_total", "gasto total SIIF"),
        triggers=("control_viaticos",),
        fetch=get_control_viaticos,
        metrica=_metrica_viaticos,
    ),
    ControlResumen(
        clave="control_escribanos",
        titulo="Control Escribanos",
        icono="⚖️",
        pagina="src/pages/controles/control_escribanos/control_escribanos.py",
        detalle=(
            "Importe total de diferencias en importe neto "
            "(SGF vs SSCC): dif_importe_neto."
        ),
        familia="fondos",
        base=("sgf_importe_neto", "neto SGF"),
        triggers=("control_sgf_vs_sscc", "control_siif_vs_sgf"),
        fetch=get_control_sgf_vs_sscc,
        metrica=_metrica_escribanos,
    ),
    ControlResumen(
        clave="control_debitos_bancarios",
        titulo="Débitos Bancarios",
        icono="💳",
        pagina="src/pages/controles/control_debitos_bancarios.py",
        detalle="Importe total de diferencias: ejecutado SIIF - débitos SSCC.",
        familia="gastos",
        base=("ejecutado_siif", "ejecutado SIIF"),
        triggers=("control_debitos_bancarios",),
        fetch=get_control_debitos_bancarios,
        metrica=_metrica_debitos_bancarios,
    ),
    ControlResumen(
        clave="control_otros_gastos",
        titulo="Otros Gastos",
        icono="🧾",
        pagina="src/pages/controles/control_otros_gastos/control_otros_gastos.py",
        detalle=(
            "Importe total de diferencias del Cruce Fondos Permanentes "
            "(dif_acum del último mes)."
        ),
        familia="gastos",
        base=("siif_rendido", "SIIF rendido"),
        triggers=(
            "control_otros_gastos_siif",
            "control_otros_gastos_sgf",
            "control_otros_gastos_cruce_resto",
            "control_otros_gastos_cruce_mensual",
        ),
        fetch=get_control_otros_gastos_cruce_mensual,
        metrica=_metrica_otros_gastos,
    ),
    ControlResumen(
        clave="control_banco",
        titulo="Control Banco",
        icono="🏦",
        pagina="src/pages/controles/control_banco/control_banco.py",
        detalle=(
            "Diferencia entre el total SIIF y el total SSCC del "
            "Control Cruzado."
        ),
        familia="total",
        base=("siif_importe", "total SIIF"),
        triggers=(
            "control_banco_cruzado",
            "control_banco_siif",
            "control_banco_sscc",
        ),
        fetch=get_control_banco_cruzado,
        metrica=_metrica_banco,
    ),
)


# --------------------------------------------------
class ProcesoControl(NamedTuple):
    """Descriptor de un proceso de actualización (Ejecutar / Omitir).

    Attributes:
        titulo: Nombre del control para el toast y el detalle.
        clave: REPORTE que gobierna el rango de ejercicios (la clave que
            se pasa como ``reporte`` al ``run_automation``/``run_skip``
            del módulo).
        skip: ``run_skip`` del módulo: solo recalcula el cruce.
        automatizar: ``run_automation`` (async) del módulo: descarga y
            recalcula.
        credenciales: Subconjunto de credenciales que exige ese módulo.
            ``siif``: solo SIIF. ``siif_invico``: SIIF + Sist. INVICO
            (SSCC o SGF). ``siif_invico_x2``: SIIF + SSCC + SGF (la
            credencial del Sist. INVICO es la misma en ambos).
    """

    titulo: str
    clave: str
    skip: Callable[[str], Any]
    automatizar: Callable[..., Any]
    credenciales: Literal["siif", "siif_invico", "siif_invico_x2"]


# --------------------------------------------------
# Los 11 procesos cubren TODAS las pestañas de los 11 controles: los
# módulos de familia (ICARO, Honorarios, Escribanos, Otros Gastos y
# Banco) congelan todos sus subreportes con un solo run_skip/
# run_automation, igual que en sus propias páginas.
PROCESOS: tuple[ProcesoControl, ...] = (
    ProcesoControl(
        titulo="Control Recursos",
        clave="control_recursos",
        skip=control_recursos.run_skip,
        automatizar=control_recursos.run_automation,
        credenciales="siif_invico",
    ),
    ProcesoControl(
        titulo="Aporte Empresario",
        clave="control_aporte_empresario",
        skip=control_aporte_empresario.run_skip,
        automatizar=control_aporte_empresario.run_automation,
        credenciales="siif",
    ),
    ProcesoControl(
        titulo="Control ICARO",
        clave="control_icaro_anual",
        skip=control_icaro.run_skip,
        automatizar=control_icaro.run_automation,
        credenciales="siif",
    ),
    ProcesoControl(
        titulo="Control Obras",
        clave="control_obras",
        skip=control_obras.run_skip,
        automatizar=control_obras.run_automation,
        credenciales="siif_invico",
    ),
    ProcesoControl(
        titulo="Control Haberes",
        clave="control_haberes",
        skip=control_haberes.run_skip,
        automatizar=control_haberes.run_automation,
        credenciales="siif_invico",
    ),
    ProcesoControl(
        titulo="Control Honorarios",
        clave="control_sgf_vs_slave",
        skip=control_honorarios.run_skip,
        automatizar=control_honorarios.run_automation,
        credenciales="siif_invico_x2",
    ),
    ProcesoControl(
        titulo="Control Viáticos",
        clave="control_viaticos",
        skip=control_viaticos.run_skip,
        automatizar=control_viaticos.run_automation,
        credenciales="siif_invico",
    ),
    ProcesoControl(
        titulo="Control Escribanos",
        clave="control_sgf_vs_sscc",
        skip=control_escribanos.run_skip,
        automatizar=control_escribanos.run_automation,
        credenciales="siif_invico_x2",
    ),
    ProcesoControl(
        titulo="Débitos Bancarios",
        clave="control_debitos_bancarios",
        skip=control_debitos_bancarios.run_skip,
        automatizar=control_debitos_bancarios.run_automation,
        credenciales="siif_invico",
    ),
    ProcesoControl(
        titulo="Otros Gastos",
        clave="control_otros_gastos_cruce_mensual",
        skip=control_otros_gastos.run_skip,
        automatizar=control_otros_gastos.run_automation,
        credenciales="siif_invico",
    ),
    ProcesoControl(
        titulo="Control Banco",
        clave="control_banco_cruzado",
        skip=control_banco.run_skip,
        automatizar=control_banco.run_automation,
        credenciales="siif_invico",
    ),
)


# --------------------------------------------------
def _leer_ejercicios() -> list[int]:
    """Lee y normaliza ``ejercicios_dashboard`` del session_state.

    Returns:
        Lista de ejercicios elegidos en el filtro del Dashboard;
        vacía si el filtro nunca se configuró.
    """
    ejercicios = st.session_state.get("ejercicios_" + REPORTE, [])
    if isinstance(ejercicios, int):
        ejercicios = [ejercicios]
    return list(ejercicios)


# --------------------------------------------------
def _fijar_ejercicios(ejercicios: list[int]) -> None:
    """Propaga el rango elegido en el Dashboard a TODOS los subreportes.

    Los ``run_automation``/``run_skip`` de cada módulo leen
    ``ejercicios_<clave>`` del session_state; además, al abrir cualquier
    página de control, su multiselect queda sincronizado con el
    ejercicio del Dashboard. Escribir esas claves es seguro porque los
    widgets de las demás páginas NO están instanciados durante la
    corrida del Dashboard (solo corre una página por run).

    Args:
        ejercicios: Rango a replicar en cada clave.
    """
    for clave in CLAVES_CONTROLES:
        st.session_state["ejercicios_" + clave] = list(ejercicios)


# --------------------------------------------------
def _normalizar_mensajes(resultado: Any) -> list[str]:
    """Convierte el retorno heterogéneo de los módulos en lista de textos.

    Algunos ``run_skip``/``run_automation`` devuelven ``list[str]``
    (la mayoría), otros ``None`` (p. ej. Control Banco) y otros un
    string; se normaliza todo para poder reportarlo.

    Args:
        resultado: Retorno del módulo de control.

    Returns:
        Lista de mensajes (vacía si no hubo mensajes).
    """
    if resultado is None:
        return []
    if isinstance(resultado, list):
        return [str(mensaje) for mensaje in resultado]
    return [str(resultado)]


# --------------------------------------------------
async def _ejecutar_proceso(
    proceso: ProcesoControl,
    siif_username: str,
    siif_password: str,
    sscc_username: str,
    sscc_password: str,
    sgf_username: str,
    sgf_password: str,
) -> list[str]:
    """Invoca el ``run_automation`` del módulo con las credenciales que exige.

    Args:
        proceso: Descriptor del control a ejecutar.
        siif_username: Usuario del SIIF.
        siif_password: Contraseña del SIIF.
        sscc_username: Usuario del Sist. INVICO (SSCC).
        sscc_password: Contraseña del Sist. INVICO (SSCC).
        sgf_username: Usuario del Sist. INVICO (SGF).
        sgf_password: Contraseña del Sist. INVICO (SGF).

    Returns:
        Mensajes normalizados del proceso.
    """
    if proceso.credenciales == "siif":
        resultado = await proceso.automatizar(
            siif_username, siif_password, proceso.clave
        )
    elif proceso.credenciales == "siif_invico":
        # Un solo sistema del Sist. INVICO (SSCC o SGF): el modal envía
        # la MISMA credencial como sscc_* y sgf_*, por lo que basta el
        # par sscc_* para ambos casos.
        resultado = await proceso.automatizar(
            siif_username,
            siif_password,
            sscc_username,
            sscc_password,
            proceso.clave,
        )
    else:  # siif_invico_x2: SIIF + SSCC + SGF (mismo Sist. INVICO)
        resultado = await proceso.automatizar(
            siif_username,
            siif_password,
            sscc_username,
            sscc_password,
            sgf_username,
            sgf_password,
            proceso.clave,
        )
    return _normalizar_mensajes(resultado)


# --------------------------------------------------
async def run_automation(
    siif_username: str,
    siif_password: str,
    sscc_username: str,
    sscc_password: str,
    sgf_username: str,
    sgf_password: str,
    reporte: str,
) -> list[str]:
    """Ejecuta la descarga de TODOS los reportes y recalcula los 11 cruces.

    Es el ``automation_callback`` del modal
    :func:`request_siif_sscc_and_sgf_credentials_modal`: recibe el
    usuario/contraseña del SIIF y la credencial del Sist. INVICO
    (compartida por SSCC y SGF, por eso llega dos veces).

    Cada control se ejecuta de forma independiente: si uno falla, el
    error se REGISTRA en ``dashboard_ultimo_proceso`` (visible bajo la
    cabecera, sin silenciarlo) y se continúa con el siguiente.

    Args:
        reporte: Clave del modal (``dashboard``); el rango de ejercicios
            que gobierna todos los procesos es el del filtro del
            Dashboard, no el de las páginas individuales.

    Returns:
        Lista con el resultado por control (la usa el modal para el
        mensaje de cierre).
    """
    ejercicios = _leer_ejercicios()
    if not ejercicios:
        st.error("No hay ejercicios seleccionados.")
        return []
    _fijar_ejercicios(ejercicios)

    resultados: list[str] = []
    detalle: list[str] = []
    for proceso in PROCESOS:
        st.toast(f"🤖 {proceso.titulo}: descargando y recalculando...", icon="⏳")
        try:
            mensajes = await _ejecutar_proceso(
                proceso,
                siif_username,
                siif_password,
                sscc_username,
                sscc_password,
                sgf_username,
                sgf_password,
            )
        except Exception as exc:  # noqa: BLE001 — se registra y se notifica
            # No se silencia (AGENTS.md §3): la línea queda en el
            # detalle visible bajo la cabecera y en un toast de error.
            linea = f"❌ {proceso.titulo}: {exc}"
            detalle.append(linea)
            resultados.append(linea)
            st.toast(linea, icon="❌")
            continue
        resumen = (
            f"✅ {proceso.titulo}: {'; '.join(mensajes)}"
            if mensajes
            else f"✅ {proceso.titulo}: proceso finalizado"
        )
        detalle.append(resumen)
        resultados.append(resumen)

    st.session_state[CLAVE_ULTIMO_PROCESO] = {
        "modo": "Ejecutar (descarga de reportes)",
        "ejercicios": ejercicios,
        "lineas": detalle,
    }
    return resultados


# --------------------------------------------------
def run_skip() -> list[str]:
    """Omite la descarga y recalcula los 11 cruces (modal "Omitir").

    Sin credenciales: pide el cruce a la API para cada control con los
    datos ya presentes en la base (mismo alcance que ``run_automation``
    en su parte de cómputo). Los errores por control se registran en
    ``dashboard_ultimo_proceso`` y no abortan el resto.

    Returns:
        Lista con el resultado por control (la usa el modal para el
        mensaje de cierre).
    """
    ejercicios = _leer_ejercicios()
    if not ejercicios:
        st.error("No hay ejercicios seleccionados.")
        return []
    _fijar_ejercicios(ejercicios)

    resultados: list[str] = []
    detalle: list[str] = []
    for proceso in PROCESOS:
        st.toast(f"🧮 {proceso.titulo}: recalculando el cruce...", icon="⏳")
        try:
            mensajes = _normalizar_mensajes(proceso.skip(proceso.clave))
        except Exception as exc:  # noqa: BLE001 — se registra y se notifica
            linea = f"❌ {proceso.titulo}: {exc}"
            detalle.append(linea)
            resultados.append(linea)
            st.toast(linea, icon="❌")
            continue
        resumen = (
            f"✅ {proceso.titulo}: {'; '.join(mensajes)}"
            if mensajes
            else f"✅ {proceso.titulo}: cruce recalculado"
        )
        detalle.append(resumen)
        resultados.append(resumen)

    st.session_state[CLAVE_ULTIMO_PROCESO] = {
        "modo": "Omitir (solo cruces)",
        "ejercicios": ejercicios,
        "lineas": detalle,
    }
    return resultados


# --------------------------------------------------
def _render_ultimo_proceso() -> None:
    """Expander con el detalle de la última actualización (✅/❌ por control).

    Se muestra solo si hubo un proceso (Ejecutar u Omitir) en esta
    sesión. Si algún control falló, el expander abre expandido para que
    el error quede a la vista (AGENTS.md §3: no silenciar errores).
    """
    datos = st.session_state.get(CLAVE_ULTIMO_PROCESO)
    if not datos:
        return

    lineas: list[str] = list(datos.get("lineas", []))
    ejercicios = ", ".join(str(ejercicio) for ejercicio in datos.get("ejercicios", []))
    con_errores = any(linea.startswith("❌") for linea in lineas)

    with st.expander(
        f"Última actualización — {datos.get('modo', '')} "
        f"(ejercicio {ejercicios or 'sin definir'})",
        expanded=con_errores,
    ):
        for linea in lineas:
            if linea.startswith("❌"):
                st.error(linea)
            else:
                st.write(linea)


# --------------------------------------------------
def _trigger_de(claves: tuple[str, ...]) -> int:
    """Versión de datos compartida por las claves de página indicadas.

    Cada página de control incrementa ``{clave}_uploader_iteration``
    cuando termina una actualización (las familias incrementan todas
    sus pestañas). El Dashboard usa ese mismo contador como
    ``update_trigger`` de su fetch: así, al actualizar un control
    desde SU página, solo esa tarjeta hace cache-miss y se refresca,
    sin pasar por el Actualizar global del Dashboard.

    Args:
        claves: Claves REPORTE de la pestaña o de la familia.

    Returns:
        Máximo de los contadores (cambia cuando cualquiera incrementó).
    """
    return max(
        (st.session_state.get(f"{clave}_uploader_iteration", 0) for clave in claves),
        default=0,
    )


# --------------------------------------------------
def _base_control(df: pd.DataFrame, control: ControlResumen) -> float | None:
    """Suma la columna base del control (ejecución/recurso total).

    Args:
        df: Snapshot del control.
        control: Descriptor con la tupla ``base`` (columna, etiqueta).

    Returns:
        Total de la columna; ``None`` si la columna no existe.
    """
    columna, _ = control.base
    if columna not in df.columns or df.empty:
        return None
    return float(_valores(df[columna]).sum())


# --------------------------------------------------
def _materialidad_pct(importe: float, base: float | None) -> float | None:
    """% de materialidad de la diferencia: ``|importe| / |base| * 100``.

    Args:
        importe: Importe total de la diferencia del control.
        base: Total de la columna base; ``None`` o 0 → no calculable.

    Returns:
        Porcentaje en escala 0-100 o ``None``.
    """
    if base is None or base == 0:
        return None
    return abs(importe) / abs(base) * 100


# --------------------------------------------------
def _semaforo(pct: float | None) -> str:
    """Semáforo de materialidad según los umbrales del Dashboard.

    Args:
        pct: Porcentaje de materialidad (``None`` → sin datos).

    Returns:
        ``✅`` menor a UMBRAL_MATERIALIDAD_OK, ``⚠️`` menor a
        UMBRAL_MATERIALIDAD_ALTO, ``🔴`` en el resto (``ℹ️`` sin datos).
    """
    if pct is None:
        return "ℹ️"
    if pct < UMBRAL_MATERIALIDAD_OK:
        return "✅"
    if pct < UMBRAL_MATERIALIDAD_ALTO:
        return "⚠️"
    return "🔴"


# --------------------------------------------------
def _caption_resumen(
    resumen: MetricaControl,
    control: ControlResumen,
    base: float | None,
) -> str:
    """Texto de estado bajo el ``st.metric`` de la tarjeta.

    Combina los registros con diferencias (estado fila a fila) con el
    % de materialidad sobre la base del control (semáforo). Sin base
    calculable se mantiene solo el estado de registros.

    Args:
        resumen: Métrica calculada del control.
        control: Descriptor de la tarjeta (etiqueta de la base).
        base: Total de la columna base o ``None``.

    Returns:
        Texto del caption.
    """
    if not resumen.registros_con_dif:
        return "✅ Sin diferencias"

    partes = [f"⚠️ {resumen.registros_con_dif} registros con diferencias"]
    pct = _materialidad_pct(resumen.importe, base)
    if pct is not None:
        etiqueta_base = control.base[1]
        partes.append(f"{_semaforo(pct)} {pct:.2f}% s/ {etiqueta_base}")
    return " · ".join(partes)


# --------------------------------------------------
def _render_tarjeta(
    control: ControlResumen,
    params: dict[str, Any],
    update_trigger: int,
) -> tuple[MetricaControl, float | None] | None:
    """Fetchea el snapshot del control y renderiza su tarjeta de métrica.

    Los errores de API se muestran DENTRO de la tarjeta (valor "—" con
    el mensaje en el caption) para que un control caído no tumbe el
    render del resto del Dashboard.

    Args:
        control: Descriptor de la tarjeta.
        params: Parámetros de la query (``limit``, ``queryFilter`` y
            ``ejercicio``).
        update_trigger: Versión de datos que invalida el
            ``@st.cache_data`` del fetch.

    Returns:
        ``(métrica, base)`` para que el caller arme los gráficos de
        contexto, o ``None`` cuando no hay métrica (error/sin datos).
    """
    try:
        df = control.fetch(params=params, update_trigger=update_trigger)
    except (APIConnectionError, APIResponseError) as exc:
        control_metric_card(
            titulo=control.titulo,
            icono=control.icono,
            valor="—",
            caption=f"⚠️ Error de API ({control.clave}): {exc}",
            pagina=control.pagina,
            ayuda=control.detalle,
        )
        return None

    if df is None or df.empty:
        control_metric_card(
            titulo=control.titulo,
            icono=control.icono,
            valor="—",
            caption=(
                "Sin datos para el ejercicio seleccionado. Use "
                "'Actualizar' para generar los cruces."
            ),
            pagina=control.pagina,
            ayuda=control.detalle,
        )
        return None

    resumen = control.metrica(df)
    if resumen is None:
        control_metric_card(
            titulo=control.titulo,
            icono=control.icono,
            valor="—",
            caption="El snapshot no tiene las columnas requeridas del cruce.",
            pagina=control.pagina,
            ayuda=control.detalle,
        )
        return None

    base_total = _base_control(df, control)
    control_metric_card(
        titulo=control.titulo,
        icono=control.icono,
        valor=formato_moneda_us(resumen.importe),
        caption=_caption_resumen(resumen, control, base_total),
        pagina=control.pagina,
        ayuda=control.detalle,
    )
    return resumen, base_total


# --------------------------------------------------
def _render_evolucion_mensual(resumenes: dict[str, MetricaControl]) -> None:
    """Gráfico de la diferencia por mes del control elegido.

    Responde si la diferencia es estructural (todos los meses) o
    puntual (un solo mes). Solo entran los controles con granularidad
    mensual: los que no tienen ``mes`` (p. ej. ICARO Anual) quedan
    fuera del selector. Se rinde dentro de la pestaña «📈 Evolución
    mensual de la diferencia»: el título lo aporta la pestaña.

    Args:
        resumenes: Métricas calculadas por ``clave`` de control.
    """
    con_serie = [
        control
        for control in CONTROLES
        if (resumen := resumenes.get(control.clave)) is not None
        and resumen.mensual is not None
    ]
    if not con_serie:
        st.info("Ningún control con datos expone desglose por mes.")
        return
    seleccion = st.selectbox(
        "Control",
        [control.titulo for control in con_serie],
        key="dashboard_evolucion_control",
        help="Diferencia total de cada mes del ejercicio filtrado.",
    )
    control = next(c for c in con_serie if c.titulo == seleccion)
    serie = resumenes[control.clave].mensual
    if serie is None or serie.empty:
        st.info("Sin serie mensual para este control.")
        return
    # sort=False: orden cronológico del índice (01, 02, ...), no
    # orden por valor.
    st.bar_chart(serie.sort_index(), sort=False, height=320)
    st.caption(
        "Total del ejercicio: "
        f"{formato_moneda_us(resumenes[control.clave].importe)}"
    )


# --------------------------------------------------
def _render_participacion_gastos(bases: dict[str, float | None]) -> None:
    """Gráfico del peso de cada control de gasto sobre el gasto total.

    Visualiza la estructura del gasto (Obras ≈70%, Honorarios y
    Haberes ≈25%, resto ≈5%) con los datos reales del ejercicio
    filtrado, no con porcentajes fijos. Solo participan los controles
    de la familia ``gastos`` (sin ICARO, que verifica obras, ni Banco,
    que engloba a todos: duplicarían base). Se rinde dentro de la
    pestaña «💼 Participación en la ejecución de gastos»: el título lo
    aporta la pestaña.

    Args:
        bases: Total de la columna base por ``clave`` de control.
    """
    gastos = [
        control
        for control in CONTROLES
        if control.familia == FAMILIA_GASTOS and bases.get(control.clave)
    ]
    if not gastos:
        st.info("Sin datos de ejecución para calcular la participación.")
        return
    total = sum(bases[control.clave] or 0.0 for control in gastos)
    if total <= 0:
        st.info("Sin datos de ejecución para calcular la participación.")
        return
    serie = pd.Series(
        {
            control.titulo: (bases[control.clave] or 0.0) / total * 100
            for control in gastos
        },
        dtype="float64",
    ).sort_values(ascending=False)
    st.bar_chart(
        serie,
        horizontal=True,
        sort=False,  # mantiene el orden descendente calculado arriba
        height=320,
        x_label="% del gasto total",
    )
    st.caption(
        "Peso de cada control sobre la suma de sus bases de "
        "ejecución (columna base de cada tarjeta)."
    )


# --------------------------------------------------
def render() -> None:
    """Página del Dashboard: cabecera (título + ejercicio + Actualizar) y 3 pestañas."""
    # 1. Refresco tras el Actualizar GLOBAL: ANTES de instanciar widgets
    #    (mismo patrón que _refresh_family_after_update de las familias).
    #    Se recalculó todo, así que se limpia TODA la caché: este
    #    Dashboard y las páginas de control vuelven a leer los snapshots
    #    frescos (sin esperar el TTL de 1 día de sus @st.cache_data).
    #    La actualización de UN control desde SU página no pasa por acá:
    #    su tarjeta se refresca sola vía _trigger_de(control.triggers).
    if st.session_state.get(f"{REPORTE}_automation_success"):
        st.session_state[f"{REPORTE}_automation_success"] = False
        st.cache_data.clear()
        st.rerun()

    # 2. Cabecera idéntica al resto de las páginas: título, filtro de
    #    ejercicio y botón Actualizar (sin filtro avanzado ni export,
    #    que no aplican a un resumen multi-control).
    mis_filtros: list[dict[str, Any]] = [
        {
            "label": "Elija los ejercicios a consultar",
            "options": get_ejercicios_list(),
            "query_param": "ejercicio",
            "key": "ejercicios_" + REPORTE,
            "default": get_ejercicios_list()[-1],
        },
    ]

    report_template(
        key=REPORTE,
        title="Dashboard",
        endpoint="",
        description=(
            "Diferencias de los 11 controles para el ejercicio "
            "seleccionado. **Actualizar**: descarga los reportes "
            "(Ejecutar) o solo recalcula los cruces (Omitir)."
        ),
        filters_config=mis_filtros,
        update_func=lambda: request_siif_sscc_and_sgf_credentials_modal(
            run_automation,
            key=REPORTE,
            downloaded_info=(
                "SIIF: rci02, rcocc31 (1112-2-6, 2113-2-9 y 2122-1-2), "
                "rf602, rf610, rdeu012, rcg01_uejp, gto_rpa03g, "
                "rfondos04 y rfondo07tp. "
                "SSCC's: Consulta/Resumen General de Movimientos y "
                "Banco INVICO. "
                "SGF: Resumen de Rendiciones Proveedores y Obras."
            ),
            skip_callback=run_skip,
        ),
        max_selections=1,
        has_export=False,
        has_advanced_filter=False,
    )

    # 3. Detalle de la última actualización (✅/❌ por control).
    _render_ultimo_proceso()

    # 4. Sin ejercicio no hay nada que consultar (report_template ya
    #    emitió el warning de filtro obligatorio).
    ejercicios = _leer_ejercicios()
    if not ejercicios:
        return

    params: dict[str, Any] = {
        "limit": 0,
        "queryFilter": "",
        "ejercicio": ",".join(str(ejercicio) for ejercicio in ejercicios),
    }

    # 5. CSS adaptivo del tamaño de los importes: ``st.metric`` trunca el
    #    valor (nowrap + ellipsis) cuando el número no entra en la tarjeta,
    #    en lugar de achicar la fuente. Convertimos la métrica en un
    #    contenedor de queries (``container-type: inline-size``) y medimos
    #    su ancho en ``cqw`` (1% del ancho de la tarjeta): la fuente se
    #    ajusta sola al ancho disponible (techo de 2rem en pantallas
    #    anchas) y el importe nunca se corta, ni en ventanas angostas.
    #    El CSS vive solo durante el run de esta página (cada página
    #    inyecta su propio HTML), por lo que no afecta al resto de la app.
    st.markdown(
        """
        <style>
            [data-testid="stMetric"] {
                container-type: inline-size;
            }
            [data-testid="stMetricValue"] {
                font-size: min(2rem, 10cqw) !important;
            }
        </style>
        """,
        unsafe_allow_html=True,
    )

    # 6. Contenido en 3 pestañas: métricas (grilla de 3 columnas = 11),
    #    evolución mensual y participación en el gasto. ``st.tabs``
    #    renderiza las 3 en cada run, por lo que la grilla se ejecuta
    #    primero y alimenta a los gráficos sin llamadas extra a la API.
    #    Cada tarjeta fetchea con el trigger de SU página (ver
    #    _trigger_de): al actualizar un control en su página, solo su
    #    métrica se refresca acá.
    tab_metricas, tab_evolucion, tab_participacion = st.tabs(
        [
            "📊 Métricas por control",
            "📈 Evolución mensual de la diferencia",
            "💼 Participación en la ejecución de gastos",
        ]
    )

    resumenes: dict[str, MetricaControl] = {}
    bases: dict[str, float | None] = {}
    with tab_metricas:
        columnas = st.columns(NUM_COLUMNAS)
        for indice, control in enumerate(CONTROLES):
            with columnas[indice % NUM_COLUMNAS]:
                # Trigger por tarjeta: el de SU página de control (el
                # máximo de su familia). Al actualizar un control desde
                # su página, solo esta tarjeta hace cache-miss.
                resultado = _render_tarjeta(
                    control, params, _trigger_de(control.triggers)
                )
                if resultado is not None:
                    resumenes[control.clave], bases[control.clave] = resultado

    with tab_evolucion:
        _render_evolucion_mensual(resumenes)

    with tab_participacion:
        _render_participacion_gastos(bases)


if __name__ == "__main__":
    render()