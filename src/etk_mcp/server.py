"""MCP server: a local BMW ETK parts catalog (RealOEM-style lookups) over stdio."""

from __future__ import annotations

import functools
import os
from typing import Annotated, Callable

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from .catalog import Catalog, CatalogError

DEFAULT_LANG = os.environ.get("ETK_LANG", "en")

INSTRUCTIONS = """\
Local copy of BMW's ETK electronic parts catalog (BMW, MINI, Rolls-Royce, BMW Motorrad; data as of early 2020).
Use it instead of scraping RealOEM. Typical flow:
  decode_vin(VIN) or find_models("E46 330i touring")  -> mospid (model id)
  list_groups(mospid) -> main groups; list_groups(mospid, hg="11") -> diagrams (btnr like 11_2166)
  get_diagram(btnr, mospid) -> parts list with callout no., part numbers, qty, dates, conditions
  get_diagram_image(btnr) -> the exploded-view drawing
  find_diagrams("trunk", mospid=...) -> diagrams by title; then search_parts("clip", mospid, diagram="trunk")
  part_info(part_number), where_used(part_number[, series, compact]), search_parts("oil filter", mospid=...)
Series codes include the facelift: 'E92' also matches 'E92N' (LCI) unless exact_series=true.
Part numbers are 11 digits (11 12 7 501 234); 7-digit short numbers also work.
Texts exist in 19 languages: pass lang (ja, en, de, enUS, zh, zhTW, fr, ...).
Dates are production months (YYYY-MM). Quantity 'X' means "as required".
For anything the tools don't cover, sql_query runs read-only SQL; describe_schema lists tables."""

mcp = MCPServer(name="etk", instructions=INSTRUCTIONS)
catalog = Catalog()
RO = ToolAnnotations(readOnlyHint=True, openWorldHint=False)

Lang = Annotated[str, Field(description="Text language: ja, en, de, enUS, fr, it, es, nl, sv, zh, zhTW, ko, ru, ... "
                                         f"(default {DEFAULT_LANG})")]
Series = Annotated[str, Field(description="Series code, e.g. 'E92'. Includes the facelift 'E92N' (LCI) unless exact_series")]
ExactSeries = Annotated[bool, Field(description="Match the series code exactly: 'E92' without its facelift 'E92N'")]
Hg = Annotated[str, Field(description="Main group(s) of the diagram, e.g. '51' or '41,51' (11 engine, 34 brakes, "
                                      "41 body, 51 trim, 61 electrics, ...)")]


def tool(fn: Callable) -> Callable:
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except CatalogError as e:
            raise ToolError(str(e)) from e
    return mcp.tool(annotations=RO, structured_output=False)(wrapper)


@tool
def list_series(query: Annotated[str, Field(description="Filter by code/name/brand, e.g. 'E46', '3 Series', 'MINI'")] = "",
                product: Annotated[str, Field(description="'P' cars, 'M' motorcycles, empty for both")] = "",
                lang: Lang = DEFAULT_LANG) -> str:
    """List vehicle series (Baureihen) in the catalog with their names and number of models."""
    return catalog.list_series(query, product, lang)


@tool
def find_models(query: Annotated[str, Field(description="Words that must all match: series, model name, type code, engine, "
                                                         "body (Lim/Tou/Cou/Cab/Com...), market (ECE/USA/...). "
                                                         "e.g. 'E46 330i Tou', 'AV51', 'F30 M3', 'N54'")] = "",
                series: Series = "",
                limit: int = 60,
                exact_series: ExactSeries = False,
                lang: Lang = DEFAULT_LANG) -> str:
    """Find models and their mospid (model id used by the other tools). A series code in the query or in
    `series` also matches its facelift (E92 -> E92 + E92N)."""
    return catalog.find_models(query, series, limit, lang, exact_series)


@tool
def decode_vin(vin: Annotated[str, Field(description="Full 17-character VIN or its last 7 characters")],
               lang: Lang = DEFAULT_LANG) -> str:
    """Identify a vehicle from its VIN: model, mospid, type code, production month and plant."""
    return catalog.decode_vin(vin, lang)


@tool
def list_groups(mospid: Annotated[int, Field(description="Model id from find_models / decode_vin")],
                hg: Annotated[str, Field(description="Main group (2 digits, e.g. '11' engine, '34' brakes). "
                                                     "Empty = list main groups")] = "",
                lang: Lang = DEFAULT_LANG) -> str:
    """Browse a model's catalog: main groups, or the subgroups and diagrams of one main group."""
    return catalog.list_groups(mospid, hg or None, lang)


@tool
def get_diagram(btnr: Annotated[str, Field(description="Diagram number, e.g. '11_2166'")],
                mospid: Annotated[int | None, Field(description="Model id: show only rows fitted to that model, "
                                                                "with quantities. Omit for all rows.")] = None,
                lang: Lang = DEFAULT_LANG) -> str:
    """Parts list of one diagram: callout no., part number, description, quantity, production dates, conditions, notes."""
    return catalog.get_diagram(btnr, mospid, lang)


@tool
def get_diagram_image(btnr: Annotated[str, Field(description="Diagram number, e.g. '11_2166'")]) -> list:
    """The exploded-view drawing of a diagram; callout numbers on it match the 'no' column of get_diagram."""
    path, fmt = catalog.diagram_image_path(btnr)
    return [f"Diagram {btnr.strip().upper()} ({path})", Image(path=path, format=fmt)]


@tool
def part_info(part_number: Annotated[str, Field(description="11-digit (11127501234 or '11 12 7 501 234') or 7-digit number")],
              lang: Lang = DEFAULT_LANG) -> str:
    """Details of one part: name, weight, orderable/discontinued, supersessions, kit contents, other numbers, usage summary."""
    return catalog.part_info(part_number, lang)


@tool
def where_used(part_number: Annotated[str, Field(description="11- or 7-digit part number")],
               series: Series = "",
               compact: Annotated[bool, Field(description="Only model counts per usage, no model lists")] = False,
               limit: Annotated[int, Field(description="Max usage groups to list")] = 40,
               exact_series: ExactSeries = False,
               lang: Lang = DEFAULT_LANG) -> str:
    """Which models use a part: per series, each diagram/callout/qty with the models it fits. Usages that fit
    the same models are merged; 'all N models' or 'all except ...' when that is shorter."""
    return catalog.where_used(part_number, series, lang, limit, compact, exact_series)


@tool
def search_parts(text: Annotated[str, Field(description="Substring of the part name in `lang`, e.g. 'oil filter', "
                                                        "'Ölfilter', 'クリップ'. May be empty when `diagram` is given")] = "",
                 mospid: Annotated[int | None, Field(description="Search this model's diagrams (recommended)")] = None,
                 series: Series = "",
                 hg: Hg = "",
                 diagram: Annotated[str, Field(description="Only these diagrams: diagram number(s) like '51_5848' "
                                                           "(comma-separated for several) or a title substring like "
                                                           "'トランク' / 'door trim'; needs mospid or series")] = "",
                 exclude_accessories: Annotated[bool, Field(description="Leave out main groups 01 literature, 02 service "
                                                                        "kits, 03 retrofit/accessories, 80-82 accessories, "
                                                                        "88 inspection kits (they are listed last anyway)")] = False,
                 group_by_part: Annotated[bool, Field(description="One row per part number with all its diagrams")] = False,
                 limit: int = 60,
                 exact_series: ExactSeries = False,
                 lang: Lang = DEFAULT_LANG) -> str:
    """Find parts by name. With mospid or series: diagram, callout no., quantity (and, for a series, how many of
    its models have the row). Without either: plain part list."""
    return catalog.search_parts(text, mospid, series, hg, diagram, exclude_accessories, group_by_part, lang, limit,
                                exact_series)


@tool
def find_diagrams(text: Annotated[str, Field(description="Substring of the diagram title or subgroup name, "
                                                         "e.g. 'trunk', 'トランク', 'door trim'")],
                  mospid: Annotated[int | None, Field(description="Only this model's diagrams (adds validity)")] = None,
                  series: Series = "",
                  hg: Hg = "",
                  limit: int = 80,
                  exact_series: ExactSeries = False,
                  lang: Lang = DEFAULT_LANG) -> str:
    """Find diagrams (btnr) by title. Follow with get_diagram(btnr, mospid) or
    search_parts(text, mospid, diagram=...) to find a part inside them."""
    return catalog.find_diagrams(text, mospid, series, hg, lang, limit, exact_series)


@tool
def fluid_capacities(series: Annotated[str, Field(description="Series code, e.g. 'E46'")],
                     query: Annotated[str, Field(description="Optional filter words: model, type code, engine")] = "",
                     lang: Lang = DEFAULT_LANG) -> str:
    """Fluid capacities (engine oil, gearbox, rear axle, coolant, brake fluid) by model."""
    return catalog.fluid_capacities(series, query, lang)


@tool
def sql_query(query: Annotated[str, Field(description="Read-only SQLite SELECT/WITH query on the ETK tables")],
              max_rows: int = 200) -> str:
    """Run read-only SQL against the catalog for anything the other tools don't cover. The database is opened
    read-only (SQLite URI mode=ro plus PRAGMA query_only); the statement-type check only gives a clearer error.
    Texts: JOIN w_ben_gk ON ben_textcode = <x>_textcode AND ben_iso = 'en' AND ben_regiso = ''.
    Use describe_schema first; big tables: w_btzeilen_verbauung (59M rows, key mospid, btnr, pos),
    w_ben_gk (2.8M), w_komm (3.3M), w_btzeilen (3M), w_bildtaf_suche (2.4M)."""
    return catalog.sql(query, max_rows)


@tool
def describe_schema(table: Annotated[str, Field(description="Table name for its columns and indexes; empty lists all tables")] = "") -> str:
    """Catalog data version, table list, or one table's columns/primary key/indexes."""
    return catalog.describe(table)


def main() -> None:
    mcp.run("stdio")


if __name__ == "__main__":
    main()
