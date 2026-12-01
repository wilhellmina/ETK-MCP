"""Build data/etk.sqlite (+ data/images/) from the ETK Lokal Transbase database.

This is a one-time step. It needs the Transbase server from the ETK install;
if nothing is listening on the port it is started here and stopped afterwards.
The MCP server itself only reads the SQLite file and the image folder.

    uv run etk-build              # tables + indexes + diagram images
    uv run etk-build --no-images  # skip the ~1.4 GB of diagram images
    uv run etk-build --tables w_teil w_fztyp   # reload just these tables

Loading is resumable: tables that finished loading are skipped on the next run.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from .paths import DATA_DIR, DB_PATH, ETK_ROOT, IMAGE_DIR, PROJECT_ROOT

# (table, select-list). Everything a RealOEM-style lookup needs; the large
# search-helper tables ETK keeps for its own UI (w_komm_help, w_bte_allelem,
# w_teileersetzung, ...) are left out.
TABLES: list[tuple[str, str]] = [
    # vehicles and catalog structure
    ("w_baureihe", "*"),
    ("w_fztyp", "*"),
    ("w_vbez_pos", "*"),
    ("w_hgfg", "*"),
    ("w_hgfg_mosp", "*"),
    ("w_markt_etk", "*"),
    # diagrams (Bildtafeln) and their rows
    ("w_bildtaf", "*"),
    ("w_bildtaf_suche", "*"),
    ("w_bildtaf_verweis", "*"),
    ("w_bildtaf_bnbben", "*"),
    ("w_btzeilen", "*"),
    ("w_btzeilen_verbauung", "*"),
    ("w_grafik", "grafik_grafikid, grafik_art, grafik_format, grafik_laenge, grafik_moddate"),
    ("w_grafik_hs", "*"),
    # conditions, footnotes, abbreviations
    ("w_bte_bedgesamt", "*"),
    ("w_bte_bedelem", "*"),
    ("w_bte_bedog", "*"),
    ("w_bte_bedueber", "*"),
    ("w_bed", "*"),
    ("w_eg", "*"),
    ("w_og", "*"),
    ("w_bed_sala", "*"),
    ("w_bed_afl", "*"),
    ("w_bed_aflpc", "*"),
    ("w_bedeutung", "*"),
    ("w_abk", "*"),
    ("w_komm", "*"),
    # parts
    ("w_teil", "*"),
    ("w_teil_atb", "*"),
    ("w_hist", "*"),
    ("w_teil_marken", "*"),
    ("w_kompl_satz", "*"),
    ("w_kompl_einzelteil", "*"),
    ("w_fremdtl", "*"),
    ("w_si", "*"),
    # texts in all 19 languages
    ("w_ben_gk", "*"),
    # VIN ranges
    ("w_fgstnr", "*"),
    ("w_fgstnr_sala", "*"),
    ("w_fgstnr_sicher", "*"),
    # misc
    ("w_fuellmengen", "*"),
    ("w_publben", "*"),
    ("w_verwaltung", "*"),
]

INDEXES = [
    "CREATE INDEX IF NOT EXISTS ix_fztyp_baureihe ON w_fztyp(fztyp_baureihe)",
    "CREATE INDEX IF NOT EXISTS ix_fztyp_typschl ON w_fztyp(fztyp_typschl)",
    "CREATE INDEX IF NOT EXISTS ix_hgfgm_mosp ON w_hgfg_mosp(hgfgm_mospid, hgfgm_hg, hgfgm_fg)",
    "CREATE INDEX IF NOT EXISTS ix_bts_mosp ON w_bildtaf_suche(bildtafs_mospid, bildtafs_hg, bildtafs_fg)",
    "CREATE INDEX IF NOT EXISTS ix_bts_btnr ON w_bildtaf_suche(bildtafs_btnr, bildtafs_mospid)",
    "CREATE INDEX IF NOT EXISTS ix_btz_sachnr ON w_btzeilen(btzeilen_sachnr)",
    "CREATE INDEX IF NOT EXISTS ix_teil_textcode ON w_teil(teil_textcode)",
    "CREATE INDEX IF NOT EXISTS ix_atb_neu ON w_teil_atb(teilatb_sachnr_neu)",
    "CREATE INDEX IF NOT EXISTS ix_hist_h ON w_hist(hist_sachnr_h)",
    "CREATE INDEX IF NOT EXISTS ix_ke_einzelteil ON w_kompl_einzelteil(ke_sachnr_einzelteil)",
    "CREATE INDEX IF NOT EXISTS ix_fremdtl_sachnr ON w_fremdtl(fremdtl_sachnr)",
    "CREATE INDEX IF NOT EXISTS ix_si_sachnr ON w_si(si_sachnr)",
    "CREATE INDEX IF NOT EXISTS ix_fgstnr_von ON w_fgstnr(fgstnr_anf, fgstnr_von)",
    "CREATE INDEX IF NOT EXISTS ix_grafikhs ON w_grafik_hs(grafikhs_grafikid)",
    # covering index: substring search over one language without touching the other 18
    "CREATE INDEX IF NOT EXISTS ix_ben_lang ON w_ben_gk(ben_iso, ben_regiso, ben_text, ben_textcode)",
]

SQL_TYPES = {
    "INTEGER": "INTEGER", "SMALLINT": "INTEGER", "TINYINT": "INTEGER", "BIGINT": "INTEGER",
    "NUMERIC": "REAL", "DECIMAL": "REAL", "FLOAT": "REAL", "REAL": "REAL", "DOUBLE": "REAL",
    "CHAR": "TEXT", "VARCHAR": "TEXT", "BLOB": "BLOB",
}

TB_PORT = int(os.environ.get("ETK_TB_PORT", "2024"))
JAVA = os.environ.get("ETK_JAVA", "java")


def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def java_cmd(*args: str) -> list[str]:
    jc = ETK_ROOT / "javaclient"
    cp = os.pathsep.join([str(jc / "libs" / "tbjdbc.jar"), str(jc / "tomcat" / "webapps" / "javaserver" / "WEB-INF" / "classes")])
    return [JAVA, "-Dfile.encoding=UTF-8", "-Dstdout.encoding=UTF-8", "-cp", cp,
            str(PROJECT_ROOT / "exporter" / "TbTool.java"),
            "--url", f"jdbc:transbase://localhost:{TB_PORT}/etk_publ", *args]


def port_open(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", port)) == 0


def start_transbase() -> subprocess.Popen | None:
    if port_open(TB_PORT):
        log(f"Transbase already listening on {TB_PORT}")
        return None
    tb = ETK_ROOT / "transbase"
    env = dict(os.environ, TRANSBASE=str(tb), TRANSBASE_LOCAL=str(tb),
               TRANSBASE_SERVICENAMES=f"{TB_PORT}:{TB_PORT + 1}", PATH=f"{tb};{os.environ.get('PATH', '')}")
    log(f"starting Transbase from {tb}")
    p = subprocess.Popen([str(tb / "tbmux32.exe"), "noservice"], cwd=tb, env=env,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    for _ in range(60):
        if port_open(TB_PORT):
            return p
        time.sleep(0.5)
    p.kill()
    sys.exit("Transbase did not start; run tools/relocate_transbase.py first and check tools/start_transbase.ps1")


def stop_transbase(p: subprocess.Popen | None) -> None:
    if p is None:
        return
    # tbmux32 spawns one tbkern32 per database; /T takes the whole tree down.
    subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True)
    log("Transbase stopped")


def load_table(con: sqlite3.Connection, table: str, select: str) -> int:
    t0 = time.time()
    proc = subprocess.Popen(java_cmd("stream", table, select), stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, encoding="utf-8", bufsize=1 << 20)
    assert proc.stdout is not None
    header_line = proc.stdout.readline()
    if not header_line:
        err = proc.stderr.read() if proc.stderr else ""
        raise RuntimeError(f"{table}: no data from Transbase\n{err[-2000:]}")
    header = json.loads(header_line)
    cols, types, pk = header["columns"], header["types"], header["pk"]
    coldefs = ", ".join(f'"{c}" {SQL_TYPES.get(t.upper(), "")}'.rstrip() for c, t in zip(cols, types))
    con.execute(f"DROP TABLE IF EXISTS {table}")
    if pk and all(p in cols for p in pk):
        con.execute(f"CREATE TABLE {table} ({coldefs}, PRIMARY KEY ({', '.join(pk)})) WITHOUT ROWID")
    else:
        con.execute(f"CREATE TABLE {table} ({coldefs})")
    insert = f"INSERT OR IGNORE INTO {table} VALUES ({', '.join('?' * len(cols))})"
    loads = json.loads
    total = 0
    batch: list = []
    for line in proc.stdout:
        batch.append(loads(line))
        if len(batch) >= 100_000:
            con.executemany(insert, batch)
            total += len(batch)
            batch.clear()
            if total % 2_000_000 == 0:
                rate = total / max(time.time() - t0, 0.001)
                log(f"  {table}: {total:,} rows ({rate:,.0f}/s)")
    if batch:
        con.executemany(insert, batch)
        total += len(batch)
    stderr = proc.stderr.read() if proc.stderr else ""
    if proc.wait() != 0:
        raise RuntimeError(f"{table}: exporter failed\n{stderr[-2000:]}")
    stored = con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    con.execute("INSERT OR REPLACE INTO _loaded VALUES (?, ?, ?, ?)", (table, total, stored, round(time.time() - t0, 1)))
    con.commit()
    dup = f", {total - stored:,} duplicate keys dropped" if stored != total else ""
    log(f"{table}: {stored:,} rows in {time.time() - t0:,.0f}s{dup}")
    return stored


def read_version() -> dict[str, str]:
    info: dict[str, str] = {}
    vf = ETK_ROOT / "version.txt"
    if vf.exists():
        for line in vf.read_text(encoding="latin-1").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                info[k.strip()] = v.strip()
    return info


def export_images(art: str = "Z") -> None:
    log(f"exporting diagram images to {IMAGE_DIR}")
    r = subprocess.run(java_cmd("images", str(IMAGE_DIR), art))
    if r.returncode != 0:
        raise RuntimeError("image export failed")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tables", nargs="*", help="(re)load only these tables")
    ap.add_argument("--no-images", action="store_true", help="skip exporting diagram images")
    ap.add_argument("--images-only", action="store_true")
    args = ap.parse_args()

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tb = start_transbase()
    try:
        if not args.images_only:
            con = sqlite3.connect(DB_PATH, isolation_level=None)
            con.execute("PRAGMA journal_mode=OFF")
            con.execute("PRAGMA synchronous=OFF")
            con.execute("PRAGMA cache_size=-1000000")
            con.execute("PRAGMA locking_mode=EXCLUSIVE")
            con.execute("CREATE TABLE IF NOT EXISTS _loaded (tbl TEXT PRIMARY KEY, streamed INTEGER, stored INTEGER, seconds REAL)")
            con.execute("CREATE TABLE IF NOT EXISTS etk_meta (key TEXT PRIMARY KEY, value TEXT)")
            done = {r[0] for r in con.execute("SELECT tbl FROM _loaded")}
            wanted = {t.lower() for t in args.tables} if args.tables else None
            for table, select in TABLES:
                if wanted is not None:
                    if table not in wanted:
                        continue
                elif table in done:
                    continue
                con.execute("BEGIN")
                load_table(con, table, select)
            log("creating indexes")
            existing = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            for sql in INDEXES:
                if sql.split(" ON ", 1)[1].split("(", 1)[0].strip() in existing:
                    con.execute(sql)
            meta = {f"etk.{k}": v for k, v in read_version().items()}
            meta["build.date"] = time.strftime("%Y-%m-%d %H:%M:%S")
            con.executemany("INSERT OR REPLACE INTO etk_meta VALUES (?, ?)", meta.items())
            log("ANALYZE")
            con.execute("ANALYZE")
            con.close()
            log(f"database ready: {DB_PATH} ({DB_PATH.stat().st_size / 2**30:.2f} GiB)")
        if not args.no_images:
            export_images("Z")
    finally:
        stop_transbase(tb)


if __name__ == "__main__":
    main()
