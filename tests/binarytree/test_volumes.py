import json
import unittest

import pytest

from bigtree import BinaryNode
from bigtree.binarytree import volumes


def sample_tree():
    r = BinaryNode("R")
    x = BinaryNode("X")
    l = BinaryNode("L")
    y = BinaryNode("Y")
    z = BinaryNode("Z")
    r.right = x
    x.left = l
    x.right = y
    y.right = z
    return r, x, l, y, z


class TestVolumePlanner(unittest.TestCase):
    def test_from_x_volume(self):
        r, x, l, y, z = sample_tree()
        plan = volumes.plan_volumes(
            r, {"L": ["R", "X"], "Z": ["R", "X", "Y"]}, max_slot=7, max_rows=4
        )

        assert plan.deliverable
        assert plan.volume_count == 1
        assert plan.connector_rows == 2
        assert plan.total_rows == 4

        volume = plan.volumes[0]
        assert volume.root_internal_id == "X"
        assert volume.slot_map == {1: "X", 2: "L", 3: "Y", 7: "Z"}

        rebuilt = volume.to_tree()
        assert rebuilt.node_name == "X"
        assert rebuilt.left.node_name == "L"
        assert rebuilt.right.node_name == "Y"
        assert rebuilt.right.left is None
        assert rebuilt.right.right.node_name == "Z"

    def test_receipts_keep_original_paths(self):
        r, x, l, y, z = sample_tree()
        plan = volumes.plan_volumes(
            r, {"L": ["R", "X"], "Z": ["R", "X", "Y"]}, max_slot=7, max_rows=4
        )

        l_receipt = plan.receipt_for("L")
        z_receipt = plan.receipt_for("Z")
        assert (l_receipt.slot, l_receipt.path, l_receipt.original_path) == (
            2,
            "L",
            "RL",
        )
        assert (z_receipt.slot, z_receipt.path, z_receipt.original_path) == (
            7,
            "RR",
            "RRR",
        )
        assert len(plan.receipts) == len(plan.requested_ids) == 2

    def test_root_only_pushes_z_to_slot_15(self):
        r, x, l, y, z = sample_tree()
        plan = volumes.plan_volumes(
            r, {"L": ["R"], "Z": ["R"]}, max_slot=7, max_rows=5
        )

        assert not plan.deliverable
        assert plan.undeliverable_requests[0].internal_id == "Z"
        requirement = plan.undeliverable_requests[0].requirements[0]
        assert requirement.slot == 15
        assert requirement.connector_rows == 3
        assert requirement.rows == 4

        with pytest.raises(volumes.UndeliverableRequestError) as exc_info:
            volumes.plan_volumes(
                r,
                {"L": ["R"], "Z": ["R"]},
                max_slot=7,
                max_rows=5,
                strict=True,
            )
        assert "slot 15" in str(exc_info.value)

    def test_without_x_uses_r_and_y(self):
        r, x, l, y, z = sample_tree()
        plan = volumes.plan_volumes(
            r, {"L": ["R"], "Z": ["Y"]}, max_slot=7, max_rows=4
        )

        assert plan.deliverable
        assert plan.volume_count == 2
        assert plan.volumes[0].root_internal_id == "R"
        assert plan.volumes[0].slot_map == {1: "R", 3: "X", 6: "L"}
        assert plan.volumes[1].root_internal_id == "Y"
        assert plan.volumes[1].slot_map == {1: "Y", 3: "Z"}

    def test_three_row_limit_uses_connector_rows(self):
        r, x, l, y, z = sample_tree()
        plan = volumes.plan_volumes(
            r,
            {"L": ["R", "X"], "Z": ["R", "X", "Y"]},
            max_slot=7,
            max_rows=3,
        )

        assert plan.deliverable
        assert plan.volume_count == 2
        assert plan.connector_rows == 2
        assert plan.volumes[0].root_internal_id == "X"
        assert plan.volumes[0].slot_map == {1: "X", 2: "L"}
        assert plan.volumes[1].root_internal_id == "Y"
        assert plan.volumes[1].slot_map == {1: "Y", 3: "Z"}

    def test_empty_slots_are_not_records(self):
        r, x, l, y, z = sample_tree()
        plan = volumes.plan_volumes(
            r, {"L": ["X"], "Z": ["X"]}, max_slot=7, max_rows=4
        )
        volume = plan.volumes[0]
        assert volume.rows == 4
        assert volume.slot_map == {1: "X", 2: "L", 3: "Y", 7: "Z"}
        assert 4 in volume.empty_slots()
        assert 5 in volume.empty_slots()
        assert 6 in volume.empty_slots()

    def test_connector_can_be_requested_elsewhere(self):
        r, x, l, y, z = sample_tree()
        plan = volumes.plan_volumes(
            r,
            {"L": ["X"], "Z": ["X"], "X": ["R"]},
            max_slot=7,
            max_rows=4,
        )
        assert plan.volume_count == 2
        assert plan.connector_rows == 3
        assert plan.volumes[0].root_internal_id == "X"
        assert plan.volumes[0].requested_ids == ("L", "Z")
        assert plan.volumes[1].root_internal_id == "R"
        assert plan.volumes[1].requested_ids == ("X",)
        assert plan.receipt_for("X").volume_index == 1

    def test_direct_slack_slot_in_same_volume(self):
        root = BinaryNode("root")
        a = BinaryNode("A")
        b = BinaryNode("B")
        root.left = a
        a.right = b
        plan = volumes.plan_volumes(
            root, {"A": ["root", "A"], "B": ["root"]}, max_slot=7, max_rows=3
        )
        assert plan.volume_count == 1
        assert plan.connector_rows == 1
        assert plan.volumes[0].slot_map == {1: "root", 2: "A", 5: "B"}
        assert plan.receipt_for("A").slot == 2

    def test_slot_helpers(self):
        assert volumes.slot_to_path(7) == ("R", "R")
        assert volumes.slot_to_path(6) == ("R", "L")
        assert volumes.path_to_slot("RR") == 7
        assert volumes.path_to_slot("") == 1
        with pytest.raises(ValueError):
            volumes.path_to_slot("RX")
        with pytest.raises(ValueError):
            volumes.slot_to_path(0)

    def test_long_branch_is_sparse(self):
        root = BinaryNode("root")
        node = root
        for idx in range(6):
            child = BinaryNode(f"n{idx}")
            node.right = child
            node = child

        plan = volumes.plan_volumes(
            root, {f"n{idx}": ["root"] for idx in range(6)}, max_slot=127, max_rows=7
        )
        volume = plan.volumes[0]
        assert volume.rows == 7
        assert set(volume.slot_map) == {1, 3, 7, 15, 31, 63, 127}
        assert 15 not in volume.empty_slots()

        rebuilt = volume.to_tree()
        assert rebuilt.left is None
        assert rebuilt.right.left is None

    def test_original_tree_is_unchanged(self):
        r, x, l, y, z = sample_tree()
        plan = volumes.plan_volumes(
            r, {"L": ["R", "X"], "Z": ["R", "X", "Y"]}, max_slot=7, max_rows=4
        )
        assert r.right is x
        assert x.left is l
        assert x.right is y
        assert y.right is z
        assert r.left is None

    def test_json_round_trip(self):
        r, x, l, y, z = sample_tree()
        plan = volumes.plan_volumes(
            r, {"L": ["R", "X"], "Z": ["R", "X", "Y"]}, max_slot=7, max_rows=4
        )
        text = plan.to_json(indent=2)
        reopened = volumes.DeliveryPlan.from_json(text)
        assert reopened.volume_count == plan.volume_count
        assert reopened.connector_rows == plan.connector_rows
        assert reopened.receipt_for("Z").slot == 7
        assert reopened.volumes[0].slot_map == plan.volumes[0].slot_map
        rebuilt = reopened.rebuild()
        assert rebuilt.right.left is None
        assert rebuilt.right.right.node_name == "Z"

    def test_json_file_round_trip(self, tmp_path=None):
        if tmp_path is None:
            import tempfile

            with tempfile.TemporaryDirectory() as directory:
                path = f"{directory}/plan.json"
                return self.test_json_file_round_trip(path)
        r, x, l, y, z = sample_tree()
        plan = volumes.plan_volumes(
            r, {"L": ["X"], "Z": ["X"]}, max_slot=7, max_rows=4
        )
        volumes.write_plan(tmp_path, plan)
        reopened = volumes.read_plan(tmp_path)
        with open(tmp_path, encoding="utf-8") as file:
            data = json.load(file)
        assert data["slot_numbering"] == {
            "root": 1,
            "left": "2*parent",
            "right": "2*parent+1",
        }
        assert reopened.volumes[0].slot_map == {1: "X", 2: "L", 3: "Y", 7: "Z"}

    def test_display_names_do_not_match(self):
        r, x, l, y, z = sample_tree()
        l.display_name = "same"
        z.display_name = "same"
        plan = volumes.plan_volumes(
            r,
            {"L": ["R", "X"], "Z": ["R", "X", "Y"]},
            max_slot=7,
            max_rows=4,
            id_attr="node_name",
        )
        assert plan.receipt_for("Z").display_name == "same"
        assert plan.receipt_for("L").display_name == "same"

        # A display label is not an internal id, even when unique.
        plan = volumes.plan_volumes(
            r, {"same": ["R"]}, max_slot=7, max_rows=4, id_attr="node_name"
        )
        assert not plan.deliverable
        assert plan.undeliverable_requests[0].internal_id == "same"

    def test_duplicate_internal_id_rejected(self):
        r, x, l, y, z = sample_tree()
        x.internal_id = "R"
        with pytest.raises(ValueError):
            volumes.plan_volumes(
                r,
                {"L": ["R"], "Z": ["R"]},
                max_slot=7,
                max_rows=5,
                id_attr="internal_id",
            )

    def test_index_by_internal_id(self):
        r, x, l, y, z = sample_tree()
        index = volumes.index_by_internal_id(r, id_attr="node_name")
        assert set(index) == {"R", "X", "L", "Y", "Z"}
        assert index["Z"] is z

    def test_binary_node_slot_helpers(self):
        r, x, l, y, z = sample_tree()
        assert r.binary_path == ""
        assert x.binary_path == "R"
        assert l.binary_path == "RL"
        assert y.binary_path == "RR"
        assert z.binary_path == "RRR"
        assert [r.slot_from(r), x.slot_from(r), z.slot_from(r)] == [1, 3, 15]
        assert [l.slot_from(x), y.slot_from(x), z.slot_from(x)] == [2, 3, 7]
        assert z.relative_binary_path(x) == "RR"
        with pytest.raises(ValueError):
            z.slot_from(l)
        with pytest.raises(ValueError):
            BinaryNode("other").slot_from(r)


if __name__ == "__main__":
    unittest.main()
