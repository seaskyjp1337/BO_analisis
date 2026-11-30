import sqlite3
import pandas as pd

DB_PATH = "data/maestro_ventas.db"


def obtener_catalogo() -> pd.DataFrame:
    with sqlite3.connect(DB_PATH) as conn:
        return pd.read_sql("SELECT fdp, nombre_fdp, dpt, nombre_dpt FROM catalogo_fdp ORDER BY dpt, fdp", conn)


def obtener_departamentos() -> list[dict]:
    with sqlite3.connect(DB_PATH) as conn:
        df = pd.read_sql("SELECT DISTINCT dpt, nombre_dpt FROM catalogo_fdp ORDER BY dpt", conn)
        return df.to_dict("records")


def guardar_fdp_en_catalogo(fdp: int, nombre_fdp: str, dpt: int, nombre_dpt: str):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO catalogo_fdp (fdp, nombre_fdp, dpt, nombre_dpt)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(fdp) DO UPDATE SET
                nombre_fdp = excluded.nombre_fdp,
                dpt = excluded.dpt,
                nombre_dpt = excluded.nombre_dpt
            """,
            (fdp, nombre_fdp.strip(), dpt, nombre_dpt.strip()),
        )
