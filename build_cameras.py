#!/usr/bin/env python3
"""Gradi bazu kamera s "koridorima prilaza" iz OpenStreetMap podataka.

Za svaku kameru i svaki smjer koji nadzire izračuna se linija ceste kojom se do nje
dolazi (zadnjih ~800 m). Aplikacija upozorava samo ako vozite po toj liniji.

Samo standardna biblioteka. Pokretanje: python build_cameras.py
Podaci: (c) OpenStreetMap contributors, ODbL.
"""
import argparse
import datetime
import hashlib
import json
import math
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

COUNTRIES = ["HR"]
ENDPOINTS = [
    "https://overpass-api.de/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]
USER_AGENT = "VeloxGuard-data-builder/1.0"

CORRIDOR_M = 800          # duljina koridora uzvodno od kamere
SNAP_M = 35               # kamera uz cestu: najveći odmak od linije ceste
SNAP_SPREAD_M = 12        # uz najbližu cestu uzmi i one do ovoliko dalje (dvije kolničke trake)
MAX_TURN_DEG = 70         # veći lom na spoju znači da cesta ne ide tuda
SIMPLIFY_M = 4
BATCH = 20
ROAD_RADIUS_M = 900

RANK = {"motorway": 7, "trunk": 6, "primary": 5, "secondary": 4, "tertiary": 3,
        "unclassified": 2, "residential": 2, "living_street": 1,
        "motorway_link": 6, "trunk_link": 5, "primary_link": 4,
        "secondary_link": 3, "tertiary_link": 2}
HIGHWAY_RE = "^(%s)$" % "|".join(RANK)

M_PER_DEG = 111_320.0


def xy(lat, lon, lat0):
    return lon * M_PER_DEG * math.cos(math.radians(lat0)), lat * M_PER_DEG


def dist(a, b):
    ax, ay = xy(a[0], a[1], a[0])
    bx, by = xy(b[0], b[1], a[0])
    return math.hypot(bx - ax, by - ay)


def bearing(a, b):
    ax, ay = xy(a[0], a[1], a[0])
    bx, by = xy(b[0], b[1], a[0])
    return math.degrees(math.atan2(bx - ax, by - ay)) % 360


def angle_diff(a, b):
    d = abs(a - b) % 360
    return 360 - d if d > 180 else d


def project(p, a, b):
    """Najbliža točka na dužini a-b: (udaljenost, udio 0..1, točka)."""
    px, py = xy(p[0], p[1], p[0])
    ax, ay = xy(a[0], a[1], p[0])
    bx, by = xy(b[0], b[1], p[0])
    dx, dy = bx - ax, by - ay
    length2 = dx * dx + dy * dy
    t = 0.0 if length2 == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length2))
    q = (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)
    return math.hypot(px - (ax + dx * t), py - (ay + dy * t)), t, q


# --- Overpass ---------------------------------------------------------------

CACHE = Path(__file__).parent / ".cache"
CACHE_SECONDS = 24 * 3600


class Unavailable(Exception):
    pass


def overpass(query, rounds=4):
    # Odgovori se čuvaju dan dana, pa prekinuta gradnja nastavlja gdje je stala.
    cached = CACHE / (hashlib.sha256(query.encode("utf-8")).hexdigest() + ".json")
    if cached.exists() and time.time() - cached.stat().st_mtime < CACHE_SECONDS:
        return json.loads(cached.read_text("utf-8"))
    last = None
    for attempt in range(rounds):
        for url in ENDPOINTS:
            try:
                body = urllib.parse.urlencode({"data": query}).encode()
                req = urllib.request.Request(url, data=body, headers={"User-Agent": USER_AGENT})
                with urllib.request.urlopen(req, timeout=180) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                if "runtime error" in data.get("remark", ""):
                    raise RuntimeError(data["remark"])
                # Ispravan poslužitelj ide na početak reda za sljedeće upite.
                ENDPOINTS.remove(url)
                ENDPOINTS.insert(0, url)
                CACHE.mkdir(exist_ok=True)
                cached.write_text(json.dumps(data), "utf-8")
                return data
            except Exception as exc:  # poslužitelji su često preopterećeni
                last = exc
                print(f"  {url}: {exc}", file=sys.stderr, flush=True)
        if attempt + 1 < rounds:
            time.sleep(20 * (attempt + 1))
    raise Unavailable(f"Overpass nedostupan: {last}")


def fetch_cameras(country):
    data = overpass(f"""[out:json][timeout:170];
area["ISO3166-1"="{country}"][admin_level=2]->.a;
node["highway"="speed_camera"](area.a)->.cam;
.cam out body;
rel(bn.cam)["type"="enforcement"]->.r;
.r out body;
node(r.r);
out skel;""")
    elements = data["elements"]
    cameras = {e["id"]: e for e in elements
               if e["type"] == "node" and e.get("tags", {}).get("highway") == "speed_camera"}
    nodes = {e["id"]: (e["lat"], e["lon"]) for e in elements if e["type"] == "node"}
    relations = {}
    for rel in (e for e in elements if e["type"] == "relation"):
        members = rel.get("members", [])
        sources = [nodes[m["ref"]] for m in members if m["role"] == "from" and m["ref"] in nodes]
        for m in members:
            if m["role"] == "device" and m["ref"] in cameras:
                entry = relations.setdefault(m["ref"], {"from": [], "kinds": set()})
                entry["from"] += sources
                entry["kinds"].add(rel.get("tags", {}).get("enforcement", ""))
    return cameras, relations


def fetch_roads(cameras):
    ways = {}
    ordered = sorted(cameras, key=lambda c: (round(c["lat"], 1), c["lon"]))
    pending = [ordered[i:i + BATCH] for i in range(0, len(ordered), BATCH)]
    done = 0
    while pending:
        batch = pending.pop(0)
        ids = ",".join(str(c["id"]) for c in batch)
        try:
            data = overpass(f"""[out:json][timeout:170];
node(id:{ids})->.cam;
way(around.cam:{ROAD_RADIUS_M})["highway"~"{HIGHWAY_RE}"];
out body geom;""", rounds=2 if len(batch) > 5 else 6)
        except Unavailable:
            if len(batch) <= 5:
                raise
            # prevelik upit za opterećen poslužitelj: pola po pola
            half = len(batch) // 2
            pending[:0] = [batch[:half], batch[half:]]
            continue
        for w in data["elements"]:
            if w["type"] == "way" and "geometry" in w:
                ways[w["id"]] = {
                    "nodes": w["nodes"],
                    "pts": [(g["lat"], g["lon"]) for g in w["geometry"]],
                    "tags": w.get("tags", {}),
                }
        done += len(batch)
        print(f"  ceste: {done}/{len(ordered)} kamera, {len(ways)} cesta", flush=True)
        time.sleep(1)
    return ways


# --- Geometrija cesta -------------------------------------------------------

def allowed_directions(tags):
    """+1 = vožnja redoslijedom točaka, -1 = obrnuto."""
    oneway = tags.get("oneway", "")
    if oneway in ("yes", "1", "true"):
        return [1]
    if oneway == "-1":
        return [-1]
    if tags.get("junction") in ("roundabout", "circular") or tags.get("highway") == "motorway":
        return [1] if oneway != "no" else [1, -1]
    return [1, -1]


class Roads:
    def __init__(self, ways):
        self.ways = ways
        self.at_node = {}
        for wid, w in ways.items():
            for i, nid in enumerate(w["nodes"]):
                self.at_node.setdefault(nid, []).append((wid, i))
        self.grid = {}
        for wid, w in ways.items():
            for i in range(len(w["pts"]) - 1):
                a, b = w["pts"][i], w["pts"][i + 1]
                for gx in range(int(min(a[0], b[0]) * 500), int(max(a[0], b[0]) * 500) + 1):
                    for gy in range(int(min(a[1], b[1]) * 500), int(max(a[1], b[1]) * 500) + 1):
                        self.grid.setdefault((gx, gy), []).append((wid, i))

    def snap(self, camera):
        """Ceste na kojima kamera mjeri: lista (way, segment, točka)."""
        p = (camera["lat"], camera["lon"])
        on_road = self.at_node.get(camera["id"])
        if on_road:
            found = [(0.0, wid, min(i, len(self.ways[wid]["pts"]) - 2), p) for wid, i in on_road]
        else:
            best = {}
            gx, gy = int(p[0] * 500), int(p[1] * 500)
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for wid, i in self.grid.get((gx + dx, gy + dy), []):
                        pts = self.ways[wid]["pts"]
                        d, _, q = project(p, pts[i], pts[i + 1])
                        if d <= SNAP_M and (wid not in best or d < best[wid][0]):
                            best[wid] = (d, wid, i, q)
            if not best:
                return []
            nearest = min(v[0] for v in best.values())
            found = [v for v in best.values() if v[0] <= nearest + SNAP_SPREAD_M]
        top = max(RANK.get(self.ways[f[1]]["tags"].get("highway"), 0) for f in found)
        return [(wid, i, q) for _, wid, i, q in found
                if RANK.get(self.ways[wid]["tags"].get("highway"), 0) >= top - 1]

    def upstream(self, wid, seg, point, travel):
        """Točke od kamere unatrag (suprotno smjeru vožnje) do CORRIDOR_M."""
        path, total = [point], 0.0
        visited = {wid}
        index = seg if travel == 1 else seg + 1
        way = self.ways[wid]
        while total < CORRIDOR_M:
            if 0 <= index < len(way["pts"]):
                nxt = way["pts"][index]
                step = dist(path[-1], nxt)
                if step > 0.5:
                    path.append(nxt)
                    total += step
                at_end = index == 0 if travel == 1 else index == len(way["pts"]) - 1
                if not at_end:
                    index -= travel
                    continue
            node = way["nodes"][max(0, min(index, len(way["nodes"]) - 1))]
            nxt_way = self._previous_way(node, way, visited, path)
            if nxt_way is None:
                break
            wid, i, travel = nxt_way
            visited.add(wid)
            way = self.ways[wid]
            index = i - travel
        return path

    def _previous_way(self, node, current, visited, path):
        if len(path) < 2:
            return None
        heading_back = bearing(path[-2], path[-1])
        best = None
        for wid, i in self.at_node.get(node, []):
            if wid in visited:
                continue
            way = self.ways[wid]
            for travel in allowed_directions(way["tags"]):
                j = i - travel  # točka s koje se dolazi u spoj
                if not 0 <= j < len(way["pts"]):
                    continue
                turn = angle_diff(bearing(way["pts"][i], way["pts"][j]), heading_back)
                if turn > MAX_TURN_DEG:
                    continue
                score = turn
                for key in ("name", "ref"):
                    if current["tags"].get(key) and current["tags"].get(key) == way["tags"].get(key):
                        score -= 20
                score += 8 * abs(RANK.get(current["tags"].get("highway"), 0)
                                 - RANK.get(way["tags"].get("highway"), 0))
                if best is None or score < best[0]:
                    best = (score, wid, i, travel)
        return None if best is None else best[1:]


def simplify(points, tolerance):
    if len(points) < 3:
        return points
    worst, index = 0.0, 0
    for i in range(1, len(points) - 1):
        d, _, _ = project(points[i], points[0], points[-1])
        if d > worst:
            worst, index = d, i
    if worst <= tolerance:
        return [points[0], points[-1]]
    return simplify(points[:index + 1], tolerance)[:-1] + simplify(points[index:], tolerance)


def travel_bearing(approach):
    """Smjer vožnje na zadnjih ~60 m prije kamere (approach ide prema kameri)."""
    end = approach[-1]
    for p in reversed(approach[:-1]):
        if dist(p, end) >= 40:
            return bearing(p, end)
    return bearing(approach[0], end)


def parse_speed(value):
    if not value:
        return None
    zones = {"HR:urban": 50, "HR:rural": 90, "HR:trunk": 110, "HR:motorway": 130}
    if value in zones:
        return zones[value]
    match = re.match(r"\s*(\d+)", value)
    return int(match.group(1)) if match else None


def build_camera(camera, relation, roads):
    tags = camera.get("tags", {})
    snapped = roads.snap(camera)
    approaches, street, way_speed = [], "", None
    for wid, seg, point in snapped:
        way = roads.ways[wid]
        street = street or way["tags"].get("name") or way["tags"].get("ref", "")
        way_speed = way_speed or parse_speed(way["tags"].get("maxspeed"))
        directions = allowed_directions(way["tags"])
        tag = tags.get("direction", "")
        if len(directions) == 2 and tag in ("forward", "backward"):
            directions = [1 if tag == "forward" else -1]
        for travel in directions:
            path = roads.upstream(wid, seg, point, travel)
            if len(path) < 2:
                continue
            approach = simplify(path[::-1], SIMPLIFY_M)
            if sum(dist(a, b) for a, b in zip(approach, approach[1:])) < 60:
                continue
            approaches.append(approach)

    # enforcement relacija jednoznačno kaže otkud dolazi nadzirani promet
    if relation and relation["from"] and approaches:
        here = (camera["lat"], camera["lon"])
        wanted = [bearing(src, here) for src in relation["from"] if dist(src, here) > 5]
        kept = [a for a in approaches
                if any(angle_diff(travel_bearing(a), w) <= 60 for w in wanted)]
        approaches = kept or approaches

    unique = []
    for a in approaches:
        if not any(angle_diff(travel_bearing(a), travel_bearing(b)) < 20
                   and dist(a[0], b[0]) < 30 and dist(a[-1], b[-1]) < 30 for b in unique):
            unique.append(a)

    bearings = {round(travel_bearing(a)) % 360 for a in unique}
    kinds = relation["kinds"] if relation else set()
    camera_type = "FIXED_SPEED_CAMERA"
    if "traffic_signals" in kinds:
        camera_type = "RED_LIGHT_CAMERA"
    elif "average_speed" in kinds:
        camera_type = "AVERAGE_SPEED_CHECK"
    return {
        "id": str(camera["id"]),
        "latitude": round(camera["lat"], 6),
        "longitude": round(camera["lon"], 6),
        "type": camera_type,
        "speedLimit": parse_speed(tags.get("maxspeed")) or way_speed or 0,
        # jedan smjer: azimut vožnje (0 znači "oba/nepoznato", pa se sjever piše kao 360)
        "direction": (next(iter(bearings)) or 360) if len(bearings) == 1 else 0,
        "street": street,
        "city": "",
        "description": tags.get("name") or tags.get("description") or "Kamera (OSM)",
        "approaches": "|".join(";".join(f"{p[0]:.5f},{p[1]:.5f}" for p in a) for a in unique),
    }


def apply_overrides(cameras, overrides):
    by_id = {c["id"]: c for c in cameras}
    for cid in overrides.get("ukloni", []):
        by_id.pop(str(cid), None)
    for cid, change in overrides.get("izmijeni", {}).items():
        camera = by_id.get(str(cid))
        if not camera:
            continue
        change = dict(change)
        only = change.pop("samoSmjer", None)
        camera.update(change)
        if only is not None and camera["approaches"]:
            kept = []
            for text in camera["approaches"].split("|"):
                pts = [tuple(map(float, p.split(","))) for p in text.split(";")]
                if angle_diff(travel_bearing(pts), only) <= 60:
                    kept.append(text)
            camera["approaches"] = "|".join(kept)
            camera["direction"] = only % 360 or 360
    for extra in overrides.get("dodaj", []):
        camera = {"type": "FIXED_SPEED_CAMERA", "speedLimit": 0, "direction": 0, "street": "",
                  "city": "", "description": "Ručno dodana kamera", "approaches": ""}
        camera.update(extra)
        by_id[str(camera["id"])] = camera
    return sorted(by_id.values(), key=lambda c: c["id"])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(Path(__file__).parent))
    args = parser.parse_args()
    out = Path(args.out)

    raw, relations = {}, {}
    for country in COUNTRIES:
        cameras, rels = fetch_cameras(country)
        print(f"{country}: {len(cameras)} kamera, {len(rels)} s enforcement relacijom", flush=True)
        raw.update(cameras)
        relations.update(rels)
    roads = Roads(fetch_roads(list(raw.values())))
    cameras = [build_camera(c, relations.get(cid), roads) for cid, c in raw.items()]

    overrides_file = out / "ispravci.json"
    overrides = json.loads(overrides_file.read_text("utf-8")) if overrides_file.exists() else {}
    cameras = apply_overrides(cameras, overrides)

    body = json.dumps(cameras, ensure_ascii=False, separators=(",", ":"))
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    manifest_file = out / "manifest.json"
    old = json.loads(manifest_file.read_text("utf-8")) if manifest_file.exists() else {}
    if old.get("count") and len(cameras) < 0.9 * old["count"]:
        raise SystemExit(f"Odbijeno: broj kamera pao s {old['count']} na {len(cameras)}")
    if old.get("sha256") == digest:
        print("Bez promjena.")
        return

    with_corridor = sum(1 for c in cameras if c["approaches"])
    one_way = sum(1 for c in cameras if c["direction"])
    (out / "cameras.json").write_text(body, "utf-8", newline="\n")
    manifest = {
        "schema": 1,
        "version": int(datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d%H")),
        "count": len(cameras),
        "withCorridor": with_corridor,
        "oneDirection": one_way,
        "sha256": digest,
        "removed": [str(i) for i in overrides.get("ukloni", [])],
        "attribution": "(c) OpenStreetMap contributors, ODbL",
    }
    manifest_file.write_text(json.dumps(manifest, indent=2) + "\n", "utf-8", newline="\n")
    print(f"Zapisano {len(cameras)} kamera ({with_corridor} s koridorom, {one_way} jednosmjernih).")


if __name__ == "__main__":
    main()
