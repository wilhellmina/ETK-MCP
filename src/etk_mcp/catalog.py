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

import json
import re
import sqlite3
import threading
import time
from collections import Counter, defaultdict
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

# Main groups outside the vehicle's own parts: technical literature, service scopes/kits, retrofit &
# accessories, accessories, shop accessories, universal accessories, inspection kits.
ACCESSORY_HGS = ["01", "02", "03", "80", "81", "82", "88"]

# Placeholder document numbers in w_si
DOC_PLACEHOLDERS = {"sieheEtikett": "see label", "> ASAP": "see ASAP", "No Stock": ""}

TOP_SERIES = 15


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

    def _texts_in(self, codes: list[int], iso: str, reg: str) -> dict[int, str]:
        out: dict[int, str] = {}
        for chunk in _chunks(codes, 900):
            rows = self.con.execute(
                f"SELECT ben_textcode, ben_text FROM w_ben_gk WHERE ben_iso = ? AND ben_regiso = ? "
                f"AND ben_textcode IN ({_qm(chunk)})", (iso, reg, *chunk)).fetchall()
            out.update((code, text) for code, text in rows if text)
        return out

    def texts(self, codes: Iterable, lang: str | None) -> dict[int, str]:
        """textcode -> text in `lang`, falling back to English, then German.
        Some entries hold the untranslated German text in other languages' slots; for those the English
        translation is used when there is one."""
        want = sorted({int(c) for c in codes if c})
        if not want:
            return {}
        iso, reg = parse_lang(lang)
        out = self._texts_in(want, iso, reg)
        if (iso, reg) == ("de", ""):
            return out
        en = self._texts_in(want, "en", "") if (iso, reg) != ("en", "") else dict(out)
        de = self._texts_in(want, "de", "")
        for code in want:
            text = out.get(code)
            if not text or (text == de.get(code) and en.get(code) and en[code] != text):
                if en.get(code):
                    out[code] = en[code]
                elif de.get(code):
                    out[code] = de[code]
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

    def find_models(self, query: str = "", series: str = "", limit: int = 60, lang: str | None = None,
                    exact_series: bool = False) -> str:
        where, params = [], []
        if series:
            codes = self.series_codes(series, exact_series)
            where.append(f"UPPER(fztyp_baureihe) IN ({_qm(codes)})")
            params += codes
        for tok in query.split():
            t = tok.upper()
            codes = self.series_codes(t, exact_series)
            where.append(f"""(UPPER(fztyp_typschl) = ? OR UPPER(fztyp_baureihe) IN ({_qm(codes)}) OR UPPER(fztyp_ktlgausf) = ?
                            OR fztyp_vbez LIKE ? OR fztyp_erwvbez LIKE ? OR fztyp_motor LIKE ? OR fztyp_karosserie LIKE ?
                            OR CAST(fztyp_mospid AS TEXT) = ?)""")
            params += [t, *codes, t, f"%{tok}%", f"%{tok}%", f"{tok}%", f"{tok}%", tok]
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
        more = f"\n(showing {limit} of {len(by_mosp)} models; narrow the query)" if len(by_mosp) > limit else ""
        series_found = {r["fztyp_baureihe"] for r in rows}
        if not exact_series and any(s + "N" in series_found for s in series_found):
            more += "\nSeries codes ending in N are the facelift (LCI); exact_series=true leaves them out."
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

    def comments(self, ids: Iterable, lang: str | None) -> dict[int, dict]:
        """Footnote id -> {"text", "codes"}. A footnote is a list of fixed phrases (darstellung 'F': "For vehicles
        with", "and", ...) and option items ('N': code + text, sign komm_vz '-' = vehicles WITHOUT that option).
        `codes` holds the signed option codes, e.g. {'-S205A', '+S2MAA'}."""
        ids = sorted({int(i) for i in ids if i})
        if not ids:
            return {}
        rows = self.q(f"SELECT * FROM w_komm WHERE komm_id IN ({_qm(ids)}) ORDER BY komm_id, komm_pos", ids)
        names = self.texts([r["komm_textcode"] for r in rows], lang)
        parts: dict[int, list[tuple[str, str]]] = defaultdict(list)
        codes: dict[int, set[str]] = defaultdict(set)
        for r in rows:
            text = names.get(r["komm_textcode"], "")
            if r["komm_darstellung"] == "F":
                parts[r["komm_id"]].append(("F", text))
                continue
            item = f"{r['komm_code']} {text}".strip() if r["komm_code"] else text
            negated = r["komm_vz"] == "-"
            if negated:
                item = f"NOT {item}"
            if r["komm_code"]:
                codes[r["komm_id"]].add(("-" if negated else "+") + r["komm_code"])
            parts[r["komm_id"]].append(("N", item))
        out = {}
        for kid, ps in parts.items():
            s, prev = "", None
            for i, (kind, t) in enumerate(ps):
                if not t:
                    continue
                if not s:  # a leading phrase introduces the list: "For vehicles with: ..."
                    s = t + (":" if kind == "F" and i + 1 < len(ps) else "")
                else:
                    s += (", " if kind == prev == "N" else " ") + t
                prev = kind
            out[kid] = {"text": s, "codes": codes[kid]}
        return out

    def conditions(self, btnr: str, lang: str | None) -> dict[str, dict]:
        """Condition key (btzeilen_bedkez) -> {"text", "codes", "negated"} for one diagram.
        Elements with sign '-' mean the vehicle does NOT have that option."""
        terms = self.q("SELECT btebg_kez AS kez, btebg_vz AS vz, btebg_gesamtterm AS term FROM w_bte_bedgesamt WHERE btebg_btnr = ?", (btnr,))
        if not terms:
            return {}
        elems = self.q("""SELECT e.btebe_kez AS kez, e.btebe_ogid AS og, e.btebe_pos AS pos, e.btebe_vz AS vz,
                                 b.bed_textcode AS tc, s.bedsala_art AS art, s.bedsala_pnr AS pnr, s.bedsala_hz AS hz
                          FROM w_bte_bedelem e LEFT JOIN w_bed b ON b.bed_elemid = e.btebe_elemid
                          LEFT JOIN w_bed_sala s ON s.bedsala_id = e.btebe_elemid
                          WHERE e.btebe_btnr = ? ORDER BY e.btebe_kez, e.btebe_ogid, e.btebe_pos""", (btnr,))
        ogs = {(r["kez"], r["og"]): r["vart"] for r in
               self.q("SELECT btebo_kez AS kez, btebo_ogid AS og, btebo_vart AS vart FROM w_bte_bedog WHERE btebo_btnr = ?", (btnr,))}
        names = self.texts([e["tc"] for e in elems], lang)
        groups: dict[tuple[str, str], list[str]] = defaultdict(list)
        codes: dict[str, set[str]] = defaultdict(set)
        uncoded: set[str] = set()  # conditions with free-text elements can't be matched against footnote codes
        for e in elems:
            code = f"{e['art'] or ''}{e['pnr'] or ''}{e['hz'] or ''}" if e["pnr"] else ""
            label = f"{code} {names.get(e['tc'], '')}".strip() if code else names.get(e["tc"], "?")
            negated = e["vz"] == "-"
            groups[(e["kez"], e["og"])].append(("NOT " if negated else "") + label)
            if code:
                codes[e["kez"]].add(("-" if negated else "+") + code)
            else:
                uncoded.add(e["kez"])
        out = {}
        for t in terms:
            def repl(m: re.Match) -> str:
                items = groups.get((t["kez"], m.group(0)), [])
                joiner = " OR " if ogs.get((t["kez"], m.group(0))) == "O" else " AND "
                s = joiner.join(items) or m.group(0)
                return f"({s})" if len(items) > 1 else s
            expr = re.sub(r"[A-Z][A-Z_]*", repl, t["term"] or "")
            expr = expr.replace("&", " AND ").replace("|", " OR ").replace("!", "NOT ")
            negated = t["vz"] == "-"
            out[t["kez"]] = {"text": ("NOT " if negated else "") + expr,
                             "codes": set() if t["kez"] in uncoded else codes[t["kez"]], "negated": negated}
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
        diag_note_id = bt["bildtaf_kommbt"]
        comm = self.comments([c for r in rows for c in (r["btzeilen_kommvor"], r["btzeilen_kommnach"], r["btzeilen_kommbt"])]
                             + [diag_note_id], lang)
        diag_note = comm.get(diag_note_id)
        conds = self.conditions(btnr, lang)

        row_notes: list[list[str]] = []
        for r in rows:
            # the diagram's own footnote is printed once in the header, not on every row
            ids = [i for i in dict.fromkeys((r["btzeilen_kommvor"], r["btzeilen_kommnach"], r["btzeilen_kommbt"]))
                   if i and i != diag_note_id and i in comm]
            notes = [comm[i]["text"] for i in ids if comm[i]["text"]]
            stated = set(diag_note["codes"]) if diag_note else set()
            for i in ids:
                stated |= comm[i]["codes"]
            kez = r["btzeilen_bedkez"]
            if kez:
                c = conds.get(kez)
                if c is None:
                    notes.append(f"if condition {kez}")
                elif not (c["codes"] and not c["negated"] and c["codes"] <= stated):  # skip if a footnote says the same
                    notes.append(f"if {c['text']}")
            if r["btzeilen_lenkg"]:
                notes.append(STEERING.get(r["btzeilen_lenkg"], r["btzeilen_lenkg"]))
            if r["btzeilen_automatik"]:
                notes.append({"A": "automatic", "M": "manual"}.get(r["btzeilen_automatik"], f"gearbox {r['btzeilen_automatik']}"))
            if r["orderable"] == "N":
                notes.append("not orderable")
            if r["entfall"]:
                notes.append("discontinued")
            row_notes.append(notes)

        # notes on every row go to the header; long notes that repeat become numbered footnotes
        common = [n for n in (row_notes[0] if row_notes else []) if len(row_notes) > 1 and all(n in ns for ns in row_notes)]
        counts = Counter(n for ns in row_notes for n in set(ns) if n not in common)
        keys: dict[str, str] = {}
        for ns in row_notes:
            for n in ns:
                if n not in common and n not in keys and counts[n] > 1 and len(n) > 30:
                    keys[n] = f"[{len(keys) + 1}]"

        out = []
        for r, ns in zip(rows, row_notes):
            v = verb.get(r["btzeilen_pos"]) if verb else None
            name = names.get(v["tc"]) if v and v["tc"] else None
            name = name or names.get(r["ttc"], "")
            row = [r["btzeilen_bildposnr"], fmt_pn(r["hg"], r["ug"], r["btzeilen_sachnr"]), name, r["zus"] or ""]
            if verb is not None:
                row.append(v["qty"] if v else "")
            out.append(row + [fmt_date(r["btzeilen_eins"]), fmt_date(r["btzeilen_auslf"]),
                              "; ".join(keys.get(n, n) for n in ns if n not in common)])
        if diag_note and diag_note["text"]:
            lines.append(f"Diagram note: {diag_note['text']}")
        if common:
            lines.append("All rows: " + "; ".join(common))
        headers = ["no", "part number", "description", "suppl."] + (["qty"] if verb is not None else []) + ["from", "up to", "notes"]
        lines.append(table(headers, out))
        if keys:
            lines.append("Notes:\n" + "\n".join(f"{k} {n}" for n, k in keys.items()))
        refs = self.q("SELECT bv_btnr_nach AS nach FROM w_bildtaf_verweis WHERE bv_btnr_von = ?", (btnr,))
        if refs:
            lines.append("See also: " + ", ".join(r["nach"] for r in refs))
        lines.append("'--' rows belong to the row above (e.g. mounting parts). Conditions: NOT = vehicle without that "
                     "option. Image: get_diagram_image(btnr).")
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

    # -- series helpers ----------------------------------------------------------

    def series_codes(self, series: str, exact: bool = False) -> list[str]:
        """'E92' -> ['E92', 'E92N']: the facelift (LCI) series, coded with an 'N' suffix, is included
        unless `exact` or the LCI code itself was given."""
        s = (series or "").strip().upper()
        if not s:
            return []
        return [s] if exact or s.endswith("N") else [s, s + "N"]

    def series_models(self, codes: Sequence[str]) -> dict[int, dict]:
        """mospid -> model summary for every model of the given series codes (ordered by series, model, body, market)."""
        codes = list(codes)
        if not codes:
            return {}
        rows = self.q(f"""SELECT fztyp_mospid AS mospid, fztyp_baureihe AS br, fztyp_vbez AS vbez,
                                 fztyp_karosserie AS body, fztyp_ktlgausf AS market
                          FROM w_fztyp WHERE fztyp_baureihe IN ({_qm(codes)})
                          GROUP BY fztyp_mospid
                          ORDER BY fztyp_baureihe, fztyp_vbez, fztyp_karosserie, fztyp_ktlgausf, fztyp_mospid""", codes)
        return {r["mospid"]: r for r in rows}

    def _text_codes(self, text: str, lang: str | None) -> list[int]:
        iso, reg = parse_lang(lang)
        return [r["c"] for r in self.q("""SELECT ben_textcode AS c FROM w_ben_gk
                                          WHERE ben_iso = ? AND ben_regiso = ? AND ben_text LIKE ? LIMIT 20000""",
                                       (iso, reg, f"%{text.strip()}%"))]

    # -- parts -------------------------------------------------------------------

    def _teil(self, sachnrs: Iterable[str]) -> dict[str, dict]:
        s = sorted({x for x in sachnrs if x})
        if not s:
            return {}
        rows = self.q(f"SELECT * FROM w_teil WHERE teil_sachnr IN ({_qm(s)})", s)
        return {r["teil_sachnr"]: r for r in rows}

    def _pn(self, sachnr: str, teile: dict[str, dict]) -> str:
        t = teile.get(sachnr)
        return fmt_pn(t["teil_hauptgr"], t["teil_untergrup"], sachnr) if t else fmt_pn(None, None, sachnr)

    def _documents(self, docs: list[dict], lang: str | None) -> list[str]:
        """w_si rows -> 'Installation instructions (EBA): 01 29 0 ...'. Document types are translated via w_abk."""
        kinds = sorted({d["a"] for d in docs if d["a"]})
        tcs: dict[str, int] = {}
        if kinds:
            for r in self.q(f"""SELECT abk_kuerzel AS k, abk_textcode AS tc FROM w_abk WHERE abk_kuerzel IN ({_qm(kinds)})
                                ORDER BY abk_art = 'B' DESC""", kinds):
                tcs.setdefault(r["k"], r["tc"])
        names = self.texts(tcs.values(), lang)
        out = []
        for d in docs:
            kind = names.get(tcs.get(d["a"]), "") if d["a"] in tcs else ""
            label = f"{kind} ({d['a']})" if kind else (d["a"] or "")
            value = DOC_PLACEHOLDERS.get(d["d"], d["d"])
            out.append(f"{label}: {value}" if value else label)
        return list(dict.fromkeys(out))

    def part_info(self, part_number: str, lang: str | None = None) -> str:
        sachnr = parse_pn(part_number)
        t = self._teil([sachnr]).get(sachnr)
        if not t:
            return f"Part {part_number} is not in the catalog."
        names = self.texts([t["teil_textcode"], t["teil_textcode_kom"]], lang)
        lines = [f"{fmt_pn(t['teil_hauptgr'], t['teil_untergrup'], sachnr)} — {names.get(t['teil_textcode'], '')}"
                 + (f" ({t['teil_benennzus']})" if t["teil_benennzus"] else "")]
        remark = names.get(t["teil_textcode_kom"])
        if remark:
            untranslated = (parse_lang(lang) != ("de", "")
                            and self._texts_in([t["teil_textcode_kom"]], "de", "").get(t["teil_textcode_kom"]) == remark)
            lines.append(f"Remark{' (German original, no translation)' if untranslated else ''}: {remark}")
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
            docs = self._documents(si, lang)
            lines.append("Documents: " + "; ".join(docs[:20]) + (f"; … +{len(docs) - 20} more" if len(docs) > 20 else ""))

        diags = [d["btnr"] for d in self.q("SELECT DISTINCT btzeilen_btnr AS btnr FROM w_btzeilen WHERE btzeilen_sachnr = ?", (sachnr,))]
        if diags:
            series = self.q(f"""SELECT f.fztyp_baureihe AS br, COUNT(DISTINCT f.fztyp_mospid) AS n
                                FROM w_bildtaf_suche s JOIN w_fztyp f ON f.fztyp_mospid = s.bildtafs_mospid
                                WHERE s.bildtafs_btnr IN (SELECT value FROM json_each(?))
                                GROUP BY f.fztyp_baureihe ORDER BY n DESC, f.fztyp_baureihe""", (json.dumps(diags),))
            lines.append(f"Appears in {len(diags)} diagram(s): " + ", ".join(diags[:25])
                         + (f", … +{len(diags) - 25} more" if len(diags) > 25 else ""))
            if series:
                top, rest = series[:TOP_SERIES], series[TOP_SERIES:]
                txt = ", ".join(f"{s['br']}({s['n']})" for s in top)
                if rest:
                    txt += f", … +{len(rest)} more series ({sum(s['n'] for s in rest)} models)"
                lines.append(f"Series with those diagrams ({len(series)}, by model count): {txt}")
            lines.append("Exact model fitment: where_used(part_number[, series]).")
        return "\n".join(lines)

    def where_used(self, part_number: str, series: str = "", lang: str | None = None, limit: int = 40,
                   compact: bool = False, exact_series: bool = False) -> str:
        sachnr = parse_pn(part_number)
        codes = self.series_codes(series, exact_series)
        series_sql = f"AND f.fztyp_baureihe IN ({_qm(codes)})" if codes else ""
        rows = self.q(f"""SELECT v.btzeilenv_btnr AS btnr, z.btzeilen_bildposnr AS no, v.btzeilenv_vmenge AS qty,
                                 f.fztyp_mospid AS mospid, f.fztyp_baureihe AS br
                          FROM w_btzeilen z
                          JOIN w_bildtaf_suche s ON s.bildtafs_btnr = z.btzeilen_btnr
                          JOIN w_btzeilen_verbauung v ON v.btzeilenv_mospid = s.bildtafs_mospid
                               AND v.btzeilenv_btnr = z.btzeilen_btnr AND v.btzeilenv_pos = z.btzeilen_pos
                          JOIN w_fztyp f ON f.fztyp_mospid = s.bildtafs_mospid
                          WHERE z.btzeilen_sachnr = ? {series_sql}
                          GROUP BY v.btzeilenv_btnr, f.fztyp_mospid, z.btzeilen_pos
                          ORDER BY f.fztyp_baureihe, v.btzeilenv_btnr, z.btzeilen_pos""", [sachnr, *codes])
        teil = self._teil([sachnr]).get(sachnr)
        name = self.texts([teil["teil_textcode"]], lang).get(teil["teil_textcode"], "") if teil else ""
        head = f"{self._pn(sachnr, {sachnr: teil} if teil else {})} {name}".strip()
        if not rows:
            return f"{head}: not used in any model diagram" + (f" of series {', '.join(codes)}" if codes else "") + "."
        titles = self._diagram_titles({r["btnr"] for r in rows}, lang)
        all_models = self.series_models(sorted({r["br"] for r in rows}))

        # series -> usage (diagram, callout, qty) -> models; then merge usages that share the same model set
        usage: dict[str, dict[tuple, set[int]]] = defaultdict(lambda: defaultdict(set))
        for r in rows:
            usage[r["br"]][(r["btnr"], r["no"], r["qty"])].add(r["mospid"])
        groups: list[tuple[str, frozenset, list[tuple]]] = []
        for br in sorted(usage):
            by_set: dict[frozenset, list[tuple]] = {}
            for use, ms in usage[br].items():
                by_set.setdefault(frozenset(ms), []).append(use)
            groups += [(br, ms, uses) for ms, uses in by_set.items()]

        n_models = len({r["mospid"] for r in rows})
        lines = [f"{head} — used in {n_models} model(s) of {len(usage)} series"
                 + (f" ({', '.join(codes)})" if codes else "") + ":"]
        last_br = None
        for br, ms, uses in groups[:limit]:
            in_series = {m: x for m, x in all_models.items() if x["br"] == br}
            if br != last_br:
                lines.append(f"- {br} ({len(in_series)} models in series)")
                last_br = br
            callouts: dict[str, list[str]] = {}
            for btnr, no, qty in uses:
                callouts.setdefault(btnr, []).append(f"#{no} ×{qty}")
            use_txt = "; ".join(f"{btnr} {titles.get(btnr, '')} {', '.join(c)}" for btnr, c in callouts.items())
            lines.append(f"    {use_txt}: {_model_set(ms, in_series, compact)}")
        if len(groups) > limit:
            lines.append(f"… showing {limit} of {len(groups)} usage groups; narrow with series=..."
                         + ("" if compact else " or use compact=true"))
        return "\n".join(lines)

    def _diagram_titles(self, btnrs: Iterable[str], lang: str | None) -> dict[str, str]:
        b = sorted(set(btnrs))
        if not b:
            return {}
        rows = self.q("""SELECT bildtaf_btnr AS b, bildtaf_textc AS tc FROM w_bildtaf
                         WHERE bildtaf_btnr IN (SELECT value FROM json_each(?))""", (json.dumps(b),))
        names = self.texts([r["tc"] for r in rows], lang)
        return {r["b"]: names.get(r["tc"], "") for r in rows}

    def _scope(self, mospid: int | None, series: str, exact_series: bool, lang: str | None):
        """-> (mospids, models-by-mospid or None for a single model, header line)"""
        if mospid:
            _, header = self.model_header(mospid, lang)
            return [mospid], None, header
        codes = self.series_codes(series, exact_series)
        models = self.series_models(codes)
        if not models:
            raise CatalogError(f"unknown series {series!r}; see list_series")
        return list(models), models, f"Series {' + '.join(codes)}: {len(models)} models"

    def search_parts(self, text: str = "", mospid: int | None = None, series: str = "", hg: str = "",
                     diagram: str = "", exclude_accessories: bool = False, group_by_part: bool = False,
                     lang: str | None = None, limit: int = 60, exact_series: bool = False) -> str:
        text, diagram = (text or "").strip(), (diagram or "").strip()
        if len(text) < 2 and len(diagram) < 2:
            raise CatalogError("give a part name (`text`, 2+ characters) and/or a diagram title (`diagram`)")
        iso, _ = parse_lang(lang)
        hgs = parse_hgs(hg)
        codes = self._text_codes(text, lang) if text else None
        if codes == []:
            return f"No {iso} texts contain {text!r}. Try another language (lang='en' or 'de') or a shorter word."
        if not mospid and not series:
            if diagram:
                raise CatalogError("the diagram filter needs mospid or series")
            return self._search_parts_catalog(text, codes or [], hgs, exclude_accessories, lang, limit)
        mosps, models, header = self._scope(mospid, series, exact_series, lang)

        where = ["v.btzeilenv_mospid IN (SELECT value FROM json_each(?))"]
        params: list = [json.dumps(mosps)]
        if diagram:
            given = parse_btnrs(diagram)
            if given:  # diagram numbers, e.g. '51_5848' or '51_5848, 51_5847'
                btnrs = [r["b"] for r in self.q("""SELECT DISTINCT bildtafs_btnr AS b FROM w_bildtaf_suche
                                                      WHERE bildtafs_mospid IN (SELECT value FROM json_each(?))
                                                        AND bildtafs_btnr IN (SELECT value FROM json_each(?))""",
                                                   (json.dumps(mosps), json.dumps(given)))]
                if not btnrs:
                    return f"{header}\nDiagram {', '.join(given)} is not in this {'model' if mospid else 'series'}'s catalog."
            else:      # title text
                dcodes = self._text_codes(diagram, lang)
                btnrs = [r["b"] for r in self.q("""SELECT DISTINCT s.bildtafs_btnr AS b FROM w_bildtaf_suche s
                                                      JOIN w_bildtaf b ON b.bildtaf_btnr = s.bildtafs_btnr
                                                      WHERE s.bildtafs_mospid IN (SELECT value FROM json_each(?))
                                                        AND b.bildtaf_textc IN (SELECT value FROM json_each(?))""",
                                                   (json.dumps(mosps), json.dumps(dcodes)))] if dcodes else []
                if not btnrs:
                    return f"{header}\nNo diagram titles contain {diagram!r}. Try find_diagrams with a shorter word."
            where.append("v.btzeilenv_btnr IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(btnrs))
        if codes is not None:
            where.append("v.btzeilenv_textcode IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(codes))
        if hgs:
            where.append(f"b.bildtaf_hg IN ({_qm(hgs)})")
            params += hgs
        if exclude_accessories:
            where.append(f"b.bildtaf_hg NOT IN ({_qm(ACCESSORY_HGS)})")
            params += ACCESSORY_HGS
        rows = self.q(f"""SELECT v.btzeilenv_mospid AS mospid, v.btzeilenv_btnr AS btnr, v.btzeilenv_pos AS pos,
                                 z.btzeilen_bildposnr AS no, v.btzeilenv_sachnr AS s, v.btzeilenv_vmenge AS qty,
                                 v.btzeilenv_textcode AS tc, b.bildtaf_textc AS btc, b.bildtaf_hg AS bhg,
                                 t.teil_hauptgr AS hg, t.teil_untergrup AS ug, t.teil_benennzus AS zus,
                                 z.btzeilen_eins AS eins, z.btzeilen_auslf AS auslf
                          FROM w_btzeilen_verbauung v
                          JOIN w_btzeilen z ON z.btzeilen_btnr = v.btzeilenv_btnr AND z.btzeilen_pos = v.btzeilenv_pos
                          JOIN w_bildtaf b ON b.bildtaf_btnr = v.btzeilenv_btnr
                          LEFT JOIN w_teil t ON t.teil_sachnr = v.btzeilenv_sachnr
                          WHERE {' AND '.join(where)}""", params)

        # one entry per diagram row; with a series, collect which models have it and with what quantity
        entries: dict[tuple, dict] = {}
        for r in rows:
            e = entries.setdefault((r["btnr"], r["pos"]), {**r, "models": set(), "qtys": []})
            e["models"].add(r["mospid"])
            if r["qty"] not in e["qtys"]:
                e["qtys"].append(r["qty"])
        names = self.texts([e["tc"] for e in entries.values()] + [e["btc"] for e in entries.values()], lang)
        # real catalog groups first; literature, service kits, retrofit and accessories (01/02/03/80-82/88) last
        ordered = sorted(entries.values(), key=lambda e: (e["bhg"] in ACCESSORY_HGS, e["btnr"], e["pos"]))

        def models_txt(ms: set) -> str:
            return "all" if len(ms) == len(models) else f"{len(ms)}/{len(models)}"

        def qty_txt(qs: list) -> str:
            return "/".join(str(q) for q in qs)

        if group_by_part:
            parts: dict[str, dict] = {}
            for e in ordered:
                p = parts.setdefault(e["s"], {**e, "where": [], "models": set(), "qtys": []})
                p["where"].append(f"{e['btnr']} #{e['no']}")
                p["models"] |= e["models"]
                p["qtys"] += [q for q in e["qtys"] if q not in p["qtys"]]
            headers = ["part number", "description", "suppl.", "qty", "diagram #"] + (["models"] if models else [])
            out = [[fmt_pn(p["hg"], p["ug"], p["s"]), names.get(p["tc"], ""), p["zus"] or "", qty_txt(p["qtys"]),
                    ", ".join(dict.fromkeys(p["where"]))] + ([models_txt(p["models"])] if models else [])
                   for p in parts.values()]
            unit = "part numbers"
        else:
            headers = (["part number", "description", "suppl.", "qty", "diagram #", "diagram title", "from", "up to"]
                       + (["models"] if models else []))
            # rows that differ only in conditions look identical here; get_diagram shows the difference
            out = list(dict.fromkeys(
                (fmt_pn(e["hg"], e["ug"], e["s"]), names.get(e["tc"], ""), e["zus"] or "", qty_txt(e["qtys"]),
                 f"{e['btnr']} #{e['no']}", names.get(e["btc"], ""), fmt_date(e["eins"]), fmt_date(e["auslf"]))
                + ((models_txt(e["models"]),) if models else ())
                for e in ordered))
            unit = "rows"
        total = len(out)
        note = ""
        if total > limit:
            note = (f"\n(showing {limit} of {total} {unit}; narrow with hg=..., diagram=..., exclude_accessories=true"
                    + ("" if group_by_part else " or group_by_part=true") + ")")
        elif total:
            note = f"\n({total} {unit})"
        what = " ".join(x for x in (repr(text) if text else "", f"in diagrams titled {diagram!r}" if diagram else "") if x)
        return f"{header}\n" + table(headers, out[:limit], empty=f"No parts matching {what}.") + note

    def _search_parts_catalog(self, text: str, codes: list[int], hgs: list[str], exclude_accessories: bool,
                              lang: str | None, limit: int) -> str:
        where, params = ["t.teil_textcode IN (SELECT value FROM json_each(?))"], [json.dumps(codes)]
        if hgs:
            where.append(f"t.teil_hauptgr IN ({_qm(hgs)})")
            params += hgs
        if exclude_accessories:
            where.append(f"t.teil_hauptgr NOT IN ({_qm(ACCESSORY_HGS)})")
            params += ACCESSORY_HGS
        cond = " AND ".join(where)
        total = self.con.execute(f"SELECT COUNT(*) FROM w_teil t WHERE {cond}", params).fetchone()[0]
        rows = self.q(f"""SELECT t.teil_sachnr AS s, t.teil_hauptgr AS hg, t.teil_untergrup AS ug, t.teil_textcode AS tc,
                                 t.teil_benennzus AS zus, t.teil_bestellbar AS orderable, t.teil_entfall_kez AS entfall
                          FROM w_teil t WHERE {cond}
                          ORDER BY t.teil_hauptgr, t.teil_untergrup, t.teil_sachnr LIMIT ?""", (*params, limit))
        names = self.texts([r["tc"] for r in rows], lang)
        out = [(fmt_pn(r["hg"], r["ug"], r["s"]), names.get(r["tc"], ""), r["zus"] or "",
                "; ".join(x for x in ("not orderable" if r["orderable"] != "J" else "",
                                      "discontinued" if r["entfall"] else "") if x)) for r in rows]
        note = f"\n(showing {len(out)} of {total} parts)" if total > len(out) else f"\n({total} parts)"
        return (table(["part number", "description", "suppl.", "notes"], out, empty=f"No parts matching {text!r}.") + note
                + "\nAdd mospid=... or series=... to see diagrams, callout numbers and quantities.")

    def find_diagrams(self, text: str, mospid: int | None = None, series: str = "", hg: str = "",
                      lang: str | None = None, limit: int = 80, exact_series: bool = False) -> str:
        """Diagrams whose title, or whose subgroup's name, contains `text`."""
        text = (text or "").strip()
        if len(text) < 2:
            raise CatalogError("search text must have at least 2 characters")
        iso, _ = parse_lang(lang)
        codes = self._text_codes(text, lang)
        if not codes:
            return f"No {iso} texts contain {text!r}. Try another language or a shorter word."
        hgs = parse_hgs(hg)
        fg_keys = [f"{r['hg']}|{r['fg']}" for r in self.q(
            """SELECT DISTINCT hgfg_hg AS hg, hgfg_fg AS fg FROM w_hgfg
               WHERE hgfg_fg <> '00' AND hgfg_textcode IN (SELECT value FROM json_each(?))""", (json.dumps(codes),))]
        match = ("(b.bildtaf_textc IN (SELECT value FROM json_each(?)) "
                 "OR b.bildtaf_hg || '|' || b.bildtaf_fg IN (SELECT value FROM json_each(?)))")
        params: list = [json.dumps(codes), json.dumps(fg_keys)]
        hg_sql = f"AND b.bildtaf_hg IN ({_qm(hgs)})" if hgs else ""
        params_hg = list(hgs)
        if mospid or series:
            mosps, models, header = self._scope(mospid, series, exact_series, lang)
            rows = self.q(f"""SELECT b.bildtaf_btnr AS btnr, b.bildtaf_hg AS hg, b.bildtaf_fg AS fg, b.bildtaf_textc AS tc,
                                     b.bildtaf_produktart AS pa, b.bildtaf_pos AS pos, s.bildtafs_mospid AS mospid,
                                     s.bildtafs_lenkg AS lenkg, s.bildtafs_automatik AS auto,
                                     s.bildtafs_eins AS eins, s.bildtafs_auslf AS auslf
                              FROM w_bildtaf_suche s JOIN w_bildtaf b ON b.bildtaf_btnr = s.bildtafs_btnr
                              WHERE s.bildtafs_mospid IN (SELECT value FROM json_each(?)) AND {match} {hg_sql}""",
                          [json.dumps(mosps), *params, *params_hg])
        else:
            models, header = None, "All models"
            rows = self.q(f"""SELECT b.bildtaf_btnr AS btnr, b.bildtaf_hg AS hg, b.bildtaf_fg AS fg, b.bildtaf_textc AS tc,
                                     b.bildtaf_produktart AS pa, b.bildtaf_pos AS pos
                              FROM w_bildtaf b WHERE {match} {hg_sql}""", [*params, *params_hg])
        diagrams: dict[str, dict] = {}
        for r in rows:
            d = diagrams.setdefault(r["btnr"], {**r, "models": set()})
            if "mospid" in r:
                d["models"].add(r["mospid"])
        ordered = sorted(diagrams.values(), key=lambda d: (d["hg"] in ACCESSORY_HGS, d["hg"], d["fg"], d["pos"] or 0))
        titles = self.texts([d["tc"] for d in ordered], lang)
        gnames: dict[tuple[str, str], str] = {}
        for pa in {d["pa"] for d in ordered}:
            gnames.update(self.group_names(pa, lang))
        headers = ["btnr", "group", "title"]
        if mospid:
            headers.append("valid")
        elif models:
            headers.append("models")
        out = []
        for d in ordered[:limit]:
            row = [d["btnr"], f"{d['hg']} {d['fg']} {gnames.get((d['hg'], d['fg']), '')}", titles.get(d["tc"], "")]
            if mospid:
                row.append(_validity(d.get("lenkg"), d.get("auto"), d.get("eins"), d.get("auslf")))
            elif models:
                row.append("all" if len(d["models"]) == len(models) else f"{len(d['models'])}/{len(models)}")
            out.append(row)
        total = len(ordered)
        note = f"\n(showing {limit} of {total} diagrams; add mospid/series/hg to narrow)" if total > limit else f"\n({total} diagrams)"
        return (f"{header}\n" + table(headers, out, empty=f"No diagrams match {text!r}.") + note
                + "\nNext: get_diagram(btnr, mospid), or search_parts(text, mospid, diagram=btnr) to find a part in it.")

    def fluid_capacities(self, series: str, query: str = "", lang: str | None = None) -> str:
        iso, reg = parse_lang(lang)
        col = {"enUS": "enus"}.get(iso + reg, iso)
        if col not in ("de", "en", "fr", "nl", "it", "es", "sv", "ja", "enus"):
            col = "en"
        # stored as 'E83' or, for numbered series, with the class digit in front: '3E46'. LCI series ('E92N')
        # usually share the base series' rows.
        codes = self.series_codes(series)
        if codes and codes[0].endswith("N") and len(codes[0]) > 3:
            codes.append(codes[0][:-1])
        if not codes:
            raise CatalogError("give a series code, e.g. 'E46'")
        rows = self.q(f"""SELECT * FROM w_fuellmengen
                          WHERE fuellmengen_baureihe IN ({_qm(codes)})
                             OR (length(fuellmengen_baureihe) = 4 AND substr(fuellmengen_baureihe, 2) IN ({_qm(codes)}))
                          ORDER BY fuellmengen_modell, fuellmengen_typ, fuellmengen_ab""", [*codes, *codes])
        ql = query.lower().split()
        rows = [r for r in rows if all(any(q in str(r[c] or "").lower() for c in
                                           ("fuellmengen_modell", "fuellmengen_typ", "fuellmengen_motor", "fuellmengen_getriebeben"))
                                       for q in ql)]

        def cap(v) -> str:
            return "—" if not v else f"{v:g}"

        def note(r: dict) -> str:
            val, de, en = r[f"fuellmengen_hw_{col}"], r["fuellmengen_hw_de"], r["fuellmengen_hw_en"]
            if col == "de" or (val and val != de):
                return val or ""
            if col not in ("en", "enus") and en and en != de:
                return f"[en] {en}"
            return f"[German original, no translation] {de}" if de else ""

        out = [(r["fuellmengen_modell"], r["fuellmengen_typ"], r["fuellmengen_motor"], fmt_date(r["fuellmengen_ab"]),
                fmt_date(r["fuellmengen_bis"]), cap(r["fuellmengen_fm_motor"]), r["fuellmengen_getriebeben"],
                cap(r["fuellmengen_fm_getriebe"]), cap(r["fuellmengen_fm_ha"]), cap(r["fuellmengen_fm_km_ohneac"]),
                cap(r["fuellmengen_fm_km_mitac"]), cap(r["fuellmengen_fm_bremse"]), note(r)) for r in rows]
        return ("Capacities in litres; — = no value in the catalog.\n" + table(
            ["model", "type", "engine", "from", "up to", "engine oil", "gearbox", "gearbox oil", "rear axle",
             "coolant w/o AC", "coolant w/ AC", "brake fluid", "note"], out,
            empty=f"No fluid capacity data for {', '.join(codes)}."))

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
        except sqlite3.Error as e:  # incl. ProgrammingError for multiple statements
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


def _qm(values: Sequence) -> str:
    """'?,?,?' placeholders for an IN list."""
    return ",".join("?" * len(values))


BTNR_RE = re.compile(r"^\d{2}_[0-9A-Z]{4}$")


def parse_btnrs(text: str) -> list[str]:
    """'51_5848, 51_5847' -> ['51_5848', '51_5847']; [] unless every token is a diagram number."""
    tokens = [t.upper() for t in re.split(r"[\s,;/]+", (text or "").strip()) if t]
    return tokens if tokens and all(BTNR_RE.match(t) for t in tokens) else []


def parse_hgs(hg: str | None) -> list[str]:
    """'51, 41' -> ['51', '41']"""
    return [h.zfill(2) for h in re.split(r"[\s,;/]+", (hg or "").strip()) if h]


def _model_set(ms: frozenset | set, in_series: dict[int, dict], compact: bool) -> str:
    """Describe a set of models relative to all models of their series."""
    n, total = len(ms), len(in_series)

    def label(m: int) -> str:
        x = in_series[m]
        return f"{x['vbez']} {x['body']} {x['market']} [{m}]"

    if n >= total:
        return f"all {total} models"
    if compact:
        return f"{n} of {total} models"
    if n > total / 2:
        return f"{n} of {total} models — all except " + ", ".join(label(m) for m in in_series if m not in ms)
    return f"{n} of {total} models: " + ", ".join(label(m) for m in in_series if m in ms)
