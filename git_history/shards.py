"""Sharded CSV history: merge split tables into one snapshot per commit.

A release line may keep the same logical records spread across more than one
CSV file (for example an east-zone table and a west-zone table).  For every
commit on the first-parent chain the configured shard files are read straight
from the Git tree - the physical working tree is never consulted - and merged
into a single snapshot keyed by a shared composite key.

Each accepted commit writes, inside a single transaction:

* a ``commits`` marker (the accepted-commit record),
* item / item_version rows using the same rules as the ``file`` command,
* one ``{namespace}_origin`` row per item present in the snapshot (recording
  source shard path and original CSV row number), plus a NULL-path row for
  every key that withdrew from the snapshot.

Any error rolls the whole transaction back, so a failed commit leaves no
marker, version or provenance behind and can be re-run cleanly.
"""

import csv
import io

import click
import git

from .utils import (
    RESERVED_SET,
    create_views,
    fix_reserved_columns,
    hash_record,
    jsonify_if_needed,
)


class ShardError(click.ClickException):
    """Base class for errors reported by the shards command."""


class MissingShardError(ShardError):
    """A required shard path does not exist in this commit's tree."""


class DuplicateShardKeyError(ShardError):
    """The same composite key shows up twice within one merged snapshot."""

    def __init__(self, git_hash, first_location, second_location):
        message = (
            "Commit {hash} - duplicate composite key across shards:\n"
            "  {first_path}:{first_row}\n"
            "  {second_path}:{second_row}\n"
            "Fix the source rows before this commit can be accepted.".format(
                hash=git_hash,
                first_path=first_location["path"],
                first_row=first_location["row"],
                second_path=second_location["path"],
                second_row=second_location["row"],
            )
        )
        super().__init__(message)
        self.git_hash = git_hash
        self.first_location = first_location
        self.second_location = second_location


class SimulatedWriteFailure(Exception):
    """Test hook: abort a commit after the named shard has been read."""


def parse_shard_specs(shard_args):
    """Turn ``path:mode`` CLI arguments into validated shard config dicts."""
    specs = []
    for arg in shard_args:
        if ":" not in arg:
            raise click.BadParameter(
                "Shard must be given as PATH:MODE, got {!r}".format(arg)
            )
        path, mode = arg.rsplit(":", 1)
        mode = mode.strip().lower()
        if not path:
            raise click.BadParameter("Shard path is empty: {!r}".format(arg))
        if mode not in ("required", "optional"):
            raise click.BadParameter(
                "Shard mode must be 'required' or 'optional', got {!r}".format(mode)
            )
        specs.append({"path": path, "missing": mode})
    if not specs:
        raise click.BadParameter("At least one --shard must be provided")
    paths = [spec["path"] for spec in specs]
    if len(set(paths)) != len(paths):
        raise click.BadParameter("Shard paths must be unique: {}".format(paths))
    return specs


def read_shard_rows(blob, path):
    """Parse one shard blob, returning its data rows (the header is skipped)."""
    text = blob.decode("utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    if reader.fieldnames is None:
        raise ShardError("Shard {} has no header row".format(path))
    return list(reader), list(reader.fieldnames)


def build_snapshot(repo, commit, specs, fail_after_shard=None):
    """Merge every shard found in ``commit``'s tree into one ordered snapshot.

    Returns a list of ``(record, location)`` tuples where ``location`` records
    the source shard path and the 1-based CSV data row number (header excluded).
    A header with no data rows contributes zero rows; an optional shard that is
    absent from the tree also contributes zero rows.
    """
    snapshot = []
    for spec in specs:
        path = spec["path"]
        try:
            blob = commit.tree[path].data_stream.read()
        except KeyError:
            if spec["missing"] == "required":
                raise MissingShardError(
                    "Commit {hash} - required shard is missing from the tree: {path}".format(
                        hash=commit.hexsha, path=path
                    )
                )
            # Optional shard absent on this release line: treat as zero rows.
            continue
        rows, _fieldnames = read_shard_rows(blob, path)
        for index, row in enumerate(rows):
            snapshot.append((row, {"path": path, "row": index + 1}))
        if fail_after_shard and path == fail_after_shard:
            # Test hook: the shard was fully read but the commit is aborted
            # before any row is written, so the transaction leaves nothing.
            raise SimulatedWriteFailure(
                "Simulated write failure while processing {}".format(path)
            )
    return snapshot


def jsonify_all(item):
    return {key: jsonify_if_needed(value) for key, value in item.items()}


def process_shards(
    db,
    repo_path,
    branch,
    specs,
    ids,
    namespace,
    full_versions=False,
    start_at=None,
    start_after=None,
    skip_hashes=(),
    show_progress=False,
    fail_after_shard=None,
):
    """Walk the first-parent chain and record one merged snapshot per commit."""
    repo = git.Repo(str(repo_path), odbt=git.GitDB)
    namespace_id = db["namespaces"].lookup({"name": namespace})

    already_seen = _get_commit_hashes(db, namespace)
    already_seen.update(skip_hashes)

    item_table = namespace
    version_table = "{}_version".format(namespace)
    changed_table = "{}_changed".format(namespace)
    origin_table = "{}_origin".format(namespace)

    chain = list(repo.iter_commits(branch, first_parent=True))
    commits = [
        commit for commit in reversed(chain) if commit.hexsha not in already_seen
    ]

    fixed_ids = set(fix_reserved_columns({id: 1 for id in ids}).keys())
    column_cache = {}

    def get_column_id(column):
        if column not in column_cache:
            column_cache[column] = db["columns"].lookup(
                {"namespace": namespace_id, "name": column},
                foreign_keys=(("namespace", "namespaces", "id"),),
            )
        return column_cache[column]

    states = _load_states(db, item_table, version_table, origin_table)
    can_proceed = not (start_after or start_at)
    progress = click.progressbar(commits, show_pos=True) if show_progress else None

    try:
        for commit in commits:
            if progress:
                progress.update(1)
            if not can_proceed:
                if commit.hexsha == start_after:
                    can_proceed = True
                    continue
                elif commit.hexsha == start_at:
                    can_proceed = True
                else:
                    continue

            _process_one_commit(
                db=db,
                repo=repo,
                commit=commit,
                specs=specs,
                ids=ids,
                fixed_ids=fixed_ids,
                namespace_id=namespace_id,
                item_table=item_table,
                version_table=version_table,
                changed_table=changed_table,
                origin_table=origin_table,
                full_versions=full_versions,
                get_column_id=get_column_id,
                states=states,
                fail_after_shard=fail_after_shard,
            )
    finally:
        if progress:
            progress.finish()

    if db[version_table].exists():
        create_views(db, namespace)
        db[version_table].create_index(["_item"], if_not_exists=True)
        db[origin_table].create_index(["_item", "_commit"], unique=True, if_not_exists=True)


def _process_one_commit(
    db,
    repo,
    commit,
    specs,
    ids,
    fixed_ids,
    namespace_id,
    item_table,
    version_table,
    changed_table,
    origin_table,
    full_versions,
    get_column_id,
    states,
    fail_after_shard,
):
    git_hash = commit.hexsha
    # One explicit transaction per commit: sqlite-utils otherwise auto-commits
    # each statement, so an explicit BEGIN is what makes the marker, versions
    # and provenance atomic. Any error rolls everything back, leaving the last
    # fully-accepted commit intact and allowing a clean re-run.
    db.conn.execute("BEGIN")
    try:
        commit_pk = db["commits"].lookup(
            {"namespace": namespace_id, "hash": git_hash},
            {"commit_at": commit.committed_datetime.isoformat()},
            foreign_keys=(("namespace", "namespaces", "id"),),
        )

        snapshot = build_snapshot(repo, commit, specs, fail_after_shard)

        # Composite keys must be unique inside the merged snapshot. A clash
        # names both source locations, even when business values are identical.
        locations = {}
        merged = {}
        order = []
        for record, location in snapshot:
            fixed = fix_reserved_columns(record)
            missing = [id for id in ids if id not in fixed]
            if missing:
                raise ShardError(
                    "Commit {hash} - {path}:{row} is missing id column(s): {cols}".format(
                        hash=git_hash,
                        path=location["path"],
                        row=location["row"],
                        cols=", ".join(missing),
                    )
                )
            item_id = hash_record({id: fixed.get(id) for id in fixed_ids})
            if item_id in locations:
                raise DuplicateShardKeyError(git_hash, locations[item_id], location)
            locations[item_id] = location
            merged[item_id] = fixed
            order.append(item_id)

        present = set(order)

        for item_id in order:
            item = jsonify_all(merged[item_id])
            location = locations[item_id]
            item_full_hash = hash_record(item)
            state = states.get(item_id)

            if state is not None and state["full_hash"] == item_full_hash:
                # Same key, same business values: no new item version, just a
                # provenance row for this commit (capturing any shard move).
                _insert_origin(
                    db,
                    origin_table,
                    state["item_pk"],
                    state["version"],
                    commit_pk,
                    location,
                    item_table,
                )
                state["path"] = location["path"]
                state["row"] = location["row"]
                state["withdrawn"] = False
                continue

            is_new = state is None
            version = 1 if is_new else state["version"] + 1

            item_pk = db[item_table].lookup(
                {"_item_id": item_id},
                column_order=("_id", "_item_id"),
                foreign_keys=(("_commit", "commits", "id"),),
                pk="_id",
            )
            db[item_table].update(
                item_pk,
                dict(item, _item_id=item_id, _commit=commit_pk),
                alter=True,
            )

            updated_values = {}
            updated_columns = set()
            if full_versions:
                # Full copies, mirroring the file command: no changed-column
                # rows are recorded for any version.
                updated_values = dict(item)
            elif is_new:
                updated_values = dict(item)
                updated_columns.update(item.keys())
            else:
                for column in item.keys() | state["values"].keys():
                    if column in RESERVED_SET:
                        continue
                    value = item.get(column)
                    if value != state["values"].get(column):
                        updated_values[column] = value
                        updated_columns.add(column)

            item_version_id = (
                db[version_table]
                .insert(
                    dict(
                        updated_values,
                        _item=item_pk,
                        _version=version,
                        _commit=commit_pk,
                        _item_full_hash=item_full_hash,
                    ),
                    pk="_id",
                    alter=True,
                    replace=True,
                    column_order=("_item", "_version", "_commit"),
                    foreign_keys=(
                        ("_item", item_table, "_id"),
                        ("_commit", "commits", "id"),
                    ),
                )
                .last_pk
            )

            if updated_columns:
                db[changed_table].insert_all(
                    (
                        {
                            "item_version": item_version_id,
                            "column": get_column_id(column),
                        }
                        for column in updated_columns
                    ),
                    pk=("item_version", "column"),
                    foreign_keys=(
                        ("item_version", version_table, "_id"),
                        ("column", "columns", "id"),
                        ("namespace", "namespaces", "id"),
                    ),
                )

            _insert_origin(
                db,
                origin_table,
                item_pk,
                version,
                commit_pk,
                location,
                item_table,
            )

            states[item_id] = {
                "item_pk": item_pk,
                "version": version,
                "full_hash": item_full_hash,
                "values": item,
                "path": location["path"],
                "row": location["row"],
                "withdrawn": False,
            }

        # Withdrawals: keys seen before, absent now, and not already withdrawn.
        for item_id, state in states.items():
            if item_id in present or state["withdrawn"]:
                continue
            _insert_origin(
                db,
                origin_table,
                state["item_pk"],
                state["version"],
                commit_pk,
                {"path": None, "row": None},
                item_table,
            )
            state["withdrawn"] = True
            db[item_table].update(state["item_pk"], {"_commit": commit_pk}, alter=True)
    except Exception:
        db.conn.execute("ROLLBACK")
        raise
    else:
        db.conn.execute("COMMIT")


def _insert_origin(db, origin_table, item_pk, version, commit_pk, location, item_table):
    db[origin_table].insert(
        {
            "_item": item_pk,
            "_version": version,
            "_commit": commit_pk,
            "path": location["path"],
            "source_row": location["row"],
        },
        pk="_id",
        alter=True,
        foreign_keys=(
            ("_item", item_table, "_id"),
            ("_commit", "commits", "id"),
        ),
    )


def _load_states(db, item_table, version_table, origin_table):
    """Load latest values, version chain and provenance for every known key."""
    states = {}
    if not db[item_table].exists():
        return states
    latest_origin = {}
    if db[origin_table].exists():
        for row in db[origin_table].rows:
            latest_origin[row["_item"]] = row
    for row in db[item_table].rows:
        item_pk = row["_id"]
        item_id = row["_item_id"]
        version_rows = list(
            db.query(
                "select max(_version) as v, _item_full_hash as h from [{}] where _item = ?".format(
                    version_table
                ),
                [item_pk],
            )
        )
        version_info = version_rows[0]
        values = {
            key: value
            for key, value in row.items()
            if key not in ("_id", "_item_id", "_commit")
        }
        origin = latest_origin.get(item_pk)
        states[item_id] = {
            "item_pk": item_pk,
            "version": version_info["v"] or 0,
            "full_hash": version_info["h"],
            "values": values,
            "path": origin["path"] if origin else None,
            "row": origin["source_row"] if origin else None,
            "withdrawn": bool(origin and origin["path"] is None),
        }
    return states


def _get_commit_hashes(db, namespace):
    if not db["commits"].exists():
        return set()
    return set(
        row[0]
        for row in db.execute(
            """
            select hash from commits
            where namespace = (select id from namespaces where name = ?)
            """,
            [namespace],
        ).fetchall()
    )
