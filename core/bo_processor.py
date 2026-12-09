import io
import pandas as pd
from core.db_manager import (
    guardar_articulos_lote,
    obtener_catalogo,
    obtener_vendedores,
    registrar_vendedores_nuevos,
)

_COLUMNAS_BO_ESPERADAS = {
    "Nº vendedor",
    "Nº global (unico)",
    "article number",
    "article name",
    "product group Id",
    "product group",
    "Ctd",
    "VK-Brutto",
}


def _limpiar_codigo(serie: pd.Series) -> pd.Series:
    return (
        serie.astype(str)
        .str.strip()
        .str.replace(r"\.0$", "", regex=True)
    )


def _extraer_rango_fechas(serie_fechas: pd.Series) -> str:
    fechas_validas = serie_fechas.dropna()
    if fechas_validas.empty:
        return "Sin fecha"

    f_ini = fechas_validas.min().strftime("%d/%m/%Y")
    f_fin = fechas_validas.max().strftime("%d/%m/%Y")
    return f_ini if f_ini == f_fin else f"{f_ini} - {f_fin}"


def _leer_todas_las_hojas_excel(contenido: bytes, engine: str) -> pd.DataFrame:
    hojas_dict = pd.read_excel(io.BytesIO(contenido), sheet_name=None, header=None, engine=engine)
    if not hojas_dict:
        raise ValueError("El archivo Excel no contiene hojas.")

    hojas_items = list(hojas_dict.items())
    _, df_primera = hojas_items[0]

    # Detectar en qué fila de la primera hoja está la cabecera (habitualmente fila 2 -> índice 1, o fila 1 -> índice 0)
    fila_hdr = None
    for idx in range(min(5, len(df_primera))):
        valores = {str(c).strip() for c in df_primera.iloc[idx].tolist() if pd.notna(c)}
        if _COLUMNAS_BO_ESPERADAS.issubset(valores):
            fila_hdr = idx
            break

    if fila_hdr is None:
        raise ValueError(
            "La primera hoja del archivo Excel no contiene la estructura esperada del informe BO."
        )

    # Nombres únicos para columnas vacías (ej. columna A en blanco) para que pandas no duplique etiquetas
    cabeceras = [
        str(c).strip() if pd.notna(c) else f"_col_vacia_{i}"
        for i, c in enumerate(df_primera.iloc[fila_hdr].tolist())
    ]
    num_cols = len(cabeceras)

    partes: list[pd.DataFrame] = []

    # 1. Datos de la primera hoja (debajo de la cabecera)
    df_datos_1 = df_primera.iloc[fila_hdr + 1 :].copy()
    df_datos_1.columns = cabeceras
    partes.append(df_datos_1)

    # 2. Resto de hojas: datos desde la fila 1 (índice 0) heredando las cabeceras de la hoja 1
    for nombre_hoja, df_extra in hojas_items[1:]:
        if df_extra.empty:
            continue
        if df_extra.shape[1] < num_cols:
            raise ValueError(
                f"La hoja '{nombre_hoja}' tiene menos columnas ({df_extra.shape[1]}) que la primera ({num_cols})."
            )
        df_extra = df_extra.iloc[:, :num_cols].copy()
        df_extra.columns = cabeceras
        partes.append(df_extra)

    df_total = pd.concat(partes, ignore_index=True)
    df_total = df_total.dropna(how="all")

    if df_total.empty:
        raise ValueError("No se encontraron registros válidos en el archivo Excel.")

    return df_total


def procesar_bo(contenido: bytes, nombre_archivo: str) -> tuple[pd.DataFrame, pd.DataFrame, str]:
    nombre_lower = nombre_archivo.lower()

    if nombre_lower.endswith(".csv"):
        df_bo = pd.read_csv(io.BytesIO(contenido), sep=None, engine="python")
        df_bo.columns = df_bo.columns.astype(str).str.strip()
    elif nombre_lower.endswith(".xls"):
        df_bo = _leer_todas_las_hojas_excel(contenido, engine="xlrd")
    else:
        df_bo = _leer_todas_las_hojas_excel(contenido, engine="openpyxl")

    # Filtrar filas válidas de product group Id (Columna H)
    df_bo = df_bo[df_bo["product group Id"].notna()].copy()
    df_bo["product group Id"] = pd.to_numeric(df_bo["product group Id"], errors="coerce")
    df_bo = df_bo[df_bo["product group Id"].notna() & (df_bo["product group Id"] != 0)]
    df_bo["product group Id"] = df_bo["product group Id"].astype(int)

    # Limpiar Ticket único (D) y extraer fecha YYYY-MM-DD vectorizada
    df_bo["ticket_unico"] = df_bo["Nº global (unico)"].astype(str).str.strip()
    fechas_str = df_bo["ticket_unico"].str.extract(r"(\d{4}-\d{2}-\d{2})", expand=False)
    df_bo["fecha"] = pd.to_datetime(fechas_str, errors="coerce").dt.date

    rango_fechas = _extraer_rango_fechas(df_bo["fecha"])

    # Limpiar Vendedor (Columna C) y Artículo (F y G)
    df_bo["idVendedor"] = pd.to_numeric(_limpiar_codigo(df_bo["Nº vendedor"]), errors="coerce").fillna(0).astype(int)

    df_bo["idArticulo"] = _limpiar_codigo(df_bo["article number"])
    df_bo = df_bo[df_bo["idArticulo"].notna() & (df_bo["idArticulo"] != "") & (df_bo["idArticulo"] != "nan")]
    df_bo["nombreArticulo"] = df_bo["article name"].fillna("SIN DESCRIPCIÓN").astype(str).str.strip()

    # Auto-registrar vendedores nuevos y artículos válidos en SQLite
    registrar_vendedores_nuevos(df_bo["idVendedor"].unique().tolist())

    pares_articulos = (
        df_bo[["idArticulo", "nombreArticulo", "product group Id"]]
        .drop_duplicates(subset=["idArticulo"], keep="last")
        .itertuples(index=False, name=None)
    )
    guardar_articulos_lote(list(pares_articulos))

    # Cruzar con catálogo maestro de FDPs y catálogo de Vendedores
    df_catalogo = obtener_catalogo()
    df_vendedores = obtener_vendedores()

    df_cruzado = df_bo.merge(
        df_catalogo[["fdp", "dpt", "nombre_dpt"]],
        left_on="product group Id",
        right_on="fdp",
        how="left",
    ).merge(
        df_vendedores[["idVendedor", "nombreVendedor"]],
        on="idVendedor",
        how="left",
    )

    df_cruzado["dpt"] = df_cruzado["dpt"].fillna(999).astype(int)
    df_cruzado["nombre_dpt"] = df_cruzado["nombre_dpt"].fillna("DPT NO ENCONTRADO")
    df_cruzado["nombreVendedor"] = df_cruzado["nombreVendedor"].fillna(
        "Vendedor " + df_cruzado["idVendedor"].astype(str)
    )

    # DataFrame único línea a línea
    df_lineas = (
        df_cruzado[
            [
                "fecha",
                "idVendedor",
                "nombreVendedor",
                "ticket_unico",
                "dpt",
                "nombre_dpt",
                "product group Id",
                "product group",
                "idArticulo",
                "nombreArticulo",
                "Ctd",
                "VK-Brutto",
            ]
        ]
        .rename(
            columns={
                "dpt": "DPT",
                "nombre_dpt": "NOMBRE_DPT",
                "product group Id": "FDP",
                "product group": "NOMBRE_FDP",
                "Ctd": "unidades",
                "VK-Brutto": "venta_bruta",
            }
        )
        .reset_index(drop=True)
    )
    df_lineas["linea_id"] = df_lineas.index
    df_lineas["venta_bruta"] = df_lineas["venta_bruta"].round(2)

    sin_asignar = df_lineas[df_lineas["DPT"] == 999][["FDP", "NOMBRE_FDP"]].drop_duplicates()
    return df_lineas, sin_asignar, rango_fechas