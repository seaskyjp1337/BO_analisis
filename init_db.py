import os
import sqlite3
import pandas as pd

os.makedirs("data", exist_ok=True)
DB_PATH = "data/maestro_ventas.db"
EXCEL_PATH = "DPTS_x_FDPS.xlsx"  # Cambia este nombre si tu archivo se llama DPTS_FDPS.xlsx

def construir_base_datos():
    # 1. Leer DPTS_MASTER con la disposición en columnas alternas
    df_raw = pd.read_excel(EXCEL_PATH, sheet_name="DPTS_MASTER", header=None)

    registros = []
    # Columnas impares (B, D, F...) contienen DPT y Nombre DPT; columnas pares (C, E, G...) contienen FDP
    for col_idx in range(1, df_raw.shape[1], 2):
        dpt = df_raw.iloc[0, col_idx]
        nom_dpt = df_raw.iloc[1, col_idx]

        if col_idx + 1 < df_raw.shape[1]:
            for row_idx in range(2, 97):  # Filas 3 a 97
                fdp = df_raw.iloc[row_idx, col_idx + 1]
                nom_fdp_master = df_raw.iloc[row_idx, col_idx]
                if pd.notna(fdp) and fdp != 0 and pd.notna(dpt) and dpt != 0:
                    registros.append({
                        "fdp": int(fdp),
                        "nombre_fdp": str(nom_fdp_master).strip() if pd.notna(nom_fdp_master) else "SIN DESCRIPCIÓN",
                        "dpt": int(dpt),
                        "nombre_dpt": str(nom_dpt).strip()
                    })

    df_maestro = pd.DataFrame(registros).drop_duplicates(subset=["fdp"]).sort_values(by=["dpt", "fdp"])

    # 2. Volcar el DataFrame limpio a SQLite
    with sqlite3.connect(DB_PATH) as conn:
        df_maestro.to_sql("catalogo_fdp", conn, if_exists="replace", index=False)
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_fdp ON catalogo_fdp(fdp);")

    print(f"¡Hecho! Base de datos generada en '{DB_PATH}' con {len(df_maestro)} FDPs clasificadas.")

if __name__ == "__main__":
    construir_base_datos()