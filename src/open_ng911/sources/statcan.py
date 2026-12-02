"""
Package areas and municipalities for a Canadian job, from Statistics Canada's 2021 Census digital boundary files
(Statistics Canada Open Licence), read from StatCan's own ArcGIS service (ADR 0006). The digital files, not the
cartographic ones: they run out into the water rather than stopping at the shoreline, so a civic address on a
wharf or a small island still falls inside its census division.

    package_area   one row per census division (CDUID, e.g. '1102' Queens): the Package
    municipality   one row per census subdivision (CSDUID, e.g. '1102075' Charlottetown): the A3 unit

The service stores Statistics Canada Lambert (EPSG:3347); arcgis.fetch asks for WGS84.

The 2021 boundaries are frozen until StatCan publishes the 2026 ones, so they are read cache-first: with
OPEN_NG911_CACHE set (CI restores it with actions/cache), a copy from an earlier build is used without touching
StatCan, whose service can be down for hours: on 2026-12-01/02 its layer metadata answered but every query hung
until a 504 (CI runs 46584529535, 46806580760). Without a cached copy, a failed service read falls back to the
same layer's published shapefile (www12.statcan.gc.ca boundary files, the national file filtered to the
province). Either live read fills the cache. Bump VINTAGE (and the CI cache key) for a new census.
"""
import os
import shutil

from . import arcgis

VINTAGE = "2021"
SERVICE = "https://geo.statcan.gc.ca/geo_wa/rest/services/2021/Digital_boundary_files/MapServer"
CENSUS_DIVISIONS = f"{SERVICE}/4"     # lcd_000a21s_e: CDUID, CDNAME, CDTYPE, PRUID
CENSUS_SUBDIVISIONS = f"{SERVICE}/9"  # lcsd000a21s_e: CSDUID, CSDNAME, CSDTYPE, PRUID
# The same layers as published files (digital boundary, shapefile, EPSG:3347), when the service can't be read
FILES = "https://www12.statcan.gc.ca/census-recensement/2021/geo/sip-pis/boundary-limites/files-fichiers"
FILE_NAMES = {CENSUS_DIVISIONS: "lcd_000a21a_e", CENSUS_SUBDIVISIONS: "lcsd000a21a_e"}

# Census subdivision types (StatCan, Census of Population 2021, "CSD type"). False: not a local government,
# so its addresses get A3 = 'Unincorporated' (unorganized areas, reserves, settlements, PEI fire districts).
CSD_TYPES = {
    "C": ("City / Cité", True), "CC": ("Chartered community", True), "CG": ("Community government", True),
    "CN": ("Crown colony / Colonie de la couronne", False), "COM": ("Community", True), "CT": ("Canton", True),
    "CU": ("Cantons unis", True), "CV": ("City / Ville", True), "CY": ("City", True), "DM": ("District municipality", True),
    "FD": ("Fire district", False), "HAM": ("Hamlet", True), "ID": ("Improvement district", True),
    "IGD": ("Indian government district", True), "IM": ("Island municipality", True),
    "IRI": ("Indian reserve / Réserve indienne", False), "LGD": ("Local government district", True),
    "LOT": ("Township and royalty", False), "M": ("Municipality / Municipalité", True), "MD": ("Municipal district", True),
    "MÉ": ("Municipalité", True), "MU": ("Municipality", True), "NH": ("Northern hamlet", True),
    "NL": ("Nisga'a land", False), "NO": ("Unorganized / Non organisé", False), "NV": ("Northern village", True),
    "P": ("Parish / Paroisse (municipalité de)", True), "PE": ("Paroisse (municipalité de)", True),
    "RCR": ("Rural community / Communauté rurale", True), "RDA": ("Regional district electoral area", False),
    "RG": ("Region", True), "RGM": ("Regional municipality", True), "RM": ("Rural municipality", True),
    "RMU": ("Resort municipality", True), "RV": ("Resort village", True), "S-É": ("Indian settlement", False),
    "SA": ("Special area", False), "SC": ("Subdivision of county municipality", False),
    "SÉ": ("Settlement / Établissement", False), "SET": ("Settlement", False), "SG": ("Self-government", True),
    "SM": ("Specialized municipality", True), "SNO": ("Subdivision of unorganized", False),
    "SV": ("Summer village", True), "T": ("Town", True), "TC": ("Terres réservées aux Cris", False),
    "TI": ("Terre inuite", False), "TK": ("Terres réservées aux Naskapis", False), "TL": ("Teslin land", False),
    "TP": ("Township", True), "TV": ("Town / Ville", True), "V": ("Ville", True), "VC": ("Village cri", True),
    "VK": ("Village naskapi", True), "VL": ("Village", True), "VN": ("Village nordique", True),
}


def _from_file(c, layer_url, fips, out_fields, path, work_dir):
    """The province's features from the layer's published shapefile, in arcgis.fetch's NDJSON format, simplified
    as the service read is (maxAllowableOffset 0.00001). Returns the features written."""
    name = FILE_NAMES[layer_url]
    zip_path = os.path.join(work_dir, f"{name}.zip")
    if not os.path.isfile(zip_path):
        print(f"  [statcan] service unreadable; downloading {FILES}/{name}.zip")
        data = arcgis.get(f"{FILES}/{name}.zip", timeout=600)
        with open(zip_path, "wb") as f:
            f.write(data)
    fields = [f.strip() for f in out_fields.split(",")]
    props = ", ".join(f"'{f}': {f}" for f in fields)
    c.execute(f"""COPY (
        SELECT {{{props}}}::JSON AS p,
               ST_AsGeoJSON(ST_SimplifyPreserveTopology(
                   ST_Transform(geom, 'EPSG:3347', 'EPSG:4326', always_xy := true), 0.00001)) AS g
        FROM ST_Read('/vsizip/{zip_path}/{name}.shp') WHERE PRUID = '{fips}'
    ) TO '{path}' (FORMAT json)""")
    with open(path) as f:
        n = sum(1 for _ in f)
    print(f"  [statcan] {n:,} features from {name}.zip")
    return n


def _fetch(layer_url, name, fips, out_fields, work_dir, c=None):
    """The province's features of one boundary layer as NDJSON in work_dir: from OPEN_NG911_CACHE when an earlier
    build saved them, else from StatCan's service, else (given a DuckDB connection) from the layer's published
    shapefile. A complete live read is saved to the cache."""
    path = os.path.join(work_dir, f"{name}_{fips}.ndjson")
    cache_dir = os.environ.get("OPEN_NG911_CACHE")
    cached = os.path.join(cache_dir, "statcan", VINTAGE, f"{name}_{fips}.ndjson") if cache_dir else None
    if cached and os.path.isfile(cached) and os.path.getsize(cached) > 0:
        shutil.copyfile(cached, path)
        with open(path) as f:
            n = sum(1 for _ in f)
        print(f"  [statcan] {n:,} features from the {VINTAGE} cache ({cached}), not {layer_url}")
        return path
    try:
        n, total = arcgis.fetch(layer_url, path, where=f"PRUID='{fips}'", out_fields=out_fields,
                                extra={"maxAllowableOffset": "0.00001"})
    except Exception as e:
        if c is None:
            raise
        print(f"  [statcan] {layer_url} failed ({e}); reading the published file instead")
        n = total = _from_file(c, layer_url, fips, out_fields, path, work_dir)
    if cached and n and n == total:  # only a complete read is worth keeping
        os.makedirs(os.path.dirname(cached), exist_ok=True)
        shutil.copyfile(path, cached)
    return path


def load_package_area(c, job, work_dir):
    """package_area(geoid, name, geom): the province's census divisions, geoid = CDUID."""
    path = _fetch(CENSUS_DIVISIONS, "statcan_cd", job.fips, "CDUID,CDNAME,CDTYPE", work_dir, c)
    c.execute(f"""CREATE OR REPLACE TABLE package_area AS
        SELECT p->>'CDUID' AS geoid, p->>'CDNAME' AS name,  -- 'Queens' (CTY), 'Halifax' (CTY), 'Ottawa' (CDR)
               ST_MakeValid(ST_GeomFromGeoJSON(g)) AS geom
        FROM read_json('{path}', columns = {{p: 'JSON', g: 'VARCHAR'}})""")


def create_municipality(c, path):
    """municipality(geoid, name, kind, incorporated, geom) from an NDJSON of CSD features (arcgis.fetch's format)."""
    incorporated = ", ".join(f"'{k}'" for k, (_, inc) in CSD_TYPES.items() if inc)
    c.execute(f"""CREATE OR REPLACE TABLE municipality AS
        SELECT p->>'CSDUID' AS geoid, p->>'CSDNAME' AS name, p->>'CSDTYPE' AS kind,
               (p->>'CSDTYPE') IN ({incorporated}) AS incorporated,
               ST_MakeValid(ST_GeomFromGeoJSON(g)) AS geom
        FROM read_json('{path}', columns = {{p: 'JSON', g: 'VARCHAR'}})""")


def load_municipality(c, job, work_dir):
    """The province's census subdivisions (each CSD is a municipality in CLDXF-CA's A3)."""
    path = _fetch(CENSUS_SUBDIVISIONS, "statcan_csd", job.fips, "CSDUID,CSDNAME,CSDTYPE", work_dir, c)
    create_municipality(c, path)
