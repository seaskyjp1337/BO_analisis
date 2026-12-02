import bisect
import re
import sys
from datetime import datetime
from pathlib import Path
import pandas as pd
from nicegui import app, events, run, ui
from core.bo_processor import procesar_bo
from core.db_manager import (
    guardar_articulos_lote,
    guardar_fdp_en_catalogo,
    inicializar_bd,
    obtener_catalogo,
    obtener_departamentos,
)

# --- DETECCIÓN DE RUTAS (MODO DESARROLLO VS. .EXE EMPAQUETADO) ---
if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys._MEIPASS)
    APP_DATA_DIR = Path(sys.executable).resolve().parent
else:
    BASE_DIR = Path(__file__).resolve().parent
    APP_DATA_DIR = BASE_DIR

ASSETS_DIR = BASE_DIR / "assets"
ASSETS_DIR.mkdir(parents=True, exist_ok=True)

# --- INICIALIZACIÓN DE BD Y ARCHIVOS ESTÁTICOS ---
inicializar_bd()
app.add_static_files("/assets", str(ASSETS_DIR))

estado = {
    "df_lineas": pd.DataFrame(),
    "df_filtrado_bo": pd.DataFrame(),
    "df_filtrado_vend": pd.DataFrame(),
    "sin_asignar": pd.DataFrame(),
    "fechas_unicas": [],
    "fecha_ini": None,
    "fecha_fin": None,
    "sincronizando_fecha": False,
}

# --- 1. FUNCIONES AUXILIARES ---
def formatear_euros(valor) -> str:
    if pd.isna(valor):
        return "0,00 €"
    return f"{float(valor):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".") + " €"

def formatear_entero(valor) -> str:
    if pd.isna(valor):
        return "0"
    return f"{int(valor):,}".replace(",", ".")

def extraer_fecha_ticket(ticket_str: str) -> str:
    m = re.search(r"(\d{4}-\d{2}-\d{2})", str(ticket_str))
    return pd.to_datetime(m.group(1)).strftime("%d/%m/%Y") if m else "-"

def parsear_fecha_usuario(texto: str):
    """Acepta formatos DD/MM/YYYY, DD-MM-YYYY o YYYY-MM-DD."""
    limpio = str(texto or "").strip()
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(limpio, fmt).date()
        except ValueError:
            continue
    return None

def actualizar_color_kpi(etiqueta: ui.label, valor: float, clase_positiva: str):
    """Cambia dinámicamente a rojo Flexoki negativo si el valor es menor que 0."""
    etiqueta.classes(remove=f"{clase_positiva} fx-neg")
    etiqueta.classes(add="fx-neg" if valor < 0 else clase_positiva)

def obtener_df_por_fecha() -> pd.DataFrame:
    df = estado["df_lineas"]
    if df.empty:
        return df
    f_ini = estado["fecha_ini"]
    f_fin = estado["fecha_fin"]
    if f_ini is None or f_fin is None or df["fecha"].isna().all():
        return df
    return df[df["fecha"].between(f_ini, f_fin)]

def actualizar_opciones_dpt():
    df = estado["df_lineas"]
    opciones = {"TODOS": "Todos los departamentos"}
    if not df.empty:
        unicos = df[["DPT", "NOMBRE_DPT"]].drop_duplicates().sort_values("DPT")
        opciones.update({int(r["DPT"]): f"{int(r['DPT'])} - {r['NOMBRE_DPT']}" for _, r in unicos.iterrows()})
    sel_dpt.options = opciones
    if sel_dpt.value not in opciones:
        sel_dpt.value = "TODOS"

# --- 2. CONTROL DE FILTRO DE FECHAS (SLIDER + INPUTS DE TEXTO) ---
def inicializar_controles_fecha():
    df = estado["df_lineas"]
    fechas = sorted(df["fecha"].dropna().unique().tolist()) if not df.empty else []
    estado["fechas_unicas"] = fechas

    estado["sincronizando_fecha"] = True
    try:
        if not fechas:
            estado["fecha_ini"] = None
            estado["fecha_fin"] = None
            in_fecha_ini.value = ""
            in_fecha_fin.value = ""
            in_fecha_ini.disable()
            in_fecha_fin.disable()
            slider_fechas.disable()
            return

        estado["fecha_ini"] = fechas[0]
        estado["fecha_fin"] = fechas[-1]
        in_fecha_ini.value = fechas[0].strftime("%d/%m/%Y")
        in_fecha_fin.value = fechas[-1].strftime("%d/%m/%Y")
        in_fecha_ini.enable()
        in_fecha_fin.enable()

        max_idx = max(len(fechas) - 1, 1)
        slider_fechas.props(f":min='0' :max='{max_idx}' :step='1'")
        slider_fechas.value = {"min": 0, "max": len(fechas) - 1}
        if len(fechas) > 1:
            slider_fechas.enable()
        else:
            slider_fechas.disable()
    finally:
        estado["sincronizando_fecha"] = False

def al_mover_slider_fechas(e):
    if estado["sincronizando_fecha"] or not estado["fechas_unicas"]:
        return

    fechas = estado["fechas_unicas"]
    val = e.value or {"min": 0, "max": len(fechas) - 1}
    idx_min = max(0, min(int(val.get("min", 0)), len(fechas) - 1))
    idx_max = max(idx_min, min(int(val.get("max", len(fechas) - 1)), len(fechas) - 1))

    estado["sincronizando_fecha"] = True
    try:
        estado["fecha_ini"] = fechas[idx_min]
        estado["fecha_fin"] = fechas[idx_max]
        in_fecha_ini.value = fechas[idx_min].strftime("%d/%m/%Y")
        in_fecha_fin.value = fechas[idx_max].strftime("%d/%m/%Y")
    finally:
        estado["sincronizando_fecha"] = False

    actualizar_vista()
    actualizar_vista_vendedores()

def al_escribir_fechas():
    if estado["sincronizando_fecha"] or not estado["fechas_unicas"]:
        return

    fechas = estado["fechas_unicas"]
    f_ini = parsear_fecha_usuario(in_fecha_ini.value)
    f_fin = parsear_fecha_usuario(in_fecha_fin.value)

    if f_ini is None or f_fin is None:
        ui.notify("Formato de fecha no válido (usa DD/MM/AAAA)", type="warning")
        in_fecha_ini.value = estado["fecha_ini"].strftime("%d/%m/%Y")
        in_fecha_fin.value = estado["fecha_fin"].strftime("%d/%m/%Y")
        return

    f_ini = max(fechas[0], min(f_ini, fechas[-1]))
    f_fin = max(fechas[0], min(f_fin, fechas[-1]))
    if f_ini > f_fin:
        f_ini, f_fin = f_fin, f_ini

    idx_min = bisect.bisect_left(fechas, f_ini)
    idx_min = min(idx_min, len(fechas) - 1)
    idx_max = bisect.bisect_right(fechas, f_fin) - 1
    idx_max = max(idx_min, min(idx_max, len(fechas) - 1))

    estado["sincronizando_fecha"] = True
    try:
        estado["fecha_ini"] = fechas[idx_min]
        estado["fecha_fin"] = fechas[idx_max]
        in_fecha_ini.value = fechas[idx_min].strftime("%d/%m/%Y")
        in_fecha_fin.value = fechas[idx_max].strftime("%d/%m/%Y")
        slider_fechas.value = {"min": idx_min, "max": idx_max}
    finally:
        estado["sincronizando_fecha"] = False

    actualizar_vista()
    actualizar_vista_vendedores()

def resetear_rango_fechas():
    fechas = estado["fechas_unicas"]
    if not fechas:
        return
    estado["sincronizando_fecha"] = True
    try:
        estado["fecha_ini"] = fechas[0]
        estado["fecha_fin"] = fechas[-1]
        in_fecha_ini.value = fechas[0].strftime("%d/%m/%Y")
        in_fecha_fin.value = fechas[-1].strftime("%d/%m/%Y")
        slider_fechas.value = {"min": 0, "max": len(fechas) - 1}
    finally:
        estado["sincronizando_fecha"] = False
    actualizar_vista()
    actualizar_vista_vendedores()

# --- 3. LÓGICA DE ANÁLISIS BO (CARGA BAJO DEMANDA) ---
def actualizar_vista():
    df = obtener_df_por_fecha()
    if df.empty:
        tabla.rows = []
        tabla.update()
        kpi_venta.text = "0,00 €"
        actualizar_color_kpi(kpi_venta, 0.0, "fx-pos")
        kpi_uds.text = "0"
        actualizar_color_kpi(kpi_uds, 0, "fx-accent")
        kpi_fdps.text = f"0 / {len(estado['sin_asignar'])}"
        return

    valor_dpt = str(sel_dpt.value or "TODOS").strip()
    df_f = df if valor_dpt == "TODOS" else df[df["DPT"].astype(str) == valor_dpt]

    texto = str(buscador.value or "").strip().lower()
    if texto:
        mask = (
            df_f["DPT"].astype(str).str.contains(texto, na=False)
            | df_f["NOMBRE_DPT"].str.lower().str.contains(texto, na=False)
            | df_f["FDP"].astype(str).str.contains(texto, na=False)
            | df_f["NOMBRE_FDP"].str.lower().str.contains(texto, na=False)
            | df_f["idArticulo"].str.lower().str.contains(texto, na=False)
            | df_f["nombreArticulo"].str.lower().str.contains(texto, na=False)
        )
        df_f = df_f[mask]

    estado["df_filtrado_bo"] = df_f

    if df_f.empty:
        tabla.rows = []
    else:
        grp = (
            df_f.groupby(["DPT", "NOMBRE_DPT"], as_index=False, sort=True)
            .agg(
                num_fdps=("FDP", "nunique"),
                operaciones=("ticket_unico", "nunique"),
                unidades=("unidades", "sum"),
                venta_bruta=("venta_bruta", "sum"),
            )
        )
        grp["operaciones_txt"] = grp["operaciones"].apply(formatear_entero)
        grp["unidades_txt"] = grp["unidades"].apply(formatear_entero)
        grp["venta_bruta_txt"] = grp["venta_bruta"].apply(formatear_euros)
        grp["fdps"] = [[] for _ in range(len(grp))]
        grp["_loaded"] = False
        tabla.rows = grp.to_dict("records")

    tabla.update()

    venta_total = float(df_f["venta_bruta"].sum()) if not df_f.empty else 0.0
    uds_total = int(df_f["unidades"].sum()) if not df_f.empty else 0
    kpi_venta.text = formatear_euros(venta_total)
    actualizar_color_kpi(kpi_venta, venta_total, "fx-pos")
    kpi_uds.text = formatear_entero(uds_total)
    actualizar_color_kpi(kpi_uds, uds_total, "fx-accent")
    fdps_activas = df_f["FDP"].nunique() if not df_f.empty else 0
    kpi_fdps.text = f"{fdps_activas} / {len(estado['sin_asignar'])}"

def expandir_departamento(dpt_cod: int):
    df_f = estado["df_filtrado_bo"]
    if df_f.empty:
        return

    for row in tabla.rows:
        if row["DPT"] == dpt_cod:
            if not row.get("_loaded"):
                sub = df_f[df_f["DPT"] == dpt_cod]
                grp_fdp = (
                    sub.groupby(["FDP", "NOMBRE_FDP"], as_index=False)
                    .agg(
                        num_articulos=("idArticulo", "nunique"),
                        operaciones=("ticket_unico", "nunique"),
                        unidades=("unidades", "sum"),
                        venta_bruta=("venta_bruta", "sum"),
                    )
                    .sort_values(by="venta_bruta", ascending=False)
                )
                grp_fdp["operaciones_txt"] = grp_fdp["operaciones"].apply(formatear_entero)
                grp_fdp["unidades_txt"] = grp_fdp["unidades"].apply(formatear_entero)
                grp_fdp["venta_bruta_txt"] = grp_fdp["venta_bruta"].apply(formatear_euros)
                grp_fdp["articulos"] = [[] for _ in range(len(grp_fdp))]
                grp_fdp["_open"] = False
                grp_fdp["_loaded"] = False
                row["fdps"] = grp_fdp.to_dict("records")
                row["_loaded"] = True
                tabla.update()
            break

def expandir_fdp(dpt_cod: int, fdp_cod: int):
    df_f = estado["df_filtrado_bo"]
    if df_f.empty:
        return

    for row in tabla.rows:
        if row["DPT"] == dpt_cod:
            for fdp_row in row.get("fdps", []):
                if fdp_row["FDP"] == fdp_cod:
                    fdp_row["_open"] = not fdp_row.get("_open", False)
                    if fdp_row["_open"] and not fdp_row.get("_loaded"):
                        sub = df_f[(df_f["DPT"] == dpt_cod) & (df_f["FDP"] == fdp_cod)]
                        grp_art = (
                            sub.groupby(["idArticulo", "nombreArticulo"], as_index=False)
                            .agg(
                                operaciones=("ticket_unico", "nunique"),
                                unidades=("unidades", "sum"),
                                venta_bruta=("venta_bruta", "sum"),
                            )
                            .sort_values(by="venta_bruta", ascending=False)
                        )
                        grp_art["operaciones_txt"] = grp_art["operaciones"].apply(formatear_entero)
                        grp_art["unidades_txt"] = grp_art["unidades"].apply(formatear_entero)
                        grp_art["venta_bruta_txt"] = grp_art["venta_bruta"].apply(formatear_euros)
                        fdp_row["articulos"] = grp_art.to_dict("records")
                        fdp_row["_loaded"] = True
                    tabla.update()
                    return

# --- 4. LÓGICA DE ANÁLISIS POR VENDEDOR ---
def actualizar_vista_vendedores():
    df_l = obtener_df_por_fecha()
    if df_l.empty:
        tabla_vendedores.rows = []
        tabla_vendedores.update()
        kpi_vend_activos.text = "0"
        kpi_vend_tickets.text = "0"
        kpi_vend_venta.text = "0,00 €"
        actualizar_color_kpi(kpi_vend_venta, 0.0, "fx-pos")
        kpi_vend_medio.text = "0,00 €"
        actualizar_color_kpi(kpi_vend_medio, 0.0, "fx-accent")
        return

    texto = str(buscador_vendedor.value or "").strip().lower()
    df_f = df_l
    if texto:
        mask = (
            df_l["idVendedor"].astype(str).str.contains(texto, na=False)
            | df_l["nombreVendedor"].str.lower().str.contains(texto, na=False)
            | df_l["ticket_unico"].str.lower().str.contains(texto, na=False)
        )
        df_f = df_l[mask]

    estado["df_filtrado_vend"] = df_f

    if df_f.empty:
        tabla_vendedores.rows = []
    else:
        grp = (
            df_f.groupby(["idVendedor", "nombreVendedor"], as_index=False)
            .agg(
                num_tickets=("ticket_unico", "nunique"),
                unidades=("unidades", "sum"),
                venta_bruta=("venta_bruta", "sum"),
            )
            .sort_values(by="venta_bruta", ascending=False)
        )
        grp["ticket_medio"] = (grp["venta_bruta"] / grp["num_tickets"].replace(0, 1)).round(2)
        grp["num_tickets_txt"] = grp["num_tickets"].apply(formatear_entero)
        grp["unidades_txt"] = grp["unidades"].apply(formatear_entero)
        grp["ticket_medio_txt"] = grp["ticket_medio"].apply(formatear_euros)
        grp["venta_bruta_txt"] = grp["venta_bruta"].apply(formatear_euros)
        grp["tickets"] = [[] for _ in range(len(grp))]
        grp["_loaded"] = False
        tabla_vendedores.rows = grp.to_dict("records")

    tabla_vendedores.update()

    total_tickets = df_f["ticket_unico"].nunique() if not df_f.empty else 0
    total_venta = float(df_f["venta_bruta"].sum()) if not df_f.empty else 0.0
    ticket_medio_global = total_venta / total_tickets if total_tickets else 0.0
    kpi_vend_activos.text = formatear_entero(df_f["idVendedor"].nunique() if not df_f.empty else 0)
    kpi_vend_tickets.text = formatear_entero(total_tickets)
    kpi_vend_venta.text = formatear_euros(total_venta)
    actualizar_color_kpi(kpi_vend_venta, total_venta, "fx-pos")
    kpi_vend_medio.text = formatear_euros(ticket_medio_global)
    actualizar_color_kpi(kpi_vend_medio, ticket_medio_global, "fx-accent")

def expandir_vendedor(id_vend: int):
    df_f = estado["df_filtrado_vend"]
    if df_f.empty:
        return

    for row in tabla_vendedores.rows:
        if row["idVendedor"] == id_vend:
            if not row.get("_loaded"):
                sub = df_f[df_f["idVendedor"] == id_vend]
                grp_t = (
                    sub.groupby("ticket_unico", as_index=False)
                    .agg(
                        num_articulos=("linea_id", "count"),
                        unidades=("unidades", "sum"),
                        venta_bruta=("venta_bruta", "sum"),
                    )
                    .sort_values(by="venta_bruta", ascending=False)
                )
                grp_t["fecha"] = grp_t["ticket_unico"].apply(extraer_fecha_ticket)
                grp_t["unidades_txt"] = grp_t["unidades"].apply(formatear_entero)
                grp_t["venta_bruta_txt"] = grp_t["venta_bruta"].apply(formatear_euros)
                row["tickets"] = grp_t.to_dict("records")
                row["_loaded"] = True
                tabla_vendedores.update()
            break

def abrir_detalle_ticket(ticket_id: str):
    df_l = estado["df_lineas"]
    if df_l.empty:
        return

    ticket_limpio = str(ticket_id).strip()
    df_ticket = df_l[df_l["ticket_unico"] == ticket_limpio].copy()
    if df_ticket.empty:
        ui.notify(f"No se encontraron líneas para el ticket {ticket_limpio}", type="warning")
        return

    primera = df_ticket.iloc[0]
    total_ticket = float(df_ticket["venta_bruta"].sum())
    uds_ticket = int(df_ticket["unidades"].sum())
    lbl_ticket_id.text = ticket_limpio
    lbl_ticket_fecha.text = extraer_fecha_ticket(ticket_limpio)
    lbl_ticket_vendedor.text = f"{primera['idVendedor']} - {primera['nombreVendedor']}"
    lbl_ticket_uds.text = formatear_entero(uds_ticket)
    actualizar_color_kpi(lbl_ticket_uds, uds_ticket, "fx-accent")
    lbl_ticket_total.text = formatear_euros(total_ticket)
    actualizar_color_kpi(lbl_ticket_total, total_ticket, "fx-pos")

    df_ticket["unidades_txt"] = df_ticket["unidades"].apply(formatear_entero)
    df_ticket["venta_bruta_txt"] = df_ticket["venta_bruta"].apply(formatear_euros)
    df_ticket["fdp_completo"] = df_ticket["FDP"].astype(str) + " - " + df_ticket["NOMBRE_FDP"].astype(str)

    tabla_ticket_detalle.rows = df_ticket.to_dict("records")
    tabla_ticket_detalle.update()

    tabs.set_value(tab_ticket)

def actualizar_visibilidad_tab_ticket(e=None):
    actual = e.value if e is not None else tabs.value
    # En NiceGUI e.value puede ser el objeto ui.tab o su nombre str ("Análisis Vendedor" / "Detalle Ticket")
    visible = actual in (tab_vendedor, tab_ticket, "Análisis Vendedor", "Detalle Ticket")
    if visible:
        tab_ticket.classes(remove="tab-ticket-oculta")
    else:
        tab_ticket.classes(add="tab-ticket-oculta")

# --- 5. GESTIÓN DE CATÁLOGO Y CARGA DE ARCHIVO ---
def al_escribir_dpt(e):
    texto = "".join(c for c in str(e.args or "") if c.isdigit())[:3]
    if texto:
        num_dpt = int(texto)
        sel_dpt.value = num_dpt if num_dpt in sel_dpt.options else texto
    else:
        sel_dpt.value = "TODOS"
    actualizar_vista()

def guardar_y_reclasificar(fdp: int, nom_fdp: str, dpt: int):
    nom_dpt = opciones_dpt[dpt].split(" - ", 1)[1]
    guardar_fdp_en_catalogo(fdp, nom_fdp, dpt, nom_dpt)
    tabla_cat.rows = obtener_catalogo().to_dict("records")

    df = estado["df_lineas"]
    if not df.empty:
        mask = df["FDP"] == fdp
        articulos_fdp = (
            df.loc[mask, ["idArticulo", "nombreArticulo", "FDP"]]
            .drop_duplicates(subset=["idArticulo"])
            .itertuples(index=False, name=None)
        )
        guardar_articulos_lote(list(articulos_fdp))

        df.loc[mask, ["DPT", "NOMBRE_DPT"]] = [dpt, nom_dpt]
        estado["sin_asignar"] = estado["sin_asignar"][estado["sin_asignar"]["FDP"] != fdp]
        actualizar_opciones_dpt()
        actualizar_vista()

    refrescar_pendientes_ui()
    ui.notify(f"FDP {fdp} asignada al DPT {dpt} ({nom_dpt})", type="positive")

def refrescar_pendientes_ui():
    contenedor_pendientes.clear()
    df_999 = estado["sin_asignar"]
    with contenedor_pendientes:
        if df_999.empty:
            ui.label("No hay FDPs pendientes de asignar del archivo actual.").classes("text-sm fx-muted")
            return

        ui.label(f"FDPs sin departamento detectadas en el archivo ({len(df_999)}):").classes(
            "text-base font-semibold fx-warn"
        )
        for _, row in df_999.iterrows():
            fdp_cod, fdp_nom = int(row["FDP"]), str(row["NOMBRE_FDP"])
            with ui.row().classes(
                "w-full items-center gap-3 fx-surface-row px-4 py-3 rounded-2xl shadow-sm transition-all duration-200"
            ):
                ui.badge(str(fdp_cod), color="amber").classes("text-black font-bold px-3 py-1 rounded-full")
                ui.label(fdp_nom).classes("flex-1 font-medium fx-text")
                sel_nuevo_dpt = (
                    ui.select(opciones_dpt, label="Seleccionar Departamento")
                    .props("rounded outlined dense")
                    .classes("w-72")
                )

                def asignar_rapido(f=fdp_cod, n=fdp_nom, selector=sel_nuevo_dpt):
                    if not selector.value:
                        ui.notify("Selecciona primero un departamento", type="warning")
                        return
                    guardar_y_reclasificar(f, n, int(selector.value))

                ui.button("Asignar", icon="check", on_click=asignar_rapido).props(
                    "rounded unelevated color=positive"
                ).classes("text-white font-bold px-4 shadow-sm")

async def cargar_bo(e: events.UploadEventArguments):
    datos = await e.file.read()
    df_lineas, df_999, rango_fechas = await run.io_bound(procesar_bo, datos, e.file.name)

    estado["df_lineas"] = df_lineas
    estado["sin_asignar"] = df_999

    sel_dpt.value = "TODOS"
    actualizar_opciones_dpt()
    inicializar_controles_fecha()

    lbl_archivo_activo.text = (
        f"Archivo activo: {e.file.name} ({rango_fechas} · {df_lineas['FDP'].nunique()} FDPs / {df_lineas['idArticulo'].nunique()} artículos)"
    )
    actualizar_vista()
    actualizar_vista_vendedores()
    refrescar_pendientes_ui()

    tabs.set_value(tab_analisis)
    ui.notify(
        f"""
        <div style="display: flex; align-items: center; gap: 12px;">
            <img src="/assets/jingdos.gif" style="height: 44px; width: auto; object-fit: contain; border-radius: 12px;" />
            <span>Cargado <strong>'{e.file.name}'</strong> correctamente</span>
        </div>
        """,
        type="positive",
        html=True,
        timeout=3500,
    )

def alta_fdp():
    if not in_fdp.value or not in_dpt.value:
        ui.notify("Indica código FDP y departamento", type="warning")
        return
    guardar_y_reclasificar(int(in_fdp.value), in_nom_fdp.value or "SIN DESCRIPCIÓN", int(in_dpt.value))

def contenedor_tab(extra_classes: str = "") -> ui.column:
    return ui.column().classes(f"w-full max-w-7xl mx-auto px-6 pb-8 pt-4 gap-5 {extra_classes}".strip())

# --- 6. INTERFAZ GRÁFICA (FLEXOKI RED + TEMA CLARO CORPORATIVO / OSCURO + DISEÑO SUAVE) ---
ui.add_head_html("""
<style>
    :root {
        --flexoki-red-50: #FFE1D5;
        --flexoki-red-100: #FFCABB;
        --flexoki-red-200: #F89A8A;
        --flexoki-red-300: #E8705F;
        --flexoki-red-400: #D14D41;
        --flexoki-red-500: #C03E35;
        --flexoki-red-600: #AF3029;
        --flexoki-red-700: #942822;
        --flexoki-red-800: #6C201C;
        --flexoki-red-900: #3E1715;

        /* Variables dinámicas Modo Claro (Blanco Corporativo + Acentos Flexoki) */
        --app-bg: #FFFFFF;
        --card-bg: #FFFCF0;
        --card-border: rgba(175, 48, 41, 0.22);
        --card-border-sky: rgba(36, 131, 123, 0.30);
        --card-shadow: 0 8px 22px -10px rgba(175, 48, 41, 0.12);
        --card-shadow-hover: 0 12px 26px -10px rgba(175, 48, 41, 0.22);
        --table-bg: #FFFCF0;
        --table-head-bg: rgba(255, 225, 213, 0.65);
        --table-border: rgba(16, 15, 15, 0.08);
        --row-hover: rgba(255, 225, 213, 0.55);
        --sub-panel-bg: rgba(255, 225, 213, 0.35);
        --sub-panel-inner: #F2F0E5;
        --input-bg: #FFFFFF;
        --pill-muted-bg: #E6E4D9;

        --fx-text: #100F0F;
        --fx-muted: #6F6E69;
        --fx-neg: #AF3029;
        --fx-accent: #C03E35;
        --fx-pos: #24837B;
        --fx-warn: #AD8301;
        --fx-info: #205EA6;
        --fx-badge-dpt-bg: rgba(175, 48, 41, 0.12);
        --fx-badge-dpt-fg: #AF3029;
        --fx-badge-fdp-bg: rgba(173, 131, 1, 0.15);
        --fx-badge-fdp-fg: #876500;
        --fx-badge-info-bg: rgba(32, 94, 166, 0.12);
        --fx-badge-info-fg: #205EA6;
    }

    body.body--dark {
        /* Variables dinámicas Modo Oscuro (Flexoki Black) */
        --app-bg: #100F0F;
        --card-bg: #1C1B1A;
        --card-border: rgba(148, 40, 34, 0.45);
        --card-border-sky: rgba(58, 169, 159, 0.30);
        --card-shadow: 0 8px 24px -10px rgba(0, 0, 0, 0.55);
        --card-shadow-hover: 0 12px 28px -10px rgba(175, 48, 41, 0.24);
        --table-bg: #1C1B1A;
        --table-head-bg: rgba(62, 23, 21, 0.45);
        --table-border: rgba(255, 255, 255, 0.06);
        --row-hover: rgba(62, 23, 21, 0.45);
        --sub-panel-bg: rgba(62, 23, 21, 0.25);
        --sub-panel-inner: #141313;
        --input-bg: #1C1B1A;
        --pill-muted-bg: #282726;

        --fx-text: #CECDC3;
        --fx-muted: #878580;
        --fx-neg: #D14D41;
        --fx-accent: #E8705F;
        --fx-pos: #3AA99F;
        --fx-warn: #D0A215;
        --fx-info: #4385BE;
        --fx-badge-dpt-bg: rgba(62, 23, 21, 0.85);
        --fx-badge-dpt-fg: #E8705F;
        --fx-badge-fdp-bg: rgba(208, 162, 21, 0.16);
        --fx-badge-fdp-fg: #ECCB60;
        --fx-badge-info-bg: rgba(67, 133, 190, 0.16);
        --fx-badge-info-fg: #66A0C8;
    }

    @font-face {
        font-family: 'Presto MM Text Pro';
        src: url('/assets/PrestoMMTextPro-Bold.otf') format('opentype');
        font-weight: bold;
        font-style: normal;
        font-display: swap;
    }
    body, .q-app, .q-table, .q-field, .q-btn, .q-tab {
        font-family: 'Presto MM Text Pro', sans-serif !important;
    }
    body, .q-layout, .q-page-container, .q-page {
        background: var(--app-bg) !important;
        color: var(--fx-text) !important;
    }
    .nicegui-content {
        padding: 0 !important;
    }

    /* Clases semánticas adaptables a Claro / Oscuro */
    .fx-text { color: var(--fx-text) !important; }
    .fx-muted { color: var(--fx-muted) !important; }
    .fx-neg { color: var(--fx-neg) !important; }
    .fx-accent { color: var(--fx-accent) !important; }
    .fx-pos { color: var(--fx-pos) !important; }
    .fx-warn { color: var(--fx-warn) !important; }
    .fx-info { color: var(--fx-info) !important; }

    .fx-card {
        background-color: var(--card-bg) !important;
        border: 1px solid var(--card-border) !important;
        border-radius: 22px !important;
        box-shadow: var(--card-shadow) !important;
        transition: transform 0.15s ease, border-color 0.15s ease, box-shadow 0.15s ease !important;
    }
    .fx-card:hover {
        transform: translateY(-2px);
        box-shadow: var(--card-shadow-hover) !important;
    }
    .fx-card-sky {
        border-color: var(--card-border-sky) !important;
    }
    .fx-surface-row {
        background-color: var(--card-bg) !important;
        border: 1px solid var(--card-border) !important;
    }
    .fx-pill-muted {
        background-color: var(--pill-muted-bg) !important;
        color: var(--fx-muted) !important;
    }
    .fx-row-hover:hover {
        background-color: var(--row-hover) !important;
    }
    .fx-subpanel {
        background-color: var(--sub-panel-bg) !important;
        border: 1px solid var(--card-border) !important;
    }
    .fx-subpanel-inner {
        background-color: var(--sub-panel-inner) !important;
        border: 1px solid var(--table-border) !important;
    }
    .fx-badge-dpt {
        background-color: var(--fx-badge-dpt-bg);
        color: var(--fx-badge-dpt-fg);
    }
    .fx-badge-fdp {
        background-color: var(--fx-badge-fdp-bg);
        color: var(--fx-badge-fdp-fg);
    }
    .fx-badge-info {
        background-color: var(--fx-badge-info-bg);
        color: var(--fx-badge-info-fg);
    }

    /* Tablas suaves */
    .q-table__container {
        border-radius: 22px !important;
        overflow: hidden !important;
        background-color: var(--table-bg) !important;
        border: 1px solid var(--table-border) !important;
        box-shadow: var(--card-shadow) !important;
    }
    .q-table thead tr {
        background-color: var(--table-head-bg) !important;
    }
    .q-table tbody td, .q-table thead th {
        border-color: var(--table-border) !important;
    }

    /* Inputs redondeados */
    .q-field--outlined .q-field__control {
        border-radius: 16px !important;
        background-color: var(--input-bg) !important;
    }

    /* Uploader ajustado exactamente al recuadro rojo y lista limpia al cargar */
    .q-uploader {
        border-radius: 22px !important;
        background-color: transparent !important;
        border: 1.5px dashed rgba(175, 48, 41, 0.5) !important;
        box-shadow: none !important;
        padding: 0 !important;
        min-height: 0 !important;
        overflow: hidden !important;
    }
    .q-uploader__header {
        border-radius: 20px !important;
        background: linear-gradient(135deg, #AF3029 0%, #942822 100%) !important;
        margin: 0 !important;
        padding: 10px 18px !important;
    }
    .q-uploader__list {
        background-color: transparent !important;
        min-height: 0 !important;
        padding: 10px 12px 12px 12px !important;
        display: flex !important;
        flex-direction: column !important;
        gap: 8px !important;
    }
    .q-uploader__list:empty {
        display: none !important;
        padding: 0 !important;
    }
    .q-uploader__file {
        background-color: var(--pill-muted-bg) !important;
        color: var(--fx-text) !important;
        border: 1px solid var(--card-border) !important;
        border-left: 4px solid var(--fx-neg) !important;
        border-radius: 14px !important;
        padding: 8px 14px !important;
        min-height: 0 !important;
        box-shadow: none !important;
        margin: 0 !important;
    }
    .q-uploader__file-header {
        padding: 0 !important;
    }
    .q-uploader__title {
        font-size: 0.9rem !important;
        line-height: 1.25 !important;
    }
    .q-uploader__subtitle {
        font-size: 0.75rem !important;
        color: var(--fx-muted) !important;
        margin-top: 2px !important;
    }

    /* Pestañas estilo cápsula suave + despliegue lateral de Detalle Ticket */
    .pill-tabs {
        overflow: visible !important;
    }
    .pill-tabs .q-tabs__content {
        overflow: visible !important;
    }
    .pill-tabs .q-tab {
        border-radius: 9999px !important;
        min-height: 38px !important;
        padding: 0 15px !important;
        margin: 0 2px !important;
        overflow: hidden !important;
        max-width: 240px !important;
        opacity: 1 !important;
        transition:
            max-width 0.25s ease,
            padding 0.25s ease,
            margin 0.25s ease,
            opacity 0.2s ease,
            background-color 0.2s ease !important;
    }
    .pill-tabs .q-tab.tab-ticket-oculta {
        max-width: 0 !important;
        min-width: 0 !important;
        padding-left: 0 !important;
        padding-right: 0 !important;
        margin-left: 0 !important;
        margin-right: 0 !important;
        opacity: 0 !important;
        pointer-events: none !important;
    }
    .pill-tabs .q-tab:hover {
        background-color: rgba(255, 225, 213, 0.06) !important;
    }
    .pill-tabs .q-tab--active {
        background-color: rgba(255, 225, 213, 0.10) !important;
    }
    .pill-tabs .q-tab__indicator {
        width: 22px !important;
        height: 3px !important;
        border-radius: 9999px !important;
        margin: 0 auto !important;
        bottom: -6px !important;
        background-color: #FFE1D5 !important;
        opacity: 0 !important;
        transition: opacity 0.2s ease !important;
    }
    .pill-tabs .q-tab--active .q-tab__indicator {
        opacity: 0.95 !important;
    }
</style>
""")

modo_oscuro = ui.dark_mode(value=True)
ui.colors(primary="#AF3029", negative="#D14D41", positive="#24837B")

def alternar_tema():
    modo_oscuro.toggle()
    btn_tema.props(f"icon={'light_mode' if modo_oscuro.value else 'dark_mode'}")
    btn_tema.tooltip("Cambiar a tema claro" if modo_oscuro.value else "Cambiar a tema oscuro")

with ui.header().classes("bg-transparent px-6 pt-4 pb-2 shadow-none"):
    with ui.row().classes(
        "w-full max-w-7xl mx-auto items-center justify-between rounded-full bg-gradient-to-r from-[#AF3029] via-[#942822] to-[#6C201C] border border-[#E8705F]/30 px-6 py-2.5 shadow-xl"
    ):
        with ui.row().classes("items-center gap-4 no-wrap"):
            logo_path = ASSETS_DIR / "MM_logo_white.svg"
            if logo_path.exists():
                ui.html(logo_path.read_text(encoding="utf-8")).classes("w-40 [&>svg]:w-full [&>svg]:h-auto block")
            ui.separator().props("vertical color=white").classes("h-7 opacity-30")
            ui.label("Análisis BO DPT × FDP").classes("text-xl md:text-2xl font-bold text-[#FFE1D5] tracking-tight")

        with ui.row().classes("items-center gap-2 no-wrap"):
            with ui.tabs().classes("text-[#FFE1D5] pill-tabs") as tabs:
                tab_inicio = ui.tab("Inicio", icon="home")
                tab_analisis = ui.tab("Análisis BO", icon="analytics")
                tab_vendedor = ui.tab("Análisis Vendedor", icon="badge")
                tab_ticket = ui.tab("Detalle Ticket", icon="receipt_long").classes("tab-ticket-oculta")
                tab_catalogo = ui.tab("Lista FDPs", icon="storage")

            btn_tema = (
                ui.button(icon="light_mode", on_click=alternar_tema)
                .props("flat round dense")
                .classes("text-[#FFE1D5] bg-white/10 hover:bg-white/20 p-2 ml-1")
            )
            btn_tema.tooltip("Cambiar a tema claro")

with ui.tab_panels(tabs, value=tab_inicio).classes("w-full bg-transparent"):
    # PESTAÑA 1: INICIO
    with ui.tab_panel(tab_inicio).classes("p-0"):
        with contenedor_tab("items-center justify-center py-10"):
            with ui.card().classes("w-full max-w-3xl fx-card rounded-3xl p-10 gap-5 items-center"):
                ui.label("Cargar informe de BackOffice").classes("text-2xl font-bold fx-text")
                ui.label(
                    "Arrastra o selecciona el archivo BO (.csv, .xlsx o .xls) para procesar las ventas por departamento, FDP, artículo y vendedor."
                ).classes("text-sm fx-muted text-center max-w-xl")

                ui.upload(
                    on_upload=cargar_bo,
                    auto_upload=True,
                    label="Arrastra o selecciona archivo BO (.csv / .xlsx / .xls)",
                ).props("flat").classes("w-full")

                lbl_archivo_activo = ui.label("Ningún archivo cargado todavía.").classes(
                    "text-xs fx-pill-muted px-4 py-1.5 rounded-full mt-1"
                )

    # PESTAÑA 2: ANÁLISIS BO
    with ui.tab_panel(tab_analisis).classes("p-0"):
        with contenedor_tab():
            with ui.row().classes("w-full flex-wrap gap-4 items-stretch"):
                # TARJETA INTERACTIVA DE PERIODO
                with ui.card().classes(
                    "flex-1 min-w-[340px] fx-card fx-card-sky rounded-2xl px-5 py-3.5 gap-2 justify-between"
                ):
                    with ui.row().classes("w-full items-center justify-between"):
                        ui.label("Periodo de ventas").classes("text-base font-bold fx-text text-left")
                        ui.button(
                            icon="restart_alt",
                            on_click=resetear_rango_fechas,
                        ).props("flat dense round size=sm color=teal").tooltip("Restaurar rango completo")

                    with ui.row().classes("w-full items-center gap-2.5 no-wrap"):
                        in_fecha_ini = (
                            ui.input(placeholder="DD/MM/AAAA")
                            .props("dense outlined rounded input-class='text-base font-bold text-center'")
                            .classes("flex-1")
                            .on("keydown.enter", al_escribir_fechas)
                            .on("blur", al_escribir_fechas)
                        )
                        ui.label("→").classes("fx-muted font-bold text-lg")
                        in_fecha_fin = (
                            ui.input(placeholder="DD/MM/AAAA")
                            .props("dense outlined rounded input-class='text-base font-bold text-center'")
                            .classes("flex-1")
                            .on("keydown.enter", al_escribir_fechas)
                            .on("blur", al_escribir_fechas)
                        )

                    slider_fechas = (
                        ui.range(min=0, max=1, value={"min": 0, "max": 1}, on_change=al_mover_slider_fechas)
                        .props("color=teal dense")
                        .classes("w-full px-1")
                    )
                    in_fecha_ini.disable()
                    in_fecha_fin.disable()
                    slider_fechas.disable()

                # KPI VENTA BRUTA
                with ui.card().classes(
                    "w-fit flex-auto fx-card rounded-2xl px-7 py-4 flex flex-col items-center justify-center text-center gap-1.5"
                ):
                    ui.label("Venta Bruta Total").classes("text-lg font-bold fx-text text-center leading-tight whitespace-nowrap")
                    kpi_venta = ui.label("0,00 €").classes("text-center text-3xl font-bold fx-pos whitespace-nowrap")

                # KPI UNIDADES
                with ui.card().classes(
                    "w-fit flex-auto fx-card rounded-2xl px-7 py-4 flex flex-col items-center justify-center text-center gap-1.5"
                ):
                    ui.label("Unidades Vendidas").classes("text-lg font-bold fx-text text-center leading-tight whitespace-nowrap")
                    kpi_uds = ui.label("0").classes("text-center text-3xl font-bold fx-accent whitespace-nowrap")

                # KPI FDPs
                with ui.card().classes(
                    "w-fit flex-auto fx-card rounded-2xl px-7 py-4 flex flex-col items-center justify-center text-center gap-1.5"
                ):
                    ui.label("FDPs Activas / Sin DPT").classes("text-lg font-bold fx-text text-center leading-tight whitespace-nowrap")
                    kpi_fdps = ui.label("0 / 0").classes("text-center text-3xl font-bold fx-warn whitespace-nowrap")

            with ui.row().classes("w-full gap-4 items-center"):
                sel_dpt = (
                    ui.select(
                        options={"TODOS": "Todos los departamentos"},
                        value="TODOS",
                        label="Filtrar por DPT (máx. 3 cifras)",
                        with_input=True,
                        clearable=True,
                        on_change=lambda _: actualizar_vista(),
                    )
                    .props('outlined rounded maxlength="3" input-debounce="0"')
                    .on("input-value", al_escribir_dpt)
                    .classes("w-72")
                )
                buscador = ui.input(
                    placeholder="Buscar departamento, FDP o código/nombre de artículo...",
                    on_change=lambda _: actualizar_vista(),
                ).props("outlined rounded clearable debounce=350").classes("flex-1")

            columnas = [
                {"name": "expand", "label": "", "field": "expand", "align": "center", "style": "width: 48px"},
                {"name": "DPT", "label": "DPT", "field": "DPT", "sortable": True, "align": "left"},
                {"name": "NOMBRE_DPT", "label": "Departamento", "field": "NOMBRE_DPT", "sortable": True, "align": "left"},
                {"name": "num_fdps", "label": "FDPs", "field": "num_fdps", "sortable": True, "align": "right"},
                {"name": "operaciones", "label": "Tickets", "field": "operaciones", "sortable": True, "align": "right"},
                {"name": "unidades", "label": "Unidades", "field": "unidades", "sortable": True, "align": "right"},
                {"name": "venta_bruta", "label": "Venta Bruta (€)", "field": "venta_bruta", "sortable": True, "align": "right"},
            ]

            tabla = ui.table(columns=columnas, rows=[], row_key="DPT", pagination=25).classes("w-full")
            tabla.on("expand_dpt", lambda e: expandir_departamento(int(e.args)))
            tabla.on("expand_fdp", lambda e: expandir_fdp(int(e.args[0]), int(e.args[1])))

            tabla.add_slot(
                "body",
                """
                <q-tr
                    :props="props"
                    class="cursor-pointer transition-colors fx-row-hover"
                    @click="props.expand = !props.expand; if (props.expand) $parent.$emit('expand_dpt', props.row.DPT)"
                >
                    <q-td auto-width class="text-center">
                        <q-btn
                            size="sm"
                            style="color: var(--fx-neg)"
                            round
                            dense
                            flat
                            @click.stop="props.expand = !props.expand; if (props.expand) $parent.$emit('expand_dpt', props.row.DPT)"
                            :icon="props.expand ? 'expand_less' : 'expand_more'"
                        />
                    </q-td>
                    <q-td key="DPT" :props="props">
                        <span class="inline-block px-2.5 py-0.5 rounded-full fx-badge-dpt font-bold text-xs">
                            {{ props.row.DPT }}
                        </span>
                    </q-td>
                    <q-td key="NOMBRE_DPT" :props="props" class="font-bold fx-text">
                        {{ props.row.NOMBRE_DPT }}
                    </q-td>
                    <q-td key="num_fdps" :props="props" class="text-right fx-muted">
                        {{ props.row.num_fdps }}
                    </q-td>
                    <q-td key="operaciones" :props="props" class="text-right fx-text">
                        {{ props.row.operaciones_txt }}
                    </q-td>
                    <q-td key="unidades" :props="props" :class="['text-right', props.row.unidades < 0 ? 'fx-neg font-bold' : 'fx-text']">
                        {{ props.row.unidades_txt }}
                    </q-td>
                    <q-td key="venta_bruta" :props="props" :class="['text-right font-bold', props.row.venta_bruta < 0 ? 'fx-neg' : 'fx-pos']">
                        {{ props.row.venta_bruta_txt }}
                    </q-td>
                </q-tr>

                <q-tr v-show="props.expand" :props="props" class="bg-transparent">
                    <q-td colspan="100%" class="p-2">
                        <div class="mx-4 my-1 p-4 rounded-2xl fx-subpanel">
                            <div v-if="!props.row._loaded" class="text-xs fx-muted py-2">Cargando FDPs...</div>
                            <table v-else class="w-full text-sm border-collapse">
                                <thead>
                                    <tr class="text-xs fx-muted border-b border-black/10 dark:border-white/10">
                                        <th class="w-10 py-2"></th>
                                        <th class="text-left py-2 px-2 w-24">FDP</th>
                                        <th class="text-left py-2 px-2">Nombre FDP</th>
                                        <th class="text-right py-2 px-2 w-24">Artículos</th>
                                        <th class="text-right py-2 px-2 w-28">Tickets</th>
                                        <th class="text-right py-2 px-2 w-28">Unidades</th>
                                        <th class="text-right py-2 px-2 w-36">Venta Bruta (€)</th>
                                    </tr>
                                </thead>
                                <tbody>
                                    <template v-for="fdp in props.row.fdps" :key="fdp.FDP">
                                        <tr
                                            class="border-b border-black/5 dark:border-white/5 cursor-pointer transition-colors fx-row-hover"
                                            @click="$parent.$emit('expand_fdp', [props.row.DPT, fdp.FDP])"
                                        >
                                            <td class="py-2 text-center">
                                                <q-btn
                                                    size="xs"
                                                    style="color: var(--fx-warn)"
                                                    round
                                                    dense
                                                    flat
                                                    @click.stop="$parent.$emit('expand_fdp', [props.row.DPT, fdp.FDP])"
                                                    :icon="fdp._open ? 'expand_less' : 'expand_more'"
                                                />
                                            </td>
                                            <td class="py-2 px-2">
                                                <span class="inline-block px-2.5 py-0.5 rounded-full fx-badge-fdp font-bold text-xs">
                                                    {{ fdp.FDP }}
                                                </span>
                                            </td>
                                            <td class="py-2 px-2 fx-text">{{ fdp.NOMBRE_FDP }}</td>
                                            <td class="py-2 px-2 text-right fx-muted">{{ fdp.num_articulos }}</td>
                                            <td class="py-2 px-2 text-right fx-text">{{ fdp.operaciones_txt }}</td>
                                            <td :class="['py-2 px-2 text-right', fdp.unidades < 0 ? 'fx-neg font-bold' : 'fx-text']">{{ fdp.unidades_txt }}</td>
                                            <td :class="['py-2 px-2 text-right font-bold', fdp.venta_bruta < 0 ? 'fx-neg' : 'fx-pos']">{{ fdp.venta_bruta_txt }}</td>
                                        </tr>

                                        <tr v-if="fdp._open">
                                            <td colspan="7" class="p-2">
                                                <div class="mx-4 my-1 p-3 rounded-xl fx-subpanel-inner">
                                                    <table class="w-full text-xs border-collapse">
                                                        <thead>
                                                            <tr class="fx-muted border-b border-black/10 dark:border-white/10">
                                                                <th class="text-left py-1.5 px-2 w-28">Artículo</th>
                                                                <th class="text-left py-1.5 px-2">Descripción Artículo</th>
                                                                <th class="text-right py-1.5 px-2 w-24">Tickets</th>
                                                                <th class="text-right py-1.5 px-2 w-24">Unidades</th>
                                                                <th class="text-right py-1.5 px-2 w-32">Venta Bruta (€)</th>
                                                            </tr>
                                                        </thead>
                                                        <tbody>
                                                            <tr
                                                                v-for="art in fdp.articulos"
                                                                :key="art.idArticulo"
                                                                class="border-b border-black/5 dark:border-white/5 last:border-0 fx-row-hover"
                                                            >
                                                                <td class="py-1.5 px-2 font-bold fx-info">{{ art.idArticulo }}</td>
                                                                <td class="py-1.5 px-2 fx-text">{{ art.nombreArticulo }}</td>
                                                                <td class="py-1.5 px-2 text-right fx-text">{{ art.operaciones_txt }}</td>
                                                                <td :class="['py-1.5 px-2 text-right', art.unidades < 0 ? 'fx-neg font-bold' : 'fx-text']">{{ art.unidades_txt }}</td>
                                                                <td :class="['py-1.5 px-2 text-right font-bold', art.venta_bruta < 0 ? 'fx-neg' : 'fx-pos']">{{ art.venta_bruta_txt }}</td>
                                                            </tr>
                                                        </tbody>
                                                    </table>
                                                </div>
                                            </td>
                                        </tr>
                                    </template>
                                </tbody>
                            </table>
                        </div>
                    </q-td>
                </q-tr>
                """,
            )

    # PESTAÑA 3: ANÁLISIS POR VENDEDOR
    with ui.tab_panel(tab_vendedor).classes("p-0"):
        with contenedor_tab():
            with ui.row().classes("w-full grid grid-cols-1 md:grid-cols-4 gap-4 items-stretch"):
                with ui.card().classes(
                    "h-full fx-card rounded-2xl p-5 flex flex-col items-center justify-center text-center gap-1.5"
                ):
                    ui.label("Vendedores Activos").classes("w-full text-lg font-bold fx-text text-center leading-tight")
                    kpi_vend_activos = ui.label("0").classes("w-full text-center text-3xl font-bold fx-info")
                with ui.card().classes(
                    "h-full fx-card rounded-2xl p-5 flex flex-col items-center justify-center text-center gap-1.5"
                ):
                    ui.label("Tickets Generados").classes("w-full text-lg font-bold fx-text text-center leading-tight")
                    kpi_vend_tickets = ui.label("0").classes("w-full text-center text-3xl font-bold fx-warn")
                with ui.card().classes(
                    "h-full fx-card rounded-2xl p-5 flex flex-col items-center justify-center text-center gap-1.5"
                ):
                    ui.label("Venta Total Vendedores").classes("w-full text-lg font-bold fx-text text-center leading-tight")
                    kpi_vend_venta = ui.label("0,00 €").classes("w-full text-center text-3xl font-bold fx-pos")
                with ui.card().classes(
                    "h-full fx-card rounded-2xl p-5 flex flex-col items-center justify-center text-center gap-1.5"
                ):
                    ui.label("Ticket Medio Global").classes("w-full text-lg font-bold fx-text text-center leading-tight")
                    kpi_vend_medio = ui.label("0,00 €").classes("w-full text-center text-3xl font-bold fx-accent")

            buscador_vendedor = ui.input(
                placeholder="Buscar por código de vendedor, nombre o Nº global de ticket...",
                on_change=lambda _: actualizar_vista_vendedores(),
            ).props("outlined rounded clearable debounce=350").classes("w-full")

            cols_vendedores = [
                {"name": "expand", "label": "", "field": "expand", "align": "center", "style": "width: 48px"},
                {"name": "idVendedor", "label": "Nº Vendedor", "field": "idVendedor", "sortable": True, "align": "left"},
                {"name": "nombreVendedor", "label": "Vendedor", "field": "nombreVendedor", "sortable": True, "align": "left"},
                {"name": "num_tickets", "label": "Tickets", "field": "num_tickets", "sortable": True, "align": "right"},
                {"name": "unidades", "label": "Unidades", "field": "unidades", "sortable": True, "align": "right"},
                {"name": "ticket_medio", "label": "Ticket Medio (€)", "field": "ticket_medio", "sortable": True, "align": "right"},
                {"name": "venta_bruta", "label": "Venta Total (€)", "field": "venta_bruta", "sortable": True, "align": "right"},
            ]

            tabla_vendedores = ui.table(
                columns=cols_vendedores,
                rows=[],
                row_key="idVendedor",
                pagination=25,
            ).classes("w-full")

            tabla_vendedores.on("expand_vend", lambda e: expandir_vendedor(int(e.args)))
            tabla_vendedores.on("ver_ticket", lambda e: abrir_detalle_ticket(e.args))

            tabla_vendedores.add_slot(
                "body",
                """
                <q-tr
                    :props="props"
                    class="cursor-pointer transition-colors fx-row-hover"
                    @click="props.expand = !props.expand; if (props.expand) $parent.$emit('expand_vend', props.row.idVendedor)"
                >
                    <q-td auto-width class="text-center">
                        <q-btn
                            size="sm"
                            style="color: var(--fx-neg)"
                            round
                            dense
                            flat
                            @click.stop="props.expand = !props.expand; if (props.expand) $parent.$emit('expand_vend', props.row.idVendedor)"
                            :icon="props.expand ? 'expand_less' : 'expand_more'"
                        />
                    </q-td>
                    <q-td key="idVendedor" :props="props">
                        <span class="inline-block px-2.5 py-0.5 rounded-full fx-badge-info font-bold text-xs">
                            {{ props.row.idVendedor }}
                        </span>
                    </q-td>
                    <q-td key="nombreVendedor" :props="props" class="font-bold fx-text">
                        {{ props.row.nombreVendedor }}
                    </q-td>
                    <q-td key="num_tickets" :props="props" class="text-right fx-warn font-bold">
                        {{ props.row.num_tickets_txt }}
                    </q-td>
                    <q-td key="unidades" :props="props" :class="['text-right', props.row.unidades < 0 ? 'fx-neg font-bold' : 'fx-text']">
                        {{ props.row.unidades_txt }}
                    </q-td>
                    <q-td key="ticket_medio" :props="props" :class="['text-right', props.row.ticket_medio < 0 ? 'fx-neg font-bold' : 'fx-muted']">
                        {{ props.row.ticket_medio_txt }}
                    </q-td>
                    <q-td key="venta_bruta" :props="props" :class="['text-right font-bold', props.row.venta_bruta < 0 ? 'fx-neg' : 'fx-pos']">
                        {{ props.row.venta_bruta_txt }}
                    </q-td>
                </q-tr>

                <q-tr v-show="props.expand" :props="props" class="bg-transparent">
                    <q-td colspan="100%" class="p-2">
                        <div class="mx-6 my-1 p-4 rounded-2xl fx-subpanel-inner max-h-96 overflow-y-auto">
                            <div v-if="!props.row._loaded" class="text-xs fx-muted py-2">Cargando tickets...</div>
                            <table v-else class="w-full text-sm border-collapse">
                                <thead>
                                    <tr class="text-xs fx-muted border-b border-black/10 dark:border-white/10">
                                        <th class="text-left py-2 px-2">Nº Global Ticket (clic para ver desglose)</th>
                                        <th class="text-left py-2 px-2 w-32">Fecha</th>
                                        <th class="text-right py-2 px-2 w-28">Artículos</th>
                                        <th class="text-right py-2 px-2 w-28">Unidades</th>
                                        <th class="text-right py-2 px-2 w-36">Total Ticket (€)</th>
                                    </tr>
                                </thead>
                                <tbody>
                                    <tr
                                        v-for="t in props.row.tickets"
                                        :key="t.ticket_unico"
                                        class="border-b border-black/5 dark:border-white/5 last:border-0 fx-row-hover"
                                    >
                                        <td class="py-2 px-2">
                                            <a
                                                href="javascript:void(0)"
                                                @click.stop="$parent.$emit('ver_ticket', t.ticket_unico)"
                                                class="inline-block px-2.5 py-0.5 rounded-full fx-badge-info font-mono text-xs transition-opacity hover:opacity-80"
                                            >
                                                {{ t.ticket_unico }}
                                            </a>
                                        </td>
                                        <td class="py-2 px-2 fx-text">{{ t.fecha }}</td>
                                        <td class="py-2 px-2 text-right fx-text">{{ t.num_articulos }}</td>
                                        <td :class="['py-2 px-2 text-right', t.unidades < 0 ? 'fx-neg font-bold' : 'fx-text']">{{ t.unidades_txt }}</td>
                                        <td :class="['py-2 px-2 text-right font-bold', t.venta_bruta < 0 ? 'fx-neg' : 'fx-pos']">{{ t.venta_bruta_txt }}</td>
                                    </tr>
                                </tbody>
                            </table>
                        </div>
                    </q-td>
                </q-tr>
                """,
            )

    # PESTAÑA 4: DETALLE DE TICKET INDIVIDUAL (DESPLEGABLE JUNTO A ANÁLISIS VENDEDOR)
    with ui.tab_panel(tab_ticket).classes("p-0"):
        with contenedor_tab():
            with ui.row().classes("w-full items-center justify-between"):
                ui.label("Desglose de Ticket").classes("text-2xl font-bold fx-text")
                ui.button(
                    "Volver a Vendedores",
                    icon="arrow_back",
                    on_click=lambda: tabs.set_value(tab_vendedor),
                ).props("rounded outline color=primary").classes("px-4")

            with ui.row().classes("w-full flex-wrap gap-4 items-stretch"):
                # Nº Global (Único)
                with ui.card().classes(
                    "w-fit flex-auto fx-card fx-card-sky rounded-2xl px-7 py-4 flex flex-col items-center justify-center text-center gap-1.5"
                ):
                    ui.label("Nº Global (Único)").classes("text-lg font-bold fx-text text-center leading-tight whitespace-nowrap")
                    lbl_ticket_id = ui.label("Selecciona un ticket desde Análisis Vendedor").classes(
                        "text-center text-lg font-mono font-bold fx-info whitespace-nowrap"
                    )

                # Fecha / Vendedor
                with ui.card().classes(
                    "w-fit flex-auto fx-card rounded-2xl px-7 py-4 flex flex-col items-center justify-center text-center gap-1"
                ):
                    ui.label("Fecha / Vendedor").classes("text-lg font-bold fx-text text-center leading-tight whitespace-nowrap")
                    lbl_ticket_fecha = ui.label("-").classes("text-center text-2xl font-bold fx-warn whitespace-nowrap")
                    lbl_ticket_vendedor = ui.label("-").classes("text-center text-sm font-medium fx-info whitespace-nowrap")

                # Unidades (Ctd)
                with ui.card().classes(
                    "w-fit flex-auto fx-card rounded-2xl px-7 py-4 flex flex-col items-center justify-center text-center gap-1.5"
                ):
                    ui.label("Unidades (Ctd)").classes("text-lg font-bold fx-text text-center leading-tight whitespace-nowrap")
                    lbl_ticket_uds = ui.label("0").classes("text-center text-3xl font-bold fx-accent whitespace-nowrap")

                # Total Ticket (VK-Brutto)
                with ui.card().classes(
                    "w-fit flex-auto fx-card rounded-2xl px-7 py-4 flex flex-col items-center justify-center text-center gap-1.5"
                ):
                    ui.label("Total Ticket (VK-Brutto)").classes("text-lg font-bold fx-text text-center leading-tight whitespace-nowrap")
                    lbl_ticket_total = ui.label("0,00 €").classes("text-center text-3xl font-bold fx-pos whitespace-nowrap")

            cols_ticket = [
                {"name": "idArticulo", "label": "idArticulo", "field": "idArticulo", "sortable": True, "align": "left"},
                {"name": "nombreArticulo", "label": "Descripción Artículo", "field": "nombreArticulo", "sortable": True, "align": "left"},
                {"name": "fdp_completo", "label": "FDP", "field": "fdp_completo", "sortable": True, "align": "left"},
                {"name": "unidades", "label": "Ctd", "field": "unidades", "sortable": True, "align": "right"},
                {"name": "venta_bruta", "label": "VK-Brutto (€)", "field": "venta_bruta", "sortable": True, "align": "right"},
            ]

            tabla_ticket_detalle = ui.table(
                columns=cols_ticket,
                rows=[],
                row_key="linea_id",
                pagination=25,
            ).classes("w-full")

            tabla_ticket_detalle.add_slot(
                "body-cell-idArticulo",
                '<q-td key="idArticulo" :props="props"><span class="inline-block px-2.5 py-0.5 rounded-full fx-badge-info font-bold text-xs">{{ props.row.idArticulo }}</span></q-td>',
            )
            tabla_ticket_detalle.add_slot(
                "body-cell-unidades",
                '<q-td key="unidades" :props="props" :class="[\'text-right\', props.row.unidades < 0 ? \'fx-neg font-bold\' : \'fx-text\']">{{ props.row.unidades_txt }}</q-td>',
            )
            tabla_ticket_detalle.add_slot(
                "body-cell-venta_bruta",
                '<q-td key="venta_bruta" :props="props" :class="[\'text-right font-bold\', props.row.venta_bruta < 0 ? \'fx-neg\' : \'fx-pos\']">{{ props.row.venta_bruta_txt }}</q-td>',
            )

    # PESTAÑA 5: CATÁLOGO MAESTRO
    with ui.tab_panel(tab_catalogo).classes("p-0"):
        with contenedor_tab():
            opciones_dpt = {d["dpt"]: f"{d['dpt']} - {d['nombre_dpt']}" for d in obtener_departamentos()}

            contenedor_pendientes = ui.column().classes("w-full gap-2.5 mb-2")
            refrescar_pendientes_ui()

            with ui.card().classes("w-full fx-card rounded-2xl p-5 gap-3"):
                ui.label("Alta o edición manual en la base de datos SQLite").classes("text-lg font-semibold fx-text")
                with ui.row().classes("w-full gap-3 items-center"):
                    in_fdp = ui.number("Código FDP", format="%.0f").props("outlined rounded dense").classes("w-36")
                    in_nom_fdp = ui.input("Nombre FDP").props("outlined rounded dense").classes("flex-1")
                    in_dpt = ui.select(opciones_dpt, label="Departamento").props("outlined rounded dense").classes("w-72")
                    ui.button("Guardar en BD", icon="save", on_click=alta_fdp).props("rounded unelevated color=primary").classes("px-5")

            cols_cat = [
                {"name": "dpt", "label": "DPT", "field": "dpt", "sortable": True, "align": "left"},
                {"name": "nombre_dpt", "label": "Departamento", "field": "nombre_dpt", "sortable": True, "align": "left"},
                {"name": "fdp", "label": "FDP", "field": "fdp", "sortable": True, "align": "left"},
                {"name": "nombre_fdp", "label": "Nombre FDP", "field": "nombre_fdp", "sortable": True, "align": "left"},
            ]
            tabla_cat = ui.table(
                columns=cols_cat,
                rows=obtener_catalogo().to_dict("records"),
                row_key="fdp",
                pagination=20,
            ).classes("w-full")

tabs.on_value_change(actualizar_visibilidad_tab_ticket)

@app.on_shutdown
def al_cerrar_app():
    estado["df_lineas"] = pd.DataFrame()
    estado["df_filtrado_bo"] = pd.DataFrame()
    estado["df_filtrado_vend"] = pd.DataFrame()

if __name__ in {"__main__", "__mp_main__"}:
    try:
        ui.run(
            title="Analizador DPT × FDP",
            native=True,
            reload=False,
            window_size=(1320, 860),
            reconnect_timeout=15.0,
        )
    except KeyboardInterrupt:
        pass