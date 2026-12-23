"""
Road centerlines into one table, road_seg, from two kinds of source (roads.py decides which Package gets which):

    government  a Source agency's own centerlines, read from its endpoint through the OpenAddresses source
                registry (`centerlines` layers, CC0 catalogue) or a registry `oa_entry` written in the same
                schema where OpenAddresses doesn't list the endpoint yet
    tiger       Census TIGER/Line address-range features (ADDRFEAT, public domain), one county at a time, for
                Packages no government source covers

No Overture or OpenStreetMap geometry or names come in here: Overture's transportation theme is ODbL, and roads.py
reads it only to attach GERS IDs.

Table road_seg(source_key, road_source, source_id, uid, street, from_l, to_l, from_r, to_r, zip_l, zip_r,
road_class, oneway, speed_mph, geom, geoid, n_<field> ...). road_class and oneway are NENA values (RoadClass, OneWay);
street is the full name as published, parsed later by street.py the same way as the addresses. The n_ columns are a
government Source's own fields mapped straight to NENA RoadCenterline fields by its registry `nena` table
(fieldmap.py); TIGER rows leave them empty.

road_source_meta(source_key, road_source, agency, license_status, license_url, attribution, source_date, fetched,
data_url): one row per source read, for the manifests.
"""
import datetime
import os
import time
import zipfile

from .. import db, fieldmap, ids, registry
from . import arcgis, openaddresses

ROAD_SEG_COLUMNS = ("source_key VARCHAR, road_source VARCHAR, source_id VARCHAR, uid VARCHAR, street VARCHAR, "
                    "from_l INTEGER, to_l INTEGER, from_r INTEGER, to_r INTEGER, zip_l VARCHAR, zip_r VARCHAR, "
                    "road_class VARCHAR, oneway VARCHAR, speed_mph INTEGER, geom GEOMETRY, geoid VARCHAR")
INSERT = ("INSERT INTO road_seg (source_key, road_source, source_id, uid, street, from_l, to_l, from_r, to_r, zip_l, "
          "zip_r, road_class, oneway, speed_mph, geom)")
META_COLUMNS = ("source_key VARCHAR, road_source VARCHAR, agency VARCHAR, license_status VARCHAR, "
                "license_url VARCHAR, attribution VARCHAR, source_date VARCHAR, fetched VARCHAR, data_url VARCHAR")

# OpenAddresses centerline `classification` (OSM-style words) -> NENA RoadClass. NENA's Primary is limited-access
# only, so OpenAddresses' trunk (a major road that isn't a motorway, a US highway) is Secondary.
OA_CLASS = {"motorway": "Primary", "trunk": "Secondary", "primary": "Secondary", "secondary": "Secondary",
            "tertiary": "Local", "residential": "Local", "unclassified": "Local", "service": "Local",
            "living_street": "Local", "track": "Vehicular Trail", "path": "Walkway/Pedestrian Trail",
            "footway": "Walkway/Pedestrian Trail", "pedestrian": "Walkway/Pedestrian Trail", "steps": "Stairway"}
# TIGER MAF/TIGER Feature Class Codes -> NENA RoadClass (NENA's domain follows MTFCC)
MTFCC_CLASS = {"S1100": "Primary", "S1200": "Secondary", "S1400": "Local", "S1500": "Vehicular Trail",
               "S1630": "Ramp", "S1640": "Service Drive", "S1710": "Walkway/Pedestrian Trail", "S1720": "Stairway",
               "S1730": "Local", "S1740": "Local", "S1750": "Local", "S1780": "Local",
               "S1820": "Walkway/Pedestrian Trail", "S1830": "Walkway/Pedestrian Trail"}

TIGER_ADDRFEAT = "https://www2.census.gov/geo/tiger/TIGER{year}/ADDRFEAT/tl_{year}_{county}_addrfeat.zip"


RCL = "RoadCenterLine"


def native_column_defs(c):
    country = fieldmap.country_of(c)
    return ", ".join(f"{fieldmap.PREFIX}{n} {fieldmap.SQL_TYPE.get(f['type'], 'VARCHAR')}"
                     for n, f in fieldmap.fields(RCL, country).items())


def create_tables(c):
    c.execute(f"CREATE OR REPLACE TABLE road_seg ({ROAD_SEG_COLUMNS}, {native_column_defs(c)})")
    c.execute(f"CREATE OR REPLACE TABLE road_source_meta ({META_COLUMNS})")


def add_meta(c, row):
    c.execute("INSERT INTO road_source_meta VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
              [row.get(k) for k in ("source_key", "road_source", "agency", "license_status", "license_url",
                                    "attribution", "source_date", "fetched", "data_url")])


def _int(expr):
    """An address range end: whole numbers only, 0 meaning 'no range' as most publishers use it."""
    return f"nullif(try_cast(regexp_extract({expr}, '^[0-9]+') AS INTEGER), 0)"


def insert_government(c, source, path, conform, has_id):
    """road_seg rows from an NDJSON of features (arcgis.fetch's format) and the layer's centerline conform."""
    ids.install(c)
    cls = openaddresses.conform_sql(conform.get("classification"))
    oneway = openaddresses.conform_sql(conform.get("oneway"))
    sid = openaddresses.conform_sql(conform.get("id")) if has_id else "NULL::VARCHAR"
    country = fieldmap.country_of(c)
    raw = "".join(f",\n                   {r}" for r in fieldmap.raw_columns(source, RCL, country))
    native = ", ".join(fieldmap.native_columns(source, RCL, country))
    ncols = fieldmap.column_names(RCL, country)
    c.execute(f"""CREATE OR REPLACE TEMP TABLE _gov AS
        WITH f AS (
            SELECT {sid} AS source_id,
                   {openaddresses.conform_sql(conform.get('name'))} AS street,
                   {_int(openaddresses.conform_sql(conform.get('addr_from_left')))} AS from_l,
                   {_int(openaddresses.conform_sql(conform.get('addr_to_left')))} AS to_l,
                   {_int(openaddresses.conform_sql(conform.get('addr_from_right')))} AS from_r,
                   {_int(openaddresses.conform_sql(conform.get('addr_to_right')))} AS to_r,
                   {openaddresses.conform_sql(conform.get('zip_left'))} AS zip_l,
                   {openaddresses.conform_sql(conform.get('zip_right'))} AS zip_r,
                   lower({cls}) AS cls, lower({oneway}) AS ow,
                   try_cast({openaddresses.conform_sql(conform.get('speed'))} AS DOUBLE) AS kph,
                   ST_Force2D(ST_GeomFromGeoJSON(g)) AS geom, {openaddresses.excluded_sql(source)} AS _excluded{raw}
            FROM read_json('{path}', columns = {{p: 'JSON', g: 'VARCHAR'}}))
        SELECT *, {native} FROM f""")
    # the registry's `exclude` (not roads a call can be routed along), then anything that isn't a line
    key = db.quote(source.key)
    db.drop(c, "_gov", "_excluded", RCL, "excluded_by_registry", key)
    db.drop(c, "_gov", "geom IS NULL OR ST_GeometryType(geom) NOT IN ('LINESTRING', 'MULTILINESTRING') "
                       "OR ST_IsEmpty(geom)", RCL, "not_a_line", key)
    # What makes the UID: the agency's own segment ID, or without one the segment's geometry (stable only while the
    # segment is unedited). One ID or one line can carry two segments (Kings County draws a road once per name), and
    # then the rest of the segment is added; the same segment published twice is counted once.
    attrs = ", ".join(f"coalesce({x}::VARCHAR, '')" for x in
                      ("street", "from_l", "to_l", "from_r", "to_r", "zip_l", "zip_r", "cls"))
    c.execute(f"""CREATE OR REPLACE TEMP TABLE _gov AS
        WITH k AS (SELECT *, md5(ST_AsWKB(geom)::VARCHAR) AS shape FROM _gov),
        f AS (SELECT *, coalesce(source_id, shape) AS id, concat_ws('|', shape, {attrs}) AS whole FROM k)
        SELECT * EXCLUDE (id, whole, shape),
               CASE WHEN count(DISTINCT whole) OVER (PARTITION BY id) = 1 THEN id ELSE id || '|' || whole END AS uid_id,
               row_number() OVER (PARTITION BY id, whole ORDER BY {", ".join(ncols)}) > 1 AS _copy
        FROM f""")
    db.drop(c, "_gov", "_copy", RCL, "duplicate", key)
    fieldmap.record(c, "_gov", source, RCL, country)
    insert = INSERT[:-1] + ", " + ", ".join(ncols) + ")"
    c.execute(f"""{insert}
        SELECT '{source.key}', 'government', source_id, agency_uid('{source.key}', uid_id),
               street, from_l, to_l, from_r, to_r, zip_l, zip_r,
               {db.case('cls', OA_CLASS, "CASE WHEN cls LIKE '%\\_link' ESCAPE '\\' THEN 'Ramp' ELSE 'Local' END")},
               CASE ow WHEN 'yes' THEN 'FT' WHEN 'reverse' THEN 'TF' WHEN 'no' THEN 'B' END,
               nullif(round(kph / 1.609344), 0)::INTEGER,
               geom, {", ".join(ncols)}
        FROM _gov""")
    c.execute("DROP TABLE _gov")


def load_government(c, job, jurisdiction, work_dir):
    """Every `centerlines` Source in the job's registry, from its endpoint."""
    for s in jurisdiction.sources_for("centerlines"):
        entry = openaddresses.entry_for(s)
        if entry.get("protocol") != "ESRI":
            raise SystemExit(f"{s.key}: protocol {entry.get('protocol')!r} isn't supported yet (ESRI only)")
        conform = entry.get("conform", {})
        if not conform.get("id") and s.id_field:  # the registry names the ID where the OpenAddresses entry doesn't
            conform = {**conform, "id": s.id_field}
        info = arcgis.layer_info(entry["data"])
        fields = {f["name"] for f in info.get("fields", [])}
        id_field = conform.get("id") if isinstance(conform.get("id"), str) else None
        has_id = bool(id_field) and id_field in fields
        if id_field and not has_id:
            print(f"  [WARNING] {s.key}: id field {id_field!r} isn't in the layer; UIDs from geometry instead")
        path = os.path.join(work_dir, f"{s.key}.ndjson")
        fetched = db.now()
        arcgis.fetch(entry["data"], path)
        insert_government(c, s, path, conform, has_id)
        edit = (info.get("editingInfo") or {}).get("lastEditDate") or (info.get("editingInfo") or {}).get("dataLastEditDate")
        add_meta(c, {"source_key": s.key, "road_source": "government", "agency": s.agency,
                     "license_status": s.license_status, "license_url": s.license_url, "attribution": s.attribution,
                     "source_date": (datetime.datetime.fromtimestamp(edit / 1000, datetime.UTC).strftime("%Y-%m-%d")
                                     if edit else None),
                     "fetched": fetched, "data_url": entry["data"]})
        n = c.execute(f"SELECT count(*) FROM road_seg WHERE source_key = '{s.key}'").fetchall()[0][0]
        print(f"  [centerlines] {s.key}: {n:,} segments")


def insert_tiger(c, shp, vintage, into="road_seg"):
    """road_seg rows (or rows of another table with road_seg's columns) from one county's ADDRFEAT shapefile (a path
    GDAL reads: a .shp or /vsizip/...)."""
    ids.install(c)
    key = f"tiger-addrfeat-{vintage}"
    mtfcc = "coalesce(nullif(ROAD_MTFCC, ''), EDGE_MTFCC)"
    c.execute(f"""{INSERT.replace('INTO road_seg', f'INTO {into}')}
        SELECT '{key}', 'tiger', concat_ws(':', TLID, ARIDL, ARIDR),
               -- TLID (the edge) plus the address-range IDs on each side: one ADDRFEAT row each
               agency_uid('tiger-addrfeat', concat_ws(':', TLID, ARIDL, ARIDR)),
               nullif(trim(FULLNAME), ''),
               {_int('LFROMHN')}, {_int('LTOHN')}, {_int('RFROMHN')}, {_int('RTOHN')},
               nullif(ZIPL, ''), nullif(ZIPR, ''),
               {db.case(mtfcc, MTFCC_CLASS, "'Local'")}, NULL, NULL,
               ST_Force2D(geom)
        FROM ST_Read('{shp}')
        WHERE {mtfcc} LIKE 'S%'""")


class Rejected(OSError):
    """census.gov answered with its firewall's "Request Rejected" page, not the file."""


def _download(url, path, tries=3):
    """True once saved, False when the file doesn't exist (404). census.gov's firewall answers some zips with an HTML
    "Request Rejected" page and HTTP 200: now and then under load, and for some files every time (2026 ADDRFEAT for
    Washington County, Idaho, 16053, on 2026-12-18). That is retried, then raises Rejected, rather than being saved
    as the zip or taken for a missing year."""
    for i in range(tries):
        data = arcgis.get(url, tries=tries, missing_ok=True)
        if data is None:
            return False
        if not path.endswith(".zip") or data[:2] == b"PK":
            with open(path, "wb") as f:
                f.write(data)
            return True
        if i < tries - 1:
            print(f"  [tiger] {url} answered with a page, not a zip ({data[:60]!r}); retrying in {10 * 2 ** i}s")
            time.sleep(10 * 2 ** i)
    raise Rejected(f"census.gov rejected {url} {tries} times (HTML instead of the zip)")


def tiger_vintages(today=None):
    """TIGER/Line years to try, newest first: this year's appears in the autumn."""
    y = (today or datetime.datetime.now(datetime.UTC).date()).year
    return [y, y - 1, y - 2]


def _tiger_vintage(counties, work_dir):
    for vintage in tiger_vintages():
        z = os.path.join(work_dir, f"tl_{vintage}_{counties[0]}_addrfeat.zip")
        try:
            if os.path.exists(z) or _download(TIGER_ADDRFEAT.format(year=vintage, county=counties[0]), z):
                return vintage
        except Rejected:
            return vintage  # the file is there, census.gov just won't hand it over: _insert_counties falls back
    raise SystemExit(f"No TIGER ADDRFEAT found for {counties[0]} in {tiger_vintages()}")


def _insert_counties(c, counties, vintage, work_dir, into):
    for county in counties:
        z = _county_zip(county, vintage, work_dir)
        if z is None:
            print(f"  [WARNING] no TIGER {vintage} ADDRFEAT for {county}")
            continue
        year = int(os.path.basename(z).split("_")[1])
        with zipfile.ZipFile(z) as zf:
            shp = next(n for n in zf.namelist() if n.endswith(".shp"))
        insert_tiger(c, f"/vsizip/{z}/{shp}", year, into)


def _county_zip(county, vintage, work_dir):
    """The county's ADDRFEAT zip for the vintage, else an earlier one where census.gov rejects that file; None when
    the vintage has no file for the county."""
    for year in [v for v in tiger_vintages() if v <= vintage]:
        z = os.path.join(work_dir, f"tl_{year}_{county}_addrfeat.zip")
        try:
            if os.path.exists(z) or _download(TIGER_ADDRFEAT.format(year=year, county=county), z):
                if year != vintage:
                    print(f"  [WARNING] TIGER {vintage} ADDRFEAT for {county} is rejected by census.gov; using {year}")
                return z
            return None  # no such file for the vintage (or the earlier year tried)
        except Rejected:
            continue
    raise SystemExit(f"census.gov rejects every recent TIGER ADDRFEAT for {county} ({tiger_vintages()}); re-run the job")


def load_tiger(c, job, jurisdiction, work_dir):
    """ADDRFEAT for every Package roads.py marked as needing the fallback (table road_fallback)."""
    counties = [g for g, in c.execute("SELECT geoid FROM road_fallback ORDER BY 1").fetchall()]
    if not counties:
        return
    if not registry.country(job).tiger_roads:  # a Canadian fallback (NRN / Road Network File) isn't wired yet
        print(f"  [tiger] no road fallback for {job.country}: {len(counties)} Package(s) without government roads")
        return
    vintage = _tiger_vintage(counties, work_dir)
    fetched = db.now()
    _insert_counties(c, counties, vintage, work_dir, "road_seg")
    add_meta(c, {"source_key": f"tiger-addrfeat-{vintage}", "road_source": "tiger",
                 "agency": "U.S. Census Bureau (TIGER/Line address range features)", "license_status": "open",
                 "license_url": "https://www.census.gov/data/developers/about/terms-of-service.html",
                 "attribution": "U.S. Census Bureau, TIGER/Line Shapefiles", "source_date": f"TIGER/Line {vintage}",
                 "fetched": fetched, "data_url": TIGER_ADDRFEAT.format(year=vintage, county="<county>")})
    n = c.execute(f"SELECT count(*) FROM road_seg WHERE source_key = 'tiger-addrfeat-{vintage}'").fetchall()[0][0]
    print(f"  [tiger] {n:,} ADDRFEAT segments for {len(counties)} Package(s) with no government centerlines")


def create_national_table(c):
    c.execute(f"CREATE OR REPLACE TABLE national_seg ({ROAD_SEG_COLUMNS})")


def load_national_reference(c, job, jurisdiction, work_dir):
    """national_seg: the national road layer for every Package that has government roads, to count where the
    agency's network and the national one differ (upstream.py). US: TIGER ADDRFEAT. Canada: none yet (the National
    Road Network loader is still to come). Returns the layer's name and date, or None when there isn't one."""
    create_national_table(c)
    if not registry.country(job).tiger_roads:
        return None
    counties = [g for g, in c.execute("SELECT DISTINCT geoid FROM road_seg WHERE road_source = 'government' "
                                      "ORDER BY 1").fetchall()]
    if not counties:
        return None
    vintage = _tiger_vintage(counties, work_dir)
    _insert_counties(c, counties, vintage, work_dir, "national_seg")
    n = c.execute("SELECT count(*) FROM national_seg").fetchall()[0][0]
    print(f"  [tiger] {n:,} ADDRFEAT segments read to compare with {len(counties)} Package(s) of government roads")
    return {"layer": "TIGER/Line ADDRFEAT", "date": f"TIGER/Line {vintage}"}
