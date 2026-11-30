import json

import click
import git
import sqlite_utils

STATE_MISSING = "missing"
STATE_EMPTY = "empty"
STATE_PRESENT = "present"

MISSING_BLOB = "__missing__"

REFS_TABLE = "catalog_refs"
COMMITS_TABLE = "catalog_commits"
SNAPSHOTS_TABLE = "catalog_snapshots"
LINE_COMMITS_TABLE = "catalog_line_commits"
CHANGES_TABLE = "catalog_changes"
ITEMS_TABLE = "catalog_items"


def ensure_schema(db):
    db[REFS_TABLE].create(
        {"id": int, "name": str, "path": str, "head": str, "head_commit_at": str},
        pk="id",
        if_not_exists=True,
    )
    db[REFS_TABLE].create_index(
        ["name", "path", "head"], unique=True, if_not_exists=True
    )

    db[COMMITS_TABLE].create(
        {"id": int, "hash": str, "commit_at": str},
        pk="id",
        if_not_exists=True,
    )
    db[COMMITS_TABLE].create_index(["hash"], unique=True, if_not_exists=True)

    db[SNAPSHOTS_TABLE].create(
        {"id": int, "blob": str, "state": str, "item_count": int},
        pk="id",
        if_not_exists=True,
    )
    db[SNAPSHOTS_TABLE].create_index(["blob"], unique=True, if_not_exists=True)

    db[LINE_COMMITS_TABLE].create(
        {"id": int, "line_id": int, "commit_id": int, "seq": int},
        pk="id",
        if_not_exists=True,
        foreign_keys=(
            ("line_id", REFS_TABLE, "id"),
            ("commit_id", COMMITS_TABLE, "id"),
        ),
    )
    db[LINE_COMMITS_TABLE].create_index(
        ["line_id", "commit_id"], unique=True, if_not_exists=True
    )
    db[LINE_COMMITS_TABLE].create_index(
        ["line_id", "seq"], unique=True, if_not_exists=True
    )

    db[CHANGES_TABLE].create(
        {
            "id": int,
            "line_id": int,
            "commit_id": int,
            "snapshot_id": int,
            "seq": int,
        },
        pk="id",
        if_not_exists=True,
        foreign_keys=(
            ("line_id", REFS_TABLE, "id"),
            ("commit_id", COMMITS_TABLE, "id"),
            ("snapshot_id", SNAPSHOTS_TABLE, "id"),
        ),
    )
    db[CHANGES_TABLE].create_index(
        ["line_id", "commit_id"], unique=True, if_not_exists=True
    )

    db[ITEMS_TABLE].create(
        {"id": int, "snapshot_id": int, "item_key": str, "data": str},
        pk="id",
        if_not_exists=True,
        foreign_keys=(("snapshot_id", SNAPSHOTS_TABLE, "id"),),
    )
    db[ITEMS_TABLE].create_index(
        ["snapshot_id", "item_key"], unique=True, if_not_exists=True
    )

    db.conn.commit()


def make_item_key(item, id_columns):
    values = [item[column] for column in id_columns]
    payload = values[0] if len(values) == 1 else values
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)


def resolve_commit(repo, ref_name):
    try:
        return repo.commit(ref_name)
    except (git.BadName, git.BadObject, ValueError) as ex:
        raise click.ClickException("Could not resolve ref: {}".format(ref_name)) from ex


def read_tree_entry(commit, path):
    """Return (blob_hash, content) for the path, or (MISSING_BLOB, None)."""
    try:
        blob = commit.tree[path]
    except KeyError:
        return MISSING_BLOB, None
    return blob.hexsha, blob.data_stream.read()


def ingest_catalog(
    database,
    repo_path,
    path,
    id_columns,
    ref_names,
    convert_function,
    wal=False,
):
    """Ingest one catalog path along the first-parent lines of the given refs.

    Returns a list of ``(ref_name, head_hash)`` pins captured in this run.
    Conversion of a given Git blob happens at most once, across every ref and
    every run.
    """
    repo = git.Repo(repo_path)
    db = sqlite_utils.Database(database)
    if wal:
        db.enable_wal()
    ensure_schema(db)

    missing_snapshot_id = db[SNAPSHOTS_TABLE].lookup(
        {"blob": MISSING_BLOB},
        {"state": STATE_MISSING, "item_count": 0},
    )

    # blob hash -> snapshot row id, seeded from everything already ingested
    blob_to_snapshot = {
        row["blob"]: row["id"]
        for row in db[SNAPSHOTS_TABLE].rows
        if row["blob"] != MISSING_BLOB
    }
    commit_hash_to_id = {
        row["hash"]: row["id"] for row in db[COMMITS_TABLE].rows
    }

    def ensure_commit(commit):
        if commit.hexsha not in commit_hash_to_id:
            pk = db[COMMITS_TABLE].insert(
                {
                    "hash": commit.hexsha,
                    "commit_at": commit.committed_datetime.isoformat(),
                },
                pk="id",
            ).last_pk
            commit_hash_to_id[commit.hexsha] = pk
        return commit_hash_to_id[commit.hexsha]

    def snapshot_for_blob(blob_hash, content):
        if blob_hash == MISSING_BLOB:
            return missing_snapshot_id
        if blob_hash in blob_to_snapshot:
            return blob_to_snapshot[blob_hash]

        if not content.strip():
            state, items = STATE_EMPTY, []
        else:
            try:
                items = list(convert_function(content))
            except Exception as ex:
                raise click.ClickException(
                    "Conversion failed for blob {} at path {}: {}".format(
                        blob_hash, path, ex
                    )
                ) from ex
            if not isinstance(items, list) or not all(
                isinstance(item, dict) for item in items
            ):
                raise click.ClickException(
                    "Conversion for {} must return a list of JSON objects".format(path)
                )
            state = STATE_EMPTY if not items else STATE_PRESENT

        snapshot_id = db[SNAPSHOTS_TABLE].insert(
            {"blob": blob_hash, "state": state, "item_count": len(items)},
            pk="id",
        ).last_pk

        if items:
            seen_keys = set()
            item_rows = []
            for item in items:
                missing = [c for c in id_columns if c not in item]
                if missing:
                    raise click.ClickException(
                        "Every item in {} must have the --id column(s): "
                        "missing {}".format(path, ", ".join(missing))
                    )
                item_key = make_item_key(item, id_columns)
                if item_key in seen_keys:
                    raise click.ClickException(
                        "Duplicate item key {} in {} (use unique --id values)".format(
                            item_key, path
                        )
                    )
                seen_keys.add(item_key)
                item_rows.append(
                    {
                        "snapshot_id": snapshot_id,
                        "item_key": item_key,
                        "data": json.dumps(
                            item, ensure_ascii=False, sort_keys=True, default=str
                        ),
                    }
                )
            db[ITEMS_TABLE].insert_all(item_rows, pk="id")

        db.conn.commit()
        blob_to_snapshot[blob_hash] = snapshot_id
        return snapshot_id

    pins = []
    for ref_name in ref_names:
        head = resolve_commit(repo, ref_name)

        existing = list(
            db.query(
                """
                select id from {}
                where name = ? and path = ? and head = ?
                """.format(REFS_TABLE),
                [ref_name, path, head.hexsha],
            )
        )
        if existing:
            # Same pinned head means an identical first-parent chain; the
            # stored result is authoritative and re-running changes nothing.
            pins.append((ref_name, head.hexsha))
            continue

        line_id = db[REFS_TABLE].insert(
            {
                "name": ref_name,
                "path": path,
                "head": head.hexsha,
                "head_commit_at": head.committed_datetime.isoformat(),
            },
            pk="id",
        ).last_pk

        # First-parent chain, oldest commit first
        chain = list(repo.iter_commits(head, first_parent=True))
        chain.reverse()

        line_rows = []
        change_rows = []
        previous_snapshot = None

        for seq, commit in enumerate(chain):
            cid = ensure_commit(commit)
            line_rows.append(
                {"line_id": line_id, "commit_id": cid, "seq": seq}
            )

            blob_hash, content = read_tree_entry(commit, path)
            snapshot_id = snapshot_for_blob(blob_hash, content)
            if snapshot_id != previous_snapshot:
                change_rows.append(
                    {
                        "line_id": line_id,
                        "commit_id": cid,
                        "snapshot_id": snapshot_id,
                        "seq": seq,
                    }
                )
                previous_snapshot = snapshot_id

        db[LINE_COMMITS_TABLE].insert_all(
            line_rows,
            pk="id",
            foreign_keys=(
                ("line_id", REFS_TABLE, "id"),
                ("commit_id", COMMITS_TABLE, "id"),
            ),
        )
        db[CHANGES_TABLE].insert_all(
            change_rows,
            pk="id",
            foreign_keys=(
                ("line_id", REFS_TABLE, "id"),
                ("commit_id", COMMITS_TABLE, "id"),
                ("snapshot_id", SNAPSHOTS_TABLE, "id"),
            ),
        )
        db.conn.commit()
        pins.append((ref_name, head.hexsha))

    return pins


def _find_ref_row(db, ref_name, head=None, path=None):
    sql = "select * from {} where name = ?".format(REFS_TABLE)
    args = [ref_name]
    if path is not None:
        sql += " and path = ?"
        args.append(path)
    if head is not None:
        sql += " and head = ?"
        args.append(head)
    # Newest pin wins, so a ref that was re-signed elsewhere answers against
    # its current line unless --head points back at an older pin.
    sql += " order by id desc"
    rows = list(db.query(sql, args))
    if not rows:
        details = [ref_name]
        if head:
            details.append("head {}".format(head))
        if path:
            details.append(path)
        raise click.ClickException(
            "No ingested release line found for {}".format(" / ".join(details))
        )
    return rows[0]


def _resolve_commit_row(db, commit_ref):
    rows = list(
        db.query(
            "select * from {} where hash = ?".format(COMMITS_TABLE), [commit_ref]
        )
    )
    if not rows:
        # Fall back to a unique prefix match
        rows = list(
            db.query(
                "select * from {} where hash like ?".format(COMMITS_TABLE),
                [commit_ref + "%"],
            )
        )
    if not rows:
        raise click.ClickException(
            "Commit {} is not stored in this database".format(commit_ref)
        )
    if len(rows) > 1:
        raise click.ClickException(
            "Commit prefix {} is ambiguous".format(commit_ref)
        )
    return rows[0]


def query_catalog(database, ref_name, commit_ref, head=None, path=None):
    db = sqlite_utils.Database(database)
    for table in (
        REFS_TABLE,
        COMMITS_TABLE,
        SNAPSHOTS_TABLE,
        LINE_COMMITS_TABLE,
        CHANGES_TABLE,
        ITEMS_TABLE,
    ):
        if not db[table].exists():
            raise click.ClickException(
                "Database has no catalog release lines; run `catalog ingest` first"
            )

    ref_row = _find_ref_row(db, ref_name, head=head, path=path)
    commit_row = _resolve_commit_row(db, commit_ref)

    line_membership = list(
        db.query(
            """
            select seq from {}
            where line_id = ? and commit_id = ?
            """.format(LINE_COMMITS_TABLE),
            [ref_row["id"], commit_row["id"]],
        )
    )
    if not line_membership:
        raise click.ClickException(
            "Commit {} is not on the pinned first-parent line of {} at head {}".format(
                commit_row["hash"], ref_name, ref_row["head"]
            )
        )
    query_seq = line_membership[0]["seq"]

    latest_change = list(
        db.query(
            """
            select snapshot_id, commit_id
            from {changes}
            where line_id = ? and seq <= ?
            order by seq desc
            limit 1
            """.format(changes=CHANGES_TABLE),
            [ref_row["id"], query_seq],
        )
    )
    if not latest_change:
        raise click.ClickException(
            "No catalog snapshot recorded on or before commit {}".format(
                commit_row["hash"]
            )
        )
    change = latest_change[0]
    snapshot = db[SNAPSHOTS_TABLE].get(change["snapshot_id"])
    change_commit = db[COMMITS_TABLE].get(change["commit_id"])

    items = []
    if snapshot["state"] == STATE_PRESENT:
        items = [
            json.loads(row["data"])
            for row in db.query(
                "select data from {} where snapshot_id = ? order by item_key".format(
                    ITEMS_TABLE
                ),
                [snapshot["id"]],
            )
        ]

    return {
        "ref": ref_row["name"],
        "path": ref_row["path"],
        "head": ref_row["head"],
        "commit": commit_row["hash"],
        "commit_at": commit_row["commit_at"],
        "catalog_change_commit": change_commit["hash"],
        "state": snapshot["state"],
        "items": items,
    }


@click.group()
def catalog():
    "Ingest and query catalogs along multiple Git release lines"


@catalog.command("ingest")
@click.argument(
    "database",
    type=click.Path(file_okay=True, dir_okay=False, allow_dash=False),
    required=True,
)
@click.argument(
    "path",
    type=str,
    required=True,
)
@click.option(
    "--repo",
    default=".",
    help="Path to the local Git repository (the catalog path is relative to its root)",
)
@click.option(
    "ids",
    "--id",
    multiple=True,
    required=True,
    help="Column(s) that uniquely identify each product within a catalog file",
)
@click.option(
    "refs",
    "--ref",
    multiple=True,
    required=True,
    help="Release-line ref (branch or tag) to collect; can be passed more than once",
)
@click.option(
    "--convert",
    help="Python code turning each file version's bytes into a list of dicts. "
    "Defaults to json.loads(content)",
)
@click.option(
    "--import",
    "imports",
    type=str,
    multiple=True,
    help="Python modules to import for --convert",
)
@click.option(
    "--wal",
    is_flag=True,
    help="Enable WAL mode on the database file",
)
def catalog_ingest(database, path, repo, ids, refs, convert, imports, wal):
    "Pin each ref to a commit and store its first-parent catalog changes"
    from .cli import compile_convert, is_repo_url

    if is_repo_url(repo):
        raise click.ClickException(
            "catalog ingest works against a local Git repository, not a URL"
        )

    convert = convert or "json.loads(content)"
    convert_function = compile_convert(convert, imports)

    pins = ingest_catalog(
        database=database,
        repo_path=repo,
        path=path,
        id_columns=list(ids),
        ref_names=list(refs),
        convert_function=convert_function,
        wal=wal,
    )
    for ref_name, head in pins:
        click.echo("{} -> {}".format(ref_name, head))


@catalog.command("at")
@click.argument(
    "database",
    type=click.Path(file_okay=True, dir_okay=False, allow_dash=False, exists=True),
    required=True,
)
@click.option(
    "--ref",
    "ref_name",
    required=True,
    help="Signed release-line ref name",
)
@click.option(
    "--head",
    help="Pinned head hash the ref was signed at; defaults to the latest pin",
)
@click.option(
    "--commit",
    "commit_ref",
    required=True,
    help="Any commit on that line's pinned first-parent chain (query point in time)",
)
@click.option(
    "--path",
    help="Catalog path, required only if the ref was ingested for more than one path",
)
def catalog_at(database, ref_name, head, commit_ref, path):
    "Answer which products a release line really carried at a given commit"
    result = query_catalog(
        database=database,
        ref_name=ref_name,
        commit_ref=commit_ref,
        head=head,
        path=path,
    )
    click.echo(json.dumps(result, ensure_ascii=False, indent=2))
