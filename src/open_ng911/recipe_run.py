"""
Runs a recipe (recipe.py) for one Package: the reference for the ArcGIS Pro add-in's own runner, and what CI holds
against the Package the build wrote.

    python -m open_ng911.recipe_run data/recipes/us-vt.json --geoid 50001 --out data/recipe-run \\
        [--compare data/output/release=<r>/us-vt]      # without --geoid: the smallest Package there, or
                                                        # every one of a job of up to FEW

Writes <out>/<geoid>/<layer>.gpkg for each NENA layer with features and <out>/<geoid>/report.json, in the shape of export.py's report.
The tables are kept in a file under <out>, and DuckDB gets the memory the add-in gives it (MEMORY, THREADS): a county that
doesn't fit there fails here too.
It needs only DuckDB and the standard library, and runs on DuckDB 1.5 (the add-in's DuckDB.NET) as well as 2.0.
"""
import argparse
import json
import os
import re
import sys

from . import db, export
from .recipe import EACH, GEOID, RECIPE_VERSION, TABLES, UPDATED, WORK, YEAR
from .sources import arcgis, centerlines

# The add-in's default memory limit, and the threads its runner allows for it (each one needs its own share)
MEMORY, THREADS = "4GB", 4
# Live sources are edited between the build and the check: how far apart the two may be
TOLERANCE = 0.005
# A job with this many Packages or fewer is checked whole: its counties often come from different Sources
FEW = 5
# Coordinates are written to 7 decimals (1 cm), and the last one can round either way between two reads or DuckDB versions
SAME_PLACE = 0.0000015


def _layer_url(url):
    """A recipe's '<service>/{layer:<name>}' with the layer's id."""
    m = re.fullmatch(r"(.*)/\{layer:(.+)\}", url)
    if not m:
        return url
    layers = arcgis.layer_info(m[1])["layers"]
    return f"{m[1]}/{next(x['id'] for x in layers if x['name'] == m[2])}"


class Runner:
    def __init__(self, c, recipe, geoid, work_dir):
        if recipe["recipe_version"] != RECIPE_VERSION:
            raise SystemExit(f"recipe version {recipe['recipe_version']}: this runner reads {RECIPE_VERSION}")
        self.c, self.recipe, self.extent = c, recipe, None
        self.tokens = {WORK: os.path.abspath(work_dir).replace("\\", "/"), GEOID: geoid, UPDATED: db.now()}

    def text(self, s, sql=False):
        for token, value in self.tokens.items():
            s = s.replace(token, value.replace("'", "''") if sql else value)
        return s

    def steps(self, steps):
        for step in steps:
            if "sql" in step:
                try:
                    self.c.execute(self.text(step["sql"], sql=True))
                except Exception:
                    print(f"  failed on: {step['sql'][:400]}")
                    raise
            elif "fetch" in step:
                self.fetch(step["fetch"])
            elif "extent" in step:
                self.extent = self.c.execute(self.text(step["extent"], sql=True)).fetchall()[0]
            elif "when" in step:
                if self.c.execute(self.text(step["when"], sql=True)).fetchall()[0][0]:
                    self.steps(step["steps"])
            elif "each" in step:
                for value, in self.c.execute(self.text(step["each"], sql=True)).fetchall():
                    self.tokens[EACH] = value
                    self.steps(step["steps"])
            elif "download" in step:
                if not self.download(step["download"]):
                    return
            else:
                raise SystemExit(f"unknown recipe step {list(step)}")

    def fetch(self, f):
        path = self.text(f["path"])
        query = dict(f["query"])
        if f["clip"]:
            query.update(geometry=",".join(map(str, self.extent)), geometryType="esriGeometryEnvelope", inSR="4326",
                         spatialRel="esriSpatialRelIntersects")
        try:
            arcgis.fetch(_layer_url(f["url"]), path, where=f["where"], out_fields=f["out_fields"], extra=query, page=f["page"])
        except OSError as e:
            if not f["optional"]:
                raise
            print(f"  [WARNING] {f['source']} couldn't be read ({e}): its layer is left empty")
            open(path, "w").close()

    def download(self, d):
        for year in centerlines.tiger_vintages()[:d["years"]]:
            self.tokens[YEAR] = str(year)
            try:
                if centerlines._download(self.text(d["url"]), self.text(d["path"])):
                    print(f"  {d['note']}")
                    return True
            except centerlines.Rejected as e:
                print(f"  [WARNING] {e}")
        print(f"  [WARNING] no {d['url']} for the last {d['years']} years")
        return False


def run(recipe, geoid, work_dir, c=None):
    """Runs every step for one Package; its layers are then tables on the connection (recipe['layers'])."""
    os.makedirs(work_dir, exist_ok=True)
    c = c or db.connect(s3=False)
    path = os.path.join(work_dir, "recipe.duckdb")
    if os.path.exists(path):
        os.remove(path)
    c.execute(f"SET memory_limit = '{MEMORY}'")
    c.execute(f"SET threads = {THREADS}")
    c.execute(f"ATTACH {db.quote(path)} AS recipe_work (STORAGE_VERSION 'latest')")
    c.execute("USE recipe_work")
    r = Runner(c, recipe, geoid, work_dir)
    r.steps(recipe["steps"])
    return r


def write(r, out_dir):
    """<layer>.gpkg per layer with features, and the report."""
    report = {"job": r.recipe["job"], "packages": [r.tokens[GEOID]], "layers": {}, "agency_owed": {}, "problems": {}}
    for lyr in r.recipe["layers"]:
        name, select = lyr["layer"], r.text(lyr["select"], sql=True)
        n = r.c.execute(f"SELECT count(*) FROM ({select})").fetchall()[0][0]
        report["layers"][name] = n
        if not n:
            continue
        for field, problem, k in r.c.execute(r.text(lyr["checks"], sql=True)).fetchall():
            report["problems"].setdefault(name, {}).setdefault(field, {})[problem] = k
        if lyr["agency_fields"]:
            report["agency_owed"][name] = {f: n for f in lyr["agency_fields"]}
        path = os.path.join(out_dir, f"{name}.gpkg")
        if os.path.exists(path):
            os.remove(path)
        r.c.execute(f"COPY ({select}) TO {db.quote(path)} (FORMAT GDAL, DRIVER 'GPKG', LAYER_NAME {db.quote(name)}, "
                    f"GEOMETRY_TYPE '{lyr['geometry'].split()[0].upper()}', SRS 'EPSG:4326')")
    report["dropped"] = [list(x) for x in r.c.execute(r.recipe["dropped"]).fetchall()]
    with open(os.path.join(out_dir, "report.json"), "w") as f:
        json.dump(report, f, indent=2)
    return report


def to_check(job_dir, files):
    """The Packages under a job's output to hold a recipe to: all of FEW, else the one with the fewest addresses (by
    file size)."""
    paths = {g: os.path.join(job_dir, g, files["ssap"] + ".parquet") for g in os.listdir(job_dir)}
    sizes = sorted((os.path.getsize(p), g) for g, p in paths.items() if os.path.exists(p))
    return [g for _, g in (sizes if len(sizes) <= FEW else sizes[:1])]


def compare(r, package_dir, files):
    """{layer: (rows in the Package, rows from the recipe, rows found in only one)}: the agencies' Records, by every
    NENA field but the build time. files: {recipe table: Package file stem}."""
    out = {}
    for lyr in r.recipe["layers"]:
        table = lyr["table"]
        path = os.path.join(package_dir, files[table] + ".parquet")
        mine = f"SELECT * FROM {table} WHERE geoid = '{r.tokens[GEOID]}'"
        n = r.c.execute(f"SELECT count(*) FROM ({mine})").fetchall()[0][0]
        if not os.path.exists(path):
            out[lyr["layer"]] = (0, n, n)
            continue
        built = f"SELECT * FROM read_parquet({db.quote(path)})" + (" WHERE status = 'record'" if table == "ssap" else "")
        if table == "a3_polygon":
            # a sliver of the next county's city is in the Package only because a Gap-fill candidate falls in it, and a
            # recipe has none
            ssap = f"read_parquet({db.quote(os.path.join(package_dir, files['ssap'] + '.parquet'))})"
            built += (f" WHERE a3 IN (SELECT a3 FROM ({mine})) OR a3 IN (SELECT a3 FROM {ssap} WHERE status = 'record') "
                      f"OR a3 NOT IN (SELECT a3 FROM {ssap} WHERE a3 IS NOT NULL)")
        have = [{d[0]: d[1] for d in r.c.execute(f"DESCRIBE {q}").fetchall()} for q in (built, mine)]
        # not the build's own columns: Overture's IDs and match, and dates set when a layer is built
        skip = {"geom", "geoid", "dateupdate", "gers_id", "gers_rcl_share", "match_distance_m", "street_key_match", "longitude", "latitude"}
        cols = ", ".join(f"{x}::VARCHAR AS {x}" for x in have[0] if x in have[1] and x not in skip)
        a, b = f"SELECT {cols} FROM ({built})", f"SELECT {cols} FROM ({mine})"
        total = r.c.execute(f"SELECT count(*) FROM ({built})").fetchall()[0][0]
        only = [r.c.execute(f"SELECT count(*) FROM (({x}) EXCEPT ALL ({y}))").fetchall()[0][0] for x, y in ((a, b), (b, a))]
        moved = 0
        if "longitude" in have[1]:
            moved = r.c.execute(f"SELECT count(*) FROM ({built}) a JOIN ({mine}) b USING (uid) WHERE NOT coalesce("
                                f"abs(a.longitude - b.longitude) < {SAME_PLACE} AND abs(a.latitude - b.latitude) < {SAME_PLACE}, "
                                f"false)").fetchall()[0][0]
            if moved:
                print(f"  {lyr['layer']}: {moved:,} points in another place")
        out[lyr["layer"]] = (total, n, max(only) + moved)
        if only != [0, 0]:  # counts only: the logs are public, and a Source's licence may be unknown
            key = "uid" if "uid" in have[1] else "nguid"  # the boundary layers have no uid
            names = [x for x in have[0] if x in have[1] and x not in skip and x != key]
            differ = r.c.execute(f"SELECT {', '.join(f'count(*) FILTER (a.{x} IS DISTINCT FROM b.{x})' for x in names)}, "
                                 f"count(*) FILTER (b.{key} IS NULL), count(*) FILTER (a.{key} IS NULL) "
                                 f"FROM ({a}) a FULL JOIN ({b}) b USING ({key})").fetchall()[0]
            print(f"  {lyr['layer']}: only in the Package {differ[-2]:,}, only in the recipe {differ[-1]:,}; rows differing by "
                  f"field: { {x: k for x, k in zip(names, differ) if k > differ[-1] + differ[-2]} }")
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("recipe")
    ap.add_argument("--geoid")
    ap.add_argument("--out", default="data/recipe-run")
    ap.add_argument("--compare", help="a built job (release=<r>/<job>): fail if the recipe's rows are not the Package's")
    a = ap.parse_args()
    files = {t: export.FILES[layer] for layer, t in TABLES.items()}
    with open(a.recipe, encoding="utf-8") as f:
        recipe = json.load(f)
    if not (a.geoid or a.compare):
        ap.error("--geoid or --compare is needed")
    failed = {}
    for geoid in [a.geoid] if a.geoid else to_check(a.compare, files):
        out = os.path.join(a.out, geoid)
        r = run(recipe, geoid, out)
        report = write(r, out)
        print(f"[{recipe['job']} {geoid}] recipe on DuckDB {r.c.execute('SELECT version()').fetchall()[0][0]}: "
              + ", ".join(f"{k} {n:,}" for k, n in report["layers"].items() if n))
        if a.compare:
            r.c.execute("RESET memory_limit")  # the comparison is not part of the recipe
            res = compare(r, os.path.join(a.compare, geoid), files)
            print(f"[{recipe['job']} {geoid}] recipe against the Package (built, recipe, different): {res}")
            bad = {k: v for k, v in res.items() if v[2] > TOLERANCE * max(v[0], v[1])}
            if bad:
                failed[geoid] = bad
        r.c.close()
    if failed:
        sys.exit(f"the recipe doesn't give the Package's rows: {failed}")


if __name__ == "__main__":
    main()
