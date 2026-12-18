"""
Author : Fernando Corrales <fscpython@gmail.com>
Purpose: Control Banco SIIF vs SSCC (Banco Real)
Date   : 16-jun-2026
Data required:
    - SIIF rcg01_uejp
    - SIIF rpa03g
    - SIIF rvicon03
    - SIIF rcocc31
    - SSCC Resumen General de Movimientos
    - SSCC ctas_ctes (manual data)
Google Sheet:
    - https://docs.google.com/spreadsheets/d/1CRQjzIVzHKqsZE8_E1t8aRQDfWfZALhbe64WcxHiSM4
"""

import os
import subprocess
import sys
from enum import Enum
from typing import Any, List

import numpy as np
import pandas as pd
from playwright.async_api import async_playwright

from src.automation.analysis.siif_unified import get_siif_comprobantes_honorarios
from src.automation.siif import (
    GtoRpa03g,
    Rcg01Uejp,
    Rcocc31,
    Rvicon03,
    login,
    logout,
)
from src.constants.endpoints import Endpoints
from src.services import fetch_dataframe, fetch_dataframe_paged, post_request
from src.utils import APIResponseError, sanitize_dataframe_for_json


# -------------------------------------------------
class Categoria(str, Enum):
    sin_categoria = "NO Categorizado"
    fonavi = "1.1 Ingreso FO.NA.VI."
    recuperos = "1.2 Cobranza de Cuotas de Viviendas"
    fondos_provinciales = "1.3 Ingreso Fondos Provinciales"
    aporte_empresario = "1.4 Aporte Empresario"
    otros_ingresos = "1.9 Otros Ingresos"
    haberes = "2.1.1 Pago al Personal"
    haberes_erroneos = "2.1.2 Haberes Erróneos"
    contratistas = "2.2.1 Pago a Contratistas"
    proveedores = "2.2.2 Pago a Proveedores"
    retenciones = "2.2.3 Pago de Retenciones Contratistas y Proveedores"
    factureros_funcionamiento = "2.3.1 Pago Honorarios y Comisiones (Funcionamiento)"
    factureros_mutual_funcionamiento = (
        "2.3.2 Pago Mutual de Honorarios y Comisiones (Funcionamiento)"
    )
    factureros_embargo_funcionamiento = (
        "2.3.3 Pago Embargo sobre Honorarios (Funcionamiento)"
    )
    factureros_epam = "2.4.1 Pago Honorarios y Comisiones (EPAM)"
    factureros_seguro_funcionamiento = (
        "2.4.2 Pago Seguro de Honorarios (Funcionamiento y EPAM)"
    )
    escribanos = "2.5 Pagos Escribanos (FEI / PFE)"
    viaticos = "2.6.1 Pago Anticipo de Viáticos (PA3 / PAV)"
    viaticos_reembolso = "2.6.2 Reembolso de Viático en exceso (373)"
    viaticos_reversion = "2.6.3 Reversion de Viático (Rev)"
    debitos_bancarios = "2.7 Débitos Bancarios"
    cajas_chicas = "2.8 Cajas Chicas"
    traspasos_internos = "2.9 Traspasos Internos (Netos)"


# Valor de relleno para cta_cte sin mapear (auxiliar "null" u otro sin
# correspondencia en ctas_ctes). Debe ser idéntico en
# generate_banco_siif (POST al snapshot) y compute_control_cruzado
# (groupby): el snapshot exige str no nulos y groupby(dropna=True)
# descarta las claves NaN EN SILENCIO (el asiento 16411 desaparecía).
CTA_SIN_MAPEAR = "SIN CTA/CTE"


# --------------------------------------------------
def _normalizar_nro_comprobante(valor: Any) -> str:
    """Normaliza un número de comprobante para poder compararlo.

    El SIIF trae ``nro_original`` sin leading zeros (``"58"``) y los
    controles (rcg01_uejp / débitos bancarios) traen ``nro_comprobante``
    con formato ``"00058/26"`` (leading zeros + sufijo ``/aa``). Se
    corta el sufijo, se tolera el formato numérico (``58.0``) y se
    quitan los ceros a la izquierda para poder cruzarlos.

    Args:
        valor: ``nro_original`` del SIIF, ``nro_comprobante`` del
            control o ``nro_fondo`` de rfondos04 (str o numérico).

    Returns:
        Número normalizado sin leading zeros (``"58"``). Los vacíos
        quedan como ``"0"`` para no generar claves huérfanas.
    """
    base = str(valor).split("/")[0].strip()
    if base.endswith(".0"):  # por si viene numérico (58.0)
        base = base[:-2]
    return base.lstrip("0") or "0"


# --------------------------------------------------
def _desagregar_debitos_bancarios(
    df: pd.DataFrame, debitos_df: pd.DataFrame
) -> pd.DataFrame:
    """Pasa a ``2.7 Débitos Bancarios`` los pagos SIIF que coincidan.

    En el libro del banco del SIIF los débitos bancarios (partida 355)
    impactan en la cuenta ``2111-1-1`` y hoy quedan clasificados dentro
    de ``2.2.2 Pago a Proveedores``. Este helper los desagrega cruzando
    contra los registros del control Débitos Bancarios (SIIF partida 355
    vs imputación 031 del banco) por **doble clave**:

    - ``nro_original`` ↔ ``nro_comprobante`` normalizados
      (:func:`_normalizar_nro_comprobante`);
    - ``importe`` (``saldo`` absoluto del pago, redondeado a 2 decimales
      de ambos lados para tolerar el signo y el ruido de punto flotante).

    Args:
        df: Libro SIIF del banco (columnas ``cta_contable``,
            ``nro_original``, ``saldo`` y ``clase``).
        debitos_df: Registros del control Débitos Bancarios
            (``GET /control/controlDebitosBancarios/generate``) con
            ``nro_comprobante`` e ``importe``. Vacío ⇒ sin cambios.

    Returns:
        El mismo ``df`` con la columna ``clase`` ajustada.

    Raises:
        APIResponseError: Si ``debitos_df`` no está vacío pero no trae
            las columnas ``nro_comprobante``/``importe`` (cambio de
            esquema del backend: se falla en silencio no, §3 AGENTS.md).
    """
    if debitos_df.empty:
        return df
    if not {"nro_comprobante", "importe"}.issubset(debitos_df.columns):
        raise APIResponseError(
            "El control Débitos Bancarios no expone nro_comprobante/importe. "
            f"Columnas recibidas: {sorted(str(c) for c in debitos_df.columns)}"
        )

    claves_debitos = {
        f"{_normalizar_nro_comprobante(nro)}|{round(abs(float(imp)), 2):.2f}"
        for nro, imp in zip(
            debitos_df["nro_comprobante"],
            debitos_df["importe"],
            strict=False,
        )
    }
    clave_siif = (
        df["nro_original"].map(_normalizar_nro_comprobante)
        + "|"
        + df["saldo"].abs().round(2).map("{:.2f}".format)
    )
    df["clase"] = np.where(
        (df["cta_contable"] == "2111-1-1") & clave_siif.isin(claves_debitos),
        Categoria.debitos_bancarios.value,
        df["clase"],
    )
    return df


# --------------------------------------------------
def _fetch_debitos_bancarios_siif(ejercicio: int) -> pd.DataFrame:
    """Trae los registros SIIF de débitos bancarios (partida 355).

    Son los mismos que computa ``generate_siif_debitos`` en el backend
    para el control Débitos Bancarios: ``gto_rpa03g`` del ejercicio
    filtrado por partida 355 (expone ``nro_comprobante``, ``importe`` y
    ``partida``). Se usa el crudo ``/siif/gtoRpa03g`` y NO
    ``/control/controlDebitosBancarios/generate`` porque éste devuelve el
    cruce AGREGADO por mes/cta_cte (``debitos_sscc``/``ejecutado_siif``/
    ``diferencia``), sin las columnas necesarias para el cruce por
    comprobante. Tampoco hace falta el join con ``rcg01_uejp``: aporta
    ``cta_cte`` unificada e ``importe_total`` (que este cruce no usa —
    de hecho ``generate_siif_debitos`` lo descarta).

    Args:
        ejercicio: Ejercicio a consultar.

    Returns:
        Registros de gto_rpa03g con ``partida == "355"`` (vacío si no
        hay).

    Raises:
        APIResponseError: Si gto_rpa03g no expone la columna
            ``partida`` (esquema cambiado; no se filtra en silencio).
    """
    df = fetch_dataframe(
        Endpoints.SIIF_GTO_RPA03G.value,
        params={"limit": 0, "ejercicio": int(ejercicio)},
    )
    if df.empty:
        return df
    if "partida" not in df.columns:
        raise APIResponseError(
            "gto_rpa03g no expone la columna partida: no se pueden "
            "identificar los débitos bancarios (partida 355). "
            f"Columnas: {sorted(str(c) for c in df.columns)}"
        )
    return (
        df.loc[df["partida"].astype(str).str.strip() == "355"]
        .reset_index(drop=True)
    )


# --------------------------------------------------
def _es_fondo_permanente(glosa: Any) -> bool:
    """True si la glosa identifica un fondo permanente.

    Misma regla exacta que usa el backend de ``control_otros_gastos``
    (``generate_siif_gastos``): las aperturas FAP se agregan **sin el
    fondo permanente**, porque el fondo permanente no es una caja chica.

    Args:
        glosa: Glosa del registro rfondos04 (o None).

    Returns:
        True si contiene "FONDO PERM" (sin distinguir mayúsculas).
    """
    return "FONDO PERM" in str(glosa or "").upper()


# --------------------------------------------------
def _fetch_aperturas_caja_chica_siif(ejercicio: int) -> pd.DataFrame:
    """Trae las aperturas de caja chica de rfondos04 (tipo FAP).

    Es el mismo reporte que usa ``control_otros_gastos`` para identificar
    cajas chicas (``TIPOS_RFONDOS04`` arranca con FAP). Se pide al
    backend ya filtrado por ``tipoComprobante=FAP`` y además se re-filtra
    en cliente: si el backend no aplicara el filtro, entrarían PA3/REV
    (viáticos) y sus nros de fondo colisionarían con los de 4112.

    Se excluyen además los registros de **fondo permanente** (glosa con
    "FONDO PERM"), igual que el back de ``control_otros_gastos``
    (``_es_fondo_permanente``): no son cajas chicas.

    Args:
        ejercicio: Ejercicio a consultar.

    Returns:
        Registros rfondos04 con ``tipo_comprobante == "FAP"`` y sin
        fondo permanente (vacío si no hay).

    Raises:
        APIResponseError: Si rfondos04 no expone ``tipo_comprobante`` ni
            ``glosa`` (sin glosa no se podría excluir el fondo
            permanente; no se falla en silencio).
    """
    df = fetch_dataframe(
        Endpoints.SIIF_RFONDOS04.value,
        params={
            "limit": 0,
            "ejercicio": int(ejercicio),
            "tipoComprobante": "FAP",
        },
    )
    if df.empty:
        return df
    faltantes = {"tipo_comprobante", "glosa"} - set(df.columns)
    if faltantes:
        raise APIResponseError(
            f"rfondos04 no expone {sorted(faltantes)}: no se pueden "
            "identificar las aperturas de caja chica (FAP) ni excluir el "
            "fondo permanente. "
            f"Columnas: {sorted(str(c) for c in df.columns)}"
        )
    mask_fap = (
        df["tipo_comprobante"].astype(str).str.strip().str.upper() == "FAP"
    )
    mask_fondo_perm = df["glosa"].map(_es_fondo_permanente)
    return df.loc[mask_fap & ~mask_fondo_perm].reset_index(drop=True)


# --------------------------------------------------
def _marcar_cajas_chicas_siif(
    df: pd.DataFrame, fap_df: pd.DataFrame
) -> pd.DataFrame:
    """Pasa a ``2.8 Cajas Chicas`` las filas FAP en 4112-1-1 y 4111-1-1.

    Regla del control: dentro de las cuentas de fondos del libro —

    - ``4112-1-1``: aperturas (pata DÉBITO: imp negativo, igual que el
      037 del SSCC);
    - ``4111-1-1``: cierros/reintegros (tipo RFP, imp positivo — ej.
      asientos "CIERRE CAJA CHICA" del 16/12/2026);

    solo los ``nro_original`` iguales al ``nro_fondo`` de las aperturas
    de caja chica (rfondos04, tipo FAP, sin fondo permanente) van a 2.8.
    El resto de los registros —incluida la pata ``4112-1-2`` y los demás
    asientos de fondos permanentes— conserva su clase (4111/4112 se
    mapean a ``2.2.2 Pago a Proveedores`` en el conditions map). La
    comparación de nros usa :func:`_normalizar_nro_comprobante` (tolera
    ``"00073"``, ``73.0`` y ``"73"``).

    Args:
        df: Libro SIIF del banco (columnas ``cta_contable``,
            ``nro_original`` y ``clase``).
        fap_df: Registros rfondos04 tipo FAP sin fondo permanente
            (columna ``nro_fondo``). Vacío ⇒ sin cambios.

    Returns:
        El mismo ``df`` con la columna ``clase`` ajustada.

    Raises:
        APIResponseError: Si ``fap_df`` no vacío carece de ``nro_fondo``.
    """
    if fap_df.empty:
        return df
    if "nro_fondo" not in fap_df.columns:
        raise APIResponseError(
            "rfondos04 no expone la columna nro_fondo: no se pueden "
            "identificar las cajas chicas. "
            f"Columnas: {sorted(str(c) for c in fap_df.columns)}"
        )
    nros_fondo = {
        _normalizar_nro_comprobante(nro)
        for nro in fap_df["nro_fondo"]
        if pd.notna(nro)
    }
    if not nros_fondo:
        return df
    clave_siif = df["nro_original"].map(_normalizar_nro_comprobante)
    df["clase"] = np.where(
        df["cta_contable"].isin(["4112-1-1", "4111-1-1"])
        & clave_siif.isin(nros_fondo),
        Categoria.cajas_chicas.value,
        df["clase"],
    )
    return df


# --------------------------------------------------
def _rellenar_nulos_snapshot(df: pd.DataFrame) -> pd.DataFrame:
    """Completa los campos ``str`` nulos antes del POST al snapshot.

    El modelo del back ``ControlBancoSIIFDocument`` marca **todos** los
    campos como ``required`` y los strings como **no-nullables**: un
    ``cta_cte``/``desc_cta_contable`` en ``null`` hace que la validación
    de Pydantic rechace el documento y el backend lo descarte en silencio
    (mismo comportamiento que ya se había observado en
    ``control_otros_gastos``). Pasa cuando el asiento trae el auxiliar
    bancario ``"null"`` (p.ej. asiento 16411, entrada PA6 de 3,8B).

    - ``cta_cte`` → :data:`CTA_SIN_MAPEAR` (valor visible y distinguible en
      el cruce).
    - El resto de las columnas ``object`` (``desc_cta_contable``,
      ``auxiliar_*``, etc.) → ``""``.
    - Los numéricos y ``clase`` no se tocan (``clase`` nunca es nulo).

    Args:
        df: DataFrame final de ``generate_banco_siif`` (post-clasificación).

    Returns:
        El mismo ``df`` sin nulos en columnas ``object``.
    """
    df["cta_cte"] = df["cta_cte"].fillna(CTA_SIN_MAPEAR)
    for col in df.select_dtypes(include="object").columns:
        df[col] = df[col].fillna("")
    return df


# --------------------------------------------------
async def sync_control_banco_from_siif(
    siif_username: str, siif_password: str, ejercicios: List[int]
) -> List[str]:

    async with async_playwright() as p:
        connect_siif = await login(
            username=siif_username,
            password=siif_password,
            playwright=p,
            headless=False,
        )

        results = []
        # 🔹 Rvicon03
        rvicon03 = Rvicon03(siif=connect_siif)
        await rvicon03.go_to_reports()
        for ej in ejercicios:
            df_clean = await rvicon03.download_and_process_report(ejercicio=ej)
            if df_clean is not None and not df_clean.empty:
                # Send to backend
                json_data = df_clean.to_dict(orient="records")
                response = post_request(
                    Endpoints.SIIF_RVICON03.value, json_body=json_data
                )
                results.append(f"RVICON03 Ejercicio {ej}: {response}")

        # 🔹 Rcocc31
        rcocc31 = Rcocc31(siif=connect_siif)
        for ej in ejercicios:
            cuentas_contables = fetch_dataframe(
                Endpoints.SIIF_RVICON03.value, params={"limit": 0, "ejercicio": ej}
            )
            cuentas_contables = cuentas_contables["cta_contable"].unique()
            print(
                f"Para el ejercicio {ej} se bajaran las siguientes cuentas contables: {cuentas_contables}"
            )
            for cta_contable in cuentas_contables:
                df_clean = await rcocc31.download_and_process_report(
                    ejercicio=ej, cta_contable=cta_contable
                )
                if df_clean is not None and not df_clean.empty:
                    # Send to backend
                    json_data = df_clean.to_dict(orient="records")
                    response = post_request(
                        Endpoints.SIIF_RCOCC31.value, json_body=json_data
                    )
                    results.append(f"RCOCC31 Ejercicio {ej}: {response}")

        # 🔹 Rcg01Uejp
        rcg01uejp = Rcg01Uejp(siif=connect_siif)
        for ej in ejercicios:
            df_clean = await rcg01uejp.download_and_process_report(ejercicio=ej)
            if df_clean is not None and not df_clean.empty:
                # Send to backend
                json_data = df_clean.to_dict(orient="records")
                response = post_request(
                    Endpoints.SIIF_RCG01_UEJP.value, json_body=json_data
                )
                results.append(f"Rcg01Uejp Ejercicio {ej}: {response}")

        # 🔹 GtoRpa03g
        gto_rpa03g = GtoRpa03g(siif=connect_siif)
        # GRUPOS = get_grupos_partidas_siif_list(
        #     update_trigger=st.session_state.grupos_partidas_siif_uploader_iteration
        # )
        GRUPOS = ["1", "2", "3", "4"]
        for ej in ejercicios:
            for grupo in GRUPOS:
                df_clean = await gto_rpa03g.download_and_process_report(
                    ejercicio=ej, grupo_partida=grupo
                )
                if df_clean is not None and not df_clean.empty:
                    # Send to backend
                    json_data = df_clean.to_dict(orient="records")
                    response = post_request(
                        Endpoints.SIIF_GTO_RPA03G.value, json_body=json_data
                    )
                    results.append(f"GtoRpa03g Ejercicio {ej}: {response}")

        await logout(connect=connect_siif)

        print("✅ SIIF Finalizado")
        return results


# --------------------------------------------------
def sync_control_banco_from_sscc(
    sscc_username: str, sscc_password: str, token: str, ejercicios: List[int]
) -> None:

    modulo_runner = "src.automation.sscc.banco_invico_runner"
    ejercicios_str = ",".join(map(str, ejercicios))

    is_frozen = getattr(sys, "frozen", False)

    if is_frozen:
        # En PRODUCCIÓN (.exe): Pasamos el flag genérico Y LUEGO el string del módulo
        args = [
            sys.executable,
            "--automation",
            modulo_runner,  # 🚀 Se convierte en sys.argv[1] antes de que el arranque lo limpie
            sscc_username,
            sscc_password,
            token,
            ejercicios_str,
        ]
    else:
        # En DESARROLLO (.py): Tu comando tradicional por consola con -m
        args = [
            sys.executable,
            "-m",
            modulo_runner,
            sscc_username,
            sscc_password,
            token,
            ejercicios_str,
        ]

    # Aseguramos que el PYTHONPATH sea la raíz actual
    env = os.environ.copy()
    env["PYTHONPATH"] = os.getcwd()

    process_sscc = subprocess.Popen(
        args,
        creationflags=subprocess.CREATE_NEW_CONSOLE,
        env=env,
    )

    # Esperamos que el SSCC termine antes de devolver el control a Streamlit
    process_sscc.wait()
    print("✅ SSCC Finalizado.")


# --------------------------------------------------
def generate_banco_siif(
    ejercicio: int,
) -> pd.DataFrame:
    params = {"limit": 0, "ejercicio": ejercicio}
    # rcocc31 supera los 47.000 registros por ejercicio: con limit=0 la
    # respuesta única excede DEFAULT_TIMEOUT (90s) y httpx lanza ReadTimeout
    # antes del POST, dejando el snapshot desactualizado. Se pagina.
    df = fetch_dataframe_paged(Endpoints.SIIF_RCOCC31.value, params=params)
    # if df.empty:
    #     raise HTTPException(status_code=404, detail="No se encontraron registros")

    # Solo incluimos los registros que tienen movimientos en la cuenta 1112-2-6
    df = df.loc[
        df["nro_entrada"].isin(
            df.loc[df["cta_contable"] == "1112-2-6"]["nro_entrada"].unique()
        )
    ]

    # Quitamos el cierre y la apertura
    df = df.loc[~df["tipo_comprobante"].isin(["APE", "CIE"])]

    # Nota (Fase I): se eliminó el neteo de "PA6 pagados y ya
    # regularizados" (y con él, columns_to_flip_sign y el único GET a
    # rcg01_uejp de esta función): el ajuste se hace directamente en la
    # contabilidad de INVICO y los PAP quedan con la clase de su cuenta.

    # Agregamos la columna cta_cte desde auxiliar_1 de la cuenta 1112-2-6
    ctas_ctes_df = df.loc[
        df["cta_contable"] == "1112-2-6", ["nro_entrada", "auxiliar_1"]
    ].copy()
    ctas_ctes_df = ctas_ctes_df.drop_duplicates()
    ctas_ctes_df = ctas_ctes_df.rename(columns={"auxiliar_1": "cta_cte"})
    df = df.merge(ctas_ctes_df, on="nro_entrada", how="left")
    df = df.loc[df["cta_contable"] != "1112-2-6"]

    # Mapeamos las cuentas corrientes
    ctas_ctes = fetch_dataframe(Endpoints.CTAS_CTES.value, params={"limit": 0})
    map_to = ctas_ctes.loc[:, ["map_to", "siif_contabilidad_cta_cte"]]
    df = pd.merge(
        df,
        map_to,
        how="left",
        left_on="cta_cte",
        right_on="siif_contabilidad_cta_cte",
    )
    df["cta_cte"] = df["map_to"]
    df.drop(["map_to", "siif_contabilidad_cta_cte"], axis="columns", inplace=True)

    # Agregamos descripción a las cuentas contables
    params = {"limit": 0, "ejercicio": ejercicio}
    ctas_contables_df = fetch_dataframe(Endpoints.SIIF_RVICON03.value, params=params)
    ctas_contables_df = ctas_contables_df.loc[:, ["cta_contable", "desc_cta_contable"]]
    df = pd.merge(df, ctas_contables_df, how="left", on="cta_contable")

    # Agregamos columna para clasificar registros
    df["clase"] = Categoria.sin_categoria.value
    conditions = {
        "5172-4-4": Categoria.fonavi.value,
        "5172-2-1": Categoria.fondos_provinciales.value,
        "1122-1-1": Categoria.recuperos.value,
        "2111-1-1": Categoria.proveedores.value,
        "2111-1-3": Categoria.proveedores.value,
        "2131-1-3": Categoria.proveedores.value,
        "2111-1-4": Categoria.proveedores.value,
        "2131-2-2": Categoria.proveedores.value,
        "2111-1-2": Categoria.contratistas.value,
        "1141-1-1": Categoria.contratistas.value,  # PA6 → contratistas
        "2113-2-9": Categoria.escribanos.value,
        "2122-1-2": Categoria.retenciones.value,
        "2113-1-13": Categoria.viaticos.value,
        "4112-1-3": Categoria.viaticos_reembolso.value,
        "1141-1-4": Categoria.viaticos_reversion.value,
        # Aporte Empresario (antes neteado a 0 con el aux 337; ahora visible)
        "5123-1-1": Categoria.aporte_empresario.value,
        # Haberes erróneos: si el libro trae 6121-1-1 (además del
        # código 310 en 2122-1-2, ver la regla tras haberes)
        "6121-1-1": Categoria.haberes_erroneos.value,
        # Fondos permanentes y otros pagos a proveedores: las aperturas de
        # caja chica (rfondos04 FAP sobre 4112-1-1) y los cierros (RFP
        # sobre 4111-1-1) se reclasifican a 2.8; el resto queda acá.
        "4111-1-1": Categoria.proveedores.value,
        "4112-1-1": Categoria.proveedores.value,
        "4112-1-2": Categoria.proveedores.value,
    }
    df["clase"] = df["cta_contable"].map(conditions).fillna(df["clase"])

    ## Aporte Empresario vs Otros Ingresos: ambos ingresos se imputan en
    ## 5123-1-1, pero los comprobantes CAI (nros 641/642 del 15/12/2026,
    ## entradas 16907/16908) que se imputan a la cta. cte. 130832-04 son
    ## Otros Ingresos —el SSCC los ingresa con el cod 057—, no el 3% de
    ## aporte. La discriminación es la CONJUNCIÓN cta_contable + cta_cte:
    ## 130832-04 por sí sola es una cta. cte. de haberes (979 de sus 981
    ## filas del libro), jamás debe usarse sola como gate.
    df["clase"] = np.where(
        (df["cta_contable"] == "5123-1-1") & (df["cta_cte"] == "130832-04"),
        Categoria.otros_ingresos.value,
        df["clase"],
    )

    ## Aporte Empresario (3% INVICO) — pata de gastos: antes se neteaba
    ## contra el ingreso 5123-1-1 (ambos a 0); ahora queda visible en 1.4.
    ## La regla de haberes de más abajo excluye el aux 337, así que no la
    ## pisa, ni las de embargo/mutual/seguro (otros auxiliares).
    df["clase"] = np.where(
        (df["cta_contable"] == "2122-1-2") & (df["auxiliar_1"] == "337"),
        Categoria.aporte_empresario.value,
        df["clase"],
    )

    ## Pago al personal (Haberes)
    df["clase"] = np.where(
        (df["cta_contable"] == "2121-1-1")  # Pago personal haberes
        | (
            (df["cta_contable"] == "2122-1-2")  # Pago retenciones haberes
            & (
                ~df["auxiliar_1"].str.startswith("1") & (df["auxiliar_1"] != "337")
            )  # 3% INVICO
        )
        | (
            (df["cta_contable"] == "2111-1-3")  # Pago Movilidad y Comisión FONAVI
            & (df["cta_cte"] == "130832-04")
        ),
        Categoria.haberes.value,
        df["clase"],
    )

    ## Devolución de haberes erróneos (aux 310): antes se neteaba con
    ## copias FSC (6121-1-1 + contrapartida girada en 2122-1-2) y quedaba
    ## en 0 dentro de haberes; ahora va directo a 2.1.2. Va DESPUÉS de la
    ## regla de haberes porque el aux 310, al no empezar con "1", caía
    ## ahí (y las reglas de embargo/mutual/seguro usan otros auxiliares).
    df["clase"] = np.where(
        (df["cta_contable"] == "2122-1-2") & (df["auxiliar_1"] == "310"),
        Categoria.haberes_erroneos.value,
        df["clase"],
    )

    ## Pago Embargos sobre Honorarios Funcionamiento
    df["clase"] = np.where(
        (df["cta_contable"] == "2122-1-2")
        & (df["auxiliar_1"] == "255")
        & (df["cta_cte"] == "130832-05"),
        Categoria.factureros_embargo_funcionamiento.value,
        df["clase"],
    )

    ## Para clasificar los pagos de Mutual de factureros funcionamiento
    df["clase"] = np.where(
        (df["cta_contable"] == "2122-1-2")
        & (df["auxiliar_1"] == "341")
        & (df["cta_cte"] == "130832-05"),
        Categoria.factureros_mutual_funcionamiento.value,
        df["clase"],
    )

    ## Para clasificar los pagos de Seguro de factureros funcionamiento y EPAM
    df["clase"] = np.where(
        (df["cta_contable"] == "2122-1-2")
        & (df["auxiliar_1"] == "413")
        & (df["cta_cte"] != "130832-04"),
        Categoria.factureros_seguro_funcionamiento.value,
        df["clase"],
    )

    ## Para clasificar los factureros
    siif_factureros = get_siif_comprobantes_honorarios(ejercicio=ejercicio)
    siif_factureros["nro_comprobante"] = (
        siif_factureros["nro_comprobante"].str.lstrip("0").str[:-3]
    )
    siif_factureros_nro = (
        siif_factureros.loc[
            siif_factureros["cta_cte"] == "130832-05", "nro_comprobante"
        ]
        .unique()
        .tolist()
    )
    df["clase"] = np.where(
        (df["cta_contable"].isin(["2111-1-3", "2111-1-1"]))
        & (df["cta_cte"] == "130832-05")
        & (df["nro_original"].isin(siif_factureros_nro)),
        Categoria.factureros_funcionamiento.value,
        df["clase"],
    )
    siif_factureros_nro = (
        siif_factureros.loc[
            siif_factureros["cta_cte"] == "130832-07", "nro_comprobante"
        ]
        .unique()
        .tolist()
    )
    df["clase"] = np.where(
        (df["cta_contable"].isin(["2111-1-3", "2111-1-1"]))
        & (df["cta_cte"] == "130832-07")
        & (df["nro_original"].isin(siif_factureros_nro)),
        Categoria.factureros_epam.value,
        df["clase"],
    )

    ## Débitos bancarios (partida 355): en el libro del banco del SIIF
    ## impactan en 2111-1-1 (hoy dentro de 2.2.2 Pago a Proveedores) y se
    ## desagregan a 2.7 cruzando nro_original ↔ nro_comprobante + importe
    ## contra los registros SIIF que computa el control Débitos Bancarios
    ## (mismos gto_rpa03g/partida 355 que generate_siif_debitos en el back).
    debitos_bancarios_df = _fetch_debitos_bancarios_siif(ejercicio)
    if debitos_bancarios_df.empty:
        print(
            f"⚠️ Débitos bancarios ej {ejercicio}: gto_rpa03g sin registros "
            "de partida 355; los 2111-1-1 quedan en 2.2.2 Pago a Proveedores."
        )
    df = _desagregar_debitos_bancarios(df, debitos_bancarios_df)

    ## Cajas chicas (rfondos04 FAP, sin fondo permanente): dentro de
    ## 4112-1-1 (pata débito, imp negativo como el 037 del SSCC) solo los
    ## nro_original iguales al nro_fondo de las aperturas FAP pasan a
    ## 2.8 Cajas Chicas; el resto de los registros (fondos permanentes
    ## y demás) queda en 2.2.2 Pago a Proveedores.
    fap_df = _fetch_aperturas_caja_chica_siif(ejercicio)
    if fap_df.empty:
        print(
            f"⚠️ Cajas chicas ej {ejercicio}: rfondos04 sin registros FAP; "
            "los 4112-1-2 quedan en 2.2.2 Pago a Proveedores."
        )
    df = _marcar_cajas_chicas_siif(df, fap_df)

    # Ordenamos y seleccionamos columnas finales
    df["nro_entrada"] = pd.to_numeric(df["nro_entrada"], errors="coerce")
    df = df.sort_values(
        ["nro_entrada", "debitos", "creditos", "cta_contable"],
        ascending=[True, False, False, True],
    )
    df["nro_entrada"] = df["nro_entrada"].astype(str)
    df = df.loc[
        :,
        [
            "ejercicio",
            "mes",
            "fecha",
            "fecha_aprobado",
            "nro_entrada",
            "nro_original",
            "cta_contable",
            "tipo_comprobante",
            "debitos",
            "creditos",
            "saldo",
            "auxiliar_1",
            "auxiliar_2",
            "cta_cte",
            "desc_cta_contable",
            "clase",
        ],
    ]

    # Campos str requeridos/no-nullables del snapshot: sin este relleno el
    # back descartaba los documentos con auxiliar "null" (asiento 16411).
    df = _rellenar_nulos_snapshot(df)

    json_data = sanitize_dataframe_for_json(df).to_dict(orient="records")
    response = post_request(Endpoints.CONTROL_BANCO_SIIF.value, json_body=json_data)
    print(f"✅ Snapshot Banco SIIF ejercicio {ejercicio}: {response}")

    return df


# --------------------------------------------------
def generate_banco_sscc(
    ejercicio: int = None,
    netear_transf_internas: bool = True,
    netear_reingresos: bool = True,
) -> pd.DataFrame:
    params = {"limit": 0, "ejercicio": ejercicio}
    # 13.000+ movimientos por ejercicio: se pagina por la misma razón que
    # rcocc31 en generate_banco_siif (evita ReadTimeout en la respuesta única).
    df = fetch_dataframe_paged(Endpoints.SSCC_BANCO_INVICO.value, params=params)

    # Neteamos las transferencias internas
    if netear_transf_internas:
        df["cod_imputacion"] = np.where(
            df["cod_imputacion"].isin(["004", "034"]),
            "000",
            df["cod_imputacion"],
        )
        df["imputacion"] = np.where(
            df["cod_imputacion"] == "000",
            "TRANSFERENCIAS INTERNAS (NETAS)",
            df["imputacion"],
        )

    # Neteamos los reingresos de cheques
    if netear_reingresos:
        cheques_df = df.loc[df["cod_imputacion"] == "003", :].copy()
        if not cheques_df.empty:
            imputacion_003 = cheques_df["imputacion"].iloc[0]
            # cheques_df["movimiento"] = cheques_df["concepto"].str.split('\s').str[-1]
            cheques_df["movimiento"] = cheques_df["concepto"].str.extract(r"(\d+)$")[0]
            cheques_df = cheques_df.drop(["cod_imputacion", "imputacion"], axis=1)
            cheques_df = cheques_df.merge(
                df.loc[:, ["movimiento", "cod_imputacion", "imputacion"]],
                how="left",
                on="movimiento",
            )
            cheques_df = cheques_df.dropna(subset=["cod_imputacion", "imputacion"])
            df = pd.concat([df, cheques_df])
            cheques_df["importe"] = cheques_df["importe"] * (-1)
            cheques_df["cod_imputacion"] = "003"
            cheques_df["imputacion"] = imputacion_003
            df = pd.concat([df, cheques_df])

    # Agregamos columna para clasificar registros
    df["clase"] = Categoria.sin_categoria.value
    conditions = {
        "001": Categoria.fonavi.value,
        "012": Categoria.fondos_provinciales.value,
        "002": Categoria.recuperos.value,
        "043": Categoria.factureros_funcionamiento.value,
        # Comisiones (viáticos prestadores de servicios), siempre en 130832-05
        "234": Categoria.factureros_funcionamiento.value,
        "021": Categoria.factureros_epam.value,
        "024": Categoria.haberes.value,
        "059": Categoria.haberes.value,  # Pago Mutual de la Movilidad
        "049": Categoria.factureros_embargo_funcionamiento.value,
        "036": Categoria.escribanos.value,
        "035": Categoria.retenciones.value,
        "029": Categoria.viaticos.value,
        "040": Categoria.viaticos_reembolso.value,
        "005": Categoria.viaticos_reversion.value,
        # --- Clasificaciones nuevas del control cruzado ---
        "000": Categoria.traspasos_internos.value,  # transf. internas (neteo 004/034)
        "057": Categoria.otros_ingresos.value,  # OTROS INGRESOS
        "061": Categoria.haberes.value,  # JUDICIALES - HABERES (ret. a sueldos)
        "206": Categoria.recuperos.value,  # AJUSTES CTAS. RECUPEROS - EGRESO
        "208": Categoria.recuperos.value,  # OTROS CREDITOS RECUPEROS
        "031": Categoria.debitos_bancarios.value,  # DEBITOS BANCARIOS
        "037": Categoria.cajas_chicas.value,  # APERTURA CAJA CHICA
    }
    df["clase"] = df["cod_imputacion"].map(conditions).fillna(df["clase"])

    ## Pago contratistas
    df["clase"] = np.where(
        (
            df["cod_imputacion"].isin(
                ["065", "020", "041", "053", "217", "019", "066", "027", "162"]
            )
        )
        | (
            (df["cod_imputacion"] == "021")  # Pago Serv. y Mat. EPAM
            & (~df["concepto"].str.startswith("0175"))
        ),
        Categoria.contratistas.value,
        df["clase"],
    )

    ## Pago a Proveedores: códigos genuinos (023/052) más 033 (publicidad)
    ## y 032 sin concepto "SEGURO*" (renovación de pólizas), que vuelven
    ## a 2.2.2 según la reorganización de categorías. Los conceptos
    ## "SEGURO*" se reasignan más abajo a 2.4.2 (seguro de honorarios).
    ## 031 (débitos) y 037 (caja chica) quedan fuera: van a 2.7 y 2.8.
    df["clase"] = np.where(
        df["cod_imputacion"].isin(["023", "052", "033"])
        | (
            (df["cod_imputacion"] == "032")  # Pago Renovación de Seguro
            & (~df["concepto"].fillna("").str.startswith("SEGURO"))
        ),
        Categoria.proveedores.value,
        df["clase"],
    )

    ## Pago Mutual Factureros (Funcionamiento)
    df["clase"] = np.where(
        (df["clase"] == Categoria.factureros_funcionamiento.value)
        & (df["concepto"].str.startswith("MUTUAL")),
        Categoria.factureros_mutual_funcionamiento.value,
        df["clase"],
    )

    ## Pago Seguro Factureros (Funcionamiento y EPAM)
    df["clase"] = np.where(
        (df["cod_imputacion"] == "032") & (df["concepto"].str.startswith("SEGURO")),
        Categoria.factureros_seguro_funcionamiento.value,
        df["clase"],
    )

    ## Reintegro comisiones imputado como reintegro viaticos
    df["clase"] = np.where(
        (df["cod_imputacion"] == "005") & (df["cta_cte"] == "130832-05"),
        Categoria.factureros_funcionamiento.value,
        df["clase"],
    )
    df["clase"] = np.where(
        (df["cod_imputacion"] == "005") & (df["cta_cte"] == "130832-07"),
        Categoria.factureros_epam.value,
        df["clase"],
    )

    ## Retenciones de sueldos depositadas con el código genérico 035
    ## (p.ej. "PREVENCION ART SUELDOS"): pertenecen a 2.1.1 Pago al Personal,
    ## no a retenciones de contratistas y proveedores.
    df["clase"] = np.where(
        (df["cod_imputacion"] == "035")
        & (df["concepto"].fillna("").str.upper().str.contains("SUELDO")),
        Categoria.haberes.value,
        df["clase"],
    )

    ## Honorarios EPAM abonados con el código 043 (HONORARIOS FACTURAS)
    ## desde la cta_cte 130832-07: en el SIIF se clasifican como EPAM por
    ## cuenta corriente, por lo que el cruce debe alinearse (sin esto,
    ## 2.3.1 y 2.4.1 se compensaban artificialmente por ~46,5M).
    df["clase"] = np.where(
        (df["cod_imputacion"] == "043") & (df["cta_cte"] == "130832-07"),
        Categoria.factureros_epam.value,
        df["clase"],
    )

    ## Cierres de caja chica (cod 006 "REINTEGROS VARIOS"): las filas con
    ## concepto "CAJA CHICA" (cierre mensual de las cajas, imp positivo;
    ## ej. "CIERRE CAJA CHICA DIC 2026") van a 2.8 junto a las aperturas
    ## y reintegros del 037. Se gatea por concepto porque "REINTEGROS
    ## VARIOS" es genérico: un reintegro ajeno a caja chica no debe colarse.
    df["clase"] = np.where(
        (df["cod_imputacion"] == "006")
        & (df["concepto"].fillna("").str.upper().str.contains("CAJA CHICA")),
        Categoria.cajas_chicas.value,
        df["clase"],
    )

    # Ordenamos y seleccionamos columnas finales
    df = df.sort_values(
        ["fecha", "movimiento"],
        ascending=[True, True],
    )

    json_data = sanitize_dataframe_for_json(df).to_dict(orient="records")
    response = post_request(Endpoints.CONTROL_BANCO_SSCC.value, json_body=json_data)
    print(f"✅ Snapshot Banco SSCC ejercicio {ejercicio}: {response}")

    return df


# --------------------------------------------------
def compute_control_cruzado(ejercicios: List[int]) -> None:
    """
    Recalcula y persiste los 3 subreportes (SIIF, SSCC y Cruzado).

    Los errores de cada ejercicio se acumulan y se **propagan al final**
    (AGENTS.md §3): no basta con imprimirlos en consola, porque si el POST
    no se ejecuta el snapshot queda desactualizado y la UI sigue mostrando
    importes en $0 sin ningún aviso.

    Args:
        ejercicios: Ejercicios a recalcular.

    Raises:
        RuntimeError: Si al menos un ejercicio no pudo recalcularse. El
            modal lo captura y lo muestra con ``st.error``.
    """
    errores: List[str] = []
    for ejercicio in ejercicios:
        try:
            groupby_cols = ["ejercicio", "mes", "fecha", "clase", "cta_cte"]
            siif = generate_banco_siif(ejercicio=ejercicio)
            # Fix: groupby(dropna=True) descartaría EN SILENCIO las filas
            # con cta_cte nulo (asiento 16411, auxiliar "null"); con el
            # relleno quedan visibles bajo CTA_SIN_MAPEAR.
            siif["cta_cte"] = siif["cta_cte"].fillna(CTA_SIN_MAPEAR)
            siif["saldo"] = siif["saldo"] * (-1)
            siif = siif.groupby(groupby_cols)["saldo"].sum().reset_index()
            siif = siif.rename(columns={"saldo": "siif_importe"})
            sscc = generate_banco_sscc(ejercicio=ejercicio)
            sscc["cta_cte"] = sscc["cta_cte"].fillna(CTA_SIN_MAPEAR)
            sscc = sscc.groupby(groupby_cols)["importe"].sum().reset_index()
            sscc = sscc.rename(columns={"importe": "sscc_importe"})
            df = pd.merge(siif, sscc, how="outer", on=groupby_cols)
            df[["siif_importe", "sscc_importe"]] = df[
                ["siif_importe", "sscc_importe"]
            ].fillna(0)
            df["diferencia"] = df.siif_importe - df.sscc_importe
            df = df.sort_values(by=["ejercicio", "mes", "clase", "cta_cte"])

            json_data = sanitize_dataframe_for_json(df).to_dict(orient="records")
            response = post_request(
                Endpoints.CONTROL_BANCO_CRUZADO.value, json_body=json_data
            )
            print(f"✅ Control banco ejercicio {ejercicio}: {response}")
        except Exception as e:
            # Se registra y se re-propaga al final: no se silencia el error.
            print(f"❌ Error en compute_control_cruzado, ejercicio {ejercicio}: {e}")
            errores.append(f"ejercicio {ejercicio}: {e}")

    if errores:
        raise RuntimeError(
            "No se pudieron recalcular los controles de banco (el snapshot "
            "NO se actualizó): " + " | ".join(errores)
        )
