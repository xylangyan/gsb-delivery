"""Read-back and layout audits for offline MBTiles archives.

The checks deliberately use two independent paths:

* the ``spec`` produced by :mod:`mbutil.offline_fixture` is calculated from
  design tables without touching SQLite;
* the read-back path opens the archive read-only, resolves ancestor fallback,
  composes tiles through the local renderer, and samples the rendered bytes.

Reports include the exact image bodies read, so a viewport that touches only
a few points cannot silently load unrelated images from a multi-hundred
megabyte archive.
"""

import hashlib
import json
import os
import resource
import sqlite3

from . import offline
from . import offline_fixture
from . import png

LIMIT_BYTES = 80 * 1024 * 1024
MAX_VIEWPORT_TILES = 4 * 4


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(1 << 20)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def peak_rss():
    value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # Linux reports KiB; macOS and the BSDs report bytes.
    import sys
    if sys.platform.startswith("linux"):
        value *= 1024
    return value


def _same(probe, expected):
    return {
        "rgba_equal": list(probe["rgba"][:3]) == list(expected["rgba"][:3]),
        "status_equal": probe["grid_status"] == expected["status"],
        "key_equal": probe["grid_key"] == expected["key"],
        "image_equal": probe["image_key"] == expected["image"],
        "image_zoom_equal": probe["image_zoom"] == expected["image_zoom"],
        "src_equal": [probe["src_x"], probe["src_y"]] == expected["src"],
    }


def _probe_record(key, probe, expected, viewport_verified):
    checks = _same(probe, expected)
    if expected.get("value") is not None:
        checks["value_equal"] = probe.get("grid_value") == expected["value"]
    return {
        "id": key,
        "zoom": probe["zoom"],
        "tile": [probe["column"], probe["row"]],
        "pixel": [probe["px"], probe["py"]],
        "rgba": list(probe["rgba"][:3]),
        "status": probe["grid_status"],
        "key": probe["grid_key"],
        "value": probe.get("grid_value"),
        "grid_present": probe["grid_present"],
        "image": probe["image_key"],
        "image_zoom": probe["image_zoom"],
        "image_column": probe["image_column"],
        "image_row": probe["image_row"],
        "src": [probe["src_x"], probe["src_y"]],
        "src_rect": probe["src_rect"],
        "checks": checks,
        "viewport_verified": viewport_verified,
        "pass": all(checks.values()),
    }


MAX_ZOOM = 8


def world_pixel(zoom, tile_x, tile_y, px, py):
    """Integer world-pixel coordinate on a fixed max-zoom grid."""
    scale = 1 << (MAX_ZOOM - zoom)
    return ((tile_x * offline.TILE_SIZE + px) * scale,
            (tile_y * offline.TILE_SIZE + py) * scale)


def _intended_cross_zoom_pairs(records):
    """Pairs of clicks that must agree because they share one parent crop.

    Only fallback clicks are compared (a native child is allowed its own
    image and grid).  Both clicks must resolve, by design, to the same
    ancestor tile and image; then their color and hit at the same world
    point must match, even though they are in different zooms.
    """
    pairs = []
    points = {}
    for key, record in records.items():
        expected = record["expected"]
        probe = record["probe"]
        if expected.get("status") == "missing-image":
            continue
        point = world_pixel(probe["zoom"], probe["tile"][0], probe["tile"][1],
                            probe["pixel"][0], probe["pixel"][1])
        points.setdefault(point, []).append((key, expected, probe))
    for point, entries in sorted(points.items()):
        for a in range(len(entries)):
            for b in range(a + 1, len(entries)):
                key_a, exp_a, probe_a = entries[a]
                key_b, exp_b, probe_b = entries[b]
                if probe_a["zoom"] == probe_b["zoom"]:
                    continue
                if (exp_a["image"], exp_a["grid"]) != (exp_b["image"], exp_b["grid"]):
                    continue
                if tuple(exp_a["src"]) != tuple(exp_b["src"]):
                    continue
                pairs.append((point, key_a, key_b))
    return pairs


def _cross_zoom_check(records, pairs):
    conflicts = []
    for point, key_a, key_b in pairs:
        a = records[key_a]
        b = records[key_b]
        pa = a["actual"]
        pb = b["actual"]
        fields = {}
        if tuple(pa["rgba"][:3]) != tuple(pb["rgba"][:3]):
            fields["rgba"] = [list(pa["rgba"][:3]), list(pb["rgba"][:3])]
        if pa["grid_status"] != pb["grid_status"]:
            fields["status"] = [pa["grid_status"], pb["grid_status"]]
        if pa["grid_key"] != pb["grid_key"]:
            fields["key"] = [pa["grid_key"], pb["grid_key"]]
        if pa["image_key"] != pb["image_key"]:
            fields["image"] = [pa["image_key"], pb["image_key"]]
        if (pa["src_x"], pa["src_y"]) != (pb["src_x"], pb["src_y"]):
            fields["source_pixel"] = [[pa["src_x"], pa["src_y"]],
                                      [pb["src_x"], pb["src_y"]]]
        if fields:
            conflicts.append({
                "world_pixel": list(point),
                "fields": fields,
                "clicks": [
                    _click_detail(key_a, a),
                    _click_detail(key_b, b),
                ],
            })
    return {
        "pair_count": len(pairs),
        "conflicts": conflicts,
        "pass": not conflicts,
    }


def describe_conflicts(records_spec, records_actual):
    """Return human-readable per-click discrepancies with coordinates."""
    expected = {e["id"]: e["expected"] for e in records_spec}
    conflicts = []
    for probe in records_actual["probes"]:
        exp = expected[probe["id"]]
        fields = {}
        if probe["rgba"] != list(exp["rgba"]):
            fields["rgba"] = {"read": probe["rgba"], "expected": list(exp["rgba"])}
        if probe["status"] != exp["status"]:
            fields["status"] = {"read": probe["status"], "expected": exp["status"]}
        if probe["key"] != exp["key"]:
            fields["key"] = {"read": probe["key"], "expected": exp["key"]}
        if [probe["src"][0], probe["src"][1]] != list(exp["src"]) and "src" in exp:
            fields["src"] = {"read": probe["src"], "expected": list(exp["src"])}
        if fields:
            conflicts.append({
                "id": probe["id"], "zoom": probe["zoom"],
                "tile": probe["tile"], "pixel": probe["pixel"],
                "fields": fields,
            })
    return conflicts


def _click_detail(key, record):
    probe = record["probe"]
    actual = record["actual"]
    return {
        "id": key,
        "zoom": probe["zoom"],
        "tile": list(probe["tile"]),
        "pixel": list(probe["pixel"]),
        "screen": list(actual["screen"]),
        "rgba": list(actual["rgba"][:3]),
        "status": actual["grid_status"],
        "key": actual["grid_key"],
        "image": actual["image_key"],
        "image_zoom": actual["image_zoom"],
        "src": [actual["src_x"], actual["src_y"]],
    }


def _group_probes(records):
    """Cluster probes by the image body that painted them.

    Native tiles are always compared across the whole block, because two
    tiles sharing a body but sampling it at different points are still a
    legitimate case.  A fallback crop and a native tile that share a body
    are kept in separate clusters on purpose: chasing an ancestor is what
    makes the click legal, and mixing them would report a false conflict.
    """
    buckets = {}
    for key, record in records.items():
        expected = record["expected"]
        if expected.get("status") == "missing-image":
            continue
        native = expected["image_zoom"] == record["probe"]["zoom"]
        bucket_key = (record["probe"]["zoom"], expected["image"],
                      expected["image_zoom"], "native" if native else "fallback")
        buckets.setdefault(bucket_key, []).append(key)

    groups = []
    for bucket_key, keys in sorted(buckets.items()):
        order = sorted(keys, key=lambda k: tuple(records[k]["probe"]["tile"]))
        current = []
        columns = []
        rows = []
        for key in order:
            tile = records[key]["probe"]["tile"]
            candidate_columns = sorted(set(columns + [tile[0]]))
            candidate_rows = sorted(set(rows + [tile[1]]))
            span = ((candidate_columns[-1] - candidate_columns[0] + 1)
                    * (candidate_rows[-1] - candidate_rows[0] + 1))
            if current and span > MAX_VIEWPORT_TILES:
                groups.append((bucket_key, current))
                current, columns, rows = [], [], []
                candidate_columns = [tile[0]]
                candidate_rows = [tile[1]]
            current.append(key)
            columns = sorted(set(candidate_columns))
            rows = sorted(set(candidate_rows))
        if current:
            groups.append((bucket_key, current))
    return groups


def grid_state_table(archive_path):
    """Classify every map row as hit grid, blank grid, or no grid."""
    with offline.Archive(archive_path) as archive:
        rows = archive.connection.execute(
            "SELECT zoom_level, tile_column, tile_row, grid_id FROM map").fetchall()
        states = []
        for z, x, tms, gid in rows:
            y = (1 << z) - 1 - tms
            if gid is None:
                states.append({"zoom": z, "tile": [x, y], "state": "no-grid"})
                continue
            keys = archive.grid_keys(gid)
            states.append({"zoom": z, "tile": [x, y],
                           "state": "blank-grid" if not keys else "hit-grid"})
        return states


def readback(archive_path, probes):
    """Sample every spec probe, plus shared multi-tile viewports."""
    with offline.Archive(archive_path) as archive:
        resolver = offline.Resolver(archive)
        records = {}
        for entry in probes:
            probe = {
                "id": entry["id"],
                "zoom": entry["zoom"],
                "tile": entry["tile"],
                "pixel": entry["pixel"],
            }
            result = resolver.probe(probe["zoom"], probe["tile"][0],
                                    probe["tile"][1],
                                    probe["pixel"][0], probe["pixel"][1])
            records[probe["id"]] = {
                "probe": probe,
                "expected": entry["expected"],
                "result": result,
                "actual": result,
            }

        groups = _group_probes(records)
        group_reports = []
        viewport_verified = set()
        for (zoom, image_key, image_zoom, kind), ids in sorted(groups):
            tile_list = [(records[i]["probe"]["tile"][0],
                          records[i]["probe"]["tile"][1]) for i in ids]
            columns = sorted(set(t[0] for t in tile_list))
            rows = sorted(set(t[1] for t in tile_list))
            block_columns = list(range(columns[0], columns[-1] + 1))
            block_rows = list(range(rows[0], rows[-1] + 1))
            viewport = resolver.viewport(zoom, block_columns, block_rows)
            samples = []
            source_rects = {}
            for key in ids:
                record = records[key]
                probe = record["probe"]
                x = probe["tile"][0]
                y = probe["tile"][1]
                screen_x = (x - columns[0]) * offline.TILE_SIZE + probe["pixel"][0]
                screen_y = (y - rows[0]) * offline.TILE_SIZE + probe["pixel"][1]
                rgba, sampled = viewport.sample(screen_x, screen_y)
                direct = record["result"]
                viewport_verified.add(key)
                sampled["screen"] = [screen_x, screen_y]
                record["actual"] = sampled
                source_rects.setdefault((x, y), []).append(
                    (sampled["image_key"], sampled["src_rect"][0],
                     sampled["src_rect"][1], sampled["src_rect"][2]))
                samples.append({
                    "id": key,
                    "screen": [screen_x, screen_y],
                    "rendered_rgba": list(rgba[:3]),
                    "direct_rgba": list(direct["rgba"][:3]),
                    "same_bytes": tuple(rgba[:3]) == tuple(direct["rgba"][:3]),
                    "status": sampled["grid_status"],
                    "key": sampled["grid_key"],
                })

            conflicts = []
            for key in ids:
                record = records[key]
                actual = record["actual"]
                expected_tile = record["expected"]
                if [actual["src_rect"][0], actual["src_rect"][1], actual["src_rect"][2]] != expected_tile["src_rect"][:3]:
                    conflicts.append({
                        "id": key, "reason": "crop-misplaced",
                        "rect": actual["src_rect"], "expected_rect": expected_tile["src_rect"]})
                if actual["image_key"] != expected_tile["image"]:
                    conflicts.append({
                        "id": key, "reason": "wrong-image",
                        "actual": actual["image_key"], "expected": expected_tile["image"]})
            # Same parent tile: report every pair whose intended crops overlap,
            # regardless of whether either click individually matched its design.
            fallback_groups = {}
            for key in ids:
                record = records[key]
                exp = record["expected"]
                if exp["image_zoom"] == record["probe"]["zoom"]:
                    continue
                fallback_groups.setdefault((exp["image_zoom"], exp["image_column"],
                                            exp["image_row"]), []).append(key)
            for parent, keys in fallback_groups.items():
                for i in range(len(keys)):
                    for j in range(i + 1, len(keys)):
                        a = records[keys[i]]["actual"]["src_rect"]
                        b = records[keys[j]]["actual"]["src_rect"]
                        if _rects_overlap((a[0], a[1], a[2]), (b[0], b[1], b[2])) and tuple(a[:3]) != tuple(b[:3]):
                            conflicts.append({
                                "a": keys[i], "b": keys[j],
                                "reason": "shared-parent-overlap",
                                "a_rect": a, "b_rect": b,
                            })
            if kind == "fallback":
                seen = {}
                for tile, entries in source_rects.items():
                    expected_tile = next(
                        records[k]["expected"] for k in ids
                        if records[k]["probe"]["tile"] == list(tile))
                    image = entries[0][0]
                    rect = tuple(entries[0][1:])
                    expected_image = expected_tile["image"]
                    if image != expected_image:
                        conflicts.append({
                            "tile": list(tile), "reason": "wrong-image",
                            "expected": expected_image, "actual": image})
                        continue
                    expected_rect = (expected_tile["src_rect"][0],
                                     expected_tile["src_rect"][1],
                                     expected_tile["src_rect"][2])
                    if rect != expected_rect:
                        conflicts.append({
                            "tile": list(tile), "reason": "crop-misplaced",
                            "rect": list(rect),
                            "expected_rect": list(expected_rect)})
                    for other_tile, other in seen.items():
                        other_rect, other_image = other
                        other_expected = next(
                            records[k]["expected"] for k in ids
                            if records[k]["probe"]["tile"] == list(other_tile))
                        same_parent = (other_expected["image_zoom"],
                                       other_expected["image_column"],
                                       other_expected["image_row"]) == (
                            expected_tile["image_zoom"],
                            expected_tile["image_column"],
                            expected_tile["image_row"])
                        if (same_parent and tuple(tile) != tuple(other_tile)
                                and _rects_overlap(rect, other_rect)):
                            conflicts.append({
                                "tile": list(tile),
                                "other_tile": list(other_tile),
                                "reason": "overlapping-parent-crop",
                                "rect": list(rect),
                                "other_rect": list(other_rect),
                            })
                    seen[tile] = (rect, image)
            group_reports.append({
                "zoom": zoom,
                "image": image_key,
                "click_count": len(ids),
                "columns": columns,
                "rows": rows,
                "distinct_source_rects": sorted(set(entries[0][1:] for entries in source_rects.values())),
                "rendered_samples": samples,
                "conflicts": conflicts,
                "pass": not conflicts and all(s["same_bytes"] for s in samples),
            })

        results = []
        for key, record in sorted(records.items()):
            results.append(_probe_record(
                key, record["result"], record["expected"], key in viewport_verified))
        pairs = _intended_cross_zoom_pairs(
            {k: v for k, v in records.items() if "actual" in v})
        return {
            "probes": results,
            "groups": group_reports,
            "cross_zoom": _cross_zoom_check(records, pairs),
            "images_read": archive.images_read(),
            "stats": dict(archive.stats),
        }


def _rects_overlap(a, b):
    ax, ay, size = a
    bx, by, other = b
    return (ax < bx + other and bx < ax + size
            and ay < by + other and by < ay + size)


def _summary(probes):
    failed = [p for p in probes if not p["pass"]]
    return {
        "total": len(probes),
        "passed": len(probes) - len(failed),
        "failed": len(failed),
        "failures": failed,
    }


def layout_conflicts(groups):
    return [g for g in groups if g.get("conflicts")]


def archive_fingerprint(path):
    stat = os.stat(path)
    con = sqlite3.connect("file:%s?mode=ro" % path.replace("?", "%3f"), uri=True)
    try:
        page_size = con.execute("PRAGMA page_size").fetchone()[0]
        page_count = con.execute("PRAGMA page_count").fetchone()[0]
        journal = con.execute("PRAGMA journal_mode").fetchone()[0]
        images = con.execute(
            "SELECT count(*), coalesce(sum(length(tile_data)), 0) FROM images"
        ).fetchone()
        maps = con.execute("SELECT count(*) FROM map").fetchone()[0]
        grids = con.execute("SELECT count(*) FROM grid_utfgrid").fetchone()[0]
        metadata = {k: v for k, v in con.execute(
            "SELECT name, value FROM metadata")}
    finally:
        con.close()
    return {
        "sha256": sha256(path),
        "bytes": stat.st_size,
        "page_size": page_size,
        "page_count": page_count,
        "journal_mode": journal,
        "image_bodies": images[0],
        "image_body_bytes": images[1],
        "map_rows": maps,
        "grids": grids,
        "metadata": metadata,
    }


def dedup_report(path):
    con = sqlite3.connect("file:%s?mode=ro" % path.replace("?", "%3f"), uri=True)
    try:
        rows = con.execute(
            "SELECT zoom_level, tile_column, tile_row, tile_id FROM map "
            "ORDER BY zoom_level, tile_column, tile_row").fetchall()
        bodies = {}
        for tile_id, length in con.execute(
                "SELECT tile_id, length(tile_data) FROM images").fetchall():
            bodies[tile_id] = length
        distinct = len(bodies)
        total_rows = len(rows)
        saved = 0
        for _, _, _, tile_id in rows:
            saved += bodies.get(tile_id, 0)
        saved -= sum(bodies.values())
    finally:
        con.close()
    return {
        "map_rows": total_rows,
        "distinct_bodies": distinct,
        "body_bytes": sum(bodies.values()),
        "bytes_reused": saved,
        "rows_per_body": total_rows / float(distinct) if distinct else 0,
    }


def verify_sequence(deleted_path, probe_entries, expected_entries):
    """Click a shared parent area, zoom by zoom, and compare each click."""
    with offline.Archive(deleted_path) as archive:
        resolver = offline.Resolver(archive)
        expected = {e["id"]: e for e in expected_entries}
        records = []
        zooms = sorted(set(e["zoom"] for e in probe_entries))
        for zoom in zooms:
            entries = [e for e in probe_entries if e["zoom"] == zoom]
            tiles = [(e["tile"][0], e["tile"][1]) for e in entries]
            columns = sorted(set(t[0] for t in tiles))
            rows = sorted(set(t[1] for t in tiles))
            block_columns = list(range(columns[0], columns[-1] + 1))
            block_rows = list(range(rows[0], rows[-1] + 1))
            viewport = resolver.viewport(zoom, block_columns, block_rows)
            for entry in entries:
                screen_x = ((entry["tile"][0] - columns[0]) * offline.TILE_SIZE
                            + entry["pixel"][0])
                screen_y = ((entry["tile"][1] - rows[0]) * offline.TILE_SIZE
                            + entry["pixel"][1])
                rgba, probe = viewport.sample(screen_x, screen_y)
                exp = expected[entry["id"]].get("expected")
                if exp is None:
                    exp = expected[entry["id"]]
                checks = {
                    "rgba": list(rgba[:3]) == list(exp["rgba"]),
                    "status": probe["grid_status"] == exp["status"],
                    "key": probe["grid_key"] == exp["key"],
                    "image": probe["image_key"] == exp["image"],
                    "src": [probe["src_x"], probe["src_y"]] == exp["src"],
                }
                records.append({
                    "id": entry["id"],
                    "zoom": entry["zoom"],
                    "screen": [screen_x, screen_y],
                    "tile": entry["tile"],
                    "pixel": entry["pixel"],
                    "src_rect": probe["src_rect"],
                    "parent": [probe["image_key"], probe["image_zoom"],
                               probe["image_column"], probe["image_row"]],
                    "rgba": list(rgba[:3]),
                    "status": probe["grid_status"],
                    "key": probe["grid_key"],
                    "image": probe["image_key"],
                    "src": [probe["src_x"], probe["src_y"]],
                    "checks": checks,
                    "pass": all(checks.values()),
                })
        conflicts = []
        by_tile = {}
        for record in records:
            by_tile.setdefault((record["zoom"], tuple(record["tile"]), tuple(record["parent"]),
                                record["src_rect"][2]
                                if len(record["src_rect"]) > 2 else 0), []).append(record)
        # Clicks in the same zoom whose intended parent crop rectangles
        # overlap would paint the same parent region twice; independent
        # checks cannot see that, so report it explicitly.
        grouped = {}
        for record in records:
            grouped.setdefault((record["zoom"], tuple(record["parent"]),
                                record["src_rect"][2]
                                if len(record["src_rect"]) > 2 else 0), []).append(record)
        for (zoom, parent, size), entries in grouped.items():
            rects = {}
            for entry in entries:
                rect = tuple(entry["src_rect"][:3])
                for other in entries:
                    other_rect = tuple(other["src_rect"][:3])
                    if (entry["id"] != other["id"] and rect != other_rect
                            and _rects_overlap(rect, other_rect)):
                        conflicts.append({
                            "zoom": zoom,
                            "a": entry["id"], "b": other["id"],
                            "a_rect": list(rect), "b_rect": list(other_rect),
                        })
        return {
            "probes": records,
            "zooms": zooms,
            "conflicts": conflicts,
            "all_pass": all(r["pass"] for r in records) and not conflicts,
            "images_read": archive.images_read(),
        }


def render_to_png(archive_path, zoom, columns, rows):
    """Render a viewport with the local renderer and return PNG bytes."""
    with offline.Archive(archive_path) as archive:
        resolver = offline.Resolver(archive)
        width, height, canvas = resolver.render_viewport(zoom, columns, rows)
        return png.encode_rgba(width, height, canvas)


def verify_rendered(archive_path, probes):
    """Render each probe's tile locally and check the PNG bytes decode back."""
    results = []
    with offline.Archive(archive_path) as archive:
        resolver = offline.Resolver(archive)
        for entry in probes:
            zoom = entry["zoom"]
            tile = entry["tile"]
            px, py = entry["pixel"]
            tile_png = png.encode_rgba(
                offline.TILE_SIZE, offline.TILE_SIZE,
                resolver.render_tile(zoom, tile[0], tile[1]))
            raster = png.decode(tile_png)
            rgba = raster.pixel(px, py)
            probe = resolver.probe(zoom, tile[0], tile[1], px, py)
            results.append({
                "id": entry["id"],
                "rendered_rgba": list(rgba[:3]),
                "direct_rgba": list(probe["rgba"][:3]),
                "equal": tuple(rgba[:3]) == tuple(probe["rgba"][:3]),
            })
    return {
        "checks": results,
        "pass": all(r["equal"] for r in results),
    }


def parent_window(archive_path, zoom, tile, parent_pixels):
    """Return the 4x4 screen block around a shared-parent fallback click."""
    with offline.Archive(archive_path) as archive:
        resolver = offline.Resolver(archive)
        ref = resolver.resolve_tile(zoom, tile[0], tile[1])
        if ref.image_zoom == zoom:
            return None
        raster = resolver.image(ref.image_key)
        samples = []
        for px, py in parent_pixels:
            samples.append({
                "source_pixel": [px, py],
                "rgba": list(raster.pixel(px, py)[:3]),
                "image": ref.image_key,
            })
        return {
            "tile": list(tile),
            "image": ref.image_key,
            "source_rect": [ref.src_x, ref.src_y, ref.src_size, ref.src_size],
            "samples": samples,
        }


def bounded_viewport(archive_path, probe, zoom=2):
    """Read only a small viewport; report bodies and pages it touched."""
    with offline.Archive(archive_path) as archive:
        resolver = offline.Resolver(archive)
        columns = [probe["tile"][0] + dx for dx in range(-1, 2)]
        rows = [probe["tile"][1] + dy for dy in range(-1, 2)]
        viewport = resolver.viewport(zoom, columns, rows)
        x = (probe["tile"][0] - columns[0]) * offline.TILE_SIZE + probe["pixel"][0]
        y = (probe["tile"][1] - rows[0]) * offline.TILE_SIZE + probe["pixel"][1]
        rgba, sampled = viewport.sample(x, y)
        return {
            "window": {"columns": columns, "rows": rows},
            "rgba": list(rgba[:3]),
            "image": sampled["image_key"],
            "images_read": sorted(set(archive.images_read())),
            "stats": dict(archive.stats),
        }


def conflict_report(archive_path, spec, result):
    """Turn group conflicts into a precise pixel/click statement."""
    reports = []
    probes = {p["id"]: p for p in result["probes"]}
    for group in result["groups"]:
        for conflict in group.get("conflicts", []):
            entry = dict(conflict)
            if "a" in conflict and "b" in conflict:
                entry["clicks"] = [probes.get(conflict["a"]),
                                   probes.get(conflict["b"])]
            elif "id" in conflict:
                entry["click"] = probes.get(conflict["id"])
            reports.append({"zoom": group["zoom"], "image": group["image"],
                            "conflict": entry})
    return reports


def deletion_parent_audit(archive_path, zoom, parent_tiles):
    """Sample four child crops of one parent image and check position.

    ``parent_tiles`` is a list of dicts with tile/src_rect.  The same parent
    body is read once; each crop's pixel must come from its own quadrant.
    """
    results = []
    with offline.Archive(archive_path) as archive:
        resolver = offline.Resolver(archive)
        images = {}
        for item in parent_tiles:
            tile = item["tile"]
            ref = resolver.resolve_tile(zoom, tile[0], tile[1])
            images[ref.image_key] = True
            expected = item["src_rect"]
            actual = [ref.src_x, ref.src_y, ref.src_size, ref.src_size]
            results.append({
                "tile": tile,
                "image": ref.image_key,
                "expected_rect": expected,
                "actual_rect": actual,
                "equal": actual == expected,
            })
        overlap = []
        rects = [(r["tile"], r["actual_rect"]) for r in results]
        for i in range(len(rects)):
            for j in range(i + 1, len(rects)):
                a = rects[i][1]
                b = rects[j][1]
                if _rects_overlap((a[0], a[1], a[2]), (b[0], b[1], b[2])):
                    overlap.append({"a": rects[i][0], "b": rects[j][0]})
        return {
            "crops": results,
            "overlap": overlap,
            "pass": all(r["equal"] for r in results) and not overlap,
        }


def control_report(archive_path, spec):
    """Open a control archive and report intended vs actual clicks."""
    rows = readback(archive_path, spec["probes"])
    mismatches = describe_conflicts(spec["probes"], rows)
    crops = spec.get("controls", {}).get("cached_parent_crop", {})
    cached = None
    if crops:
        with offline.Archive(archive_path) as archive:
            resolver = offline.Resolver(archive)
            samples = []
            for tile, pixel in zip(crops["tiles"], crops["pixels"]):
                probe = resolver.probe(2, tile[0], tile[1],
                                       pixel[0], pixel[1])
                samples.append({"tile": tile, "pixel": pixel,
                                "rgba": list(probe["rgba"][:3]),
                                "source_pixel": [probe["src_x"], probe["src_y"]],
                                "key": probe["grid_key"]})
            cached = {
                "clicks": samples,
                "identical_bytes": len(set(tuple(s["rgba"]) for s in samples)) == 1,
                "source_pixels_differ": len(set(tuple(s["source_pixel"])
                                                 for s in samples)) == len(samples),
                "key_conflict": len(set(s["key"] for s in samples)) > 1,
            }
    return {
        "archive": archive_fingerprint(archive_path),
        "click_conflicts": len(mismatches),
        "details": mismatches,
        "cached_parent_probe": cached,
        "intended_summary": _summary(rows["probes"]),
    }


def sqlite_compatibility(path):
    """Prove the archive opens and answers classic MBTiles SQL queries."""
    con = sqlite3.connect("file:%s?mode=ro" % path.replace("?", "%3f"), uri=True)
    try:
        pragmas = {
            "page_size": con.execute("PRAGMA page_size").fetchone()[0],
            "journal_mode": con.execute("PRAGMA journal_mode").fetchone()[0],
        }
        counts = {
            "tiles_view": con.execute("SELECT count(*) FROM tiles").fetchone()[0],
            "grids_view": con.execute("SELECT count(*) FROM grids").fetchone()[0],
            "map": con.execute("SELECT count(*) FROM map").fetchone()[0],
        }
        metadata = con.execute("SELECT count(*) FROM metadata").fetchone()[0]
        joined = con.execute(
            "SELECT images.tile_data FROM map JOIN images "
            "ON images.tile_id = map.tile_id LIMIT 1").fetchone()
    finally:
        con.close()
    return {"pragmas": pragmas, "counts": counts,
            "metadata_rows": metadata, "joined_blob": joined is not None}


def check(archive_path, spec_path, include_deletion=None, include_patched=None):
    spec = json.load(open(spec_path))
    baseline = readback(archive_path, spec["probes"])
    result = {
        "archive": archive_fingerprint(archive_path),
        "dedup": dedup_report(archive_path),
        "readback": baseline,
        "readback_summary": _summary(baseline["probes"]),
        "probe_digest": hashlib.sha256(json.dumps(
            [{"id": p["id"], "rgba": p["rgba"], "status": p["status"],
             "key": p["key"], "image": p["image"], "src": p["src"]}
             for p in baseline["probes"]], sort_keys=True).encode("utf-8")
        ).hexdigest(),
        "grid_states": grid_state_table(archive_path),
        "sqlite": sqlite_compatibility(archive_path),
        "rendered": verify_rendered(archive_path, spec["probes"]),
        "layout_conflicts": layout_conflicts(baseline["groups"]),
        "memory": {"peak_rss_bytes": peak_rss(),
                   "limit_bytes": LIMIT_BYTES,
                   "within_limit": peak_rss() <= LIMIT_BYTES},
    }
    if include_deletion:
        deletion = spec.get("deletion")
        result["deletion"] = {
            "archive": archive_fingerprint(include_deletion),
            "sequence": verify_sequence(include_deletion,
                                        deletion["probes"],
                                        deletion["probes"]),
            "parent": deletion_parent_audit(
                include_deletion, 3,
                deletion.get("shared_parent", {}).get("tiles", [])),
            "full_readback": readback(include_deletion, [
                dict(p, expected=offline_fixture.expected_probe(
                    offline_fixture.deletion_scene(), p))
                for p in spec["probes"]]),
        }
    if include_patched:
        patched = spec.get("patched")
        patched_rows = readback(include_patched, patched["probes"])
        result["patched"] = {
            "archive": archive_fingerprint(include_patched),
            "readback": patched_rows,
            "readback_summary": _summary(patched_rows["probes"]),
            "regression": patch_regression(archive_path, include_patched, spec),
        }
    controls = spec.get("controls", {})
    if controls:
        result["controls"] = controls
    result["pass"] = (
        result["readback_summary"]["failed"] == 0
        and result["rendered"]["pass"]
        and not result["layout_conflicts"]
        and result["memory"]["within_limit"]
        and result["readback"]["cross_zoom"]["pass"]
        and (("deletion" not in result)
             or (result["deletion"]["sequence"]["all_pass"]
                 and result["deletion"]["parent"]["pass"]))
        and (("patched" not in result)
             or result["patched"]["regression"]["pass"]))
    return result


def patch_regression(baseline_archive, patched_archive, spec):
    """Confirm only the approved location changed and the old map is exact.

    Every baseline probe is re-sampled on the patched archive.  Its pixel,
    hit status, hit key, painted image and source pixel must be identical
    unless the click lies inside the one approved tile.
    """
    patched_spec = spec.get("patched", {})
    allowed = (patched_spec.get("zoom"), tuple(patched_spec.get("tile", [])))
    baseline = readback(baseline_archive, spec["probes"])
    current = readback(patched_archive, patched_spec["probes"])
    old = {(p["zoom"], p["tile"][0], p["tile"][1], p["pixel"][0],
            p["pixel"][1]): p for p in baseline["probes"]}
    differences = []
    for probe in current["probes"]:
        previous = old.get((probe["zoom"], probe["tile"][0], probe["tile"][1],
                            probe["pixel"][0], probe["pixel"][1]))
        if previous is None:
            continue
        inside = (probe["zoom"], tuple(probe["tile"])) == allowed
        same = (previous["rgba"] == probe["rgba"]
                and previous["status"] == probe["status"]
                and previous["key"] == probe["key"]
                and previous["image"] == probe["image"]
                and previous["src"] == probe["src"])
        if not same and not inside:
            differences.append({"id": probe["id"], "old": previous,
                                "new": probe})
    changed_inside = []
    for probe in current["probes"]:
        if (probe["zoom"], tuple(probe["tile"])) != allowed:
            continue
        previous = old.get((probe["zoom"], probe["tile"][0], probe["tile"][1],
                            probe["pixel"][0], probe["pixel"][1]))
        if previous is None:
            continue
        if (previous["rgba"] != probe["rgba"]
                or previous["status"] != probe["status"]
                or previous["key"] != probe["key"]
                or previous["image"] != probe["image"]
                or previous["src"] != probe["src"]):
            changed_inside.append(probe["id"])
    return {
        "allowed": list(allowed),
        "unapproved_differences": differences,
        "approved_tile_changed": changed_inside,
        "pass": not differences,
        "current_summary": _summary(current["probes"]),
        "current_cross_zoom": current["cross_zoom"],
        "images_read": current["images_read"],
    }


def compare_baseline(archive_path, spec_path, baseline_readback):
    """Re-sample a baseline archive and require byte-identical results."""
    current = readback(archive_path, json.load(open(spec_path))["probes"])
    old = {(p["zoom"], p["tile"][0], p["tile"][1], p["pixel"][0], p["pixel"][1]):
           p for p in baseline_readback["probes"]}
    differences = []
    for probe in current["probes"]:
        key = (probe["zoom"], probe["tile"][0], probe["tile"][1],
               probe["pixel"][0], probe["pixel"][1])
        previous = old.get(key)
        if previous is None:
            continue
        if (previous["rgba"] != probe["rgba"]
                or previous["status"] != probe["status"]
                or previous["key"] != probe["key"]
                or previous["image"] != probe["image"]):
            differences.append({"old": previous, "new": probe})
    return {"differences": differences, "same": not differences}
