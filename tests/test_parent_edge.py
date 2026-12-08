"""Tests for true Git parent-edge diffing and the typed field audit trail."""

from click.testing import CliRunner
from git_history import cli as gh_cli
from git_history.cli import cli
from git_history.utils import decode_field_value, value_kind
import json
import sqlite_utils
import subprocess
import tracemalloc


GIT = ["git", "-c", "user.name='Tests'", "-c", "user.email='t@example.com'"]


def run(*args, cwd):
    subprocess.check_call(GIT + list(args), cwd=str(cwd))


def write_json(path, value):
    path.write_text(json.dumps(value), "utf-8")


def init_repo(path):
    if not path.check(dir=True):
        path.mkdir()
    run("init", cwd=path)
    run("checkout", "-qb", "main", cwd=path)
    return path


def field_rows(db):
    return list(
        db.query(
            """
            select v._version as version, c.name as column_name,
                   f.kind, f.value, f.changed
            from item_version_field f
            join columns c on f.column = c.id
            join item_version v on f.item_version = v._id
            order by v._version, c.name
            """
        )
    )


def test_explicit_null_absence_and_unchanged_are_distinct(tmpdir):
    repo = init_repo(tmpdir / "repo")
    write_json(
        repo / "f.json",
        [{"id": 1, "a": "x", "b": None, "c": 1}],
    )
    run("add", "f.json", cwd=repo)
    run("commit", "-qm", "v1", cwd=repo)
    # b stays explicit null, c is unchanged, a is deleted (absent)
    write_json(repo / "f.json", [{"id": 1, "b": None, "c": 1}])
    run("commit", "-qam", "v2", cwd=repo)

    db_path = tmpdir / "db.db"
    result = CliRunner().invoke(
        cli,
        ["file", str(db_path), "f.json", "--repo", str(repo), "--id", "id",
         "--silent"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    db = sqlite_utils.Database(str(db_path))
    by_version = {}
    for row in field_rows(db):
        by_version.setdefault(row["version"], {})[row["column_name"]] = row

    v2 = by_version[2]
    assert v2["a"]["kind"] == "absent"
    assert v2["a"]["changed"] == 1
    assert v2["b"]["kind"] == "null"
    assert v2["b"]["changed"] == 0
    assert v2["c"]["kind"] == "integer"
    assert v2["c"]["value"] == "1"
    assert v2["c"]["changed"] == 0


def test_same_text_different_types_are_different_things(tmpdir):
    repo = init_repo(tmpdir / "repo")
    write_json(repo / "f.json", [{"id": 1, "v": 1, "flag": True, "tags": [1]}])
    run("add", "f.json", cwd=repo)
    run("commit", "-qm", "v1", cwd=repo)
    # Same rendered text, different JSON types: 1 -> "1", true -> "true",
    # [1] -> the literal string "[1]"
    write_json(
        repo / "f.json",
        [{"id": 1, "v": "1", "flag": "true", "tags": "[1]"}],
    )
    run("commit", "-qam", "v2", cwd=repo)

    db_path = tmpdir / "db.db"
    result = CliRunner().invoke(
        cli,
        ["file", str(db_path), "f.json", "--repo", str(repo), "--id", "id",
         "--silent"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    db = sqlite_utils.Database(str(db_path))
    v2 = {r["column_name"]: r for r in field_rows(db) if r["version"] == 2}
    assert v2["v"]["kind"] == "text"
    assert v2["v"]["changed"] == 1
    assert v2["flag"]["kind"] == "text"
    assert v2["flag"]["changed"] == 1
    assert v2["tags"]["kind"] == "text"
    assert v2["tags"]["changed"] == 1

    # Reconstruction restores the real types at every version
    item_id = list(db.query("select _item_id from item"))[0]["_item_id"]
    states = gh_cli.reconstruct_item_states(db, "item", item_id)
    assert states[0][2] == {"id": 1, "v": 1, "flag": True, "tags": [1]}
    assert states[1][2] == {"id": 1, "v": "1", "flag": "true", "tags": "[1]"}


def test_value_kind_helpers():
    assert value_kind(None) == "null"
    assert value_kind(True) == "boolean"
    assert value_kind(1) == "integer"
    assert value_kind(1.5) == "float"
    assert value_kind("x") == "text"
    assert value_kind([1]) == "json"
    assert decode_field_value("boolean", "false") is False
    assert decode_field_value("integer", "7") == 7
    assert decode_field_value("json", "[1]") == [1]


def build_merge_repo(path):
    repo = init_repo(path)
    write_json(repo / "f.json", [{"id": 1, "v": 0}])
    run("add", "f.json", cwd=repo)
    run("commit", "-qm", "base", cwd=repo)

    run("checkout", "-qb", "feature", cwd=repo)
    write_json(repo / "f.json", [{"id": 1, "v": 2}])
    run("commit", "-qam", "feature", cwd=repo)
    feature_head = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=str(repo)
    ).decode().strip()

    run("checkout", "-q", "main", cwd=repo)
    write_json(repo / "f.json", [{"id": 1, "v": 1}])
    run("commit", "-qam", "mainline", cwd=repo)
    main_head = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=str(repo)
    ).decode().strip()

    # Merge tree deliberately equals the feature (second parent) tree
    run("merge", "-q", "--no-ff", "feature", "-m", "merge", "-X", "theirs",
        cwd=repo)
    merge_head = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=str(repo)
    ).decode().strip()
    return repo, {"base": None, "mainline": main_head,
                  "feature": feature_head, "merge": merge_head}


def test_parent_edges_recorded_and_selectable(tmpdir):
    repo, heads = build_merge_repo(tmpdir / "repo")

    def import_with(parent):
        db_path = tmpdir / "edge{}.db".format(parent)
        result = CliRunner().invoke(
            cli,
            ["file", str(db_path), "f.json", "--repo", str(repo), "--id", "id",
             "--parent", str(parent), "--silent"],
            catch_exceptions=False,
        )
        assert result.exit_code == 0
        return sqlite_utils.Database(str(db_path))

    db0, db1 = import_with(0), import_with(1)

    edge0 = {r["commit_hash"]: r["parent_hash"] for r in db0.query(
        "select commit_hash, parent_hash from item_edge")}
    edge1 = {r["commit_hash"]: r["parent_hash"] for r in db1.query(
        "select commit_hash, parent_hash from item_edge")}

    # The merge commit points at a different parent under each selection
    assert edge0[heads["merge"]] == heads["mainline"]
    assert edge1[heads["merge"]] == heads["feature"]

    # First parent: merge changes v 1 -> 2, so a fourth version is recorded
    assert db0["item_version"].count == 4
    # Second parent: merge tree equals the feature tree, so no extra version
    assert db1["item_version"].count == 3

    # The edges command prints the same parent hashes
    output = CliRunner().invoke(gh_cli.edges, [str(tmpdir / "edge1.db")]).output
    assert heads["feature"] in output
    assert heads["mainline"] in output


def test_out_of_order_commits_use_topo_order_not_timestamps(tmpdir):
    import os

    repo = init_repo(tmpdir / "repo")
    write_json(repo / "f.json", [{"id": 1, "v": 0}])
    run("add", "f.json", cwd=repo)
    run("commit", "-qm", "first", cwd=repo)
    # Second commit is back-dated to before the first one
    write_json(repo / "f.json", [{"id": 1, "v": 1}])
    run("add", "f.json", cwd=repo)
    env = dict(os.environ)
    env["GIT_AUTHOR_DATE"] = "2000-01-01T00:00:00"
    env["GIT_COMMITTER_DATE"] = "2000-01-01T00:00:00"
    subprocess.check_call(
        GIT + ["commit", "-m", "backdated"], cwd=str(repo), env=env
    )

    db_path = tmpdir / "db.db"
    result = CliRunner().invoke(
        cli,
        ["file", str(db_path), "f.json", "--repo", str(repo), "--id", "id",
         "--silent"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    db = sqlite_utils.Database(str(db_path))
    # Topological order still yields 0 then 1 despite the back-date
    values = [
        json.loads(r["value"])
        for r in db.query(
            """
            select f.value from item_version_field f
            join columns c on f.column = c.id
            where c.name = 'v' order by f.item_version
            """
        )
    ]
    assert values == [0, 1]


def test_repeated_import_is_idempotent(tmpdir):
    repo = init_repo(tmpdir / "repo")
    write_json(repo / "f.json", [{"id": 1, "v": 0}])
    run("add", "f.json", cwd=repo)
    run("commit", "-qm", "v1", cwd=repo)
    write_json(repo / "f.json", [{"id": 1, "v": 1}])
    run("commit", "-qam", "v2", cwd=repo)

    db_path = tmpdir / "db.db"
    args = ["file", str(db_path), "f.json", "--repo", str(repo), "--id", "id",
            "--silent"]
    runner = CliRunner()
    for _ in range(3):
        result = runner.invoke(cli, args, catch_exceptions=False)
        assert result.exit_code == 0

    db = sqlite_utils.Database(str(db_path))
    assert db["commits"].count == 2
    assert db["item_version"].count == 2
    # v1 sets id + v (2 changed columns), v2 changes v only (1)
    assert db["item_version_field"].count == 4
    assert db["item_changed"].count == 3


def test_parent_edge_reads_and_memory_budget(tmpdir, monkeypatch):
    repo = init_repo(tmpdir / "repo")
    # A linear history with exactly 10 merge second-parent edges. The feature
    # branches are cut from the base, so their heads are never the previously
    # yielded commit: every second-parent edge is non-adjacent and forces one
    # explicit parent read, which must stay under one tenth of a full replay.
    item_count = 3
    write_json(repo / "f.json", [{"id": i, "v": 0} for i in range(item_count)])
    run("add", "f.json", cwd=repo)
    run("commit", "-qm", "base", cwd=repo)
    base_rev = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=str(repo)
    ).decode().strip()

    # Pre-create the old feature branches off the base
    merge_edges = 10
    for n in range(merge_edges):
        run("branch", "feat{}".format(n), base_rev, cwd=repo)

    # >100 commits total so the 10 parent-edge reads stay under 10% of a
    # full replay, while small blobs keep the unit test quick.
    linear_commits = 110
    for n in range(linear_commits):
        write_json(repo / "f.json",
                   [{"id": i, "v": n + 1} for i in range(item_count)])
        run("commit", "-qam", "linear{}".format(n), cwd=repo)

    for n in range(merge_edges):
        run("checkout", "-q", "feat{}".format(n), cwd=repo)
        write_json(repo / "f.json",
                   [{"id": i, "v": 9000 + n} for i in range(item_count)])
        run("commit", "-qam", "feat{}".format(n), cwd=repo)
        run("checkout", "-q", "main", cwd=repo)
        run("merge", "-q", "--no-ff", "feat{}".format(n),
            "-m", "merge{}".format(n), "-X", "theirs", cwd=repo)

    reads = {"commit": [], "parent": []}
    original = gh_cli.read_blob_bytes

    def tracking_read(repo_obj, relative_path, commit, purpose="commit"):
        data = original(repo_obj, relative_path, commit, purpose)
        reads[purpose].append(len(data))
        return data

    monkeypatch.setattr(gh_cli, "read_blob_bytes", tracking_read)
    db_path = tmpdir / "big.db"
    tracemalloc.start()
    result = CliRunner().invoke(
        cli,
        ["file", str(db_path), "f.json", "--repo", str(repo), "--id", "id",
         "--parent", "1", "--silent"],
        catch_exceptions=False,
    )
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert result.exit_code == 0

    # Exactly one extra blob read per non-linear edge; a full replay would
    # read every commit blob, so 10 extra reads over ~121 commits is < 10%.
    assert len(reads["parent"]) == merge_edges
    full_replay_bytes = sum(reads["commit"]) + sum(reads["parent"])
    assert sum(reads["parent"]) <= full_replay_bytes / 10

    # Peak query-side memory stays inside the 48 MiB ceiling
    assert peak < 48 * 1024 * 1024

