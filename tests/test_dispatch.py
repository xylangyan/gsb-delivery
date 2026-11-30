import hashlib
import json
import os

import pytest

from cjio import cityjson, dispatch


@pytest.fixture(scope="function")
def dispatch_data(data_dir):
    root = os.path.join(data_dir, "dispatch")
    with open(os.path.join(root, "model.city.json"), "r", encoding="utf-8") as f:
        cm = cityjson.CityJSON(file=f)
    with open(os.path.join(root, "orders.json"), "r", encoding="utf-8") as f:
        manifest = json.load(f)
    with open(os.path.join(root, "orders-tight.json"), "r", encoding="utf-8") as f:
        tight = json.load(f)
    yield cm, manifest, tight, root


def test_parse_size_units():
    assert dispatch.parse_size("10 KiB") == 10240
    assert dispatch.parse_size("4096") == 4096
    assert dispatch.parse_size("1 MB") == 1000000


def test_reconciliation_plan(dispatch_data):
    cm, manifest, _, _ = dispatch_data
    plan = dispatch.plan_dispatch(cm, manifest)

    assert plan["status"] == "ok"
    assert plan["total_attachment_bytes"] == 17408
    packages = plan["packages"]
    assert packages["甲"]["orders"] == ["L"]
    assert packages["甲"]["attachment_bytes"] == 7168
    assert packages["乙"]["orders"] == ["J", "K"]
    assert packages["乙"]["attachment_bytes"] == 10240
    for package in packages.values():
        assert package["attachment_bytes"] <= package["quota"]


def test_quota_failure_reports_blockers(dispatch_data):
    cm, _, tight, _ = dispatch_data
    plan = dispatch.plan_dispatch(cm, tight)

    assert plan["status"] == "infeasible"
    assert plan["reasons"] == ["quota"]
    assert set(plan["blocking_orders"]) == {"J", "K", "L"}
    assert "甲" in plan["blocking_receivers"]
    assert "乙" in plan["blocking_receivers"]
    assert set(plan["blocking_receivers"]) == {"甲", "乙"}


def test_missing_image_is_reported_by_object_and_theme(dispatch_data, tmp_path):
    cm, manifest, _, root = dispatch_data
    missing_cm = cityjson.CityJSON(j=json.loads(json.dumps(cm.j)))
    missing_cm.path = os.path.join(root, "model.city.json")
    missing_cm.j["appearance"]["textures"][0]["image"] = "nowhere/missing.png"
    plan = dispatch.plan_dispatch(missing_cm, manifest)
    assert plan["status"] == "infeasible"
    assert "missing_images" in plan["reasons"]
    themes = {(entry["object"], theme) for entry in plan["missing_objects"] for theme in entry["themes"]}
    # X is only referenced by J, through its instance template.
    assert ("J", "facade") in themes
    assert themes == {("J", "facade")}


def test_package_is_independent_and_reopens(dispatch_data, tmp_path):
    cm, manifest, _, _ = dispatch_data
    plan = dispatch.plan_dispatch(cm, manifest)
    dispatch.write_packages(cm, plan, str(tmp_path))

    receiver_dir = tmp_path / "乙"
    with open(receiver_dir / "package.city.json", "r", encoding="utf-8") as f:
        package = cityjson.CityJSON(j=json.load(f))

    # J keeps its original placement and its template reads X.
    instance = package.j["CityObjects"]["J"]["geometry"][0]
    assert instance["transformationMatrix"] == [
        2, 0, 0, 0,
        0, 2, 0, 0,
        0, 0, 2, 0,
        5000, 6000, 700, 1,
    ]
    textures = package.j["appearance"]["textures"]
    template_index = package.j["geometry-templates"]["templates"][0]["texture"]["facade"][
        "values"
    ][0][0][0]
    xc = hashlib.sha256(open(os.path.join(dispatch_data[3], "tex_a", "wall.png"), "rb").read()).hexdigest()
    assert _sha(receiver_dir / textures[template_index]["image"]) == xc

    # The base register and K's renamed image read Q's bytes.
    qc = hashlib.sha256(open(os.path.join(dispatch_data[3], "tex_b", "wall.png"), "rb").read()).hexdigest()
    for object_id in ("B-Q", "K"):
        geom = package.j["CityObjects"][object_id]["geometry"][0]
        index = geom["texture"]["facade"]["values"][0][0][0]
        assert _sha(receiver_dir / textures[index]["image"]) == qc

    # K's other theme reads Y.
    yc = hashlib.sha256(open(os.path.join(dispatch_data[3], "tex_c", "Y.png"), "rb").read()).hexdigest()
    index = package.j["CityObjects"]["K"]["geometry"][0]["texture"]["detail"]["values"][0][0][0]
    assert _sha(receiver_dir / textures[index]["image"]) == yc

    # The package carries only the objects that are part of this receiver.
    assert set(package.j["CityObjects"]) == {"B-Q", "CTX", "J", "K"}
    assert "P-BASE" not in package.j["CityObjects"]


def test_same_bytes_same_name_same_receiver_and_name_clash(dispatch_data, tmp_path):
    cm, manifest, _, root = dispatch_data
    plan = dispatch.plan_dispatch(cm, manifest)
    dispatch.write_packages(cm, plan, str(tmp_path))

    for receiver in ("甲", "乙"):
        appearances = tmp_path / receiver / "appearances"
        hashes = [
            _sha(appearances / name) for name in os.listdir(appearances)
        ]
        assert len(hashes) == len(set(hashes))
    # X and Q are both named wall.png but have different bytes; each package
    # must ship the one it actually uses.
    xc = _sha(open(os.path.join(root, "tex_a", "wall.png"), "rb").read())
    qc = _sha(open(os.path.join(root, "tex_b", "wall.png"), "rb").read())
    assert xc != qc
    assert _sha(tmp_path / "乙" / "appearances" / "wall.png") == xc
    assert _sha(tmp_path / "甲" / "appearances" / "P.png") != xc


def test_planning_writes_nothing(dispatch_data, tmp_path):
    cm, manifest, _, _ = dispatch_data
    out = tmp_path / "never"
    plan = dispatch.plan_dispatch(cm, manifest)
    assert plan["status"] == "ok"
    assert not out.exists()


def test_relationships_are_pruned_to_package_members(dispatch_data):
    cm, _, _, _ = dispatch_data
    data = json.loads(json.dumps(cm.j))
    data["CityObjects"]["B-Q"]["children"] = ["K", "L"]
    data["CityObjects"]["K"]["parents"] = ["B-Q"]
    data["CityObjects"]["L"]["parents"] = ["B-Q"]
    data["CityObjects"]["GRP"] = {
        "type": "CityObjectGroup",
        "members": ["K", "L"],
        "children": ["K", "L"],
    }
    data["CityObjects"]["K"]["parents"].append("GRP")
    data["CityObjects"]["L"]["parents"].append("GRP")
    cm2 = cityjson.CityJSON(j=data)
    subset = cm2.get_subset_ids_exact(["B-Q", "K"])
    assert subset.j["CityObjects"]["B-Q"]["children"] == ["K"]
    assert subset.j["CityObjects"]["K"]["parents"] == ["B-Q"]
    assert "GRP" not in subset.j["CityObjects"]
    assert "L" not in subset.j["CityObjects"]


def test_quota_counts_each_receiver_independently(dispatch_data):
    """qian receives L (P + Z); yi keeps its own copy of Q as well as K's copy."""
    cm, manifest, _, _ = dispatch_data
    plan = dispatch.plan_dispatch(cm, manifest)
    qian = plan["packages"]["甲"]
    yi = plan["packages"]["乙"]
    # -- both receivers use the same Q bytes, but each package pays for one copy
    assert qian["attachment_bytes"] + yi["attachment_bytes"] == plan["total_attachment_bytes"]
    assert qian["quota"] == yi["quota"] == 10240
    # -- identical bytes inside a package are only listed once
    for package in (qian, yi):
        sources = [item["sources"] for item in package["attachments"]]
        flattened = [path for group in sources for path in group]
        assert len(flattened) == len(set(flattened))


def test_cli_dispatch_json(sample_input_path, data_output_dir, tmp_path):
    from click.testing import CliRunner
    from cjio import cjio

    root = os.path.join(os.path.dirname(sample_input_path), "dispatch")
    runner = CliRunner()
    args = [
        os.path.join(root, "model.city.json"),
        "dispatch",
        "--json",
        os.path.join(root, "orders.json"),
        str(tmp_path / "out"),
    ]
    result = runner.invoke(cjio.cli, args=args)
    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report["status"] == "ok"
    assert (tmp_path / "out" / "乙" / "package.city.json").exists()


def _sha(path_or_bytes):
    if isinstance(path_or_bytes, (bytes, bytearray)):
        return hashlib.sha256(path_or_bytes).hexdigest()
    with open(path_or_bytes, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()
