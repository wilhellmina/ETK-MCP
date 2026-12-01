"""Read-only queries against the SQLite copy of the ETK catalog (built by build_db.py).

Table and column names are ETK's own (German); the main ones:

  w_baureihe   series (E46, F30, ...)          w_fztyp     models: mospid + 4-char type code
  w_hgfg       main group (hg) / subgroup (fg)  w_hgfg_mosp which groups a model has
  w_bildtaf    diagrams ("Bildtafel", btnr like 11_2166)
  w_bildtaf_suche  which diagrams a model has   w_btzeilen  diagram rows (callout, part, dates)
  w_btzeilen_verbauung  per-model rows: quantity and row text
  w_teil       parts (7-digit sachnr; full number = hauptgr + untergrup + sachnr)
  w_ben_gk     texts in 19 languages (textcode, iso, regiso)
  w_komm       footnotes                        w_bte_bed*  row conditions (options, versions)
  w_fgstnr     VIN serial ranges -> model       w_teil_atb / w_hist  supersessions
"""

from __future__ import annotations

import re
import sqlite3
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Iterable, Sequence

from .paths import CACHE_DIR, DB_PATH, IMAGE_DIR

LANGS = {
    "cs": ("cs", ""), "de": ("de", ""), "el": ("el", ""), "en": ("en", ""), "enus": ("en", "US"),
    "es": ("es", ""), "fr": ("fr", ""), "it": ("it", ""), "ja": ("ja", ""), "ko": ("ko", ""),
    "nl": ("nl", ""), "pl": ("pl", ""), "pt": ("pt", ""), "ru": ("ru", ""), "sv": ("sv", ""),
    "th": ("th", ""), "tr": ("tr", ""), "zh": ("zh", ""), "zhtw": ("zh", "TW"),
}

STEERING = {"L": "LHD", "R": "RHD"}


class CatalogError(Exception):
    """A user-facing error (bad input, unknown id)."""


def parse_lang(lang: str | None) -> tuple[str, str]:
    key = re.sub(r"[^a-z]", "", (lang or "en").lower())
    if key not in LANGS:
        raise CatalogError(f"unknown language {lang!r}; use one of: {', '.join(sorted(LANGS))}")
    return LANGS[key]


def fmt_date(v) -> str:
    """ETK dates are YYYYMMDD integers, often with day 00."""
    if not v:
        return ""
    s = str(int(v))
    return f"{s[:4]}-{s[4:6]}" if len(s) == 8 else s


def fmt_pn(hg: str | None, ug: str | None, sachnr: str | None) -> str:
    """11 11 7 502 918 style. Falls back to the bare 7-digit number."""
    if not sachnr:
        return ""
    s = sachnr
    tail = f"{s[0]} {s[1:4]} {s[4:]}" if len(s) == 7 else s
    return f"{hg} {ug} {tail}" if hg and ug else tail


def parse_pn(part_number: str) -> str:
    """Accepts 11-digit (with or without spaces/dashes) or 7-digit numbers; returns the 7-digit sachnr."""
    s = re.sub(r"[\s\-./]", "", part_number or "").upper()
    if len(s) == 11:
        return s[4:]
    if len(s) == 7:
        return s
    raise CatalogError(f"not a BMW part number: {part_number!r} (expected 11 or 7 digits, e.g. 11127501234)")


def table(headers: Sequence[str], rows: Iterable[Sequence], empty: str = "(none)") -> str:
    rows = [["" if c is None else str(c).replace("|", "/").replace("\n", " ") for c in r] for r in rows]
    if not rows:
        return empty
    out = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    out += ["| " + " | ".join(r) + " |" for r in rows]
    return "\n".join(out)


class Catalog:
    def __init__(self, db_path: Path = DB_PATH):
        self.db_path = Path(db_path)
        self._local = threading.local()

    # -- plumbing ---------------------------------------------------------

    @property
    def con(self) -> sqlite3.Connection:
        con = getattr(self._local, "con", None)
        if con is None:
            if not self.db_path.exists():
                raise CatalogError(f"catalog database not found at {self.db_path}; run `uv run etk-build` first")
            con = sqlite3.connect(f"file:{self.db_path.as_posix()}?mode=ro", uri=True, check_same_thread=False)
            con.execute("PRAGMA query_only=ON")
            con.execute("PRAGMA mmap_size=1073741824")
            con.execute("PRAGMA cache_size=-100000")
            self._local.con = con
        return con

    def q(self, sql: str, params: Sequence = ()) -> list[dict]:
        cur = self.con.execute(sql, params)
        cols = [d[0] for d in cur.description or ()]
        return [dict(zip(cols, r)) for r in cur.fetchall()]  # type: ignore[misc]

    def texts(self, codes: Iterable, lang: str | None) -> dict[int, str]:
        """textcode -> text in `lang`, falling back to English, then German."""
        want = {int(c) for c in codes if c}
        if not want:
            return {}
        out: dict[int, str] = {}
        order = [parse_lang(lang), ("en", ""), ("de", "")]
        for iso, reg in dict.fromkeys(order):
            missing = sorted(want - out.keys())
            if not missing:
                break
            for chunk in _chunks(missing, 900):
                rows = self.con.execute(
                    f"SELECT ben_textcode, ben_text FROM w_ben_gk WHERE ben_iso = ? AND ben_regiso = ? "
                    f"AND ben_textcode IN ({','.join('?' * len(chunk))})", (iso, reg, *chunk)).fetchall()
                for code, text in rows:
                    if text:
                        out.setdefault(code, text)
        return out

    def meta(self) -> dict[str, str]:
        return {r["key"]: r["value"] for r in self.q("SELECT key, value FROM etk_meta")}

    # -- vehicles -----------------------------------------------------------

    def series_names(self, codes: Iterable[str], lang: str | None) -> dict[str, str]:
        codes = sorted(set(codes))
        if not codes:
            return {}
        rows = self.q(f"SELECT baureihe_baureihe AS br, baureihe_textcode AS tc FROM w_baureihe "
                      f"WHERE baureihe_baureihe IN ({','.join('?' * len(codes))})", codes)
        names = self.texts([r["tc"] for r in rows], lang)
        return {r["br"]: names.get(r["tc"], "") for r in rows}

    def list_series(self, query: str = "", product: str = "", lang: str | None = None) -> str:
        rows = self.q("""SELECT baureihe_baureihe AS br, baureihe_produktart AS pa, baureihe_marke_tps AS brand,
                                baureihe_textcode AS tc, baureihe_position AS pos,
                                (SELECT COUNT(DISTINCT fztyp_mospid) FROM w_fztyp WHERE fztyp_baureihe = baureihe_baureihe) AS n
                         FROM w_baureihe ORDER BY baureihe_produktart, baureihe_marke_tps, baureihe_position""")
        names = self.texts([r["tc"] for r in rows], lang)
        ql = query.lower().strip()
        out = []
        for r in rows:
            name = names.get(r["tc"], "")
            if product and r["pa"] != product.upper()[:1]:
                continue
            if ql and ql not in r["br"].lower() and ql not in name.lower() and ql not in (r["brand"] or "").lower():
                continue
            out.append((r["br"], name, r["brand"], {"P": "car", "M": "motorcycle"}.get(r["pa"], r["pa"]), r["n"]))
        return table(["series", "name", "brand", "type", "models"], out)

    def find_models(self, query: str = "", series: str = "", limit: int = 60, lang: str | None = None) -> str:
        where, params = [], []
        if series:
            where.append("UPPER(fztyp_baureihe) = ?")
            params.append(series.strip().upper())
        for tok in query.split():
            t = tok.upper()
            where.append("""(UPPER(fztyp_typschl) = ? OR UPPER(fztyp_baureihe) = ? OR UPPER(fztyp_ktlgausf) = ?
                            OR fztyp_vbez LIKE ? OR fztyp_erwvbez LIKE ? OR fztyp_motor LIKE ? OR fztyp_karosserie LIKE ?
                            OR CAST(fztyp_mospid AS TEXT) = ?)""")
            params += [t, t, t, f"%{tok}%", f"%{tok}%", f"{tok}%", f"{tok}%", tok]
        if not where:
            raise CatalogError("give a query (e.g. 'E46 330i', 'AV51', 'M54 touring') or a series code")
        rows = self.q(f"""SELECT * FROM w_fztyp WHERE {' AND '.join(where)}
                          ORDER BY fztyp_baureihe, fztyp_vbez, fztyp_karosserie, fztyp_ktlgausf, fztyp_mospid, fztyp_typschl""",
                      params)
        if not rows:
            return "No matching models."
        by_mosp: dict[int, list[dict]] = defaultdict(list)
        for r in rows:
            by_mosp[r["fztyp_mospid"]].append(r)
        names = self.series_names({r["fztyp_baureihe"] for r in rows}, lang)
        out = []
        for mospid, rs in list(by_mosp.items())[:limit]:
            r0 = rs[0]
            types = " ".join(f"{r['fztyp_typschl']}({r['fztyp_lenkung']})" for r in rs)
            start = min((r["fztyp_einsatz"] for r in rs if r["fztyp_einsatz"]), default=None)
            out.append((mospid, f"{r0['fztyp_baureihe']} {names.get(r0['fztyp_baureihe'], '')}".strip(),
                        r0["fztyp_erwvbez"] or r0["fztyp_vbez"], r0["fztyp_karosserie"], r0["fztyp_ktlgausf"],
                        r0["fztyp_motor"], types, fmt_date(start)))
        more = f"\n({len(by_mosp) - limit} more; narrow the query)" if len(by_mosp) > limit else ""
        return table(["mospid", "series", "model", "body", "market", "engine", "type codes (steering)", "from"], out) + more

    def model_header(self, mospid: int, lang: str | None = None) -> tuple[dict, str]:
        rows = self.q("SELECT * FROM w_fztyp WHERE fztyp_mospid = ? ORDER BY fztyp_typschl", (mospid,))
        if not rows:
            raise CatalogError(f"unknown mospid {mospid}; use find_models or decode_vin first")
        r = rows[0]
        name = self.series_names([r["fztyp_baureihe"]], lang).get(r["fztyp_baureihe"], "")
        types = ", ".join(f"{x['fztyp_typschl']} {STEERING.get(x['fztyp_lenkung'], x['fztyp_lenkung'])}" for x in rows)
        return r, (f"{r['fztyp_baureihe']} ({name}) {r['fztyp_erwvbez'] or r['fztyp_vbez']} {r['fztyp_karosserie']} "
                   f"{r['fztyp_ktlgausf']}, engine {r['fztyp_motor']} — mospid {mospid}, type codes {types}")

    def decode_vin(self, vin: str, lang: str | None = None) -> str:
        v = re.sub(r"[^A-Z0-9]", "", (vin or "").upper())
        if len(v) == 17:
            serial, typ = v[-7:], v[3:7]
        elif len(v) == 7:
            serial, typ = v, None
        else:
            raise CatalogError("give the full 17-character VIN or its last 7 characters")
        rows = self.q("""SELECT * FROM w_fgstnr WHERE fgstnr_anf = ? AND fgstnr_von <= ? AND fgstnr_bis >= ?""",
                      (serial[:2], serial, serial))
        if typ and any(r["fgstnr_typschl"] == typ for r in rows):
            rows = [r for r in rows if r["fgstnr_typschl"] == typ]
        if not rows:
            return f"VIN serial {serial} is not in this catalog (data as of {self.meta().get('etk.Version.CD', '?')})."
        lines = [f"VIN serial {serial}" + (f", type code {typ}" if typ else "")]
        for r in rows:
            model, header = self.model_header(r["fgstnr_mospid"], lang)
            ftyp = self.q("SELECT * FROM w_fztyp WHERE fztyp_mospid = ? AND fztyp_typschl = ?",
                          (r["fgstnr_mospid"], r["fgstnr_typschl"]))
            steer = STEERING.get(ftyp[0]["fztyp_lenkung"], "") if ftyp else ""
            lines.append(f"- {header}\n  this VIN: type {r['fgstnr_typschl']} {steer}, production {fmt_date(r['fgstnr_prod'])}, "
                         f"plant {r['fgstnr_werk']} (serial range {r['fgstnr_von']}–{r['fgstnr_bis']})")
        opts = self.q("""SELECT s.fgstnrs_salaid AS id, b.bedsala_art AS art, b.bedsala_pnr AS pnr, d.bed_textcode AS tc
                         FROM w_fgstnr_sala s LEFT JOIN w_bed_sala b ON b.bedsala_id = s.fgstnrs_salaid
                         LEFT JOIN w_bed d ON d.bed_elemid = s.fgstnrs_salaid WHERE s.fgstnrs_fgstnr = ?""", (serial,))
        if opts:
            names = self.texts([o["tc"] for o in opts], lang)
            lines.append("Options recorded for this VIN: " + "; ".join(
                f"{o['art'] or ''}{o['pnr'] or ''} {names.get(o['tc'], '')}".strip() for o in opts))
        lines.append("Next: list_groups(mospid) to browse, or search_parts(text, mospid).")
        return "\n".join(lines)

    # -- catalog structure ----------------------------------------------------

    def _produktart(self, model: dict) -> str:
        r = self.q("SELECT baureihe_produktart AS pa FROM w_baureihe WHERE baureihe_baureihe = ?", (model["fztyp_baureihe"],))
        return r[0]["pa"] if r else "P"

    def group_names(self, pa: str, lang: str | None) -> dict[tuple[str, str], str]:
        rows = self.q("SELECT hgfg_hg AS hg, hgfg_fg AS fg, hgfg_textcode AS tc FROM w_hgfg WHERE hgfg_produktart = ?", (pa,))
        names = self.texts([r["tc"] for r in rows], lang)
        return {(r["hg"], r["fg"]): names.get(r["tc"], "") for r in rows}

    def list_groups(self, mospid: int, hg: str | None = None, lang: str | None = None) -> str:
        model, header = self.model_header(mospid, lang)
        pa = self._produktart(model)
        gnames = self.group_names(pa, lang)
        if not hg:
            rows = self.q("""SELECT bildtafs_hg AS hg, COUNT(DISTINCT bildtafs_fg) AS fgs, COUNT(DISTINCT bildtafs_btnr) AS n
                             FROM w_bildtaf_suche WHERE bildtafs_mospid = ? GROUP BY bildtafs_hg ORDER BY bildtafs_hg""", (mospid,))
            return (f"{header}\nMain groups (call list_groups(mospid, hg) for subgroups and diagrams):\n"
                    + table(["hg", "main group", "subgroups", "diagrams"],
                            [(r["hg"], gnames.get((r["hg"], "00"), ""), r["fgs"], r["n"]) for r in rows]))
        hg = hg.strip().zfill(2)
        rows = self.q("""SELECT s.bildtafs_btnr AS btnr, s.bildtafs_fg AS fg, s.bildtafs_lenkg AS lenkg,
                                s.bildtafs_automatik AS auto, s.bildtafs_eins AS eins, s.bildtafs_auslf AS auslf,
                                b.bildtaf_textc AS tc, b.bildtaf_pos AS pos
                         FROM w_bildtaf_suche s JOIN w_bildtaf b ON b.bildtaf_btnr = s.bildtafs_btnr AND b.bildtaf_produktart = ?
                         WHERE s.bildtafs_mospid = ? AND s.bildtafs_hg = ? ORDER BY s.bildtafs_fg, b.bildtaf_pos""",
                      (pa, mospid, hg))
        if not rows:
            return f"{header}\nNo diagrams in main group {hg} for this model."
        titles = self.texts([r["tc"] for r in rows], lang)
        lines = [header, f"Main group {hg} {gnames.get((hg, '00'), '')} — diagrams (open with get_diagram(btnr, mospid)):"]
        last_fg = None
        for r in rows:
            if r["fg"] != last_fg:
                lines.append(f"\n{hg} {r['fg']} {gnames.get((hg, r['fg']), '')}")
                last_fg = r["fg"]
            notes = _validity(r["lenkg"], r["auto"], r["eins"], r["auslf"])
            lines.append(f"  - {r['btnr']}  {titles.get(r['tc'], '')}{'  [' + notes + ']' if notes else ''}")
        return "\n".join(lines)

    # -- diagrams --------------------------------------------------------------

    def _bildtaf(self, btnr: str) -> dict:
        rows = self.q("SELECT * FROM w_bildtaf WHERE bildtaf_btnr = ? ORDER BY bildtaf_produktart DESC", (btnr,))
        if not rows:
            raise CatalogError(f"unknown diagram {btnr!r} (format like 11_2166)")
        return rows[0]

    def comments(self, ids: Iterable, lang: str | None) -> dict[int, str]:
        ids = sorted({int(i) for i in ids if i})
        if not ids:
            return {}
        rows = self.q(f"SELECT * FROM w_komm WHERE komm_id IN ({','.join('?' * len(ids))}) ORDER BY komm_id, komm_pos", ids)
        names = self.texts([r["komm_textcode"] for r in rows], lang)
        out: dict[int, list[str]] = defaultdict(list)
        for r in rows:
            text = names.get(r["komm_textcode"], "")
            if r["komm_code"]:
                text = f"{r['komm_code']} {text}"
            out[r["komm_id"]].append(text)
        return {k: " / ".join(t for t in v if t) for k, v in out.items()}

    def conditions(self, btnr: str, lang: str | None) -> dict[str, str]:
        """Condition key (btzeilen_bedkez) -> readable expression for one diagram."""
        terms = self.q("SELECT btebg_kez AS kez, btebg_vz AS vz, btebg_gesamtterm AS term FROM w_bte_bedgesamt WHERE btebg_btnr = ?", (btnr,))
        if not terms:
            return {}
        elems = self.q("""SELECT e.btebe_kez AS kez, e.btebe_ogid AS og, e.btebe_pos AS pos, e.btebe_vz AS vz,
                                 b.bed_textcode AS tc, s.bedsala_art AS art, s.bedsala_pnr AS pnr
                          FROM w_bte_bedelem e LEFT JOIN w_bed b ON b.bed_elemid = e.btebe_elemid
                          LEFT JOIN w_bed_sala s ON s.bedsala_id = e.btebe_elemid
                          WHERE e.btebe_btnr = ? ORDER BY e.btebe_kez, e.btebe_ogid, e.btebe_pos""", (btnr,))
        ogs = {(r["kez"], r["og"]): r["vart"] for r in
               self.q("SELECT btebo_kez AS kez, btebo_ogid AS og, btebo_vart AS vart FROM w_bte_bedog WHERE btebo_btnr = ?", (btnr,))}
        names = self.texts([e["tc"] for e in elems], lang)
        groups: dict[tuple[str, str], list[str]] = defaultdict(list)
        for e in elems:
            code = f"{e['art'] or ''}{e['pnr'] or ''}"
            label = f"{code} {names.get(e['tc'], '')}".strip() if code else names.get(e["tc"], "?")
            groups[(e["kez"], e["og"])].append(("without " if e["vz"] == "-" else "") + label)
        out = {}
        for t in terms:
            def repl(m: re.Match) -> str:
                items = groups.get((t["kez"], m.group(0)), [])
                joiner = " OR " if ogs.get((t["kez"], m.group(0))) == "O" else " AND "
                s = joiner.join(items) or m.group(0)
                return f"({s})" if len(items) > 1 else s
            expr = re.sub(r"[A-Z][A-Z_]*", repl, t["term"] or "")
            expr = expr.replace("&", " AND ").replace("|", " OR ").replace("!", "NOT ")
            out[t["kez"]] = ("NOT " if t["vz"] == "-" else "") + expr
        return out

    def get_diagram(self, btnr: str, mospid: int | None = None, lang: str | None = None) -> str:
        btnr = btnr.strip().upper()
        bt = self._bildtaf(btnr)
        pa = bt["bildtaf_produktart"]
        gnames = self.group_names(pa, lang)
        title = self.texts([bt["bildtaf_textc"]], lang).get(bt["bildtaf_textc"], "")
        lines = [f"Diagram {btnr} — {title}",
                 f"Group {bt['bildtaf_hg']} {gnames.get((bt['bildtaf_hg'], '00'), '')} / "
                 f"{bt['bildtaf_fg']} {gnames.get((bt['bildtaf_hg'], bt['bildtaf_fg']), '')}"]
        verb: dict[int, dict] | None = None
        if mospid:
            _, header = self.model_header(mospid, lang)
            lines.append(f"Model: {header}")
            verb = {r["pos"]: r for r in self.q(
                """SELECT btzeilenv_pos AS pos, btzeilenv_vmenge AS qty, btzeilenv_textcode AS tc
                   FROM w_btzeilen_verbauung WHERE btzeilenv_mospid = ? AND btzeilenv_btnr = ?""", (mospid, btnr))}
            if not verb:
                lines.append("(this diagram has no rows for that model — check the mospid or call without it)")
        rows = self.q("""SELECT z.*, t.teil_hauptgr AS hg, t.teil_untergrup AS ug, t.teil_textcode AS ttc,
                                t.teil_benennzus AS zus, t.teil_entfall_kez AS entfall, t.teil_bestellbar AS orderable
                         FROM w_btzeilen z LEFT JOIN w_teil t ON t.teil_sachnr = z.btzeilen_sachnr
                         WHERE z.btzeilen_btnr = ? ORDER BY z.btzeilen_pos""", (btnr,))
        if verb is not None:
            rows = [r for r in rows if r["btzeilen_pos"] in verb]
        tcs = [r["ttc"] for r in rows] + ([v["tc"] for v in verb.values()] if verb else [])
        names = self.texts(tcs, lang)
        comm = self.comments([c for r in rows for c in (r["btzeilen_kommvor"], r["btzeilen_kommnach"], r["btzeilen_kommbt"])]
                             + [bt["bildtaf_kommbt"]], lang)
        conds = self.conditions(btnr, lang)
        out = []
        for r in rows:
            v = verb.get(r["btzeilen_pos"]) if verb else None
            name = names.get(v["tc"]) if v and v["tc"] else None
            name = name or names.get(r["ttc"], "")
            notes = [n for n in (comm.get(r["btzeilen_kommvor"]), comm.get(r["btzeilen_kommnach"]), comm.get(r["btzeilen_kommbt"])) if n]
            if r["btzeilen_bedkez"]:
                notes.append(f"if {conds.get(r['btzeilen_bedkez'], r['btzeilen_bedkez'])}")
            if r["btzeilen_lenkg"]:
                notes.append(STEERING.get(r["btzeilen_lenkg"], r["btzeilen_lenkg"]))
            if r["btzeilen_automatik"]:
                notes.append({"A": "automatic", "M": "manual"}.get(r["btzeilen_automatik"], f"gearbox {r['btzeilen_automatik']}"))
            if r["orderable"] == "N":
                notes.append("not orderable")
            if r["entfall"]:
                notes.append("discontinued")
            row = [r["btzeilen_bildposnr"], fmt_pn(r["hg"], r["ug"], r["btzeilen_sachnr"]), name, r["zus"] or ""]
            if verb is not None:
                row.append(v["qty"] if v else "")
            out.append(row + [fmt_date(r["btzeilen_eins"]), fmt_date(r["btzeilen_auslf"]), "; ".join(notes)])
        if comm.get(bt["bildtaf_kommbt"]):
            lines.append(f"Note: {comm[bt['bildtaf_kommbt']]}")
        headers = ["no", "part number", "description", "suppl."] + (["qty"] if verb is not None else []) + ["from", "up to", "notes"]
        lines.append(table(headers, out))
        refs = self.q("SELECT bv_btnr_nach AS nach FROM w_bildtaf_verweis WHERE bv_btnr_von = ?", (btnr,))
        if refs:
            lines.append("See also: " + ", ".join(r["nach"] for r in refs))
        lines.append("'--' rows belong to the row above (e.g. mounting parts). Image: get_diagram_image(btnr).")
        return "\n".join(lines)

    def diagram_image_path(self, btnr: str) -> tuple[Path, str]:
        bt = self._bildtaf(btnr.strip().upper())
        gid = bt["bildtaf_grafikid"]
        g = self.q("SELECT grafik_format AS fmt FROM w_grafik WHERE grafik_grafikid = ? AND grafik_art = 'Z'", (gid,))
        if not g:
            raise CatalogError(f"diagram {btnr} has no drawing")
        ext = g[0]["fmt"].lower()
        src = IMAGE_DIR / f"{gid}.{ext}"
        if not src.exists():
            raise CatalogError(f"image {src.name} not exported; run `uv run etk-build --images-only`")
        if ext in ("jpg", "jpeg", "png"):
            return src, ext.replace("jpg", "jpeg")
        # TIFF drawings (1-bit) -> PNG, cached
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        dst = CACHE_DIR / f"{gid}.png"
        if not dst.exists():
            from PIL import Image as PILImage
            with PILImage.open(src) as im:
                im.convert("L").save(dst, optimize=True)
        return dst, "png"

    # -- parts -------------------------------------------------------------------

    def _teil(self, sachnrs: Iterable[str]) -> dict[str, dict]:
        s = sorted({x for x in sachnrs if x})
        if not s:
            return {}
        rows = self.q(f"SELECT * FROM w_teil WHERE teil_sachnr IN ({','.join('?' * len(s))})", s)
        return {r["teil_sachnr"]: r for r in rows}

    def _pn(self, sachnr: str, teile: dict[str, dict]) -> str:
        t = teile.get(sachnr)
        return fmt_pn(t["teil_hauptgr"], t["teil_untergrup"], sachnr) if t else fmt_pn(None, None, sachnr)

    def part_info(self, part_number: str, lang: str | None = None) -> str:
        sachnr = parse_pn(part_number)
        t = self._teil([sachnr]).get(sachnr)
        if not t:
            return f"Part {part_number} is not in the catalog."
        names = self.texts([t["teil_textcode"], t["teil_textcode_kom"]], lang)
        lines = [f"{fmt_pn(t['teil_hauptgr'], t['teil_untergrup'], sachnr)} — {names.get(t['teil_textcode'], '')}"
                 + (f" ({t['teil_benennzus']})" if t["teil_benennzus"] else "")]
        if names.get(t["teil_textcode_kom"]):
            lines.append(f"Remark: {names[t['teil_textcode_kom']]}")
        facts = []
        if t["teil_teile_gew"]:
            facts.append(f"weight {t['teil_teile_gew']} kg")
        facts.append("orderable" if t["teil_bestellbar"] == "J" else "not orderable")
        if t["teil_entfall_kez"]:
            facts.append(f"discontinued {fmt_date(t['teil_entfall_dat'])}".strip())
        if t["teil_einsatz"]:
            facts.append(f"introduced {fmt_date(t['teil_einsatz'])}")
        if t["teil_tausch"]:
            facts.append(f"exchange part {t['teil_tausch']}")
        lines.append(", ".join(facts))

        # supersessions
        newer = self.q("SELECT teilatb_sachnr_neu AS s, teilatb_kennz AS k FROM w_teil_atb WHERE teilatb_sachnr_alt = ?", (sachnr,))
        older = self.q("SELECT teilatb_sachnr_alt AS s, teilatb_kennz AS k FROM w_teil_atb WHERE teilatb_sachnr_neu = ?", (sachnr,))
        hist = self.q("""SELECT hist_sachnr AS a, hist_sachnr_h AS b FROM w_hist WHERE hist_sachnr = ? OR hist_sachnr_h = ?""",
                      (sachnr, sachnr))
        rel = [r["s"] for r in newer + older] + [x for h in hist for x in (h["a"], h["b"])] + [t["teil_alt"]]
        kit_parts = self.q("""SELECT ke_pos AS pos, ke_sachnr_einzelteil AS s, ke_menge AS qty FROM w_kompl_einzelteil
                              WHERE ke_sachnr_satz = ? ORDER BY ke_pos""", (sachnr,))
        in_kits = self.q("SELECT DISTINCT ke_sachnr_satz AS s FROM w_kompl_einzelteil WHERE ke_sachnr_einzelteil = ?", (sachnr,))
        rel += [k["s"] for k in kit_parts + in_kits]
        teile = self._teil(rel)
        rnames = self.texts([x["teil_textcode"] for x in teile.values()], lang)

        def desc(s: str) -> str:
            x = teile.get(s)
            return f"{self._pn(s, teile)} {rnames.get(x['teil_textcode'], '') if x else ''}".strip()

        if t["teil_alt"]:
            lines.append(f"Previous number: {desc(t['teil_alt'])}")
        if newer:
            lines.append("Replaced by: " + "; ".join(desc(r["s"]) for r in newer))
        if older:
            lines.append("Replaces: " + "; ".join(desc(r["s"]) for r in older))
        shown = {sachnr, t["teil_alt"], *(r["s"] for r in newer + older)}
        h_other = sorted({h["b"] if h["a"] == sachnr else h["a"] for h in hist} - shown)
        if h_other:
            lines.append("Part history: " + "; ".join(desc(s) for s in h_other))
        if kit_parts:
            lines.append("Kit contents:\n" + table(["pos", "part", "qty"], [(k["pos"], desc(k["s"]), k["qty"]) for k in kit_parts]))
        if in_kits:
            lines.append("Contained in kits: " + "; ".join(desc(k["s"]) for k in in_kits))
        foreign = self.q("SELECT fremdtl_fremdsnr AS n FROM w_fremdtl WHERE fremdtl_sachnr = ?", (sachnr,))
        if foreign:
            lines.append("Other numbers: " + ", ".join(f["n"] for f in foreign))
        si = self.q("SELECT si_doknr AS d, si_dokart AS a FROM w_si WHERE si_sachnr = ?", (sachnr,))
        if si:
            lines.append("Service documents: " + ", ".join(f"{s['d']} ({s['a']})" for s in si[:30]))

        diags = self.q("""SELECT DISTINCT btzeilen_btnr AS btnr FROM w_btzeilen WHERE btzeilen_sachnr = ?""", (sachnr,))
        if diags:
            series = self.q(f"""SELECT f.fztyp_baureihe AS br, COUNT(DISTINCT f.fztyp_mospid) AS n
                                FROM w_bildtaf_suche s JOIN w_fztyp f ON f.fztyp_mospid = s.bildtafs_mospid
                                WHERE s.bildtafs_btnr IN ({','.join('?' * len(diags))})
                                GROUP BY f.fztyp_baureihe ORDER BY f.fztyp_baureihe""", [d["btnr"] for d in diags])
            lines.append(f"Appears in {len(diags)} diagram(s): " + ", ".join(d["btnr"] for d in diags[:25])
                         + (" …" if len(diags) > 25 else ""))
            if series:
                lines.append("Series (models with those diagrams): " + ", ".join(f"{s['br']}({s['n']})" for s in series))
            lines.append("Exact model fitment: where_used(part_number).")
        return "\n".join(lines)

    def where_used(self, part_number: str, series: str = "", lang: str | None = None, limit: int = 40) -> str:
        sachnr = parse_pn(part_number)
        params: list = [sachnr]
        series_sql = ""
        if series:
            series_sql = "AND f.fztyp_baureihe = ?"
            params.append(series.strip().upper())
        rows = self.q(f"""SELECT v.btzeilenv_btnr AS btnr, z.btzeilen_bildposnr AS no, v.btzeilenv_vmenge AS qty,
                                 f.fztyp_mospid AS mospid, f.fztyp_baureihe AS br, f.fztyp_vbez AS vbez,
                                 f.fztyp_karosserie AS body, f.fztyp_ktlgausf AS market
                          FROM w_btzeilen z
                          JOIN w_bildtaf_suche s ON s.bildtafs_btnr = z.btzeilen_btnr
                          JOIN w_btzeilen_verbauung v ON v.btzeilenv_mospid = s.bildtafs_mospid
                               AND v.btzeilenv_btnr = z.btzeilen_btnr AND v.btzeilenv_pos = z.btzeilen_pos
                          JOIN w_fztyp f ON f.fztyp_mospid = s.bildtafs_mospid
                          WHERE z.btzeilen_sachnr = ? {series_sql}
                          GROUP BY v.btzeilenv_btnr, f.fztyp_mospid, z.btzeilen_pos
                          ORDER BY f.fztyp_baureihe, v.btzeilenv_btnr, f.fztyp_vbez, f.fztyp_karosserie""", params)
        teil = self._teil([sachnr]).get(sachnr)
        name = self.texts([teil["teil_textcode"]], lang).get(teil["teil_textcode"], "") if teil else ""
        head = f"{self._pn(sachnr, {sachnr: teil} if teil else {})} {name}".strip()
        if not rows:
            return f"{head}: not used in any model diagram" + (f" of series {series}" if series else "") + "."
        titles_tc = {r["btnr"]: None for r in rows}
        bts = self.q(f"SELECT bildtaf_btnr AS b, bildtaf_textc AS tc FROM w_bildtaf WHERE bildtaf_btnr IN ({','.join('?' * len(titles_tc))})",
                     list(titles_tc))
        tmap = {b["b"]: b["tc"] for b in bts}
        titles = self.texts(tmap.values(), lang)
        grouped: dict[tuple[str, str], dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
        for r in rows:
            grouped[(r["br"], r["btnr"])][f"no {r['no']}, qty {r['qty']}"].append(
                f"{r['vbez']} {r['body']} {r['market']} [{r['mospid']}]")
        lines = [f"{head} — used in {len({r['mospid'] for r in rows})} model(s), {len(grouped)} series/diagram combination(s):"]
        for i, ((br, btnr), uses) in enumerate(grouped.items()):
            if i >= limit:
                lines.append(f"… {len(grouped) - limit} more (filter with series=...)")
                break
            lines.append(f"- {br} {btnr} {titles.get(tmap.get(btnr), '')}")
            for use, models in uses.items():
                lines.append(f"    {use}: " + ", ".join(models))
        return "\n".join(lines)

    def search_parts(self, text: str, mospid: int | None = None, series: str = "", lang: str | None = None,
                     limit: int = 60) -> str:
        if not text or len(text.strip()) < 2:
            raise CatalogError("search text must have at least 2 characters")
        iso, reg = parse_lang(lang)
        codes = [r["c"] for r in self.q("""SELECT ben_textcode AS c FROM w_ben_gk
                                           WHERE ben_iso = ? AND ben_regiso = ? AND ben_text LIKE ? LIMIT 20000""",
                                        (iso, reg, f"%{text.strip()}%"))]
        if not codes:
            return f"No {iso} texts contain {text!r}. Try another language (lang='en' or 'de') or a shorter word."
        import json
        jcodes = json.dumps(codes)
        if mospid:
            _, header = self.model_header(mospid, lang)
            rows = self.q("""SELECT v.btzeilenv_btnr AS btnr, z.btzeilen_bildposnr AS no, v.btzeilenv_sachnr AS s,
                                    v.btzeilenv_vmenge AS qty, v.btzeilenv_textcode AS tc, b.bildtaf_textc AS btc,
                                    t.teil_hauptgr AS hg, t.teil_untergrup AS ug, t.teil_benennzus AS zus,
                                    z.btzeilen_eins AS eins, z.btzeilen_auslf AS auslf
                             FROM w_btzeilen_verbauung v
                             JOIN w_btzeilen z ON z.btzeilen_btnr = v.btzeilenv_btnr AND z.btzeilen_pos = v.btzeilenv_pos
                             JOIN w_bildtaf b ON b.bildtaf_btnr = v.btzeilenv_btnr
                             LEFT JOIN w_teil t ON t.teil_sachnr = v.btzeilenv_sachnr
                             WHERE v.btzeilenv_mospid = ? AND v.btzeilenv_textcode IN (SELECT value FROM json_each(?))
                             GROUP BY v.btzeilenv_btnr, v.btzeilenv_pos
                             ORDER BY v.btzeilenv_btnr, v.btzeilenv_pos LIMIT ?""", (mospid, jcodes, limit + 1))
            names = self.texts([r["tc"] for r in rows] + [r["btc"] for r in rows], lang)
            # rows that differ only in conditions look identical here; get_diagram shows the difference
            out = list(dict.fromkeys(
                (fmt_pn(r["hg"], r["ug"], r["s"]), names.get(r["tc"], ""), r["zus"] or "", r["qty"],
                 f"{r['btnr']} #{r['no']}", names.get(r["btc"], ""), fmt_date(r["eins"]), fmt_date(r["auslf"]))
                for r in rows[:limit]))
            more = "\n(more results; refine the text)" if len(rows) > limit else ""
            return (f"{header}\n" + table(["part number", "description", "suppl.", "qty", "diagram #", "diagram title",
                                           "from", "up to"], out, empty=f"No parts matching {text!r} for this model.") + more)
        params: list = [jcodes]
        series_sql = ""
        if series:
            series_sql = """AND EXISTS (SELECT 1 FROM w_btzeilen z JOIN w_bildtaf_suche s ON s.bildtafs_btnr = z.btzeilen_btnr
                                        JOIN w_fztyp f ON f.fztyp_mospid = s.bildtafs_mospid
                                        WHERE z.btzeilen_sachnr = t.teil_sachnr AND f.fztyp_baureihe = ?)"""
            params.append(series.strip().upper())
        rows = self.q(f"""SELECT t.teil_sachnr AS s, t.teil_hauptgr AS hg, t.teil_untergrup AS ug, t.teil_textcode AS tc,
                                 t.teil_benennzus AS zus, t.teil_bestellbar AS orderable
                          FROM w_teil t WHERE t.teil_textcode IN (SELECT value FROM json_each(?)) {series_sql}
                          ORDER BY t.teil_hauptgr, t.teil_untergrup, t.teil_sachnr LIMIT ?""", (*params, limit + 1))
        names = self.texts([r["tc"] for r in rows], lang)
        out = [(fmt_pn(r["hg"], r["ug"], r["s"]), names.get(r["tc"], ""), r["zus"] or "",
                "" if r["orderable"] == "J" else "not orderable") for r in rows[:limit]]
        more = "\n(more results; add series=... or mospid=... to narrow)" if len(rows) > limit else ""
        return table(["part number", "description", "suppl.", "status"], out, empty=f"No parts matching {text!r}.") + more

    def fluid_capacities(self, series: str, query: str = "", lang: str | None = None) -> str:
        iso, reg = parse_lang(lang)
        col = {"enUS": "enus"}.get(iso + reg, iso)
        if col not in ("de", "en", "fr", "nl", "it", "es", "sv", "ja", "enus"):
            col = "en"
        # stored as 'E83' or, for numbered series, with the class digit in front: '3E46'
        br = series.strip().upper()
        rows = self.q("""SELECT * FROM w_fuellmengen
                         WHERE fuellmengen_baureihe = ? OR (length(fuellmengen_baureihe) = 4 AND substr(fuellmengen_baureihe, 2) = ?)
                         ORDER BY fuellmengen_modell, fuellmengen_typ, fuellmengen_ab""", (br, br))
        ql = query.lower().split()
        rows = [r for r in rows if all(any(q in str(r[c] or "").lower() for c in
                                           ("fuellmengen_modell", "fuellmengen_typ", "fuellmengen_motor", "fuellmengen_getriebeben"))
                                       for q in ql)]
        out = [(r["fuellmengen_modell"], r["fuellmengen_typ"], r["fuellmengen_motor"], fmt_date(r["fuellmengen_ab"]),
                fmt_date(r["fuellmengen_bis"]), r["fuellmengen_fm_motor"], r["fuellmengen_getriebeben"], r["fuellmengen_fm_getriebe"],
                r["fuellmengen_fm_ha"], r["fuellmengen_fm_km_ohneac"], r["fuellmengen_fm_km_mitac"], r["fuellmengen_fm_bremse"],
                r[f"fuellmengen_hw_{col}"]) for r in rows]
        return ("Capacities in litres.\n" + table(
            ["model", "type", "engine", "from", "up to", "engine oil", "gearbox", "gearbox oil", "rear axle",
             "coolant w/o AC", "coolant w/ AC", "brake fluid", "note"], out, empty=f"No fluid capacity data for {series}."))

    # -- raw SQL -----------------------------------------------------------------

    def sql(self, query: str, max_rows: int = 200, timeout_s: float = 30.0) -> str:
        if not re.match(r"^\s*(SELECT|WITH|EXPLAIN|PRAGMA\s+table_info)\b", query, re.I):
            raise CatalogError("only SELECT / WITH / EXPLAIN / PRAGMA table_info queries are allowed")
        deadline = time.monotonic() + timeout_s
        self.con.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10000)
        try:
            cur = self.con.execute(query)
            cols = [d[0] for d in cur.description or ()]
            rows = cur.fetchmany(max_rows + 1)
        except sqlite3.OperationalError as e:
            if "interrupted" in str(e):
                raise CatalogError(f"query took longer than {timeout_s:.0f}s and was stopped; add indexed filters") from e
            raise CatalogError(str(e)) from e
        finally:
            self.con.set_progress_handler(None, 0)
        more = f"\n(first {max_rows} rows shown)" if len(rows) > max_rows else ""
        return table(cols, rows[:max_rows], empty="(no rows)") + more

    def describe(self, table_name: str = "") -> str:
        if table_name:
            cols = self.q(f"PRAGMA table_info({re.sub(r'[^A-Za-z0-9_]', '', table_name)})")
            if not cols:
                raise CatalogError(f"no table {table_name!r}")
            idx = self.q("SELECT name, sql FROM sqlite_master WHERE type = 'index' AND tbl_name = ? AND sql IS NOT NULL", (table_name,))
            n = self.con.execute(f"SELECT COUNT(*) FROM {re.sub(r'[^A-Za-z0-9_]', '', table_name)}").fetchone()[0]
            pk = [c["name"] for c in sorted((c for c in cols if c["pk"]), key=lambda c: c["pk"])]
            return (f"{table_name}: {n:,} rows, primary key ({', '.join(pk)})\n"
                    + "\n".join(f"  {c['name']} {c['type']}" for c in cols)
                    + ("\nindexes:\n" + "\n".join(f"  {i['sql']}" for i in idx) if idx else ""))
        rows = self.q("SELECT tbl, stored FROM _loaded ORDER BY tbl")
        meta = self.meta()
        return (f"ETK data version {meta.get('etk.Version.CD', '?')} (publication {meta.get('etk.Datum.Publikationsdaten', '?')}), "
                f"built {meta.get('build.date', '?')}\n" + (__doc__ or "") + "\nTables:\n"
                + "\n".join(f"  {r['tbl']} ({r['stored']:,} rows)" for r in rows))


def _validity(lenkg, auto, eins, auslf) -> str:
    parts = []
    if lenkg:
        parts.append(STEERING.get(lenkg, lenkg))
    if auto:
        parts.append({"A": "automatic", "M": "manual"}.get(auto, f"gearbox {auto}"))
    if eins:
        parts.append(f"from {fmt_date(eins)}")
    if auslf:
        parts.append(f"up to {fmt_date(auslf)}")
    return ", ".join(parts)


def _chunks(seq: list, n: int):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]
