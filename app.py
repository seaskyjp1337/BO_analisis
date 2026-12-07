import base64
import bisect
import json
import logging
import re
import sys
from datetime import datetime
from pathlib import Path
import pandas as pd
from nicegui import app, events, run, ui
from core.bo_processor import procesar_bo
from core.db_manager import (
    eliminar_vendedor_departamento,
    guardar_articulos_lote,
    guardar_departamento_catalogo,
    guardar_departamento_vendedor,
    guardar_fdp_en_catalogo,
    guardar_vendedor_departamento,
    inicializar_bd,
    obtener_catalogo,
    obtener_departamentos,
    obtener_departamentos_vendedor,
    obtener_reglas_attach,
    obtener_vendedor_departamento,
)

logger = logging.getLogger(__name__)

# --- RUTAS Y ARCHIVOS ESTÁTICOS ---
BASE_DIR = Path(sys._MEIPASS) if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
ASSETS_DIR = BASE_DIR / "assets"
ASSETS_DIR.mkdir(parents=True, exist_ok=True)
app.add_static_files("/assets", str(ASSETS_DIR))

inicializar_bd()

_RE_FECHA_TICKET = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_CACHE_FECHAS_TICKET: dict[str, str] = {}

estado = {
    "df_lineas": pd.DataFrame(),
    "df_fecha": pd.DataFrame(),
    "df_filtrado_bo": pd.DataFrame(),
    "df_filtrado_vend": pd.DataFrame(),
    "indices_tickets": {},
    "indices_vendedores": {},
    "tickets_vendedor_cache": {},
    "sin_asignar": pd.DataFrame(),
    "fechas_unicas": [],
    "fecha_ini": None,
    "fecha_fin": None,
    "sincronizando_fecha": False,
    "catalogo_cargado": False,
    "mostrar_tabla_vendedores": False,
    "ticket_activo": None,
    "tab_ticket_visible": False,
    "gestion_vend_abierta": False,
    "tab_gestion_vend_visible": False,
    "gestion_dpt_abierta": False,
    "tab_gestion_dpt_visible": False,
    "otros_vend_expandido": True,
    "saps_eliminados": set(),
}

# --- 1. FORMATEO Y HELPERS DE DATOS ---
def formatear_euros(valor) -> str:
    if pd.isna(valor):
        return "0,00 €"
    return f"{float(valor):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".") + " €"

def formatear_entero(valor) -> str:
    return "0" if pd.isna(valor) else f"{int(valor):,}".replace(",", ".")

def formatear_pct(valor: float) -> str:
    return f"{float(valor):,.1f}%".replace(".", ",")

def extraer_fecha_ticket(ticket_str: str) -> str:
    s = str(ticket_str)
    cached = _CACHE_FECHAS_TICKET.get(s)
    if cached is not None:
        return cached
    m = _RE_FECHA_TICKET.search(s)
    res = f"{m.group(3)}/{m.group(2)}/{m.group(1)}" if m else "-"
    _CACHE_FECHAS_TICKET[s] = res
    return res

def parsear_fecha_usuario(texto: str):
    limpio = str(texto or "").strip()
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(limpio, fmt).date()
        except ValueError:
            continue
    return None

def actualizar_color_kpi(etiqueta: ui.label, valor: float, clase_positiva: str):
    etiqueta.classes(remove=f"{clase_positiva} fx-neg", add="fx-neg" if valor < 0 else clase_positiva)

def actualizar_color_attach_kpi(etiqueta: ui.label, pct: float, umbral_verde: float, umbral_amarillo: float):
    if pct >= umbral_verde:
        clase = "fx-pos"
    elif pct >= umbral_amarillo:
        clase = "fx-warn"
    else:
        clase = "fx-neg"
    etiqueta.classes(remove="fx-pos fx-warn fx-neg fx-muted", add=clase)

def obtener_logo_svg_watermark_data_url(es_oscuro: bool) -> str:
    """Lee el logo SVG de assets y lo prepara como data URL para incrustarlo en el canvas."""
    candidatos = (
        ["MM_logo_white.svg", "MM_logo_red.svg", "MM_logo_black.svg"]
        if es_oscuro
        else ["MM_logo_red.svg", "MM_logo_black.svg", "MM_logo_white.svg"]
    )
    svg_path = next((ASSETS_DIR / nombre for nombre in candidatos if (ASSETS_DIR / nombre).exists()), None)
    if svg_path is None:
        svg_path = next(ASSETS_DIR.glob("*.svg"), None)
    if svg_path is None:
        return ""

    svg_texto = svg_path.read_text(encoding="utf-8")
    if not es_oscuro and svg_path.name == "MM_logo_white.svg":
        svg_texto = re.sub(r"#(?:fff|ffffff)\b", "#111111", svg_texto, flags=re.IGNORECASE)
        svg_texto = re.sub(r'fill="white"', 'fill="#111111"', svg_texto, flags=re.IGNORECASE)

    b64 = base64.b64encode(svg_texto.encode("utf-8")).decode("ascii")
    return f"data:image/svg+xml;base64,{b64}"

def _recalcular_df_fecha():
    df = estado["df_lineas"]
    f_ini, f_fin = estado["fecha_ini"], estado["fecha_fin"]
    if df.empty or f_ini is None or f_fin is None or df["fecha"].isna().all():
        estado["df_fecha"] = df
    else:
        estado["df_fecha"] = df[df["fecha"].between(f_ini, f_fin)]

def _preparar_tabla(
    df: pd.DataFrame,
    claves: list[str],
    aggs: dict,
    ordenar_por: str | None = None,
    ascendente: bool = True,
) -> pd.DataFrame:
    """Agrupa, ordena y añade columnas formateadas para las tablas de la interfaz."""
    grp = df.groupby(claves, as_index=False, sort=(ordenar_por is None)).agg(**aggs)
    if ordenar_por:
        grp = grp.sort_values(by=ordenar_por, ascending=ascendente)

    for col in ("operaciones", "num_tickets", "unidades"):
        if col in grp.columns:
            grp[f"{col}_txt"] = [formatear_entero(v) for v in grp[col].tolist()]
    for col in ("venta_bruta", "ticket_medio"):
        if col in grp.columns:
            grp[f"{col}_txt"] = [formatear_euros(v) for v in grp[col].tolist()]
    return grp

def actualizar_opciones_dpt():
    df = estado["df_lineas"]
    opciones = {"TODOS": "Todos los departamentos"}
    if not df.empty:
        unicos = df[["DPT", "NOMBRE_DPT"]].drop_duplicates().sort_values("DPT")
        opciones.update({int(r["DPT"]): f"{int(r['DPT'])} - {r['NOMBRE_DPT']}" for _, r in unicos.iterrows()})
    sel_dpt.options = opciones
    if sel_dpt.value not in opciones:
        sel_dpt.value = "TODOS"

def obtener_maestro_vendedores_activos_archivo() -> pd.DataFrame:
    """Devuelve del maestro SQLite únicamente los vendedores detectados en el archivo BO cargado (1 fila por idSAP)."""
    df_l = estado["df_lineas"]
    if df_l.empty:
        return pd.DataFrame(columns=["idSAP", "nombreVendedor", "departamento", "activo"])

    saps_archivo = set(df_l["idVendedor"].dropna().astype(int).unique().tolist())
    df_m = obtener_vendedor_departamento()
    if df_m.empty:
        return df_m

    return df_m[df_m["idSAP"].astype(int).isin(saps_archivo)].copy()

# --- 2. CONTROL DE FILTRO DE FECHAS ---
def _aplicar_rango_fechas(idx_min: int, idx_max: int, actualizar_slider: bool = True, refrescar: bool = True):
    fechas = estado["fechas_unicas"]
    if not fechas:
        return

    estado["sincronizando_fecha"] = True
    try:
        estado["fecha_ini"] = fechas[idx_min]
        estado["fecha_fin"] = fechas[idx_max]
        in_fecha_ini.value = fechas[idx_min].strftime("%d/%m/%Y")
        in_fecha_fin.value = fechas[idx_max].strftime("%d/%m/%Y")
        if actualizar_slider:
            slider_fechas.value = {"min": idx_min, "max": idx_max}
    finally:
        estado["sincronizando_fecha"] = False

    _recalcular_df_fecha()
    if refrescar:
        actualizar_vista()
        actualizar_vista_vendedores()

def inicializar_controles_fecha():
    df = estado["df_lineas"]
    fechas = sorted(df["fecha"].dropna().unique().tolist()) if not df.empty else []
    estado["fechas_unicas"] = fechas

    if not fechas:
        estado["fecha_ini"] = estado["fecha_fin"] = None
        in_fecha_ini.value = in_fecha_fin.value = ""
        in_fecha_ini.disable()
        in_fecha_fin.disable()
        slider_fechas.disable()
        _recalcular_df_fecha()
        return

    in_fecha_ini.enable()
    in_fecha_fin.enable()
    max_idx = len(fechas) - 1
    slider_fechas.props(f":min='0' :max='{max(max_idx, 1)}' :step='1'")
    if max_idx > 0:
        slider_fechas.enable()
    else:
        slider_fechas.disable()

    _aplicar_rango_fechas(0, max_idx, actualizar_slider=True, refrescar=False)

def al_mover_slider_fechas(e):
    if estado["sincronizando_fecha"] or not estado["fechas_unicas"]:
        return
    fechas = estado["fechas_unicas"]
    val = e.value or {"min": 0, "max": len(fechas) - 1}
    idx_min = max(0, min(int(val.get("min", 0)), len(fechas) - 1))
    idx_max = max(idx_min, min(int(val.get("max", len(fechas) - 1)), len(fechas) - 1))
    _aplicar_rango_fechas(idx_min, idx_max, actualizar_slider=False)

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

    idx_min = min(bisect.bisect_left(fechas, f_ini), len(fechas) - 1)
    idx_max = max(idx_min, min(bisect.bisect_right(fechas, f_fin) - 1, len(fechas) - 1))
    _aplicar_rango_fechas(idx_min, idx_max, actualizar_slider=True)

def resetear_rango_fechas():
    if estado["fechas_unicas"]:
        _aplicar_rango_fechas(0, len(estado["fechas_unicas"]) - 1, actualizar_slider=True)

# --- 3. LÓGICA DE ANÁLISIS BO ---
def actualizar_vista():
    df = estado["df_fecha"]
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
        grp = _preparar_tabla(
            df_f,
            ["DPT", "NOMBRE_DPT"],
            {
                "num_fdps": ("FDP", "nunique"),
                "operaciones": ("ticket_unico", "nunique"),
                "unidades": ("unidades", "sum"),
                "venta_bruta": ("venta_bruta", "sum"),
            },
        )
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
    kpi_fdps.text = f"{df_f['FDP'].nunique() if not df_f.empty else 0} / {len(estado['sin_asignar'])}"

def expandir_departamento(dpt_cod: int):
    df_f = estado["df_filtrado_bo"]
    if df_f.empty:
        return

    for row in tabla.rows:
        if row["DPT"] == dpt_cod:
            if not row.get("_loaded"):
                grp_fdp = _preparar_tabla(
                    df_f[df_f["DPT"] == dpt_cod],
                    ["FDP", "NOMBRE_FDP"],
                    {
                        "num_articulos": ("idArticulo", "nunique"),
                        "operaciones": ("ticket_unico", "nunique"),
                        "unidades": ("unidades", "sum"),
                        "venta_bruta": ("venta_bruta", "sum"),
                    },
                    ordenar_por="venta_bruta",
                    ascendente=False,
                )
                grp_fdp["articulos"] = [[] for _ in range(len(grp_fdp))]
                grp_fdp["_open"] = False
                grp_fdp["_loaded"] = False
                row["fdps"] = grp_fdp.to_dict("records")
                row["_loaded"] = True
                tabla.update()
            break

def _cargar_articulos_fdp(df_f: pd.DataFrame, dpt_cod: int, fdp_row: dict) -> None:
    if not fdp_row["_open"] or fdp_row.get("_loaded"):
        return
    grp_art = _preparar_tabla(
        df_f[(df_f["DPT"] == dpt_cod) & (df_f["FDP"] == fdp_row["FDP"])],
        ["idArticulo", "nombreArticulo"],
        {
            "operaciones": ("ticket_unico", "nunique"),
            "unidades": ("unidades", "sum"),
            "venta_bruta": ("venta_bruta", "sum"),
        },
        ordenar_por="venta_bruta",
        ascendente=False,
    )
    fdp_row["articulos"] = grp_art.to_dict("records")
    fdp_row["_loaded"] = True

def expandir_fdp(dpt_cod: int, fdp_cod: int):
    df_f = estado["df_filtrado_bo"]
    if df_f.empty:
        return

    row = next((r for r in tabla.rows if r["DPT"] == dpt_cod), None)
    if row is None:
        return

    fdp_row = next((f for f in row.get("fdps", []) if f["FDP"] == fdp_cod), None)
    if fdp_row is None:
        return

    fdp_row["_open"] = not fdp_row.get("_open", False)
    _cargar_articulos_fdp(df_f, dpt_cod, fdp_row)
    tabla.update()

# --- 4. LÓGICA DE ANÁLISIS POR VENDEDOR, ATTACH Y DETALLE TICKET ---
def calcular_base_attach_todos(
    df_fecha: pd.DataFrame,
    df_maestro: pd.DataFrame,
    reglas: dict[tuple[str, str], set[int]],
) -> list[dict]:
    """Precalcula las métricas de Attach (1 fila única por vendedor y su equipo asignado)."""
    if df_maestro.empty:
        return []

    if df_fecha.empty:
        ventas_map: dict[tuple[int, int], int] = {}
    else:
        grp = df_fecha.groupby(["idVendedor", "FDP"], as_index=False)["unidades"].sum()
        ventas_map = dict(
            zip(
                zip(grp["idVendedor"].astype(int), grp["FDP"].astype(int)),
                grp["unidades"].astype(int),
            )
        )

    def sumar_fdps(sap: int, kpi: str, tipo: str) -> int:
        fdps = reglas.get((kpi, tipo), set())
        return sum(ventas_map.get((sap, fdp), 0) for fdp in fdps)

    def calc_pct(servicios: int, hardware: int) -> float:
        return (servicios / hardware * 100.0) if hardware > 0 else 0.0

    filas = []
    for r in df_maestro.itertuples(index=False):
        sap = int(r.idSAP)
        dpt = str(r.departamento)
        nom = str(r.nombreVendedor)

        sp_uds = sumar_fdps(sap, "SMARTPHONE_PRO", "HARDWARE")
        tb_uds = sumar_fdps(sap, "TABLET_PRO", "HARDWARE")
        sw_uds = sumar_fdps(sap, "SMARTWATCH_PRO", "HARDWARE")
        ar_uds = sumar_fdps(sap, "ARRANQUES", "HARDWARE")

        sp_pro = sumar_fdps(sap, "SMARTPHONE_PRO", "SERVICIO")
        tb_pro = sumar_fdps(sap, "TABLET_PRO", "SERVICIO")
        sw_pro = sumar_fdps(sap, "SMARTWATCH_PRO", "SERVICIO")
        ar_srv = sumar_fdps(sap, "ARRANQUES", "SERVICIO")

        if dpt == "INFORMATICA":
            mc_uds = sumar_fdps(sap, "MCAFEE_INFO", "SERVICIO")
            mc_base = ar_uds + sp_uds + tb_uds
        else:
            mc_uds = sumar_fdps(sap, "MCAFEE", "SERVICIO")
            mc_base = sp_uds

        sp_pct = calc_pct(sp_pro, sp_uds)
        tb_pct = calc_pct(tb_pro, tb_uds)
        sw_pct = calc_pct(sw_pro, sw_uds)
        ar_pct = calc_pct(ar_srv, ar_uds)
        mc_pct = calc_pct(mc_uds, mc_base)

        filas.append({
            "row_uid": str(sap),
            "idSAP": sap,
            "nombreVendedor": nom,
            "nombreVendedor_lower": nom.lower(),
            "departamento": dpt,
            "departamento_lower": dpt.lower(),
            "sap_str": str(sap),
            "sp_uds": sp_uds, "sp_pro": sp_pro, "sp_pct": sp_pct, "sp_pct_txt": formatear_pct(sp_pct),
            "tb_uds": tb_uds, "tb_pro": tb_pro, "tb_pct": tb_pct, "tb_pct_txt": formatear_pct(tb_pct),
            "sw_uds": sw_uds, "sw_pro": sw_pro, "sw_pct": sw_pct, "sw_pct_txt": formatear_pct(sw_pct),
            "ar_uds": ar_uds, "ar_srv": ar_srv, "ar_pct": ar_pct, "ar_pct_txt": formatear_pct(ar_pct),
            "mc_base": mc_base, "mc_uds": mc_uds, "mc_pct": mc_pct, "mc_pct_txt": formatear_pct(mc_pct),
        })

    return filas

def alternar_tabla_vendedores():
    estado["mostrar_tabla_vendedores"] = not estado["mostrar_tabla_vendedores"]
    visible = estado["mostrar_tabla_vendedores"]
    tabla_vendedores.visible = visible
    btn_toggle_vendedores.text = (
        "Ocultar venta acumulada" if visible else "Venta acumulada por vendedor"
    )
    btn_toggle_vendedores.props(f"icon={'visibility_off' if visible else 'chevron_right'}")
    if visible:
        actualizar_vista_vendedores()

def actualizar_vista_vendedores():
    df_l = estado["df_fecha"]
    estado["tickets_vendedor_cache"].clear()
    recalcular_cache_attach()

    if df_l.empty:
        if tabla_vendedores.rows:
            tabla_vendedores.rows = []
            tabla_vendedores.update()
        kpi_vend_activos.text = "0"
        kpi_vend_tickets.text = "0"
        kpi_vend_venta.text = "0,00 €"
        actualizar_color_kpi(kpi_vend_venta, 0.0, "fx-pos")
        kpi_vend_medio.text = "0,00 €"
        actualizar_color_kpi(kpi_vend_medio, 0.0, "fx-accent")
        refrescar_tabla_attach()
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
    estado["indices_vendedores"] = df_f.groupby("idVendedor").indices if not df_f.empty else {}

    total_tickets = int(df_f["ticket_unico"].nunique()) if not df_f.empty else 0
    total_venta = float(df_f["venta_bruta"].sum()) if not df_f.empty else 0.0
    ticket_medio_global = total_venta / total_tickets if total_tickets else 0.0
    kpi_vend_activos.text = formatear_entero(df_f["idVendedor"].nunique() if not df_f.empty else 0)
    kpi_vend_tickets.text = formatear_entero(total_tickets)
    kpi_vend_venta.text = formatear_euros(total_venta)
    actualizar_color_kpi(kpi_vend_venta, total_venta, "fx-pos")
    kpi_vend_medio.text = formatear_euros(ticket_medio_global)
    actualizar_color_kpi(kpi_vend_medio, ticket_medio_global, "fx-accent")

    refrescar_tabla_attach()

    if not estado["mostrar_tabla_vendedores"]:
        return

    if df_f.empty:
        tabla_vendedores.rows = []
    else:
        grp = df_f.groupby(["idVendedor", "nombreVendedor"], as_index=False, sort=False).agg(
            num_tickets=("ticket_unico", "nunique"),
            unidades=("unidades", "sum"),
            venta_bruta=("venta_bruta", "sum"),
        )
        grp = grp.sort_values(by="venta_bruta", ascending=False)
        grp["ticket_medio"] = (grp["venta_bruta"] / grp["num_tickets"].replace(0, 1)).round(2)
        grp["num_tickets_txt"] = [formatear_entero(v) for v in grp["num_tickets"].tolist()]
        grp["unidades_txt"] = [formatear_entero(v) for v in grp["unidades"].tolist()]
        grp["ticket_medio_txt"] = [formatear_euros(v) for v in grp["ticket_medio"].tolist()]
        grp["venta_bruta_txt"] = [formatear_euros(v) for v in grp["venta_bruta"].tolist()]
        grp["tickets_visibles"] = [[] for _ in range(len(grp))]
        grp["total_tickets_vend"] = 0
        grp["_loaded"] = False
        tabla_vendedores.rows = grp.to_dict("records")

    tabla_vendedores.update()

def expandir_vendedor(id_vend: int):
    df_f = estado["df_filtrado_vend"]
    if df_f.empty:
        return

    for row in tabla_vendedores.rows:
        if row["idVendedor"] == id_vend:
            if not row.get("_loaded"):
                todos_tickets = estado["tickets_vendedor_cache"].get(id_vend)
                if todos_tickets is None:
                    idx_vend = estado["indices_vendedores"].get(id_vend)
                    df_vend = df_f.iloc[idx_vend] if idx_vend is not None else df_f[df_f["idVendedor"] == id_vend]

                    grp_t = _preparar_tabla(
                        df_vend,
                        ["ticket_unico"],
                        {
                            "num_articulos": ("linea_id", "count"),
                            "unidades": ("unidades", "sum"),
                            "venta_bruta": ("venta_bruta", "sum"),
                        },
                        ordenar_por="venta_bruta",
                        ascendente=False,
                    )
                    grp_t["fecha"] = [extraer_fecha_ticket(t) for t in grp_t["ticket_unico"].tolist()]
                    todos_tickets = grp_t[
                        ["ticket_unico", "fecha", "num_articulos", "unidades", "unidades_txt", "venta_bruta", "venta_bruta_txt"]
                    ].to_dict("records")
                    estado["tickets_vendedor_cache"][id_vend] = todos_tickets

                row["total_tickets_vend"] = len(todos_tickets)
                row["tickets_visibles"] = todos_tickets[:50]
                row["_loaded"] = True
                tabla_vendedores.update()
            break

def cargar_mas_tickets_vendedor(id_vend: int):
    todos_tickets = estado["tickets_vendedor_cache"].get(id_vend, [])
    if not todos_tickets:
        return
    for row in tabla_vendedores.rows:
        if row["idVendedor"] == id_vend:
            nuevo_limite = len(row.get("tickets_visibles", [])) + 100
            row["tickets_visibles"] = todos_tickets[:nuevo_limite]
            tabla_vendedores.update()
            break

def _establecer_visibilidad_tab_ticket(visible: bool):
    if estado["tab_ticket_visible"] == visible:
        return
    estado["tab_ticket_visible"] = visible
    if visible:
        tab_ticket.classes(remove="tab-ticket-oculta")
    else:
        tab_ticket.classes(add="tab-ticket-oculta")

def _establecer_visibilidad_tab_gestion_vend(visible: bool):
    if estado["tab_gestion_vend_visible"] == visible:
        return
    estado["tab_gestion_vend_visible"] = visible
    if visible:
        tab_gestion_vend.classes(remove="tab-gestion-oculta")
    else:
        tab_gestion_vend.classes(add="tab-gestion-oculta")

def _establecer_visibilidad_tab_gestion_dpt(visible: bool):
    if estado["tab_gestion_dpt_visible"] == visible:
        return
    estado["tab_gestion_dpt_visible"] = visible
    if visible:
        tab_gestion_dpt.classes(remove="tab-dpt-oculta")
    else:
        tab_gestion_dpt.classes(add="tab-dpt-oculta")

def abrir_gestion_vendedores():
    estado["gestion_vend_abierta"] = True
    refrescar_gestion_vendedores_ui()
    _establecer_visibilidad_tab_gestion_vend(True)
    tabs.set_value(tab_gestion_vend)

def cerrar_gestion_vendedores():
    estado["gestion_vend_abierta"] = False
    _establecer_visibilidad_tab_gestion_vend(False)
    tabs.set_value(tab_vendedor)

def abrir_gestion_departamentos():
    estado["gestion_dpt_abierta"] = True
    refrescar_gestion_departamentos_ui()
    _establecer_visibilidad_tab_gestion_dpt(True)
    tabs.set_value(tab_gestion_dpt)

def cerrar_gestion_departamentos():
    estado["gestion_dpt_abierta"] = False
    _establecer_visibilidad_tab_gestion_dpt(False)
    if estado["gestion_vend_abierta"]:
        tabs.set_value(tab_gestion_vend)
    else:
        tabs.set_value(tab_vendedor)

def limpiar_detalle_ticket():
    estado["ticket_activo"] = None
    lbl_ticket_id.text = "Selecciona un ticket desde Análisis Vendedor"
    lbl_ticket_fecha.text = "-"
    lbl_ticket_vendedor.text = "-"
    lbl_ticket_uds.text = "0"
    actualizar_color_kpi(lbl_ticket_uds, 0, "fx-accent")
    lbl_ticket_total.text = "0,00 €"
    actualizar_color_kpi(lbl_ticket_total, 0.0, "fx-pos")
    if tabla_ticket_detalle.rows:
        tabla_ticket_detalle.rows = []
        tabla_ticket_detalle.update()

def volver_a_vendedores():
    limpiar_detalle_ticket()
    tabs.set_value(tab_vendedor)

def abrir_detalle_ticket(ticket_id: str):
    df_l = estado["df_lineas"]
    if df_l.empty:
        return

    ticket_limpio = str(ticket_id).strip()
    indices = estado["indices_tickets"].get(ticket_limpio)
    if indices is None or len(indices) == 0:
        ui.notify(f"No se encontraron líneas para el ticket {ticket_limpio}", type="warning")
        return

    df_ticket = df_l.loc[indices].copy()
    estado["ticket_activo"] = ticket_limpio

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

    df_ticket["unidades_txt"] = [formatear_entero(v) for v in df_ticket["unidades"].tolist()]
    df_ticket["venta_bruta_txt"] = [formatear_euros(v) for v in df_ticket["venta_bruta"].tolist()]
    df_ticket["fdp_completo"] = df_ticket["FDP"].astype(str) + " - " + df_ticket["NOMBRE_FDP"].astype(str)

    tabla_ticket_detalle.rows = df_ticket[
        ["linea_id", "idArticulo", "nombreArticulo", "fdp_completo", "unidades", "unidades_txt", "venta_bruta", "venta_bruta_txt"]
    ].to_dict("records")
    tabla_ticket_detalle.update()

    _establecer_visibilidad_tab_ticket(True)
    tabs.set_value(tab_ticket)

def al_cambiar_pestana(e=None):
    actual = e.value if e is not None else tabs.value
    en_inicio = actual in (tab_inicio, "Inicio")
    btn_scroll_top.visible = not en_inicio

    en_bloque_vendedores = actual in (
        tab_vendedor,
        tab_ticket,
        tab_gestion_vend,
        tab_gestion_dpt,
        "Análisis Vendedor",
        "Detalle Ticket",
        "Gestión Vendedores",
        "Gestión Departamentos",
    )
    visible_ticket = (estado["ticket_activo"] is not None) or en_bloque_vendedores
    _establecer_visibilidad_tab_ticket(visible_ticket)

    visible_gestion_vend = estado["gestion_vend_abierta"] or en_bloque_vendedores
    _establecer_visibilidad_tab_gestion_vend(visible_gestion_vend)

    visible_gestion_dpt = estado["gestion_dpt_abierta"] or en_bloque_vendedores
    _establecer_visibilidad_tab_gestion_dpt(visible_gestion_dpt)

    if actual in (tab_gestion_vend, "Gestión Vendedores"):
        refrescar_gestion_vendedores_ui()

    if actual in (tab_gestion_dpt, "Gestión Departamentos"):
        refrescar_gestion_departamentos_ui()

    if actual in (tab_catalogo, "Lista FDPs") and not estado["catalogo_cargado"]:
        tabla_cat.rows = obtener_catalogo().to_dict("records")
        tabla_cat.update()
        estado["catalogo_cargado"] = True

# --- 5. GESTIÓN DE CATÁLOGO Y CARGA DE ARCHIVO ---
def al_escribir_dpt(e):
    texto = "".join(c for c in str(e.args or "") if c.isdigit())[:3]
    if texto:
        num_dpt = int(texto)
        sel_dpt.value = num_dpt if num_dpt in sel_dpt.options else texto
    else:
        sel_dpt.value = "TODOS"
    actualizar_vista()

def sincronizar_selectores_dpt_catalogo():
    """Actualiza el diccionario global opciones_dpt y los selectores de Lista FDPs."""
    opciones_dpt.clear()
    opciones_dpt.update({d["dpt"]: f"{d['dpt']} - {d['nombre_dpt']}" for d in obtener_departamentos()})
    in_dpt.options = opciones_dpt
    in_dpt.update()
    refrescar_pendientes_ui()

def guardar_y_reclasificar(fdp: int, nom_fdp: str, dpt: int):
    client = ui.context.client
    nom_dpt = opciones_dpt[dpt].split(" - ", 1)[1]
    guardar_fdp_en_catalogo(fdp, nom_fdp, dpt, nom_dpt)
    if estado["catalogo_cargado"]:
        tabla_cat.rows = obtener_catalogo().to_dict("records")
        tabla_cat.update()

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
        _recalcular_df_fecha()
        actualizar_opciones_dpt()
        actualizar_vista()

    with client:
        ui.notify(f"FDP {fdp} asignada al DPT {dpt} ({nom_dpt})", type="positive")
    refrescar_pendientes_ui()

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
                "w-full items-center gap-3 fx-surface-row px-4 py-3 rounded-2xl shadow-sm"
            ):
                ui.badge(str(fdp_cod)).classes("mm-promo-badge font-bold px-3 py-1 rounded-full")
                ui.label(fdp_nom).classes("flex-1 font-medium fx-text")
                sel_nuevo_dpt = (
                    ui.select(opciones_dpt, label="Seleccionar Departamento")
                    .props("outlined dense")
                    .classes("w-72 mm-input")
                )

                def asignar_rapido(f=fdp_cod, n=fdp_nom, selector=sel_nuevo_dpt):
                    if not selector.value:
                        ui.notify("Selecciona primero un departamento", type="warning")
                        return
                    guardar_y_reclasificar(f, n, int(selector.value))

                ui.button("Asignar", icon="check", on_click=asignar_rapido).props(
                    "unelevated color=positive no-caps"
                ).classes("mm-btn-solid text-white font-bold px-4")

async def cargar_bo(e: events.UploadEventArguments):
    try:
        datos = await e.file.read()
        df_lineas, df_999, rango_fechas = await run.io_bound(procesar_bo, datos, e.file.name)
    except Exception as exc:
        ui.notify(f"Error al procesar '{e.file.name}': {exc}", type="negative", timeout=6000)
        return

    limpiar_detalle_ticket()
    _CACHE_FECHAS_TICKET.clear()
    estado["tickets_vendedor_cache"].clear()
    estado["df_lineas"] = df_lineas
    estado["indices_tickets"] = df_lineas.groupby("ticket_unico").indices
    estado["sin_asignar"] = df_999

    sel_dpt.value = "TODOS"
    actualizar_opciones_dpt()
    inicializar_controles_fecha()

    # Detectar vendedores nuevos del archivo y darlos de alta una sola vez en OTROS (ignorando los eliminados)
    df_m_actual = obtener_vendedor_departamento()
    saps_existentes = set(df_m_actual["idSAP"].astype(int).tolist()) if not df_m_actual.empty else set()
    vendedores_archivo = (
        df_lineas[["idVendedor", "nombreVendedor"]]
        .dropna(subset=["idVendedor"])
        .drop_duplicates(subset=["idVendedor"])
    )
    for row_v in vendedores_archivo.itertuples(index=False):
        sap_v = int(row_v.idVendedor)
        if sap_v not in saps_existentes and sap_v not in estado["saps_eliminados"]:
            nom_v = str(row_v.nombreVendedor or f"VENDEDOR {sap_v}").strip()
            guardar_vendedor_departamento(sap_v, nom_v, "OTROS", 1)

    attach_state["df_maestro"] = obtener_maestro_vendedores_activos_archivo()
    reconstruir_filtros_attach()
    refrescar_gestion_vendedores_ui()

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
            <img src="/assets/jingdos.gif" style="height: 44px; width: auto; object-fit: contain; border-radius: 10px;" />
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

# --- 6. HELPERS DE UI Y ESTILOS (ESTILO MEDIAMARKT) ---
def contenedor_tab(extra_classes: str = "") -> ui.column:
    return ui.column().classes(f"w-full max-w-[1440px] mx-auto px-6 pb-16 pt-5 gap-5 {extra_classes}".strip())

def _tarjeta_kpi(
    titulo: str,
    valor_inicial: str,
    clase_valor: str,
    extra_card: str = "",
    extra_val: str = "",
    compacta: bool = False,
) -> ui.label:
    pad_card = "px-4 py-2.5 gap-0.5" if compacta else "px-6 py-4 gap-1"
    cls_titulo = "text-xs" if compacta else "text-sm"
    cls_valor = "text-xl" if compacta else "text-3xl"
    with ui.card().classes(
        f"w-fit flex-auto fx-card mm-kpi-card {pad_card} flex flex-col items-center justify-center text-center {extra_card}".strip()
    ):
        ui.label(titulo).classes(f"{cls_titulo} font-bold fx-muted text-center leading-tight whitespace-nowrap uppercase tracking-wide")
        return ui.label(valor_inicial).classes(
            f"text-center {cls_valor} font-bold {clase_valor} whitespace-nowrap leading-tight {extra_val}".strip()
        )

ui.add_head_html("""
<script src="https://cdn.jsdelivr.net/npm/html2canvas@1.4.1/dist/html2canvas.min.js"></script>
<script>
window.exportarTablaAttachPortapapeles = async function(logoDataUrl, esOscuro) {
    try {
        if (typeof html2canvas === 'undefined') {
            return { ok: false, msg: 'No se pudo cargar html2canvas en el navegador.' };
        }
        const wrapper = document.getElementById('tabla-attach-export');
        if (!wrapper) {
            return { ok: false, msg: 'No se encontró la tabla de Attach.' };
        }
        const tableEl = wrapper.querySelector('table.q-table') || wrapper.querySelector('table');
        if (!tableEl || tableEl.querySelectorAll('tbody tr').length === 0) {
            return { ok: false, msg: 'No hay filas visibles para exportar.' };
        }

        if (document.fonts && document.fonts.ready) {
            await document.fonts.ready;
        }

        const bgColor = esOscuro ? '#171717' : '#FFFFFF';
        const borderColor = esOscuro ? '#2A2A2A' : '#E6E6E6';
        const textColor = esOscuro ? '#F5F5F5' : '#111111';

        const rect = tableEl.getBoundingClientRect();
        const anchoTabla = Math.ceil(Math.max(tableEl.scrollWidth, rect.width));

        // Medimos las dimensiones reales de cada píldora (Departamento y SAP) antes de clonar
        const origBadges = Array.from(tableEl.querySelectorAll('.fx-badge-dpt, .fx-badge-info'));
        const badgeMetrics = origBadges.map((el) => {
            const r = el.getBoundingClientRect();
            const cs = window.getComputedStyle(el);
            return {
                width: r.width,
                height: r.height,
                bg: cs.backgroundColor,
                color: cs.color,
                radius: cs.borderRadius
            };
        });

        // Clonamos únicamente la tabla (desde encabezado "Departamento, SAP..." hasta la última fila)
        const host = document.createElement('div');
        host.style.position = 'fixed';
        host.style.left = '-100000px';
        host.style.top = '0';
        host.style.width = anchoTabla + 'px';
        host.style.backgroundColor = bgColor;
        host.style.padding = '0';
        host.style.margin = '0';
        host.style.zIndex = '-9999';

        const clone = tableEl.cloneNode(true);
        clone.style.width = anchoTabla + 'px';
        clone.style.margin = '0';
        clone.style.backgroundColor = bgColor;

        // Corregimos el alineado vertical de las píldoras en el clon para evitar el desfase en html2canvas
        const cloneBadges = clone.querySelectorAll('.fx-badge-dpt, .fx-badge-info');
        cloneBadges.forEach((badge, idx) => {
            const m = badgeMetrics[idx];
            badge.style.display = 'inline-flex';
            badge.style.alignItems = 'center';
            badge.style.justifyContent = 'center';
            badge.style.lineHeight = '1';
            badge.style.verticalAlign = 'middle';
            badge.style.paddingTop = '0px';
            badge.style.paddingBottom = '1px';
            if (m && m.height > 0) {
                badge.style.height = m.height + 'px';
                badge.style.minWidth = m.width + 'px';
                badge.style.backgroundColor = m.bg;
                badge.style.color = m.color;
                badge.style.borderRadius = m.radius;
            }
        });

        host.appendChild(clone);
        document.body.appendChild(host);

        let tableCanvas;
        try {
            tableCanvas = await html2canvas(clone, {
                backgroundColor: bgColor,
                scale: 2,
                useCORS: true,
                logging: false,
                width: anchoTabla,
                windowWidth: anchoTabla
            });
        } finally {
            document.body.removeChild(host);
        }

        // Creamos el lienzo final añadiendo una franja inferior con CONFIDENTIAL y el logo SVG semitransparente
        const scale = 2;
        const footerH = 46 * scale;
        const padX = 16 * scale;

        const outCanvas = document.createElement('canvas');
        outCanvas.width = tableCanvas.width;
        outCanvas.height = tableCanvas.height + footerH;

        const ctx = outCanvas.getContext('2d');
        ctx.fillStyle = bgColor;
        ctx.fillRect(0, 0, outCanvas.width, outCanvas.height);

        // Dibujamos la tabla capturada
        ctx.drawImage(tableCanvas, 0, 0);

        // Línea separadora sutil antes del pie
        ctx.strokeStyle = borderColor;
        ctx.lineWidth = 1 * scale;
        ctx.beginPath();
        ctx.moveTo(0, tableCanvas.height + 0.5 * scale);
        ctx.lineTo(outCanvas.width, tableCanvas.height + 0.5 * scale);
        ctx.stroke();

        // Marca de agua en la esquina inferior derecha: CONFIDENTIAL + Logo SVG semitransparente
        ctx.save();
        ctx.globalAlpha = 0.24;

        let rightCursor = outCanvas.width - padX;
        const centerY = tableCanvas.height + (footerH / 2);

        if (logoDataUrl) {
            await new Promise((resolve) => {
                const img = new Image();
                img.onload = () => {
                    const targetH = 22 * scale;
                    const ratio = (img.naturalWidth && img.naturalHeight)
                        ? (img.naturalWidth / img.naturalHeight)
                        : 4.5;
                    const targetW = targetH * ratio;
                    ctx.drawImage(img, rightCursor - targetW, centerY - (targetH / 2), targetW, targetH);
                    rightCursor -= (targetW + 14 * scale);
                    resolve();
                };
                img.onerror = () => resolve();
                img.src = logoDataUrl;
            });
        }

        ctx.fillStyle = textColor;
        ctx.font = `bold ${14 * scale}px "Presto MM Text Pro", -apple-system, BlinkMacSystemFont, sans-serif`;
        ctx.textAlign = 'right';
        ctx.textBaseline = 'middle';
        ctx.fillText('CONFIDENTIAL', rightCursor, centerY + 1 * scale);
        ctx.restore();

        const blob = await new Promise((resolve) => outCanvas.toBlob(resolve, 'image/png'));
        if (!blob) {
            return { ok: false, msg: 'No se pudo generar la imagen PNG.' };
        }

        if (navigator.clipboard && window.ClipboardItem) {
            await navigator.clipboard.write([
                new ClipboardItem({ 'image/png': blob })
            ]);
            return { ok: true, msg: 'Imagen copiada al portapapeles.' };
        }
        return { ok: false, msg: 'El portapapeles de imágenes no está disponible en este entorno.' };
    } catch (err) {
        return { ok: false, msg: String(err && err.message ? err.message : err) };
    }
};
</script>
<style>
    :root {
        /* Paleta MediaMarkt Modo Claro */
        --mm-red: #DF0000;
        --mm-red-dark: #B80000;
        --mm-black: #000000;
        --mm-yellow: #FFCC00;
        --mm-purple: #7B2CBF;

        --app-bg: #FFFFFF;
        --card-bg: #FFFFFF;
        --card-border: #E2E2E2;
        --card-border-sky: #111111;
        --card-shadow: 0 2px 10px rgba(0, 0, 0, 0.04);
        --card-shadow-hover: 0 8px 22px rgba(0, 0, 0, 0.09);
        --table-bg: #FFFFFF;
        --table-head-bg: #F5F5F5;
        --table-border: #E6E6E6;
        --row-hover: #FFF2F2;
        --sub-panel-bg: #FAFAFA;
        --sub-panel-inner: #F2F2F2;
        --input-bg: #FFFFFF;
        --pill-muted-bg: #F2F2F2;

        --fx-text: #111111;
        --fx-muted: #666666;
        --fx-neg: #DF0000;
        --fx-accent: #DF0000;
        --fx-pos: #008A3E;
        --fx-warn: #B28900;
        --fx-info: #111111;

        --fx-badge-dpt-bg: rgba(223, 0, 0, 0.10);
        --fx-badge-dpt-fg: #DF0000;
        --fx-badge-fdp-bg: #FFCC00;
        --fx-badge-fdp-fg: #000000;
        --fx-badge-info-bg: #111111;
        --fx-badge-info-fg: #FFFFFF;
    }

    body.body--dark {
        /* Paleta MediaMarkt Modo Oscuro */
        --app-bg: #0D0D0D;
        --card-bg: #171717;
        --card-border: #2C2C2C;
        --card-border-sky: #DF0000;
        --card-shadow: 0 6px 18px rgba(0, 0, 0, 0.50);
        --card-shadow-hover: 0 10px 26px rgba(223, 0, 0, 0.18);
        --table-bg: #171717;
        --table-head-bg: #222222;
        --table-border: #2A2A2A;
        --row-hover: rgba(223, 0, 0, 0.12);
        --sub-panel-bg: #121212;
        --sub-panel-inner: #1E1E1E;
        --input-bg: #1F1F1F;
        --pill-muted-bg: #242424;

        --fx-text: #F5F5F5;
        --fx-muted: #9E9E9E;
        --fx-neg: #FF4D4D;
        --fx-accent: #FF3333;
        --fx-pos: #00C853;
        --fx-warn: #FFCC00;
        --fx-info: #FFFFFF;

        --fx-badge-dpt-bg: rgba(223, 0, 0, 0.22);
        --fx-badge-dpt-fg: #FF5252;
        --fx-badge-fdp-bg: #FFCC00;
        --fx-badge-fdp-fg: #000000;
        --fx-badge-info-bg: #2D2D2D;
        --fx-badge-info-fg: #FFFFFF;
    }

    @font-face {
        font-family: 'Presto MM Text Pro';
        src: url('/assets/PrestoMMTextPro-Bold.otf') format('opentype');
        font-weight: bold;
        font-style: normal;
        font-display: swap;
    }
    html {
        overflow-y: overlay;
        scroll-behavior: smooth;
    }
    html, body {
        margin: 0 !important;
        padding: 0 !important;
        width: 100% !important;
        overflow-x: hidden !important;
    }
    body, .q-app, .q-table, .q-field, .q-btn, .q-tab {
        font-family: 'Presto MM Text Pro', -apple-system, BlinkMacSystemFont, sans-serif !important;
    }
    body, .q-layout, .q-page-container, .q-page {
        background: var(--app-bg) !important;
        color: var(--fx-text) !important;
    }
    .nicegui-content { padding: 0 !important; }

    /* Barra de desplazamiento superpuesta y estilizada */
    ::-webkit-scrollbar {
        width: 8px;
        height: 8px;
    }
    ::-webkit-scrollbar-track {
        background: transparent;
    }
    ::-webkit-scrollbar-thumb {
        background: rgba(130, 130, 130, 0.45);
        border-radius: 9999px;
    }
    ::-webkit-scrollbar-thumb:hover {
        background: #DF0000;
    }

    /* Cabecera MediaMarkt borde a borde */
    .q-header {
        left: 0 !important;
        right: 0 !important;
        width: 100vw !important;
        margin: 0 !important;
        padding: 0 !important;
    }
    .mm-header-red {
        background-color: #DF0000 !important;
        color: #FFFFFF !important;
        width: 100% !important;
    }
    .mm-logo-wrap svg {
        display: block !important;
        width: 100% !important;
        height: auto !important;
    }
    .mm-circle-btn {
        width: 38px !important;
        height: 38px !important;
        min-width: 38px !important;
        min-height: 38px !important;
        border-radius: 9999px !important;
        background-color: #FFFFFF !important;
        color: #111111 !important;
        box-shadow: 0 2px 6px rgba(0,0,0,0.16) !important;
        transition: transform 0.15s ease, background-color 0.15s ease !important;
    }
    .mm-circle-btn:hover {
        background-color: #F2F2F2 !important;
        transform: translateY(-1px);
    }

    /* Botones estilo "> Ver ofertas" */
    .mm-btn-outline {
        border: 1.5px solid var(--fx-text) !important;
        color: var(--fx-text) !important;
        background-color: transparent !important;
        border-radius: 8px !important;
        font-weight: bold !important;
        transition: all 0.15s ease !important;
    }
    .mm-btn-outline:hover {
        background-color: var(--fx-text) !important;
        color: var(--app-bg) !important;
    }
    .mm-btn-solid {
        border-radius: 8px !important;
        font-weight: bold !important;
        box-shadow: none !important;
    }

    /* Badges promocionales */
    .mm-promo-badge {
        background-color: #FFCC00 !important;
        color: #000000 !important;
        font-weight: bold !important;
    }

    .fx-text { color: var(--fx-text) !important; }
    .fx-muted { color: var(--fx-muted) !important; }
    .fx-neg { color: var(--fx-neg) !important; }
    .fx-accent { color: var(--fx-accent) !important; }
    .fx-pos { color: var(--fx-pos) !important; }
    .fx-warn { color: var(--fx-warn) !important; }
    .fx-info { color: var(--fx-info) !important; }

    /* Tarjetas */
    .fx-card {
        background-color: var(--card-bg) !important;
        border: 1px solid var(--card-border) !important;
        border-radius: 16px !important;
        box-shadow: var(--card-shadow) !important;
        transition: box-shadow 0.2s ease, border-color 0.2s ease !important;
    }
    .fx-card:hover {
        box-shadow: var(--card-shadow-hover) !important;
    }
    .mm-kpi-card {
        border-top: 3px solid #DF0000 !important;
    }
    .fx-card-sky { border-color: var(--card-border-sky) !important; }
    .fx-surface-row {
        background-color: var(--card-bg) !important;
        border: 1px solid var(--card-border) !important;
        border-radius: 12px !important;
    }
    .fx-pill-muted {
        background-color: var(--pill-muted-bg) !important;
        color: var(--fx-muted) !important;
    }
    .fx-row-hover:hover { background-color: var(--row-hover) !important; }
    .fx-subpanel {
        background-color: var(--sub-panel-bg) !important;
        border: 1px solid var(--card-border) !important;
        border-radius: 12px !important;
    }
    .fx-subpanel-inner {
        background-color: var(--sub-panel-inner) !important;
        border: 1px solid var(--table-border) !important;
        border-radius: 10px !important;
    }
    .fx-badge-dpt { background-color: var(--fx-badge-dpt-bg); color: var(--fx-badge-dpt-fg); }
    .fx-badge-fdp { background-color: var(--fx-badge-fdp-bg); color: var(--fx-badge-fdp-fg); }
    .fx-badge-info { background-color: var(--fx-badge-info-bg); color: var(--fx-badge-info-fg); }

    /* Tablas */
    .q-table__container {
        border-radius: 16px !important;
        overflow: hidden !important;
        background-color: var(--table-bg) !important;
        border: 1px solid var(--table-border) !important;
        box-shadow: var(--card-shadow) !important;
    }
    .q-table thead tr { background-color: var(--table-head-bg) !important; }
    .q-table thead th {
        font-weight: bold !important;
        color: var(--fx-text) !important;
        border-bottom: 2px solid #DF0000 !important;
    }
    .q-table tbody td { border-color: var(--table-border) !important; }

    /* Inputs y buscador estilo píldora */
    .mm-search-pill .q-field__control {
        border-radius: 9999px !important;
        background-color: var(--input-bg) !important;
        border: 1.5px solid var(--card-border) !important;
    }
    .mm-search-pill .q-field__control:hover {
        border-color: #111111 !important;
    }
    body.body--dark .mm-search-pill .q-field__control:hover {
        border-color: #DF0000 !important;
    }
    .mm-input .q-field__control {
        border-radius: 10px !important;
        background-color: var(--input-bg) !important;
    }

    /* Uploader estilo MediaMarkt */
    .q-uploader {
        border-radius: 16px !important;
        background-color: transparent !important;
        border: none !important;
        box-shadow: none !important;
        padding: 0 !important;
        min-height: 0 !important;
        overflow: hidden !important;
    }
    .q-uploader__header {
        border-radius: 16px !important;
        background-color: #DF0000 !important;
        color: #FFFFFF !important;
        margin: 0 !important;
        padding: 12px 20px !important;
    }
    .q-uploader__list {
        background-color: transparent !important;
        min-height: 0 !important;
        padding: 10px 12px 12px 12px !important;
        display: flex !important;
        flex-direction: column !important;
        gap: 8px !important;
    }
    .q-uploader__list:empty { display: none !important; padding: 0 !important; }
    .q-uploader__file {
        background-color: var(--pill-muted-bg) !important;
        color: var(--fx-text) !important;
        border: 1px solid var(--card-border) !important;
        border-left: 4px solid #DF0000 !important;
        border-radius: 10px !important;
        padding: 8px 14px !important;
        min-height: 0 !important;
        box-shadow: none !important;
        margin: 0 !important;
    }
    .q-uploader__file-header { padding: 0 !important; }
    .q-uploader__title { font-size: 0.9rem !important; line-height: 1.25 !important; }
    .q-uploader__subtitle { font-size: 0.75rem !important; color: var(--fx-muted) !important; margin-top: 2px !important; }

    /* Evita parpadeo del scrollbar en listas cortas de checkboxes */
    .q-expansion-item__content .q-checkbox__inner {
        overflow: hidden;
        border-radius: 50%;
    }

    /* Menú desplegable de módulos Attach */
    .mm-menu-card {
        background-color: var(--card-bg) !important;
        color: var(--fx-text) !important;
        border: 1px solid var(--card-border) !important;
        border-radius: 14px !important;
        box-shadow: 0 10px 28px rgba(0, 0, 0, 0.16) !important;
    }

    /* Pestañas inspiradas en la píldora blanca */
    .pill-tabs, .pill-tabs .q-tabs__content {
        overflow: visible !important;
        flex-wrap: nowrap !important;
        gap: 4px !important;
    }
    .pill-tabs .q-tab {
        border-radius: 9999px !important;
        min-height: 36px !important;
        padding: 0 14px !important;
        margin: 0 !important;
        overflow: hidden !important;
        max-width: 240px !important;
        color: #FFFFFF !important;
        opacity: 1 !important;
        transition:
            max-width 0.22s ease,
            padding 0.22s ease,
            margin 0.22s ease,
            opacity 0.18s ease,
            background-color 0.18s ease,
            color 0.18s ease !important;
    }
    .pill-tabs .q-tab__label {
        font-size: 0.78rem !important;
        letter-spacing: 0.01em !important;
        white-space: nowrap !important;
        text-transform: none !important;
    }
    .pill-tabs .q-tab.tab-ticket-oculta,
    .pill-tabs .q-tab.tab-gestion-oculta,
    .pill-tabs .q-tab.tab-dpt-oculta {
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
        background-color: rgba(0, 0, 0, 0.18) !important;
    }
    .pill-tabs .q-tab--active {
        background-color: #FFFFFF !important;
        color: #111111 !important;
        box-shadow: 0 2px 8px rgba(0, 0, 0, 0.18) !important;
    }
    .pill-tabs .q-tab--active:hover {
        background-color: #FFFFFF !important;
    }
    .pill-tabs .q-tab__indicator {
        display: none !important;
    }
</style>
""")

# --- 7. ESTRUCTURA PRINCIPAL DE PÁGINA ---
modo_oscuro = ui.dark_mode(value=False)
ui.colors(primary="#DF0000", negative="#DF0000", positive="#008A3E", warning="#FFCC00")

def alternar_tema():
    modo_oscuro.toggle()
    btn_tema.props(f"icon={'light_mode' if modo_oscuro.value else 'dark_mode'}")
    btn_tema.tooltip("Cambiar a tema claro" if modo_oscuro.value else "Cambiar a tema oscuro")

with ui.header().classes("p-0 m-0 shadow-md w-full"):
    with ui.element("div").classes("w-full mm-header-red px-6 py-3"):
        with ui.row().classes("w-full items-center justify-between no-wrap gap-4"):
            with ui.row().classes("items-center gap-4 no-wrap shrink-0"):
                logo_path = ASSETS_DIR / "MM_logo_white.svg"
                if logo_path.exists():
                    ui.html(logo_path.read_text(encoding="utf-8")).classes(
                        "w-44 mm-logo-wrap flex items-center justify-center shrink-0"
                    )
                ui.separator().props("vertical color=white").classes("h-8 opacity-40 self-center")
                ui.label("Análisis BO · DPT × FDP").classes(
                    "text-xl xl:text-2xl font-bold text-white tracking-tight whitespace-nowrap leading-none"
                )

            with ui.row().classes("items-center gap-3 no-wrap shrink-0"):
                with ui.tabs().classes("pill-tabs") as tabs:
                    tab_inicio = ui.tab("Inicio", icon="home")
                    tab_analisis = ui.tab("Análisis BO", icon="analytics")
                    tab_vendedor = ui.tab("Análisis Vendedor", icon="badge")
                    tab_gestion_vend = ui.tab("Gestión Vendedores", icon="manage_accounts").classes("tab-gestion-oculta")
                    tab_gestion_dpt = ui.tab("Gestión Departamentos", icon="account_tree").classes("tab-dpt-oculta")
                    tab_ticket = ui.tab("Detalle Ticket", icon="receipt_long").classes("tab-ticket-oculta")
                    tab_catalogo = ui.tab("Lista FDPs", icon="storage")

                btn_tema = (
                    ui.button(icon="dark_mode", on_click=alternar_tema)
                    .props("flat round dense")
                    .classes("mm-circle-btn shrink-0")
                )
                btn_tema.tooltip("Cambiar a tema oscuro")

# --- BOTÓN FLOTANTE IR ARRIBA ---
btn_scroll_top = (
    ui.button(
        icon="keyboard_arrow_up",
        on_click=lambda: ui.run_javascript("window.scrollTo({top: 0, behavior: 'smooth'});"),
    )
    .props("fab color=primary")
    .classes("fixed bottom-6 right-6 z-50 shadow-xl")
)
btn_scroll_top.tooltip("Ir al inicio de la página")
btn_scroll_top.visible = False

with ui.tab_panels(tabs, value=tab_inicio).props("animated keep-alive").classes("w-full bg-transparent"):
    # PESTAÑA 1: INICIO
    with ui.tab_panel(tab_inicio).classes("p-0"):
        with contenedor_tab("items-center justify-center py-10"):
            with ui.card().classes("w-full max-w-3xl fx-card mm-kpi-card p-10 gap-5 items-center"):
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
                    "text-xs fx-pill-muted px-4 py-1.5 rounded-full mt-1 font-bold"
                )

    # PESTAÑA 2: ANÁLISIS BO
    with ui.tab_panel(tab_analisis).classes("p-0"):
        with contenedor_tab():
            with ui.row().classes("w-full flex-wrap gap-4 items-stretch"):
                with ui.card().classes(
                    "flex-1 min-w-[340px] fx-card mm-kpi-card px-5 py-3.5 gap-2 justify-between"
                ):
                    with ui.row().classes("w-full items-center justify-between"):
                        ui.label("Periodo de ventas").classes("text-sm font-bold fx-muted uppercase tracking-wide")
                        ui.button(icon="restart_alt", on_click=resetear_rango_fechas).props(
                            "flat dense round size=sm color=primary"
                        ).tooltip("Restaurar rango completo")

                    with ui.row().classes("w-full items-center gap-2.5 no-wrap"):
                        in_fecha_ini = (
                            ui.input(placeholder="DD/MM/AAAA")
                            .props("dense outlined input-class='text-base font-bold text-center'")
                            .classes("flex-1 mm-input")
                            .on("keydown.enter", al_escribir_fechas)
                            .on("blur", al_escribir_fechas)
                        )
                        ui.label("→").classes("fx-muted font-bold text-lg")
                        in_fecha_fin = (
                            ui.input(placeholder="DD/MM/AAAA")
                            .props("dense outlined input-class='text-base font-bold text-center'")
                            .classes("flex-1 mm-input")
                            .on("keydown.enter", al_escribir_fechas)
                            .on("blur", al_escribir_fechas)
                        )

                    slider_fechas = (
                        ui.range(min=0, max=1, value={"min": 0, "max": 1}, on_change=al_mover_slider_fechas)
                        .props("color=primary dense")
                        .classes("w-full px-1")
                    )
                    in_fecha_ini.disable()
                    in_fecha_fin.disable()
                    slider_fechas.disable()

                kpi_venta = _tarjeta_kpi("Venta Bruta Total", "0,00 €", "fx-pos")
                kpi_uds = _tarjeta_kpi("Unidades Vendidas", "0", "fx-accent")
                kpi_fdps = _tarjeta_kpi("FDPs Activas / Sin DPT", "0 / 0", "fx-warn")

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
                    .props('outlined maxlength="3" input-debounce="0"')
                    .on("input-value", al_escribir_dpt)
                    .classes("w-72 mm-input")
                )
                buscador = ui.input(
                    placeholder="¿Qué departamento, FDP o artículo estás buscando?",
                    on_change=lambda _: actualizar_vista(),
                ).props("outlined clearable debounce=350").classes("flex-1 mm-search-pill")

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
                    class="cursor-pointer fx-row-hover"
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
                        <div class="mx-4 my-1 p-4 fx-subpanel">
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
                                            class="border-b border-black/5 dark:border-white/5 cursor-pointer fx-row-hover"
                                            @click="$parent.$emit('expand_fdp', [props.row.DPT, fdp.FDP])"
                                        >
                                            <td class="py-2 text-center">
                                                <q-btn
                                                    size="xs"
                                                    style="color: var(--fx-accent)"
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
                                                <div class="mx-4 my-1 p-3 fx-subpanel-inner">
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
                                                                <td class="py-1.5 px-2 font-bold fx-accent">{{ art.idArticulo }}</td>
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
        with contenedor_tab("gap-4"):
            with ui.row().classes("w-full grid grid-cols-1 md:grid-cols-4 gap-4 items-stretch"):
                kpi_vend_activos = _tarjeta_kpi(
                    "Vendedores Activos", "0", "fx-info", extra_card="h-full w-full", compacta=True
                )
                kpi_vend_tickets = _tarjeta_kpi(
                    "Tickets Generados", "0", "fx-warn", extra_card="h-full w-full", compacta=True
                )
                kpi_vend_venta = _tarjeta_kpi(
                    "Venta Total Vendedores", "0,00 €", "fx-pos", extra_card="h-full w-full", compacta=True
                )
                kpi_vend_medio = _tarjeta_kpi(
                    "Ticket Medio Global", "0,00 €", "fx-accent", extra_card="h-full w-full", compacta=True
                )

            with ui.row().classes("w-full grid grid-cols-1 md:grid-cols-4 gap-4 items-center"):
                buscador_vendedor = (
                    ui.input(
                        placeholder="Buscar vendedor por SAP, nombre o Nº global de ticket...",
                        on_change=lambda _: actualizar_vista_vendedores(),
                    )
                    .props("outlined dense clearable debounce=350")
                    .classes("w-full md:col-span-3 mm-search-pill")
                )

                btn_toggle_vendedores = (
                    ui.button(
                        "Venta acumulada por vendedor",
                        icon="chevron_right",
                        on_click=alternar_tabla_vendedores,
                    )
                    .props("flat no-caps")
                    .classes("w-full md:col-span-1 h-10 text-xs mm-btn-outline px-3")
                )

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
            tabla_vendedores.visible = False

            tabla_vendedores.on("expand_vend", lambda e: expandir_vendedor(int(e.args)))
            tabla_vendedores.on("cargar_mas_tickets", lambda e: cargar_mas_tickets_vendedor(int(e.args)))
            tabla_vendedores.on("ver_ticket", lambda e: abrir_detalle_ticket(e.args))

            tabla_vendedores.add_slot(
                "body",
                """
                <q-tr
                    :props="props"
                    class="cursor-pointer fx-row-hover"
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

                <q-tr v-if="props.expand" :props="props" class="bg-transparent">
                    <q-td colspan="100%" class="p-2">
                        <div class="mx-6 my-1 p-4 fx-subpanel-inner max-h-96 overflow-y-auto">
                            <div v-if="!props.row._loaded" class="text-xs fx-muted py-2">Cargando tickets...</div>
                            <template v-else>
                                <table class="w-full text-sm border-collapse">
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
                                            v-for="t in props.row.tickets_visibles"
                                            :key="t.ticket_unico"
                                            class="border-b border-black/5 dark:border-white/5 last:border-0 fx-row-hover"
                                        >
                                            <td class="py-2 px-2">
                                                <a
                                                    href="javascript:void(0)"
                                                    @click.stop="$parent.$emit('ver_ticket', t.ticket_unico)"
                                                    class="inline-block px-2.5 py-0.5 rounded-full fx-badge-info font-mono text-xs"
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
                                <div v-if="props.row.total_tickets_vend > props.row.tickets_visibles.length" class="pt-3 flex items-center justify-between text-xs">
                                    <span class="fx-muted">
                                        Mostrando {{ props.row.tickets_visibles.length }} de {{ props.row.total_tickets_vend }} tickets (ordenados por importe)
                                    </span>
                                    <q-btn
                                        size="sm"
                                        unelevated
                                        color="primary"
                                        no-caps
                                        label="Cargar 100 tickets más"
                                        @click.stop="$parent.$emit('cargar_mas_tickets', props.row.idVendedor)"
                                    />
                                </div>
                            </template>
                        </div>
                    </q-td>
                </q-tr>
                """,
            )

            # --- BLOQUE ATTACH POR DEPARTAMENTO Y VENDEDOR ---
            async def exportar_attach_a_portapapeles():
                es_oscuro = bool(modo_oscuro.value)
                logo_data_url = obtener_logo_svg_watermark_data_url(es_oscuro)
                res = await ui.run_javascript(
                    f"window.exportarTablaAttachPortapapeles({json.dumps(logo_data_url)}, {json.dumps(es_oscuro)})",
                    timeout=15.0,
                )
                if isinstance(res, dict) and res.get("ok"):
                    ui.notify(res.get("msg", "Imagen copiada al portapapeles"), type="positive")
                else:
                    detalle = res.get("msg", "Error al exportar imagen") if isinstance(res, dict) else "Error al exportar imagen"
                    ui.notify(detalle, type="warning")

            ui.separator().classes("my-1 opacity-20")
            with ui.row().classes("w-full items-center justify-between flex-wrap gap-3"):
                ui.label("Attach por vendedor (detectados en archivo)").classes("text-xl font-bold fx-text")
                with ui.row().classes("items-center gap-3 flex-wrap"):
                    ui.button(
                        "Copiar imagen",
                        icon="content_copy",
                        on_click=exportar_attach_a_portapapeles,
                    ).props("unelevated color=primary no-caps").classes(
                        "mm-btn-solid px-4 py-2 text-sm"
                    ).tooltip("Copiar tabla al portapapeles con sello CONFIDENTIAL")

                    # Botón desplegable modular para elegir qué bloques de cálculo son visibles
                    with ui.button("Cálculos visibles (4/5)", icon="view_column").props(
                        "flat no-caps"
                    ).classes("mm-btn-outline px-4 py-2 text-sm") as btn_modulos_attach:
                        with ui.menu().props("auto-close=false").classes("mm-menu-card p-3 min-w-[240px]"):
                            ui.label("Bloques de cálculo visibles").classes(
                                "text-xs font-bold fx-muted uppercase tracking-wide pb-2"
                            )
                            ui.separator().classes("mb-2 opacity-20")
                            with ui.column().classes("w-full gap-1.5"):
                                chk_mod_sp = ui.checkbox(
                                    "Smartphone (Protectores)",
                                    value=True,
                                    on_change=lambda e: alternar_modulo_attach("SP", bool(e.value)),
                                ).props("dense color=primary").classes("text-xs font-bold fx-text")
                                chk_mod_tb = ui.checkbox(
                                    "Tablet (Protectores)",
                                    value=True,
                                    on_change=lambda e: alternar_modulo_attach("TB", bool(e.value)),
                                ).props("dense color=primary").classes("text-xs font-bold fx-text")
                                chk_mod_sw = ui.checkbox(
                                    "Smartwatch (Protectores)",
                                    value=True,
                                    on_change=lambda e: alternar_modulo_attach("SW", bool(e.value)),
                                ).props("dense color=primary").classes("text-xs font-bold fx-text")
                                chk_mod_ar = ui.checkbox(
                                    "Arranques PC",
                                    value=True,
                                    on_change=lambda e: alternar_modulo_attach("AR", bool(e.value)),
                                ).props("dense color=primary").classes("text-xs font-bold fx-text")
                                chk_mod_mc = ui.checkbox(
                                    "McAfee",
                                    value=False,
                                    on_change=lambda e: alternar_modulo_attach("MC", bool(e.value)),
                                ).props("dense color=primary").classes("text-xs font-bold fx-text")

                    ui.button(
                        "Activar todos",
                        icon="check_box",
                        on_click=lambda: cambiar_todos_attach(True),
                    ).props("flat color=positive no-caps").classes("font-bold px-3.5 py-2 text-sm rounded-lg")
                    ui.button(
                        "Desactivar todos",
                        icon="check_box_outline_blank",
                        on_click=lambda: cambiar_todos_attach(False),
                    ).props("flat color=grey no-caps").classes("font-bold px-3.5 py-2 text-sm rounded-lg")

            attach_state = {
                "df_maestro": obtener_maestro_vendedores_activos_archivo(),
                "dpts_vendedor": obtener_departamentos_vendedor(),
                "reglas": obtener_reglas_attach(),
                "filas_cache": [],
                "checks_vend": {},
                "uids_por_dpt": {},
                "sincronizando_checks": False,
            }
            widgets_dpt = {}

            with ui.card().classes("w-full fx-card p-4 gap-3"):
                ui.label("Filtro por Departamento y Trabajadores del archivo:").classes(
                    "text-xs font-bold fx-muted uppercase tracking-wide"
                )
                contenedor_filtros_attach = ui.element("div").classes(
                    "w-full grid grid-cols-1 md:grid-cols-2 lg:grid-cols-5 gap-3 items-start"
                )

            def recalcular_cache_attach():
                attach_state["filas_cache"] = calcular_base_attach_todos(
                    estado["df_fecha"],
                    attach_state["df_maestro"],
                    attach_state["reglas"],
                )

            def sincronizar_estado_checkbox_dpt(dpt: str):
                chk_d = widgets_dpt.get(dpt)
                uids = attach_state["uids_por_dpt"].get(dpt, [])
                if chk_d is None or not uids:
                    return
                marcados = sum(1 for uid in uids if attach_state["checks_vend"][uid].value)
                nuevo_val = True if marcados == len(uids) else (False if marcados == 0 else None)
                if chk_d.value != nuevo_val:
                    attach_state["sincronizando_checks"] = True
                    try:
                        chk_d.value = nuevo_val
                    finally:
                        attach_state["sincronizando_checks"] = False

            def refrescar_tabla_attach():
                cache = attach_state["filas_cache"]
                if not cache:
                    tabla_attach.rows = []
                    tabla_attach.update()
                    lbl_tot_sp.text = "0 / 0 (0,0%)"
                    actualizar_color_attach_kpi(lbl_tot_sp, 0.0, 80.0, 60.0)
                    lbl_tot_tb.text = "0 / 0 (0,0%)"
                    actualizar_color_attach_kpi(lbl_tot_tb, 0.0, 60.0, 40.0)
                    lbl_tot_sw.text = "0 / 0 (0,0%)"
                    actualizar_color_attach_kpi(lbl_tot_sw, 0.0, 60.0, 40.0)
                    lbl_tot_ar.text = "0 / 0 (0,0%)"
                    actualizar_color_attach_kpi(lbl_tot_ar, 0.0, 60.0, 40.0)
                    lbl_tot_mc.text = "0 / 0 (0,0%)"
                    actualizar_color_attach_kpi(lbl_tot_mc, 0.0, 60.0, 40.0)
                    return

                texto = str(buscador_vendedor.value or "").strip().lower()
                checks_v = attach_state["checks_vend"]

                filas_visibles = []
                sp_uds = sp_pro = tb_uds = tb_pro = sw_uds = sw_pro = ar_uds = ar_srv = mc_base = mc_uds = 0

                for fila in cache:
                    chk = checks_v.get(fila["row_uid"])
                    if chk is None or not chk.value:
                        continue
                    if texto and (
                        texto not in fila["sap_str"]
                        and texto not in fila["nombreVendedor_lower"]
                        and texto not in fila["departamento_lower"]
                    ):
                        continue

                    filas_visibles.append(fila)
                    sp_uds += fila["sp_uds"]
                    sp_pro += fila["sp_pro"]
                    tb_uds += fila["tb_uds"]
                    tb_pro += fila["tb_pro"]
                    sw_uds += fila["sw_uds"]
                    sw_pro += fila["sw_pro"]
                    ar_uds += fila["ar_uds"]
                    ar_srv += fila["ar_srv"]
                    mc_base += fila["mc_base"]
                    mc_uds += fila["mc_uds"]

                tabla_attach.rows = filas_visibles
                tabla_attach.update()

                sp_pct = (sp_pro / sp_uds * 100.0) if sp_uds > 0 else 0.0
                tb_pct = (tb_pro / tb_uds * 100.0) if tb_uds > 0 else 0.0
                sw_pct = (sw_pro / sw_uds * 100.0) if sw_uds > 0 else 0.0
                ar_pct = (ar_srv / ar_uds * 100.0) if ar_uds > 0 else 0.0
                mc_pct = (mc_uds / mc_base * 100.0) if mc_base > 0 else 0.0

                lbl_tot_sp.text = f"{sp_uds} / {sp_pro} ({formatear_pct(sp_pct)})"
                actualizar_color_attach_kpi(lbl_tot_sp, sp_pct, 80.0, 60.0)

                lbl_tot_tb.text = f"{tb_uds} / {tb_pro} ({formatear_pct(tb_pct)})"
                actualizar_color_attach_kpi(lbl_tot_tb, tb_pct, 60.0, 40.0)

                lbl_tot_sw.text = f"{sw_uds} / {sw_pro} ({formatear_pct(sw_pct)})"
                actualizar_color_attach_kpi(lbl_tot_sw, sw_pct, 60.0, 40.0)

                lbl_tot_ar.text = f"{ar_uds} / {ar_srv} ({formatear_pct(ar_pct)})"
                actualizar_color_attach_kpi(lbl_tot_ar, ar_pct, 60.0, 40.0)

                lbl_tot_mc.text = f"{mc_base} / {mc_uds} ({formatear_pct(mc_pct)})"
                actualizar_color_attach_kpi(lbl_tot_mc, mc_pct, 60.0, 40.0)

            def al_cambiar_check_vendedor(dpt: str):
                if attach_state["sincronizando_checks"]:
                    return
                sincronizar_estado_checkbox_dpt(dpt)
                refrescar_tabla_attach()

            def al_cambiar_check_dpt(dpt: str, valor):
                if attach_state["sincronizando_checks"]:
                    return
                marcado = valor is not False
                attach_state["sincronizando_checks"] = True
                try:
                    widgets_dpt[dpt].value = marcado
                    for uid in attach_state["uids_por_dpt"].get(dpt, []):
                        attach_state["checks_vend"][uid].value = marcado
                finally:
                    attach_state["sincronizando_checks"] = False
                refrescar_tabla_attach()

            def cambiar_todos_attach(marcado: bool):
                attach_state["sincronizando_checks"] = True
                try:
                    for chk_d in widgets_dpt.values():
                        chk_d.value = marcado
                    for chk_v in attach_state["checks_vend"].values():
                        chk_v.value = marcado
                finally:
                    attach_state["sincronizando_checks"] = False
                refrescar_tabla_attach()

            def reconstruir_filtros_attach():
                contenedor_filtros_attach.clear()
                attach_state["checks_vend"].clear()
                attach_state["uids_por_dpt"].clear()
                widgets_dpt.clear()

                df_m = attach_state["df_maestro"]
                if df_m.empty:
                    attach_state["filas_cache"] = []
                    with contenedor_filtros_attach:
                        ui.label("Carga un archivo BO en Inicio para detectar los vendedores del periodo.").classes(
                            "text-xs fx-muted col-span-full"
                        )
                    return

                with contenedor_filtros_attach:
                    for dpt, grp_dpt in df_m.groupby("departamento", sort=False):
                        dpt_str = str(dpt)
                        activos_cnt = int((grp_dpt["activo"] == 1).sum())
                        total_cnt = len(grp_dpt)
                        val_inicial = True if activos_cnt == total_cnt else (False if activos_cnt == 0 else None)

                        uids_dpt = []
                        with ui.card().classes("w-full fx-subpanel-inner p-2.5 gap-1"):
                            chk_dpt = ui.checkbox(
                                f"{dpt_str} ({total_cnt})",
                                value=val_inicial,
                                on_change=lambda e, d=dpt_str: al_cambiar_check_dpt(d, e.value),
                            ).props("dense color=primary").classes("font-bold text-sm fx-text")
                            widgets_dpt[dpt_str] = chk_dpt

                            with ui.expansion("Trabajadores", icon="people").props(
                                "dense header-class='text-xs fx-muted px-1'"
                            ).classes("w-full"):
                                with ui.column().classes("w-full gap-0.5 pl-1 pr-1 py-1 max-h-48 overflow-y-auto overflow-x-hidden"):
                                    for _, vend in grp_dpt.iterrows():
                                        uid = str(int(vend["idSAP"]))
                                        uids_dpt.append(uid)
                                        chk_v = ui.checkbox(
                                            f"{vend['nombreVendedor']} ({int(vend['idSAP'])})",
                                            value=bool(vend["activo"] == 1),
                                            on_change=lambda _, d=dpt_str: al_cambiar_check_vendedor(d),
                                        ).props("dense size=xs color=primary").classes("w-full text-xs fx-text")
                                        attach_state["checks_vend"][uid] = chk_v

                        attach_state["uids_por_dpt"][dpt_str] = uids_dpt

                recalcular_cache_attach()

            reconstruir_filtros_attach()

            # Configuración inicial de bloques visibles (siempre igual en cada sesión)
            modulos_attach_visibles = {
                "SP": True,
                "TB": True,
                "SW": True,
                "AR": True,
                "MC": False,
            }

            with ui.card().classes("w-full fx-card mm-kpi-card px-5 py-3"):
                with ui.row().classes("w-full flex-wrap justify-around gap-4 text-center"):
                    with ui.column().classes("items-center gap-0") as box_tot_sp:
                        ui.label("Total Smartphone (Uds/PRO)").classes("text-xs fx-muted font-bold")
                        lbl_tot_sp = ui.label("0 / 0 (0,0%)").classes("text-sm font-bold fx-neg")
                    with ui.column().classes("items-center gap-0") as box_tot_tb:
                        ui.label("Total Tablet (Uds/PRO)").classes("text-xs fx-muted font-bold")
                        lbl_tot_tb = ui.label("0 / 0 (0,0%)").classes("text-sm font-bold fx-neg")
                    with ui.column().classes("items-center gap-0") as box_tot_sw:
                        ui.label("Total Smartwatch (Uds/PRO)").classes("text-xs fx-muted font-bold")
                        lbl_tot_sw = ui.label("0 / 0 (0,0%)").classes("text-sm font-bold fx-neg")
                    with ui.column().classes("items-center gap-0") as box_tot_ar:
                        ui.label("Total Arranques (PC/ARR)").classes("text-xs fx-muted font-bold")
                        lbl_tot_ar = ui.label("0 / 0 (0,0%)").classes("text-sm font-bold fx-neg")
                    with ui.column().classes("items-center gap-0") as box_tot_mc:
                        ui.label("Total McAfee (Base/McA)").classes("text-xs fx-muted font-bold")
                        lbl_tot_mc = ui.label("0 / 0 (0,0%)").classes("text-sm font-bold fx-neg")
                    box_tot_mc.visible = False

            cols_base_attach = [
                {"name": "departamento", "label": "Departamento", "field": "departamento", "sortable": True, "align": "left"},
                {"name": "idSAP", "label": "SAP", "field": "idSAP", "sortable": True, "align": "left"},
                {"name": "nombreVendedor", "label": "Vendedor", "field": "nombreVendedor", "sortable": True, "align": "left"},
            ]

            cols_por_modulo = {
                "SP": [
                    {"name": "sp_uds", "label": "Venta smartphone", "field": "sp_uds", "sortable": True, "align": "right"},
                    {"name": "sp_pro", "label": "Venta protectores", "field": "sp_pro", "sortable": True, "align": "right"},
                    {"name": "sp_pct", "label": "% Attach", "field": "sp_pct", "sortable": True, "align": "right"},
                ],
                "TB": [
                    {"name": "tb_uds", "label": "Venta tablet", "field": "tb_uds", "sortable": True, "align": "right"},
                    {"name": "tb_pro", "label": "Venta protectores", "field": "tb_pro", "sortable": True, "align": "right"},
                    {"name": "tb_pct", "label": "% Attach", "field": "tb_pct", "sortable": True, "align": "right"},
                ],
                "SW": [
                    {"name": "sw_uds", "label": "Venta smartwatch", "field": "sw_uds", "sortable": True, "align": "right"},
                    {"name": "sw_pro", "label": "Venta protectores", "field": "sw_pro", "sortable": True, "align": "right"},
                    {"name": "sw_pct", "label": "% Attach", "field": "sw_pct", "sortable": True, "align": "right"},
                ],
                "AR": [
                    {"name": "ar_uds", "label": "Venta PC", "field": "ar_uds", "sortable": True, "align": "right"},
                    {"name": "ar_srv", "label": "Venta arranques", "field": "ar_srv", "sortable": True, "align": "right"},
                    {"name": "ar_pct", "label": "Venta %", "field": "ar_pct", "sortable": True, "align": "right"},
                ],
                "MC": [
                    {"name": "mc_base", "label": "Base McAfee", "field": "mc_base", "sortable": True, "align": "right"},
                    {"name": "mc_uds", "label": "Venta McAfee", "field": "mc_uds", "sortable": True, "align": "right"},
                    {"name": "mc_pct", "label": "% McAfee", "field": "mc_pct", "sortable": True, "align": "right"},
                ],
            }

            cajas_totales_modulo = {
                "SP": box_tot_sp,
                "TB": box_tot_tb,
                "SW": box_tot_sw,
                "AR": box_tot_ar,
                "MC": box_tot_mc,
            }

            def construir_columnas_attach() -> list[dict]:
                cols = list(cols_base_attach)
                for mod in ("SP", "TB", "SW", "AR", "MC"):
                    if modulos_attach_visibles.get(mod, False):
                        cols.extend(cols_por_modulo[mod])
                return cols

            def alternar_modulo_attach(modulo: str, visible: bool):
                modulos_attach_visibles[modulo] = visible
                cajas_totales_modulo[modulo].visible = visible
                activos = sum(1 for v in modulos_attach_visibles.values() if v)
                btn_modulos_attach.text = f"Cálculos visibles ({activos}/{len(modulos_attach_visibles)})"
                tabla_attach.columns = construir_columnas_attach()
                tabla_attach.update()

            with ui.element("div").props("id=tabla-attach-export").classes("w-full"):
                tabla_attach = ui.table(
                    columns=construir_columnas_attach(),
                    rows=[],
                    row_key="row_uid",
                    pagination=30,
                ).classes("w-full")

            tabla_attach.add_slot(
                "body-cell-departamento",
                '<q-td key="departamento" :props="props"><span class="inline-block px-2 py-0.5 rounded-full fx-badge-dpt font-bold text-xs">{{ props.row.departamento }}</span></q-td>',
            )
            tabla_attach.add_slot(
                "body-cell-idSAP",
                '<q-td key="idSAP" :props="props"><span class="inline-block px-2 py-0.5 rounded-full fx-badge-info font-bold text-xs">{{ props.row.idSAP }}</span></q-td>',
            )

            # Umbrales diferenciados: Smartphones (80% / 60%) vs Tablets, Smartwatch, Arranques y McAfee (60% / 40%)
            umbrales_por_col_pct = {
                "sp_pct": (80, 60),
                "tb_pct": (60, 40),
                "sw_pct": (60, 40),
                "ar_pct": (60, 40),
                "mc_pct": (60, 40),
            }
            for col_pct, (u_verde, u_amarillo) in umbrales_por_col_pct.items():
                tabla_attach.add_slot(
                    f"body-cell-{col_pct}",
                    f"""
                    <q-td key="{col_pct}" :props="props" :class="['text-right font-bold', props.row.{col_pct} >= {u_verde} ? 'fx-pos' : (props.row.{col_pct} >= {u_amarillo} ? 'fx-warn' : 'fx-neg')]">
                        {{{{ props.row.{col_pct}_txt }}}}
                    </q-td>
                    """,
                )

            refrescar_tabla_attach()

    # PESTAÑA 3B: GESTIÓN DE VENDEDORES
    def guardar_y_actualizar_vendedor(id_sap: int, nombre: str, departamento: str, activo: int = 1):
        client = ui.context.client
        nombre_limpio = str(nombre or "").strip()
        if not nombre_limpio:
            ui.notify("Indica el nombre del vendedor", type="warning")
            return
        estado["saps_eliminados"].discard(int(id_sap))
        guardar_vendedor_departamento(id_sap, nombre_limpio, departamento, activo)

        df_l = estado["df_lineas"]
        if not df_l.empty:
            df_l.loc[df_l["idVendedor"] == id_sap, "nombreVendedor"] = nombre_limpio
            _recalcular_df_fecha()

        attach_state["df_maestro"] = obtener_maestro_vendedores_activos_archivo()
        attach_state["dpts_vendedor"] = obtener_departamentos_vendedor()
        reconstruir_filtros_attach()
        actualizar_vista_vendedores()
        with client:
            ui.notify(f"Vendedor {id_sap} ({nombre_limpio}) asignado a {departamento}", type="positive")
        refrescar_gestion_vendedores_ui()

    def ejecutar_eliminacion_vendedor(id_sap: int, nombre: str):
        client = ui.context.client
        sap_int = int(id_sap)
        eliminar_vendedor_departamento(sap_int)
        estado["saps_eliminados"].add(sap_int)

        attach_state["df_maestro"] = obtener_maestro_vendedores_activos_archivo()
        reconstruir_filtros_attach()
        actualizar_vista_vendedores()
        with client:
            ui.notify(f"Vendedor {sap_int} ({nombre}) eliminado correctamente", type="negative")
        refrescar_gestion_vendedores_ui()

    # Diálogo de confirmación con verificación exacta de nombre
    vendedor_a_eliminar = {"idSAP": 0, "nombre": ""}

    with ui.dialog() as dialog_eliminar_vend, ui.card().classes("w-full max-w-md fx-card p-6 gap-4"):
        with ui.row().classes("items-center gap-2"):
            ui.icon("warning", size="sm").classes("fx-neg")
            lbl_del_titulo = ui.label("Eliminar vendedor").classes("text-lg font-bold fx-text")

        ui.label(
            "Esta acción eliminará al vendedor del maestro y dejará de aparecer en los cálculos de Attach."
        ).classes("text-xs fx-muted")

        with ui.column().classes("w-full fx-subpanel-inner p-3 gap-1"):
            ui.label("Para confirmar, escribe exactamente el nombre del vendedor:").classes("text-xs fx-muted")
            lbl_del_nombre_objetivo = ui.label("").classes("text-sm font-bold fx-neg select-all")

        def al_escribir_confirmacion_borrado(e):
            escrito = str(e.value or "").strip()
            esperado = vendedor_a_eliminar["nombre"].strip()
            if escrito == esperado and esperado != "":
                btn_confirmar_del.enable()
            else:
                btn_confirmar_del.disable()

        in_del_confirmar = (
            ui.input(
                placeholder="Escribe el nombre exacto aquí...",
                on_change=al_escribir_confirmacion_borrado,
            )
            .props("outlined dense autocomplete=off")
            .classes("w-full mm-input")
        )

        def confirmar_eliminacion_vendedor():
            if str(in_del_confirmar.value or "").strip() != vendedor_a_eliminar["nombre"].strip():
                return
            sap_del = vendedor_a_eliminar["idSAP"]
            nom_del = vendedor_a_eliminar["nombre"]
            dialog_eliminar_vend.close()
            ejecutar_eliminacion_vendedor(sap_del, nom_del)

        in_del_confirmar.on("keydown.enter", confirmar_eliminacion_vendedor)

        with ui.row().classes("w-full justify-end gap-2 pt-2"):
            ui.button("Cancelar", on_click=dialog_eliminar_vend.close).props("flat no-caps").classes(
                "mm-btn-outline px-4"
            )
            btn_confirmar_del = (
                ui.button("Eliminar definitivamente", icon="delete_forever", on_click=confirmar_eliminacion_vendedor)
                .props("unelevated color=negative no-caps")
                .classes("mm-btn-solid px-4")
            )
            btn_confirmar_del.disable()

    def abrir_dialogo_eliminar_vendedor(id_sap: int, nombre: str):
        vendedor_a_eliminar["idSAP"] = int(id_sap)
        vendedor_a_eliminar["nombre"] = str(nombre).strip()
        lbl_del_titulo.text = f"Eliminar vendedor · SAP {int(id_sap)}"
        lbl_del_nombre_objetivo.text = vendedor_a_eliminar["nombre"]
        in_del_confirmar.value = ""
        btn_confirmar_del.disable()
        dialog_eliminar_vend.open()

    def alternar_lista_otros_vendedores():
        estado["otros_vend_expandido"] = not estado["otros_vend_expandido"]
        refrescar_gestion_vendedores_ui()

    def refrescar_gestion_vendedores_ui():
        df_m = obtener_vendedor_departamento()
        dpts_disponibles = attach_state["dpts_vendedor"]
        sel_edit_dpt.options = dpts_disponibles
        sel_edit_dpt.update()

        contenedor_vend_otros.clear()
        with contenedor_vend_otros:
            df_otros = df_m[df_m["departamento"] == "OTROS"] if not df_m.empty else pd.DataFrame()
            if df_otros.empty:
                ui.label("No hay vendedores pendientes en OTROS.").classes("text-sm fx-muted")
            else:
                expandido = estado["otros_vend_expandido"]
                with ui.row().classes("w-full items-center justify-between flex-wrap gap-2"):
                    ui.label(f"Vendedores en OTROS pendientes de asignar departamento ({len(df_otros)}):").classes(
                        "text-base font-semibold fx-warn"
                    )
                    ui.button(
                        "Comprimir lista" if expandido else "Expandir lista",
                        icon="expand_less" if expandido else "expand_more",
                        on_click=alternar_lista_otros_vendedores,
                    ).props("flat dense size=sm no-caps").classes("mm-btn-outline px-3 text-xs")

                if expandido:
                    for _, row in df_otros.iterrows():
                        sap_cod = int(row["idSAP"])
                        vend_nom = str(row["nombreVendedor"])
                        with ui.row().classes(
                            "w-full items-center gap-3 fx-surface-row px-4 py-3 shadow-sm"
                        ):
                            ui.badge(str(sap_cod)).classes("mm-promo-badge font-bold px-3 py-1 rounded-full")
                            ui.label(vend_nom).classes("flex-1 font-medium fx-text")
                            sel_nuevo_dpt_vend = (
                                ui.select(dpts_disponibles, label="Departamento destino")
                                .props("outlined dense")
                                .classes("w-64 mm-input")
                            )

                            def asignar_vend_rapido(s=sap_cod, n=vend_nom, selector=sel_nuevo_dpt_vend):
                                if not selector.value:
                                    ui.notify("Selecciona primero un departamento", type="warning")
                                    return
                                guardar_y_actualizar_vendedor(s, n, str(selector.value), 1)

                            ui.button("Asignar", icon="check", on_click=asignar_vend_rapido).props(
                                "unelevated color=positive no-caps"
                            ).classes("mm-btn-solid text-white font-bold px-4")

                            ui.button(
                                icon="delete_outline",
                                on_click=lambda s=sap_cod, n=vend_nom: abrir_dialogo_eliminar_vendedor(s, n),
                            ).props("flat round dense color=negative").tooltip("Eliminar vendedor")

        if not df_m.empty:
            df_tabla = df_m.copy()
            df_tabla["row_uid"] = df_tabla["idSAP"].astype(str)
            tabla_maestro_vend.rows = df_tabla.to_dict("records")
        else:
            tabla_maestro_vend.rows = []
        tabla_maestro_vend.update()

    # Diálogo de edición rápida de vendedor
    vendedor_en_edicion = {"idSAP": 0}

    with ui.dialog() as dialog_editar_vend, ui.card().classes("w-full max-w-md fx-card p-6 gap-4"):
        lbl_edit_titulo = ui.label("Editar vendedor").classes("text-lg font-bold fx-text")
        in_edit_nom = ui.input("Nombre Vendedor").props("outlined dense").classes("w-full mm-input")
        sel_edit_dpt = (
            ui.select(attach_state["dpts_vendedor"], label="Departamento")
            .props("outlined dense")
            .classes("w-full mm-input")
        )
        chk_edit_activo = ui.checkbox("Activo por defecto", value=True).props("dense color=primary").classes("fx-text")

        def confirmar_edicion_vendedor():
            if not sel_edit_dpt.value or not str(in_edit_nom.value or "").strip():
                ui.notify("Completa el nombre y el departamento", type="warning")
                return
            guardar_y_actualizar_vendedor(
                vendedor_en_edicion["idSAP"],
                str(in_edit_nom.value),
                str(sel_edit_dpt.value),
                1 if chk_edit_activo.value else 0,
            )
            dialog_editar_vend.close()

        with ui.row().classes("w-full justify-end gap-2 pt-2"):
            ui.button("Cancelar", on_click=dialog_editar_vend.close).props("flat no-caps").classes("mm-btn-outline px-4")
            ui.button("Guardar cambios", icon="save", on_click=confirmar_edicion_vendedor).props(
                "unelevated color=primary no-caps"
            ).classes("mm-btn-solid px-4")

    def abrir_dialogo_edicion_vendedor(row_data: dict):
        sap = int(row_data["idSAP"])
        vendedor_en_edicion["idSAP"] = sap
        lbl_edit_titulo.text = f"Editar vendedor · SAP {sap}"
        in_edit_nom.value = str(row_data.get("nombreVendedor", ""))
        sel_edit_dpt.options = attach_state["dpts_vendedor"]
        sel_edit_dpt.value = str(row_data.get("departamento", "OTROS"))
        chk_edit_activo.value = bool(int(row_data.get("activo", 1)) == 1)
        dialog_editar_vend.open()

    with ui.tab_panel(tab_gestion_vend).classes("p-0"):
        with contenedor_tab():
            with ui.row().classes("w-full items-center justify-between flex-wrap gap-2"):
                ui.label("Gestión de Vendedores y Departamentos").classes("text-2xl font-bold fx-text")
                with ui.row().classes("items-center gap-2"):
                    ui.button(
                        "Gestionar Departamentos",
                        icon="chevron_right",
                        on_click=abrir_gestion_departamentos,
                    ).props("flat no-caps").classes("mm-btn-outline px-4 text-xs")
                    ui.button(
                        "Volver a Vendedores",
                        icon="arrow_back",
                        on_click=cerrar_gestion_vendedores,
                    ).props("flat no-caps").classes("mm-btn-outline px-4 text-xs")

            contenedor_vend_otros = ui.column().classes("w-full gap-2.5")

            cols_maestro_vend = [
                {"name": "departamento", "label": "Departamento", "field": "departamento", "sortable": True, "align": "left"},
                {"name": "idSAP", "label": "Código SAP", "field": "idSAP", "sortable": True, "align": "left"},
                {"name": "nombreVendedor", "label": "Nombre Vendedor", "field": "nombreVendedor", "sortable": True, "align": "left"},
                {"name": "activo", "label": "Activo", "field": "activo", "sortable": True, "align": "center"},
                {"name": "acciones", "label": "Acciones", "field": "acciones", "align": "center", "style": "width: 190px"},
            ]
            tabla_maestro_vend = ui.table(
                columns=cols_maestro_vend,
                rows=[],
                row_key="row_uid",
                pagination=20,
            ).classes("w-full")

            tabla_maestro_vend.on("editar_vend", lambda e: abrir_dialogo_edicion_vendedor(e.args))
            tabla_maestro_vend.on(
                "eliminar_vend",
                lambda e: abrir_dialogo_eliminar_vendedor(int(e.args["idSAP"]), str(e.args["nombreVendedor"])),
            )

            tabla_maestro_vend.add_slot(
                "body-cell-departamento",
                '<q-td key="departamento" :props="props"><span class="inline-block px-2.5 py-0.5 rounded-full fx-badge-dpt font-bold text-xs">{{ props.row.departamento }}</span></q-td>',
            )
            tabla_maestro_vend.add_slot(
                "body-cell-idSAP",
                '<q-td key="idSAP" :props="props"><span class="inline-block px-2.5 py-0.5 rounded-full fx-badge-info font-bold text-xs">{{ props.row.idSAP }}</span></q-td>',
            )
            tabla_maestro_vend.add_slot(
                "body-cell-activo",
                '<q-td key="activo" :props="props" class="text-center"><span :class="props.row.activo ? \'fx-pos font-bold\' : \'fx-muted\'">{{ props.row.activo ? "Sí" : "No" }}</span></q-td>',
            )
            tabla_maestro_vend.add_slot(
                "body-cell-acciones",
                """
                <q-td key="acciones" :props="props" class="text-center">
                    <div class="inline-flex items-center gap-1">
                        <q-btn
                            size="sm"
                            flat
                            dense
                            no-caps
                            icon="edit"
                            label="Editar"
                            style="color: var(--fx-accent)"
                            class="font-bold px-2"
                            @click.stop="$parent.$emit('editar_vend', props.row)"
                        />
                        <q-btn
                            size="sm"
                            flat
                            dense
                            no-caps
                            icon="delete"
                            label="Eliminar"
                            color="negative"
                            class="font-bold px-2"
                            @click.stop="$parent.$emit('eliminar_vend', props.row)"
                        />
                    </div>
                </q-td>
                """,
            )

    # PESTAÑA 3C: GESTIÓN DE DEPARTAMENTOS
    def refrescar_gestion_departamentos_ui():
        dpts_vend = obtener_departamentos_vendedor()
        attach_state["dpts_vendedor"] = dpts_vend
        tabla_dpts_vend.rows = [{"nombre": d} for d in dpts_vend]
        tabla_dpts_vend.update()

        dpts_cat = obtener_departamentos()
        tabla_dpts_cat.rows = dpts_cat
        tabla_dpts_cat.update()

    def crear_departamento_vendedor_ui():
        nom = str(in_nuevo_dpt_vend.value or "").strip().upper()
        if not nom:
            ui.notify("Indica el nombre del nuevo departamento de vendedores", type="warning")
            return
        guardar_departamento_vendedor(nom)
        in_nuevo_dpt_vend.value = ""
        refrescar_gestion_departamentos_ui()
        refrescar_gestion_vendedores_ui()
        ui.notify(f"Departamento de vendedores '{nom}' guardado", type="positive")

    def crear_departamento_catalogo_ui():
        if in_nuevo_dpt_cod.value is None or not str(in_nuevo_dpt_nom.value or "").strip():
            ui.notify("Indica el código numérico DPT y su nombre", type="warning")
            return
        cod = int(in_nuevo_dpt_cod.value)
        nom = str(in_nuevo_dpt_nom.value).strip().upper()
        guardar_departamento_catalogo(cod, nom)
        in_nuevo_dpt_cod.value = None
        in_nuevo_dpt_nom.value = ""
        sincronizar_selectores_dpt_catalogo()
        refrescar_gestion_departamentos_ui()
        ui.notify(f"Departamento BO {cod} - {nom} guardado", type="positive")

    with ui.tab_panel(tab_gestion_dpt).classes("p-0"):
        with contenedor_tab():
            with ui.row().classes("w-full items-center justify-between flex-wrap gap-2"):
                ui.label("Gestión de Departamentos").classes("text-2xl font-bold fx-text")
                ui.button(
                    "Volver",
                    icon="arrow_back",
                    on_click=cerrar_gestion_departamentos,
                ).props("flat no-caps").classes("mm-btn-outline px-4 text-xs")

            with ui.row().classes("w-full grid grid-cols-1 lg:grid-cols-2 gap-5 items-start"):
                # BLOQUE A: DEPARTAMENTOS DE VENDEDORES (ATTACH)
                with ui.column().classes("w-full gap-3"):
                    with ui.card().classes("w-full fx-card p-5 gap-3"):
                        ui.label("Departamentos de Vendedores (Attach)").classes("text-lg font-semibold fx-text")
                        ui.label(
                            "Añade secciones para clasificar vendedores (ej. GAMMA BLANCA, TELEVISION, MOVILIDAD...)."
                        ).classes("text-xs fx-muted")
                        with ui.row().classes("w-full gap-3 items-center"):
                            in_nuevo_dpt_vend = (
                                ui.input("Nombre departamento")
                                .props("outlined dense")
                                .classes("flex-1 mm-input")
                                .on("keydown.enter", crear_departamento_vendedor_ui)
                            )
                            ui.button("Añadir", icon="add", on_click=crear_departamento_vendedor_ui).props(
                                "unelevated color=primary no-caps"
                            ).classes("mm-btn-solid px-4")

                    tabla_dpts_vend = ui.table(
                        columns=[
                            {"name": "nombre", "label": "Departamento Vendedor", "field": "nombre", "sortable": True, "align": "left"},
                        ],
                        rows=[],
                        row_key="nombre",
                        pagination=15,
                    ).classes("w-full")
                    tabla_dpts_vend.add_slot(
                        "body-cell-nombre",
                        '<q-td key="nombre" :props="props"><span class="inline-block px-2.5 py-0.5 rounded-full fx-badge-dpt font-bold text-xs">{{ props.row.nombre }}</span></q-td>',
                    )

                # BLOQUE B: DEPARTAMENTOS NUMÉRICOS DE CATÁLOGO BO (DPT)
                with ui.column().classes("w-full gap-3"):
                    with ui.card().classes("w-full fx-card p-5 gap-3"):
                        ui.label("Departamentos de Catálogo BO (DPT)").classes("text-lg font-semibold fx-text")
                        ui.label(
                            "Añade o renombra códigos DPT numéricos para asignar nuevas FDPs en Lista FDPs."
                        ).classes("text-xs fx-muted")
                        with ui.row().classes("w-full gap-3 items-center"):
                            in_nuevo_dpt_cod = (
                                ui.number("Código DPT", format="%.0f")
                                .props("outlined dense")
                                .classes("w-32 mm-input")
                            )
                            in_nuevo_dpt_nom = (
                                ui.input("Nombre DPT")
                                .props("outlined dense")
                                .classes("flex-1 mm-input")
                                .on("keydown.enter", crear_departamento_catalogo_ui)
                            )
                            ui.button("Guardar", icon="save", on_click=crear_departamento_catalogo_ui).props(
                                "unelevated color=primary no-caps"
                            ).classes("mm-btn-solid px-4")

                    tabla_dpts_cat = ui.table(
                        columns=[
                            {"name": "dpt", "label": "DPT", "field": "dpt", "sortable": True, "align": "left"},
                            {"name": "nombre_dpt", "label": "Nombre Departamento", "field": "nombre_dpt", "sortable": True, "align": "left"},
                        ],
                        rows=[],
                        row_key="dpt",
                        pagination=15,
                    ).classes("w-full")
                    tabla_dpts_cat.add_slot(
                        "body-cell-dpt",
                        '<q-td key="dpt" :props="props"><span class="inline-block px-2.5 py-0.5 rounded-full fx-badge-info font-bold text-xs">{{ props.row.dpt }}</span></q-td>',
                    )

    # PESTAÑA 4: DETALLE DE TICKET INDIVIDUAL
    with ui.tab_panel(tab_ticket).classes("p-0"):
        with contenedor_tab():
            with ui.row().classes("w-full items-center justify-between"):
                ui.label("Desglose de Ticket").classes("text-2xl font-bold fx-text")
                ui.button(
                    "Volver a Vendedores",
                    icon="arrow_back",
                    on_click=volver_a_vendedores,
                ).props("flat no-caps").classes("mm-btn-outline px-4 text-xs")

            with ui.row().classes("w-full flex-wrap gap-4 items-stretch"):
                lbl_ticket_id = _tarjeta_kpi(
                    "Nº Global (Único)",
                    "Selecciona un ticket desde Análisis Vendedor",
                    "fx-accent",
                    extra_val="!text-lg font-mono",
                )

                with ui.card().classes(
                    "w-fit flex-auto fx-card mm-kpi-card px-6 py-4 flex flex-col items-center justify-center text-center gap-1"
                ):
                    ui.label("Fecha / Vendedor").classes("text-sm font-bold fx-muted text-center leading-tight whitespace-nowrap uppercase tracking-wide")
                    lbl_ticket_fecha = ui.label("-").classes("text-center text-2xl font-bold fx-text whitespace-nowrap")
                    lbl_ticket_vendedor = ui.label("-").classes("text-center text-sm font-medium fx-muted whitespace-nowrap")

                lbl_ticket_uds = _tarjeta_kpi("Unidades (Ctd)", "0", "fx-accent")
                lbl_ticket_total = _tarjeta_kpi("Total Ticket (VK-Brutto)", "0,00 €", "fx-pos")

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

            with ui.card().classes("w-full fx-card p-5 gap-3"):
                with ui.row().classes("w-full items-center justify-between flex-wrap gap-2"):
                    ui.label("Alta o edición manual en la base de datos SQLite").classes("text-lg font-semibold fx-text")
                    ui.button(
                        "Gestionar Departamentos",
                        icon="chevron_right",
                        on_click=abrir_gestion_departamentos,
                    ).props("flat dense size=sm no-caps").classes("mm-btn-outline px-3 py-1 text-xs")

                with ui.row().classes("w-full gap-3 items-center"):
                    in_fdp = ui.number("Código FDP", format="%.0f").props("outlined dense").classes("w-36 mm-input")
                    in_nom_fdp = ui.input("Nombre FDP").props("outlined dense").classes("flex-1 mm-input")
                    in_dpt = ui.select(opciones_dpt, label="Departamento").props("outlined dense").classes("w-72 mm-input")
                    ui.button("Guardar en BD", icon="save", on_click=alta_fdp).props("unelevated color=primary no-caps").classes("mm-btn-solid px-5")

            cols_cat = [
                {"name": "dpt", "label": "DPT", "field": "dpt", "sortable": True, "align": "left"},
                {"name": "nombre_dpt", "label": "Departamento", "field": "nombre_dpt", "sortable": True, "align": "left"},
                {"name": "fdp", "label": "FDP", "field": "fdp", "sortable": True, "align": "left"},
                {"name": "nombre_fdp", "label": "Nombre FDP", "field": "nombre_fdp", "sortable": True, "align": "left"},
            ]
            tabla_cat = ui.table(
                columns=cols_cat,
                rows=[],
                row_key="fdp",
                pagination=20,
            ).classes("w-full")

tabs.on_value_change(al_cambiar_pestana)

@app.on_shutdown
def al_cerrar_app():
    for clave in ("df_lineas", "df_fecha", "df_filtrado_bo", "df_filtrado_vend"):
        estado[clave] = pd.DataFrame()
    estado["indices_tickets"].clear()
    estado["indices_vendedores"].clear()
    estado["tickets_vendedor_cache"].clear()
    _CACHE_FECHAS_TICKET.clear()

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
        logger.info("Aplicación detenida por el usuario (KeyboardInterrupt).")