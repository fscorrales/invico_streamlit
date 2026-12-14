"""
Control Banco - Cta. cte. 130832-03: SSCC (egresos) vs ICARO.

Cruce mensual calculado 100% en frontend (no existe endpoint backend
para este control) entre:

1. Movimientos de la cta. cte. 130832-03 del SSCC Banco INVICO: solo
   egresos (débitos y cheques); se excluyen los depósitos y el importe
   se normaliza a magnitud (abs), porque la colección trae los débitos
   con signo negativo.
2. Comprobantes CYO y PA6 de ICARO de la misma cta. cte. —ICARO la
   guarda como "130832003" (nexo ``icaro_cta_cte`` de ``ctas_ctes``),
   no como "130832-03"— sin REG, netos de retenciones: ``importe`` de
   ``icaro_carga`` menos las retenciones de ``icaro_retenciones``
   vinculadas por ``id_carga``, agrupadas por código de retención.
"""

from io import BytesIO
from typing import Any, Optional

import pandas as pd
import streamlit as st

from src.components import dataframe, text_filters_bar
from src.constants.endpoints import Endpoints
from src.services import (
    apply_mes_hasta_filter,
    apply_text_filters,
    get_ejercicios_list,
    get_icaro_carga,
    get_icaro_retenciones,
    get_sscc_banco_invico,
)
from src.utils import (
    APIConnectionError,
    APIResponseError,
)
from src.utils.transform_data import formato_moneda_us, parse_moneda_ar
from src.views import (
    report_template,
    request_siif_and_sscc_credentials_modal,
)

REPORTE = "control_banco_icaro_sscc"
# Cuentas corrientes objeto del control: mismo depósito visto por cada
# sistema. El SSCC la guarda con el formato unificado "130832-03"
# (``map_to`` de ``ctas_ctes``); ICARO con el suyo, "130832003" (nexo
# ``icaro_cta_cte``). Se buscan con "contains" para tolerar
# espacios/mayúsculas.
CTA_CTE_SSCC = "130832-03"
CTA_CTE_ICARO = "130832003"
CTAS_CTE_OBJETIVO: tuple[str, ...] = (CTA_CTE_SSCC, CTA_CTE_ICARO)
# Tipos de comprobante de ICARO incluidos: CYO y PA6 (REG queda fuera).
TIPOS_ICARO: tuple[str, ...] = ("CYO", "PA6")
# Movimientos del SSCC que se excluyen por ser ingresos a la cuenta.
MOVIMIENTOS_INGRESO: tuple[str, ...] = ("DEPOSITO", "CREDITO")
# Columnas del DataFrame que NO se muestran en la grilla (id interno de
# Mongo / marca técnica de la migración ICARO). Se excluyen de
# ``column_order``, lo que hace que Streamlit las oculte sin perderlas.
CAMPOS_OCULTOS: tuple[str, ...] = ("id", "_id", "updated_at")

# Filtros "Mes hasta" de la vista Cruce mensual (semántica idéntica a
# control_cruzado: "05" -> meses 01..05 del ejercicio en trabajo).
FILTROS_CRUCE: list[dict[str, str]] = [
    {
        "label": "Mes hasta",
        "column": "mes",
        "placeholder": "Ej: 06, 6 o 06/2026",
        "help": (
            "Conserva los meses hasta el indicado (inclusive). "
            "Formato: MM o MM/AAAA. Sin año explícito se usa el "
            "ejercicio seleccionado arriba."
        ),
    },
]
# Filtros de texto de la vista Detalle SSCC (frontend puro).
FILTROS_SSCC: list[dict[str, str]] = [
    {
        "label": "Beneficiario",
        "column": "beneficiario",
        "placeholder": "Ej: GONZALEZ",
        "help": "Búsqueda parcial del beneficiario, sin distinguir mayúsculas.",
    },
    {
        "label": "Concepto",
        "column": "concepto",
        "placeholder": "Ej: CHEQUE",
        "help": "Búsqueda parcial del concepto, sin distinguir mayúsculas.",
    },
    {
        "label": "Movimiento",
        "column": "movimiento",
        "placeholder": "Ej: DEBITO",
        "help": "Búsqueda parcial del tipo de movimiento, sin distinguir mayúsculas.",
    },
]
# Filtros de texto de la vista Detalle ICARO (frontend puro).
FILTROS_ICARO: list[dict[str, str]] = [
    {
        "label": "Mes",
        "column": "mes",
        "placeholder": "Ej: 03 o 03/2026",
        "help": (
            "Búsqueda parcial del mes (formato MM/AAAA), sin distinguir "
            "mayúsculas."
        ),
    },
    {
        "label": "CUIT",
        "column": "cuit",
        "placeholder": "Ej: 20223334445",
        "help": "Búsqueda parcial del CUIT, sin distinguir mayúsculas.",
    },
    {
        "label": "Desc. obra",
        "column": "desc_obra",
        "placeholder": "Ej: 54 VIVIENDAS",
        "help": "Búsqueda parcial de la descripción de la obra.",
    },
]
# Subtotales bajo la grilla de cada vista (columna, etiqueta visible).
COLUMNAS_SUBTOTALES_CRUCE: tuple[tuple[str, str], ...] = (
    ("sscc_egresos", "Total SSCC"),
    ("icaro_bruto", "Total ICARO Bruto"),
    ("diferencia", "Diferencia"),
)
COLUMNAS_SUBTOTALES_SSCC: tuple[tuple[str, str], ...] = (
    ("importe", "Total Importe"),
)
COLUMNAS_SUBTOTALES_ICARO: tuple[tuple[str, str], ...] = (
    ("importe", "Total Importe"),
    ("total_retenciones", "Total Retenciones"),
    ("neto", "Total Neto"),
)


# --------------------------------------------------
def _mascara_cta_cte(serie: pd.Series) -> pd.Series:
    """Marca las filas cuya ``cta_cte`` contiene algún formato válido.

    La misma cuenta tiene un formato por sistema (:data:`CTAS_CTE_OBJETIVO`):
    "130832-03" en SSCC (unificado) y "130832003" en ICARO. Se aceptan
    ambos en ambos lados para tolerar filas ya unificadas, sin caer en
    falsos positivos con otras cuentas de la familia 130832-XX.

    Args:
        serie: Columna ``cta_cte`` cruda.

    Returns:
        Serie booleana del mismo largo que ``serie``.
    """
    texto = serie.astype(str)
    mascara = texto.str.contains(CTAS_CTE_OBJETIVO[0], case=False, regex=False)
    for formato in CTAS_CTE_OBJETIVO[1:]:
        mascara |= texto.str.contains(formato, case=False, regex=False)
    return mascara


# --------------------------------------------------
def _filtrar_egresos_sscc(df: pd.DataFrame) -> pd.DataFrame:
    """Conserva los egresos de la cta. cte. objetivo en el SSCC.

    Reglas:

    * ``cta_cte`` debe contener alguno de los formatos de
      :data:`CTAS_CTE_OBJETIVO` (búsqueda literal, case-insensitive).
    * Se excluyen los movimientos de ingreso
      (:data:`MOVIMIENTOS_INGRESO`, p.ej. ``DEPOSITO``): quedan solo
      débitos y cheques.
    * ``importe`` se normaliza a magnitud con ``abs()``: la colección
      trae los débitos con signo negativo y el neto de ICARO es
      positivo.

    Args:
        df: Movimientos crudos de ``/sscc/bancoINVICO``.

    Returns:
        Subconjunto de ``df`` con los egresos de la cuenta (copia). Si
        ``df`` está vacío o no trae ``cta_cte``, se devuelve una copia
        sin filtrar.
    """
    if df.empty or "cta_cte" not in df.columns:
        return df.copy()

    df_filtrado = df.loc[_mascara_cta_cte(df["cta_cte"])].copy()

    if "movimiento" in df_filtrado.columns:
        tipos = df_filtrado["movimiento"].astype(str).str.strip().str.upper()
        df_filtrado = df_filtrado.loc[~tipos.isin(MOVIMIENTOS_INGRESO)].copy()

    if not df_filtrado.empty and "importe" in df_filtrado.columns:
        df_filtrado["importe"] = (
            pd.to_numeric(df_filtrado["importe"], errors="coerce")
            .fillna(0.0)
            .abs()
        )

    return df_filtrado


# --------------------------------------------------
def _filtrar_comprobantes_icaro(df: pd.DataFrame) -> pd.DataFrame:
    """Conserva CYO y PA6 de la cta. cte. objetivo en ICARO.

    Reglas:

    * ``tipo`` (normalizado a mayúsculas) debe estar en
      :data:`TIPOS_ICARO`: CYO y PA6, lo que excluye implícitamente
      REG y cualquier otro tipo.
    * ``cta_cte`` debe contener alguno de los formatos de
      :data:`CTAS_CTE_OBJETIVO` (ICARO la guarda como "130832003").

    Args:
        df: Comprobantes crudos de ``/icaro/carga``.

    Returns:
        Subconjunto de ``df`` con los comprobantes válidos (copia). Si
        ``df`` está vacío o no trae las columnas requeridas, se devuelve
        una copia sin filtrar.
    """
    requeridas = {"cta_cte", "tipo"}
    if df.empty or not requeridas.issubset(df.columns):
        return df.copy()

    tipos = df["tipo"].astype(str).str.strip().str.upper()
    mascara = tipos.isin(TIPOS_ICARO) & _mascara_cta_cte(df["cta_cte"])
    return df.loc[mascara].copy()


# --------------------------------------------------
def _agregar_retenciones(
    df_carga: pd.DataFrame, df_retenciones: pd.DataFrame
) -> pd.DataFrame:
    """Netea ``df_carga`` con sus retenciones y agrega estas por código.

    ``icaro_retenciones`` no tiene ``cta_cte``: el nexo es ``id_carga``.
    Las retenciones se agrupan por ``codigo`` (un pivote → una columna
    ``ret_<CODIGO>`` por código presente) y se vinculan con merge left
    sobre ``id_carga``; después se calculan:

    * ``total_retenciones``: suma de todas las columnas ``ret_*``.
    * ``neto``: ``importe − total_retenciones``.

    Args:
        df_carga: Comprobantes ya filtrados (CYO/PA6 de la cuenta).
        df_retenciones: Retenciones crudas (pueden incluir comprobantes
            de otras cuentas; el merge left las descarta).

    Returns:
        ``df_carga`` con las columnas ``ret_<CODIGO>``,
        ``total_retenciones`` y ``neto``. Comprobantes sin retenciones
        quedan con 0 en ``total_retenciones`` y ``neto == importe``.

    Raises:
        KeyError: Si ``df_carga`` no trae la columna ``importe``.
    """
    df = df_carga.copy()
    if df.empty:
        return df
    if "importe" not in df.columns:
        raise KeyError("_agregar_retenciones: df_carga sin columna 'importe'.")
    df["importe"] = pd.to_numeric(df["importe"], errors="coerce").fillna(0.0)

    ret_cols: list[str] = []
    requeridas = {"id_carga", "codigo", "importe"}
    if (
        df_retenciones is not None
        and not df_retenciones.empty
        and requeridas.issubset(df_retenciones.columns)
    ):
        ret = df_retenciones.loc[:, ["id_carga", "codigo", "importe"]].copy()
        ret["codigo"] = ret["codigo"].astype(str).str.strip().str.upper()
        ret = ret.loc[ret["codigo"].ne("") & ret["codigo"].ne("NAN"), :]
        ret["importe"] = pd.to_numeric(ret["importe"], errors="coerce").fillna(0.0)

        if not ret.empty:
            pivot = ret.pivot_table(
                index="id_carga",
                columns="codigo",
                values="importe",
                aggfunc="sum",
                fill_value=0.0,
            ).add_prefix("ret_")
            df = df.merge(pivot, how="left", left_on="id_carga", right_index=True)
            ret_cols = [col for col in df.columns if col.startswith("ret_")]
            if ret_cols:
                df[ret_cols] = df[ret_cols].fillna(0.0)

    if ret_cols:
        df["total_retenciones"] = df[ret_cols].sum(axis=1)
    else:
        df["total_retenciones"] = 0.0
    df["neto"] = df["importe"] - df["total_retenciones"]
    return df


# --------------------------------------------------
def _cruce_mensual(df_sscc: pd.DataFrame, df_icaro: pd.DataFrame) -> pd.DataFrame:
    """Agrega ambos lados por ``ejercicio``/``mes`` y arma el cruce.

    El join es outer: los meses con datos de un solo lado se completan
    con 0 en el otro. ``diferencia`` se recalcula sobre las sumas (no se
    suma fila a fila) y equivale a ``sscc_egresos − icaro_bruto``.

    Args:
        df_sscc: Egresos SSCC ya filtrados (columna ``importe``).
        df_icaro: Comprobantes ICARO ya neteados por
            :func:`_agregar_retenciones` (``importe``, ``neto``,
            ``total_retenciones`` y columnas ``ret_*``).

    Returns:
        DataFrame ordenado ``ejercicio``, ``mes``, ``sscc_egresos``,
        ``icaro_bruto``, ``diferencia``, ``icaro_retenciones``,
        ``ret_<CODIGO>``… e ``icaro_neto`` (la diferencia queda justo
        después de ``icaro_bruto`` y el resto de las columnas al final).
        Vacío si no hay datos de ninguno de los dos lados.
    """
    claves = ["ejercicio", "mes"]
    marcos: list[pd.DataFrame] = []

    if not df_sscc.empty and {"ejercicio", "mes", "importe"}.issubset(df_sscc.columns):
        sscc = df_sscc.loc[:, claves + ["importe"]].copy()
        sscc["importe"] = pd.to_numeric(sscc["importe"], errors="coerce").fillna(0.0)
        marcos.append(
            sscc.groupby(claves, as_index=False)["importe"]
            .sum()
            .rename(columns={"importe": "sscc_egresos"})
        )

    requeridas_icaro = {"ejercicio", "mes", "importe", "neto", "total_retenciones"}
    if not df_icaro.empty and requeridas_icaro.issubset(df_icaro.columns):
        icaro = df_icaro.copy()
        for columna in ("importe", "neto", "total_retenciones"):
            icaro[columna] = pd.to_numeric(icaro[columna], errors="coerce").fillna(0.0)
        ret_cols = [col for col in icaro.columns if col.startswith("ret_")]
        sumables = ["importe", "neto", "total_retenciones"] + ret_cols
        agrupado = icaro.groupby(claves, as_index=False)[sumables].sum()
        marcos.append(
            agrupado.rename(
                columns={
                    "importe": "icaro_bruto",
                    "neto": "icaro_neto",
                    "total_retenciones": "icaro_retenciones",
                }
            )
        )

    if not marcos:
        return pd.DataFrame()

    cruce = marcos[0]
    for marco in marcos[1:]:
        cruce = cruce.merge(marco, on=claves, how="outer")

    for columna in (
        "sscc_egresos",
        "icaro_bruto",
        "icaro_retenciones",
        "icaro_neto",
    ):
        if columna not in cruce.columns:
            cruce[columna] = 0

    numericas = [col for col in cruce.columns if col not in claves]
    cruce[numericas] = cruce[numericas].fillna(0.0)

    # ``diferencia`` se recalcula sobre las sumas (no se suma fila a
    # fila): egreso SSCC contra bruto ICARO.
    cruce["diferencia"] = cruce["sscc_egresos"] - cruce["icaro_bruto"]

    ret_cols = sorted(col for col in cruce.columns if col.startswith("ret_"))
    orden = (
        claves
        + ["sscc_egresos", "icaro_bruto", "diferencia"]
        + ["icaro_retenciones"]
        + ret_cols
        + ["icaro_neto"]
    )
    return (
        cruce.loc[:, orden]
        .sort_values(claves, kind="stable")
        .reset_index(drop=True)
    )


# --------------------------------------------------
def _render_subtotales(
    df: pd.DataFrame, columnas_subtotales: tuple[tuple[str, str], ...]
) -> None:
    """Franja compacta bajo la grilla con subtotales de la vista.

    Los subtotales quedan FUERA del dataframe —siempre a la vista— para
    que el usuario no tenga que desplazarse hasta la última fila. Es una
    franja HTML flex de dos líneas por ítem (etiqueta arriba, valor en
    negrita abajo), idéntica en estilo a la de los demás controles.
    Sin ``nowrap`` ni ellipsis: el texto nunca se recorta. Hereda los
    colores del tema (no se fijan colores en el markup) y los ``title``
    nativos del HTML muestran el tooltip al hacer hover, sin JS.

    Se suman los valores de las columnas visibles con
    ``parse_moneda_ar`` (acepta tanto el número crudo de la API como la
    cadena ya formateada) y el resultado se vuelve a formatear con
    ``formato_moneda_us``, de modo que el subtotal coincide con lo que
    muestra la grilla.

    Args:
        df: Vista de la grilla ya filtrada (columnas de
            ``columnas_subtotales``; las ausentes se ignoran).
        columnas_subtotales: Tupla ``(columna, etiqueta visible)``.
    """
    items: list[str] = []
    ayuda = "Subtotal de la columna visible en la grilla (vista filtrada)"
    for columna, etiqueta in columnas_subtotales:
        if columna not in df.columns:
            continue
        total: float = df[columna].apply(parse_moneda_ar).sum()
        valor = formato_moneda_us(total)
        # Dos ítems: etiqueta (línea 1) + valor en negrita (línea 2).
        # Sin nowrap/ellipsis para que el subtotal nunca aparezca cortado.
        items.append(
            f'<div title="{ayuda}" '
            f'style="flex:1 1 0; min-width:0; text-align:center;">'
            f'<div style="font-size:11px; opacity:0.75; '
            f'white-space:normal;">{etiqueta}</div>'
            f'<div style="font-size:13px; font-weight:600;">'
            f"{valor}</div></div>"
        )

    if not items:
        return

    st.markdown(
        '<div style="display:flex; gap:0.75rem; font-size:13px; '
        'align-items:flex-start;">' + "".join(items) + "</div>",
        unsafe_allow_html=True,
    )


# --------------------------------------------------
def _render_indicador_coincidencia(df: pd.DataFrame) -> None:
    """Semáforo del cruce: ¿cuántos meses no cierran?

    Compara ``diferencia`` mes a mes con una tolerancia de medio centavo
    (misma escala que los importes formateados con 2 decimales).

    Args:
        df: Vista del cruce mensual ya filtrada (columna
            ``diferencia`` y ``mes``).
    """
    if df.empty or "diferencia" not in df.columns:
        return

    diferencias = df["diferencia"].apply(parse_moneda_ar)
    discrepancias = df.loc[diferencias.abs() > 0.005]
    if discrepancias.empty:
        st.success("✅ Los totales mensuales de SSCC e ICARO coinciden.")
        return

    meses = ", ".join(discrepancias["mes"].astype(str))
    st.warning(
        f"⚠️ Hay diferencias en {len(discrepancias)} mes(es): {meses}. "
        "Revise las vistas de detalle para ubicar los comprobantes."
    )


# --------------------------------------------------
def _exportar_excel(
    cruce: pd.DataFrame, sscc: pd.DataFrame, icaro: pd.DataFrame
) -> bytes:
    """Serializa el cruce completo a un Excel con 3 hojas.

    Args:
        cruce: Vista mensual (:func:`_cruce_mensual`).
        sscc: Egresos SSCC de la cta. cte. objetivo.
        icaro: Comprobantes ICARO netos de retenciones.

    Returns:
        Contenido binario del ``.xlsx`` listo para
        ``st.download_button``.
    """
    buffer = BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        cruce.to_excel(writer, sheet_name="Cruce mensual", index=False)
        sscc.to_excel(writer, sheet_name="SSCC Egresos", index=False)
        icaro.to_excel(writer, sheet_name="ICARO Comprobantes", index=False)
    return buffer.getvalue()


# --------------------------------------------------
def _exportar_a_excel() -> None:
    """Callback de export del header (junto al botón "Actualizar").

    Se ejecuta dentro de ``report_template`` —en la fase del header,
    ANTES del fetch de la corrida— y por eso lee los DataFrames ya
    computados desde ``st.session_state[f"data_{REPORTE}"]`` (seteados
    por :func:`render` en la corrida anterior en que hubo datos).
    Genera el Excel y lo deja en ``temp_file_{REPORTE}`` para que
    ``report_template`` ofrezca el botón "📥 GUARDAR EXCEL".
    """
    datos = st.session_state.get(f"data_{REPORTE}")
    if not datos or all(df.empty for df in datos.values()):
        st.warning("⚠️ No hay datos para exportar todavía.")
        return
    st.session_state[f"temp_file_{REPORTE}"] = _exportar_excel(
        datos["cruce"], datos["sscc"], datos["icaro"]
    )
    st.rerun()


# --------------------------------------------------
def _render_vista_cruce(cruce: pd.DataFrame) -> None:
    """Grilla del cruce mensual con filtro "Mes hasta" y semáforo.

    Args:
        cruce: Salida de :func:`_cruce_mensual` (puede estar vacía).
    """
    if cruce.empty:
        st.info("No hay datos para el cruce mensual.")
        return

    # "mes" no es un contains simple: se resuelve con semántica de
    # "mes hasta" ("05"/"5" -> meses 01..05 del ejercicio en trabajo).
    valores_filtro = text_filters_bar(FILTROS_CRUCE, key_prefix=REPORTE)
    valor_mes: str = valores_filtro.pop("mes", "").strip()

    ejercicios_trabajo: list[int] = st.session_state.get("ejercicios_" + REPORTE, [])
    if isinstance(ejercicios_trabajo, int):
        ejercicios_trabajo = [ejercicios_trabajo]

    df_vista = cruce
    if valor_mes:
        try:
            df_vista = apply_mes_hasta_filter(cruce, valor_mes, ejercicios_trabajo)
        except ValueError as exc:
            st.warning(f"⚠️ Filtro 'Mes hasta' no aplicado: {exc}")

    if df_vista.empty:
        st.info("No se encontraron resultados con los filtros de la barra.")
        return

    first_cols = ["ejercicio", "mes"]
    orden_dinamico = first_cols + [
        col
        for col in df_vista.columns
        if col not in first_cols and col not in CAMPOS_OCULTOS
    ]
    # Todo lo que no sea clave es importe (incluye ret_*).
    columnas_importe = tuple(
        col for col in df_vista.columns if col not in ("ejercicio", "mes")
    )

    dataframe(
        df_vista,
        key=f"{REPORTE}_df_cruce",
        column_order=orden_dinamico,
        columnas_importe=columnas_importe,
    )
    _render_subtotales(df_vista, COLUMNAS_SUBTOTALES_CRUCE)
    _render_indicador_coincidencia(df_vista)


# --------------------------------------------------
def _render_vista_sscc(egresos: pd.DataFrame) -> None:
    """Grilla de los egresos SSCC de la cta. cte. objetivo.

    Args:
        egresos: Salida de :func:`_filtrar_egresos_sscc`.
    """
    if egresos.empty:
        st.info(f"No hay movimientos SSCC en la cta. cte. {CTA_CTE_SSCC}.")
        return

    valores_filtro = text_filters_bar(
        FILTROS_SSCC, key_prefix=REPORTE, columns=len(FILTROS_SSCC)
    )
    df_vista = apply_text_filters(egresos, valores_filtro)
    if df_vista.empty:
        st.info("No se encontraron resultados con los filtros de la barra.")

    first_cols = ["ejercicio", "mes", "fecha", "cta_cte", "movimiento", "importe"]
    orden_dinamico = [col for col in first_cols if col in df_vista.columns] + [
        col
        for col in df_vista.columns
        if col not in first_cols and col not in CAMPOS_OCULTOS
    ]

    dataframe(
        df_vista,
        key=f"{REPORTE}_df_sscc",
        column_order=orden_dinamico,
        columnas_importe=("importe",),
    )
    if not df_vista.empty:
        _render_subtotales(df_vista, COLUMNAS_SUBTOTALES_SSCC)


# --------------------------------------------------
def _render_vista_icaro(comprobantes: pd.DataFrame) -> None:
    """Grilla de los comprobantes ICARO netos de retenciones.

    Args:
        comprobantes: Salida de :func:`_agregar_retenciones` (incluye
            las columnas ``ret_<CODIGO>``, ``total_retenciones`` y
            ``neto``).
    """
    if comprobantes.empty:
        st.info(
            f"No hay comprobantes CYO/PA6 de ICARO en la cta. cte. "
            f"{CTA_CTE_ICARO}."
        )
        return

    valores_filtro = text_filters_bar(
        FILTROS_ICARO, key_prefix=REPORTE, columns=len(FILTROS_ICARO)
    )
    df_vista = apply_text_filters(comprobantes, valores_filtro)
    if df_vista.empty:
        st.info("No se encontraron resultados con los filtros de la barra.")

    ret_cols = [col for col in df_vista.columns if col.startswith("ret_")]
    first_cols = (
        [
            "ejercicio",
            "mes",
            "fecha",
            "id_carga",
            "nro_comprobante",
            "tipo",
            "importe",
        ]
        + ret_cols
        + ["total_retenciones", "neto"]
    )
    orden_dinamico = [col for col in first_cols if col in df_vista.columns] + [
        col
        for col in df_vista.columns
        if col not in first_cols and col not in CAMPOS_OCULTOS
    ]
    columnas_importe = tuple(
        col
        for col in df_vista.columns
        if col in {"importe", "fondo_reparo", "total_retenciones", "neto"}
        or col.startswith("ret_")
    )

    dataframe(
        df_vista,
        key=f"{REPORTE}_df_icaro",
        column_order=orden_dinamico,
        columnas_importe=columnas_importe,
    )
    if not df_vista.empty:
        _render_subtotales(df_vista, COLUMNAS_SUBTOTALES_ICARO)


# --------------------------------------------------
def render(
    automation_func: Optional[Any] = None,
    skip_func: Optional[Any] = None,
) -> None:
    """Pestaña "ICARO vs SSCC" de Control Banco (cta. cte. 130832-03).

    Args:
        automation_func: Callback de la familia para el modal de
            credenciales SIIF + SSCC (descarga y recalcula los
            subreportes; este cruce lee SSCC Banco INVICO e ICARO).
        skip_func: Callback "Omitir" del modal (recalcula con datos ya
            presentes en la API).
    """
    mis_filtros = [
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
        title="Control Banco - Cuenta 130832-03 (ICARO vs SSCC)",
        endpoint=Endpoints.SSCC_BANCO_INVICO.value,
        description=(
            "Cruce mensual entre los egresos del SSCC Banco INVICO de la "
            f"cta. cte. {CTA_CTE_SSCC} (débitos y cheques, sin "
            f"depósitos) y los comprobantes CYO/PA6 de ICARO —cta. "
            f"{CTA_CTE_ICARO}— netos de retenciones agrupadas por "
            "código. La actualización descarga SIIF y SSCC's Banco "
            "INVICO e impacta en las 4 pestañas de este control."
        ),
        filters_config=mis_filtros,
        update_func=lambda: request_siif_and_sscc_credentials_modal(
            automation_func,
            key=REPORTE,
            downloaded_info="SIIF: rcocc31 (ctas. contables del rvicon03), rcg01uejp y gto_rpa03g. SSCC's Banco INVICO",
            skip_callback=(lambda: skip_func(REPORTE)) if skip_func else None,
        ),
        # Export local (Excel con 3 hojas) calculado en frontend: el
        # callback llena temp_file_{REPORTE} y el botón queda al lado de
        # "Actualizar", sin endpoint backend.
        has_export=True,
        export_callback=_exportar_a_excel,
        # El queryFilter global se aplicaría a las 3 colecciones y
        # podría dejar ``icaro_retenciones`` vacía en silencio (errando
        # el neto); los filtros finos viven en las barras de detalle.
        has_advanced_filter=False,
    )

    if st.session_state.get(f"{REPORTE}_automation_success"):
        # Limpiamos el flag para que no entre en bucle infinito
        st.session_state[f"{REPORTE}_automation_success"] = False

        # Incrementamos el trigger de forma síncrona y segura
        actual = st.session_state.get(f"{REPORTE}_uploader_iteration", 0)
        st.session_state[f"{REPORTE}_uploader_iteration"] = actual + 1

        # Forzamos el recálculo total de la página con el nuevo trigger
        st.rerun()

    # Capturamos el filtro del session_state (que el fragmento actualizó)
    filtro_actual = st.session_state.get(f"{REPORTE}_advanced_filter", "")
    trigger = st.session_state.get(f"{REPORTE}_uploader_iteration", 0)

    # 1. Inicializamos con DataFrames vacíos para evitar el
    #    UnboundLocalError si la API falla.
    df_sscc = pd.DataFrame()
    df_carga = pd.DataFrame()
    df_retenciones = pd.DataFrame()

    try:
        df_sscc = get_sscc_banco_invico(filtro_actual, update_trigger=trigger)
        df_carga = get_icaro_carga(filtro_actual, update_trigger=trigger)
        df_retenciones = get_icaro_retenciones(filtro_actual, update_trigger=trigger)
    except APIConnectionError as e:
        st.error(f"⚠️ Error de conexión: {e}")
    except APIResponseError as e:
        st.error(f"⚠️ Error de API: {e}")

    # 2. Armado de las tablas y cruce (todo en frontend).
    egresos = _filtrar_egresos_sscc(df_sscc)
    comprobantes = _agregar_retenciones(
        _filtrar_comprobantes_icaro(df_carga), df_retenciones
    )
    cruce = _cruce_mensual(egresos, comprobantes)

    # Datos para el callback de export del header: este se ejecuta en la
    # fase del header —ANTES del fetch de la corrida— y por eso lee de
    # session_state. Se setea SIEMPRE (incluso vacío) para no dejar
    # data de corridas anteriores.
    st.session_state[f"data_{REPORTE}"] = {
        "cruce": cruce,
        "sscc": egresos,
        "icaro": comprobantes,
    }

    if cruce.empty and egresos.empty and comprobantes.empty:
        st.info("No se encontraron resultados para los ejercicios seleccionados.")
        return

    # Avisos por lado vacío: el otro lado sigue siendo consultable.
    if egresos.empty:
        st.info(f"No hay egresos del SSCC en la cta. cte. {CTA_CTE_SSCC}.")
    if comprobantes.empty:
        st.info(
            f"No hay comprobantes CYO/PA6 de ICARO en la cta. cte. "
            f"{CTA_CTE_ICARO}."
        )

    vista = st.radio(
        "Vista",
        options=["Cruce mensual", "Detalle SSCC", "Detalle ICARO"],
        horizontal=True,
        key=f"{REPORTE}_vista",
        help=(
            "Cruce mensual: un renglón por mes con los totales de SSCC "
            "e ICARO y la diferencia. Detalle SSCC: egresos de la cta. "
            f"{CTA_CTE_SSCC}. Detalle ICARO: comprobantes CYO/PA6 con "
            "las retenciones por código, total y neto. Los filtros de "
            "cada barra aplican sobre la vista seleccionada."
        ),
    )

    # 3. Dispatch de la vista seleccionada.
    if vista == "Cruce mensual":
        _render_vista_cruce(cruce)
    elif vista == "Detalle SSCC":
        _render_vista_sscc(egresos)
    else:
        _render_vista_icaro(comprobantes)


if __name__ == "__main__":
    render()