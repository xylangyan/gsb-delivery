"""Round-trip tests for deferred include statements with `flatten` and open parameters."""

import fsspec
import pytest
import yaml

from yaml_include import Constructor, Data, Representer, load

from ._internal import YAML_DUMPERS, YAML_LOADERS
from .conftest import YAML_INCLUDE_TAG, cleanup_constructor, cleanup_representer


class RecordingFileSystem:
    """Minimal local-filesystem wrapper that records open calls."""

    def __init__(self):
        self.inner = fsspec.filesystem("file")
        self.open_calls = []

    def glob(self, path, **kwargs):
        return self.inner.glob(path, **kwargs)

    def open(self, path, *args, **kwargs):
        self.open_calls.append((path, args, kwargs))
        return self.inner.open(path, *args, **kwargs)


@pytest.fixture(scope="module")
def round_trip_constructor(test_data_dir):
    ctor = Constructor(base_dir=str(test_data_dir / "include4.d"), autoload=False)
    for loader_cls in YAML_LOADERS:
        yaml.add_constructor(YAML_INCLUDE_TAG, ctor, loader_cls)
    for dumper_cls in YAML_DUMPERS:
        yaml.add_representer(Data, Representer("inc"), dumper_cls)

    yield ctor

    cleanup_constructor(YAML_INCLUDE_TAG, YAML_LOADERS)
    cleanup_representer(Data, YAML_DUMPERS)


def _dump_and_reload(obj, loader_cls, dumper_cls):
    dumped = yaml.dump(obj, Dumper=dumper_cls)
    return dumped, yaml.load(dumped, loader_cls)


@pytest.mark.unit
@pytest.mark.parametrize("loader_cls", YAML_LOADERS, ids=lambda cls: cls.__name__)
@pytest.mark.parametrize("dumper_cls", YAML_DUMPERS, ids=lambda cls: cls.__name__)
def test_flatten_and_alias_survive_round_trip(round_trip_constructor, test_data_dir, loader_cls, dumper_cls):
    """A flatten declaration stays one pending declaration through dump/load and expands flat."""
    main_manifest = test_data_dir / "include4.d" / "main.yaml"
    d0 = yaml.load(main_manifest.read_text(), loader_cls)
    assert isinstance(d0["items"], Data)
    assert d0["items"].flatten is True
    assert d0["items"] is d0["alias"]

    dumped, d1 = _dump_and_reload(d0, loader_cls, dumper_cls)
    assert "flatten: true" in dumped
    assert isinstance(d1["items"], Data)
    assert d1["items"].flatten is True
    assert d1["items"].urlpath == "main.d/*.yml"
    assert d1["items"] is d1["alias"]

    result = load(d1, loader_cls, round_trip_constructor, nested=True)
    assert result["items"] == ["A1", "A2", "B1"]
    assert result["alias"] == ["A1", "A2", "B1"]


@pytest.mark.unit
@pytest.mark.parametrize("loader_cls", YAML_LOADERS, ids=lambda cls: cls.__name__)
@pytest.mark.parametrize("dumper_cls", YAML_DUMPERS, ids=lambda cls: cls.__name__)
def test_flatten_false_keeps_file_groups(round_trip_constructor, loader_cls, dumper_cls):
    """An explicit flatten=false declaration keeps the per-file grouping."""
    yaml_string = 'items: !inc {urlpath: "main.d/*.yml", flatten: false}'
    d0 = yaml.load(yaml_string, loader_cls)
    assert isinstance(d0["items"], Data)
    assert d0["items"].flatten is False

    dumped, d1 = _dump_and_reload(d0, loader_cls, dumper_cls)
    assert d1["items"].flatten is False

    result = load(d1, loader_cls, round_trip_constructor, nested=True)
    assert result["items"] == [["A1", "A2"], ["B1"]]


@pytest.mark.unit
@pytest.mark.parametrize("loader_cls", YAML_LOADERS, ids=lambda cls: cls.__name__)
@pytest.mark.parametrize("dumper_cls", YAML_DUMPERS, ids=lambda cls: cls.__name__)
def test_sub_manifest_round_trip_uses_open_params(round_trip_constructor, test_data_dir, loader_cls, dumper_cls):
    """The sub-manifest's flatten and open parameters survive and are actually used."""
    yaml_string = 'values: !inc {urlpath: "sub.d/values.d/*.yml", flatten: true, open: {mode: r}}'

    d0 = yaml.load(yaml_string, loader_cls)
    assert isinstance(d0["values"], Data)
    assert d0["values"].flatten is True
    assert d0["values"].mapping_params == {"open": {"mode": "r"}}

    dumped, d1 = _dump_and_reload(d0, loader_cls, dumper_cls)
    assert d1["values"].flatten is True
    assert d1["values"].mapping_params == {"open": {"mode": "r"}}

    fs = RecordingFileSystem()
    ctor = Constructor(fs=fs, base_dir=str(test_data_dir / "include4.d"), autoload=False)
    result = load(d1, loader_cls, ctor, nested=True)
    assert result["values"] == ["N1", "N2", "N3"]

    leaf_calls = [call for call in fs.open_calls if "values.d" in call[0]]
    assert len(leaf_calls) == 2
    assert all(call[2].get("mode") == "r" for call in leaf_calls)


@pytest.mark.unit
@pytest.mark.parametrize("loader_cls", YAML_LOADERS, ids=lambda cls: cls.__name__)
@pytest.mark.parametrize("dumper_cls", YAML_DUMPERS, ids=lambda cls: cls.__name__)
def test_second_manifest_nested_round_trip(round_trip_constructor, test_data_dir, loader_cls, dumper_cls):
    """A manifest including a sub-manifest with another `!inc` survives dump/load."""
    main_manifest = test_data_dir / "include4.d" / "main2.yaml"
    d0 = yaml.load(main_manifest.read_text(), loader_cls)

    dumped, d1 = _dump_and_reload(d0, loader_cls, dumper_cls)
    assert isinstance(d1["root"], Data)
    assert d1["root"].urlpath == "sub.d/sub.yaml"

    ctor = Constructor(base_dir=str(test_data_dir / "include4.d"), autoload=False)
    result = load(d1, loader_cls, ctor, nested=True)
    assert result["root"] == {"values": ["N1", "N2", "N3"]}


@pytest.mark.unit
@pytest.mark.parametrize("loader_cls", YAML_LOADERS, ids=lambda cls: cls.__name__)
@pytest.mark.parametrize("dumper_cls", YAML_DUMPERS, ids=lambda cls: cls.__name__)
def test_sub_manifest_dump_round_trip_uses_open_params(round_trip_constructor, test_data_dir, loader_cls, dumper_cls):
    """Dumping and reloading the sub-manifest directly also keeps flatten and open parameters."""
    sub_manifest = test_data_dir / "include4.d" / "sub.d" / "sub.yaml"
    d0 = yaml.load(sub_manifest.read_text(), loader_cls)

    dumped, d1 = _dump_and_reload(d0, loader_cls, dumper_cls)
    assert d1["values"].flatten is True
    assert d1["values"].mapping_params == {"open": {"mode": "r"}}

    fs = RecordingFileSystem()
    ctor = Constructor(fs=fs, base_dir=str(test_data_dir / "include4.d"), autoload=False)
    result = load(d1, loader_cls, ctor, nested=True)
    assert result["values"] == ["N1", "N2", "N3"]

    leaf_calls = [call for call in fs.open_calls if "values.d" in call[0]]
    assert len(leaf_calls) == 2
    assert all(call[2].get("mode") == "r" for call in leaf_calls)
