"""
Recipes: what a build job knows about a state or province, as one JSON file another program can run for one Package
(ADR 0012). The ArcGIS Pro add-in (COF-RyLopez/ArcGISPro-GeoParquet-Addin) runs them to build a county's NENA
geodatabase on the user's own machine, straight from the Source agencies' endpoints.

    python -m open_ng911.recipe --job us-vt --out data/recipes      # one job
    python -m open_ng911.recipe --out data/recipes                  # every enabled job,

A recipe holds no agency data: endpoints, SQL, and each Source's licence as the registry has it. It isn't a second
pipeline: compile() runs the build's own functions against a recorder that notes each read and each SQL statement
instead of running it, so a registry fix or a change to a build step is in the next recipe. tests/test_recipe.py and
CI's live check hold a recipe to the Package the build itself writes.

What a recipe leaves out is what the NENA geodatabase leaves out too (export.py): Overture, so no Gap-fill
candidates and no GERS IDs.

Steps, run in order on one DuckDB connection with the spatial extension (recipe_run.py is the reference runner):

    {"sql": "..."}
    {"fetch": {url, path, where, out_fields, query, page, clip, optional, source}}
        an ArcGIS layer to NDJSON in arcgis.fetch's format. clip: only features meeting the Package's extent.
        optional: a service layer; if its server is down write an empty file and say so.
        '{layer:<name>}' in the url is the id of the layer with that name in the service's own list.
    {"extent": "<sql>"}     xmin, ymin, xmax, ymax of the area to clip the fetches after it to
    {"when": "<sql>", "steps": [...]}    only if the query's one value is true
    {"each": "<sql>", "steps": [...]}    once per row, its one value as @@EACH@@
    {"download": {url, path, years, note}}     a zip, for the newest of the last `years` years that has it (sets @@YEAR@@);
                                         note: what to tell the user then. None: skip the rest of the group, say so

Tokens the runner replaces everywhere: @@WORK@@ (a folder, forward slashes), @@GEOID@@ (the Package), @@UPDATED@@ (now,
UTC), @@YEAR@@, @@EACH@@.
"""
import argparse
import contextlib
import io
import json
import os
import re
import sqlite3
import textwrap

from . import boundaries, build, export, fieldmap, ids, layers, nena, package, registry, roads, street
from .sources import arcgis, centerlines, openaddresses, statcan, tiger

RECIPE_VERSION = 1
WORK, GEOID, UPDATED, YEAR, EACH = "@@WORK@@", "@@GEOID@@", "@@UPDATED@@", "@@YEAR@@", "@@EACH@@"
# How far past the Package the Sources are read: build.prepare gives a point up to 0.01 degrees outside every Package to
# the nearest one, so the points around the edge have to be there to go to the right county
MARGIN = 0.012
# Two counties this close (degrees, about 10 m) share a line; TIGERweb's generalized edges may not quite meet
TOUCHING = 0.0001
# NENA layer -> the build's table
TABLES = {"SiteStructureAddressPoint": "ssap", "RoadCenterLine": "rcl", "A2Polygon": "a2_polygon", "A3Polygon": "a3_polygon",
          **{registry.NENA_LAYER[k]: t for k, t in layers.TABLE.items()}}


class _Rows(list):
    """A recorded query's answer: no rows to loop over, and 1 for a single value, so every `if n:` step is written
    (each is a no-op on data that doesn't need it)."""
    def __getitem__(self, i):
        return _One()


class _One:
    def __getitem__(self, i):
        return 1


class Recorder:
    """Stands in for the DuckDB connection and for arcgis: writes steps."""

    def __init__(self, country, id_fields, optional):
        self.steps, self.country, self.id_fields, self.optional = [], country, id_fields, optional
        self._answer = _Rows()

    # DuckDB
    def execute(self, sql, params=None):
        text = textwrap.dedent(sql).strip()
        if re.match(r"(SELECT|DESCRIBE|WITH)\b", text):
            self._answer = _Country(self.country) if "nena_country" in text else _Rows()
            return self
        if "native_fields" in text:  # the build's coverage report, counted in Python
            return self
        for p in params or []:
            text = text.replace("?", _literal(p), 1)
        # every loader installs its own macros again: once is enough
        if not (text.startswith("CREATE OR REPLACE MACRO") and {"sql": text} in self.steps):
            self.steps.append({"sql": text})
        return self

    def executemany(self, sql, rows):
        head, _ = sql.split("VALUES", 1)
        if rows and "native_fields" not in head:
            self.steps.append({"sql": f"{head}VALUES " + ", ".join(
                "(" + ", ".join(_literal(v) for v in r) + ")" for r in rows)})
        return self

    def fetchall(self):
        return self._answer

    # arcgis
    def layer_info(self, url):
        # every ID field is taken as there: where it isn't, p->>'ID' is NULL and the SQL falls back as the build does
        return {"fields": [{"name": n} for n in self.id_fields],
                "layers": [{"name": n, "id": f"{{layer:{n}}}"} for n in (tiger.COUSUB_LAYER, tiger.PLACE_LAYER)]}

    def fetch(self, url, path, where, out_fields, extra, page):
        source = os.path.basename(path).removesuffix(".ndjson")
        boundary = path.startswith((f"{WORK}/tiger_", f"{WORK}/statcan_"))
        step = {"fetch": {"url": url, "path": path, "where": where, "out_fields": out_fields, "query": extra or {},
                          "page": page, "clip": not boundary, "optional": source in self.optional, "source": source}}
        if step not in self.steps:
            self.steps.append(step)
        return 0, 0


class _Country(_Rows):
    def __init__(self, country):
        super().__init__([(country,)])

    def __getitem__(self, i):
        return list.__getitem__(self, i)


def _literal(v):
    if v is None:
        return "NULL"
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_literal(x) for x in v) + "]"
    if isinstance(v, bool | int | float):
        return str(v).lower()
    return "'" + str(v).replace("'", "''") + "'"


def _tiger_roads(c, job, jurisdiction, work_dir):
    """centerlines.load_tiger for the one Package, decided when the recipe runs. Its neighbours' files are read too: a
    county line edge can be in the other county's ADDRFEAT alone, and roads.py gives it to the county of its midpoint."""
    if not registry.country(job).tiger_roads:
        return
    outer, c.steps = c.steps, []
    zip_path = f"{work_dir}/tl_{YEAR}_{EACH}_addrfeat.zip"
    c.steps.append({"download": {"url": centerlines.TIGER_ADDRFEAT.format(year=YEAR, county=EACH), "path": zip_path,
                                 "years": len(centerlines.tiger_vintages()),
                                 "note": "No agency road centerlines cover this area, so its roads are the Census "
                                         "Bureau's TIGER address-range roads."}})
    centerlines.insert_tiger(c, f"/vsizip/{zip_path}/tl_{YEAR}_{EACH}_addrfeat.shp", YEAR)
    c.execute(f"DELETE FROM road_source_meta WHERE source_key = 'tiger-addrfeat-{YEAR}'")  # one row, not one a county
    centerlines.add_meta(c, {"source_key": f"tiger-addrfeat-{YEAR}", "road_source": "tiger", "license_status": "open",
                             "agency": "U.S. Census Bureau (TIGER/Line address range features)"})
    near = (f"SELECT b.geoid FROM package_area a JOIN package_area b ON ST_DWithin(a.geom, b.geom, {TOUCHING}) "
            f"WHERE a.geoid = '{GEOID}' AND b.geoid IN (SELECT geoid FROM road_fallback) ORDER BY b.geoid <> a.geoid, b.geoid")
    outer.append({"when": f"SELECT count(*) > 0 FROM road_fallback WHERE geoid = '{GEOID}'",
                  "steps": [{"each": near, "steps": c.steps}]})
    c.steps = outer


def _without_overture(c):
    """The Overture tables the build fills, empty: a recipe has the agencies' Records only."""
    c.execute("CREATE OR REPLACE TABLE overture_addr (gers_id VARCHAR, number VARCHAR, street VARCHAR, unit VARCHAR, "
              "postcode VARCHAR, postal_city VARCHAR, source_dataset VARCHAR, source_record_id VARCHAR, "
              "source_license VARCHAR, geom GEOMETRY, geoid VARCHAR)")
    c.execute("CREATE OR REPLACE TABLE address_match (address_uid VARCHAR, gers_id VARCHAR, distance_m DOUBLE, "
              "street_key_match BOOLEAN)")
    c.execute("CREATE OR REPLACE TABLE overture_uid (gers_id VARCHAR, address_uid VARCHAR, link_method VARCHAR)")
    c.execute("CREATE OR REPLACE TABLE road_gers (uid VARCHAR, gers_id VARCHAR, overlap_m DOUBLE, "
              "rcl_share DOUBLE, segment_share DOUBLE, is_primary BOOLEAN)")


def template_layer(layer):
    """(fields, DuckDB types, NOT NULL fields, geometry type) of a layer in NENA's GeoPackage template."""
    types = {"TEXT": "VARCHAR", "DATETIME": "TIMESTAMP", "INTEGER": "BIGINT", "MEDIUMINT": "BIGINT", "DOUBLE": "DOUBLE"}
    con = sqlite3.connect(export.TEMPLATE)
    column, geom, z = con.execute("SELECT column_name, geometry_type_name, z FROM gpkg_geometry_columns "
                                  "WHERE table_name = ?", (layer,)).fetchone()
    info = [r for r in con.execute(f"PRAGMA table_info({layer})").fetchall() if r[1] not in ("OBJECTID", column)]
    con.close()
    names = {"POINT": "Point", "MULTILINESTRING": "MultiLineString", "MULTIPOLYGON": "MultiPolygon"}
    return ([r[1] for r in info], [types[r[2].split("(")[0]] for r in info], [r[1] for r in info if r[3]],
            names[geom] + (" Z" if z else ""))


def output_layers(country):
    """What to write once the steps have run, per NENA layer: the query (NENA's field names, `geom`), the checks as
    export.py makes them (rows of field, problem, n), and the fields only the agency can fill."""
    out = []
    for layer in export.FILES:
        fields, types, must, geom = template_layer(layer)
        cols = export.columns(layer, country, {f["name"] for f in nena.layer_fields(layer, country)}, fields, types)
        src = f"(SELECT * FROM {TABLES[layer]} WHERE geoid = '{GEOID}')"
        owed = [f for f in export.AGENCY_FIELDS if f in fields]
        out.append({"layer": layer, "table": TABLES[layer], "geometry": geom,
                    "select": "SELECT " + ", ".join(f'{export.fitted(v, f)} AS "{tf}"' for tf, v, f in cols)
                              + f", {export.geometry_sql(geom)} AS geom FROM {src}",
                    "checks": export.problems_sql(export.problem_conditions(cols, set(must) - set(owed)), src),
                    "agency_fields": owed})
    return out


def _areas(job, jurisdiction):
    """Where a program lists the job's Packages for a person to pick from, without geometry."""
    if job.country == "CA":
        out = {"url": statcan.CENSUS_SUBDIVISIONS, "where": f"PRUID='{job.fips}'", "geoid": "CDUID", "name": "CDNAME"}
    else:
        out = {"url": tiger.TIGER_COUNTIES, "where": f"STATE='{job.fips}'", "geoid": "GEOID", "name": "NAME"}
    if jurisdiction.areas:
        out["where"] += f" AND {out['geoid']} IN ({', '.join(_literal(g) for g in jurisdiction.areas)})"
    return out


def compile(job_id, registry_dir=registry.REGISTRY_DIR):
    """The recipe of one job: build.run's steps up to the NENA layers, recorded."""
    job = registry.job(job_id, registry_dir)
    jur = registry.jurisdiction(job, registry_dir)
    if jur.discover:
        jur.sources += openaddresses.discover(job, jur)
    entries = {s.key: openaddresses.entry_for(s) if s.layer in registry.OA_LAYERS else s.endpoint for s in jur.sources}
    ids_named = {s.id_field for s in jur.sources} | {
        e["conform"]["id"] for e in entries.values() if isinstance(e.get("conform", {}).get("id"), str)}
    c = Recorder(job.country, sorted(ids_named - {""}), {s.key for s in jur.sources if s.layer in layers.TABLE})
    arcgis.RECORDER = c
    try:
        c.execute("SET geometry_always_xy = true")
        street.install(c)
        nena.install(c, job.country)
        fieldmap.install(c, job.country)
        ids.install(c)
        boundaries.install(c)
        build.db.create_dropped(c)
        boundaries.load_package_area(c, job, jur, WORK)
        c.steps.append({"extent": f"SELECT ST_XMin(geom) - {MARGIN}, ST_YMin(geom) - {MARGIN}, ST_XMax(geom) + {MARGIN}, "
                                  f"ST_YMax(geom) + {MARGIN} FROM package_area WHERE geoid = '{GEOID}'"})
        boundaries.load_municipality(c, job, jur, WORK)
        openaddresses.load_agency_addr(c, job, jur, WORK)
        _without_overture(c)
        build.prepare(c)
        package.create_domains(c, job, jur)
        build.assemble_ssap(c, job, jur, UPDATED)
        boundaries.assign_a3(c)
        boundaries.create_layers(c, job, UPDATED)
        # NENA fields the boundary tables don't have (AddCode in Canada): export.py leaves them empty when it finds them
        # missing, and a recipe can't look
        for layer in ("A2Polygon", "A3Polygon"):
            for f in nena.layer_fields(layer, job.country):
                c.execute(f"ALTER TABLE {TABLES[layer]} ADD COLUMN IF NOT EXISTS {f['name']} VARCHAR")
        roads.load(c, job, jur, WORK, {"gov_roads": centerlines.load_government, "tiger_roads": _tiger_roads})
        roads.assemble_rcl(c, job, UPDATED)
        layers.load_sources(c, job, jur, WORK)
        layers.build(c, job, jur, UPDATED)
    finally:
        arcgis.RECORDER = None
    # the time load_government read a layer: when the recipe runs, not when it was written
    steps = json.loads(re.sub(r"'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ'", f"'{UPDATED}'", json.dumps(c.steps)))
    return {
        "recipe_version": RECIPE_VERSION, "job": job.id, "name": job.name, "country": job.country,
        "package": registry.country(job).packages, "standard": "NENA-STA-006.3-2026",
        "openaddresses_commit": openaddresses.pin(registry_dir)["commit"],
        "areas": _areas(job, jur),
        "sources": [{"key": s.key, "agency": s.agency, "layer": registry.NENA_LAYER[s.layer], "covers": s.covers,
                     "license_status": s.license_status, "license_url": s.license_url, "attribution": s.attribution,
                     "url": entries[s.key]["data"]} for s in jur.sources],
        "steps": steps,
        # what was left out of the area read (the Package and MARGIN around it): layer, reason, n
        "dropped": "SELECT 'SiteStructureAddressPoint' AS layer, reason, sum(n)::BIGINT AS n FROM agency_dropped GROUP BY 2 "
                   "UNION ALL SELECT layer, reason, sum(n)::BIGINT FROM feature_dropped GROUP BY 1, 2",
        "layers": output_layers(job.country),
    }


def write(job_ids, out_dir):
    """<out_dir>/<job>.json for each job."""
    os.makedirs(out_dir, exist_ok=True)
    for job_id in job_ids:
        with contextlib.redirect_stdout(io.StringIO()):  # the build's progress lines count rows; there are none here
            r = compile(job_id)
        with open(os.path.join(out_dir, f"{job_id}.json"), "w", encoding="utf-8") as f:
            json.dump(r, f, indent=1, ensure_ascii=False)
            f.write("\n")
        print(f"[{job_id}] recipe: {len(r['steps'])} steps, {len(r['sources'])} sources")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--job", help="one job id; every enabled job without it")
    ap.add_argument("--out", default="data/recipes")
    a = ap.parse_args()
    write([a.job] if a.job else [j.id for j in registry.jobs() if j.enabled], a.out)


if __name__ == "__main__":
    main()
