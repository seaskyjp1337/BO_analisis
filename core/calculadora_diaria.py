from __future__ import annotations
import io
import pandas as pd

# --- CONFIGURACIÓN DE REGLAS (FDPs) ---
FDP_SMARTPHONE_HW = {3900, 3901, 3902}
FDP_TABLET_HW = {360, 361, 368, 370, 372, 373, 374}
FDP_SMARTWATCH_HW = {545, 3951, 4131}
FDP_PC_HW = {300, 320, 327, 329, 330, 331, 333, 342, 379, 380, 5017, 5018}

FDP_PROT_SMARTPHONE = {7113}
FDP_PROT_TABLET = {7114}
FDP_PROT_SMARTWATCH = {7116}
FDP_ARRANQUES = {7102}

FDP_POWERBANK = {3952}
FDP_PRECARGA = {7119}

FDP_ATTACH_MCAFEE_BASE = {
    300, 302, 320, 325, 326, 327, 329, 330, 331, 333, 335, 342, 379, 380,
    360, 361, 368, 370, 372, 373, 374,
    3900, 3901, 3902,
}

# En el informe diario no hay idArticulo; McAfee software cards viene en FDP 1358
FDP_MCAFEE_CARDS = {1358}

# (nombre, planta, fdps_garantia, obj_ratio_gplus, peso_ratio, dpts_bo)
CONFIG_DEPARTAMENTOS = [
    ("E-MOBILITY", 0, {7006, 7023}, 0.068, 0.025, {47}),
    ("AUDIO Y AURICULARES", 0, {7008, 7025}, 0.021, 0.050, {6, 7, 18}),
    ("PAE Y LIMPIEZA SUELOS", 0, {7013, 7030}, 0.015, 0.050, {33, 34}),
    ("MDA Y FITTING", 0, {7004, 7021}, 0.030, 0.025, {23, 18}),
    ("WEREABLES", 0, {7010, 7027}, 0.019, 0.025, {40}),
    ("TV", 1, {7000, 7033}, 0.035, 0.060, {3}),
    ("FOTO", 1, {7005, 7022}, 0.021, 0.005, {21}),
    ("INFORMATICA", 1, {7002, 7003, 7019, 7020}, 0.035, 0.160, {24}),
    ("CONSOLAS Y ACCS CONS", 1, {7007, 7024}, 0.031, 0.020, {53, 55}),
    ("TELEFONIA", 1, {7001, 7018}, 0.055, 0.530, {28}),
    ("ACCS IT Y SMARTHOME", 1, {7012, 7029}, 0.0105, 0.050, {26}),
]


def _parse_num_es(valor) -> float:
    if pd.isna(valor):
        return 0.0
    if isinstance(valor, (int, float)):
        return float(valor)
    s = (
        str(valor)
        .strip()
        .replace("€", "")
        .replace("%", "")
        .replace(".", "")
        .replace(",", ".")
    )
    try:
        return float(s) if s else 0.0
    except ValueError:
        return 0.0


def parsear_datos_diarios(
    contenido: str | bytes,
    mapa_fdp_dpt: dict[int, int] | None = None,
) -> pd.DataFrame:
    """
    Parsea el informe diario tabulado por FDP:
    [tab] FDP | NOMBRE_FDP | unidades | venta_bruta | coste | margen_pct | profit | peso_pct
    """
    if isinstance(contenido, bytes):
        texto = None
        for enc in ("utf-8-sig", "cp1252", "latin1"):
            try:
                texto = contenido.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if texto is None:
            df_excel = pd.read_excel(io.BytesIO(contenido), header=None)
            texto = df_excel.to_csv(sep="\t", index=False, header=False)
    else:
        texto = contenido

    filas = []
    for linea in texto.splitlines():
        if not linea.strip():
            continue
        partes = linea.split("\t")
        if len(partes) >= 9 and partes[0].strip() == "":
            partes = partes[1:]
        if len(partes) < 7:
            continue

        fdp_raw = partes[0].strip()
        if not fdp_raw.isdigit():
            continue

        fdp_int = int(fdp_raw)
        filas.append({
            "FDP": fdp_int,
            "DPT": mapa_fdp_dpt.get(fdp_int, -1) if mapa_fdp_dpt else -1,
            "NOMBRE_FDP": partes[1].strip(),
            "unidades": int(round(_parse_num_es(partes[2]))),
            "venta_bruta": _parse_num_es(partes[3]),
            "coste": _parse_num_es(partes[4]),
            "margen_pct": _parse_num_es(partes[5]),
            "profit": _parse_num_es(partes[6]),
            "peso_pct": _parse_num_es(partes[7]) if len(partes) > 7 else 0.0,
        })

    return pd.DataFrame(filas)


def _sum_col(df: pd.DataFrame, fdps: set[int], col: str) -> float:
    if df.empty or not fdps or col not in df.columns:
        return 0.0
    return float(df.loc[df["FDP"].isin(fdps), col].sum())


def _safe_div(num: float, den: float) -> float:
    return (num / den) if den else 0.0


def calcular_cuadro_diario(
    df_diario: pd.DataFrame,
    obj_venta: float = 164000.0,
    obj_beneficio_gplus_pct: float = 0.028,
    obj_trc_pct: float = 0.10,
    importe_financiado: float = 0.0,
    obj_mcafee_pct: float = 0.18,
    obj_prot_sp: float = 0.80,
    obj_prot_tb: float = 0.35,
    obj_prot_sw: float = 0.45,
    obj_arranques_pct: float = 0.35,
    obj_repsol: float = 0.0,
    venta_repsol: float = 0.0,
    obj_forward: float = 0.0,
    venta_forward: float = 0.0,
) -> dict:
    """Calcula KPIs diarios y profit real por departamento desde el informe diario por FDP."""
    df = df_diario if df_diario is not None else pd.DataFrame()

    # 1. Totales de venta y desvíos
    venta_bruta = float(df["venta_bruta"].sum()) if not df.empty else 0.0
    obj_beneficio_gplus = obj_venta * obj_beneficio_gplus_pct
    desv_venta = _safe_div(venta_bruta, obj_venta) - 1.0 if obj_venta else 0.0

    # 2. TRC (Financiación)
    obj_trc_eur = obj_venta * obj_trc_pct
    desv_financiado_eur = importe_financiado - obj_trc_eur
    pct_trc = _safe_div(importe_financiado, venta_bruta)
    desv_trc_pct = pct_trc - obj_trc_pct

    # 3. Unidades hardware y attach
    uds_sp = int(_sum_col(df, FDP_SMARTPHONE_HW, "unidades"))
    uds_tb = int(_sum_col(df, FDP_TABLET_HW, "unidades"))
    uds_sw = int(_sum_col(df, FDP_SMARTWATCH_HW, "unidades"))
    uds_pc = int(_sum_col(df, FDP_PC_HW, "unidades"))

    prot_sp_uds = int(_sum_col(df, FDP_PROT_SMARTPHONE, "unidades"))
    prot_tb_uds = int(_sum_col(df, FDP_PROT_TABLET, "unidades"))
    prot_sw_uds = int(_sum_col(df, FDP_PROT_SMARTWATCH, "unidades"))
    arr_uds = int(_sum_col(df, FDP_ARRANQUES, "unidades"))
    arr_venta = _sum_col(df, FDP_ARRANQUES, "venta_bruta")

    # 4. McAfee / Office
    attachable_mc = int(_sum_col(df, FDP_ATTACH_MCAFEE_BASE, "unidades"))
    obj_mc_uds = attachable_mc * obj_mcafee_pct
    uds_mcafee = int(_sum_col(df, FDP_MCAFEE_CARDS, "unidades"))
    uds_office = 0

    # 5. Powerbank y Precarga
    venta_pb = _sum_col(df, FDP_POWERBANK, "venta_bruta")
    uds_pb = int(_sum_col(df, FDP_POWERBANK, "unidades"))
    venta_precarga = _sum_col(df, FDP_PRECARGA, "venta_bruta")
    uds_precarga = int(_sum_col(df, FDP_PRECARGA, "unidades"))
    attach_precarga = _safe_div(uds_precarga, uds_pb)

    # 6. Tabla por departamento con PROFIT REAL de las FDPs de garantía
    filas_dpt = []
    venta_garantias_total = 0.0
    beneficio_gplus_total = 0.0

    for nombre, planta, fdps_g, obj_ratio, peso, dpts_bo in CONFIG_DEPARTAMENTOS:
        if not df.empty and "DPT" in df.columns:
            mask_dpt = df["DPT"].isin(dpts_bo)
            v_b = float(df.loc[mask_dpt, "venta_bruta"].sum())
            att = int(df.loc[mask_dpt, "unidades"].sum())
        else:
            v_b = 0.0
            att = 0

        v_n = v_b / 1.21
        v_g = _sum_col(df, fdps_g, "venta_bruta")
        n_g = int(_sum_col(df, fdps_g, "unidades"))
        profit = _sum_col(df, fdps_g, "profit")
        profit_rate = -(profit / v_n) if (profit < 0 and v_n < 0) else _safe_div(profit, v_n)
        ar_pct = _safe_div(n_g, att)

        venta_garantias_total += v_g
        beneficio_gplus_total += profit

        filas_dpt.append({
            "departamento": nombre,
            "planta": planta,
            "venta_bruta": v_b,
            "venta_neta": v_n,
            "venta_gplus": v_g,
            "profit": profit,
            "profit_rate": profit_rate,
            "num_garantias": n_g,
            "attachable": att,
            "ar_pct": ar_pct,
            "obj_ratio_gplus": obj_ratio,
            "obj_eur_gplus": obj_beneficio_gplus * peso,
            "peso_ratio": peso,
        })

    venta_neta = (venta_bruta / 1.21) - venta_garantias_total
    pct_garantias = _safe_div(beneficio_gplus_total, venta_neta)

    return {
        "kpis": {
            "obj_venta": obj_venta,
            "venta_bruta": venta_bruta,
            "venta_neta": venta_neta,
            "desv_venta": desv_venta,
            "obj_beneficio_gplus": obj_beneficio_gplus,
            "venta_garantias": venta_garantias_total,
            "beneficio_gplus": beneficio_gplus_total,
            "pct_garantias": pct_garantias,
            "obj_trc_pct": obj_trc_pct,
            "obj_trc_eur": obj_trc_eur,
            "importe_financiado": importe_financiado,
            "desv_financiado_eur": desv_financiado_eur,
            "pct_trc": pct_trc,
            "desv_trc_pct": desv_trc_pct,
            "uds_sp": uds_sp,
            "uds_tb": uds_tb,
            "uds_sw": uds_sw,
            "uds_pc": uds_pc,
            "obj_mcafee_pct": obj_mcafee_pct,
            "attachable_mc": attachable_mc,
            "obj_mc_uds": obj_mc_uds,
            "uds_mcafee": uds_mcafee,
            "pct_mcafee": _safe_div(uds_mcafee, attachable_mc),
            "uds_office": uds_office,
            "protectores": [
                {"nombre": "SMARTPHONE", "obj": obj_prot_sp, "uds": prot_sp_uds, "ratio": _safe_div(prot_sp_uds, uds_sp)},
                {"nombre": "TABLET", "obj": obj_prot_tb, "uds": prot_tb_uds, "ratio": _safe_div(prot_tb_uds, uds_tb)},
                {"nombre": "SMARTWATCH", "obj": obj_prot_sw, "uds": prot_sw_uds, "ratio": _safe_div(prot_sw_uds, uds_sw)},
            ],
            "arranques": {
                "obj_pct": obj_arranques_pct,
                "obj_uds": uds_pc * obj_arranques_pct,
                "uds": arr_uds,
                "venta": arr_venta,
                "ratio": _safe_div(arr_uds, uds_pc),
            },
            "venta_pb": venta_pb,
            "uds_pb": uds_pb,
            "venta_precarga": venta_precarga,
            "uds_precarga": uds_precarga,
            "attach_precarga": attach_precarga,
            "obj_repsol": obj_repsol,
            "venta_repsol": venta_repsol,
            "obj_forward": obj_forward,
            "venta_forward": venta_forward,
        },
        "departamentos": filas_dpt,
    }