from click.testing import CliRunner
import json
import os
import sqlite3
import subprocess
import sqlite_utils

from git_history.cli import cli
from git_history.lines import ingest_catalog

GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "Tests",
    "GIT_AUTHOR_EMAIL": "tests@example.com",
    "GIT_COMMITTER_NAME": "Tests",
    "GIT_COMMITTER_EMAIL": "tests@example.com",
}

CATALOG = "catalog.json"


def git(repo_dir, *args, check=True):
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        env=GIT_ENV,
    )
    if check and proc.returncode:
        raise RuntimeError(proc.stderr + proc.stdout)
    return proc


def write_catalog(repo_dir, products):
    (repo_dir / CATALOG).write_text(json.dumps(products), "utf-8")


def head(repo_dir):
    return git(repo_dir, "rev-parse", "HEAD").stdout.strip()


def make_catalog_repo(tmpdir):
    """Build the two release lines described in the requirements.

    Common ancestor sells A. The trial side line deletes A and adds B. The
    official line first adds C, then merges the side line but keeps a merge
    tree of only A and C. The official line later deletes the catalog and
    restores it as an explicit empty array, and a second official ref is
    forked straight from the common ancestor.
    """
    repo_dir = tmpdir.mkdir("repo")
    git(repo_dir, "init", "-b", "main")

    write_catalog(repo_dir, [{"sku": "A", "name": "alpha"}])
    git(repo_dir, "add", ".")
    git(repo_dir, "commit", "-m", "base: A")
    base = head(repo_dir)

    git(repo_dir, "checkout", "-b", "trial")
    write_catalog(repo_dir, [{"sku": "B", "name": "bravo"}])
    git(repo_dir, "commit", "-am", "side: drop A, add B")
    side = head(repo_dir)

    git(repo_dir, "checkout", "main")
    write_catalog(
        repo_dir,
        [{"sku": "A", "name": "alpha"}, {"sku": "C", "name": "charlie"}],
    )
    git(repo_dir, "commit", "-am", "main: add C")
    add_c = head(repo_dir)

    # Merge the side line; resolve the conflict keeping only A and C.
    git(repo_dir, "merge", "--no-ff", "trial", check=False)
    write_catalog(
        repo_dir,
        [{"sku": "A", "name": "alpha"}, {"sku": "C", "name": "charlie"}],
    )
    git(repo_dir, "add", CATALOG)
    git(repo_dir, "commit", "-m", "merge trial keeping A and C")
    merge = head(repo_dir)

    # A first-parent commit that does not touch the catalog at all.
    (repo_dir / "README.md").write_text("note", "utf-8")
    git(repo_dir, "add", ".")
    git(repo_dir, "commit", "-m", "readme only")
    quiet = head(repo_dir)

    git(repo_dir, "rm", CATALOG)
    git(repo_dir, "commit", "-m", "delete catalog")
    deleted = head(repo_dir)

    write_catalog(repo_dir, [])
    git(repo_dir, "add", CATALOG)
    git(repo_dir, "commit", "-m", "restore explicit empty catalog")
    restored = head(repo_dir)
    old_main_head = head(repo_dir)

    # A fresh official line forked straight from the common ancestor.
    git(repo_dir, "checkout", "-b", "main2", base)
    (repo_dir / "fork.txt").write_text("fork", "utf-8")
    git(repo_dir, "add", ".")
    git(repo_dir, "commit", "-m", "forked from base")
    fork = head(repo_dir)

    # A branch whose worktree never contains the catalog.
    git(repo_dir, "checkout", "--orphan", "nocatalog")
    git(repo_dir, "rm", "-rf", CATALOG, check=False)
    (repo_dir / "only.txt").write_text("no catalog here", "utf-8")
    git(repo_dir, "add", "-A")
    git(repo_dir, "commit", "-m", "line without catalog")
    no_catalog = head(repo_dir)

    return repo_dir, {
        "base": base,
        "side": side,
        "add_c": add_c,
        "merge": merge,
        "quiet": quiet,
        "deleted": deleted,
        "restored": restored,
        "old_main_head": old_main_head,
        "fork": fork,
        "no_catalog": no_catalog,
    }


def ingest(runner, db_path, repo_dir, refs, *extra):
    args = [
        "catalog",
        "ingest",
        db_path,
        CATALOG,
        "--repo",
        str(repo_dir),
        "--id",
        "sku",
    ]
    for ref in refs:
        args += ["--ref", ref]
    args += list(extra)
    return runner.invoke(cli, args, catch_exceptions=False)


def query(runner, db_path, ref, commit, head=None):
    args = ["catalog", "at", db_path, "--ref", ref, "--commit", commit]
    if head:
        args += ["--head", head]
    return runner.invoke(cli, args, catch_exceptions=False)


def skus(result):
    payload = json.loads(result.output)
    return payload["state"], [item["sku"] for item in payload["items"]]


def test_multi_release_line_histories(tmpdir):
    repo_dir, commits = make_catalog_repo(tmpdir)
    db_path = str(tmpdir / "catalog.db")
    runner = CliRunner()

    result = ingest(runner, db_path, repo_dir, ["main", "trial"])
    assert result.exit_code == 0

    # Trial line answers its own history.
    assert skus(query(runner, db_path, "trial", commits["base"])) == (
        "present",
        ["A"],
    )
    assert skus(query(runner, db_path, "trial", commits["side"])) == (
        "present",
        ["B"],
    )

    # Official line answers its own history; B from the side line never lands.
    assert skus(query(runner, db_path, "main", commits["base"])) == (
        "present",
        ["A"],
    )
    assert skus(query(runner, db_path, "main", commits["add_c"])) == (
        "present",
        ["A", "C"],
    )
    assert skus(query(runner, db_path, "main", commits["merge"])) == (
        "present",
        ["A", "C"],
    )

    # A first-parent commit that never touched the catalog inherits the
    # snapshot of the previous change and points back at that change.
    quiet_result = json.loads(
        query(runner, db_path, "main", commits["quiet"]).output
    )
    assert [item["sku"] for item in quiet_result["items"]] == ["A", "C"]
    assert quiet_result["catalog_change_commit"] == commits["add_c"]

    # Missing path, empty array and a populated catalog are distinct states.
    assert skus(query(runner, db_path, "main", commits["deleted"])) == (
        "missing",
        [],
    )
    assert skus(query(runner, db_path, "main", commits["restored"])) == (
        "empty",
        [],
    )

    # Results echo the pinned release-line head and the queried commit.
    merge_result = json.loads(
        query(runner, db_path, "main", commits["merge"]).output
    )
    assert merge_result["head"] == commits["old_main_head"]
    assert merge_result["commit"] == commits["merge"]
    assert merge_result["ref"] == "main"
    assert merge_result["path"] == CATALOG


def test_merge_commit_with_unchanged_tree_records_no_change(tmpdir):
    repo_dir, commits = make_catalog_repo(tmpdir)
    db_path = str(tmpdir / "catalog.db")
    runner = CliRunner()
    ingest(runner, db_path, repo_dir, ["main", "trial"])

    db = sqlite_utils.Database(db_path)
    main_line = next(
        row["id"]
        for row in db["catalog_refs"].rows
        if row["name"] == "main" and row["head"] == commits["old_main_head"]
    )
    change_commits = {
        row["hash"]
        for row in db.query(
            """
            select c.hash
            from catalog_changes ch
            join catalog_commits c on c.id = ch.commit_id
            where ch.line_id = ?
            """,
            [main_line],
        )
    }
    # The merge and the readme-only commit introduce no new catalog snapshot.
    assert commits["merge"] not in change_commits
    assert commits["quiet"] not in change_commits
    assert {
        commits["base"],
        commits["add_c"],
        commits["deleted"],
        commits["restored"],
    } <= change_commits


def test_ref_move_and_refresh_keep_old_result_readable(tmpdir):
    repo_dir, commits = make_catalog_repo(tmpdir)
    db_path = str(tmpdir / "catalog.db")
    runner = CliRunner()
    ingest(runner, db_path, repo_dir, ["main", "trial"])
    old_head = commits["old_main_head"]

    # Re-sign the official ref onto the line forked from the shared ancestor.
    git(repo_dir, "branch", "-f", "main", commits["fork"])

    # Refresh the same database.
    refresh = ingest(runner, db_path, repo_dir, ["main", "trial"])
    assert refresh.exit_code == 0

    db = sqlite_utils.Database(db_path)
    pins = [(row["name"], row["head"]) for row in db["catalog_refs"].rows]
    assert ("main", old_head) in pins
    assert ("main", commits["fork"]) in pins

    # The current official ref can no longer see commits on the removed chain.
    moved = query(runner, db_path, "main", commits["merge"])
    assert moved.exit_code == 1
    assert "not on the pinned first-parent line" in moved.output

    # ...but the signed ref name plus the old head hash re-reads the result.
    reread = json.loads(
        query(runner, db_path, "main", commits["merge"], head=old_head).output
    )
    assert reread["head"] == old_head
    assert [item["sku"] for item in reread["items"]] == ["A", "C"]

    # The newly signed line answers its own (ancestor-inherited) catalog.
    fork_result = json.loads(
        query(runner, db_path, "main", commits["fork"]).output
    )
    assert fork_result["head"] == commits["fork"]
    assert [item["sku"] for item in fork_result["items"]] == ["A"]

    # The trial line history is untouched by the refresh.
    assert skus(query(runner, db_path, "trial", commits["side"])) == (
        "present",
        ["B"],
    )


def test_ingest_works_from_worktree_without_catalog(tmpdir):
    repo_dir, commits = make_catalog_repo(tmpdir)
    # The checked-out worktree is the orphan branch with no catalog path.
    assert not (repo_dir / CATALOG).exists()
    db_path = str(tmpdir / "catalog.db")
    runner = CliRunner()

    result = ingest(runner, db_path, repo_dir, ["main", "trial"])
    assert result.exit_code == 0
    assert skus(query(runner, db_path, "main", commits["add_c"])) == (
        "present",
        ["A", "C"],
    )

    # A line whose whole first-parent chain lacks the path reads as missing.
    result2 = ingest(runner, db_path, repo_dir, ["nocatalog"])
    assert result2.exit_code == 0
    missing = json.loads(
        query(runner, db_path, "nocatalog", commits["no_catalog"]).output
    )
    assert missing["state"] == "missing"
    assert missing["items"] == []


def test_reingest_is_deterministic_and_idempotent(tmpdir):
    repo_dir, commits = make_catalog_repo(tmpdir)
    runner = CliRunner()
    db_a = str(tmpdir / "a.db")
    db_b = str(tmpdir / "b.db")

    ingest(runner, db_a, repo_dir, ["main", "trial"])
    ingest(runner, db_b, repo_dir, ["main", "trial"])

    def dump(path):
        connection = sqlite3.connect(path)
        try:
            return "\n".join(connection.iterdump())
        finally:
            connection.close()

    # Same refs and pinned heads produce byte-identical databases.
    assert dump(db_a) == dump(db_b)

    # Re-running against the same database adds no rows.
    db = sqlite_utils.Database(db_a)
    before = {table: db[table].count for table in db.table_names()}
    ingest(runner, db_a, repo_dir, ["main", "trial"])
    db = sqlite_utils.Database(db_a)
    after = {table: db[table].count for table in db.table_names()}
    assert before == after

    # Re-reading with the same ref and head gives the same answer.
    assert query(runner, db_a, "main", commits["merge"]).output == query(
        runner, db_b, "main", commits["merge"]
    ).output


def test_shared_blob_is_converted_once_and_reused_by_new_ref(tmpdir):
    repo_dir, commits = make_catalog_repo(tmpdir)
    db_path = str(tmpdir / "catalog.db")

    calls = []

    def convert(content):
        calls.append(content)
        return json.loads(content)

    ingest_catalog(
        database=db_path,
        repo_path=str(repo_dir),
        path=CATALOG,
        id_columns=["sku"],
        ref_names=["main", "trial"],
        convert_function=convert,
    )
    # base A, side B, main A+C, restored empty [] -> four distinct blob
    # conversions; the merge/readme blobs reuse the A+C blob and the deleted
    # commit has no blob to convert.
    assert len(calls) == 4

    # A new ref pointing at an already stored line converts nothing again.
    git(repo_dir, "branch", "trial-copy", commits["side"])
    calls.clear()
    ingest_catalog(
        database=db_path,
        repo_path=str(repo_dir),
        path=CATALOG,
        id_columns=["sku"],
        ref_names=["trial-copy"],
        convert_function=convert,
    )
    assert calls == []

    db = sqlite_utils.Database(db_path)
    # The new line references the existing snapshot rows rather than new ones.
    snapshots = db["catalog_snapshots"].count
    assert snapshots == 5  # missing + four converted blobs


def test_query_rejects_commits_outside_the_pinned_line(tmpdir):
    repo_dir, commits = make_catalog_repo(tmpdir)
    db_path = str(tmpdir / "catalog.db")
    runner = CliRunner()
    ingest(runner, db_path, repo_dir, ["main", "trial"])

    # The side commit is not on the official first-parent line.
    result = query(runner, db_path, "main", commits["side"])
    assert result.exit_code == 1
    assert "not on the pinned first-parent line" in result.output

    # An unknown ref is rejected at ingest time.
    bad = ingest(
        runner, str(tmpdir / "bad.db"), repo_dir, ["does-not-exist"]
    )
    assert bad.exit_code == 1
    assert "Could not resolve ref" in bad.output


def test_merge_that_adopts_side_content_records_it(tmpdir):
    repo_dir = tmpdir.mkdir("repo")
    git(repo_dir, "init", "-b", "main")
    write_catalog(repo_dir, [{"sku": "A"}])
    git(repo_dir, "add", ".")
    git(repo_dir, "commit", "-m", "base")
    base = head(repo_dir)

    git(repo_dir, "checkout", "-b", "side")
    write_catalog(repo_dir, [{"sku": "A"}, {"sku": "B"}])
    git(repo_dir, "commit", "-am", "side adds B")
    side = head(repo_dir)

    git(repo_dir, "checkout", "main")
    # An unrelated first-parent commit that leaves the catalog at [A].
    (repo_dir / "note.txt").write_text("x", "utf-8")
    git(repo_dir, "add", ".")
    git(repo_dir, "commit", "-m", "unrelated")
    before_merge = head(repo_dir)

    # Merge the side line and keep its tree (A and B) in the merge commit.
    git(repo_dir, "merge", "--no-commit", "--no-ff", "side", check=False)
    write_catalog(repo_dir, [{"sku": "A"}, {"sku": "B"}])
    git(repo_dir, "add", CATALOG)
    git(repo_dir, "commit", "-m", "merge adopts side catalog")
    merge = head(repo_dir)

    db_path = str(tmpdir / "catalog.db")
    runner = CliRunner()
    result = ingest(runner, db_path, repo_dir, ["main"])
    assert result.exit_code == 0

    # Before the merge the side-only product B is not on the official line.
    assert skus(query(runner, db_path, "main", before_merge)) == (
        "present",
        ["A"],
    )
    # The merge tree actually brings B in, so it appears at the merge.
    merged = json.loads(query(runner, db_path, "main", merge).output)
    assert [item["sku"] for item in merged["items"]] == ["A", "B"]
    assert merged["catalog_change_commit"] == merge

    # And the base ancestor remains answerable with just A.
    assert skus(query(runner, db_path, "main", base)) == ("present", ["A"])


def test_duplicate_item_keys_are_rejected(tmpdir):
    repo_dir = tmpdir.mkdir("repo")
    git(repo_dir, "init", "-b", "main")
    (repo_dir / CATALOG).write_text(
        json.dumps([{"sku": "A"}, {"sku": "A"}]), "utf-8"
    )
    git(repo_dir, "add", ".")
    git(repo_dir, "commit", "-m", "duplicate keys")

    runner = CliRunner()
    result = ingest(runner, str(tmpdir / "dup.db"), repo_dir, ["main"])
    assert result.exit_code == 1
    assert "Duplicate item key" in result.output


def test_catalog_coexists_with_legacy_file_command(tmpdir):
    repo_dir, commits = make_catalog_repo(tmpdir)
    db_path = str(tmpdir / "shared.db")
    runner = CliRunner()

    catalog_result = ingest(runner, db_path, repo_dir, ["trial"])
    assert catalog_result.exit_code == 0

    # The legacy command reads the working-tree file, so check out a branch
    # that actually contains the catalog before invoking it.
    git(repo_dir, "checkout", "main")
    assert (repo_dir / CATALOG).exists()
    legacy_result = runner.invoke(
        cli,
        [
            "file",
            db_path,
            str(repo_dir / CATALOG),
            "--repo",
            str(repo_dir),
            "--id",
            "sku",
        ],
        catch_exceptions=False,
    )
    assert legacy_result.exit_code == 0

    db = sqlite_utils.Database(db_path)
    # Legacy tables and the new catalog tables live side by side.
    assert {"commits", "item", "item_version"} <= set(db.table_names())
    assert {
        "catalog_refs",
        "catalog_commits",
        "catalog_snapshots",
        "catalog_line_commits",
        "catalog_changes",
        "catalog_items",
    } <= set(db.table_names())

    # The legacy database remains readable through the old command's tables.
    assert db["item"].count >= 1
    assert skus(query(runner, db_path, "trial", commits["side"])) == (
        "present",
        ["B"],
    )
