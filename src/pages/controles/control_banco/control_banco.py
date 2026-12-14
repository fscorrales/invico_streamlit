import streamlit as st

from src.automation.analysis import control_banco
from src.pages.controles.control_banco import (
    control_cruzado,
    control_icaro_sscc,
    control_siif,
    control_sscc,
)


# --------------------------------------------------
async def run_automation(
    siif_username: str,
    siif_password: str,
    sscc_username: str,
    sscc_password: str,
    reporte: str,
) -> None:

    # 1. Obtenemos los ejercicios seleccionados en el estado de sesión
    ejercicios = st.session_state.get("ejercicios_" + reporte, [])
    if not ejercicios:
        st.error("No hay ejercicios seleccionados.")
        return

    # Ensure we have a list of integers
    if isinstance(ejercicios, int):
        ejercicios = [ejercicios]

    # 2. Iniciamos la descarga automática
    results = []
    # # 2.a. Ejecutamos la automatización de SIIF
    results = await control_banco.sync_control_banco_from_siif(
        siif_username=siif_username,
        siif_password=siif_password,
        ejercicios=ejercicios,
    )
    # 2.b. Ejecutamos el módulo runner de SSCC en un proceso separado
    control_banco.sync_control_banco_from_sscc(
        sscc_username=sscc_username,
        sscc_password=sscc_password,
        ejercicios=ejercicios,
        token=st.session_state.get("token"),
    )
    results.append("SSCC ejecutado correctamente.")

    # 3. Combinamos las tablas y actualizamos los reportes
    control_banco.compute_control_cruzado(ejercicios=ejercicios)

    return results


# --------------------------------------------------
def run_skip(reporte: str) -> None:
    """
    Omite la descarga de reportes (SIIF y SSCC) y recalcula el cruce
    con los datos ya presentes en la API.

    Args:
        reporte: Clave del reporte (p.ej. ``control_banco_cruzado``)
            usada para leer los ejercicios seleccionados en
            ``st.session_state``.
    """
    ejercicios = st.session_state.get("ejercicios_" + reporte, [])
    if not ejercicios:
        st.error("No hay ejercicios seleccionados.")
        return

    # Ensure we have a list of integers
    if isinstance(ejercicios, int):
        ejercicios = [ejercicios]

    # Solo recalculamos: sin sync_control_banco_from_siif() ni
    # sync_control_banco_from_sscc(). compute_control_cruzado() regenera
    # los 3 subreportes (SIIF, SSCC y Cruzado) con los datos ya cargados.
    control_banco.compute_control_cruzado(ejercicios=ejercicios)


# Claves REPORTE de las 4 pestañas de la familia. El modal solo setea
# ``{clave}_automation_success`` en la pestaña que lo disparó.
FAMILIA_REPORTES: tuple[str, ...] = (
    control_cruzado.REPORTE,
    control_siif.REPORTE,
    control_sscc.REPORTE,
    control_icaro_sscc.REPORTE,
)


# --------------------------------------------------
def _refresh_family_after_update() -> None:
    """Refresco conjunto de la familia tras una actualización.

    El modal solo setea ``{clave}_automation_success`` en la pestaña que
    lo disparó; sin esta pasada, las demás pestañas servirían su cache de
    ``@st.cache_data`` (mismo ``update_trigger``) con datos viejos hasta
    el TTL de 1 día. Esto es crítico para la pestaña "ICARO vs SSCC",
    que lee las colecciones crudas de SSCC Banco INVICO e ICARO: si el
    botón se apretaba desde otra pestaña, ella no invalidaba su caché y
    sus tablas no se movían (y al revés: desde ella, las otras 3
    quedaban con caché vieja hasta el TTL).

    Al detectar el flag: se limpian los flags de la familia y se
    incrementa el trigger de LAS 4 pestañas para que sus grillas hagan
    cache-miss y muestren los datos recién persistidos.

    Se ejecuta al inicio de ``main()``, ANTES de que las pestañas
    instancien sus widgets, por lo que no entra en conflicto con la
    restricción de Streamlit de no modificar ``st.session_state`` de un
    widget clave ya instanciado.
    """
    if not any(
        st.session_state.get(f"{clave}_automation_success")
        for clave in FAMILIA_REPORTES
    ):
        return

    for clave in FAMILIA_REPORTES:
        st.session_state[f"{clave}_automation_success"] = False
        st.session_state[f"{clave}_uploader_iteration"] = (
            st.session_state.get(f"{clave}_uploader_iteration", 0) + 1
        )
    st.rerun()


# --------------------------------------------------
def main() -> None:
    # Si alguna pestaña terminó una actualización (flag de éxito),
    # refrescamos el trigger de TODAS antes de renderizar los widgets.
    _refresh_family_after_update()

    tab_anual, tab_comprobantes, tab_pa6, tab_icaro = st.tabs(
        [
            "Control Cruzado",
            "Banco SIIF",
            "Banco SSCC",
            "ICARO vs SSCC 130832-03",
        ],
        on_change="rerun",
    )

    if tab_anual.open:
        control_cruzado.render(run_automation, run_skip)

    if tab_comprobantes.open:
        control_siif.render(run_automation, run_skip)

    if tab_pa6.open:
        control_sscc.render(run_automation, run_skip)

    if tab_icaro.open:
        control_icaro_sscc.render(run_automation, run_skip)


if __name__ == "__main__":
    main()
