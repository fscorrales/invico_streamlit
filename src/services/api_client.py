"""
Cliente HTTP genérico para comunicación con la API de INVICO.

Encapsula las llamadas GET/PATCH con headers JWT desde session_state.
Todas las páginas deben usar este módulo en lugar de llamar a httpx
directamente.
"""

__all__ = [
    "fetch_data",
    "fetch_json",
    "fetch_excel_stream",
    "export_to_sheet",
    "post_request",
    "put_request",
    "patch_request",
    "delete_request",
    "fetch_dataframe",
    "fetch_dataframe_paged",
    "MAX_PAGED_ROWS",
]

import json
import time
from io import BytesIO
from typing import Any, Callable, Optional

import httpx
import pandas as pd
import streamlit as st

from src.config import settings
from src.utils.exceptions import APIConnectionError, APIResponseError

BASE_URL = settings.BASE_URL

# --- Reintentos ante estados transitorios del proxy (Koyeb) -------------
# Koyeb duerme la instancia y, durante la reactivación, el proxy responde
# 502/503/504 o rechaza la conexión. El control de banco encadena ~30 GET
# + 2 POST grandes de corrido, lo que casi garantiza tocar esa ventana de
# despertar: sin reintento, un solo 503 aborta `compute_control_cruzado`
# entero (el snapshot SIIF queda actualizado pero el SSCC/cruzado no).
_ESTADOS_TRANSITORIOS = frozenset({502, 503, 504})
_REINTENTOS_MAX = 4  # 1 intento inicial + 3 reintentos
_REINTENTO_BACKOFF_S = 3.0  # esperas: 3s, 6s y 12s (21s de tolerancia)
# Conexión rechazada antes de llegar a la app (instancia dormida): la
# request jamás llegó al backend, por lo que reintentar es seguro incluso
# en POST. NO se reintentan errores de lectura (p.ej. ReadTimeout de un
# payload pesado): reintentarlos multiplicaría la espera sin resolver.
# Agotados los intentos se propaga SIEMPRE el error original
# (AGENTS.md §3: los errores no se silencian).
_EXCEPCIONES_TRANSITORIAS = (httpx.ConnectError, httpx.ConnectTimeout)


# --------------------------------------------------
def _request_retrying(
    http_method: Callable[..., httpx.Response],
    *args: Any,
    **kwargs: Any,
) -> httpx.Response:
    """Ejecuta una petición HTTP reintentando ante estados transitorios.

    Reintenta hasta ``_REINTENTOS_MAX`` veces con backoff exponencial
    (3s, 6s, 12s) cuando el proxy devuelve 502/503/504 o rechaza la
    conexión (``ConnectError``/``ConnectTimeout``). Agotados los
    intentos **propaga la excepción/estado original**: el manejo de
    errores queda en el call site (``_handle_response`` convierte el
    503 final en "El servidor está despertando. Reintente...").

    Args:
        http_method: ``httpx.get``/``post``/``put``/``patch``/``delete``.
        *args: Argumentos posicionales (URL).
        **kwargs: ``headers``, ``params``, ``json``, ``timeout``,
            ``follow_redirects``, etc.

    Returns:
        La ``httpx.Response`` (tras los reintentos que hicieran falta),
        lista para ``_handle_response``.

    Raises:
        httpx.RequestError: Si se agotan los reintentos de conexión o
            el fallo no es reintentable; se propaga tal cual para que el
            call site lo convierta en ``APIConnectionError``.
    """
    intento = 1
    while True:
        try:
            response = http_method(*args, **kwargs)
        except _EXCEPCIONES_TRANSITORIAS:
            if intento >= _REINTENTOS_MAX:
                raise
            motivo = "conexión rechazada (instancia dormida?)"
        else:
            if (
                response.status_code not in _ESTADOS_TRANSITORIOS
                or intento >= _REINTENTOS_MAX
            ):
                return response
            motivo = f"HTTP {response.status_code}"

        espera_s = _REINTENTO_BACKOFF_S * (2 ** (intento - 1))
        print(
            f"⏳ Respuesta transitoria ({motivo}); reintento "
            f"{intento}/{_REINTENTOS_MAX - 1} en {espera_s:.0f}s..."
        )
        time.sleep(espera_s)
        intento += 1


# --------------------------------------------------
def _get_headers(token: Optional[str] = None) -> dict[str, str]:
    # """Construye headers de autorización desde session_state."""
    # token = st.session_state.get("token")
    # if not token:
    #     # Nota: En lugar de error, podrías redirigir a login
    #     raise APIConnectionError("No hay token de sesión. Inicie sesión nuevamente.")
    # return {"Authorization": f"Bearer {token}"}

    """
    Obtiene headers. Si se pasa un token, lo usa.
    Si no, intenta sacarlo de Streamlit.
    """
    if token:
        return {"Authorization": f"Bearer {token}"}

    # Intento obtenerlo de Streamlit solo si estamos en un contexto de app
    st_token = st.session_state.get("token")
    if not st_token:
        # Nota: En lugar de error, podrías redirigir a login
        raise APIConnectionError("No hay token de sesión. Inicie sesión nuevamente.")
    return {"Authorization": f"Bearer {st_token}"}


# --------------------------------------------------
def fetch_data(
    endpoint: str, params: Optional[dict[str, Any]] = None, token: Optional[str] = None
) -> list[dict[str, Any]]:
    """
    Realiza un GET genérico a la API y retorna la lista de registros.

    Args:
        endpoint: Ruta relativa del endpoint (ej. "/siif/rf602/").
        params: Parámetros de query opcionales.

    Returns:
        Lista de diccionarios con los datos.

    Raises:
        APIConnectionError: Si no hay conexión.
        APIResponseError: Si la API retorna un error.
    """
    headers = _get_headers(token=token)
    clean_params = (
        {k: v for k, v in params.items() if v is not None} if params else None
    )

    try:
        response = _request_retrying(
            httpx.get,
            f"{BASE_URL}{endpoint}",
            headers=headers,
            params=clean_params,
            timeout=settings.DEFAULT_TIMEOUT,
            follow_redirects=True,
        )
        return _handle_response(response)

    except httpx.RequestError as e:
        raise APIConnectionError(f"Error de conexión (GET): {e}")


# --------------------------------------------------
def fetch_dataframe(
    endpoint: str, params: Optional[dict[str, Any]] = None, token: Optional[str] = None
) -> pd.DataFrame:
    """
    Realiza un GET y retorna los datos como ``pd.DataFrame``.

    Args:
        endpoint: Ruta relativa del endpoint.
        params: Parámetros de query opcionales.
        token: Token de autenticación.

    Returns:
        DataFrame con los registros. Vacío si la API no retorna datos.
    """
    data = fetch_data(endpoint, params, token=token)
    if not data:
        return pd.DataFrame()
    return pd.DataFrame(data)


# --------------------------------------------------
def fetch_json(
    endpoint: str, params: Optional[dict[str, Any]] = None, token: Optional[str] = None
) -> Any:
    """
    Realiza un GET y retorna la respuesta JSON cruda (dict u objeto).

    A diferencia de :func:`fetch_dataframe` —que asume una lista de
    registros— esta función sirve para endpoints que devuelven un
    payload compuesto (p.ej. ``/control/otrosGastos/cruce`` devuelve
    ``{ejercicio, pareos, mensual}``).

    Args:
        endpoint: Ruta relativa del endpoint.
        params: Parámetros de query opcionales.
        token: Token de autenticación.

    Returns:
        Payload JSON (dict, lista u objeto) tal como lo devuelve la API.

    Raises:
        APIConnectionError: Si no hay conexión.
        APIResponseError: Si la API retorna un error.
    """
    headers = _get_headers(token=token)
    clean_params = (
        {k: v for k, v in params.items() if v is not None} if params else None
    )

    try:
        response = _request_retrying(
            httpx.get,
            f"{BASE_URL}{endpoint}",
            headers=headers,
            params=clean_params,
            timeout=settings.DEFAULT_TIMEOUT,
            follow_redirects=True,
        )
        return _handle_response(response)

    except httpx.RequestError as e:
        raise APIConnectionError(f"Error de conexión (GET): {e}") from e


# Límite de seguridad del paginado: evita bucles infinitos si el backend
# ignorara el parámetro ``offset``.
MAX_PAGED_ROWS = 200_000


# --------------------------------------------------
def fetch_dataframe_paged(
    endpoint: str,
    params: Optional[dict[str, Any]] = None,
    token: Optional[str] = None,
    page_size: int = 2000,
) -> pd.DataFrame:
    """
    GET paginado para endpoints con payloads grandes.

    ``limit=0`` obliga al backend a cargar y serializar todos los documentos
    de una sola vez. Con colecciones grandes —``/siif/rcocc31`` supera los
    47.000 registros en un ejercicio— la respuesta tarda más de
    ``DEFAULT_TIMEOUT`` (90s) en llegar y httpx lanza ``ReadTimeout``:
    ``generate_banco_siif`` aborta antes del POST y el snapshot queda
    desactualizado sin aviso visible.

    Paginando, cada request es pequeña y el conjunto total se obtiene en
    pocos segundos (≈27s para 47.000 registros).

    Args:
        endpoint: Ruta relativa del endpoint.
        params: Filtros de query. Los campos ``limit`` y ``offset`` se
            ignoran: los controla esta función.
        token: Token de autenticación.
        page_size: Tamaño de cada página.

    Returns:
        DataFrame con todos los registros. Vacío si la API no retorna datos.
    """
    base = {k: v for k, v in (params or {}).items() if v is not None}
    base.pop("limit", None)
    base.pop("offset", None)

    rows: list[dict[str, Any]] = []
    offset = 0
    while True:
        page = fetch_data(
            endpoint, {**base, "limit": page_size, "offset": offset}, token=token
        )
        rows.extend(page)
        if len(page) < page_size:
            break
        offset += page_size
        if offset >= MAX_PAGED_ROWS:
            break

    if not rows:
        return pd.DataFrame()
    return pd.DataFrame(rows)


# --------------------------------------------------
def fetch_excel_stream(endpoint: str, params: dict):
    headers = _get_headers()
    # Limpiamos None y nos aseguramos de no enviar listas si la API espera valores únicos
    clean_params = {}
    if params:
        for k, v in params.items():
            if v is not None:
                # Si es una lista (de un multiselect), tomamos el primer elemento
                clean_params[k] = v[0] if isinstance(v, list) else v

    try:
        response = _request_retrying(
            httpx.get,
            f"{BASE_URL}{endpoint}",
            headers=headers,
            params=clean_params,
            timeout=settings.DEFAULT_TIMEOUT + 60.0,
            follow_redirects=True,  # <--- CRÍTICO: Esto soluciona el error 307
        )

        # Ojo: Si _handle_response intenta hacer response.json(), va a fallar
        # porque un Excel es binario. Validamos manualmente:
        if response.status_code == 200:
            return BytesIO(response.content)
        else:
            # Aquí sí puedes usar tu lógica de error habitual
            return _handle_response(response)

    except httpx.RequestError as e:
        raise APIConnectionError(f"Error de conexión (GET): {e}") from e


# --------------------------------------------------
def export_to_sheet(endpoint: str, params: Optional[dict[str, Any]] = None) -> Any:
    """
    Ejecuta una exportación cuyo endpoint sube datos a Google Sheet.

    A diferencia de :func:`fetch_excel_stream`, esta ruta no devuelve
    binario (Excel) sino una respuesta JSON de confirmación de la subida,
    por lo que se valida con la lógica estándar de ``_handle_response``.

    Args:
        endpoint: Ruta relativa del endpoint
            (ej. ``/control/controlBanco/export``).
        params: Parámetros de query opcionales; misma estructura que la
            exportación a Excel (``ejercicio``, ``queryFilter``, etc.).

    Returns:
        Payload JSON devuelto por la API.

    Raises:
        APIConnectionError: Si no hay token de sesión o falla la conexión.
        APIResponseError: Si la API responde con un estado de error.
    """
    headers = _get_headers()
    clean_params = (
        {k: v for k, v in params.items() if v is not None} if params else None
    )

    try:
        response = _request_retrying(
            httpx.get,
            f"{BASE_URL}{endpoint}",
            headers=headers,
            params=clean_params,
            timeout=settings.DEFAULT_TIMEOUT,
            follow_redirects=True,  # Evita caídas por redirecciones 307 de Koyeb
        )
        return _handle_response(response)

    except httpx.RequestError as e:
        raise APIConnectionError(f"Error de conexión (GET): {e}") from e


# --------------------------------------------------
def patch_request(
    endpoint: str,
    json_body: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """
    Realiza un PATCH genérico a la API.

    Args:
        endpoint: Ruta relativa del endpoint.
        json_body: Cuerpo JSON opcional.

    Returns:
        Diccionario con la respuesta.
    """
    headers = _get_headers()

    try:
        response = _request_retrying(
            httpx.patch,
            f"{BASE_URL}{endpoint}",
            headers=headers,
            json=json_body,
            timeout=settings.DEFAULT_TIMEOUT,
            follow_redirects=True,
        )
    except httpx.RequestError as e:
        raise APIConnectionError(f"Error de conexión con el servidor: {e}") from e

    if response.status_code == 401:
        raise APIResponseError("Token expirado o inválido. Inicie sesión nuevamente.")
    if response.status_code != 200:
        raise APIResponseError(
            f"Error de API ({response.status_code}): {response.text}"
        )

    return response.json()


# --------------------------------------------------
def post_request(
    endpoint: str,
    json_body: Optional[Any] = None,
    token: Optional[str] = None,
) -> dict[str, Any]:
    """
    Realiza un POST genérico a la API. Útil para actualizar base de datos
    tras ejecuciones de Playwright/Pywinauto.
    """
    headers = _get_headers(token=token)

    # --- FIX: Convertir Timestamps a strings ---
    if json_body is not None:
        # Serializamos a string y volvemos a cargar a dict
        # Esto convierte automáticamente los Timestamps a strings
        json_body = json.loads(
            json.dumps(
                json_body,
                default=lambda x: x.isoformat() if hasattr(x, "isoformat") else str(x),
            )
        )
    # --------------------------------------------

    try:
        response = _request_retrying(
            httpx.post,
            f"{BASE_URL}{endpoint}",
            headers=headers,
            json=json_body,
            timeout=settings.DEFAULT_TIMEOUT,
            follow_redirects=True,
        )
        return _handle_response(response)
    except httpx.RequestError as e:
        raise APIConnectionError(f"Error de conexión (POST): {e}") from e


# --------------------------------------------------
def put_request(
    endpoint: str,
    json_body: Optional[Any] = None,
    token: Optional[str] = None,
) -> dict[str, Any]:
    """
    Realiza un PUT genérico a la API. Útil para actualizar base de datos
    tras ejecuciones de Playwright/Pywinauto.
    """
    headers = _get_headers(token=token)

    # --- FIX: Convertir Timestamps a strings ---
    if json_body is not None:
        # Serializamos a string y volvemos a cargar a dict
        # Esto convierte automáticamente los Timestamps a strings
        json_body = json.loads(
            json.dumps(
                json_body,
                default=lambda x: x.isoformat() if hasattr(x, "isoformat") else str(x),
            )
        )
    # --------------------------------------------

    try:
        response = _request_retrying(
            httpx.put,
            f"{BASE_URL}{endpoint}",
            headers=headers,
            json=json_body,
            timeout=settings.DEFAULT_TIMEOUT,
            follow_redirects=True,
        )
        return _handle_response(response)
    except httpx.RequestError as e:
        raise APIConnectionError(f"Error de conexión (PUT): {e}") from e


# --------------------------------------------------
def delete_request(
    endpoint: str,
    token: Optional[str] = None,
) -> dict[str, Any]:
    """
    Realiza un DELETE genérico a la API. Útil para actualizar base de datos
    tras ejecuciones de Playwright/Pywinauto.
    """
    headers = _get_headers(token=token)

    try:
        response = _request_retrying(
            httpx.delete,
            f"{BASE_URL}{endpoint}",
            headers=headers,
            timeout=settings.DEFAULT_TIMEOUT,
            follow_redirects=True,
        )
        return _handle_response(response)
    except httpx.RequestError as e:
        raise APIConnectionError(f"Error de conexión (DELETE): {e}") from e


# --------------------------------------------------
def _handle_response(response: httpx.Response) -> Any:
    """Centraliza la validación de respuestas HTTP."""
    if response.status_code == 401:
        raise APIResponseError("Sesión expirada. Por favor, ingrese de nuevo.")

    # # Manejo de estados de despliegue en Koyeb (503 Service Unavailable)
    if response.status_code == 503:
        raise APIConnectionError(
            "El servidor está despertando. Reintente en unos segundos..."
        )

    if not (200 <= response.status_code < 300):
        raise APIResponseError(
            f"Error de API ({response.status_code}): {response.text}"
        )

    return response.json()
