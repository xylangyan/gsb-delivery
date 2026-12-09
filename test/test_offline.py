import json
import os
import sqlite3
import tempfile
import unittest

from mbutil import offline_fixture as fixture
from mbutil import offline_audit as audit
from mbutil import offline_stress as stress
from mbutil import png


class OfflineReadbackTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mbutil-offline-")
        self.base = os.path.join(self.tmp, "base.mbtiles")
        self.spec_path = os.path.join(self.tmp, "spec.json")
        self.spec = fixture.build(self.base, self.spec_path)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp)

    def test_baseline_readback(self):
        result = audit.readback(self.base, self.spec["probes"])
        self.assertEqual(sum(1 for p in result["probes"] if p["pass"]),
                         len(result["probes"]))
        self.assertTrue(result["cross_zoom"]["pass"])
        self.assertEqual(result["groups"][0]["conflicts"], [])
        self.assertTrue(result["groups"][0]["pass"])

    def test_rendered_pixels_match_direct_probe(self):
        result = audit.verify_rendered(self.base, self.spec["probes"])
        self.assertTrue(result["pass"])

    def test_deleted_tile_sequence(self):
        deleted = os.path.join(self.tmp, "deleted.mbtiles")
        fixture.remove_approved(self.base, deleted)
        result = audit.verify_sequence(
            deleted, self.spec["deletion"]["probes"],
            self.spec["deletion"]["probes"])
        self.assertTrue(result["all_pass"])
        crops = audit.deletion_parent_audit(
            deleted, 3, self.spec["deletion"]["shared_parent"]["tiles"])
        self.assertTrue(crops["pass"])
        self.assertEqual(crops["overlap"], [])

    def test_approved_patch_preserves_old_map(self):
        patched = os.path.join(self.tmp, "patched.mbtiles")
        fixture.patch_approved(self.base, patched)
        regression = audit.patch_regression(self.base, patched, self.spec)
        self.assertTrue(regression["pass"])
        self.assertEqual(regression["approved_tile_changed"], ["z3-native-grid"])

    def test_image_keyed_grid_control_reports_conflicts(self):
        control = os.path.join(self.tmp, "control.mbtiles")
        fixture.image_keyed_grid_control(self.base, control)
        report = audit.control_report(control, self.spec)
        self.assertGreater(report["click_conflicts"], 0)
        details = {d["id"]: d for d in report["details"]}
        self.assertEqual(details["z1-right-ne"]["fields"]["key"],
                         {"read": "left-ne", "expected": "right-beta"})
        self.assertFalse(report["cached_parent_probe"]["identical_bytes"])

    def test_grid_states_distinguish_blank_and_absent(self):
        states = audit.grid_state_table(self.base)
        lookup = {(state["zoom"], tuple(state["tile"])): state["state"]
                  for state in states}
        self.assertEqual(lookup[(1, (0, 1))], "blank-grid")
        self.assertEqual(lookup[(2, (0, 1))], "blank-grid")
        self.assertEqual(lookup[(2, (1, 1))], "no-grid")
        self.assertEqual(lookup[(3, (0, 0))], "no-grid")

    def test_small_stress_viewport_reads_only_painted_bodies(self):
        path = os.path.join(self.tmp, "stress.mbtiles")
        info = stress.build_stress(path, zoom_levels=2,
                                   target_bytes=6 * 1024 * 1024)
        result = stress.probe_stress(path)
        self.assertGreater(info["bytes"], 4 * 1024 * 1024)
        self.assertLess(info["bytes"], 16 * 1024 * 1024)
        self.assertEqual(result["unrelated_image_bodies_read"], [])
        self.assertLessEqual(result["image_read_count"], 4)

    def test_archive_reopens_with_plain_sqlite(self):
        con = sqlite3.connect(self.base)
        try:
            self.assertEqual(con.execute("PRAGMA journal_mode").fetchone()[0],
                             "delete")
            self.assertEqual(con.execute("SELECT count(*) FROM map").fetchone()[0],
                             10)
            self.assertEqual(con.execute("SELECT count(*) FROM images").fetchone()[0],
                             4)
            self.assertIsNotNone(con.execute(
                "SELECT tile_data FROM tiles WHERE zoom_level=0").fetchone())
        finally:
            con.close()


if __name__ == "__main__":
    unittest.main()
