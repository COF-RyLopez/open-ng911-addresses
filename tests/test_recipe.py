"""A recipe gives the rows the build itself gives, Package by Package (ADR 0012)."""
import json
import os
import re
import sqlite3
import zipfile

import pytest
from vt_fixtures import (
    ADDRFEAT,
    ESZ,
    FIXTURES,
    MUNICIPALITIES,
    PACKAGES,
    fixture_loaders,
    write_addrfeat,
)

from open_ng911 import build, db, export, ids, recipe, recipe_run
from open_ng911.sources import arcgis, centerlines, openaddresses

RELEASE = "2026-11-18.0"
FILES = {t: export.FILES[layer] for layer, t in recipe.TABLES.items()}


@pytest.fixture
def offline(monkeypatch, tmp_path):
    """The network's part of a build and of a recipe run, from the fixtures: ArcGIS layers, OpenAddresses, census.gov."""
    def definition(path, *a, **k):
        with open(os.path.join(FIXTURES, "openaddresses", path + ".json")) as f:
            return json.load(f)

    def box(p, b):
        (x0, y0, x1, y1) = b
        ring = [[x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]]
        return {"p": p, "g": json.dumps({"type": "Polygon", "coordinates": [ring]})}

    def rows(path):
        name = os.path.basename(path)
        if name.startswith("tiger_counties"):
            return [box({"GEOID": g, "NAME": n}, b) for g, n, b in PACKAGES]
        if name.startswith("tiger_county_subdivisions"):
            return [box({"GEOID": g, "NAME": n, "BASENAME": s, "FUNCSTAT": f}, b) for g, n, s, f, b in MUNICIPALITIES]
        if "-esz-" in name:
            return [box(p, b) for p, b in ESZ]
        fixture = {"us-vt-e911-esite.ndjson": "vt_agency_points.ndjson", "us-vt-e911-rds.ndjson": "vt_e911_rds.ndjson"}.get(name)
        if not fixture:
            return []
        with open(os.path.join(FIXTURES, fixture)) as f:
            return [json.loads(line) for line in f]

    def fetch(url, out_path, where="1=1", out_fields="*", workers=4, extra=None, page=None):
        if arcgis.RECORDER:
            return arcgis.RECORDER.fetch(url, out_path, where, out_fields, extra, page)
        assert "{" not in url and "@@" not in url + out_path + where, "every token is replaced"
        seen.append((url, extra))
        found = rows(out_path)
        with open(out_path, "w") as f:
            f.writelines(json.dumps(r) + "\n" for r in found)
        return len(found), len(found)

    def layer_info(url):
        if arcgis.RECORDER:
            return arcgis.RECORDER.layer_info(url)
        names = {k for r in rows("us-vt-e911-esite.ndjson") + rows("us-vt-e911-rds.ndjson") for k in r["p"]}
        return {"fields": [{"name": n} for n in names],
                "layers": [{"name": "County Subdivisions", "id": 1}, {"name": "Incorporated Places", "id": 4}]}

    def download(url, path, tries=3):
        year, county = re.search(r"tl_(\d+)_(\d+)_", url).groups()
        if year != "2025":
            return False
        stem = tmp_path / f"tl_{year}_{county}_addrfeat"
        write_addrfeat(db.connect(s3=False), ADDRFEAT, f"{stem}.shp")
        with zipfile.ZipFile(path, "w") as z:
            for ext in ("shp", "shx", "dbf", "prj"):
                if os.path.exists(f"{stem}.{ext}"):
                    z.write(f"{stem}.{ext}", os.path.basename(f"{stem}.{ext}"))
        return True

    seen = []
    monkeypatch.setattr(openaddresses, "source_definition", definition)
    monkeypatch.setattr(arcgis, "fetch", fetch)
    monkeypatch.setattr(arcgis, "layer_info", layer_info)
    monkeypatch.setattr(centerlines, "_download", download)
    monkeypatch.setattr(centerlines, "tiger_vintages", lambda today=None: [2026, 2025, 2024])
    return seen


def test_recipe_gives_the_packages_rows(offline, tmp_path, conn):
    out = str(tmp_path / "out")
    # the build as it runs live, but for Overture
    overture = {k: v for k, v in fixture_loaders(tmp_path).items() if k in ("overture_addr", "overture_segment", "national_roads")}
    build.run("us-vt", out, loaders=overture, release=RELEASE, c=conn)
    r = json.loads(json.dumps(recipe.compile("us-vt")))
    for geoid, _, _ in PACKAGES:
        work = str(tmp_path / "it's" / geoid)  # a quote in the user's folder
        offline.clear()
        done = recipe_run.run(r, geoid, work)
        res = recipe_run.compare(done, os.path.join(out, f"release={RELEASE}", "us-vt", geoid), FILES)
        assert all(built == mine and not different for built, mine, different in res.values()), res
        assert res["SiteStructureAddressPoint"][0] and res["RoadCenterLine"][0], res
        clipped = [x for u, x in offline if "VCGI" in u]
        assert clipped and all(x["geometryType"] == "esriGeometryEnvelope" for x in clipped), "only the county is read"
        report = recipe_run.write(done, work)
        assert report["layers"]["SiteStructureAddressPoint"] == res["SiteStructureAddressPoint"][1]
        assert report["agency_owed"]["PsapPolygon"]["ServiceURI"] == report["layers"]["PsapPolygon"]
        n = done.c.execute(f"SELECT count(*), count(DISTINCT NGUID) FROM ST_Read({db.quote(work + '/SiteStructureAddressPoint.gpkg')})")
        assert n.fetchall() == [(report["layers"]["SiteStructureAddressPoint"],) * 2]
        for lyr in r["layers"]:  # ArcGIS opens a GeoPackage layer as a feature class only when its type is declared
            if report["layers"][lyr["layer"]]:
                con = sqlite3.connect(os.path.join(work, lyr["layer"] + ".gpkg"))
                declared = con.execute("SELECT geometry_type_name FROM gpkg_geometry_columns").fetchall()
                assert declared == [(lyr["geometry"].split()[0].upper(),)]


def test_service_layer_outage_leaves_that_layer_empty(offline, tmp_path, monkeypatch):
    r, fetch = recipe.compile("us-vt"), arcgis.fetch

    def down(url, path, **k):
        if "-esz-" in path:
            raise OSError("HTTP 503")
        return fetch(url, path, **k)
    monkeypatch.setattr(arcgis, "fetch", down)
    done = recipe_run.run(r, "50001", str(tmp_path / "w"))
    report = recipe_run.write(done, str(tmp_path / "w"))
    assert report["layers"]["PsapPolygon"] == 0 and report["layers"]["SiteStructureAddressPoint"] > 0


def test_recipe_text(offline):
    """What a recipe says without running it: no agency data, no Overture read, only known tokens, licences."""
    r = recipe.compile("us-vt")
    text = json.dumps(r)
    assert set(re.findall(r"@@\w+@@", text)) == {"@@WORK@@", "@@GEOID@@", "@@UPDATED@@", "@@YEAR@@", "@@EACH@@"}
    assert "overturemaps" not in text and "s3://" not in text
    assert arcgis.RECORDER is None
    assert {s["key"]: s["license_status"] for s in r["sources"]}["us-vt-e911-esite"]
    assert [x["layer"] for x in r["layers"]] == list(export.FILES)
    assert not re.search(r"'20\d\d-\d\d-\d\dT", text), "the build time is the runner's"
    optional = {s["fetch"]["source"] for s in r["steps"] if "fetch" in s and s["fetch"]["optional"]}
    core = {s["key"] for s in r["sources"] if s["layer"] in ("SiteStructureAddressPoint", "RoadCenterLine")}
    assert optional and not optional & core, "only a service layer may be missing"


def test_uids_in_sql_are_uuid5():
    import uuid

    import duckdb
    c = duckdb.connect()
    ids.install(c)
    for v in ("50:1", "É", "it's", ""):
        got = c.execute("SELECT agency_uid('k', ?), minted_uid(?)", [v, v]).fetchall()[0]
        assert all(uuid.UUID(g).version == 5 for g in got)
    assert c.execute(f"SELECT {ids.uuid5_sql(db.quote('a:b'))}").fetchall()[0][0] == str(uuid.uuid5(ids.NAMESPACE, "a:b"))


def test_a_job_of_a_few_packages_is_checked_whole(tmp_path):
    def package(geoid, size):
        (tmp_path / geoid).mkdir()
        (tmp_path / geoid / (FILES["ssap"] + ".parquet")).write_bytes(b"x" * size)
    for i in range(recipe_run.FEW):
        package(f"5000{i}", 10 - i)
    (tmp_path / "address_lineage.parquet").write_bytes(b"x")
    assert sorted(recipe_run.to_check(str(tmp_path), FILES)) == [f"5000{i}" for i in range(recipe_run.FEW)]
    package("50009", 1)
    assert recipe_run.to_check(str(tmp_path), FILES) == ["50009"]
