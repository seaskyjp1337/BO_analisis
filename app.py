import base64
import bisect
import io
import json
import logging
import re
import sys
from datetime import datetime
from functools import lru_cache
from pathlib import Path
import pandas as pd
from nicegui import app, events, run, ui
from core.bo_processor import procesar_bo
from core.calculadora_diaria import calcular_cuadro_diario, parsear_datos_diarios
from core.db_manager import (
    eliminar_vendedor_departamento,
    guardar_articulos_lote,
    guardar_departamento_catalogo,
    guardar_departamento_vendedor,
    guardar_fdp_en_catalogo,
    guardar_vendedor_departamento,
    guardar_vendedores_lote,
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
_TRANS_EUROS = str.maketrans({",": ".", ".": ","})

# --- 1. FORMATEO VECTORIZADO Y HELPERS DE DATOS ---
def formatear_euros(valor) -> str:
    if pd.isna(valor):
        return "0,00 €"
    return f"{float(valor):,.2f} €".translate(_TRANS_EUROS)

def formatear_entero(valor) -> str:
    return "0" if pd.isna(valor) else f"{int(valor):,}".replace(",", ".")

def formatear_pct(valor: float) -> str:
    return f"{float(valor):,.2f}%".replace(".", ",")

def formatear_euros_serie(s: pd.Series) -> pd.Series:
    return s.fillna(0.0).map("{:,.2f} €".format).str.translate(_TRANS_EUROS)

def formatear_entero_serie(s: pd.Series) -> pd.Series:
    return s.fillna(0).astype(int).map("{:,}".format).str.replace(",", ".", regex=False)

def formatear_pct_serie(s: pd.Series) -> pd.Series:
    return s.fillna(0.0).map("{:,.2f}%".format).str.replace(".", ",", regex=False)

def parsear_fecha_usuario(texto: str):
    limpio = str(texto or "").strip()
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(limpio, fmt).date()
        except ValueError:
            continue
    return None

def _parsear_numero_es(serie: pd.Series) -> pd.Series:
    if pd.api.types.is_numeric_dtype(serie):
        return pd.to_numeric(serie, errors="coerce").fillna(0.0)
    limpio = (
        serie.astype(str)
        .str.strip()
        .str.replace("€", "", regex=False)
        .str.replace(".", "", regex=False)
        .str.replace(",", ".", regex=False)
    )
    return pd.to_numeric(limpio, errors="coerce").fillna(0.0)

def procesar_archivo_beneficios(datos: bytes, nombre_archivo: str) -> pd.DataFrame:
    """Lee exportaciones TSS / SS (TSV/CSV con extensión .xls/.csv o Excel nativo) y normaliza Vend. (col G) y Beneficio (col S)."""
    df_raw = None
    for enc in ("cp1252", "utf-8-sig", "latin1"):
        for sep in ("\t", ";", ","):
            try:
                cand = pd.read_csv(io.BytesIO(datos), sep=sep, encoding=enc)
                if cand.shape[1] >= 19:
                    df_raw = cand
                    break
            except Exception:
                continue
        if df_raw is not None:
            break

    if df_raw is None:
        df_raw = pd.read_excel(io.BytesIO(datos))

    if df_raw.shape[1] < 19:
        raise ValueError(f"El archivo '{nombre_archivo}' no tiene las 19 columnas esperadas hasta la columna S (Beneficio).")

    cols_limpias = {str(c).strip().lower(): c for c in df_raw.columns}
    col_vend = cols_limpias.get("vend.", df_raw.columns[6])      # Columna G (índice 6)
    col_ben = cols_limpias.get("beneficio", df_raw.columns[18])  # Columna S (índice 18)
    col_fecha = cols_limpias.get("fecha", df_raw.columns[0])     # Columna A (índice 0)
    col_nom = cols_limpias.get("nombre vendedor", df_raw.columns[25] if df_raw.shape[1] > 25 else None)

    out = pd.DataFrame()
    out["idVendedor"] = pd.to_numeric(df_raw[col_vend], errors="coerce")
    out = out.dropna(subset=["idVendedor"]).copy()
    out["idVendedor"] = out["idVendedor"].astype(int)

    idx_validos = out.index
    out["beneficio"] = _parsear_numero_es(df_raw.loc[idx_validos, col_ben])
    out["fecha"] = pd.to_datetime(df_raw.loc[idx_validos, col_fecha], dayfirst=True, errors="coerce").dt.date
    if col_nom is not None:
        out["nombreVendedor"] = df_raw.loc[idx_validos, col_nom].fillna("").astype(str).str.strip()
    else:
        out["nombreVendedor"] = ""

    return out.reset_index(drop=True)

@lru_cache(maxsize=2)
def obtener_logo_svg_watermark_data_url(es_oscuro: bool) -> str:
    """Lee y cachea el logo SVG de assets como data URL para incrustarlo en el canvas."""
    candidatos = (
        ["MM_logo_white.svg", "MM_logo_red.svg", "MM_logo_black.svg"]
        if es_oscuro
        else ["MM_logo_red.svg", "MM_logo_black.svg", "MM_logo_white.svg"]
    )
    svg_path = next((ASSETS_DIR / n for n in candidatos if (ASSETS_DIR / n).exists()), None)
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

def _preparar_tabla(
    df: pd.DataFrame,
    claves: list[str],
    aggs: dict,
    ordenar_por: str | None = None,
    ascendente: bool = True,
) -> pd.DataFrame:
    """Agrupa, ordena y añade columnas formateadas vectorizadas para las tablas."""
    grp = df.groupby(claves, as_index=False, sort=(ordenar_por is None)).agg(**aggs)
    if ordenar_por:
        grp = grp.sort_values(by=ordenar_por, ascending=ascendente)

    for col in ("operaciones", "num_tickets", "unidades"):
        if col in grp.columns:
            grp[f"{col}_txt"] = formatear_entero_serie(grp[col])
    for col in ("venta_bruta", "ticket_medio"):
        if col in grp.columns:
            grp[f"{col}_txt"] = formatear_euros_serie(grp[col])
    return grp

def calcular_base_rendimiento_todos(
    df_fecha: pd.DataFrame,
    df_maestro: pd.DataFrame,
    reglas: dict[tuple[str, str], set[int]],
    df_tss_f: pd.DataFrame,
    df_ss_f: pd.DataFrame,
) -> list[dict]:
    """Calcula de forma vectorizada tanto Attach como Venta/Ticket Medio y Beneficio TSS/SS (1 fila por vendedor)."""
    if df_maestro.empty:
        return []

    base = df_maestro[["idSAP", "nombreVendedor", "departamento"]].copy()
    base["idSAP"] = base["idSAP"].astype(int)
    base["nombreVendedor"] = base["nombreVendedor"].astype(str)
    base["departamento"] = base["departamento"].astype(str)

    if df_fecha.empty:
        grp_vf = pd.DataFrame(columns=["idVendedor", "FDP", "unidades"])
        map_venta = pd.Series(dtype=float)
        map_tickets = pd.Series(dtype=int)
    else:
        grp_vf = (
            df_fecha.groupby(["idVendedor", "FDP"], as_index=False)["unidades"]
            .sum()
            .astype({"idVendedor": int, "FDP": int, "unidades": int})
        )
        grp_eco = df_fecha.groupby("idVendedor").agg(
            venta_bruta=("venta_bruta", "sum"),
            num_tickets=("ticket_unico", "nunique"),
        )
        map_venta = grp_eco["venta_bruta"]
        map_tickets = grp_eco["num_tickets"]

    map_tss = df_tss_f.groupby("idVendedor")["beneficio"].sum() if not df_tss_f.empty else pd.Series(dtype=float)
    map_ss = df_ss_f.groupby("idVendedor")["beneficio"].sum() if not df_ss_f.empty else pd.Series(dtype=float)

    base["venta_bruta"] = base["idSAP"].map(map_venta).fillna(0.0).astype(float)
    base["num_tickets"] = base["idSAP"].map(map_tickets).fillna(0).astype(int)
    base["ticket_medio"] = (base["venta_bruta"] / base["num_tickets"].replace(0, pd.NA)).fillna(0.0).round(2)

    base["venta_g_cash"] = base["idSAP"].map(map_tss).fillna(0.0).astype(float)
    base["venta_g_billing"] = base["idSAP"].map(map_ss).fillna(0.0).astype(float)
    base["beneficio_total"] = base["venta_g_cash"] + base["venta_g_billing"]
    base["pct_beneficio"] = (
        (base["beneficio_total"] / base["venta_bruta"].replace(0, pd.NA)) * 100.0
    ).fillna(0.0).round(2)

    base["venta_bruta_txt"] = formatear_euros_serie(base["venta_bruta"])
    base["ticket_medio_txt"] = formatear_euros_serie(base["ticket_medio"])
    base["beneficio_total_txt"] = formatear_euros_serie(base["beneficio_total"])
    base["venta_g_cash_txt"] = formatear_euros_serie(base["venta_g_cash"])
    base["venta_g_billing_txt"] = formatear_euros_serie(base["venta_g_billing"])
    base["pct_beneficio_txt"] = formatear_pct_serie(base["pct_beneficio"])

    def _serie_regla(kpi: str, tipo: str) -> pd.Series:
        fdps = reglas.get((kpi, tipo), set())
        if not fdps or grp_vf.empty:
            return pd.Series(0, index=base.index, dtype=int)
        sub = grp_vf[grp_vf["FDP"].isin(fdps)].groupby("idVendedor")["unidades"].sum()
        return base["idSAP"].map(sub).fillna(0).astype(int)

    def _calc_pct(srv: pd.Series, hw: pd.Series) -> pd.Series:
        return (srv / hw.replace(0, pd.NA) * 100.0).fillna(0.0).astype(float)

    base["sp_uds"] = _serie_regla("SMARTPHONE_PRO", "HARDWARE")
    base["tb_uds"] = _serie_regla("TABLET_PRO", "HARDWARE")
    base["sw_uds"] = _serie_regla("SMARTWATCH_PRO", "HARDWARE")
    base["ar_uds"] = _serie_regla("ARRANQUES", "HARDWARE")

    base["sp_pro"] = _serie_regla("SMARTPHONE_PRO", "SERVICIO")
    base["tb_pro"] = _serie_regla("TABLET_PRO", "SERVICIO")
    base["sw_pro"] = _serie_regla("SMARTWATCH_PRO", "SERVICIO")
    base["ar_srv"] = _serie_regla("ARRANQUES", "SERVICIO")

    es_info = base["departamento"] == "INFORMATICA"
    mc_srv_info = _serie_regla("MCAFEE_INFO", "SERVICIO")
    mc_srv_std = _serie_regla("MCAFEE", "SERVICIO")

    base["mc_uds"] = mc_srv_info.where(es_info, mc_srv_std)
    base["mc_base"] = (base["ar_uds"] + base["sp_uds"] + base["tb_uds"]).where(es_info, base["sp_uds"])

    for pref, num_col, den_col in (
        ("sp", "sp_pro", "sp_uds"),
        ("tb", "tb_pro", "tb_uds"),
        ("sw", "sw_pro", "sw_uds"),
        ("ar", "ar_srv", "ar_uds"),
        ("mc", "mc_uds", "mc_base"),
    ):
        pct = _calc_pct(base[num_col], base[den_col])
        base[f"{pref}_pct"] = pct
        base[f"{pref}_pct_txt"] = pct.map(lambda v: f"{float(v):,.1f}%".replace(".", ","))

    base["sap_str"] = base["idSAP"].astype(str)
    base["row_uid"] = base["sap_str"]
    base["tickets_visibles"] = [[] for _ in range(len(base))]
    base["total_tickets_vend"] = 0
    base["_loaded"] = False

    return base.to_dict("records")

# --- 2. HELPERS DE UI Y TEMPLATES QUASAR ---
def actualizar_color_kpi(etiqueta: ui.label, valor: float, clase_positiva: str):
    etiqueta.classes(remove=f"{clase_positiva} fx-neg", add="fx-neg" if valor < 0 else clase_positiva)

def actualizar_color_attach_kpi(etiqueta: ui.label, pct: float, umbral_verde: float, umbral_amarillo: float):
    clase = "fx-pos" if pct >= umbral_verde else ("fx-warn" if pct >= umbral_amarillo else "fx-neg")
    etiqueta.classes(remove="fx-pos fx-warn fx-neg fx-muted", add=clase)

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
        ui.label(titulo).classes(
            f"{cls_titulo} font-bold fx-muted text-center leading-tight whitespace-nowrap uppercase tracking-wide"
        )
        return ui.label(valor_inicial).classes(
            f"text-center {cls_valor} font-bold {clase_valor} whitespace-nowrap leading-tight {extra_val}".strip()
        )

def slot_badge(col: str, clase_badge: str) -> str:
    return (
        f'<q-td key="{col}" :props="props">'
        f'<span class="inline-block px-2.5 py-0.5 rounded-full {clase_badge} font-bold text-xs">'
        f'{{{{ props.row.{col} }}}}</span></q-td>'
    )

def slot_numero(col: str, clase_pos: str = "fx-pos") -> str:
    return (
        f'<q-td key="{col}" :props="props" '
        f':class="[\'text-right font-bold\', props.row.{col} < 0 ? \'fx-neg\' : \'{clase_pos}\']">'
        f'{{{{ props.row.{col}_txt }}}}</q-td>'
    )

def slot_celda_attach_compacta(col_pct: str, col_num: str, col_den: str, u_verde: int, u_amarillo: int) -> str:
    """Celda compacta en 2 líneas: arriba % grande coloreado y debajo 'serv / hw' en pequeño."""
    return (
        f'<q-td key="{col_pct}" :props="props" class="text-right leading-tight py-1.5">'
        f'<div :class="[\'font-bold text-sm\', props.row.{col_pct} >= {u_verde} ? \'fx-pos\' : '
        f'(props.row.{col_pct} >= {u_amarillo} ? \'fx-warn\' : \'fx-neg\')]">'
        f'{{{{ props.row.{col_pct}_txt }}}}</div>'
        f'<div class="text-[11px] fx-muted font-medium">'
        f'{{{{ props.row.{col_num} }}}} / {{{{ props.row.{col_den} }}}}'
        f'</div>'
        f'</q-td>'
    )

SLOT_CELDA_VENTA_COMPACTA = """
<q-td key="venta_bruta" :props="props" class="text-right leading-tight py-1.5">
    <div :class="['font-bold text-sm', props.row.venta_bruta < 0 ? 'fx-neg' : 'fx-text']">
        {{ props.row.venta_bruta_txt }}
    </div>
    <div class="text-[11px] fx-muted font-medium">
        TM: {{ props.row.ticket_medio_txt }}
    </div>
</q-td>
"""

SLOT_CELDA_BENEFICIO_COMPACTA = """
<q-td key="beneficio_total" :props="props" class="text-right leading-tight py-1.5">
    <div :class="['font-bold text-sm', props.row.beneficio_total < 0 ? 'fx-neg' : 'fx-pos']">
        {{ props.row.beneficio_total_txt }}
        <span class="text-xs font-semibold opacity-85">({{ props.row.pct_beneficio_txt }})</span>
    </div>
    <div class="text-[11px] fx-muted font-medium">
        Cash: <span class="fx-text font-semibold">{{ props.row.venta_g_cash_txt }}</span> ·
        Bill: <span class="fx-text font-semibold">{{ props.row.venta_g_billing_txt }}</span>
    </div>
</q-td>
"""

SLOT_TABLA_BO = """
<q-tr
    :props="props"
    class="cursor-pointer fx-row-hover"
    @click="props.expand = !props.expand; if (props.expand) $parent.$emit('expand_dpt', props.row.DPT)"
>
    <q-td auto-width class="text-center">
        <q-btn
            size="sm"
            round
            dense
            flat
            class="fx-muted"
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
                                    round
                                    dense
                                    flat
                                    class="fx-muted"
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
                                                <td class="py-1.5 px-2 font-bold fx-text">{{ art.idArticulo }}</td>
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
"""

SLOT_ACCIONES_VENDEDOR = """
<q-td key="acciones" :props="props" class="text-center">
    <div class="inline-flex items-center gap-1">
        <q-btn
            size="sm"
            flat
            dense
            no-caps
            icon="edit"
            label="Editar"
            class="fx-text font-bold px-2"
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
"""

# --- 3. PÁGINA PRINCIPAL ENCAPSULADA POR CLIENTE ---
@ui.page("/")
def main_page():
    estado = {
        "df_lineas": pd.DataFrame(),
        "df_fecha": pd.DataFrame(),
        "df_diario": pd.DataFrame(),
        "df_tss": pd.DataFrame(),
        "df_ss": pd.DataFrame(),
        "df_filtrado_bo": pd.DataFrame(),
        "indices_tickets": {},
        "indices_vendedores": {},
        "tickets_vendedor_cache": {},
        "cache_fechas_ticket": {},
        "sin_asignar": pd.DataFrame(),
        "fechas_unicas": [],
        "fecha_ini": None,
        "fecha_fin": None,
        "sincronizando_fecha": False,
        "catalogo_cargado": False,
        "ticket_activo": None,
        "tab_ticket_visible": False,
        "gestion_vend_abierta": False,
        "tab_gestion_vend_visible": False,
        "gestion_dpt_abierta": False,
        "tab_gestion_dpt_visible": False,
        "tab_calc_diaria_visible": False,
        "tab_attach_diario_visible": False,
        "tab_venta_diaria_visible": False,
        "otros_vend_expandido": True,
        "filtros_dpt_expandido": False,
        "saps_eliminados": set(),
    }

    def liberar_memoria_cliente():
        for clave in ("df_lineas", "df_fecha", "df_diario", "df_tss", "df_ss", "df_filtrado_bo"):
            estado[clave] = pd.DataFrame()
        estado["indices_tickets"].clear()
        estado["indices_vendedores"].clear()
        estado["tickets_vendedor_cache"].clear()
        estado["cache_fechas_ticket"].clear()

    ui.context.client.on_disconnect(liberar_memoria_cliente)

    def extraer_fecha_ticket(ticket_str: str) -> str:
        s = str(ticket_str)
        cache = estado["cache_fechas_ticket"]
        cached = cache.get(s)
        if cached is not None:
            return cached
        m = _RE_FECHA_TICKET.search(s)
        res = f"{m.group(3)}/{m.group(2)}/{m.group(1)}" if m else "-"
        cache[s] = res
        return res

    def _recalcular_df_fecha():
        df = estado["df_lineas"]
        f_ini, f_fin = estado["fecha_ini"], estado["fecha_fin"]
        if df.empty or f_ini is None or f_fin is None or df["fecha"].isna().all():
            estado["df_fecha"] = df
        else:
            estado["df_fecha"] = df[df["fecha"].between(f_ini, f_fin)]

    def _filtrar_beneficios_por_fecha(df_ben: pd.DataFrame) -> pd.DataFrame:
        if df_ben.empty:
            return df_ben
        f_ini, f_fin = estado["fecha_ini"], estado["fecha_fin"]
        if f_ini is None or f_fin is None or df_ben["fecha"].isna().all():
            return df_ben
        return df_ben[df_ben["fecha"].between(f_ini, f_fin)]

    def actualizar_opciones_dpt():
        df = estado["df_lineas"]
        opciones = {"TODOS": "Todos los departamentos"}
        if not df.empty:
            unicos = df[["DPT", "NOMBRE_DPT"]].drop_duplicates().sort_values("DPT")
            opciones.update({int(r.DPT): f"{int(r.DPT)} - {r.NOMBRE_DPT}" for r in unicos.itertuples(index=False)})
        sel_dpt.options = opciones
        if sel_dpt.value not in opciones:
            sel_dpt.value = "TODOS"

    def obtener_maestro_vendedores_activos_archivo() -> pd.DataFrame:
        df_l = estado["df_lineas"]
        if df_l.empty:
            return pd.DataFrame(columns=["idSAP", "nombreVendedor", "departamento", "activo"])
        saps_archivo = set(df_l["idVendedor"].dropna().astype(int).unique().tolist())
        df_m = obtener_vendedor_departamento()
        if df_m.empty:
            return df_m
        return df_m[df_m["idSAP"].astype(int).isin(saps_archivo)].copy()

    # --- CONTROL DE FILTRO DE FECHAS ---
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

    # --- LÓGICA DE ANÁLISIS BO ---
    def actualizar_kpis_beneficio_bo(venta_total_bo: float):
        df_tss_f = _filtrar_beneficios_por_fecha(estado["df_tss"])
        df_ss_f = _filtrar_beneficios_por_fecha(estado["df_ss"])
        total_beneficio = (
            (float(df_tss_f["beneficio"].sum()) if not df_tss_f.empty else 0.0)
            + (float(df_ss_f["beneficio"].sum()) if not df_ss_f.empty else 0.0)
        )
        pct_beneficio = (total_beneficio / venta_total_bo * 100.0) if venta_total_bo != 0 else 0.0

        kpi_bo_beneficio.text = formatear_euros(total_beneficio)
        actualizar_color_kpi(kpi_bo_beneficio, total_beneficio, "fx-pos")
        kpi_bo_pct_beneficio.text = formatear_pct(pct_beneficio)
        actualizar_color_kpi(kpi_bo_pct_beneficio, pct_beneficio, "fx-text")

    def actualizar_vista():
        df = estado["df_fecha"]
        if df.empty:
            tabla.rows = []
            tabla.update()
            kpi_venta.text = "0,00 €"
            actualizar_color_kpi(kpi_venta, 0.0, "fx-pos")
            actualizar_kpis_beneficio_bo(0.0)
            kpi_bo_ticket_medio.text = "0,00 €"
            actualizar_color_kpi(kpi_bo_ticket_medio, 0.0, "fx-text")
            kpi_fdps.text = f"0 / {len(estado['sin_asignar'])}"
            return

        valor_dpt = sel_dpt.value
        df_f = df if valor_dpt in (None, "TODOS") else df[df["DPT"] == int(valor_dpt)]

        texto = str(buscador.value or "").strip().lower()
        if texto:
            df_f = df_f[df_f["_search_bo"].str.contains(texto, regex=False, na=False)]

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
        tickets_bo = int(df_f["ticket_unico"].nunique()) if not df_f.empty else 0
        ticket_medio_bo = venta_total / tickets_bo if tickets_bo else 0.0

        kpi_venta.text = formatear_euros(venta_total)
        actualizar_color_kpi(kpi_venta, venta_total, "fx-pos")
        actualizar_kpis_beneficio_bo(venta_total)
        kpi_bo_ticket_medio.text = formatear_euros(ticket_medio_bo)
        actualizar_color_kpi(kpi_bo_ticket_medio, ticket_medio_bo, "fx-text")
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

    # --- LÓGICA DE VENDEDORES, BENEFICIOS (TSS / SS), ATTACH Y DETALLE TICKET ---
    def actualizar_vista_vendedores():
        df_l = estado["df_fecha"]
        df_tss_f = _filtrar_beneficios_por_fecha(estado["df_tss"])
        df_ss_f = _filtrar_beneficios_por_fecha(estado["df_ss"])

        estado["tickets_vendedor_cache"].clear()
        estado["indices_vendedores"] = df_l.groupby("idVendedor").indices if not df_l.empty else {}
        recalcular_cache_attach()

        total_tss = float(df_tss_f["beneficio"].sum()) if not df_tss_f.empty else 0.0
        total_ss = float(df_ss_f["beneficio"].sum()) if not df_ss_f.empty else 0.0
        total_beneficio = total_tss + total_ss

        kpi_vend_beneficio.text = formatear_euros(total_beneficio)
        actualizar_color_kpi(kpi_vend_beneficio, total_beneficio, "fx-pos")

        if df_l.empty:
            kpi_vend_activos.text = "0"
            kpi_vend_tickets.text = "0"
            kpi_vend_venta.text = "0,00 €"
            actualizar_color_kpi(kpi_vend_venta, 0.0, "fx-pos")
            kpi_vend_medio.text = "0,00 €"
            actualizar_color_kpi(kpi_vend_medio, 0.0, "fx-text")
            refrescar_tabla_attach()
            return

        total_tickets = int(df_l["ticket_unico"].nunique())
        total_venta = float(df_l["venta_bruta"].sum())
        ticket_medio_global = total_venta / total_tickets if total_tickets else 0.0

        kpi_vend_activos.text = formatear_entero(df_l["idVendedor"].nunique())
        kpi_vend_tickets.text = formatear_entero(total_tickets)
        kpi_vend_venta.text = formatear_euros(total_venta)
        actualizar_color_kpi(kpi_vend_venta, total_venta, "fx-pos")
        kpi_vend_medio.text = formatear_euros(ticket_medio_global)
        actualizar_color_kpi(kpi_vend_medio, ticket_medio_global, "fx-text")

        refrescar_tabla_attach()

    def expandir_vendedor(id_vend: int):
        df_f = estado["df_fecha"]
        for row in tabla_attach.rows:
            if row["idSAP"] == id_vend:
                if not row.get("_loaded"):
                    todos_tickets = estado["tickets_vendedor_cache"].get(id_vend)
                    if todos_tickets is None:
                        if df_f.empty:
                            todos_tickets = []
                        else:
                            idx_vend = estado["indices_vendedores"].get(id_vend)
                            df_vend = df_f.iloc[idx_vend] if idx_vend is not None else df_f[df_f["idVendedor"] == id_vend]

                            if df_vend.empty:
                                todos_tickets = []
                            else:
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
                    tabla_attach.update()
                break

    def cargar_mas_tickets_vendedor(id_vend: int):
        todos_tickets = estado["tickets_vendedor_cache"].get(id_vend, [])
        if not todos_tickets:
            return
        for row in tabla_attach.rows:
            if row["idSAP"] == id_vend:
                nuevo_limite = len(row.get("tickets_visibles", [])) + 100
                row["tickets_visibles"] = todos_tickets[:nuevo_limite]
                tabla_attach.update()
                break

    def _establecer_visibilidad_tab(tab_el: ui.tab, key_estado: str, clase_oculta: str, visible: bool):
        if estado[key_estado] == visible:
            return
        estado[key_estado] = visible
        if visible:
            tab_el.classes(remove=clase_oculta)
        else:
            tab_el.classes(add=clase_oculta)

    def abrir_gestion_vendedores():
        estado["gestion_vend_abierta"] = True
        refrescar_gestion_vendedores_ui()
        _establecer_visibilidad_tab(tab_gestion_vend, "tab_gestion_vend_visible", "tab-gestion-oculta", True)
        tabs.set_value(tab_gestion_vend)

    def cerrar_gestion_vendedores():
        estado["gestion_vend_abierta"] = False
        _establecer_visibilidad_tab(tab_gestion_vend, "tab_gestion_vend_visible", "tab-gestion-oculta", False)
        tabs.set_value(tab_vendedor)

    def abrir_gestion_departamentos():
        estado["gestion_dpt_abierta"] = True
        refrescar_gestion_departamentos_ui()
        _establecer_visibilidad_tab(tab_gestion_dpt, "tab_gestion_dpt_visible", "tab-dpt-oculta", True)
        tabs.set_value(tab_gestion_dpt)

    def cerrar_gestion_departamentos():
        estado["gestion_dpt_abierta"] = False
        _establecer_visibilidad_tab(tab_gestion_dpt, "tab_gestion_dpt_visible", "tab-dpt-oculta", False)
        tabs.set_value(tab_gestion_vend if estado["gestion_vend_abierta"] else tab_vendedor)

    def limpiar_detalle_ticket():
        estado["ticket_activo"] = None
        lbl_ticket_id.text = "Selecciona un ticket desde Análisis Vendedor"
        lbl_ticket_fecha.text = "-"
        lbl_ticket_vendedor.text = "-"
        lbl_ticket_uds.text = "0"
        actualizar_color_kpi(lbl_ticket_uds, 0, "fx-text")
        lbl_ticket_total.text = "0,00 €"
        actualizar_color_kpi(lbl_ticket_total, 0.0, "fx-pos")
        if tabla_ticket_detalle.rows:
            tabla_ticket_detalle.rows = []
            tabla_ticket_detalle.update()

    def volver_a_vendedores():
        limpiar_detalle_ticket()
        _establecer_visibilidad_tab(tab_ticket, "tab_ticket_visible", "tab-ticket-oculta", False)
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
        actualizar_color_kpi(lbl_ticket_uds, uds_ticket, "fx-text")
        lbl_ticket_total.text = formatear_euros(total_ticket)
        actualizar_color_kpi(lbl_ticket_total, total_ticket, "fx-pos")

        df_ticket["unidades_txt"] = formatear_entero_serie(df_ticket["unidades"])
        df_ticket["venta_bruta_txt"] = formatear_euros_serie(df_ticket["venta_bruta"])
        df_ticket["fdp_completo"] = df_ticket["FDP"].astype(str) + " - " + df_ticket["NOMBRE_FDP"].astype(str)

        tabla_ticket_detalle.rows = df_ticket[
            ["linea_id", "idArticulo", "nombreArticulo", "fdp_completo", "unidades", "unidades_txt", "venta_bruta", "venta_bruta_txt"]
        ].to_dict("records")
        tabla_ticket_detalle.update()

        _establecer_visibilidad_tab(tab_ticket, "tab_ticket_visible", "tab-ticket-oculta", True)
        tabs.set_value(tab_ticket)

    def al_cambiar_pestana(e=None):
        actual = e.value if e is not None else tabs.value
        btn_scroll_top.visible = actual not in (tab_inicio, "Inicio")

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
        _establecer_visibilidad_tab(
            tab_ticket, "tab_ticket_visible", "tab-ticket-oculta", estado["ticket_activo"] is not None
        )
        _establecer_visibilidad_tab(
            tab_gestion_vend,
            "tab_gestion_vend_visible",
            "tab-gestion-oculta",
            estado["gestion_vend_abierta"] or en_bloque_vendedores,
        )
        _establecer_visibilidad_tab(
            tab_gestion_dpt,
            "tab_gestion_dpt_visible",
            "tab-dpt-oculta",
            estado["gestion_dpt_abierta"] or en_bloque_vendedores,
        )

        en_bloque_seguimiento = actual in (
            tab_seguimiento,
            tab_calc_diaria,
            tab_attach_diario,
            tab_venta_diaria,
            "Seguimiento Diario",
            "Calculadora diaria",
            "Attach diario",
            "Venta x vendedor",
        )
        _establecer_visibilidad_tab(
            tab_calc_diaria, "tab_calc_diaria_visible", "tab-calc-diaria-oculta", en_bloque_seguimiento
        )
        _establecer_visibilidad_tab(
            tab_attach_diario, "tab_attach_diario_visible", "tab-attach-diario-oculta", en_bloque_seguimiento
        )
        _establecer_visibilidad_tab(
            tab_venta_diaria, "tab_venta_diaria_visible", "tab-venta-diaria-oculta", en_bloque_seguimiento
        )

        if en_bloque_vendedores or estado["gestion_vend_abierta"] or estado["gestion_dpt_abierta"]:
            grp_vendedores.classes(add="tab-group-active")
        else:
            grp_vendedores.classes(remove="tab-group-active")

        if en_bloque_seguimiento:
            grp_seguimiento.classes(add="tab-group-active")
        else:
            grp_seguimiento.classes(remove="tab-group-active")

        if actual in (tab_calc_diaria, "Calculadora diaria"):
            refrescar_calc_diaria()
        elif actual in (tab_gestion_vend, "Gestión Vendedores"):
            refrescar_gestion_vendedores_ui()
        elif actual in (tab_gestion_dpt, "Gestión Departamentos"):
            refrescar_gestion_departamentos_ui()
        elif actual in (tab_catalogo, "Lista FDPs") and not estado["catalogo_cargado"]:
            tabla_cat.rows = obtener_catalogo().to_dict("records")
            tabla_cat.update()
            estado["catalogo_cargado"] = True

    # --- GESTIÓN DE CATÁLOGO Y CARGA DE ARCHIVOS (BO / TSS / SS) ---
    def al_escribir_dpt(e):
        texto = "".join(c for c in str(e.args or "") if c.isdigit())[:3]
        if texto:
            num_dpt = int(texto)
            if num_dpt in sel_dpt.options:
                sel_dpt.value = num_dpt
                actualizar_vista()
        else:
            sel_dpt.value = "TODOS"
            actualizar_vista()

    def sincronizar_selectores_dpt_catalogo():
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
            df.loc[mask, "_search_bo"] = (
                df.loc[mask, "DPT"].astype(str) + " " +
                df.loc[mask, "NOMBRE_DPT"].fillna("") + " " +
                df.loc[mask, "FDP"].astype(str) + " " +
                df.loc[mask, "NOMBRE_FDP"].fillna("") + " " +
                df.loc[mask, "idArticulo"].fillna("") + " " +
                df.loc[mask, "nombreArticulo"].fillna("")
            ).str.lower()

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
            for row in df_999.itertuples(index=False):
                fdp_cod, fdp_nom = int(row.FDP), str(row.NOMBRE_FDP)
                with ui.row().classes("w-full items-center gap-3 fx-surface-row px-4 py-3 shadow-sm"):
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

    def _preparar_columnas_busqueda_df(df: pd.DataFrame) -> pd.DataFrame:
        df["_search_bo"] = (
            df["DPT"].astype(str) + " " +
            df["NOMBRE_DPT"].fillna("") + " " +
            df["FDP"].astype(str) + " " +
            df["NOMBRE_FDP"].fillna("") + " " +
            df["idArticulo"].fillna("") + " " +
            df["nombreArticulo"].fillna("")
        ).str.lower()

        df["_search_vend"] = (
            df["idVendedor"].astype(str) + " " +
            df["nombreVendedor"].fillna("") + " " +
            df["ticket_unico"].fillna("")
        ).str.lower()
        return df

    async def cargar_bo(e: events.UploadEventArguments):
        try:
            datos = await e.file.read()
            df_lineas, df_999, rango_fechas = await run.io_bound(procesar_bo, datos, e.file.name)
            df_lineas = await run.io_bound(_preparar_columnas_busqueda_df, df_lineas)
        except Exception as exc:
            ui.notify(f"Error al procesar '{e.file.name}': {exc}", type="negative", timeout=6000)
            return

        limpiar_detalle_ticket()
        estado["cache_fechas_ticket"].clear()
        estado["tickets_vendedor_cache"].clear()
        estado["df_lineas"] = df_lineas
        estado["indices_tickets"] = df_lineas.groupby("ticket_unico").indices
        estado["sin_asignar"] = df_999

        sel_dpt.value = "TODOS"
        actualizar_opciones_dpt()
        inicializar_controles_fecha()

        vendedores_archivo = (
            df_lineas[["idVendedor", "nombreVendedor"]]
            .dropna(subset=["idVendedor"])
            .drop_duplicates(subset=["idVendedor"])
        )
        nuevos_vendedores = [
            (
                int(row_v.idVendedor),
                str(row_v.nombreVendedor or f"VENDEDOR {int(row_v.idVendedor)}").strip(),
                "OTROS",
                1,
            )
            for row_v in vendedores_archivo.itertuples(index=False)
            if int(row_v.idVendedor) not in estado["saps_eliminados"]
        ]
        guardar_vendedores_lote(nuevos_vendedores)

        attach_state["df_maestro"] = obtener_maestro_vendedores_activos_archivo()
        reconstruir_filtros_attach()
        refrescar_gestion_vendedores_ui()

        lbl_archivo_activo.text = (
            f"BO activo: {e.file.name} ({rango_fechas} · {df_lineas['FDP'].nunique()} FDPs / {df_lineas['idArticulo'].nunique()} artículos)"
        )

        actualizar_vista()
        actualizar_vista_vendedores()
        refrescar_pendientes_ui()

        tabs.set_value(tab_analisis)
        ui.notify(
            f"""
            <div class="mm-notify-toast">
                <img src="/assets/jingdos.gif" class="mm-notify-gif" />
                <span>Cargado <strong>'{e.file.name}'</strong> correctamente</span>
            </div>
            """,
            type="positive",
            html=True,
            timeout=3500,
        )

    async def cargar_tss(e: events.UploadEventArguments):
        try:
            datos = await e.file.read()
            df_tss = await run.io_bound(procesar_archivo_beneficios, datos, e.file.name)
        except Exception as exc:
            ui.notify(f"Error al procesar TSS '{e.file.name}': {exc}", type="negative", timeout=6000)
            return

        estado["df_tss"] = df_tss
        total_tss = float(df_tss["beneficio"].sum()) if not df_tss.empty else 0.0
        lbl_tss_activo.text = f"TSS: {e.file.name} ({len(df_tss)} líneas · {formatear_euros(total_tss)})"
        actualizar_vista()
        actualizar_vista_vendedores()
        ui.notify(f"Archivo TSS '{e.file.name}' cargado ({formatear_euros(total_tss)})", type="positive")

    async def cargar_ss(e: events.UploadEventArguments):
        try:
            datos = await e.file.read()
            df_ss = await run.io_bound(procesar_archivo_beneficios, datos, e.file.name)
        except Exception as exc:
            ui.notify(f"Error al procesar SS '{e.file.name}': {exc}", type="negative", timeout=6000)
            return

        estado["df_ss"] = df_ss
        total_ss = float(df_ss["beneficio"].sum()) if not df_ss.empty else 0.0
        lbl_ss_activo.text = f"SS: {e.file.name} ({len(df_ss)} líneas · {formatear_euros(total_ss)})"
        actualizar_vista()
        actualizar_vista_vendedores()
        ui.notify(f"Archivo SS '{e.file.name}' cargado ({formatear_euros(total_ss)})", type="positive")

    def alta_fdp():
        if not in_fdp.value or not in_dpt.value:
            ui.notify("Indica código FDP y departamento", type="warning")
            return
        guardar_y_reclasificar(int(in_fdp.value), in_nom_fdp.value or "SIN DESCRIPCIÓN", int(in_dpt.value))

    # --- 4. CARGA DE RECURSOS Y ESTRUCTURA DE PÁGINA ---
    ui.add_head_html("""
    <script src="https://cdn.jsdelivr.net/npm/html2canvas@1.4.1/dist/html2canvas.min.js"></script>
    <link rel="stylesheet" href="/assets/styles.css">
    <script src="/assets/export_attach.js"></script>
    """)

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
                    ui.label("Dashboard ventas").classes(
                        "text-xl xl:text-2xl font-bold text-white tracking-tight whitespace-nowrap leading-none"
                    )

                with ui.row().classes("items-center gap-3 no-wrap shrink-0"):
                    with ui.tabs().classes("pill-tabs") as tabs:
                        tab_inicio = ui.tab("Inicio", icon="home")

                        with ui.element("div").classes("tab-group") as grp_seguimiento:
                            tab_seguimiento = ui.tab("Seguimiento Diario", icon="today")
                            tab_calc_diaria = ui.tab("Calculadora diaria", icon="calculate").classes("tab-calc-diaria-oculta")
                            tab_attach_diario = ui.tab("Attach diario", icon="trending_up").classes("tab-attach-diario-oculta")
                            tab_venta_diaria = ui.tab("Venta x vendedor", icon="person_search").classes("tab-venta-diaria-oculta")

                        tab_analisis = ui.tab("Análisis BO", icon="analytics")

                        with ui.element("div").classes("tab-group") as grp_vendedores:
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
            with contenedor_tab("items-center justify-center py-8 gap-6"):
                with ui.card().classes("w-full max-w-4xl fx-card mm-kpi-card p-8 gap-4 items-center"):
                    ui.label("1. Cargar informe BO").classes("text-2xl font-bold fx-text")
                    ui.label(
                        "Importa el archivo exportado desde BO para analizar las ventas por departamento"
                    ).classes("text-sm fx-muted text-center max-w-2xl")

                    ui.upload(
                        on_upload=cargar_bo,
                        auto_upload=True,
                        label="Arrastra o selecciona archivo .csv / .xlsx / .xls de BO",
                    ).props("flat").classes("w-full")

                    lbl_archivo_activo = ui.label("Ningún archivo .csv / .xlsx / .xls cargado todavía.").classes(
                        "text-xs fx-pill-muted px-4 py-1.5 rounded-full mt-1 font-bold"
                    )

                with ui.row().classes("w-full max-w-4xl grid grid-cols-1 md:grid-cols-2 gap-5 items-stretch"):
                    with ui.card().classes("w-full fx-card mm-kpi-card p-6 gap-3 items-center justify-between"):
                        ui.label("2. Importar archivo de venta para terceros sin stock (Garantia cash)").classes("text-lg font-bold fx-text text-center")
                        ui.label(
                            "Suma la columna S (Beneficio) por vendedor (columna G) para calcular venta garantias cash."
                        ).classes("text-xs fx-muted text-center")
                        ui.upload(
                            on_upload=cargar_tss,
                            auto_upload=True,
                            label="Seleccionar archivo ventas terceros sin stock (.xls / .csv)",
                        ).props("flat").classes("w-full")
                        lbl_tss_activo = ui.label("TSS: Sin cargar").classes(
                            "text-xs fx-pill-muted px-3 py-1 rounded-full font-bold"
                        )

                    with ui.card().classes("w-full fx-card mm-kpi-card p-6 gap-3 items-center justify-between"):
                        ui.label("3. Importar archivo de venta de suscripciones (Garantia billing)").classes("text-lg font-bold fx-text text-center")
                        ui.label(
                            "Suma la columna S (Beneficio) por vendedor (columna G) para calcular venta garantias billing."
                        ).classes("text-xs fx-muted text-center")
                        ui.upload(
                            on_upload=cargar_ss,
                            auto_upload=True,
                            label="Seleccionar archivo garantias suscripciones (.xls / .csv)",
                        ).props("flat").classes("w-full")
                        lbl_ss_activo = ui.label("SS: Sin cargar").classes(
                            "text-xs fx-pill-muted px-3 py-1 rounded-full font-bold"
                        )

        # PESTAÑA 1B: SEGUIMIENTO DIARIO Y SUBPESTAÑAS
        with ui.tab_panel(tab_seguimiento).classes("p-0"):
            with contenedor_tab("items-center justify-center py-16"):
                ui.label("WIP").classes("text-3xl font-bold fx-muted")

      # CALCULADORA DIARIA (DATOS DIARIOS POR FDP)
        with ui.tab_panel(tab_calc_diaria).classes("p-0"):
            with contenedor_tab("gap-4"):
                with ui.card().classes("w-full fx-card p-4 gap-3"):
                    with ui.row().classes("w-full items-center justify-between flex-wrap gap-3"):
                        ui.label("SEGUIMIENTO KPI's · CALCULADORA DIARIA").classes("text-lg font-bold fx-text")
                        with ui.row().classes("items-center gap-2"):
                            ui.button(
                                "Calcular",
                                icon="calculate",
                                on_click=lambda: cargar_datos_diarios_texto(),
                            ).props("unelevated color=primary no-caps").classes("mm-btn-solid px-4 text-sm")
                            ui.button(
                                "Recalcular objetivos",
                                icon="refresh",
                                on_click=lambda: refrescar_calc_diaria(),
                            ).props("flat no-caps").classes("mm-btn-outline px-4 text-sm")

                    with ui.element("div").classes("w-full") as wrap_datos_diarios:
                        exp_datos_diarios = (
                            ui.expansion(
                                "Datos diarios por FDP (pasa el cursor para editar)",
                                icon="edit_note",
                                value=True,
                            )
                            .props("dense header-class='text-xs font-bold fx-muted px-2 py-1 min-h-[32px]'")
                            .classes("w-full fx-subpanel-inner rounded-lg")
                        )
                        with exp_datos_diarios:
                            in_datos_diarios = (
                                ui.textarea(
                                    placeholder="Pega aquí los datos diarios por FDP (separados por tabuladores)",
                                )
                                .props("outlined dense rows=4")
                                .classes("w-full mm-input font-mono text-xs pt-1")
                            )

                    wrap_datos_diarios.on("mouseenter", lambda: exp_datos_diarios.set_value(True))
                    wrap_datos_diarios.on(
                        "mouseleave",
                        lambda: exp_datos_diarios.set_value(False) if not estado["df_diario"].empty else None,
                    )

                    with ui.row().classes("w-full grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-6 gap-2.5"):
                        calc_obj_venta = ui.number("Obj. Venta (€)", value=164000, format="%.0f").props("outlined dense").classes("mm-input")
                        calc_obj_gplus_pct = ui.number("Obj. G+ (%)", value=2.8, format="%.2f").props("outlined dense").classes("mm-input")
                        calc_obj_trc_pct = ui.number("Obj. TRC (%)", value=10.0, format="%.1f").props("outlined dense").classes("mm-input")
                        calc_imp_fin = ui.number("Importe Financiado (€)", value=0, format="%.0f").props("outlined dense").classes("mm-input")
                        calc_obj_repsol = ui.number("Obj. Repsol", value=0, format="%.0f").props("outlined dense").classes("mm-input")
                        calc_vta_repsol = ui.number("Venta Repsol", value=0, format="%.0f").props("outlined dense").classes("mm-input")

                contenedor_calc_diaria = ui.column().classes("w-full gap-4")

                def _mapa_fdp_dpt() -> dict[int, int]:
                    df_cat = obtener_catalogo()
                    if df_cat.empty:
                        return {}
                    return dict(zip(df_cat["fdp"].astype(int), df_cat["dpt"].astype(int)))

                def cargar_datos_diarios_texto():
                    texto = str(in_datos_diarios.value or "").strip()
                    if not texto:
                        ui.notify("Pega primero los datos diarios en el cuadro de texto", type="warning")
                        return
                    df_d = parsear_datos_diarios(texto, mapa_fdp_dpt=_mapa_fdp_dpt())
                    if df_d.empty:
                        ui.notify("No se detectaron filas válidas con código FDP", type="warning")
                        return
                    estado["df_diario"] = df_d
                    in_datos_diarios.value = ""  # <-- Limpia el cuadro de texto tras calcular
                    exp_datos_diarios.set_value(False)
                    refrescar_calc_diaria()
                    ui.notify(f"Cargadas {len(df_d)} FDPs del informe diario", type="positive")
                    exp_datos_diarios.set_value(False)
                    refrescar_calc_diaria()
                    ui.notify(f"Cargadas {len(df_d)} FDPs del informe diario", type="positive", group=False)

                def _color_ratio(val: float, obj: float) -> str:
                    if val >= obj:
                        return "fx-pos"
                    if val >= obj * 0.8:
                        return "fx-warn"
                    return "fx-neg"

                def refrescar_calc_diaria():
                    res = calcular_cuadro_diario(
                        estado["df_diario"],
                        obj_venta=float(calc_obj_venta.value or 0.0),
                        obj_beneficio_gplus_pct=float(calc_obj_gplus_pct.value or 0.0) / 100.0,
                        obj_trc_pct=float(calc_obj_trc_pct.value or 0.0) / 100.0,
                        importe_financiado=float(calc_imp_fin.value or 0.0),
                        obj_repsol=float(calc_obj_repsol.value or 0.0),
                        venta_repsol=float(calc_vta_repsol.value or 0.0),
                    )
                    k = res["kpis"]
                    contenedor_calc_diaria.clear()
                    with contenedor_calc_diaria:
                        # Fila superior de KPIs principales
                        with ui.row().classes("w-full grid grid-cols-2 lg:grid-cols-4 gap-3 items-stretch"):
                            with ui.card().classes("fx-card mm-kpi-card p-3.5 gap-1"):
                                ui.label("OBJETIVO VENTA vs BRUTA").classes("text-[11px] font-bold fx-muted uppercase")
                                ui.label(f"{formatear_euros(k['venta_bruta'])} / {formatear_euros(k['obj_venta'])}").classes("text-base font-bold fx-text")
                                ui.label(f"Neto: {formatear_euros(k['venta_neta'])} · Desv: {formatear_pct(k['desv_venta'] * 100)}").classes(
                                    f"text-xs font-bold {'fx-pos' if k['desv_venta'] >= 0 else 'fx-neg'}"
                                )

                            with ui.card().classes("fx-card mm-kpi-card p-3.5 gap-1"):
                                ui.label("BENEFICIO G+ / % GARANTÍAS").classes("text-[11px] font-bold fx-muted uppercase")
                                ui.label(f"{formatear_euros(k['beneficio_gplus'])}").classes("text-base font-bold fx-pos")
                                ui.label(f"Obj: {formatear_euros(k['obj_beneficio_gplus'])} · % Gar: {formatear_pct(k['pct_garantias'] * 100)}").classes(
                                    f"text-xs font-bold {_color_ratio(k['pct_garantias'], float(calc_obj_gplus_pct.value or 0.0) / 100.0)}"
                                )

                            with ui.card().classes("fx-card mm-kpi-card p-3.5 gap-1"):
                                ui.label("TRC (FINANCIACIÓN)").classes("text-[11px] font-bold fx-muted uppercase")
                                ui.label(f"{formatear_pct(k['pct_trc'] * 100)} (Obj {formatear_pct(k['obj_trc_pct'] * 100)})").classes(
                                    f"text-base font-bold {_color_ratio(k['pct_trc'], k['obj_trc_pct'])}"
                                )
                                ui.label(f"Financiado: {formatear_euros(k['importe_financiado'])} · Desv: {formatear_euros(k['desv_financiado_eur'])}").classes("text-xs fx-muted")

                            with ui.card().classes("fx-card mm-kpi-card p-3.5 gap-1"):
                                ui.label("ATTACHABLE McAfee / Office").classes("text-[11px] font-bold fx-muted uppercase")
                                ui.label(f"{k['uds_mcafee']} uds ({formatear_pct(k['pct_mcafee'] * 100)})").classes(
                                    f"text-base font-bold {_color_ratio(k['pct_mcafee'], k['obj_mcafee_pct'])}"
                                )
                                ui.label(f"Base: {k['attachable_mc']} · Obj: {k['obj_mc_uds']:.0f} · Office 365: {k['uds_office']}").classes("text-xs fx-muted")

                        # Bloques centrales: Unidades, Protectores / Arranques y Powerbank / Precarga
                        with ui.row().classes("w-full grid grid-cols-1 lg:grid-cols-3 gap-3 items-stretch"):
                            with ui.card().classes("fx-card p-3.5 gap-1.5"):
                                ui.label("VENTA UNIDADES").classes("text-xs font-bold fx-muted uppercase")
                                for etq, val in (
                                    ("SMARTPHONE", k["uds_sp"]),
                                    ("TABLETS", k["uds_tb"]),
                                    ("SMARTWATCH", k["uds_sw"]),
                                    ("UNIDADES PC", k["uds_pc"]),
                                ):
                                    with ui.row().classes("w-full justify-between items-center text-sm border-b border-black/5 dark:border-white/5 py-0.5"):
                                        ui.label(etq).classes("fx-text font-semibold")
                                        ui.label(str(val)).classes("font-bold fx-info")

                            with ui.card().classes("fx-card p-3.5 gap-1.5"):
                                ui.label("PROTECTORES Y ARRANQUES").classes("text-xs font-bold fx-muted uppercase")
                                for p in k["protectores"]:
                                    with ui.row().classes("w-full justify-between items-center text-sm border-b border-black/5 dark:border-white/5 py-0.5"):
                                        ui.label(f"{p['nombre']} (Obj {int(p['obj']*100)}%)").classes("fx-text font-semibold")
                                        ui.label(f"{p['uds']} uds · {formatear_pct(p['ratio'] * 100)}").classes(
                                            f"font-bold {_color_ratio(p['ratio'], p['obj'])}"
                                        )
                                arr = k["arranques"]
                                with ui.row().classes("w-full justify-between items-center text-sm pt-0.5"):
                                    ui.label(f"ARRANQUES (Obj {int(arr['obj_pct']*100)}%)").classes("fx-text font-semibold")
                                    ui.label(f"{arr['uds']} uds · {formatear_pct(arr['ratio'] * 100)} · {formatear_euros(arr['venta'])}").classes(
                                        f"font-bold {_color_ratio(arr['ratio'], arr['obj_pct'])}"
                                    )

                            with ui.card().classes("fx-card p-3.5 gap-1.5"):
                                ui.label("POWERBANK / PRECARGA / SERVICIOS").classes("text-xs font-bold fx-muted uppercase")
                                with ui.row().classes("w-full justify-between text-sm border-b border-black/5 dark:border-white/5 py-0.5"):
                                    ui.label("POWERBANK").classes("fx-text font-semibold")
                                    ui.label(f"{k['uds_pb']} uds · {formatear_euros(k['venta_pb'])}").classes("font-bold fx-text")
                                with ui.row().classes("w-full justify-between text-sm border-b border-black/5 dark:border-white/5 py-0.5"):
                                    ui.label("PRECARGA").classes("fx-text font-semibold")
                                    ui.label(f"{k['uds_precarga']} uds · {formatear_pct(k['attach_precarga'] * 100)}").classes("font-bold fx-text")
                                with ui.row().classes("w-full justify-between text-sm pt-0.5"):
                                    ui.label("REPSOL").classes("fx-text font-semibold")
                                    ui.label(f"{int(k['venta_repsol'])} / Obj {int(k['obj_repsol'])}").classes("font-bold fx-text")

                        # Tabla de departamentos con Profit real y objetivos
                        filas_tabla = []
                        for f in res["departamentos"]:
                            filas_tabla.append({
                                "departamento": f["departamento"],
                                "planta": f"P{f['planta']}",
                                "venta_bruta_txt": formatear_euros(f["venta_bruta"]),
                                "venta_neta_txt": formatear_euros(f["venta_neta"]),
                                "venta_gplus_txt": formatear_euros(f["venta_gplus"]),
                                "profit": f["profit"],
                                "profit_txt": formatear_euros(f["profit"]),
                                "profit_rate": f["profit_rate"],
                                "profit_rate_txt": formatear_pct(f["profit_rate"] * 100),
                                "num_garantias": f["num_garantias"],
                                "attachable": f["attachable"],
                                "ar_pct_txt": formatear_pct(f["ar_pct"] * 100),
                                "obj_ratio_txt": formatear_pct(f["obj_ratio_gplus"] * 100),
                                "obj_eur_txt": formatear_euros(f["obj_eur_gplus"]),
                                "peso_txt": formatear_pct(f["peso_ratio"] * 100),
                            })

                        cols_calc = [
                            {"name": "planta", "label": "Planta", "field": "planta", "align": "center"},
                            {"name": "departamento", "label": "Departamento", "field": "departamento", "align": "left"},
                            {"name": "venta_bruta_txt", "label": "Venta Bruta", "field": "venta_bruta_txt", "align": "right"},
                            {"name": "venta_neta_txt", "label": "Venta Neta", "field": "venta_neta_txt", "align": "right"},
                            {"name": "venta_gplus_txt", "label": "Venta G+", "field": "venta_gplus_txt", "align": "right"},
                            {"name": "profit", "label": "Profit G+", "field": "profit", "align": "right"},
                            {"name": "profit_rate", "label": "Profit Rate", "field": "profit_rate", "align": "right"},
                            {"name": "num_garantias", "label": "Nº Gar.", "field": "num_garantias", "align": "right"},
                            {"name": "attachable", "label": "Attachable", "field": "attachable", "align": "right"},
                            {"name": "ar_pct_txt", "label": "AR %", "field": "ar_pct_txt", "align": "right"},
                            {"name": "obj_ratio_txt", "label": "Obj. Ratio G+", "field": "obj_ratio_txt", "align": "right"},
                            {"name": "obj_eur_txt", "label": "Obj. € G+", "field": "obj_eur_txt", "align": "right"},
                            {"name": "peso_txt", "label": "Peso %", "field": "peso_txt", "align": "right"},
                        ]
                        t_calc = ui.table(columns=cols_calc, rows=filas_tabla, row_key="departamento", pagination=20).classes("w-full")
                        t_calc.add_slot("body-cell-profit", slot_numero("profit", "fx-pos"))
                        t_calc.add_slot("body-cell-profit_rate", slot_numero("profit_rate", "fx-pos"))

                refrescar_calc_diaria()

        with ui.tab_panel(tab_attach_diario).classes("p-0"):
            with contenedor_tab("items-center justify-center py-16"):
                ui.label("WIP").classes("text-3xl font-bold fx-muted")

        with ui.tab_panel(tab_venta_diaria).classes("p-0"):
            with contenedor_tab("items-center justify-center py-16"):
                ui.label("WIP").classes("text-3xl font-bold fx-muted")

        # PESTAÑA 2: ANÁLISIS BO
        with ui.tab_panel(tab_analisis).classes("p-0"):
            with contenedor_tab():
                with ui.row().classes("w-full flex-wrap gap-4 items-stretch"):
                    with ui.card().classes(
                        "flex-1 min-w-[320px] fx-card mm-kpi-card px-5 py-3.5 gap-2 justify-between"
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
                    kpi_bo_beneficio = _tarjeta_kpi("Beneficio Generado", "0,00 €", "fx-pos")
                    kpi_bo_pct_beneficio = _tarjeta_kpi("% Beneficio / Venta", "0,00%", "fx-text")
                    kpi_bo_ticket_medio = _tarjeta_kpi("Ticket Medio Global", "0,00 €", "fx-text")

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
                    ).props("outlined clearable debounce=250").classes("flex-1 mm-search-pill")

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
                tabla.add_slot("body", SLOT_TABLA_BO)

        # PESTAÑA 3: ANÁLISIS POR VENDEDOR (TABLA ÚNICA COMPACTA)
        with ui.tab_panel(tab_vendedor).classes("p-0"):
            with contenedor_tab("gap-4"):
                with ui.row().classes("w-full grid grid-cols-1 md:grid-cols-4 gap-4 items-stretch"):
                    kpi_vend_venta = _tarjeta_kpi(
                        "Venta Total Vendedores", "0,00 €", "fx-pos", extra_card="h-full w-full", compacta=True
                    )
                    kpi_vend_tickets = _tarjeta_kpi(
                        "Tickets Generados", "0", "fx-text", extra_card="h-full w-full", compacta=True
                    )
                    kpi_vend_medio = _tarjeta_kpi(
                        "Ticket Medio Global", "0,00 €", "fx-text", extra_card="h-full w-full", compacta=True
                    )
                    kpi_vend_beneficio = _tarjeta_kpi(
                        "Beneficio Generado", "0,00 €", "fx-pos", extra_card="h-full w-full", compacta=True
                    )

                attach_state = {
                    "df_maestro": obtener_maestro_vendedores_activos_archivo(),
                    "dpts_vendedor": obtener_departamentos_vendedor(),
                    "reglas": obtener_reglas_attach(),
                    "filas_cache": [],
                    "checks_vend": {},
                    "meta_vend": {},
                    "uids_por_dpt": {},
                    "expansions_dpt": {},
                    "cards_dpt": {},
                    "sincronizando_checks": False,
                }
                widgets_dpt = {}

                def alternar_panel_departamentos():
                    estado["filtros_dpt_expandido"] = not estado["filtros_dpt_expandido"]
                    abierto = estado["filtros_dpt_expandido"]
                    contenedor_filtros_attach.visible = abierto
                    btn_toggle_dpts.props(f"icon={'expand_less' if abierto else 'expand_more'}")

                with ui.card().classes("w-full fx-card px-4 py-3 gap-2.5"):
                    with ui.row().classes("w-full items-center justify-between flex-wrap gap-3"):
                        with ui.row().classes("items-center gap-2.5 flex-wrap"):
                            btn_toggle_dpts = (
                                ui.button(
                                    icon="expand_more",
                                    on_click=alternar_panel_departamentos,
                                )
                                .props("flat dense round size=sm")
                                .classes("fx-text")
                                .tooltip("Mostrar u ocultar el listado de departamentos")
                            )
                            ui.label("Departamentos:").classes(
                                "text-xs font-bold fx-muted uppercase tracking-wide"
                            )
                            lbl_resumen_dpts = ui.label("Sin datos cargados").classes(
                                "text-xs font-bold fx-text fx-pill-muted px-3 py-1 rounded-full"
                            )

                        with ui.row().classes("items-center gap-2 flex-wrap"):
                            with ui.input(
                                placeholder="Buscar vendedor, SAP o dpt...",
                                on_change=lambda _: filtrar_checkboxes_attach(),
                            ).props("outlined dense clearable debounce=200").classes(
                                "w-64 sm:w-80 mm-search-pill"
                            ) as buscador_attach_vendedor:
                                ui.tooltip(
                                    "Separa varios términos con ',' (ej. INFORMATICA, 56937)"
                                ).classes("mm-search-tooltip")

                            ui.button(
                                "Todos",
                                icon="check_box",
                                on_click=lambda: cambiar_todos_attach(True),
                            ).props("flat dense color=positive no-caps").classes("font-bold px-2.5 py-1 text-xs rounded-lg")
                            ui.button(
                                "Ninguno",
                                icon="check_box_outline_blank",
                                on_click=lambda: cambiar_todos_attach(False),
                            ).props("flat dense color=grey no-caps").classes("font-bold px-2.5 py-1 text-xs rounded-lg")

                    contenedor_filtros_attach = ui.element("div").classes(
                        "w-full grid grid-cols-1 sm:grid-cols-2 md:grid-cols-3 lg:grid-cols-5 gap-2 pt-1 items-start"
                    )
                    contenedor_filtros_attach.visible = False

                async def exportar_rendimiento_a_portapapeles():
                    es_oscuro = bool(modo_oscuro.value)
                    logo_data_url = obtener_logo_svg_watermark_data_url(es_oscuro)
                    res = await ui.run_javascript(
                        f"window.exportarTablaPortapapeles('tabla-rendimiento-export', {json.dumps(logo_data_url)}, {json.dumps(es_oscuro)})",
                        timeout=15.0,
                    )
                    if isinstance(res, dict) and res.get("ok"):
                        ui.notify(res.get("msg", "Imagen copiada al portapapeles"), type="positive")
                    else:
                        detalle = res.get("msg", "Error al exportar imagen") if isinstance(res, dict) else "Error al exportar imagen"
                        ui.notify(detalle, type="warning")

                modulos_visibles = {
                    "VTA": True,
                    "BEN": True,
                    "SP": True,
                    "TB": True,
                    "SW": True,
                    "AR": True,
                    "MC": False,
                }

                with ui.row().classes("w-full items-center justify-between flex-wrap gap-3 pt-1"):
                    ui.label("RENDIMIENTO x VENDEDOR").classes("text-lg font-bold fx-text tracking-tight")
                    with ui.row().classes("items-center gap-2.5 flex-wrap"):
                        ui.button(
                            "Copiar imagen",
                            icon="content_copy",
                            on_click=exportar_rendimiento_a_portapapeles,
                        ).props("unelevated color=primary no-caps").classes(
                            "mm-btn-solid px-4 py-1.5 text-sm"
                        ).tooltip("Copiar tabla al portapapeles con sello CONFIDENTIAL")

                        activos_init = sum(1 for v in modulos_visibles.values() if v)
                        with ui.button(f"Columnas ({activos_init}/{len(modulos_visibles)})", icon="view_column").props(
                            "flat no-caps"
                        ).classes("mm-btn-outline px-3.5 py-1.5 text-sm") as btn_modulos_attach:
                            with ui.menu().props("auto-close=false").classes("mm-menu-card p-3 min-w-[260px]"):
                                ui.label("Bloques económicos").classes(
                                    "text-[11px] font-bold fx-muted uppercase tracking-wide pb-1"
                                )
                                with ui.column().classes("w-full gap-1.5 pb-2"):
                                    for cod_mod, lbl_mod, val_init in (
                                        ("VTA", "Venta Total / Ticket Medio", True),
                                        ("BEN", "Beneficio (G Cash / G+ Billing)", True),
                                    ):
                                        ui.checkbox(
                                            lbl_mod,
                                            value=val_init,
                                            on_change=lambda e, m=cod_mod: alternar_modulo_rendimiento(m, bool(e.value)),
                                        ).props("dense color=primary").classes("text-xs font-bold fx-text")

                                ui.separator().classes("my-1.5 opacity-20")
                                ui.label("Bloques Attach").classes(
                                    "text-[11px] font-bold fx-muted uppercase tracking-wide pb-1"
                                )
                                with ui.column().classes("w-full gap-1.5"):
                                    for cod_mod, lbl_mod, val_init in (
                                        ("SP", "Smartphone (Protectores)", True),
                                        ("TB", "Tablet (Protectores)", True),
                                        ("SW", "Smartwatch (Protectores)", True),
                                        ("AR", "Arranques PC", True),
                                        ("MC", "McAfee", False),
                                    ):
                                        ui.checkbox(
                                            lbl_mod,
                                            value=val_init,
                                            on_change=lambda e, m=cod_mod: alternar_modulo_rendimiento(m, bool(e.value)),
                                        ).props("dense color=primary").classes("text-xs font-bold fx-text")

                def actualizar_resumen_dpts():
                    total_dpts = len(attach_state["uids_por_dpt"])
                    if total_dpts == 0:
                        lbl_resumen_dpts.text = "Sin datos cargados"
                        return

                    activos_nombres = []
                    for dpt_str, uids in attach_state["uids_por_dpt"].items():
                        marcados = sum(1 for uid in uids if attach_state["checks_vend"][uid].value)
                        card = attach_state["cards_dpt"].get(dpt_str)
                        if card is not None:
                            if marcados > 0:
                                card.classes(add="mm-dpt-chip-active")
                            else:
                                card.classes(remove="mm-dpt-chip-active")
                        if marcados == len(uids) and marcados > 0:
                            activos_nombres.append(dpt_str)
                        elif marcados > 0:
                            activos_nombres.append(f"{dpt_str} ({marcados}/{len(uids)})")

                    if not activos_nombres:
                        lbl_resumen_dpts.text = f"0 de {total_dpts} activos"
                    elif len(activos_nombres) <= 3:
                        lbl_resumen_dpts.text = f"{', '.join(activos_nombres)} ({len(activos_nombres)}/{total_dpts})"
                    else:
                        lbl_resumen_dpts.text = f"{len(activos_nombres)} de {total_dpts} departamentos activos"

                def filtrar_checkboxes_attach():
                    raw = str(buscador_attach_vendedor.value or "").strip().lower()
                    terminos = [t.strip() for t in raw.split(",") if t.strip()]

                    if terminos and not estado["filtros_dpt_expandido"]:
                        estado["filtros_dpt_expandido"] = True
                        contenedor_filtros_attach.visible = True
                        btn_toggle_dpts.props("icon=expand_less")

                    for dpt_str, uids in attach_state["uids_por_dpt"].items():
                        coincidencias_dpt = 0
                        for uid in uids:
                            chk = attach_state["checks_vend"][uid]
                            meta = attach_state["meta_vend"][uid]
                            coincide = not terminos or any(
                                t in meta["nombre_lower"] or t in meta["sap_str"] or t in meta["dpt_lower"]
                                for t in terminos
                            )
                            chk.visible = coincide
                            if coincide:
                                coincidencias_dpt += 1

                        card_dpt = attach_state["cards_dpt"].get(dpt_str)
                        exp_dpt = attach_state["expansions_dpt"].get(dpt_str)
                        if card_dpt is not None:
                            card_dpt.visible = (coincidencias_dpt > 0) or (not terminos)
                        if exp_dpt is not None:
                            exp_dpt.value = bool(terminos and coincidencias_dpt > 0)

                def recalcular_cache_attach():
                    df_tss_f = _filtrar_beneficios_por_fecha(estado["df_tss"])
                    df_ss_f = _filtrar_beneficios_por_fecha(estado["df_ss"])
                    attach_state["filas_cache"] = calcular_base_rendimiento_todos(
                        estado["df_fecha"],
                        attach_state["df_maestro"],
                        attach_state["reglas"],
                        df_tss_f,
                        df_ss_f,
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
                    actualizar_resumen_dpts()
                    cache = attach_state["filas_cache"]
                    if not cache:
                        tabla_attach.rows = []
                        tabla_attach.update()
                        for lbl, uv, ua in (
                            (lbl_tot_sp, 80.0, 60.0),
                            (lbl_tot_tb, 60.0, 40.0),
                            (lbl_tot_sw, 60.0, 40.0),
                            (lbl_tot_ar, 60.0, 40.0),
                            (lbl_tot_mc, 60.0, 40.0),
                        ):
                            lbl.text = "0 / 0 (0,0%)"
                            actualizar_color_attach_kpi(lbl, 0.0, uv, ua)
                        lbl_tot_ben_barra.text = "0,00 € (0,00%)"
                        actualizar_color_kpi(lbl_tot_ben_barra, 0.0, "fx-pos")
                        return

                    checks_v = attach_state["checks_vend"]
                    filas_visibles = [
                        fila for fila in cache
                        if (chk := checks_v.get(fila["row_uid"])) is not None and chk.value
                    ]

                    tabla_attach.rows = filas_visibles
                    tabla_attach.update()

                    vta_sel = sum(f["venta_bruta"] for f in filas_visibles)
                    ben_sel = sum(f["beneficio_total"] for f in filas_visibles)
                    pct_ben_sel = (ben_sel / vta_sel * 100.0) if vta_sel != 0 else 0.0
                    lbl_tot_ben_barra.text = f"{formatear_euros(ben_sel)} ({formatear_pct(pct_ben_sel)})"
                    actualizar_color_kpi(lbl_tot_ben_barra, ben_sel, "fx-pos")

                    sp_uds = sum(f["sp_uds"] for f in filas_visibles)
                    sp_pro = sum(f["sp_pro"] for f in filas_visibles)
                    tb_uds = sum(f["tb_uds"] for f in filas_visibles)
                    tb_pro = sum(f["tb_pro"] for f in filas_visibles)
                    sw_uds = sum(f["sw_uds"] for f in filas_visibles)
                    sw_pro = sum(f["sw_pro"] for f in filas_visibles)
                    ar_uds = sum(f["ar_uds"] for f in filas_visibles)
                    ar_srv = sum(f["ar_srv"] for f in filas_visibles)
                    mc_base = sum(f["mc_base"] for f in filas_visibles)
                    mc_uds = sum(f["mc_uds"] for f in filas_visibles)

                    for lbl, den, num, uv, ua in (
                        (lbl_tot_sp, sp_uds, sp_pro, 80.0, 60.0),
                        (lbl_tot_tb, tb_uds, tb_pro, 60.0, 40.0),
                        (lbl_tot_sw, sw_uds, sw_pro, 60.0, 40.0),
                        (lbl_tot_ar, ar_uds, ar_srv, 60.0, 40.0),
                        (lbl_tot_mc, mc_base, mc_uds, 60.0, 40.0),
                    ):
                        pct = (num / den * 100.0) if den > 0 else 0.0
                        lbl.text = f"{den} / {num} ({f'{pct:,.1f}%'.replace('.', ',')})"
                        actualizar_color_attach_kpi(lbl, pct, uv, ua)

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
                    attach_state["meta_vend"].clear()
                    attach_state["uids_por_dpt"].clear()
                    attach_state["expansions_dpt"].clear()
                    attach_state["cards_dpt"].clear()
                    widgets_dpt.clear()

                    df_m = attach_state["df_maestro"]
                    if df_m.empty:
                        attach_state["filas_cache"] = []
                        actualizar_resumen_dpts()
                        with contenedor_filtros_attach:
                            ui.label("Carga un archivo desde BO en Inicio para detectar los vendedores del periodo.").classes(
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
                            with ui.element("div").classes("w-full mm-dpt-chip px-2.5 py-1.5") as card_dpt:
                                attach_state["cards_dpt"][dpt_str] = card_dpt
                                with ui.row().classes("w-full items-center justify-between no-wrap"):
                                    chk_dpt = ui.checkbox(
                                        f"{dpt_str} ({total_cnt})",
                                        value=val_inicial,
                                        on_change=lambda e, d=dpt_str: al_cambiar_check_dpt(d, e.value),
                                    ).props("dense size=xs color=primary").classes("font-bold text-xs fx-text")
                                    widgets_dpt[dpt_str] = chk_dpt

                                with ui.expansion("Trabajadores", icon="people").props(
                                    "dense header-class='text-[11px] fx-muted px-0.5 py-0 min-h-[24px]'"
                                ).classes("w-full") as exp_dpt:
                                    attach_state["expansions_dpt"][dpt_str] = exp_dpt
                                    with ui.column().classes("w-full gap-0.5 pl-1 pr-1 py-1 max-h-44 overflow-y-auto overflow-x-hidden"):
                                        for vend in grp_dpt.itertuples(index=False):
                                            sap_int = int(vend.idSAP)
                                            uid = str(sap_int)
                                            nom_str = str(vend.nombreVendedor)
                                            uids_dpt.append(uid)
                                            chk_v = ui.checkbox(
                                                f"{nom_str} ({sap_int})",
                                                value=bool(vend.activo == 1),
                                                on_change=lambda _, d=dpt_str: al_cambiar_check_vendedor(d),
                                            ).props("dense size=xs color=primary").classes("w-full text-xs fx-text")
                                            attach_state["checks_vend"][uid] = chk_v
                                            attach_state["meta_vend"][uid] = {
                                                "nombre_lower": nom_str.lower(),
                                                "sap_str": uid,
                                                "dpt_lower": dpt_str.lower(),
                                            }

                            attach_state["uids_por_dpt"][dpt_str] = uids_dpt

                    filtrar_checkboxes_attach()
                    recalcular_cache_attach()
                    actualizar_resumen_dpts()

                reconstruir_filtros_attach()

                with ui.card().classes("w-full fx-card px-5 py-2.5"):
                    with ui.row().classes("w-full flex-wrap justify-around gap-4 text-center"):
                        with ui.column().classes("items-center gap-0") as box_tot_ben:
                            ui.label("Total Beneficio Selección").classes("text-xs fx-muted font-bold")
                            lbl_tot_ben_barra = ui.label("0,00 € (0,00%)").classes("text-sm font-bold fx-pos")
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

                cols_base_rendimiento = [
                    {"name": "expand", "label": "", "field": "expand", "align": "center", "style": "width: 42px"},
                    {"name": "departamento", "label": "Dpt", "field": "departamento", "sortable": True, "align": "left"},
                    {"name": "idSAP", "label": "SAP", "field": "idSAP", "sortable": True, "align": "left"},
                    {"name": "nombreVendedor", "label": "Vendedor", "field": "nombreVendedor", "sortable": True, "align": "left"},
                ]

                cols_por_modulo = {
                    "VTA": [
                        {"name": "venta_bruta", "label": "Venta / TM", "field": "venta_bruta", "sortable": True, "align": "right"},
                    ],
                    "BEN": [
                        {"name": "beneficio_total", "label": "Beneficio (TSS / SS)", "field": "beneficio_total", "sortable": True, "align": "right"},
                    ],
                    "SP": [
                        {"name": "sp_pct", "label": "Smartphone", "field": "sp_pct", "sortable": True, "align": "right"},
                    ],
                    "TB": [
                        {"name": "tb_pct", "label": "Tablet", "field": "tb_pct", "sortable": True, "align": "right"},
                    ],
                    "SW": [
                        {"name": "sw_pct", "label": "Smartwatch", "field": "sw_pct", "sortable": True, "align": "right"},
                    ],
                    "AR": [
                        {"name": "ar_pct", "label": "Arranques", "field": "ar_pct", "sortable": True, "align": "right"},
                    ],
                    "MC": [
                        {"name": "mc_pct", "label": "McAfee", "field": "mc_pct", "sortable": True, "align": "right"},
                    ],
                }

                cajas_totales_modulo = {
                    "BEN": box_tot_ben,
                    "SP": box_tot_sp,
                    "TB": box_tot_tb,
                    "SW": box_tot_sw,
                    "AR": box_tot_ar,
                    "MC": box_tot_mc,
                }

                def construir_columnas_rendimiento() -> list[dict]:
                    cols = list(cols_base_rendimiento)
                    for mod in ("VTA", "BEN", "SP", "TB", "SW", "AR", "MC"):
                        if modulos_visibles.get(mod, False):
                            cols.extend(cols_por_modulo[mod])
                    return cols

                def alternar_modulo_rendimiento(modulo: str, visible: bool):
                    modulos_visibles[modulo] = visible
                    if modulo in cajas_totales_modulo:
                        cajas_totales_modulo[modulo].visible = visible
                    activos = sum(1 for v in modulos_visibles.values() if v)
                    btn_modulos_attach.text = f"Columnas ({activos}/{len(modulos_visibles)})"
                    tabla_attach.columns = construir_columnas_rendimiento()
                    tabla_attach.update()

                with ui.element("div").props("id=tabla-rendimiento-export").classes("w-full"):
                    tabla_attach = ui.table(
                        columns=construir_columnas_rendimiento(),
                        rows=[],
                        row_key="row_uid",
                        pagination=30,
                    ).classes("w-full")

                tabla_attach.add_slot(
                    "body-cell-expand",
                    """
                    <q-td key="expand" :props="props" class="text-center">
                        <q-btn
                            size="sm"
                            round
                            dense
                            flat
                            class="fx-muted"
                            @click.stop="props.expand = !props.expand; if (props.expand) $parent.$emit('expand_vend', props.row.idSAP)"
                            :icon="props.expand ? 'expand_less' : 'expand_more'"
                        />
                    </q-td>
                    """,
                )
                tabla_attach.add_slot("body-cell-departamento", slot_badge("departamento", "fx-badge-dpt"))
                tabla_attach.add_slot("body-cell-idSAP", slot_badge("idSAP", "fx-badge-info"))
                tabla_attach.add_slot("body-cell-venta_bruta", SLOT_CELDA_VENTA_COMPACTA)
                tabla_attach.add_slot("body-cell-beneficio_total", SLOT_CELDA_BENEFICIO_COMPACTA)

                for col_pct, col_num, col_den, u_verde, u_amarillo in (
                    ("sp_pct", "sp_pro", "sp_uds", 80, 60),
                    ("tb_pct", "tb_pro", "tb_uds", 60, 40),
                    ("sw_pct", "sw_pro", "sw_uds", 60, 40),
                    ("ar_pct", "ar_srv", "ar_uds", 60, 40),
                    ("mc_pct", "mc_uds", "mc_base", 60, 40),
                ):
                    tabla_attach.add_slot(
                        f"body-cell-{col_pct}",
                        slot_celda_attach_compacta(col_pct, col_num, col_den, u_verde, u_amarillo),
                    )

                tabla_attach.add_slot(
                    "body-end",
                    """
                    <q-tr v-if="props.expand" :props="props" class="bg-transparent">
                        <q-td colspan="100%" class="p-2">
                            <div class="mx-6 my-1 p-4 fx-subpanel-inner max-h-96 overflow-y-auto">
                                <div v-if="!props.row._loaded" class="text-xs fx-muted py-2">Cargando tickets...</div>
                                <template v-else-if="props.row.tickets_visibles.length === 0">
                                    <div class="text-xs fx-muted py-2">Este vendedor no tiene tickets en el periodo seleccionado.</div>
                                </template>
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
                                            @click.stop="$parent.$emit('cargar_mas_tickets', props.row.idSAP)"
                                        />
                                    </div>
                                </template>
                            </div>
                        </q-td>
                    </q-tr>
                    """,
                )

                tabla_attach.on("expand_vend", lambda e: expandir_vendedor(int(e.args)))
                tabla_attach.on("cargar_mas_tickets", lambda e: cargar_mas_tickets_vendedor(int(e.args)))
                tabla_attach.on("ver_ticket", lambda e: abrir_detalle_ticket(e.args))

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
                mask_v = df_l["idVendedor"] == id_sap
                df_l.loc[mask_v, "nombreVendedor"] = nombre_limpio
                df_l.loc[mask_v, "_search_vend"] = (
                    df_l.loc[mask_v, "idVendedor"].astype(str) + " " +
                    df_l.loc[mask_v, "nombreVendedor"].fillna("") + " " +
                    df_l.loc[mask_v, "ticket_unico"].fillna("")
                ).str.lower()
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
                        for row in df_otros.itertuples(index=False):
                            sap_cod = int(row.idSAP)
                            vend_nom = str(row.nombreVendedor)
                            with ui.row().classes("w-full items-center gap-3 fx-surface-row px-4 py-3 shadow-sm"):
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
                with ui.row().classes("w-full items-center justify-between flex-wrap gap-3"):
                    ui.label("Gestión de Vendedores y Departamentos").classes("text-2xl font-bold fx-text")
                    with ui.row().classes("items-center gap-3 flex-wrap"):
                        kpi_vend_activos = _tarjeta_kpi(
                            "Vendedores Activos", "0", "fx-info", compacta=True
                        )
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

                tabla_maestro_vend.add_slot("body-cell-departamento", slot_badge("departamento", "fx-badge-dpt"))
                tabla_maestro_vend.add_slot("body-cell-idSAP", slot_badge("idSAP", "fx-badge-info"))
                tabla_maestro_vend.add_slot(
                    "body-cell-activo",
                    '<q-td key="activo" :props="props" class="text-center"><span :class="props.row.activo ? \'fx-pos font-bold\' : \'fx-muted\'">{{ props.row.activo ? "Sí" : "No" }}</span></q-td>',
                )
                tabla_maestro_vend.add_slot("body-cell-acciones", SLOT_ACCIONES_VENDEDOR)

        # PESTAÑA 3C: GESTIÓN DE DEPARTAMENTOS
        def refrescar_gestion_departamentos_ui():
            dpts_vend = obtener_departamentos_vendedor()
            attach_state["dpts_vendedor"] = dpts_vend
            tabla_dpts_vend.rows = [{"nombre": d} for d in dpts_vend]
            tabla_dpts_vend.update()

            tabla_dpts_cat.rows = obtener_departamentos()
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
                        tabla_dpts_vend.add_slot("body-cell-nombre", slot_badge("nombre", "fx-badge-dpt"))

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
                        tabla_dpts_cat.add_slot("body-cell-dpt", slot_badge("dpt", "fx-badge-info"))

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
                        "fx-text",
                        extra_val="!text-lg font-mono",
                    )

                    with ui.card().classes(
                        "w-fit flex-auto fx-card mm-kpi-card px-6 py-4 flex flex-col items-center justify-center text-center gap-1"
                    ):
                        ui.label("Fecha / Vendedor").classes(
                            "text-sm font-bold fx-muted text-center leading-tight whitespace-nowrap uppercase tracking-wide"
                        )
                        lbl_ticket_fecha = ui.label("-").classes("text-center text-2xl font-bold fx-text whitespace-nowrap")
                        lbl_ticket_vendedor = ui.label("-").classes("text-center text-sm font-medium fx-muted whitespace-nowrap")

                    lbl_ticket_uds = _tarjeta_kpi("Unidades (Ctd)", "0", "fx-text")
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

                tabla_ticket_detalle.add_slot("body-cell-idArticulo", slot_badge("idArticulo", "fx-badge-info"))
                tabla_ticket_detalle.add_slot("body-cell-unidades", slot_numero("unidades", "fx-text"))
                tabla_ticket_detalle.add_slot("body-cell-venta_bruta", slot_numero("venta_bruta", "fx-pos"))

        # PESTAÑA 5: CATÁLOGO MAESTRO
        with ui.tab_panel(tab_catalogo).classes("p-0"):
            with contenedor_tab():
                opciones_dpt = {d["dpt"]: f"{d['dpt']} - {d['nombre_dpt']}" for d in obtener_departamentos()}

                with ui.row().classes("w-full items-center justify-between flex-wrap gap-3"):
                    ui.label("Catálogo Maestro de FDPs").classes("text-2xl font-bold fx-text")
                    kpi_fdps = _tarjeta_kpi("FDPs Activas / Sin DPT", "0 / 0", "fx-warn", compacta=True)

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

if __name__ in {"__main__", "__mp_main__"}:
    try:
        ui.run(
            title="Analisis venta MediaMarkt",
            favicon=str(ASSETS_DIR / "app_icon.ico"),
            native=True,
            reload=False,
            window_size=(1320, 860),
            reconnect_timeout=15.0,
        )
    except KeyboardInterrupt:
        logger.info("Aplicación detenida por el usuario (KeyboardInterrupt).")