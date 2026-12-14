import shutil
import sqlite3
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Iterable
import pandas as pd

if getattr(sys, "frozen", False):
    DATA_DIR = Path(sys.executable).resolve().parent / "data"
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    DB_PATH = DATA_DIR / "maestro_ventas.db"

    bundled_db = Path(sys._MEIPASS) / "data" / "maestro_ventas.db"
    if not DB_PATH.exists() and bundled_db.exists():
        shutil.copy2(bundled_db, DB_PATH)
else:
    DATA_DIR = Path(__file__).resolve().parent.parent / "data"
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    DB_PATH = DATA_DIR / "maestro_ventas.db"


@contextmanager
def _conectar():
    """Abre conexión SQLite optimizada con WAL, claves foráneas y commit/rollback único."""
    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA temp_store = MEMORY")
        conn.execute("PRAGMA cache_size = -16000")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _migrar_vendedor_departamento_si_procede(conn: sqlite3.Connection) -> None:
    """Si vendedor_departamento aún tiene la columna antigua 'id', la recrea con idSAP como PRIMARY KEY única."""
    cols = [r[1] for r in conn.execute("PRAGMA table_info(vendedor_departamento)").fetchall()]
    if not cols or "id" not in cols:
        return

    conn.executescript(
        """
        CREATE TABLE vendedor_departamento_nueva (
            idSAP INTEGER NOT NULL PRIMARY KEY,
            nombreVendedor TEXT NOT NULL,
            departamento TEXT NOT NULL,
            activo INTEGER NOT NULL DEFAULT 1
        );

        INSERT INTO vendedor_departamento_nueva (idSAP, nombreVendedor, departamento, activo)
        SELECT idSAP, nombreVendedor, departamento, activo
        FROM (
            SELECT
                idSAP,
                nombreVendedor,
                departamento,
                activo,
                ROW_NUMBER() OVER (
                    PARTITION BY idSAP
                    ORDER BY CASE WHEN departamento = 'OTROS' THEN 1 ELSE 0 END, id DESC
                ) AS rn
            FROM vendedor_departamento
        )
        WHERE rn = 1;

        DROP TABLE vendedor_departamento;
        ALTER TABLE vendedor_departamento_nueva RENAME TO vendedor_departamento;
        """
    )


def inicializar_bd():
    """Asegura las tablas base y las de Attach por departamento en una sola transacción."""
    with _conectar() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS catalogo_fdp (
                fdp INTEGER PRIMARY KEY,
                nombre_fdp TEXT,
                dpt INTEGER,
                nombre_dpt TEXT
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS maestro_dpt (
                dpt INTEGER PRIMARY KEY,
                nombre_dpt TEXT NOT NULL
            )
            """
        )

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
                nombreVendedor TEXT NOT NULL
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS config_attach_familias (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kpi TEXT NOT NULL,
                tipo TEXT NOT NULL,
                product_group_id INTEGER NOT NULL
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS departamentos_vendedor (
                nombre TEXT PRIMARY KEY,
                orden INTEGER NOT NULL DEFAULT 100
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS vendedor_departamento (
                idSAP INTEGER NOT NULL PRIMARY KEY,
                nombreVendedor TEXT NOT NULL,
                departamento TEXT NOT NULL,
                activo INTEGER NOT NULL DEFAULT 1
            )
            """
        )

        conn.execute("CREATE INDEX IF NOT EXISTS idx_catalogo_dpt ON catalogo_fdp(dpt)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_articulo_fdp ON articulo(fdp)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_vendedor_dpt ON vendedor_departamento(departamento)")

        # Migra automáticamente si la tabla venía del esquema antiguo con columna 'id'
        _migrar_vendedor_departamento_si_procede(conn)

        cur = conn.cursor()

        # Sincroniza departamentos existentes de catalogo_fdp hacia maestro_dpt
        cur.execute(
            """
            INSERT OR IGNORE INTO maestro_dpt (dpt, nombre_dpt)
            SELECT DISTINCT dpt, nombre_dpt FROM catalogo_fdp WHERE dpt IS NOT NULL
            """
        )

        # Asegura los departamentos base de vendedores
        dpts_vend_base = [
            ("TELEFONIA", 1),
            ("OPERADORES", 2),
            ("INFORMATICA", 3),
            ("INNOVATION", 4),
        ]
        cur.executemany(
            "INSERT OR IGNORE INTO departamentos_vendedor (nombre, orden) VALUES (?, ?)",
            dpts_vend_base,
        )
        cur.execute(
            """
            INSERT OR IGNORE INTO departamentos_vendedor (nombre, orden)
            SELECT DISTINCT departamento, 50
            FROM vendedor_departamento
            WHERE departamento IS NOT NULL AND departamento != 'OTROS'
            """
        )

        cur.execute("SELECT COUNT(*) FROM config_attach_familias")
        if cur.fetchone()[0] == 0:
            reglas_iniciales = [
                ("SMARTPHONE_PRO", "HARDWARE", 3900),
                ("SMARTPHONE_PRO", "HARDWARE", 3901),
                ("SMARTPHONE_PRO", "HARDWARE", 3902),
                ("SMARTPHONE_PRO", "SERVICIO", 7113),
                ("TABLET_PRO", "HARDWARE", 360),
                ("TABLET_PRO", "HARDWARE", 361),
                ("TABLET_PRO", "HARDWARE", 368),
                ("TABLET_PRO", "HARDWARE", 372),
                ("TABLET_PRO", "HARDWARE", 961),
                ("TABLET_PRO", "SERVICIO", 7114),
                ("SMARTWATCH_PRO", "HARDWARE", 177),
                ("SMARTWATCH_PRO", "HARDWARE", 545),
                ("SMARTWATCH_PRO", "SERVICIO", 7116),
                ("ARRANQUES", "HARDWARE", 320),
                ("ARRANQUES", "HARDWARE", 327),
                ("ARRANQUES", "HARDWARE", 330),
                ("ARRANQUES", "HARDWARE", 342),
                ("ARRANQUES", "HARDWARE", 380),
                ("ARRANQUES", "SERVICIO", 7102),
                ("MCAFEE", "SERVICIO", 1358),
                ("MCAFEE_INFO", "SERVICIO", 1358),
                ("MCAFEE_INFO", "SERVICIO", 1364),
            ]
            cur.executemany(
                "INSERT INTO config_attach_familias (kpi, tipo, product_group_id) VALUES (?, ?, ?)",
                reglas_iniciales,
            )

        cur.execute("SELECT COUNT(*) FROM vendedor_departamento")
        if cur.fetchone()[0] == 0:
            vendedores_iniciales = [
                # TELEFONIA
                (47502, "Laia Pérez Codinach", "TELEFONIA", 1),
                (48037, "Henry Viloria", "TELEFONIA", 1),
                (54599, "Eric Price Reventós", "TELEFONIA", 1),
                (56938, "Eric Zamora Bonet", "TELEFONIA", 1),
                (59586, "Agustin Salinas", "TELEFONIA", 1),
                (59583, "Alejandro Miguel Hurtado", "TELEFONIA", 1),
                (42153, "Joan Garcia Guixé", "TELEFONIA", 1),
                (53767, "Óscar Villares Prieto", "TELEFONIA", 1),
                # OPERADORES
                (54576, "Yensy Sorto Leiva", "OPERADORES", 1),
                (60946, "Felix Valverde Rodriguez", "OPERADORES", 1),
                (60966, "Mehdi Riffi", "OPERADORES", 1),
                (62114, "Dylan Garzon Quintero", "OPERADORES", 1),
                (987987, "ONLINE", "OPERADORES", 0),
                (988988, "B2B", "OPERADORES", 0),
                # INFORMATICA
                (60225, "Eduin Calvetti", "INFORMATICA", 1),
                (56937, "Gala Blas De-sa", "INFORMATICA", 1),
                (65031, "Nerea González López", "INFORMATICA", 1),
                (64980, "Eric Soria Ponseti", "INFORMATICA", 1),
                (60770, "Marta Gonzalez", "INFORMATICA", 1),
                (64982, "Neus Oliver Artigues", "INFORMATICA", 1),
                (63717, "Lis Urdaneta Leon", "INFORMATICA", 1),
                (44152, "Gerard Rourera Adell", "INFORMATICA", 1),
                (62315, "Marcus Tomas Sansano", "INFORMATICA", 1),
                (64562, "Julián Ortiz", "INFORMATICA", 1),
                # INNOVATION
                (50931, "Johanna Pérez Martínez", "INNOVATION", 1),
                (60634, "Miguel Giménez", "INNOVATION", 1),
                (62310, "Yun Cabello Momblan", "INNOVATION", 1),
                (61827, "Marian Manzano Moreno", "INNOVATION", 1),
                (57883, "Victor Frudenthal", "INNOVATION", 1),
                (62514, "Carla Meilan", "INNOVATION", 1),
                (62118, "Sergi Terrones Fernandez", "INNOVATION", 1),
                (64974, "Arianne Giraldo Ureña", "INNOVATION", 1),
                (64993, "Karol Dayana Escobar Correa", "INNOVATION", 1),
                (60674, "Brian Alarcon", "INNOVATION", 1),
                # OTROS
                (0, "Ticket 0", "OTROS", 0),
                (6087, "David Cortijo", "OTROS", 0),
                (9966, "Ebay", "OTROS", 0),
                (10896, "Raúl Cuenca Alonso", "OTROS", 0),
                (32065, "Iris Barrué López", "OTROS", 0),
                (34361, "Yolanda Cabaleiros Jiménez", "OTROS", 0),
                (34365, "Susana Forján González", "OTROS", 0),
                (34378, "Jesús Puchol Cañadas", "OTROS", 0),
                (34389, "Hari Alejandro Álvarez Uricochea", "OTROS", 0),
                (34410, "Elisabet Viu Chacón", "OTROS", 0),
                (34944, "Maria Dolores Rosales Arjona", "OTROS", 0),
                (35272, "Joaquin Cuixart Navarro", "OTROS", 0),
                (35347, "González Zubia, Hedy", "OTROS", 0),
                (35638, "Margarita Lassa Castro", "OTROS", 0),
                (38171, "García Aspas, Albert", "OTROS", 0),
                (38315, "Antonio Campás López", "OTROS", 0),
                (39106, "Erick Barcellos de Castro Losso", "OTROS", 0),
                (39857, "Juan Carlos Moslares Fusté", "OTROS", 0),
                (41209, "Irene Masriera Lemos", "OTROS", 0),
                (45261, "Manel Guerra Contreras", "OTROS", 0),
                (49046, "Gonzalo Martínez Casado", "OTROS", 0),
                (49395, "Marcel Jordán Prieto", "OTROS", 0),
                (50151, "Gemma Hernández Grau", "OTROS", 0),
                (53551, "Steven Dionisio Álvarez Ayala", "OTROS", 0),
                (53553, "Edma Gisele Ramírez", "OTROS", 0),
                (53555, "Cristian Virué Gutiérrez", "OTROS", 0),
                (54807, "Sara García Arranz", "OTROS", 0),
                (55408, "Paula Barrué López", "OTROS", 0),
                (55514, "Helena Martín", "OTROS", 0),
                (55813, "Isabella Rodríguez Jiménez", "OTROS", 0),
                (56107, "Maciá Mora, Gustavo Efrain", "OTROS", 0),
                (56973, "Victor Millán Salvador", "OTROS", 0),
                (57340, "Marta Alfaraz Ubach", "OTROS", 0),
                (57372, "Serrano León, Agustí", "OTROS", 0),
                (57612, "Trilla Fernández, Max", "OTROS", 0),
                (58116, "Moran Moran, Cristhian Jovanny", "OTROS", 0),
                (58373, "Valdelvira Tolmo, Francisco Javier", "OTROS", 0),
                (58959, "Isaac Gimeno", "OTROS", 0),
                (58971, "Navarro Garcia, Lara", "OTROS", 0),
                (59064, "Miguel Escriva, Lian", "OTROS", 0),
                (59065, "Darder Ramirez, Marc", "OTROS", 0),
                (59580, "Alvaro Debeaupte Espejo", "OTROS", 0),
                (59869, "Altes Martinez, Joan", "OTROS", 0),
                (60042, "Quesada Umemoto, Anton", "OTROS", 0),
                (60271, "Andrea Sandoval", "OTROS", 0),
                (60272, "Alex Herrera Lopez", "OTROS", 0),
                (60410, "Marcela Sierra Matamoros", "OTROS", 0),
                (60939, "Maria Aliart Izquierdo", "OTROS", 0),
                (61599, "Ornela Barzola", "OTROS", 0),
                (61814, "Daniel Lopesino", "OTROS", 0),
                (61991, "Carlos Silva", "OTROS", 0),
                (62077, "Oriol Balague", "OTROS", 0),
                (64176, "Lucia Pinell", "OTROS", 0),
                (64852, "Luis Garcia", "OTROS", 0),
                (64962, "Stephania Redrovan Villamar", "OTROS", 0),
                (64963, "Carolina Canton", "OTROS", 0),
                (64977, "Ander Gerboles Barbosa", "OTROS", 0),
                (64978, "Estela Bermudez i Fernandez", "OTROS", 0),
                (64985, "Ava Portoles Loran", "OTROS", 0),
                (64986, "Javier Dario Reyes Cevallos", "OTROS", 0),
                (65167, "Andrea Lozano Barragán", "OTROS", 0),
                (65603, "Chahinaz Roummani", "OTROS", 0),
                (65611, "Anselmo Nicolas Natale Paredes", "OTROS", 0),
                (65623, "Yeimy Nicole Holguin Perez", "OTROS", 0),
                (65744, "Fremelys Carolina Romero Ascanio", "OTROS", 0),
                (65838, "Alina Mikhailava", "OTROS", 0),
                (987989, "Mirakl", "OTROS", 0),
            ]
            cur.executemany(
                """
                INSERT OR IGNORE INTO vendedor_departamento (idSAP, nombreVendedor, departamento, activo)
                VALUES (?, ?, ?, ?)
                """,
                vendedores_iniciales,
            )

            cur.executemany(
                """
                INSERT INTO vendedor (idVendedor, nombreVendedor)
                VALUES (?, ?)
                ON CONFLICT(idVendedor) DO UPDATE SET
                    nombreVendedor = excluded.nombreVendedor
                """,
                [(sap, nom) for sap, nom, _, _ in vendedores_iniciales],
            )


def obtener_catalogo() -> pd.DataFrame:
    with _conectar() as conn:
        return pd.read_sql(
            "SELECT fdp, nombre_fdp, dpt, nombre_dpt FROM catalogo_fdp ORDER BY dpt, fdp",
            conn,
        )


def obtener_departamentos() -> list[dict]:
    with _conectar() as conn:
        df = pd.read_sql(
            """
            SELECT dpt, nombre_dpt FROM maestro_dpt
            UNION
            SELECT DISTINCT dpt, nombre_dpt FROM catalogo_fdp WHERE dpt IS NOT NULL
            ORDER BY dpt
            """,
            conn,
        )
        df = df.drop_duplicates(subset=["dpt"], keep="first")
        return df.to_dict("records")


def guardar_departamento_catalogo(dpt: int, nombre_dpt: str) -> None:
    """Crea o actualiza un departamento numérico (DPT) para el catálogo de FDPs."""
    dpt_int = int(dpt)
    nom_limpio = nombre_dpt.strip().upper()
    with _conectar() as conn:
        conn.execute(
            """
            INSERT INTO maestro_dpt (dpt, nombre_dpt)
            VALUES (?, ?)
            ON CONFLICT(dpt) DO UPDATE SET
                nombre_dpt = excluded.nombre_dpt
            """,
            (dpt_int, nom_limpio),
        )
        conn.execute(
            "UPDATE catalogo_fdp SET nombre_dpt = ? WHERE dpt = ?",
            (nom_limpio, dpt_int),
        )


def obtener_departamentos_vendedor() -> list[str]:
    """Devuelve la lista ordenada de departamentos disponibles para vendedores."""
    with _conectar() as conn:
        rows = conn.execute(
            "SELECT nombre FROM departamentos_vendedor ORDER BY orden ASC, nombre ASC"
        ).fetchall()
    return [str(r[0]) for r in rows]


def guardar_departamento_vendedor(nombre_departamento: str) -> str:
    """Añade un nuevo departamento de vendedor (Attach) si no existe y devuelve su nombre normalizado."""
    nom = nombre_departamento.strip().upper()
    if not nom:
        return ""
    with _conectar() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO departamentos_vendedor (nombre, orden) VALUES (?, 50)",
            (nom,),
        )
    return nom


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
            INSERT INTO maestro_dpt (dpt, nombre_dpt)
            VALUES (?, ?)
            ON CONFLICT(dpt) DO UPDATE SET
                nombre_dpt = excluded.nombre_dpt
            """,
            (dpt, nombre_dpt.strip()),
        )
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
    sap = int(id_vendedor)
    nom = nombre_vendedor.strip()
    with _conectar() as conn:
        conn.execute(
            """
            INSERT INTO vendedor (idVendedor, nombreVendedor)
            VALUES (?, ?)
            ON CONFLICT(idVendedor) DO UPDATE SET
                nombreVendedor = excluded.nombreVendedor
            """,
            (sap, nom),
        )
        conn.execute(
            "UPDATE vendedor_departamento SET nombreVendedor = ? WHERE idSAP = ?",
            (nom, sap),
        )


def registrar_vendedores_nuevos(ids_vendedor: list[int]):
    """Registra códigos SAP nuevos tanto en 'vendedor' como en 'vendedor_departamento' (OTROS)."""
    ids_limpios = {int(cod) for cod in ids_vendedor if pd.notna(cod)}
    if not ids_limpios:
        return
    with _conectar() as conn:
        conn.executemany(
            "INSERT OR IGNORE INTO vendedor (idVendedor, nombreVendedor) VALUES (?, ?)",
            [(sap, f"Vendedor {sap}") for sap in ids_limpios],
        )
        conn.executemany(
            """
            INSERT OR IGNORE INTO vendedor_departamento (idSAP, nombreVendedor, departamento, activo)
            VALUES (?, ?, 'OTROS', 0)
            """,
            [(sap, f"Vendedor {sap}") for sap in ids_limpios],
        )


def guardar_vendedores_lote(vendedores: Iterable[tuple[int, str, str, int]]) -> None:
    """Inserta en lote vendedores nuevos en 'vendedor_departamento' y 'vendedor' en 1 sola transacción."""
    lote = [
        (
            int(sap),
            str(nom or f"VENDEDOR {int(sap)}").strip(),
            str(dpt or "OTROS").strip().upper(),
            int(activo),
        )
        for sap, nom, dpt, activo in vendedores
        if sap is not None and pd.notna(sap)
    ]
    if not lote:
        return

    with _conectar() as conn:
        dpts_extra = {(dpt, 50) for _, _, dpt, _ in lote if dpt != "OTROS"}
        if dpts_extra:
            conn.executemany(
                "INSERT OR IGNORE INTO departamentos_vendedor (nombre, orden) VALUES (?, ?)",
                list(dpts_extra),
            )

        conn.executemany(
            """
            INSERT INTO vendedor_departamento (idSAP, nombreVendedor, departamento, activo)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(idSAP) DO NOTHING
            """,
            lote,
        )

        conn.executemany(
            """
            INSERT INTO vendedor (idVendedor, nombreVendedor)
            VALUES (?, ?)
            ON CONFLICT(idVendedor) DO NOTHING
            """,
            [(sap, nom) for sap, nom, _, _ in lote],
        )


def guardar_vendedor_departamento(id_sap: int, nombre_vendedor: str, departamento: str, activo: int = 1) -> None:
    """Inserta o actualiza un vendedor (idSAP único) y su departamento asignado en la base de datos."""
    sap = int(id_sap)
    nombre_limpio = nombre_vendedor.strip()
    dpt_limpio = departamento.strip().upper()
    activo_int = int(activo)

    with _conectar() as conn:
        if dpt_limpio != "OTROS":
            conn.execute(
                "INSERT OR IGNORE INTO departamentos_vendedor (nombre, orden) VALUES (?, 50)",
                (dpt_limpio,),
            )

        conn.execute(
            """
            INSERT INTO vendedor_departamento (idSAP, nombreVendedor, departamento, activo)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(idSAP) DO UPDATE SET
                nombreVendedor = excluded.nombreVendedor,
                departamento = excluded.departamento,
                activo = excluded.activo
            """,
            (sap, nombre_limpio, dpt_limpio, activo_int),
        )

        conn.execute(
            """
            INSERT INTO vendedor (idVendedor, nombreVendedor)
            VALUES (?, ?)
            ON CONFLICT(idVendedor) DO UPDATE SET
                nombreVendedor = excluded.nombreVendedor
            """,
            (sap, nombre_limpio),
        )


def eliminar_vendedor_departamento(id_sap: int) -> None:
    """Elimina un vendedor del maestro de departamentos (y de la tabla vendedor)."""
    sap = int(id_sap)
    with _conectar() as conn:
        conn.execute("DELETE FROM vendedor_departamento WHERE idSAP = ?", (sap,))
        conn.execute("DELETE FROM vendedor WHERE idVendedor = ?", (sap,))


def guardar_articulos_lote(articulos: Iterable[tuple[str, str, int]]) -> None:
    """Inserta o actualiza en lote los artículos (idArticulo, nombreArticulo, fdp) en 1 sola transacción."""
    lote_bruto = list(articulos)
    if not lote_bruto:
        return
    with _conectar() as conn:
        fdps_validas = {
            r[0] for r in conn.execute("SELECT fdp FROM catalogo_fdp").fetchall()
        }
        filtrados = [
            (str(cod).strip(), str(nom or "").strip(), int(fdp))
            for cod, nom, fdp in lote_bruto
            if pd.notna(fdp) and int(fdp) in fdps_validas and str(cod or "").strip()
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


def obtener_vendedor_departamento() -> pd.DataFrame:
    """Devuelve el maestro de vendedores con su departamento único desde vendedor_departamento."""
    with _conectar() as conn:
        return pd.read_sql(
            """
            SELECT vd.idSAP, vd.nombreVendedor, vd.departamento, vd.activo
            FROM vendedor_departamento vd
            LEFT JOIN departamentos_vendedor dv ON vd.departamento = dv.nombre
            ORDER BY
                CASE WHEN vd.departamento = 'OTROS' THEN 999 ELSE COALESCE(dv.orden, 50) END ASC,
                vd.departamento ASC,
                vd.nombreVendedor ASC
            """,
            conn,
        )


def obtener_reglas_attach() -> dict[tuple[str, str], set[int]]:
    """Devuelve {(kpi, tipo): {product_group_id, ...}} desde SQLite."""
    with _conectar() as conn:
        df = pd.read_sql(
            "SELECT kpi, tipo, product_group_id FROM config_attach_familias",
            conn,
        )
    reglas: dict[tuple[str, str], set[int]] = {}
    for (kpi, tipo), grp in df.groupby(["kpi", "tipo"]):
        reglas[(str(kpi), str(tipo))] = set(grp["product_group_id"].astype(int).tolist())
    return reglas