"""Paged reads of an ArcGIS FeatureServer/MapServer layer as GeoJSON, written to a newline-delimited file
that DuckDB reads in one go: one {"p": properties, "g": geometry as GeoJSON text} per line.

Government endpoints flake (AGENTS.md): each page is retried with backoff before the job fails.
"""
import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

USER_AGENT = "open-ng911-addresses"


def get(url, timeout=180, tries=4, missing_ok=False):
    """GET a government or Overture endpoint, retrying with backoff (they're sometimes down for minutes).
    missing_ok: a 404 returns None instead of raising."""
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if missing_ok and e.code == 404:
                return None
            if i == tries - 1:
                raise
        except OSError:
            if i == tries - 1:
                raise
        time.sleep(5 * 2 ** i)


def _get_json(url, tries=6):
    """Six tries, 5 to 80 s apart (about 2.5 min of waiting): a gateway that 504s for a minute or two shouldn't
    fail the build (StatCan, 2026-12-01)."""
    for i in range(tries):
        try:
            d = json.loads(get(url, tries=1))
            if "error" in d:
                raise OSError(f"ArcGIS error: {d['error']}")
            return d
        except (OSError, json.JSONDecodeError, http.client.HTTPException) as e:  # IncompleteRead: a cut response
            if i == tries - 1:
                raise
            wait = 5 * 2 ** i
            print(f"  [arcgis] {e}; retrying in {wait}s")
            time.sleep(wait)


_INFO = {}
# While recipe.py writes a recipe, the loaders run against this instead of the network: it notes each read
# (fetch(...)) and answers layer_info(...).
RECORDER = None


def layer_info(layer_url):
    """The layer's metadata, read once per build: fetch() and its callers both need it, and every extra request
    to a flaky server is another chance to fail (PEI refused the second one, PR #31)."""
    if RECORDER:
        return RECORDER.layer_info(layer_url)
    if layer_url not in _INFO:
        _INFO[layer_url] = _get_json(f"{layer_url}?f=json")
    return _INFO[layer_url]


def fetch(layer_url, out_path, where="1=1", out_fields="*", workers=4, extra=None, page=None):
    """Every feature matching `where`, in WGS84, to out_path. Returns (features written, features in the layer):
    features without a geometry are skipped. `page` caps the features per request (a layer of very detailed
    polygons fails a full page on the server)."""
    if RECORDER:
        return RECORDER.fetch(layer_url, out_path, where, out_fields, extra, page)
    info = layer_info(layer_url)
    page = min(int(info.get("maxRecordCount") or 1000), 2000, page or 2000)
    base = {"where": where, "outFields": out_fields, "outSR": "4326", "f": "geojson", **(extra or {})}
    q = f"{layer_url}/query?"
    area = {k: v for k, v in (extra or {}).items() if k in ("geometry", "geometryType", "inSR", "spatialRel")}
    total = _get_json(q + urllib.parse.urlencode({"where": where, "returnCountOnly": "true", "f": "json", **area}))["count"]
    order = info.get("objectIdField") or next((f["name"] for f in info.get("fields", []) if f.get("type") == "esriFieldTypeOID"), None)
    if order:
        base["orderByFields"] = order  # stable paging

    def one(offset):
        return _get_json(q + urllib.parse.urlencode({**base, "resultOffset": offset, "resultRecordCount": page}))["features"]

    n = 0
    with open(out_path, "w") as out, ThreadPoolExecutor(workers) as pool:
        for feats in pool.map(one, range(0, total, page)):
            for f in feats:
                if f.get("geometry"):
                    out.write(json.dumps({"p": f.get("properties") or {}, "g": json.dumps(f["geometry"])}) + "\n")
                    n += 1
    print(f"  [arcgis] {n:,} of {total:,} features from {layer_url}")
    return n, total
