"""
Package areas and municipalities for a Canadian job, from Statistics Canada's 2025 Census Subdivision Boundary
File (digital, Statistics Canada Open Licence), read from StatCan's own ArcGIS service (ADR 0006), as listed on
StatCan's Spatial Information Products page (https://www12.statcan.gc.ca/census-recensement/2021/geo/sip-pis/index-eng.cfm). The digital
file, not the cartographic one: it runs out into the water rather than stopping at the shoreline, so a civic
address on a wharf or a small island still falls inside its census division.

    package_area   one row per census division (CDUID, e.g. '1102' Queens): the Package, the union of its CSDs
    municipality   one row per census subdivision (CSDUID, e.g. '1102075' Charlottetown): the A3 unit

One layer gives both: every CSD carries its CDUID/CDNAME, and StatCan publishes no 2025 census division layer.
Until 2026-12 this read the 2021 Digital_boundary_files service (layers 4 and 9), whose queries hung to a 504 for
more than a day (CI runs 46584529535, 46816857015) while the 2025 service answered. 2025 vs 2021 for PEI: the
same 3 CDs; 96 CSDs instead of 98 (municipal changes since 2021).

The service stores Statistics Canada Lambert (EPSG:3347); arcgis.fetch asks for WGS84.

A vintage doesn't change once published, so it is read cache-first: with OPEN_NG911_CACHE set (CI restores it
with actions/cache), a copy from an earlier build is used without touching StatCan. A complete live read fills
the cache. Bump VINTAGE, the layer and the CI cache key together for a new file.
"""
import os
import shutil

from . import arcgis

VINTAGE = "2025"
# lcsd000a25s_e: CSDUID, CSDNAME, CSDTYPE, CDUID, CDNAME, CDTYPE, PRUID
CENSUS_SUBDIVISIONS = "https://geo.statcan.gc.ca/geo_wa/rest/services/2025/lcsd000a25s_e/MapServer/0"
CSD_FIELDS = "CSDUID,CSDNAME,CSDTYPE,CDUID,CDNAME,CDTYPE"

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


def _fetch(layer_url, name, fips, out_fields, work_dir):
    """The province's features of one boundary layer as NDJSON in work_dir: from OPEN_NG911_CACHE when an earlier
    build saved them, else from StatCan's service (and then saved there)."""
    path = os.path.join(work_dir, f"{name}_{fips}.ndjson")
    if os.path.isfile(path) and os.path.getsize(path) > 0:  # read earlier in this build
        return path
    cache_dir = os.environ.get("OPEN_NG911_CACHE")
    cached = os.path.join(cache_dir, "statcan", VINTAGE, f"{name}_{fips}.ndjson") if cache_dir else None
    if cached and os.path.isfile(cached) and os.path.getsize(cached) > 0:
        shutil.copyfile(cached, path)
        with open(path) as f:
            n = sum(1 for _ in f)
        print(f"  [statcan] {n:,} features from the {VINTAGE} cache ({cached}), not {layer_url}")
        return path
    n, total = arcgis.fetch(layer_url, path, where=f"PRUID='{fips}'", out_fields=out_fields,
                            extra={"maxAllowableOffset": "0.00001"})
    if cached and n and n == total:  # only a complete read is worth keeping
        os.makedirs(os.path.dirname(cached), exist_ok=True)
        shutil.copyfile(path, cached)
    return path


def load_package_area(c, job, work_dir):
    """package_area(geoid, name, geom): the province's census divisions, geoid = CDUID."""
    path = _fetch(CENSUS_SUBDIVISIONS, f"statcan_csd{VINTAGE}", job.fips, CSD_FIELDS, work_dir)
    create_package_area(c, path)


def create_package_area(c, path):
    """package_area(geoid, name, geom): the census divisions, each the union of its CSDs, from an NDJSON of CSD
    features (arcgis.fetch's format)."""
    c.execute(f"""CREATE OR REPLACE TABLE package_area AS
        SELECT p->>'CDUID' AS geoid, any_value(p->>'CDNAME') AS name,  -- 'Queens' (CTY), 'Ottawa' (CDR)
               ST_MakeValid(ST_Union_Agg(ST_MakeValid(ST_GeomFromGeoJSON(g)))) AS geom
        FROM read_json('{path}', columns = {{p: 'JSON', g: 'VARCHAR'}})
        GROUP BY 1""")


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
    path = _fetch(CENSUS_SUBDIVISIONS, f"statcan_csd{VINTAGE}", job.fips, CSD_FIELDS, work_dir)
    create_municipality(c, path)
