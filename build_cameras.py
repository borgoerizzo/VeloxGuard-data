#!/usr/bin/env python3
"""Gradi bazu kamera s "koridorima prilaza" iz OpenStreetMap podataka.

Za svaku kameru i svaki smjer koji nadzire izračuna se linija ceste kojom se do nje
dolazi (zadnjih ~800 m). Aplikacija upozorava samo ako vozite po toj liniji.

Ulaz je izvadak karte s https://download.geofabrik.de (treba: pip install osmium).
Pokretanje: python build_cameras.py croatia-latest.osm.pbf
Podaci: (c) OpenStreetMap contributors, ODbL.
"""
import argparse
import collections
import datetime
import hashlib
import json
import math
import re
import sys
from pathlib import Path

CORRIDOR_M = 800          # duljina koridora uzvodno od kamere
SNAP_M = 35               # kamera uz cestu: najveći odmak od linije ceste
SNAP_SPREAD_M = 12        # uz najbližu cestu uzmi i one do ovoliko dalje (dvije kolničke trake)
MAX_TURN_DEG = 70         # veći lom na spoju znači da cesta ne ide tuda
SIMPLIFY_M = 4
CELL = 0.01               # ćelija mreže za odabir cesta oko kamera (~1 km)

RANK = {"motorway": 7, "trunk": 6, "primary": 5, "secondary": 4, "tertiary": 3,
        "unclassified": 2, "residential": 2, "living_street": 1,
        "motorway_link": 6, "trunk_link": 5, "primary_link": 4,
        "secondary_link": 3, "tertiary_link": 2}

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


# --- Čitanje izvatka karte ----------------------------------------------------

def read_extract(path):
    """Kamere, enforcement relacije i ceste oko kamera iz .osm.pbf datoteke."""
    import osmium

    cameras = {}
    nodes = osmium.FileProcessor(path, osmium.osm.NODE)         .with_filter(osmium.filter.TagFilter(("highway", "speed_camera")))
    for n in nodes:
        cameras[n.id] = {"id": n.id, "lat": n.location.lat, "lon": n.location.lon,
                         "tags": {t.k: t.v for t in n.tags}}

    found = []
    rels = osmium.FileProcessor(path, osmium.osm.RELATION)         .with_filter(osmium.filter.TagFilter(("type", "enforcement")))
    for r in rels:
        members = [(m.type, m.ref, m.role) for m in r.members]
        devices = [ref for kind, ref, role in members
                   if kind == "n" and role == "device" and ref in cameras]
        if devices:
            sources = [ref for kind, ref, role in members if kind == "n" and role == "from"]
            found.append((devices, sources, r.tags.get("enforcement", "")))

    wanted = {ref for _, sources, _ in found for ref in sources}
    positions = {}
    if wanted:
        for n in osmium.FileProcessor(path, osmium.osm.NODE)                 .with_filter(osmium.filter.IdFilter(wanted)):
            positions[n.id] = (n.location.lat, n.location.lon)

    relations = {}
    for devices, sources, kind in found:
        for device in devices:
            entry = relations.setdefault(device, {"from": [], "kinds": set()})
            entry["from"] += [positions[ref] for ref in sources if ref in positions]
            entry["kinds"].add(kind)

    near = set()
    for c in cameras.values():
        x, y = int(c["lat"] // CELL), int(c["lon"] // CELL)
        near.update((x + dx, y + dy) for dx in (-1, 0, 1) for dy in (-2, -1, 0, 1, 2))

    ways = {}
    roads = osmium.FileProcessor(path, osmium.osm.NODE | osmium.osm.WAY)         .with_locations()         .with_filter(osmium.filter.EntityFilter(osmium.osm.WAY))         .with_filter(osmium.filter.KeyFilter("highway"))
    for w in roads:
        if w.tags.get("highway") not in RANK:
            continue
        points = [(n.ref, n.location.lat, n.location.lon) for n in w.nodes if n.location.valid()]
        if len(points) < 2:
            continue
        if not any((int(lat // CELL), int(lon // CELL)) in near for _, lat, lon in points):
            continue
        ways[w.id] = {"nodes": [p[0] for p in points],
                      "pts": [(p[1], p[2]) for p in points],
                      "tags": {t.k: t.v for t in w.tags}}
    return cameras, relations, ways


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

    def along(self, camera, wanted, min_rank, radius=60):
        """Najbliža cesta uz kameru kojom se smije voziti u smjeru `wanted`."""
        p = (camera["lat"], camera["lon"])
        gx, gy = int(p[0] * 500), int(p[1] * 500)
        best = None
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for wid, i in self.grid.get((gx + dx, gy + dy), []):
                    way = self.ways[wid]
                    if RANK.get(way["tags"].get("highway"), 0) < min_rank:
                        continue
                    a, b = way["pts"][i], way["pts"][i + 1]
                    d, _, q = project(p, a, b)
                    if d > radius or (best and d >= best[0]):
                        continue
                    for travel in allowed_directions(way["tags"]):
                        heading = bearing(a, b) if travel == 1 else bearing(b, a)
                        if angle_diff(heading, wanted) <= 45:
                            best = (d, wid, i, q, travel)
        return None if best is None else best[1:]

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

    def add(wid, seg, point, travel):
        path = roads.upstream(wid, seg, point, travel)
        if len(path) < 2:
            return
        approach = simplify(path[::-1], SIMPLIFY_M)
        if sum(dist(a, b) for a, b in zip(approach, approach[1:])) >= 60:
            approaches.append(approach)

    for wid, seg, point in snapped:
        way = roads.ways[wid]
        street = street or way["tags"].get("name") or way["tags"].get("ref", "")
        way_speed = way_speed or parse_speed(way["tags"].get("maxspeed"))
        directions = allowed_directions(way["tags"])
        tag = tags.get("direction", "")
        if len(directions) == 2 and tag in ("forward", "backward"):
            directions = [1 if tag == "forward" else -1]
        for travel in directions:
            add(wid, seg, point, travel)

    # enforcement relacija jednoznačno kaže otkud dolazi nadzirani promet
    if relation and relation["from"]:
        here = (camera["lat"], camera["lon"])
        wanted = [bearing(src, here) for src in relation["from"] if dist(src, here) > 5]
        # smjer iz relacije bez linije: obično druga kolnička traka, malo dalje od kamere
        min_rank = max((RANK.get(roads.ways[f[0]]["tags"].get("highway"), 0)
                        for f in snapped), default=1) - 1
        for w in wanted:
            if not any(angle_diff(travel_bearing(a), w) <= 60 for a in approaches):
                found = roads.along(camera, w, min_rank)
                if found:
                    add(*found)
        kept = [a for a in approaches
                if any(angle_diff(travel_bearing(a), w) <= 60 for w in wanted)]
        approaches[:] = kept or approaches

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


def report_directions(raw, relations, cameras):
    """Koliko enforcement relacije stvarno sužavaju smjer (dijagnostika u logu)."""
    stats = collections.Counter()
    examples = []
    for camera in cameras:
        cid = int(camera["id"])
        relation = relations.get(cid)
        if not relation:
            continue
        here = (raw[cid]["lat"], raw[cid]["lon"])
        wanted = [round(bearing(src, here)) for src in relation["from"] if dist(src, here) > 5]
        count = len(camera["approaches"].split("|")) if camera["approaches"] else 0
        if not relation["from"]:
            stats["bez from"] += 1
        elif not wanted:
            stats["from na samoj kameri"] += 1
        else:
            spread = max(angle_diff(a, b) for a in wanted for b in wanted)
            stats[f"{'oba smjera' if spread > 120 else 'jedan smjer'} u relaciji, {count} prilaza"] += 1
            if spread <= 120 and count > 1 and len(examples) < 8:
                far = [round(dist(src, here)) for src in relation["from"]]
                examples.append(f"  {cid}: from {wanted} na {far} m, prilazi " + str(
                    [round(travel_bearing([tuple(map(float, p.split(','))) for p in a.split(';')]))
                     for a in camera["approaches"].split("|")]))
    print("Relacije:", dict(stats))
    for example in examples:
        print(example)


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
    parser.add_argument("extracts", nargs="+", help=".osm.pbf izvaci")
    parser.add_argument("--out", default=str(Path(__file__).parent))
    args = parser.parse_args()
    out = Path(args.out)

    raw, relations, ways = {}, {}, {}
    for extract in args.extracts:
        found, rels, roads_here = read_extract(extract)
        print(f"{extract}: {len(found)} kamera, {len(rels)} s enforcement relacijom, "
              f"{len(roads_here)} cesta u blizini", flush=True)
        raw.update(found)
        relations.update(rels)
        ways.update(roads_here)
    roads = Roads(ways)
    cameras = [build_camera(c, relations.get(cid), roads) for cid, c in raw.items()]
    report_directions(raw, relations, cameras)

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
        # uvijek veća od prethodne, i kad se gradi dvaput u istom satu
        "version": max(int(datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d%H")),
                       old.get("version", 0) + 1),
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
