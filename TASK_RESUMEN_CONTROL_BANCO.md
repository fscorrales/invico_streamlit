# TASK: Control Banco Cruzado — Resumen de handoff

> Repo: `D:\Datos INVICO\IT\invico_streamlit` · Python `.venv` · **Streamlit 1.55.0** · ruff · pytest (73 tests)
> Fecha: 02-03/12/2026 · Estado: **Fases B–J implementadas** (B/C commiteadas en v2.42.0/v2.42.1)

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
`otros_ingresos="1.4 Otros Ingresos"` (reemplaza al sin-uso `aporte_empresario`) — *⚠ superscripto por la Fase G: 1.4 = Aporte Empresario; Otros Ingresos → 1.9*,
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

## Fase E — Desagregación de débitos bancarios del SIIF (IMPLEMENTADO ✅)

Los débitos bancarios (partida 355 SIIF) impactan en el libro del banco en
**2111-1-1** y quedaban dentro de `2.2.2 Pago a Proveedores`. Ahora se
desagregan a **`2.7 Débitos Bancarios`** cruzando contra los registros del
control Débitos Bancarios (`src/automation/analysis/control_debitos_bancarios.py`):

- **Fetch on-demand** vía helper `_fetch_debitos_bancarios_siif(ejercicio)`:
  `GET /siif/gtoRpa03g?limit=0&ejercicio=X` + filtro `partida == "355"` en
  cliente — los **mismos registros** que computa `generate_siif_debitos`
  en el back (expone `nro_comprobante`, `importe` y `partida`).
  ⚠ **Corrección tras error en runtime**: `GET /control/controlDebitosBancarios/generate`
  **no sirve** para esto: devuelve el cruce AGREGADO por mes/cta_cte
  (`cta_cte, debitosscc, diferencia, ejecutado_siif, ejercicio, mes`),
  sin `nro_comprobante`/`importe`. Tampoco hace falta el join
  `/siif/gtoRpa03g/joinedWithRcg01Uejp` (aporta `cta_cte`/`importe_total`,
  que este cruce no usa). Sin registros o sin columna `partida`:
  `print` de aviso / `APIResponseError` (los 2111-1-1 quedan en 2.2.2).
- **Helpers puros** en `control_banco.py` (testables sin red):
  - `_normalizar_nro_comprobante(v)`: `"00058/26" → "58"`, `"58" → "58"`,
    `58.0 → "58"`, `"00000" → "0"` — resuelve `nro_original` (sin leading
    zeros) vs `nro_comprobante` (formato `"00000/00"`).
  - `_desagregar_debitos_bancarios(df, debitos_df)`: doble clave
    **(nro normalizado, |importe| a 2 decimales)** + `cta_contable ==
    "2111-1-1"`; aplica **después** de las reglas de factureros (último
    manda); `debitos_df` vacío ⇒ sin cambios; columnas faltantes ⇒
    `APIResponseError` ruidoso (§3 AGENTS.md).
- **Tests**: `tests/test_control_banco_debitos.py` (14 tests: formatos de
  nro, casos borde vacío/esquema, doble clave con abs/decimales, otras
  cuentas/clases intactas, y fetch/filtro de `partida`).
- **Sanity con datos reales del libro**: 6/6 filas sintéticas `2111-1-1`
  → 2.7 (incluye `nro_original` float `58.0`); desalinear un importe en
  0,01 deja de matchear.
- **Impacto real**: no medible offline (los registros vienen del backend);
  al recomputar: 2.2.2 baja y la columna SIIF de 2.7 deja de ser 0.

---

## Fase F — Cajas chicas vía rfondos04 FAP (IMPLEMENTADO ✅)

Regla **ajustada con feedback del usuario**: dentro de **`4112-1-1`** (pata
DÉBITO: su imp = −saldo es negativo, calzando con el signo del 037 del
SSCC), solo los `nro_original` iguales al `nro_fondo` de las aperturas de
caja chica (**rfondos04, `tipoComprobante=FAP`, SIN fondo permanente**)
van a **`2.8 Cajas Chicas`**; el resto —incluida la pata `4112-1-2` y los
demás asientos de fondos permanentes— queda en **`2.2.2 Pago a Proveedores`**.
La exclusión del fondo permanente usa `_es_fondo_permanente(glosa)`:
`"FONDO PERM" in glosa.upper()` — **misma regla exacta** del back de
`control_otros_gastos` (``generate_siif_gastos`` agrega FAP "sin el fondo
permanente").

- `conditions` map (SIIF): `4112-1-1` y `4112-1-2` → **`proveedores`**
  (antes ambos iban a `cajas_chicas`; el comentario lo documenta).
- Helper `_fetch_aperturas_caja_chica_siif(ejercicio)`:
  `GET /siif/rfondos04?limit=0&ejercicio=X&tipoComprobante=FAP` (param
  camelCase según OpenAPI) **+ re-filtro client-side** por
  `tipo_comprobante == "FAP"` (si el back no aplicara el filtro entrarían
  PA3/REV y sus nros colisionarían) **+ exclusión del fondo permanente**
  por glosa (`_es_fondo_permanente`). Columnas `tipo_comprobante`/`glosa`
  ausentes ⇒ `APIResponseError`; vacío ⇒ `print` de aviso y todo queda en
  2.2.2.
- Helper `_marcar_cajas_chicas_siif(df, fap_df)`: máscara
  `cta == "4112-1-1" & normalizar(nro_original) ∈ {normalizar(nro_fondo)}`
  → `2.8`. Reutiliza `_normalizar_nro_comprobante` (tolera `"00073"`,
  `73.0`, `"73"`); `nro_fondo` NaN descartado; sin nros ⇒ sin cambios.
- Se aplica en `generate_banco_siif` después del bloque de débitos.

**Estructura real del libro (2026)** — verificada antes de implementar:
102 filas FPG por pata (`4112-1-1` D / `4112-1-2` C) con los **mismos 9
`nro_original`**: 27, 58, 67, 68, 72, 73, 74, 157, 572. El nro **27
concentra 1,79B** (fondo permanente grande → queda en 2.2.2); el resto
suma ≈17,6M (escala de caja chica).

**Sanity con datos reales** (FAP sintético = {73, 74, 572}): 7/204 filas
4112 → 2.8, **solo `4112-1-1`**, imp **−2.530.692** (negativo ✓, signo
coherente con SSCC 037 −11,6M), formats OK, total SIIF conservado.

**Tests**: `tests/test_control_banco_cajas_chicas.py` (**14 tests**:
params del fetch + re-filtro FAP + exclusión FONDO PERM, columna
faltante, `_es_fondo_permanente` parametrizado ×6, marcado 4112-1-1,
nro numérico, fap vacío, fap sin nro_fondo).

**Resuelto con el feedback del usuario** (reemplaza la observación de
signo anterior): se adoptó `4112-1-1` (pata débito, imp negativo) y la
exclusión del fondo permanente por glosa. La pata `4112-1-2` de los
fondos FAP queda en 2.2.2 (no se pidió moverla).

---

## Fase G — Aporte Empresario como categoría 1.4 (IMPLEMENTADO ✅)

Cambio pedido: en vez de **netear** el Aporte Empresario (bloque
`if netear_aporte_empreario:` que duplicaba las filas en FSC con signo
invertido, dejándolo en 0 en todos los granos), ahora queda **visible**:

- Enum: nuevo `aporte_empresario = "1.4 Aporte Empresario"` y
  `otros_ingresos` renombrado a **`"1.9 Otros Ingresos"`** (el SSCC 057
  sigue mapeando a `otros_ingresos`: solo cambia el literal).
- Se **eliminó** el bloque de neteo **y** el parámetro
  `netear_aporte_empreario` de `generate_banco_siif` (único caller era
  `compute_control_cruzado`, que no lo pasaba).
- Reglas nuevas en `generate_banco_siif`:
  - conditions: `5123-1-1` → `1.4` (pata ingreso);
  - `np.where`: `2122-1-2 & auxiliar_1 == "337"` → `1.4` (pata gastos).
    La regla de haberes ya excluía el 337 y las de embargo/mutual/seguro
    usan otros auxiliares → sin conflicto; y el 337 **no** termina en
    2.2.3 Retenciones.

**Sanity 2026** (reconstruyendo el estado sin neteo: 596 copias FSC
retiradas del `siif_db`):
```
1.4 pata ingreso (5123-1-1)     296 filas   +233.102.014,42
1.4 pata gastos  (2122/337)     300 filas   -232.297.811,46
1.4 TOTAL                                   +    804.202,96  (neto ≈ 0)
TOTAL SIIF: con neteo -2.773.828.105,05 → sin neteo -2.773.023.902,09
```
Las dos patas se reflejan dentro de 1.4 (por eso el neto ≈ 0 — que era
justamente lo que escondía el neteo); a nivel de fila/cta_cte/mes el
cruce ahora muestra los montos reales y el residual +804.203 queda como
diferencia real de la clase.

---

## Fase H — Haberes erróneos (aux 310) directo a 2.1.2 (IMPLEMENTADO ✅)

Mismo patrón que la Fase G: en vez de netear la devolución de haberes
erróneos (bloque `if netear_dev_haberes_erroneos:` que creaba 2 copias
FSC: una en `6121-1-1` y una girada en `2122-1-2`, dejando el original en
0 dentro de Haberes), el código **310 va directo a `2.1.2 Haberes Erróneos`**:

- Se **eliminó** el bloque de neteo **y** el parámetro
  `netear_dev_haberes_erroneos` de `generate_banco_siif` (único caller:
  `compute_control_cruzado`, no lo pasaba).
- Regla nueva: `np.where(2122-1-2 & auxiliar_1 == "310" → 2.1.2)`
  colocada **después** de la regla de haberes (el aux 310, al no empezar
  con "1", caía en 2.1.1) y sin conflicto con embargo/mutual/seguro
  (otros auxiliares).
- Comentario del conditions `6121-1-1` actualizado: si el libro trae esa
  cuenta, sigue mapeando a 2.1.2.

**Sanity 2026 (conservación exacta):**
```
copias FSC retiradas: 10  (12.366 → 12.356 filas)
2.1.2 viejo (copias 6121-1-1):   5 filas   -1.844.852,95
2.1.2 nuevo (originales 310):     5 filas   -1.844,95 → -1.844.852,95 (idéntico)
TOTAL SIIF viejo: -2.773.828.105,05 → nuevo: -2.773.828,105,05 (Δ 0,00)
```
A diferencia del Aporte Empresario (Fase G), este neteo **sí conservaba
el total**: original + copia girada se anulaban en Haberes y la copia en
6121 aportaba el monto a 2.1.2; al pasar el original a 2.1.2 sin copias,
clase y total quedan **idénticos** con 10 filas menos.

---

## Fase I — Eliminación del neteo de PA6 (IMPLEMENTADO ✅)

Cambio pedido: eliminar el bloque `if netear_pa6:` ("PA6 pagados y ya
regularizados") — el ajuste se hará **directamente en la contabilidad de
INVICO**, por lo que el neteo client-side sobra.

- Se **eliminaron**: el bloque, el parámetro `netear_pa6`,
  `columns_to_flip_sign` (quedó sin uso) y el **único GET a
  `rcg01_uejp`** de `generate_banco_siif` (1 request menos por recomputo).
- Los PAP quedan con la clase de su cuenta (conditions map).
- Queda un comentario en el código que explica el porqué (historia).

**⚠ Impacto medido en el libro actual (2026):** los FSC creados por este
neteo son **512 copias** (de 1.118 FSC: 596 aporte + 10 haberes + 512
PA6), todas dentro de **2.2.1 Contratistas**, neteando **+7.106.660.658,22**
de imp — los originales PAP suman **−7.106.660.658,22**:
```
2.2.1 SIIF: -43.880.761.490,95 → -50.987.422.149,17 (Δ −7.106.660.658,22)
TOTAL SIIF: -2.773.828.105,05  →  -9.880.488.763,27 (Δ −7.106.660.658,22)
```
Mientras no se aplique el ajuste contable en INVICO, el cruce mostrará
esos −7,1B extra en 2.2.1 (DIF ≈ −6,76B vs SSCC −44,23B); **después del
ajuste contable y la re-descarga de rcocc31**, recalcular con "Actualizar"
para verificar que los PAP regularizados ya no distorsionan la clase.

---

## Fase J — Asiento 16411 (PA6, auxiliar "null") — visibilidad (IMPLEMENTADO ✅)

**Síntoma**: el asiento 16411 (09/12/2026, `AJU`, D 1112-2-6 / C 1141-1-1
por 3.817.696.859,2) no impactaba en Control Banco, y ni siquiera aparecía
en el snapshot `siif_db`.

**Diagnóstico (cadena de 3 eslabones, verificado con simulación)**:
1. El renglón `1112-2-6` se descarta **por diseño** en
   `generate_banco_siif` (pasa con todos los asientos).
2. El renglón `1141-1-1` queda con `cta_cte = "null"` (auxiliar bancario
   literal) → sin match en `ctas_ctes` → **`cta_cte = NaN`** (el mapa no
   tiene ninguna fila "null": verificado en `ctas_ctes_cache`).
3. **Back**: el schema `ControlBancoSIIFDocument` de `POST
   /control/controlBanco/siif` marca **todos los campos `required` y los
   strings no-nullables** → el `cta_cte: null` (o `desc: null`) viola el
   modelo y el documento se descarta (mismo comportamiento documentado en
   `control_otros_gastos`). → ausencia en `siif_db`.
4. **Front**: aunque llegara, `compute_control_cruzado` agrupa con
   `groupby(..., cta_cte)` y pandas **`dropna=True` descarta las claves
   NaN en silencio** → la fila no llegaría al cruce.
   *No es por `AJU`*: solo APE/CIE se filtran por tipo.

**Fixes aplicados**:
- `1141-1-1` (PA6) → **`2.2.1 Pago a Contratistas`** en el conditions map.
- Nueva constante `CTA_SIN_MAPEAR = "SIN CTA/CTE"` + helper
  `_rellenar_nulos_snapshot(df)`: antes del POST, `cta_cte` nulo →
  sentinel y el resto de columnas `object` → `""` (payload siempre
  válido para Pydantic).
- **Fix 2** en `compute_control_cruzado`: `fillna(CTA_SIN_MAPEAR)` en
  `siif.cta_cte` **y** `sscc.cta_cte` ANTES del groupby (cinturón y
  tiradores: ninguna fila vuelve a desaparecer en silencio).

**Sanity final**: la fila 16411 queda en el cruce como
`2026 | 12/2026 | 09/12/2026 | 2.2.1 Pago a Contratistas | SIN CTA/CTE |
+3.817.696.859,2` y el POST no contiene nulos en columnas object.
El libro Excel (01–11/2026) no tiene filas `1141-1-1` ni nulos en
`cta_cte` → sin impacto en los números ya validados.

**Tests**: `tests/test_control_banco_nulos.py` (2: relleno de nulos +
groupby del cruce que conserva la fila).

**Pendiente del usuario**: si tras recomputar el asiento sigue sin
aparecer en `siif_db`, habría que revisar el handler del POST en el
backend (cómo valida/doc por documento), que no está en este repo.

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
5. Fase futura: cruce lote-SIIF↔SGF (script) para publicidad/seguros; los
   débitos bancarios ya se desagregan vía control partida 355 (Fase E).
6. Opcional (Fase A): `playwright install chromium` para reintentar el repro del bug de
   Streamlit 1.55 con `_repro/` (archivos previos eliminados).

## Comandos de verificación
```powershell
ruff check src/automation/analysis/control_banco.py src/pages/controles/control_banco/control_cruzado.py
python -m pytest -q          # 73 passed
python -m py_compile src\automation\analysis\control_banco.py src\pages\controles\control_banco\control_cruzado.py
python -c "from src.automation.analysis.control_banco import Categoria; print(' | '.join(c.value for c in Categoria))"
```
Para re-validar reglas: leer `siif_db`/`sscc_db` del Excel, aplicar los deltas de este
resumen (rename 2.1→2.1.1 + mapas por `cod_imputacion`/`cta_contable`), agrupar por
`clase` y comparar totales antes/después (conservación de totales SIIF/SSCC).
