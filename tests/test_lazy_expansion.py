from textwrap import dedent

import pytest
import yaml

from yaml_include import Constructor, IncludeCycleError, IncludeSnapshotError, data, expand, lazy_load, load


@pytest.fixture
def lazy_ctor(tmp_path):
    ctor = Constructor(base_dir=str(tmp_path), autoload=False)
    for loader_cls in (yaml.SafeLoader, yaml.Loader):
        yaml.add_constructor("!inc", ctor, loader_cls)
    yield ctor
    for loader_cls in (yaml.SafeLoader, yaml.Loader):
        loader_cls.yaml_constructors.pop("!inc", None)


def write(path, text):
    path.write_text(dedent(text), encoding="utf-8")
    return path


def test_anchor_declaration_installs_one_path_then_resumes(lazy_ctor, tmp_path):
    write(tmp_path / "a.yml", "{station: 1}\n")
    write(tmp_path / "bad.yml", "{station: [}\n")
    doc = yaml.load(
        "primary: &p !inc a.yml\nbackup: *p\nlate: !inc bad.yml\n",
        yaml.SafeLoader,
    )
    original = doc["primary"]
    assert doc["backup"] is original

    opens = []
    original_open = lazy_ctor.fs.open

    def counting_open(path, *args, **kwargs):
        opens.append(path)
        return original_open(path, *args, **kwargs)

    lazy_ctor.fs.open = counting_open
    receipts = lazy_load(doc, yaml.SafeLoader, lazy_ctor)

    assert next(receipts) == {"station": 1}
    assert doc["primary"] == {"station": 1}
    assert doc["backup"] is original
    assert isinstance(doc["late"], data.Data)

    assert next(receipts) == {"station": 1}
    assert doc["backup"] is doc["primary"]

    with pytest.raises(yaml.YAMLError) as excinfo:
        next(receipts)
    assert str(tmp_path / "bad.yml") in str(excinfo.value)
    assert doc["primary"] == {"station": 1}

    write(tmp_path / "bad.yml", "{station: 3}\n")
    assert list(lazy_load(doc, yaml.SafeLoader, lazy_ctor)) == [{"station": 3}]
    assert doc == {
        "primary": {"station": 1},
        "backup": {"station": 1},
        "late": {"station": 3},
    }
    assert opens.count(str(tmp_path / "a.yml")) == 1


def test_shared_container_and_self_reference(lazy_ctor, tmp_path):
    doc = yaml.load(
        "root: &r\n  slot: !inc a.yml\n  loop: *r\ncopy: *r\n",
        yaml.SafeLoader,
    )
    write(tmp_path / "a.yml", "{station: 1}\n")

    assert list(lazy_load(doc, yaml.SafeLoader, lazy_ctor)) == [{"station": 1}]
    assert doc["root"] is doc["copy"]
    assert doc["root"]["loop"] is doc["root"]
    assert doc["root"]["slot"] == {"station": 1}


def test_independent_slots_get_independent_receipts(lazy_ctor, tmp_path):
    write(tmp_path / "a.yml", "{station: 1}\n")
    doc = yaml.load("a: !inc a.yml\nb: !inc a.yml\n", yaml.SafeLoader)

    receipts = list(lazy_load(doc, yaml.SafeLoader, lazy_ctor))
    assert receipts == [{"station": 1}, {"station": 1}]
    assert receipts[0] is not receipts[1]
    receipts[0]["station"] = 9
    assert doc["b"]["station"] == 1


def test_nested_waits_for_children_and_keeps_borrowed_aliases(lazy_ctor, tmp_path):
    write(tmp_path / "parent.yml", "child: !inc missing.yml\n")
    doc = yaml.load(
        "parent: !inc parent.yml\nborrowed: &b {v: 1}\nuse: *b\n",
        yaml.SafeLoader,
    )

    with pytest.raises(FileNotFoundError):
        list(lazy_load(doc, yaml.SafeLoader, lazy_ctor, nested=True))

    assert isinstance(doc["parent"], data.Data)
    assert doc["borrowed"] is doc["use"]

    write(tmp_path / "missing.yml", "{station: 7}\n")
    assert list(lazy_load(doc, yaml.SafeLoader, lazy_ctor, nested=True)) == [
        {"station": 7},
        {"child": {"station": 7}},
    ]
    assert doc["borrowed"] is doc["use"]


def test_expand_preserves_anchors_and_separates_sites(lazy_ctor, tmp_path):
    write(tmp_path / "a.yml", "station: 1\nalias: &x {k: 1}\nuse: *x\n")
    doc = yaml.load(
        "one: !inc a.yml\ntwo: !inc a.yml\nshare: &s !inc a.yml\nsame: *s\n",
        yaml.SafeLoader,
    )

    result = expand(doc, yaml.SafeLoader, lazy_ctor)
    assert isinstance(doc["one"], data.Data)
    assert result["one"] is not result["two"]
    assert result["share"] is result["same"]
    assert result["one"]["alias"] is result["one"]["use"]
    result["one"]["station"] = 9
    assert result["two"]["station"] == 1


def test_expand_rejects_include_cycles(lazy_ctor, tmp_path):
    write(tmp_path / "a.yml", "next: !inc b.yml\n")
    write(tmp_path / "b.yml", "next: !inc a.yml\n")
    doc = yaml.load("root: !inc a.yml\n", yaml.SafeLoader)

    with pytest.raises(IncludeCycleError) as excinfo:
        expand(doc, yaml.SafeLoader, lazy_ctor)
    assert [path.rsplit("/", 1)[-1] for path in excinfo.value.include_chain] == ["a.yml", "b.yml", "a.yml"]
    assert isinstance(doc["root"], data.Data)


def test_expand_rejects_changed_revision(tmp_path):
    write(tmp_path / "a.yml", "{station: 1}\n")
    write(tmp_path / "b.yml", "{station: 2}\n")
    reads = {}

    def revision_of(fs, path):
        name = path.rsplit("/", 1)[-1]
        reads[name] = reads.get(name, 0) + 1
        if name == "b.yml" and reads[name] > 1:
            return "rev-2"
        return "rev-1"

    ctor = Constructor(base_dir=str(tmp_path), autoload=False, revision_of=revision_of)
    yaml.add_constructor("!inc", ctor, yaml.SafeLoader)
    try:
        doc = yaml.load("a: !inc a.yml\nb: !inc b.yml\n", yaml.SafeLoader)
        with pytest.raises(IncludeSnapshotError) as excinfo:
            ctor.expand(doc, yaml.SafeLoader, source="main.yml")
        assert excinfo.value.path.endswith("b.yml")
        assert isinstance(doc["a"], data.Data)
    finally:
        yaml.SafeLoader.yaml_constructors.pop("!inc", None)


def test_lazy_first_claim_reads_only_its_dependency(lazy_ctor, tmp_path):
    write(tmp_path / "first.yml", "{station: 1}\n")
    doc = yaml.load(
        "first: !inc first.yml\n" + "".join(f"pending{i}: !inc missing{i}.yml\n" for i in range(50)),
        yaml.SafeLoader,
    )
    opened = []
    original_open = lazy_ctor.fs.open

    def counting_open(path, *args, **kwargs):
        opened.append(path)
        return original_open(path, *args, **kwargs)

    lazy_ctor.fs.open = counting_open
    receipts = lazy_load(doc, yaml.SafeLoader, lazy_ctor)
    assert next(receipts) == {"station": 1}
    receipts.close()

    assert opened == [str(tmp_path / "first.yml")]
    assert isinstance(doc["pending0"], data.Data)
