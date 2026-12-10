#!/usr/bin/env python3
"""
Automated City Boundary Generator for Footprints (travels.html).

Reads `_data/travels.yml`, incrementally fetches administrative boundaries for
any newly added cities without hardcoded city codes, automatically clips out
maritime/lagoon water boxes for coastal cities using Natural Earth 10m land +
minor islands coastlines, and writes `assets/data/city_polygons.json`.

Usage:
    # Incremental update (only fetches cities missing from city_polygons.json):
    .venv/bin/python scripts/update_city_polygons.py

    # Refresh specific cities:
    .venv/bin/python scripts/update_city_polygons.py --city "Macau" "Venice" "Long Beach"

    # Rebuild all cities from scratch and save a diagnostic plot:
    .venv/bin/python scripts/update_city_polygons.py --all --plot polygons_check.png
"""

import argparse
import json
import math
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path as FsPath

import contourpy
import numpy as np
from matplotlib.path import Path as MplPath

REPO_ROOT = FsPath(__file__).resolve().parent.parent
TRAVELS_YML = REPO_ROOT / "_data" / "travels.yml"
OUTPUT_JSON = REPO_ROOT / "assets" / "data" / "city_polygons.json"
CACHE_DIR = REPO_ROOT / "scripts" / ".cache"

USER_AGENT = "yhhan-academic-homepage-footprints/1.0 (https://yhhan.com)"

NE_LAND_URL = "https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/geojson/ne_10m_land.geojson"
NE_ISLANDS_URL = "https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/geojson/ne_10m_minor_islands.geojson"
DATAV_BASE = "https://geo.datav.aliyun.com/areas_v3/bound"
DIRECT_MUNICIPALITIES = {"110000", "120000", "310000", "500000", "810000", "820000"}

# ==============================================================================
# Coordinate Conversion: Exact Iterative GCJ-02 <-> WGS-84
# ==============================================================================
PI = math.pi
EARTH_A = 6378245.0
EARTH_EE = 0.00669342162296594323


def _tlat(x: float, y: float) -> float:
    r = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    r += (20.0 * math.sin(6.0 * x * PI) + 20.0 * math.sin(2.0 * x * PI)) * 2.0 / 3.0
    r += (20.0 * math.sin(y * PI) + 40.0 * math.sin(y / 3.0 * PI)) * 2.0 / 3.0
    r += (160.0 * math.sin(y / 12.0 * PI) + 320.0 * math.sin(y * PI / 30.0)) * 2.0 / 3.0
    return r


def _tlon(x: float, y: float) -> float:
    r = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    r += (20.0 * math.sin(6.0 * x * PI) + 20.0 * math.sin(2.0 * x * PI)) * 2.0 / 3.0
    r += (20.0 * math.sin(x * PI) + 40.0 * math.sin(x / 3.0 * PI)) * 2.0 / 3.0
    r += (150.0 * math.sin(x / 12.0 * PI) + 300.0 * math.sin(x / 30.0 * PI)) * 2.0 / 3.0
    return r


def wgs84_to_gcj02(lng: float, lat: float):
    dlat = _tlat(lng - 105.0, lat - 35.0)
    dlng = _tlon(lng - 105.0, lat - 35.0)
    radlat = lat / 180.0 * PI
    magic = math.sin(radlat)
    magic = 1.0 - EARTH_EE * magic * magic
    sm = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((EARTH_A * (1.0 - EARTH_EE)) / (magic * sm) * PI)
    dlng = (dlng * 180.0) / (EARTH_A / sm * math.cos(radlat) * PI)
    return lng + dlng, lat + dlat


def gcj02_to_wgs84(glng: float, glat: float):
    lng, lat = glng, glat
    for _ in range(5):
        tlng, tlat = wgs84_to_gcj02(lng, lat)
        lng += glng - tlng
        lat += glat - tlat
    return round(lng, 4), round(lat, 4)


def convert_coords_gcj_to_wgs(coords):
    if isinstance(coords[0], (int, float)):
        x, y = gcj02_to_wgs84(coords[0], coords[1])
        return [x, y]
    return [convert_coords_gcj_to_wgs(c) for c in coords]


def round_coords(coords):
    if isinstance(coords[0], (int, float)):
        return [round(float(coords[0]), 4), round(float(coords[1]), 4)]
    return [round_coords(c) for c in coords]


# ==============================================================================
# YAML Parser (Zero External YAML Dependency Needed)
# ==============================================================================
def parse_travels_yml(yml_path: FsPath):
    text = yml_path.read_text(encoding="utf-8")
    places = []
    current = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("- "):
            if current and "name" in current and "lat" in current and "lng" in current:
                places.append(current)
            current = {}
            line = line[2:].strip()
        if current is not None and ":" in line:
            k, v = line.split(":", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k in ("lat", "lng"):
                try:
                    current[k] = float(v)
                except ValueError:
                    pass
            elif k in ("name", "emoji", "date"):
                current[k] = v
    if current and "name" in current and "lat" in current and "lng" in current:
        places.append(current)
    return places


# ==============================================================================
# HTTP & Local Disk Cache Helpers
# ==============================================================================
def fetch_json(url: str, retries: int = 3, delay: float = 1.0):
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=18) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception:
            if attempt == retries - 1:
                raise
            time.sleep(delay * (attempt + 1))


def load_cached_json(filename: str, url: str):
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path = CACHE_DIR / filename
    if not path.exists():
        print(f"  [cache] Downloading {filename} ...")
        data = fetch_json(url)
        path.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
        return data
    return json.loads(path.read_text(encoding="utf-8"))


# ==============================================================================
# Geometry Utilities: Point-in-Geometry, Simplification & Shoreline Clipping
# ==============================================================================
def geom_bbox(geom):
    pts = []

    def _collect(c):
        if isinstance(c[0], (int, float)):
            pts.append(c)
        else:
            for sub in c:
                _collect(sub)

    _collect(geom["coordinates"])
    lons = [p[0] for p in pts]
    lats = [p[1] for p in pts]
    return min(lons), min(lats), max(lons), max(lats)


def point_in_geom(lng: float, lat: float, geom) -> bool:
    minx, miny, maxx, maxy = geom_bbox(geom)
    if not (minx <= lng <= maxx and miny <= lat <= maxy):
        return False
    polys = [geom["coordinates"]] if geom["type"] == "Polygon" else geom["coordinates"]
    for poly in polys:
        if MplPath(poly[0]).contains_point((lng, lat)):
            in_hole = any(MplPath(h).contains_point((lng, lat)) for h in poly[1:])
            if not in_hole:
                return True
    return False


def simplify_ring(pts, tol: float):
    if len(pts) <= 4:
        return pts

    def dp(arr):
        if len(arr) <= 2:
            return arr
        x1, y1 = arr[0]
        x2, y2 = arr[-1]
        dx, dy = x2 - x1, y2 - y1
        denom = math.hypot(dx, dy)
        max_d, idx = -1.0, 0
        for i in range(1, len(arr) - 1):
            px, py = arr[i]
            d = (
                math.hypot(px - x1, py - y1)
                if denom == 0
                else abs(dy * px - dx * py + x2 * y1 - y2 * x1) / denom
            )
            if d > max_d:
                max_d, idx = d, i
        if max_d > tol:
            return dp(arr[: idx + 1])[:-1] + dp(arr[idx:])
        return [arr[0], arr[-1]]

    if pts[0] == pts[-1]:
        mid = len(pts) // 2
        res = dp(pts[: mid + 1])[:-1] + dp(pts[mid:])
        if len(res) < 4:
            return pts
        if res[0] != res[-1]:
            res.append(res[0])
        return res
    return dp(pts)


def ring_area(ring) -> float:
    a = 0.0
    for i in range(len(ring) - 1):
        a += ring[i][0] * ring[i + 1][1] - ring[i + 1][0] * ring[i][1]
    return abs(a) * 0.5


def simplify_geom(geom, tol: float = 0.0006, min_area: float = 1e-6):
    gtype = geom["type"]
    coords = geom["coordinates"]
    if gtype == "Polygon":
        rings = [simplify_ring(coords[0], tol)]
        for h in coords[1:]:
            if ring_area(h) >= min_area:
                rings.append(simplify_ring(h, tol))
        return {"type": "Polygon", "coordinates": rings}
    if gtype == "MultiPolygon":
        new_polys = []
        for poly in coords:
            if ring_area(poly[0]) < min_area and len(coords) > 1:
                continue
            rings = [simplify_ring(poly[0], tol)]
            for h in poly[1:]:
                if ring_area(h) >= min_area:
                    rings.append(simplify_ring(h, tol))
            new_polys.append(rings)
        if not new_polys:
            new_polys = [[simplify_ring(r, tol) for r in coords[0]]]
        if len(new_polys) == 1:
            return {"type": "Polygon", "coordinates": new_polys[0]}
        return {"type": "MultiPolygon", "coordinates": new_polys}
    return geom


def filter_distant_offshore_parts(geom, ref_lng: float, ref_lat: float, max_deg: float = 0.55):
    """Drop tiny uninhabited offshore rocks > ~50 km away (e.g. Farallon Islands off SF)."""
    if geom["type"] != "MultiPolygon" or len(geom["coordinates"]) <= 1:
        return geom
    polys = geom["coordinates"]
    largest_area = max(ring_area(p[0]) for p in polys)
    kept = []
    for p in polys:
        area = ring_area(p[0])
        xs = [pt[0] for pt in p[0]]
        ys = [pt[1] for pt in p[0]]
        cx = 0.5 * (min(xs) + max(xs))
        cy = 0.5 * (min(ys) + max(ys))
        dist = math.hypot(cx - ref_lng, cy - ref_lat)
        if area >= 0.15 * largest_area or dist <= max_deg:
            kept.append(p)
    if not kept:
        return geom
    if len(kept) == 1:
        return {"type": "Polygon", "coordinates": kept[0]}
    return {"type": "MultiPolygon", "coordinates": kept}


class LandMaskClipper:
    """Clips coastal municipal polygons against Natural Earth 10m land + minor islands."""

    def __init__(self):
        self._features = None

    def _ensure_loaded(self):
        if self._features is None:
            land = load_cached_json("ne_10m_land.geojson", NE_LAND_URL)
            islands = load_cached_json("ne_10m_minor_islands.geojson", NE_ISLANDS_URL)
            indexed = []
            for feat in land["features"] + islands["features"]:
                g = feat["geometry"]
                polys = [g["coordinates"]] if g["type"] == "Polygon" else g["coordinates"]
                for poly in polys:
                    ext = poly[0]
                    xs = [p[0] for p in ext]
                    ys = [p[1] for p in ext]
                    indexed.append((min(xs), min(ys), max(xs), max(ys), poly))
            self._features = indexed

    def local_land_polys(self, bbox):
        self._ensure_loaded()
        bx0, by0, bx1, by1 = bbox
        return [
            poly
            for (x0, y0, x1, y1, poly) in self._features
            if x1 >= bx0 and x0 <= bx1 and y1 >= by0 and y0 <= by1
        ]

    @staticmethod
    def _rasterize(polys, xs, ys):
        xx, yy = np.meshgrid(xs, ys)
        pts = np.column_stack([xx.ravel(), yy.ravel()])
        mask = np.zeros(len(pts), dtype=bool)
        for poly in polys:
            ext = MplPath(poly[0]).contains_points(pts)
            for hole in poly[1:]:
                ext &= ~MplPath(hole).contains_points(pts)
            mask |= ext
        return mask.reshape(xx.shape)

    @staticmethod
    def _mask_to_geom(mask, xs, ys, tol: float, min_area: float):
        dx = xs[1] - xs[0]
        dy = ys[1] - ys[0]
        pxs = np.concatenate([[xs[0] - dx], xs, [xs[-1] + dx]])
        pys = np.concatenate([[ys[0] - dy], ys, [ys[-1] + dy]])
        pmask = np.pad(mask.astype(float), 1, mode="constant", constant_values=0.0)

        cg = contourpy.contour_generator(x=pxs, y=pys, z=pmask)
        lines = cg.lines(0.5)

        candidates = []
        for arr in lines:
            ring = [[round(float(p[0]), 4), round(float(p[1]), 4)] for p in arr]
            if ring[0] != ring[-1]:
                ring.append(ring[0])
            ring = simplify_ring(ring, tol)
            if len(ring) < 4:
                continue
            area = ring_area(ring)
            if area >= min_area:
                candidates.append((area, ring))

        if not candidates:
            return None

        candidates.sort(key=lambda t: -t[0])
        rings = [r for _, r in candidates]
        paths = [MplPath(r) for r in rings]
        parents = [-1] * len(rings)
        for i in range(len(rings)):
            pt = rings[i][0]
            for j in range(i - 1, -1, -1):
                if paths[j].contains_point(pt):
                    parents[i] = j
                    break

        depths = [0] * len(rings)
        for i in range(len(rings)):
            p, d = parents[i], 0
            while p != -1:
                d += 1
                p = parents[p]
            depths[i] = d

        poly_map = {i: [rings[i]] for i, d in enumerate(depths) if d % 2 == 0}
        for i, d in enumerate(depths):
            if d % 2 == 1 and parents[i] in poly_map:
                poly_map[parents[i]].append(rings[i])

        polys = list(poly_map.values())
        if len(polys) == 1:
            return {"type": "Polygon", "coordinates": polys[0]}
        return {"type": "MultiPolygon", "coordinates": polys}

    def clip_if_maritime(self, geom, water_threshold: float = 0.12, grid_n: int = 720):
        """
        Automatically checks if > water_threshold of the polygon covers ocean/lagoon
        water; if so, clips it cleanly against Natural Earth 10m land + minor islands.
        Inland cities (or already shoreline-clipped polygons) remain untouched!
        """
        bx0, by0, bx1, by1 = geom_bbox(geom)
        pad_x = max((bx1 - bx0) * 0.03, 0.004)
        pad_y = max((by1 - by0) * 0.03, 0.004)
        search_bbox = (bx0 - pad_x, by0 - pad_y, bx1 + pad_x, by1 + pad_y)
        land_polys = self.local_land_polys(search_bbox)
        if not land_polys:
            return geom

        city_polys = [geom["coordinates"]] if geom["type"] == "Polygon" else geom["coordinates"]

        # Quick coarse check (200x200) to detect maritime water ratio
        cxs = np.linspace(search_bbox[0], search_bbox[2], 200)
        cys = np.linspace(search_bbox[1], search_bbox[3], 200)
        city_coarse = self._rasterize(city_polys, cxs, cys)
        total_cells = int(city_coarse.sum())
        if total_cells == 0:
            return geom
        land_coarse = self._rasterize(land_polys, cxs, cys)
        land_cells = int((city_coarse & land_coarse).sum())
        water_ratio = 1.0 - (land_cells / total_cells)

        if water_ratio < water_threshold or land_cells == 0:
            return geom

        # High-resolution shoreline intersection
        xs = np.linspace(search_bbox[0], search_bbox[2], grid_n)
        ys = np.linspace(search_bbox[1], search_bbox[3], grid_n)
        clipped_mask = self._rasterize(city_polys, xs, ys) & self._rasterize(land_polys, xs, ys)
        if int(clipped_mask.sum()) == 0:
            return geom

        span = max(bx1 - bx0, by1 - by0)
        tol = max(min(span * 0.0012, 0.0005), 0.00015)
        min_a = max((span * 0.004) ** 2, 1e-7)
        clipped = self._mask_to_geom(clipped_mask, xs, ys, tol=tol, min_area=min_a)
        return clipped if clipped is not None else geom


# ==============================================================================
# Spatial City Boundary Resolvers (China DataV + Global Nominatim)
# ==============================================================================
class CityBoundaryFetcher:
    def __init__(self):
        self.clipper = LandMaskClipper()
        self._cn_provinces = None

    def _get_cn_provinces(self):
        if self._cn_provinces is None:
            self._cn_provinces = load_cached_json(
                "datav_100000_full.json", f"{DATAV_BASE}/100000_full.json"
            )
        return self._cn_provinces

    def _try_china_datav(self, name: str, lat: float, lng: float):
        if not (72.0 <= lng <= 136.0 and 17.5 <= lat <= 54.5):
            return None
        glng, glat = wgs84_to_gcj02(lng, lat)
        provs = self._get_cn_provinces()
        matched_prov = None
        for feat in provs.get("features", []):
            adcode = str(feat.get("properties", {}).get("adcode", ""))
            if not adcode or adcode == "100000_JD":
                continue
            if point_in_geom(glng, glat, feat["geometry"]):
                matched_prov = adcode
                break
        if not matched_prov:
            return None

        target_adcode = matched_prov
        if matched_prov not in DIRECT_MUNICIPALITIES:
            prov_full = load_cached_json(
                f"datav_{matched_prov}_full.json", f"{DATAV_BASE}/{matched_prov}_full.json"
            )
            for cfeat in prov_full.get("features", []):
                cad = str(cfeat.get("properties", {}).get("adcode", ""))
                if cad and point_in_geom(glng, glat, cfeat["geometry"]):
                    target_adcode = cad
                    break

        city_fc = fetch_json(f"{DATAV_BASE}/{target_adcode}.json")
        raw_geom = city_fc["features"][0]["geometry"]
        wgs_geom = {
            "type": raw_geom["type"],
            "coordinates": convert_coords_gcj_to_wgs(raw_geom["coordinates"]),
        }

        # Clip SAR maritime box if present (e.g. Macau 820000), while keeping DataV's fine land coastlines
        if target_adcode == "820000":
            wgs_geom = self.clipper.clip_if_maritime(wgs_geom, water_threshold=0.08, grid_n=760)
        else:
            wgs_geom = self.clipper.clip_if_maritime(wgs_geom, water_threshold=0.35, grid_n=720)

        bx0, by0, bx1, by1 = geom_bbox(wgs_geom)
        span = max(bx1 - bx0, by1 - by0)
        tol = 0.00035 if span < 0.8 else (0.0022 if span > 3.0 else 0.001)
        min_a = 1e-7 if span < 0.8 else 1.5e-5
        return simplify_geom(wgs_geom, tol=tol, min_area=min_a)

    def _fetch_nominatim(self, name: str, lat: float, lng: float):
        # 1. Try search by city name near (lat, lng) viewbox for exact municipality boundary
        vb = f"{lng - 0.6},{lat + 0.6},{lng + 0.6},{lat - 0.6}"
        params = urllib.parse.urlencode(
            {
                "q": name,
                "format": "json",
                "polygon_geojson": 1,
                "limit": 8,
                "viewbox": vb,
            }
        )
        results = fetch_json(f"https://nominatim.openstreetmap.org/search?{params}")
        time.sleep(1.05)  # Respect Nominatim 1 req/sec policy

        best_geom = None
        best_score = -1
        for item in results:
            g = item.get("geojson")
            if not g or g.get("type") not in ("Polygon", "MultiPolygon"):
                continue
            ilat = float(item.get("lat", 0))
            ilon = float(item.get("lon", 0))
            dist = math.hypot(ilon - lng, ilat - lat)
            if dist > 1.2 and not point_in_geom(lng, lat, g):
                continue
            cls = item.get("class", "")
            typ = item.get("type", "")
            rank = int(item.get("place_rank", 30))
            # Prefer boundary/administrative at city/municipality level (place_rank 14..18)
            score = 0
            if point_in_geom(lng, lat, g):
                score += 50
            if cls == "boundary" and typ == "administrative":
                score += 30
            if 13 <= rank <= 18:
                score += 25
            elif 11 <= rank <= 20:
                score += 10
            score -= dist * 10
            if score > best_score:
                best_score = score
                best_geom = g

        # 2. Fallback to reverse geocoding at zoom=10 (city level)
        if best_geom is None:
            rparams = urllib.parse.urlencode(
                {
                    "lat": lat,
                    "lon": lng,
                    "zoom": 10,
                    "format": "json",
                    "polygon_geojson": 1,
                }
            )
            rev = fetch_json(f"https://nominatim.openstreetmap.org/reverse?{rparams}")
            time.sleep(1.05)
            g = rev.get("geojson")
            if g and g.get("type") in ("Polygon", "MultiPolygon"):
                best_geom = g

        if best_geom is None:
            raise RuntimeError(f"Could not find polygon boundary for '{name}' ({lat}, {lng})")

        geom = {"type": best_geom["type"], "coordinates": round_coords(best_geom["coordinates"])}
        geom = filter_distant_offshore_parts(geom, lng, lat)
        geom = self.clipper.clip_if_maritime(geom, water_threshold=0.10, grid_n=760)

        bx0, by0, bx1, by1 = geom_bbox(geom)
        span = max(bx1 - bx0, by1 - by0)
        tol = max(min(span * 0.0012, 0.0006), 0.0002)
        return simplify_geom(geom, tol=tol, min_area=3e-7)

    def resolve(self, name: str, lat: float, lng: float):
        cn_geom = self._try_china_datav(name, lat, lng)
        if cn_geom is not None:
            return cn_geom, "DataV+WGS84"
        nom_geom = self._fetch_nominatim(name, lat, lng)
        return nom_geom, "Nominatim+ShorelineClip"


def save_diagnostic_plot(features, plot_path: str):
    import matplotlib.pyplot as plt

    n = len(features)
    cols = 5
    rows = math.ceil(n / cols)
    fig, axes = plt.subplots(rows, cols, figsize=(3.2 * cols, 3.2 * rows))
    axes = np.array(axes).flatten()

    for idx, feat in enumerate(features):
        ax = axes[idx]
        name = feat["properties"]["name"]
        gtype = feat["geometry"]["type"]
        coords = feat["geometry"]["coordinates"]
        polys = [coords] if gtype == "Polygon" else coords
        for poly in polys:
            ext = poly[0]
            ax.fill(
                [p[0] for p in ext],
                [p[1] for p in ext],
                alpha=0.4,
                color="#2563eb",
                edgecolor="#1d4ed8",
                linewidth=1.0,
            )
            for hole in poly[1:]:
                ax.fill(
                    [p[0] for p in hole],
                    [p[1] for p in hole],
                    color="white",
                    edgecolor="#1d4ed8",
                    linewidth=0.7,
                )
        ax.set_title(f"{name} ({gtype[:4]})", fontsize=9)
        ax.set_aspect("equal")
        ax.tick_params(labelsize=6)

    for idx in range(n, len(axes)):
        axes[idx].axis("off")

    plt.tight_layout()
    plt.savefig(plot_path, dpi=135)
    print(f"Saved diagnostic plot to {plot_path}")


def main():
    parser = argparse.ArgumentParser(description="Update assets/data/city_polygons.json from _data/travels.yml")
    parser.add_argument("--all", action="store_true", help="Re-fetch all cities from scratch")
    parser.add_argument("--city", nargs="+", default=[], help="Refresh specific city name(s)")
    parser.add_argument("--prune", action="store_true", help="Remove polygons not in _data/travels.yml")
    parser.add_argument("--plot", default="", help="Optional path to save diagnostic PNG grid")
    args = parser.parse_args()

    places = parse_travels_yml(TRAVELS_YML)
    print(f"Loaded {len(places)} places from {TRAVELS_YML.relative_to(REPO_ROOT)}")

    existing = {}
    if OUTPUT_JSON.exists() and not args.all:
        old = json.loads(OUTPUT_JSON.read_text(encoding="utf-8"))
        for feat in old.get("features", []):
            pname = feat.get("properties", {}).get("name")
            if pname:
                existing[pname] = feat["geometry"]

    refresh_set = set(args.city)
    fetcher = CityBoundaryFetcher()
    updated_count = 0
    features = []

    for place in places:
        name = place["name"]
        lat, lng = place["lat"], place["lng"]
        need_fetch = args.all or (name in refresh_set) or (name not in existing)
        if need_fetch:
            print(f"Fetching boundary for '{name}' ({lat}, {lng}) ...", flush=True)
            geom, source = fetcher.resolve(name, lat, lng)
            print(f"  -> OK [{source}] ({geom['type']})", flush=True)
            existing[name] = geom
            updated_count += 1
        features.append(
            {
                "type": "Feature",
                "properties": {"name": name},
                "geometry": existing[name],
            }
        )

    if not args.prune and OUTPUT_JSON.exists() and not args.all:
        active_names = {p["name"] for p in places}
        for pname, geom in existing.items():
            if pname not in active_names:
                features.append({"type": "Feature", "properties": {"name": pname}, "geometry": geom})

    out_fc = {"type": "FeatureCollection", "features": features}
    OUTPUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    out_text = json.dumps(out_fc, separators=(",", ":"))
    OUTPUT_JSON.write_text(out_text, encoding="utf-8")
    print(
        f"Done! Updated {updated_count} city polygon(s). "
        f"Wrote {len(features)} features ({len(out_text) / 1024:.1f} KB) to {OUTPUT_JSON.relative_to(REPO_ROOT)}"
    )

    if args.plot:
        save_diagnostic_plot(features, args.plot)


if __name__ == "__main__":
    main()
