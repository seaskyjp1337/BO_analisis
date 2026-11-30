import sqlite3
import pandas as pd

DB_PATH = "data/maestro_ventas.db"

def _conectar() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA foreign_keys = ON")
    return conn

def inicializar_bd():
    """Asegura que las tablas articulo y vendedor existan con su estructura correcta."""
    with _conectar() as conn:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='articulo'"
        ).fetchone()

        if row and "tabla_fdp" in (row[0] or ""):
            count = conn.execute("SELECT COUNT(*) FROM articulo").fetchone()[0]
            if count == 0:
                conn.execute("DROP TABLE articulo")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS articulo (
                idArticulo CHAR(9) PRIMARY KEY,
                nombreArticulo TEXT,
                fdp INTEGER,
                CONSTRAINT fk_idArticulo_fdp
                    FOREIGN KEY (fdp) REFERENCES catalogo_fdp(fdp)
                    ON UPDATE CASCADE
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS vendedor (
                idVendedor INTEGER PRIMARY KEY,
                nombreVendedor TEXT
            )
            """
        )

def obtener_catalogo() -> pd.DataFrame:
    with _conectar() as conn:
        return pd.read_sql(
            "SELECT fdp, nombre_fdp, dpt, nombre_dpt FROM catalogo_fdp ORDER BY dpt, fdp",
            conn,
        )

def obtener_departamentos() -> list[dict]:
    with _conectar() as conn:
        df = pd.read_sql("SELECT DISTINCT dpt, nombre_dpt FROM catalogo_fdp ORDER BY dpt", conn)
        return df.to_dict("records")

def obtener_vendedores() -> pd.DataFrame:
    with _conectar() as conn:
        return pd.read_sql(
            "SELECT idVendedor, nombreVendedor FROM vendedor ORDER BY idVendedor",
            conn,
        )

def guardar_fdp_en_catalogo(fdp: int, nombre_fdp: str, dpt: int, nombre_dpt: str):
    with _conectar() as conn:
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

def guardar_vendedor(id_vendedor: int, nombre_vendedor: str):
    with _conectar() as conn:
        conn.execute(
            """
            INSERT INTO vendedor (idVendedor, nombreVendedor)
            VALUES (?, ?)
            ON CONFLICT(idVendedor) DO UPDATE SET
                nombreVendedor = excluded.nombreVendedor
            """,
            (int(id_vendedor), nombre_vendedor.strip()),
        )

def registrar_vendedores_nuevos(ids_vendedor: list[int]):
    """Auto-registra en SQLite los códigos de vendedor nuevos sin sobrescribir los nombres ya editados."""
    registros = [(int(cod), f"Vendedor {int(cod)}") for cod in ids_vendedor if pd.notna(cod)]
    if registros:
        with _conectar() as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO vendedor (idVendedor, nombreVendedor) VALUES (?, ?)",
                registros,
            )

def guardar_articulos_lote(articulos: list[tuple[str, str, int]]):
    """Inserta o actualiza en lote los artículos (idArticulo, nombreArticulo, fdp) cuya FDP exista en catalogo_fdp."""
    if not articulos:
        return
    with _conectar() as conn:
        fdps_validas = {
            r[0] for r in conn.execute("SELECT fdp FROM catalogo_fdp").fetchall()
        }
        filtrados = [
            (str(cod).strip(), str(nom).strip(), int(fdp))
            for cod, nom, fdp in articulos
            if int(fdp) in fdps_validas and str(cod).strip()
        ]
        if filtrados:
            conn.executemany(
                """
                INSERT INTO articulo (idArticulo, nombreArticulo, fdp)
                VALUES (?, ?, ?)
                ON CONFLICT(idArticulo) DO UPDATE SET
                    nombreArticulo = excluded.nombreArticulo,
                    fdp = excluded.fdp
                """,
                filtrados,
            )