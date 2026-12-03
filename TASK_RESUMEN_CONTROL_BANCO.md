# TASK: Control Banco Cruzado — Resumen de handoff

> Repo: `D:\Datos INVICO\IT\invico_streamlit` · Python `.venv` · **Streamlit 1.55.0** · ruff · pytest (43 tests)
> Fecha: 02/12/2026 · Estado: **Fases B y C implementadas, sin commit** (ver `git status`)

---

## Fase A — Investigación del "bucle del botón Actualizar" (SIN cambios de código)

**Sospecha del usuario:** el modal `request_siif_and_sscc_credentials_modal` quedaba abierto
tras "Ejecutar" y la descarga de reportes se reiniciaba en bucle.

**Hallazgos del análisis de código (flujo `control_cruzado.render()`):**
- Cadena: `report_template` (@st.fragment, F1) → botón "Actualizar" → modal (@st.dialog, F2)
  → flag `{REPORTE}_automation_success` → bloque de flag en `render()` que limpia el flag,
  incrementa `{REPORTE}_uploader_iteration` y llama `st.rerun()`.
- `RerunException` hereda de **BaseException** → el `except Exception` del modal **NO** traga
  el `st.rerun()`. `st.rerun()` default `scope="app"` (`execution_control.py`).
- Triggers de `st.button` se resetean tras cada run (`_reset_triggers` en `on_script_finished`,
  y RerunException → `premature_stop=False` ⇒ sí se ejecuta).
- Teóricamente el flujo termina en 2 reruns y el modal cierra. **No se encontró bucle estático.**
- Issues de Streamlit revisados: **#17011 / #17112** (evicción de diálogos, regresión **1.58+**,
  fix 1.65 → **NO aplica a 1.55**), **#13009** (abierto: el cuerpo del dialog se re-ejecuta ante
  cualquier interacción con widgets), **#10283**, **#9921** ("dialog sometimes stays open").
- Repro con Playwright **falló**: faltan browsers (`chromium_headless_shell-1208`, instalados 1187)
  → requeriría `playwright install chromium`. El usuario dijo *"tal vez fue un bug nomás"* y
  cambió de tema. Archivos del repro (`_repro/`) **eliminados**; servidor de prueba puerto 8599
  **detenido**.

---

## Fase B — Rediseño de la clasificación (IMPLEMENTADO ✅)

### Fuente de datos (libro `src/pages/controles/control_banco/Control Banco.xlsx`)
- `Control Banco` = resumen **2025+2026** (vía hoja `SIIF vs SSCC`); `siif_db`/`sscc_db` y hojas
  de detalle = **solo 2026** (12.366 / 13.315 filas).
- Datos locales útiles: `Reportes Descargados\...\Resumen de Rendiciones Proveedores\*.csv`
  (encoding **latin-1**; columnas fijas: 26=Proveedor, 28=Cta, 29=Nº Libr., 30=Fecha CH.,
  32=Bruto, 33-40=retenciones, 41=Neto) y `2024/25/26-bancoINVICO.csv` (SSCC crudo).
- `.cache/ctas_ctes_cache.parquet` (map_to de ctas ctes). Backend `/icaro/proveedores`
  (cuit+nombre) **requiere JWT** — sin sesión no hay acceso.

### Diagnóstico clave (validado con pandas sobre el libro, ejercicio 2026)
1. **2.3.1/2.4.1 se neteaban** = SSCC código **043 en cta_cte 130832-07 (EPAM)**, 60 filas,
   −46.520.740 clasificadas como Funcionamiento.
2. **2.2.2** contenía ajenos: 031 débitos bancarios (−95,6M), 032 seguros HABITAT (−69,1M),
   033 publicidad (−42,8M), 037 caja chica (−11,6M).
3. Los **comprobantes CAP** del SIIF son **lotes multi-proveedor por fecha de corrida**
   (validado: lote 58 = corrida SGF 29/01 exacta: neto 221.604.817,97; IB 3.198.317,30;
   sellos 2.567.051,73). El `auxiliar_1` del lote NO es el pagador.
4. SSCC 035 incluía "PREVENCION ART SUELDOS" (−5,9M); 061 JUDICIALES-HABERES (−2,4M) en NO Cat.
5. Totales 2026: SIIF −2.773.828.105,05 · SSCC −2.251.152.286,16.

### Cambios en `src/automation/analysis/control_banco.py`
**Enum `Categoria` (24 miembros)** — renombres y altas:
`otros_ingresos="1.4 Otros Ingresos"` (reemplaza al sin-uso `aporte_empresario`),
`haberes="2.1.1 Pago al Personal"` (era "2.1"), `haberes_erroneos="2.1.2 Haberes Erróneos"`,
`debitos_bancarios="2.7 Débitos Bancarios"`,
`cajas_chicas="2.8 Cajas Chicas"` (ex-fondos_permanentes; ver Fase D),
`traspasos_internos="2.9 Traspasos Internos (Netos)"`.

**`generate_banco_siif` — conditions dict:**
```python
"5123-1-1": Categoria.otros_ingresos.value,
"6121-1-1": Categoria.haberes_erroneos.value,
"4112-1-1": Categoria.cajas_chicas.value,
"4112-1-2": Categoria.cajas_chicas.value,
```
**`generate_banco_sscc`:**
```python
# conditions dict, además de los existentes:
"000": traspasos_internos, "057": otros_ingresos, "061": haberes,
"206": recuperos, "208": recuperos, "031": debitos_bancarios,
"037": cajas_chicas,
# Proveedores (033 publicidad y 032 no-"SEGURO*" incluidos, ver Fase D):
df["cod_imputacion"].isin(["023", "052", "033"])
| ((cod == "032") & (~concepto.fillna("").str.startswith("SEGURO")))
# 032 restante -> seguros (los "SEGURO*" se reasignan después a 2.4.2):
df["cod_imputacion"] == "032"
# al final:
(cod == "035") & concepto.fillna("").str.upper().str.contains("SUELDO") -> haberes
(cod == "043") & (cta_cte == "130832-07") -> factureros_epam
```
Orden de reglas SSCC: conditions → contratistas → proveedores+032 → mutual →
"SEGURO*"→2.4.2 → 005 por cta → 035-SUELDO → 043-cta07.


### Cambios en `src/pages/controles/control_banco/control_cruzado.py`
- Nueva función `_resumen_anual(df)`: agrupa la vista del cruce por
  `["ejercicio", "clase"]` (o `["clase"]` si no hay ejercicio), suma
  `siif_importe`/`sscc_importe` y **recalcula** `diferencia = siif - sscc`.
- Nuevo `st.radio` "Vista" (`key=f"{REPORTE}_vista"`): **Detalle** (como antes,
  `key=f"{REPORTE}_df_control_banco_cruzado"`) o **Resumen anual por clase**
  (`key=f"{REPORTE}_df_anual"`, `first_cols=["ejercicio","clase"]`). La barra de
  filtros (incluido "Mes hasta") sigue aplicando en ambas vistas. La franja de
  subtotales reutiliza `_render_subtotales_banco_cruzado` (mismas columnas).

### Validación (script temporal ya eliminado; lógica: aplicar deltas sobre siif_db/sscc_db y recomparar)
**DIF (SIIF−SSCC) 2026 antes → después:**
```
2.3.1 Honorarios Func.    +47.103.302 →      +582.561  ✅ espejo cerrado
2.4.1 Honorarios EPAM     -48.033.644 →    -1.512.903  ✅
2.2.2 Proveedores        +185.917.920 →   -33.149.858  ✅
2.2.3 Retenciones         +39.144.585 →   +33.246.822  ✔
NO Categorizado            -4.328.282 →            -0  ✅
2.1.1 Pago al Personal     +82.637.287 →   +90.978.435 ⚠ (movió 8,34M; ver pendientes)
Totales conservados (Δ≈0)  ✅
```
Nuevas clases (dif. de un solo lado, ahora visibles): 2.7.1 −95,6M · 2.7.2 −42,8M ·
2.7.3 −69,1M · 2.8 −11,6M · 1.4 −8,8M · 2.1.2 −1,84M · 2.9 +25 mil.
> **⚠ Fase D superscribe esta tabla** (2.7.2/2.7.3 eliminadas; ver Fase D).

### Identificación de publicidad/seguros/débitos en SIIF → NEGATIVA (con evidencia)
Probado: importe bruto, neto, fecha, `libramiento↔nro_original` (0 intersección) y CUIT.
- Pagos publicidad (DELVAUX EDUARDO RAFAEL / RIO PARANA TV SRL / ACOSTA GERARDO DANIEL,
  22/01: bruto 400.000/968.000/500.000) y seguros (SAN CRISTOBAL / SANCOR): **no existen
  individualmente en `siif_db`** (0 filas; solo 2 filas en todo el libro el 22/01).
- El SIIF registra **lotes CAP multi-proveedor por corrida**; `auxiliar_1` del lote no es
  el pagador (30632351514 aparece en honorarios, contratistas y haberes).
- **Ruta futura validada a nivel de datos:** cruzar cada lote SIIF ↔ corrida SGF por
  `(cta_cte, fecha ±2 días, bruto/retenciones)` y dividir el lote según composición SGF.
  Para **débitos bancarios** falta el **rcocc31 completo** (el libro filtrado no contiene
  ninguna cuenta de gastos bancarios: 0 cuentas con COMIS/BANCO/SEGURO/PUBLIC).

---

## Fase C — Robustez ante el despertar del servidor (IMPLEMENTADO ✅)

**Problema observado en runtime** (log del botón "Actualizar"):
```
✅ Snapshot Banco SIIF ejercicio 2026: {...added 12759...}
❌ Error en compute_control_cruzado, ejercicio 2026: El servidor está despertando. Reintente en unos segundos...
```
Koyeb duerme la instancia; el control encadena ~30 GET + 2 POST grandes de
corrido y un **HTTP 503** dentro de la ventana de reactivación abortaba
`compute_control_cruzado` entero (snapshot SIIF ya persistido, SSCC/cruzado no).

**Solución** en `src/services/api_client.py`:
- Helper `_request_retrying(http_method, *args, **kwargs)`: reintenta hasta
  `_REINTENTOS_MAX = 4` con backoff exponencial (`_REINTENTO_BACKOFF_S = 3.0`
  → esperas 3s/6s/12s, 21s de tolerancia) ante `_ESTADOS_TRANSITORIOS =
  {502, 503, 504}` y `_EXCEPCIONES_TRANSITORIAS = (ConnectError, ConnectTimeout)`
  (seguro incluso en POST: la request nunca llegó a la app).
- **NO** reintenta `ReadTimeout` ni 5xx reales: se propaga el error original
  (AGENTS.md §3) y los call sites mantienen sus mensajes (`_handle_response`
  sigue traduciendo el 503 final a "El servidor está despertando...").
- Los 8 call sites envueltos: `fetch_data`, `fetch_json`, `fetch_excel_stream`,
  `export_to_sheet`, `post_request`, `put_request`, `patch_request`,
  `delete_request`. (`auth_service` queda fuera de alcance: el login es manual.)
- Logging por consola en estilo del resto: `⏳ Respuesta transitoria (HTTP 503);
  reintento 1/3 en 3s...`

**Tests nuevos:** `tests/test_api_client_retry.py` (8 tests puros con
`httpx`/`time.sleep` mockeados): recuperación tras 503, agotamiento con mensaje
"despertando", 502/504, no-reintento de 500/ReadTimeout, ConnectError
(reintento y agotamiento), y POST con 503.

---

## Fase D — Reorganización de categorías (IMPLEMENTADO ✅)

Reordenamiento pedido sobre la Fase B:
1. **`2.7.2 Publicidad` → `2.2.2 Pago a Proveedores`** y **`2.7.3 Seguros` →
   `2.2.2`**: SSCC 033 volvió a la cláusula de proveedores y 032 sin
   concepto "SEGURO*" volvió a su cláusula original (con `fillna("")` para
   determinismo); se **eliminaron** los miembros `publicidad` y `seguros`
   del enum y el bloque `032 → seguros`. Los `032 "SEGURO*"` siguen yéndose
   a **2.4.2** (sin cambios).
2. **`2.7.1 Débitos Bancarios` → `2.7 Débitos Bancarios`** (solo el valor).
3. **`2.8 Fondos Permanentes / Caja Chica` → `2.8 Cajas Chicas`**; miembro
   del enum renombrado `fondos_permanentes` → `cajas_chicas` (refs: SIIF
   4112-1-1/1-2 y SSCC 037).

**Validación 2026 (pandas sobre el libro; totales SIIF/SSCC conservados):**
```
2.2.2 Pago a Proveedores     +185,917,920 (original) → +78,718,801
2.7 Débitos Bancarios                     (nueva) → +95,614,586
2.8 Cajas Chicas                          (nueva) → +11,584,533 (SSCC; SIIF neto 0)
2.7.2 / 2.7.3                           eliminadas (0 filas) ✓
sin cambios: 2.3.1 +582,561 · 2.4.1 −1,512,903 · 2.2.3 +33,246,822 · NO Cat 0
```
Nota: respecto del estado intermedio de la Fase B (2.2.2 = −33,1M), el
retorno de 033+032 a 2.2.2 lleva su DIF a **+78,7M**.

---

## Pendientes / próximos pasos
1. **Recomputar snapshots** (botón "Actualizar" → `compute_control_cruzado` o modal "Omitir")
   contra el backend: hasta entonces la UI muestra literales viejos de clase.
   **Sin git add/commit** (AGENTS.md §5 requiere autorización expícita).
2. Hoja `Matriz Control` del Excel: literales manuales ("Pago Contratistas"…) a revisar.
3. **2.1.1 sube 82,6M → 91,0M**: ART sueldos (−5,9M) y judiciales-haberes (−2,4M) pasaron
   desde NO Cat/2.2.3; clasificación semánticamente correcta pero verificar si el SIIF los
   tiene batcheados en 2122-1-2.
4. **2.2.1 (+349M)** sin tocar: concentrado en cta 130832-13 (+535,7M anual, offset por
   cta 03 y años); requiere detalle **2025** (no está en el libro; SSCC sí está en
   `2025-bancoINVICO.csv`, SIIF en el snapshot `CONTROL_BANCO_SIIF`) y cruce de
   certificaciones (rcg01_uejp / PA6).
5. Fase futura: cruce lote-SIIF↔SGF (script) y rcocc31 completo para comisiones.
6. Opcional (Fase A): `playwright install chromium` para reintentar el repro del bug de
   Streamlit 1.55 con `_repro/` (archivos previos eliminados).

## Comandos de verificación
```powershell
ruff check src/automation/analysis/control_banco.py src/pages/controles/control_banco/control_cruzado.py
python -m pytest -q          # 43 passed
python -m py_compile src\automation\analysis\control_banco.py src\pages\controles\control_banco\control_cruzado.py
python -c "from src.automation.analysis.control_banco import Categoria; print(' | '.join(c.value for c in Categoria))"
```
Para re-validar reglas: leer `siif_db`/`sscc_db` del Excel, aplicar los deltas de este
resumen (rename 2.1→2.1.1 + mapas por `cod_imputacion`/`cta_contable`), agrupar por
`clase` y comparar totales antes/después (conservación de totales SIIF/SSCC).
