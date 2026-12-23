"""
A job's Packages as one NENA GeoPackage: every layer written into a copy of NENA's own v3.0 template
(nena/templates), so layer names, field names, types and length checks are NENA's.

    python -m open_ng911.export data/output/release=<r>/us-vt us-vt.gpkg

    1. The Packages' GeoParquet layers are read together. A service polygon or municipality the build clipped at a county
       seam (the same agency feature in two Packages) is merged back into one, with the largest piece's fields.
    2. Each NENA field is checked before anything is written: a value longer than the field, or outside its NENA
       domain, is listed in the report (<out>.report.json) with its count. A value too long for NENA's field is left
       empty (too_long_emptied), since the template's checks would reject it; the feature is still written, and
       nothing is cut or changed to fit.
    3. Agency_ID, ServiceURI and AVcard_URI are the agency's to provide (ADR 0004), and the template makes them NOT
       NULL. In the copy they may be empty; the report lists every layer owing them (decided 2026-11-26).
    4. Any other field NENA requires that a source left empty (an unnamed road's St_Name, a mile marker without its
       DM_Ind) is left empty the same way, never filled in, and counted as missing_required in the report. NOT NULL
       comes off only where a value is missing; every feature is written.

Only Records (the agencies' own points) go into SiteStructureAddressPoint; Gap-fill candidates stay in the GeoParquet
for review. The GeoParquet stays the full Package (uid, gers_id, derived ranges ...); this is NENA's fields alone.
"""
import argparse
import glob
import json
import os
import re
import shutil
import sqlite3

from . import db, nena

TEMPLATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "nena", "templates",
                        "NG911_GISDataModelTemplate_v3.0.gpkg")
# NENA layer -> the Package file it is in
FILES = {
    "SiteStructureAddressPoint": "site_structure_address_point", "RoadCenterLine": "road_centerline",
    "A2Polygon": "a2_polygon", "A3Polygon": "a3_polygon", "PsapPolygon": "psap_polygon",
    "PolicePolygon": "police_polygon", "FirePolygon": "fire_polygon", "EmsPolygon": "ems_polygon",
    "ProvisioningPolygon": "provisioning_polygon", "DistanceMarkerPoint": "distance_marker_point",
    "LocationMarkerPoint": "location_marker_point",
}
# What makes pieces of a polygon clipped at county seams one feature: the agency's feature for service layers, the
# municipality for A3 (A2 is the county itself)
SEAM_KEYS = {**{f"{n}Polygon": ("source", "source_id") for n in ("Psap", "Police", "Fire", "Ems", "Provisioning")},
             "A3Polygon": ("source_code",)}
AGENCY_FIELDS = {f: f for f in ("Agency_ID", "ServiceURI", "AVcard_URI")}


class ExportError(SystemExit):
    pass


def _relaxed(sql, f):
    """A table's DDL with field f allowed empty: its CHECK passes on NULL and NOT NULL comes off."""
    m = re.search(rf"\[{f}\] [^,]*? check\(", sql)
    if not m:
        return sql
    i, depth = m.end(), 1
    while depth:  # the CHECK's own closing paren (it can hold strftime(...) and the like)
        depth += {"(": 1, ")": -1}.get(sql[i], 0)
        i += 1
    if not sql[i:].startswith(" not null"):
        return sql
    body = sql[m.end():i - 1]
    return f"{sql[:m.end()]}[{f}] is null or ({body})){sql[i + len(' not null'):]}"


def relax(path, fields, tables=None):
    """Let fields be empty in the copy (every table, or only tables): the agency's own fields, and a NENA-required
    field a source left empty. Nothing is filled in; the report lists each."""
    con = sqlite3.connect(path)
    for (table,) in con.execute("SELECT table_name FROM gpkg_contents").fetchall():
        if tables is not None and table not in tables:
            continue
        sql = con.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone()[0]
        new = sql
        for f in fields:
            new = _relaxed(new, f)
        if new != sql:
            con.execute("PRAGMA writable_schema = ON")
            con.execute("UPDATE sqlite_master SET sql = ? WHERE type = 'table' AND name = ?", (new, table))
            con.execute("PRAGMA writable_schema = OFF")
    con.commit()
    assert con.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    con.close()


def required(path, table):
    """The template's NOT NULL fields of one table (OBJECTID aside)."""
    con = sqlite3.connect(path)
    sql = con.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone()[0]
    con.close()
    return [f for f in re.findall(r"\[(\w+)\] [^,]*?\) not null", sql) if f != "OBJECTID"]


def _sql_type(dtype):
    """The DuckDB type of a template field's dtype as pyogrio reports it."""
    d = str(dtype)
    return ("TIMESTAMP" if d.startswith("datetime") else "BIGINT" if d.startswith("int")
            else "DOUBLE" if d.startswith("float") else "VARCHAR")


def columns(layer, country, have, fields, types):
    """[(template field, SQL value, our schema's field)] for one layer: NENA's fields under NENA's names. have: the
    columns the source relation has; types: the DuckDB type of each template field."""
    by_name = {f["name"]: f for f in nena.layer_fields(layer, country)}
    cols = []
    for tf, typ in zip(fields, types):
        ours = next((n for n, f in by_name.items() if f["nena"].lower() == tf.lower()), None)
        if ours in have:
            f = by_name[ours]
            cols.append((tf, f"try_cast({ours} AS TIMESTAMP)" if f["type"] == "DATETIME" else ours, f))
        else:
            cols.append((tf, f"NULL::{typ}", by_name.get(ours)))
    return cols


def geometry_sql(geom_type):
    """SQL for the geometry in the template layer's type ('Point Z', 'MultiPolygon')."""
    g = "geom"
    if geom_type.startswith("Multi"):
        g = f"ST_Multi({g})"
    if geom_type.endswith(" Z"):
        g = f"ST_Force3DZ({g}, 0)"
    return g


def _select(c, layer, files, fields, country, dtypes):
    """The SQL for one layer across the Packages: NENA's fields under NENA's names, geometry as WKB in the
    template's type, a polygon split at a county seam merged into one."""
    have = {r[0] for r in c.execute(
        f"DESCRIBE SELECT * FROM read_parquet({files}, union_by_name = true)").fetchall()}
    cols = columns(layer, country, have, fields, [_sql_type(d) for d in dtypes])
    where = "WHERE status = 'record'" if layer == "SiteStructureAddressPoint" else ""
    src = f"(SELECT * FROM read_parquet({files}, union_by_name = true) {where})"
    key = SEAM_KEYS.get(layer) if layer.endswith("Polygon") else None
    if key and set(key) <= have:
        # each piece is the same agency feature; the merged one keeps the largest piece's fields (and NGUID)
        k = ", ".join(key)
        src = f"""(SELECT arg_max(COLUMNS(* EXCLUDE (geom, {k})), ST_Area(geom)), {k}, ST_Union_Agg(geom) AS geom
                   FROM {src} GROUP BY {k})"""
    return cols, src


def fitted(v, f):
    """The value to write: left empty where it is longer than NENA's field."""
    if _has_length(v, f):
        return f"CASE WHEN length({v}::VARCHAR) <= {int(f['length'])} THEN {v} END"
    return v


def _has_length(v, f):
    return bool(f and f.get("length")) and not v.startswith("NULL") and f["type"] not in ("INTEGER", "REAL", "DATETIME")


def problem_conditions(cols, must=()):
    """[(field, problem, SQL condition)] a layer is checked on before it is written. must: the template's NOT NULL
    fields (the agency's own aside, which the report lists as owed)."""
    doms = nena.domains()
    out = []
    for tf, v, f in cols:
        if tf in must:
            out.append((tf, "missing_required", f"({fitted(v, f)}) IS NULL"))
        if f is None or v.startswith("NULL") or f["type"] in ("INTEGER", "REAL", "DATETIME"):
            continue
        if _has_length(v, f):
            out.append((tf, "too_long_emptied", f"length({v}::VARCHAR) > {int(f['length'])}"))
        dom = doms.get(f.get("domain") or "")
        if isinstance(dom, list) and dom:
            values = ", ".join(db.quote(str(x)) for x in dom)
            out.append((tf, "outside_domain", f"{v} IS NOT NULL AND {v}::VARCHAR NOT IN ({values})"))
    return out


def problems_sql(conditions, src):
    """One query, one scan: (field, problem, n) for every condition some row meets."""
    counts = ", ".join(f"count(*) FILTER ({cond}) AS c{i}" for i, (_, _, cond) in enumerate(conditions))
    rows = ", ".join(f"({db.quote(f)}, {db.quote(p)}, c{i})" for i, (f, p, _) in enumerate(conditions))
    return (f"SELECT u.field, u.problem, u.n FROM (SELECT {counts} FROM {src}) t, "
            f"LATERAL (VALUES {rows}) u(field, problem, n) WHERE u.n > 0")


def check(c, layer, cols, src, must=()):
    """{field: {"too_long_emptied": n, "outside_domain": n, "missing_required": n, "examples": [...]}} for one layer, before
    it is written."""
    conditions = problem_conditions(cols, must)
    out = {}
    if not conditions:
        return out
    for tf, problem, n in c.execute(problems_sql(conditions, src)).fetchall():
        out.setdefault(tf, {})[problem] = n
        if problem == "outside_domain":
            v = next(v for t, v, _ in cols if t == tf)
            cond = next(cond for t, p, cond in conditions if (t, p) == (tf, problem))
            out[tf]["examples"] = [x for x, _ in c.execute(
                f"SELECT {v}::VARCHAR, count(*) FROM {src} WHERE {cond} GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 5").fetchall()]
    return out


def export(job_dir, out_path, country="US"):
    """Every Package under job_dir (release=<r>/<job>) into one GeoPackage at out_path; returns the report."""
    import pyogrio  # the export's only extra dependency (pip install open-ng911-addresses[export])

    packages = sorted(d for d in glob.glob(os.path.join(job_dir, "*")) if os.path.isfile(os.path.join(d, "manifest.json")))
    if not packages:
        raise ExportError(f"No Packages under {job_dir}")
    shutil.copyfile(TEMPLATE, out_path)
    relax(out_path, AGENCY_FIELDS)
    c = db.connect(s3=False)
    report = {"template": os.path.basename(TEMPLATE), "packages": [os.path.basename(p) for p in packages],
              "layers": {}, "agency_owed": {}, "problems": {}}
    for layer, stem in FILES.items():
        paths = [os.path.join(p, f"{stem}.parquet") for p in packages if os.path.exists(os.path.join(p, f"{stem}.parquet"))]
        if not paths:
            continue
        info = pyogrio.read_info(out_path, layer=layer)
        files = "[" + ", ".join(db.quote(p) for p in paths) + "]"
        cols, src = _select(c, layer, files, list(info["fields"]), country, list(info["dtypes"]))
        problems = check(c, layer, cols, src, set(required(out_path, layer)) - set(AGENCY_FIELDS))
        if problems:
            report["problems"][layer] = problems
        geom = info["geometry_type"]
        sel = ", ".join(f'{fitted(v, f)} AS "{tf}"' for tf, v, f in cols)
        t = c.sql(f"SELECT {sel}, ST_AsWKB({geometry_sql(geom)}) AS wkb FROM {src}").to_arrow_table()
        n = t.num_rows
        report["layers"][layer] = n
        owed = [tf for tf in AGENCY_FIELDS if tf in info["fields"]]
        if owed and n:
            report["agency_owed"][layer] = {tf: n for tf in owed}
        missing = [tf for tf, p in problems.items() if p.get("missing_required")]
        if missing:
            relax(out_path, missing, tables={layer})
        if n:
            pyogrio.write_arrow(t, out_path, layer=layer, driver="GPKG", append=True, geometry_name="wkb",
                                geometry_type=geom, crs="EPSG:4326")
    with open(out_path + ".report.json", "w") as f:
        json.dump(report, f, indent=2)
    return report


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("job_dir", help="data/output/release=<r>/<job>: the job's Packages")
    ap.add_argument("out", help="the GeoPackage to write")
    ap.add_argument("--country", default="US")
    a = ap.parse_args()
    r = export(a.job_dir, a.out, a.country)
    print(json.dumps({"layers": r["layers"], "problems": r["problems"], "agency_owed": r["agency_owed"]}, indent=2))


if __name__ == "__main__":
    main()
