"""Exercise every catalog query once against data/etk.sqlite and print the results.

    uv run python tools/smoke_test.py
"""

import sys
import time

from etk_mcp.catalog import Catalog, CatalogError

c = Catalog()


def run(label, fn, *args, **kw):
    t0 = time.perf_counter()
    try:
        out = fn(*args, **kw)
    except CatalogError as e:
        out = f"CatalogError: {e}"
    dt = time.perf_counter() - t0
    text = str(out)
    lines = text.splitlines()
    print(f"\n===== {label}  ({dt * 1000:.0f} ms, {len(text)} chars)")
    print("\n".join(lines[:40]) + (f"\n... ({len(lines) - 40} more lines)" if len(lines) > 40 else ""))


sys.stdout.reconfigure(encoding="utf-8")
run("describe", c.describe)
run("list_series E46", c.list_series, "E46")
run("find_models E46 330i Lim", c.find_models, "E46 330i Lim")
run("decode_vin full", c.decode_vin, "WBAAV51060FZ00217")
run("decode_vin last7", c.decode_vin, "FZ00217")
run("list_groups", c.list_groups, 47644)
run("list_groups hg 11 ja", c.list_groups, 47644, "11", "ja")
run("get_diagram 11_2166 for model", c.get_diagram, "11_2166", 47644)
run("get_diagram 11_0000 all rows (conditions)", c.get_diagram, "11_0000")
run("image path", c.diagram_image_path, "11_2166")
run("part_info", c.part_info, "11 11 7 502 918")
run("part_info superseded", c.part_info, "07119905739")
run("where_used", c.where_used, "11117502918")
run("search_parts model", c.search_parts, "oil filter", 47644)
run("search_parts ja model", c.search_parts, "オイル", 47644, lang="ja")
run("search_parts series", c.search_parts, "water pump", series="E46")
run("search_parts hg + grouped", c.search_parts, "clip", 52121, hg="51", group_by_part=True)
run("find_models series incl. LCI", c.find_models, "E92 M3")
run("find_diagrams model", c.find_diagrams, "trunk", 52121)
run("search_parts in diagrams", c.search_parts, "clip", 52121, diagram="trunk")
run("where_used compact", c.where_used, "07119905739", series="E92", compact=True)
run("fluid_capacities", c.fluid_capacities, "E46", "330i")
run("sql", c.sql, "SELECT fztyp_baureihe, COUNT(*) n FROM w_fztyp GROUP BY 1 ORDER BY n DESC LIMIT 5")
run("bad part", c.part_info, "123")
