"""Lazy preview tests - pytest version"""

import json
from textwrap import dedent

import pytest
import yaml

from yaml_include import (
    BodyParseError,
    BodyPending,
    BodyStore,
    Constructor,
    Data,
    Preview,
    PreviewLookupError,
    load,
    parse_path,
)

YAML_INCLUDE_TAG = "!inc"

MASTER_YML = dedent(
    """
    north: !inc north/jobs.yml
    south: !inc south/jobs.yml
    """
).strip()

JOBS_YML = dedent(
    """
    primary: &d !inc {urlpath: "parts/*.json", flatten: true}
    backup: *d
    export: !inc export.yml
    """
).strip()

NORTH_A_R7 = '[{"station":"N1","url":"/n1"}]'
NORTH_A_R8 = '[{"station":"NX","url":"/nx"},{"station":"NY","url":"/ny"}]'
NORTH_B = '[{"station":"N2","url":"/n2"},{"station":"N3","url":"/n3"}]'
SOUTH_A = '[{"station":"S1","url":"/s1"},{"station":"S2","url":"/s2"}]'
SOUTH_B_BROKEN = "["

TABLE = {
    "north/jobs.yml": "j1",
    "south/jobs.yml": "j1",
    "north/parts/a.json": "r7",
    "north/parts/b.json": "b1",
    "south/parts/a.json": "a1",
    "south/parts/b.json": "b1",
    "north/export.yml": "e1",
    "south/export.yml": "e1",
}


class RecordingLoader:
    """Custom loader recording every path it is asked to parse"""

    def __init__(self):
        self.parsed = []

    def __call__(self, urlpath, file, Loader):
        self.parsed.append(urlpath)
        if urlpath.endswith(".json"):
            return json.load(file)
        return yaml.load(file, Loader)


@pytest.fixture
def preview_loader():
    """A dedicated Loader class with an autoload=False !inc constructor"""

    class _PreviewLoader(yaml.Loader):
        pass

    ctor = Constructor(autoload=False)
    yaml.add_constructor(YAML_INCLUDE_TAG, ctor, _PreviewLoader)
    return _PreviewLoader


@pytest.fixture
def preview(preview_loader):
    """The duty-desk scenario: a preview with partially arrived bodies"""
    manifest = yaml.load(MASTER_YML, preview_loader)
    recorder = RecordingLoader()
    prv = Preview(
        manifest,
        base_dir="",
        table=TABLE,
        loader_type=preview_loader,
        custom_loader=recorder,
    )
    prv.feed("north/jobs.yml", "j1", JOBS_YML)
    prv.feed("south/jobs.yml", "j1", JOBS_YML)
    # north a.json pinned at r7: body NOT arrived yet
    prv.feed("north/parts/b.json", "b1", NORTH_B)
    prv.feed("south/parts/a.json", "a1", SOUTH_A)
    prv.feed("south/parts/b.json", "b1", SOUTH_B_BROKEN)
    prv.feed("north/export.yml", "e1", "exported: north")
    prv.feed("south/export.yml", "e1", "exported: south")
    return prv, recorder, manifest


# ===== Scenario: first round of queries =====


def test_first_round(preview):
    prv, recorder, _ = preview
    prv.set("north.primary", [{"station": "N0", "url": "/manual"}])
    prv.set_field("north.backup[1].station", "manual")

    # whole-item replacement: no need to read the original content
    result = prv.query("north.primary[0].station")
    assert result.is_ok
    assert result.value == "N0"
    assert "north/parts/a.json" not in prv.store.opened
    assert "north/parts/b.json" not in prv.store.opened

    # field replacement must confirm the item and field exist: waits for r7
    result = prv.query("north.backup[1].station")
    assert result.is_pending
    assert result.waiting_for == ("north/parts/a.json", "r7")
    result = prv.query("north.backup[1].url")
    assert result.is_pending
    assert result.waiting_for == ("north/parts/a.json", "r7")

    # south station is fully available
    assert prv.query("south.primary[0].station").value == "S1"
    assert prv.query("south.backup[1].station").value == "S2"

    # south a.json opened and parsed exactly once (shared by primary & backup)
    assert prv.store.opened.count("south/parts/a.json") == 1
    assert recorder.parsed.count("south/parts/a.json") == 1
    assert prv.store.opened.count("south/jobs.yml") == 1

    # neither b.json nor export.yml needed to be opened
    assert "north/parts/b.json" not in prv.store.opened
    assert "south/parts/b.json" not in prv.store.opened
    assert "north/export.yml" not in prv.store.opened
    assert "south/export.yml" not in prv.store.opened


# ===== Scenario: bodies arrive later, pinned to immutable versions =====


def test_retry_waits_for_pinned_version(preview):
    prv, _, _ = preview
    prv.set_field("north.backup[1].station", "manual")

    # r8 arrives first: the pinned version is r7, so keep waiting
    prv.feed("north/parts/a.json", "r8", NORTH_A_R8)
    result = prv.query("north.backup[1].station")
    assert result.is_pending
    assert result.waiting_for == ("north/parts/a.json", "r7")
    assert "north/parts/a.json" not in prv.store.opened
    assert "north/parts/b.json" not in prv.store.opened

    # r7 arrives: retry succeeds, north b.json is opened only now
    prv.feed("north/parts/a.json", "r7", NORTH_A_R7)
    assert prv.query("north.backup[1].station").value == "manual"
    assert prv.query("north.backup[1].url").value == "/n2"
    assert prv.store.opened.count("north/parts/a.json") == 1
    assert prv.store.opened.count("north/parts/b.json") == 1

    # cached bodies are not reopened
    assert prv.query("north.backup[0].station").value == "N1"
    assert prv.store.opened.count("north/parts/a.json") == 1
    assert prv.store.opened.count("north/parts/b.json") == 1


# ===== Scenario: parse error and missing field =====


def test_parse_error_and_missing_field(preview):
    prv, _, _ = preview

    result = prv.query("south.backup[2].station")
    assert result.is_error
    assert isinstance(result.error, BodyParseError)
    assert result.error.path == "south/parts/b.json"
    assert result.error.version == "b1"
    assert isinstance(result.error.cause, json.JSONDecodeError)

    result = prv.query("south.primary[1].missing")
    assert result.is_error
    assert isinstance(result.error, PreviewLookupError)
    assert "missing" in str(result.error)

    # already deliverable values stay deliverable; parsed bodies are not reopened
    assert prv.query("south.backup[1].station").value == "S2"
    assert prv.store.opened.count("south/parts/a.json") == 1

    # the parse failure is cached too: no reopen on retry
    assert prv.query("south.backup[2].station").is_error
    assert prv.store.opened.count("south/parts/b.json") == 1


# ===== Replacement is scoped to the exact output location =====


def test_alias_sibling_is_unaffected(preview):
    prv, _, _ = preview
    # primary and backup are the same Data declaration (YAML alias);
    # a field replacement on backup does not leak into primary
    prv.set_field("south.backup[1].station", "patched")
    assert prv.query("south.backup[1].station").value == "patched"
    assert prv.query("south.backup[1].url").value == "/s2"
    assert prv.query("south.primary[1].station").value == "S2"
    assert prv.query("south.primary[1].url").value == "/s2"


def test_whole_item_override_is_unaffected_by_alias(preview):
    prv, _, _ = preview
    prv.set("south.primary", [{"station": "S0", "url": "/manual"}])
    assert prv.query("south.primary[0].station").value == "S0"
    # backup still resolves from the bodies
    assert prv.query("south.backup[0].station").value == "S1"
    assert prv.query("south.backup[1].station").value == "S2"


def test_field_override_requires_existing_field(preview):
    prv, _, _ = preview
    prv.set_field("south.primary[0].missing", "x")
    result = prv.query("south.primary[0].missing")
    assert result.is_error
    assert isinstance(result.error, PreviewLookupError)


# ===== get() raises instead of returning a result object =====


def test_get_raises_body_pending(preview):
    prv, _, _ = preview
    prv.set_field("north.backup[1].station", "manual")
    with pytest.raises(BodyPending) as exc_info:
        prv.get("north.backup[1].station")
    assert exc_info.value.path == "north/parts/a.json"
    assert exc_info.value.version == "r7"


# ===== Nested includes and the custom loader =====


def test_nested_include_and_custom_loader_path(preview):
    prv, recorder, _ = preview
    # export.yml contains a further include, relative to its own directory
    prv.feed("north/export.yml", "e1", "result: !inc parts/b.json")
    assert prv.query("north.export.result[0].station").value == "N2"
    assert prv.query("north.export.result[1].url").value == "/n3"
    # the custom loader saw the actually opened paths
    assert "north/export.yml" in recorder.parsed
    assert "north/parts/b.json" in recorder.parsed


def test_read_options_forwarded_to_open(preview_loader):
    """Include read options reach BodyStore.open unchanged"""

    class SpyingStore(BodyStore):
        def __init__(self, table):
            super().__init__(table)
            self.open_calls = []

        def open(self, path, *args, **kwargs):
            self.open_calls.append((path, args, kwargs))
            return super().open(path, *args, **kwargs)

    manifest = yaml.load(
        dedent(
            """
            single: !inc {urlpath: "conf.yml", mode: "rt"}
            multi: !inc {urlpath: "conf.d/*.yml", glob: {maxdepth: 2}, open: {mode: "rt"}}
            """
        ).strip(),
        preview_loader,
    )
    store = SpyingStore({"conf.yml": "v1", "conf.d/1.yml": "v1", "conf.d/2.yml": "v1"})
    prv = Preview(manifest, table=store, loader_type=preview_loader)
    prv.feed("conf.yml", "v1", "a: 1")
    prv.feed("conf.d/1.yml", "v1", "b: 2")
    prv.feed("conf.d/2.yml", "v1", "c: 3")

    assert prv.query("single.a").value == 1
    assert ("conf.yml", (), {"mode": "rt"}) in store.open_calls

    assert prv.query("multi[1].c").value == 3
    # non-flatten wildcard: only the addressed file is opened
    assert store.opened == ["conf.yml", "conf.d/2.yml"]
    assert ("conf.d/2.yml", (), {"mode": "rt"}) in store.open_calls


# ===== The original manifest is never mutated =====


def test_manifest_still_expandable_the_original_way(preview, preview_loader, tmp_path):
    prv, _, manifest = preview
    prv.set("north.primary", [{"station": "N0", "url": "/manual"}])
    prv.set_field("north.backup[1].station", "manual")
    prv.query("south.primary[0].station")

    # the manifest object still holds untouched Data statements
    assert isinstance(manifest["north"], Data)
    assert isinstance(manifest["south"], Data)
    assert manifest["north"].urlpath == "north/jobs.yml"

    # write the same files to a real directory and expand the original way;
    # note: the classic load() resolves nested includes against the single
    # constructor base_dir, so shared files live at the root there
    for station in ("north", "south"):
        (tmp_path / station).mkdir(parents=True)
        (tmp_path / station / "jobs.yml").write_text(JOBS_YML)
    (tmp_path / "parts").mkdir()
    (tmp_path / "parts" / "a.json").write_text(NORTH_A_R7)
    (tmp_path / "parts" / "b.json").write_text(NORTH_B)
    (tmp_path / "export.yml").write_text("exported: jobs")

    ctor = Constructor(base_dir=str(tmp_path))
    result = load(manifest, preview_loader, ctor, nested=True)
    expected_jobs = {
        "primary": [
            {"station": "N1", "url": "/n1"},
            {"station": "N2", "url": "/n2"},
            {"station": "N3", "url": "/n3"},
        ],
        "backup": [
            {"station": "N1", "url": "/n1"},
            {"station": "N2", "url": "/n2"},
            {"station": "N3", "url": "/n3"},
        ],
        "export": {"exported": "jobs"},
    }
    assert result["north"] == expected_jobs
    assert result["south"] == expected_jobs
    # expansion did not mutate the manifest either
    assert isinstance(manifest["north"], Data)


# ===== Path parsing =====


def test_parse_path():
    assert parse_path("north.backup[1].station") == ("north", "backup", 1, "station")
    assert parse_path("[0]") == (0,)
    assert parse_path("a[0][1]") == ("a", 0, 1)
    assert parse_path("") == ()
    assert parse_path(("north", 1)) == ("north", 1)
    with pytest.raises(ValueError):
        parse_path("a..b")
    with pytest.raises(ValueError):
        parse_path("a[x]")
