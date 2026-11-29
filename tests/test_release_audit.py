import itertools
import json
import math
import random

import numpy as np
import pytest
from click.testing import CliRunner

from cjio import cjio, cityjson, release_audit as ra


# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------
def translation_matrix(tx, ty=0.0, tz=0.0):
    m = [0.0] * 16
    m[0] = m[5] = m[10] = m[15] = 1.0
    m[12], m[13], m[14] = float(tx), float(ty), float(tz)
    return m


def make_model(entity_range, n_instances, lod="2", transform=None):
    x0, x1 = entity_range
    vertices = [
        [x0, 0.0, 0.0],
        [x1, 0.0, 0.0],
        [x1, 1.0, 0.0],
        [x0, 1.0, 0.0],
    ]
    if transform is not None:
        scale = transform["scale"]
        translate = transform["translate"]
        vertices = [
            [(v - t) / s for v, t, s in zip(p, translate, scale)]
            for p in vertices
        ]
    geoms = [
        {"type": "MultiSurface", "lod": lod, "boundaries": [[[0, 1, 2, 3]]]}
    ]
    for _ in range(n_instances):
        geoms.append(
            {"type": "GeometryInstance", "template": 0, "boundaries": [0]}
        )
    j = {
        "type": "CityJSON",
        "version": "2.0",
        "CityObjects": {
            "venue": {"type": "GenericCityObject", "geometry": geoms}
        },
        "vertices": vertices,
        "geometry-templates": {
            "templates": [
                {"type": "MultiSurface", "lod": lod, "boundaries": [[[0, 1]]]}
            ],
            "vertices-templates": [[0.0, 0.0, 0.0], [2.0, 0.0, 0.0]],
        },
        "metadata": {
            "geographicalExtent": [999, 999, 999, 999, 999, 999]
        },
    }
    if transform is not None:
        j["transform"] = transform
    return cityjson.CityJSON(j=j)


def make_table(approved_matrices, simple_matrices, coordinates="world"):
    """One control point with W/E candidates, tier-specific instance matrices."""
    candidates = []
    for cand_id, amtx in approved_matrices.items():
        instances = [
            {
                "object": "venue",
                "geometry": 1,
                "tier": "approved",
                "matrix": amtx,
            }
        ]
        smtx = simple_matrices.get(cand_id)
        if smtx is not None:
            instances.append(
                {
                    "object": "venue",
                    "geometry": 1,
                    "tier": "simple",
                    "matrix": smtx,
                }
            )
        candidates.append(
            {"id": cand_id, "anchor": [0, 0, 0], "instances": instances}
        )
    return {
        "type": "cjio.placement-table",
        "coordinates": coordinates,
        "control-points": [
            {"id": "CP1", "object": "venue", "candidates": candidates}
        ],
    }


def write_table(tmp_path, table, name="placements.json"):
    path = tmp_path / name
    path.write_text(json.dumps(table))
    return ra.load_placement_table(str(path))


TOL = {"x": 1.5, "y": 100.0, "z": 100.0}


# ---------------------------------------------------------------------------
# The three scenarios from the release brief
# ---------------------------------------------------------------------------
class TestSpecScenarios:
    def test_simple_only_entity_is_definite_fail(self, tmp_path):
        approved = make_model((0, 10), 1)
        simple = make_model((1, 9), 0)
        table = write_table(
            tmp_path,
            make_table(
                {"W": translation_matrix(-2), "E": translation_matrix(10)},
                {},
            ),
        )
        inv = ra.build_inventory(approved, simple, table, TOL, "2", "2")
        row = inv["rows"][0]
        assert row["verdict"] == ra.VERDICT_FAIL
        # west placement: low 3 / high 1; east placement: low 1 / high 3
        low = row["sides"]["x"]["min"]
        high = row["sides"]["x"]["max"]
        assert low["min-shortfall"]["shortfall"] == pytest.approx(1.0)
        assert low["max-shortfall"]["shortfall"] == pytest.approx(3.0)
        assert high["min-shortfall"]["shortfall"] == pytest.approx(1.0)
        assert high["max-shortfall"]["shortfall"] == pytest.approx(3.0)
        assert low["max-shortfall"]["placement"] == {"venue::CP1": "W"}
        assert low["min-shortfall"]["placement"] == {"venue::CP1": "E"}
        assert high["max-shortfall"]["placement"] == {"venue::CP1": "E"}
        assert high["min-shortfall"]["placement"] == {"venue::CP1": "W"}

    def test_simple_instance_covering_both_sides_is_definite_pass(self, tmp_path):
        approved = make_model((0, 10), 1)
        simple = make_model((1, 9), 1)
        table = write_table(
            tmp_path,
            make_table(
                {"W": translation_matrix(-2), "E": translation_matrix(10)},
                {"W": translation_matrix(-1), "E": translation_matrix(9)},
            ),
        )
        inv = ra.build_inventory(approved, simple, table, TOL, "2", "2")
        row = inv["rows"][0]
        assert row["verdict"] == ra.VERDICT_PASS
        for side in ("min", "max"):
            report = row["sides"]["x"][side]
            assert report["min-shortfall"]["shortfall"] == pytest.approx(1.0)
            assert report["max-shortfall"]["shortfall"] == pytest.approx(1.0)

    def test_placement_dependent_case_is_pending_with_witnesses(self, tmp_path):
        approved = make_model((0, 10), 1)
        simple = make_model((1, 9), 1)
        table = write_table(
            tmp_path,
            make_table(
                {"W": translation_matrix(-2), "E": translation_matrix(10)},
                {"W": translation_matrix(9), "E": translation_matrix(9)},
            ),
        )
        inv = ra.build_inventory(approved, simple, table, TOL, "2", "2")
        row = inv["rows"][0]
        assert row["verdict"] == ra.VERDICT_PENDING
        low = row["sides"]["x"]["min"]
        high = row["sides"]["x"]["max"]
        # west: low overshoot 3, high gap 0; east: both 1
        assert low["min-shortfall"]["shortfall"] == pytest.approx(1.0)
        assert low["max-shortfall"]["shortfall"] == pytest.approx(3.0)
        assert high["min-shortfall"]["shortfall"] == pytest.approx(0.0)
        assert high["max-shortfall"]["shortfall"] == pytest.approx(1.0)
        # one complete passing and one complete failing placement
        passing = row["witnesses"]["passing"]
        failing = row["witnesses"]["failing"]
        assert passing["placement"] == {"venue::CP1": "E"}
        assert failing["placement"] == {"venue::CP1": "W"}
        assert all(
            side["within-tolerance"]
            for axis in ra.AXES
            for side in passing["sides"][axis].values()
        )
        assert failing["sides"]["x"]["min"]["shortfall"] == pytest.approx(3.0)
        assert failing["sides"]["x"]["max"]["shortfall"] == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# Provenance
# ---------------------------------------------------------------------------
class TestProvenance:
    def test_entity_extremum_traces_to_vertex(self, tmp_path):
        approved = make_model((0, 10), 1)
        simple = make_model((1, 9), 0)
        table = write_table(
            tmp_path,
            make_table(
                {"W": translation_matrix(-2), "E": translation_matrix(10)}, {}
            ),
        )
        inv = ra.build_inventory(approved, simple, table, TOL, "2", "2")
        sources = inv["rows"][0]["sides"]["x"]["min"]["max-shortfall"][
            "simple-extent"
        ]["sources"]
        vertex_sources = [s for s in sources if s["kind"] == "vertex"]
        assert vertex_sources
        src = vertex_sources[0]
        assert src["object"] == "venue"
        assert src["geometry"] == 0
        assert src["world-point"][0] == pytest.approx(1.0)
        assert "vertex-index" in src and "boundary-path" in src

    def test_instance_extremum_traces_to_template_point(self, tmp_path):
        approved = make_model((0, 10), 1)
        simple = make_model((1, 9), 0)
        table = write_table(
            tmp_path,
            make_table(
                {"W": translation_matrix(-2), "E": translation_matrix(10)}, {}
            ),
        )
        inv = ra.build_inventory(approved, simple, table, TOL, "2", "2")
        sources = inv["rows"][0]["sides"]["x"]["min"]["max-shortfall"][
            "approved-extent"
        ]["sources"]
        template_sources = [s for s in sources if s["kind"] == "template-point"]
        assert template_sources
        src = template_sources[0]
        assert src["control-point"] == "CP1"
        assert src["candidate"] == "W"
        assert src["world-point"][0] == pytest.approx(-2.0)
        assert src["template-point"][0] == pytest.approx(0.0)
        assert len(src["instance-matrix"]) == 16


# ---------------------------------------------------------------------------
# Quantised coordinates and rotation
# ---------------------------------------------------------------------------
class TestCoordinates:
    def test_quantized_placement_table_converted_to_world(self, tmp_path):
        transform = {"scale": [0.5, 1.0, 1.0], "translate": [100.0, 0.0, 0.0]}
        approved = make_model((0, 10), 1, transform=transform)
        simple = make_model((1, 9), 1, transform=transform)
        # world translation -2 -> quantised tx = (-2 - 100) / 0.5 = -204
        quant_west = translation_matrix(-204)
        quant_east = translation_matrix((10 - 100) / 0.5)
        table = write_table(
            tmp_path,
            make_table(
                {"W": quant_west, "E": quant_east},
                {"W": quant_west, "E": quant_east},
                coordinates="quantized",
            ),
        )
        inv = ra.build_inventory(approved, simple, table, TOL, "2", "2")
        row = inv["rows"][0]
        assert row["verdict"] in (
            ra.VERDICT_PASS,
            ra.VERDICT_PENDING,
            ra.VERDICT_FAIL,
        )
        cp_ranges = row["known-ranges"]["approved"]["per-control-point"]["CP1"]
        # world x range of west placement must be [-2, 0]
        assert cp_ranges["W"][0] == pytest.approx(-2.0)
        assert cp_ranges["W"][1] == pytest.approx(0.0)

    def test_rotated_template_instance_range(self, tmp_path):
        import math

        import numpy as np

        # 90 degree rotation about Z then translation
        rotation = [0.0] * 16
        rotation[0] = 0.0
        rotation[1] = 1.0
        rotation[4] = -1.0
        rotation[5] = 0.0
        rotation[10] = rotation[15] = 1.0
        matrix = (
            np.asarray(translation_matrix(5, 5, 0), float).reshape(4, 4, order="F")
            @ np.asarray(rotation, float).reshape(4, 4, order="F")
        )
        matrix_list = list(matrix.flatten(order="F"))
        approved = make_model((0, 10), 1)
        simple = make_model((1, 9), 0)
        table = write_table(
            tmp_path,
            make_table(
                {"W": matrix_list, "E": translation_matrix(10)}, {}
            ),
        )
        inv = ra.build_inventory(approved, simple, table, TOL, "2", "2")
        row = inv["rows"][0]
        # rotated template footprint 0..2 in x becomes 0..2 in y then
        # translated: world x in [5,5], world y in [5,7]
        cp_ranges = row["known-ranges"]["approved"]["per-control-point"]["CP1"]
        assert cp_ranges["W"][0] == pytest.approx(5.0)
        assert cp_ranges["W"][1] == pytest.approx(5.0)
        assert cp_ranges["W"][2] == pytest.approx(5.0)
        assert cp_ranges["W"][3] == pytest.approx(7.0)


# ---------------------------------------------------------------------------
# Data status
# ---------------------------------------------------------------------------
class TestDataStatus:
    def _table_with_two_cps(self, tmp_path):
        candidates = [
            {
                "id": "W",
                "anchor": [0, 0, 0],
                "instances": [
                    {"object": "venue", "geometry": 1, "tier": "approved",
                     "matrix": translation_matrix(-2)}
                ],
            }
        ]
        table = {
            "type": "cjio.placement-table",
            "control-points": [
                {"id": "CP1", "object": "venue", "candidates": candidates}
            ],
        }
        path = tmp_path / "placements.json"
        path.write_text(json.dumps(table))
        return ra.load_placement_table(str(path))

    def test_missing_simple_tier_reports_status_and_keeps_known_ranges(
        self, tmp_path
    ):
        approved = make_model((0, 10), 1)
        simple = cityjson.CityJSON(
            j={
                "type": "CityJSON",
                "version": "2.0",
                "CityObjects": {},
                "vertices": [],
            }
        )
        table = self._table_with_two_cps(tmp_path)
        inv = ra.build_inventory(approved, simple, table, TOL, "2", "2")
        row = inv["rows"][0]
        assert row["verdict"] == ra.VERDICT_DATA_INCOMPLETE
        assert ra.STATUS_OBJECT_MISSING in row["data-status"]["simple"]
        # known geometry of the healthy tier is still listed
        assert row["known-ranges"]["approved"]["fixed-entities"][0] == 0.0
        assert row["known-ranges"]["approved"]["fixed-entities"][1] == 10.0

    def test_tier_without_valid_geometry(self, tmp_path):
        approved = make_model((0, 10), 1)
        simple = cityjson.CityJSON(
            j={
                "type": "CityJSON",
                "version": "2.0",
                "CityObjects": {
                    "venue": {
                        "type": "GenericCityObject",
                        "geometry": [
                            {"type": "MultiSurface", "lod": "2", "boundaries": []}
                        ],
                    }
                },
                "vertices": [],
            }
        )
        table = self._table_with_two_cps(tmp_path)
        inv = ra.build_inventory(approved, simple, table, TOL, "2", "2")
        row = inv["rows"][0]
        assert row["verdict"] == ra.VERDICT_DATA_INCOMPLETE
        assert ra.STATUS_NO_VALID_GEOMETRY in row["data-status"]["simple"]

    def test_instance_without_placement_is_incomplete(self, tmp_path):
        approved = make_model((0, 10), 1)
        simple = make_model((1, 9), 0)
        # table mentions a different geometry index than the instance
        table_json = {
            "type": "cjio.placement-table",
            "control-points": [
                {
                    "id": "CP1",
                    "object": "venue",
                    "candidates": [
                        {
                            "id": "W",
                            "anchor": [0, 0, 0],
                            "instances": [
                                {"object": "venue", "geometry": 7,
                                 "tier": "approved",
                                 "matrix": translation_matrix(-2)}
                            ],
                        }
                    ],
                }
            ],
        }
        path = tmp_path / "placements.json"
        path.write_text(json.dumps(table_json))
        table = ra.load_placement_table(str(path))
        inv = ra.build_inventory(approved, simple, table, TOL, "2", "2")
        row = inv["rows"][0]
        assert row["verdict"] == ra.VERDICT_DATA_INCOMPLETE
        assert ra.STATUS_PLACEMENT_INCOMPLETE in row["data-status"]["approved"]
        assert row["data-status"]["unresolved"]["approved"]

    def test_signed_instance_with_file_matrix_is_fixed(self, tmp_path):
        approved = make_model((0, 10), 1)
        simple = make_model((1, 9), 1)
        # both instances carry a final in-file matrix and are absent from the
        # placement table -> treated as signed-off, placement-independent
        approved.j["CityObjects"]["venue"]["geometry"][1][
            "transformationMatrix"
        ] = translation_matrix(-2)
        simple.j["CityObjects"]["venue"]["geometry"][1][
            "transformationMatrix"
        ] = translation_matrix(-1)
        table_json = {
            "type": "cjio.placement-table",
            "control-points": [
                {
                    "id": "CP1",
                    "object": "venue",
                    "candidates": [
                        {"id": "W", "anchor": [0, 0, 0], "instances": []}
                    ],
                }
            ],
        }
        path = tmp_path / "placements.json"
        path.write_text(json.dumps(table_json))
        table = ra.load_placement_table(str(path))
        inv = ra.build_inventory(approved, simple, table, TOL, "2", "2")
        row = inv["rows"][0]
        assert row["verdict"] != ra.VERDICT_DATA_INCOMPLETE
        assert row["data-status"]["approved"] == []
        assert row["data-status"]["simple"] == []
        assert row["control-points"] == []
        # signed instance [-2,0] extends the approved fixed low side to -2
        assert row["known-ranges"]["approved"]["fixed-entities"][0] == -2.0

    def test_stale_metadata_extent_ignored(self, tmp_path):
        approved = make_model((0, 10), 0)
        simple = make_model((1, 9), 0)
        table_json = {
            "type": "cjio.placement-table",
            "control-points": [],
        }
        (tmp_path / "empty.json").write_text(json.dumps(table_json))
        with pytest.raises(ra.PlacementTableError):
            ra.load_placement_table(str(tmp_path / "empty.json"))
        table = {
            "type": "cjio.placement-table",
            "control-points": [
                {
                    "id": "CP1",
                    "object": "venue",
                    "candidates": [
                        {"id": "W", "anchor": [0, 0, 0], "instances": []}
                    ],
                }
            ],
        }
        (tmp_path / "p.json").write_text(json.dumps(table))
        parsed = ra.load_placement_table(str(tmp_path / "p.json"))
        inv = ra.build_inventory(approved, simple, parsed, TOL, "2", "2")
        row = inv["rows"][0]
        # ranges computed from geometry, not from the 999 metadata
        assert row["known-ranges"]["approved"]["fixed-entities"][1] == 10.0


# ---------------------------------------------------------------------------
# Read-only behaviour
# ---------------------------------------------------------------------------
class TestReadOnly:
    def test_inventory_does_not_mutate_models(self, tmp_path):
        approved = make_model((0, 10), 1)
        simple = make_model((1, 9), 1)
        before = json.dumps(approved.j)
        table = write_table(
            tmp_path,
            make_table(
                {"W": translation_matrix(-2), "E": translation_matrix(10)},
                {"W": translation_matrix(-1), "E": translation_matrix(9)},
            ),
        )
        ra.build_inventory(approved, simple, table, TOL, "2", "2")
        assert json.dumps(approved.j) == before
        assert approved.j["metadata"]["geographicalExtent"] == [999] * 6


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
class TestCLI:
    def test_release_inventory_cli(self, tmp_path):
        approved_path = tmp_path / "approved.json"
        simple_path = tmp_path / "simple.json"
        table_path = tmp_path / "placements.json"
        output_path = tmp_path / "inventory.json"
        approved_path.write_text(
            json.dumps(make_model((0, 10), 1).j)
        )
        simple_path.write_text(json.dumps(make_model((1, 9), 1).j))
        table_path.write_text(
            json.dumps(
                make_table(
                    {"W": translation_matrix(-2), "E": translation_matrix(10)},
                    {"W": translation_matrix(9), "E": translation_matrix(9)},
                )
            )
        )
        runner = CliRunner()
        result = runner.invoke(
            cjio.cli,
            args=[
                str(approved_path),
                "release_inventory",
                "--approved-lod", "2",
                "--simple-lod", "2",
                "--tolerance", "1.5", "100", "100",
                "--output", str(output_path),
                str(simple_path),
                str(table_path),
            ],
        )
        assert result.exit_code == 0, result.output
        assert "PENDING" in result.output
        inventory = json.loads(output_path.read_text())
        assert inventory["rows"][0]["verdict"] == "PENDING"
        assert inventory["summary"]["objects-total"] == 1

    def test_release_inventory_help(self):
        runner = CliRunner()
        result = runner.invoke(
            cjio.cli, args=["release_inventory", "--help"]
        )
        assert result.exit_code == 0
        assert "--approved-lod" in result.output


# ---------------------------------------------------------------------------
# Randomised cross-check against exhaustive placement enumeration
# ---------------------------------------------------------------------------
def _rot_z(theta):
    c, s = math.cos(theta), math.sin(theta)
    return [
        c, s, 0.0, 0.0,
        -s, c, 0.0, 0.0,
        0.0, 0.0, 1.0, 0.0,
        0.0, 0.0, 0.0, 1.0,
    ]


def _random_model(n_instances, fixed_range, quantized, transform):
    x0, x1, y0, y1 = fixed_range
    vertices = [
        [x0, y0, 0.0], [x1, y0, 0.0],
        [x1, y1, 0.0], [x0, y1, 0.0],
    ]
    if quantized:
        vertices = [
            [(v - t) / s for v, t, s in zip(p, transform["translate"],
                                             transform["scale"])]
            for p in vertices
        ]
    geoms = [
        {"type": "MultiSurface", "lod": "2", "boundaries": [[[0, 1, 2, 3]]]}
    ]
    for _ in range(n_instances):
        geoms.append(
            {"type": "GeometryInstance", "template": 0, "boundaries": [0]}
        )
    j = {
        "type": "CityJSON",
        "version": "2.0",
        "CityObjects": {
            "venue": {"type": "GenericCityObject", "geometry": geoms}
        },
        "vertices": vertices,
        "geometry-templates": {
            "templates": [
                {"type": "MultiSurface", "lod": "2",
                 "boundaries": [[[0, 1, 2, 3]]]}
            ],
            "vertices-templates": [
                [0.0, 0.0, 0.0], [1.0, 0.0, 0.0],
                [1.0, 1.0, 0.0], [0.0, 1.0, 0.0],
            ],
        },
    }
    if quantized:
        j["transform"] = transform
    return cityjson.CityJSON(j=j)


def _quantize_matrix(matrix_world, transform):
    scale = np.asarray(transform["scale"])
    translate = np.asarray(transform["translate"])
    mq = np.array(matrix_world, dtype=float, copy=True)
    mq[:3, 3] = (matrix_world[:3, 3] - translate) / scale
    return list(mq.flatten(order="F"))


class TestBruteForceCrossCheck:
    @pytest.mark.parametrize("seed", range(25))
    def test_engine_matches_exhaustive_enumeration(self, seed, tmp_path):
        rng = random.Random(seed)
        n_cps = rng.randint(1, 3)
        n_cands = rng.randint(2, 3)
        quantized = seed % 2 == 0
        transform = {
            "scale": [0.5, 0.25, 1.0],
            "translate": [100.0, 200.0, 0.0],
        }
        approved = _random_model(n_cps, (0, 10, 0, 10), quantized, transform)
        simple = _random_model(n_cps, (1, 9, 1, 9), quantized, transform)

        control_points = []
        for cp_index in range(n_cps):
            candidates = []
            for cand_index in range(n_cands):
                instances = []
                for tier_name in ("approved", "simple"):
                    matrix = np.asarray(
                        translation_matrix(
                            rng.uniform(-5, 12),
                            rng.uniform(-5, 12),
                            rng.uniform(-2, 2),
                        ),
                        float,
                    ).reshape(4, 4, order="F")
                    if rng.random() < 0.5:
                        matrix = matrix @ np.asarray(
                            _rot_z(rng.choice([0.0, 0.78, 1.57])), float
                        ).reshape(4, 4, order="F")
                    matrix_list = list(matrix.flatten(order="F"))
                    if quantized:
                        matrix_list = _quantize_matrix(matrix, transform)
                    instances.append(
                        {
                            "object": "venue",
                            "geometry": 1 + cp_index,
                            "tier": tier_name,
                            "matrix": matrix_list,
                        }
                    )
                candidates.append(
                    {
                        "id": "C%d" % cand_index,
                        "anchor": [0, 0, 0],
                        "instances": instances,
                    }
                )
            control_points.append(
                {"id": "CP%d" % cp_index, "object": "venue",
                 "candidates": candidates}
            )
        table_path = tmp_path / "placements.json"
        table_path.write_text(
            json.dumps(
                {
                    "type": "cjio.placement-table",
                    "coordinates": "quantized" if quantized else "world",
                    "control-points": control_points,
                }
            )
        )
        table = ra.load_placement_table(str(table_path))
        tolerances = {
            "x": rng.choice([0.5, 1.5, 3.0, 8.0]),
            "y": rng.choice([0.5, 1.5, 3.0, 8.0]),
            "z": 50.0,
        }
        inventory = ra.build_inventory(
            approved, simple, table, tolerances, "2", "2"
        )
        row = inventory["rows"][0]
        assert row["verdict"] != ra.VERDICT_DATA_INCOMPLETE

        # Rebuild resolved internals to evaluate every combination directly.
        approved_geoms = ra.extract_tier_geometry(approved, "2")["venue"]
        simple_geoms = ra.extract_tier_geometry(simple, "2")["venue"]
        cps = {}
        for tier_name, geoms, cm in (
            ("approved", approved_geoms, approved),
            ("simple", simple_geoms, simple),
        ):
            tier_cps, unresolved, _signed = ra.resolve_object_placements(
                "venue", geoms, table, tier_name,
                table["coordinates"], cm
            )
            assert not unresolved
            for key, cp in tier_cps.items():
                if key not in cps:
                    cps[key] = cp
                else:
                    for cand_id, members in cp.members[tier_name].items():
                        cps[key].members[tier_name].setdefault(
                            cand_id, []
                        ).extend(members)
        keys = sorted(cps)
        cp_extents = {
            key: {
                tier: {
                    cand: ra.cp_candidate_extent(cps[key], tier, cand)
                    for cand in cps[key].candidate_ids
                }
                for tier in ("approved", "simple")
            }
            for key in keys
        }
        af = ra.fixed_extent(approved_geoms)
        sf = ra.fixed_extent(simple_geoms)

        observed = {
            (axis, side): {"min": None, "max": None, "joint": False}
            for axis in ra.AXES for side in ra.SIDES
        }
        for combo in itertools.product(
            *[cps[key].candidate_ids for key in keys]
        ):
            choices = dict(zip(keys, combo))
            measured = ra.evaluate_assignment(
                choices, keys, cps, cp_extents, af, sf, tolerances
            )
            joint_ok = True
            for axis in ra.AXES:
                for side in ra.SIDES:
                    value = measured[axis][side]["shortfall"]
                    bucket = observed[(axis, side)]
                    bucket["min"] = (
                        value if bucket["min"] is None
                        else min(bucket["min"], value)
                    )
                    bucket["max"] = (
                        value if bucket["max"] is None
                        else max(bucket["max"], value)
                    )
                    if not measured[axis][side]["within-tolerance"]:
                        joint_ok = False
            if joint_ok:
                for axis in ra.AXES:
                    for side in ra.SIDES:
                        observed[(axis, side)]["joint"] = True
        for axis in ra.AXES:
            for side in ra.SIDES:
                report = row["sides"][axis][side]
                assert report["min-shortfall"]["shortfall"] == pytest.approx(
                    observed[(axis, side)]["min"], abs=1e-6
                )
                assert report["max-shortfall"]["shortfall"] == pytest.approx(
                    observed[(axis, side)]["max"], abs=1e-6
                )
        joint_pass = all(
            observed[(axis, side)]["joint"]
            for axis in ra.AXES for side in ra.SIDES
        )
        all_placements_pass = all(
            observed[(axis, side)]["max"] <= tolerances[axis] + 1e-9
            for axis in ra.AXES for side in ra.SIDES
        )
        best_case_passes_each_side = all(
            observed[(axis, side)]["min"] <= tolerances[axis] + 1e-9
            for axis in ra.AXES for side in ra.SIDES
        )
        if all_placements_pass:
            expected = ra.VERDICT_PASS
        elif not best_case_passes_each_side or not joint_pass:
            expected = ra.VERDICT_FAIL
        else:
            expected = ra.VERDICT_PENDING
        assert row["verdict"] == expected
        witnesses = row["witnesses"]
        if expected == ra.VERDICT_PENDING:
            assert witnesses["passing"] is not None
            assert witnesses["failing"] is not None
        if expected == ra.VERDICT_FAIL:
            assert witnesses["passing"] is None
            assert witnesses["failing"] is not None
        if expected == ra.VERDICT_PASS:
            assert witnesses["failing"] is None
