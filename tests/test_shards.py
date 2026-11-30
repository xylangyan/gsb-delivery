import json
import pathlib
import subprocess

import pytest
import sqlite_utils
from click.testing import CliRunner

from git_history.cli import cli
from git_history.shards import SimulatedWriteFailure, process_shards

GIT_COMMIT = [
    "-c",
    "user.name='Tests'",
    "-c",
    "user.email='actions@users.noreply.github.com'",
    "-c",
    "commit.gpgsign=false",
    "commit",
]

HEADER = "sku,qty\n"
EAST = "warehouse/east.csv"
WEST = "warehouse/west.csv"
RETURNS = "warehouse/returns.csv"
SHARDS = [
    EAST + ":required",
    WEST + ":required",
    RETURNS + ":optional",
]


def git(repo_dir, *args, check=True):
    return subprocess.run(
        ["git", *args], cwd=str(repo_dir), check=check, capture_output=True, text=True
    )


def write_shard(repo_dir, path, rows):
    full = repo_dir / path
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_text(HEADER + "".join("{},{}\n".format(*row) for row in rows), "utf-8")


def commit(repo_dir, message):
    git(repo_dir, "add", "-A")
    git(repo_dir, *(GIT_COMMIT + ["-m", message]))


def make_warehouse_repo(tmpdir):
    """Release line covering a move, a move-back with a value change, a
    withdrawal and a reappearance, with header-only and missing shards."""
    repo_dir = pathlib.Path(tmpdir) / "warehouse"
    repo_dir.mkdir()
    git(repo_dir, "init", "-q", "-b", "main")
    git(repo_dir, "config", "user.email", "t@example.com")
    git(repo_dir, "config", "user.name", "Tests")

    # c1: SKU-1 and SKU-2 in east; west has a header but no data; the optional
    # returns shard does not exist in the tree at all.
    write_shard(repo_dir, EAST, [("SKU-1", 10), ("SKU-2", 5)])
    write_shard(repo_dir, WEST, [])
    commit(repo_dir, "c1-east")

    # c2: SKU-1 transfers east -> west with unchanged business values.
    write_shard(repo_dir, EAST, [("SKU-2", 5)])
    write_shard(repo_dir, WEST, [("SKU-1", 10)])
    commit(repo_dir, "c2-move-west")

    # c3: SKU-1 transfers back to east and its quantity changes (one revision).
    write_shard(repo_dir, EAST, [("SKU-1", 25), ("SKU-2", 5)])
    write_shard(repo_dir, WEST, [])
    commit(repo_dir, "c3-move-back-qty")

    # c4: both keys disappear from the snapshot -> two withdrawals.
    write_shard(repo_dir, EAST, [])
    write_shard(repo_dir, WEST, [])
    commit(repo_dir, "c4-withdraw")

    # c5: SKU-1 reappears with unchanged values, reattaching to its history.
    write_shard(repo_dir, EAST, [("SKU-1", 25)])
    write_shard(repo_dir, WEST, [])
    commit(repo_dir, "c5-return")

    return repo_dir


def run_cli(db_path, repo_dir, *extra, branch="main"):
    runner = CliRunner()
    return runner.invoke(
        cli,
        [
            "shards",
            str(db_path),
            "--repo",
            str(repo_dir),
            "--branch",
            branch,
            "--id",
            "sku",
            "--silent",
        ]
        + [arg for shard in SHARDS for arg in ("--shard", shard)]
        + list(extra),
        catch_exceptions=False,
    )


@pytest.fixture
def warehouse(tmpdir):
    return make_warehouse_repo(tmpdir)


def test_shards_full_history(warehouse, tmpdir):
    db_path = pathlib.Path(tmpdir) / "history.db"
    result = run_cli(db_path, warehouse)
    assert result.exit_code == 0

    db = sqlite_utils.Database(db_path)
    # Every commit on the first-parent chain was accepted exactly once.
    commit_hashes = [
        line.split()[0]
        for line in git(warehouse, "log", "--pretty=format:%H", "--topo-order").stdout.splitlines()
    ]
    assert [r["hash"] for r in db["commits"].rows] == list(reversed(commit_hashes))
    assert db["commits"].count == 5

    # Two logical items, each with a stable identity across withdraw / return.
    item_ids = {r["sku"]: r["_item_id"] for r in db["item"].rows if r["sku"]}
    assert set(item_ids) == {"SKU-1", "SKU-2"}

    versions = list(
        db.query(
            "select i.sku, v._version, v.qty from item_version v "
            "join item i on i._id = v._item order by i.sku, v._version"
        )
    )
    # SKU-1: initial version, then exactly one revision for the quantity change.
    # SKU-2 never changes, so it keeps a single version.
    assert versions == [
        {"sku": "SKU-1", "_version": 1, "qty": "10"},
        {"sku": "SKU-1", "_version": 2, "qty": "25"},
        {"sku": "SKU-2", "_version": 1, "qty": "5"},
    ]

    changed = list(
        db.query(
            "select i.sku, v._version, group_concat(c.name) as cols "
            "from item_version v "
            "join item i on i._id = v._item "
            "left join item_changed ch on ch.item_version = v._id "
            "left join columns c on c.id = ch.column "
            "group by v._id order by i.sku, v._version"
        )
    )
    changed = [
        {"sku": r["sku"], "_version": r["_version"], "cols": ",".join(sorted(r["cols"].split(",")))}
        for r in changed
    ]
    assert changed == [
        {"sku": "SKU-1", "_version": 1, "cols": "qty,sku"},
        {"sku": "SKU-1", "_version": 2, "cols": "qty"},
        {"sku": "SKU-2", "_version": 1, "cols": "qty,sku"},
    ]


def test_shards_origin_ledger_records_moves_and_withdrawals(warehouse, tmpdir):
    db_path = pathlib.Path(tmpdir) / "history.db"
    assert run_cli(db_path, warehouse).exit_code == 0
    db = sqlite_utils.Database(db_path)

    ledger = list(
        db.query(
            "select c.hash, i.sku, o._version, o.path, o.source_row "
            "from item_origin o "
            "join commits c on c.id = o._commit "
            "join item i on i._id = o._item "
            "order by o._id"
        )
    )
    messages = [
        git(warehouse, "log", "-1", "--format=%s", h).stdout.strip()
        for h in (row["hash"] for row in ledger)
    ]
    by_message = {}
    for row, message in zip(ledger, messages):
        by_message.setdefault(message, []).append(row)

    c1 = by_message["c1-east"]
    assert {(r["sku"], r["path"], r["source_row"], r["_version"]) for r in c1} == {
        ("SKU-1", EAST, 1, 1),
        ("SKU-2", EAST, 2, 1),
    }

    # The east -> west move with identical values refreshes provenance only:
    # no new version is created.
    c2 = by_message["c2-move-west"]
    sku1_c2 = next(r for r in c2 if r["sku"] == "SKU-1")
    assert sku1_c2["path"] == WEST
    assert sku1_c2["source_row"] == 1
    assert sku1_c2["_version"] == 1
    assert db["item_version"].count == 3

    # Moving back with a quantity change keeps the same item but bumps version.
    c3 = by_message["c3-move-back-qty"]
    sku1_c3 = next(r for r in c3 if r["sku"] == "SKU-1")
    assert sku1_c3["path"] == EAST
    assert sku1_c3["_version"] == 2

    # Withdrawals are recorded as provenance rows with no source location.
    c4 = by_message["c4-withdraw"]
    assert {r["sku"] for r in c4} == {"SKU-1", "SKU-2"}
    assert all(r["path"] is None and r["source_row"] is None for r in c4)

    # The reappearance reattaches to the original key's version history: every
    # provenance row for SKU-1 points at the same stable item identity.
    c5 = by_message["c5-return"]
    sku1_c5 = next(r for r in c5 if r["sku"] == "SKU-1")
    assert sku1_c5["path"] == EAST
    assert sku1_c5["_version"] == 2
    sku1_item_ids = {
        r["_item"]
        for r in db.query(
            "select o._item from item_origin o join item i on i._id = o._item "
            "where i.sku = 'SKU-1'"
        )
    }
    assert len(sku1_item_ids) == 1
    # SKU-2 stays withdrawn: no new provenance row for it in c5.
    assert not any(r["sku"] == "SKU-2" for r in c5)


def test_shards_ignore_physical_working_tree(warehouse, tmpdir):
    # Delete the shards from the working tree. Judgement must come entirely
    # from the committed Git trees, so the result is unchanged.
    for shard in (EAST, WEST):
        (warehouse / shard).unlink()
    db_path = pathlib.Path(tmpdir) / "history.db"
    result = run_cli(db_path, warehouse)
    assert result.exit_code == 0
    db = sqlite_utils.Database(db_path)
    assert db["commits"].count == 5
    assert db["item_version"].count == 3
    assert db["item_origin"].count == 9


def test_shards_duplicate_key_names_both_sources(warehouse, tmpdir):
    # A separate test line whose tip commit repeats a key across two shards.
    git(warehouse, "checkout", "-q", "-b", "dup")
    write_shard(warehouse, EAST, [("SKU-9", 7)])
    write_shard(warehouse, WEST, [("SKU-9", 7)])  # identical business values
    commit(warehouse, "dup-commit")
    dup_hash = git(warehouse, "rev-parse", "HEAD").stdout.strip()
    git(warehouse, "checkout", "-q", "main")

    db_path = pathlib.Path(tmpdir) / "dup.db"
    result = run_cli(db_path, warehouse, branch="dup")
    assert result.exit_code == 1
    # The error names the commit, both shard paths and both data row numbers.
    assert dup_hash in result.output
    assert "warehouse/east.csv:1" in result.output
    assert "warehouse/west.csv:1" in result.output

    # Reopening the database shows only the last fully-accepted commit.
    db = sqlite_utils.Database(db_path)
    assert db["commits"].count == 5
    assert dup_hash not in {r["hash"] for r in db["commits"].rows}
    assert not list(db.query("select 1 from item where sku = 'SKU-9'"))
    assert db["item_origin"].count == 9


def test_shards_missing_required_shard_errors(warehouse, tmpdir):
    db_path = pathlib.Path(tmpdir) / "missing.db"
    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "shards",
            str(db_path),
            "--repo",
            str(warehouse),
            "--id",
            "sku",
            "--silent",
            "--shard",
            EAST + ":required",
            "--shard",
            "warehouse/ghost.csv:required",
        ],
        catch_exceptions=False,
    )
    assert result.exit_code == 1
    assert "required shard is missing" in result.output
    assert "warehouse/ghost.csv" in result.output


def test_shards_bad_shard_spec(warehouse, tmpdir):
    db_path = pathlib.Path(tmpdir) / "bad.db"
    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "shards",
            str(db_path),
            "--repo",
            str(warehouse),
            "--id",
            "sku",
            "--shard",
            EAST + ":loud",
        ],
    )
    assert result.exit_code != 0
    assert "'required' or 'optional'" in result.output


def test_shards_failed_commit_leaves_nothing_and_reruns_clean(warehouse, tmpdir):
    db_path = pathlib.Path(tmpdir) / "failure.db"
    specs = [
        {"path": EAST, "missing": "required"},
        {"path": WEST, "missing": "required"},
        {"path": RETURNS, "missing": "optional"},
    ]

    db = sqlite_utils.Database(db_path)
    # The later shard's write fails midway through the very first commit.
    with pytest.raises(SimulatedWriteFailure):
        process_shards(
            db,
            warehouse,
            "main",
            specs,
            ["sku"],
            "item",
            show_progress=False,
            fail_after_shard=WEST,
        )
    db.conn.close()

    # Reopen the original database: no accepted marker, version or provenance.
    reopened = sqlite_utils.Database(db_path)
    assert not reopened["commits"].exists() or reopened["commits"].count == 0
    assert not reopened["item_version"].exists()
    assert not reopened["item_origin"].exists()
    reopened.conn.close()

    # Re-running the same commit ingests the whole line in a single pass.
    db2 = sqlite_utils.Database(db_path)
    process_shards(db2, warehouse, "main", specs, ["sku"], "item", show_progress=False)
    assert db2["commits"].count == 5
    assert db2["item_version"].count == 3
    assert db2["item_origin"].count == 9

    # A further run is an idempotent no-op resume.
    process_shards(db2, warehouse, "main", specs, ["sku"], "item", show_progress=False)
    assert db2["commits"].count == 5
    assert db2["item_origin"].count == 9


def test_shards_resume_after_new_commits(warehouse, tmpdir):
    db_path = pathlib.Path(tmpdir) / "resume.db"
    assert run_cli(db_path, warehouse).exit_code == 0
    db = sqlite_utils.Database(db_path)
    assert db["commits"].count == 5

    # Add another commit, then resume: only the new commit is processed.
    write_shard(warehouse, EAST, [("SKU-1", 25), ("SKU-3", 9)])
    commit(warehouse, "c6-new-item")
    assert run_cli(db_path, warehouse).exit_code == 0
    assert db["commits"].count == 6
    rows = list(db.query("select sku, _version from item_version where sku='SKU-3'"))
    assert rows == [{"sku": "SKU-3", "_version": 1}]


def test_shards_full_versions_with_custom_namespace(warehouse, tmpdir):
    db_path = pathlib.Path(tmpdir) / "ns.db"
    result = run_cli(db_path, warehouse, "--namespace", "stock", "--full-versions")
    assert result.exit_code == 0
    db = sqlite_utils.Database(db_path)
    # The namespace drives every table name, including the provenance ledger.
    assert {"stock", "stock_version", "stock_origin", "commits", "namespaces"} <= set(
        db.table_names()
    )
    versions = list(db.query("select sku, qty from stock_version order by _id"))
    # Full copies: every version carries all business columns.
    assert versions == [
        {"sku": "SKU-1", "qty": "10"},
        {"sku": "SKU-2", "qty": "5"},
        {"sku": "SKU-1", "qty": "25"},
    ]
    # Full-versions mode records no changed-column rows (same as `file`).
    assert not db["stock_changed"].exists()
    assert db["stock_origin"].count == 9


def test_shards_composite_key(tmpdir):
    # Two columns together form the key; same sku in a different batch is a
    # distinct item, while an unchanged row moving shards gets no new version.
    repo_dir = pathlib.Path(tmpdir) / "composite"
    repo_dir.mkdir()
    git(repo_dir, "init", "-q", "-b", "main")
    git(repo_dir, "config", "user.email", "t@example.com")
    git(repo_dir, "config", "user.name", "Tests")
    header = "sku,batch,qty\n"
    (repo_dir / EAST).parent.mkdir(parents=True, exist_ok=True)
    (repo_dir / EAST).write_text(header + "SKU-1,B1,10\nSKU-1,B2,4\n", "utf-8")
    (repo_dir / WEST).write_text(header, "utf-8")
    commit(repo_dir, "c1")
    # B1 moves to west unchanged; B2 stays in east.
    (repo_dir / EAST).write_text(header + "SKU-1,B2,4\n", "utf-8")
    (repo_dir / WEST).write_text(header + "SKU-1,B1,10\n", "utf-8")
    commit(repo_dir, "c2")

    db_path = pathlib.Path(tmpdir) / "composite.db"
    runner = CliRunner()
    result = runner.invoke(
        cli,
        [
            "shards",
            str(db_path),
            "--repo",
            str(repo_dir),
            "--id",
            "sku",
            "--id",
            "batch",
            "--silent",
            "--shard",
            EAST + ":required",
            "--shard",
            WEST + ":required",
        ],
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    db = sqlite_utils.Database(db_path)
    # Two distinct composite items, neither changed in value -> one version each.
    assert db["item"].count == 2
    assert db["item_version"].count == 2
    moved = list(
        db.query(
            "select i.sku, i.batch, o.path, o.source_row from item_origin o "
            "join item i on i._id = o._item where o.path = ?",
            [WEST],
        )
    )
    assert moved == [{"sku": "SKU-1", "batch": "B1", "path": WEST, "source_row": 1}]


def test_legacy_file_command_still_works(warehouse, tmpdir):
    # The original single-file command and its output remain available.
    payload = warehouse / "items.json"
    payload.write_text(json.dumps([{"id": 1, "name": "Gin"}]), "utf-8")
    git(warehouse, "add", "items.json")
    git(warehouse, *(GIT_COMMIT + ["-m", "legacy-file"]))
    runner = CliRunner()
    db_path = pathlib.Path(tmpdir) / "legacy.db"
    result = runner.invoke(
        cli,
        [
            "file",
            str(db_path),
            "items.json",
            "--repo",
            str(warehouse),
            "--id",
            "id",
        ],
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    db = sqlite_utils.Database(db_path)
    assert {"item", "item_version", "commits", "namespaces"} <= set(db.table_names())
    assert [r["name"] for r in db["item_version"].rows] == ["Gin"]
    assert "shards" in cli.commands and "file" in cli.commands
