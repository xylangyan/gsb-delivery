import click
import git
import hashlib
import json
import re
import sqlite_utils
import tempfile
import textwrap
from pathlib import Path
from .utils import (
    RESERVED_SET,
    KIND_ABSENT,
    KIND_NULL,
    decode_field_value,
    encode_field_value,
    fix_reserved_columns,
    jsonify_if_needed,
    value_kind,
    values_differ,
)


def is_repo_url(repo):
    """Check if repo is a URL (HTTP/HTTPS or git@ SSH format)."""
    if repo.startswith("http://") or repo.startswith("https://"):
        return True
    # git@github.com:user/repo or git@gitlab.com:user/repo.git
    if re.match(r"^git@[^:]+:.+", repo):
        return True
    return False


def clone_repo_url(url):
    """Clone a repo URL to a temporary directory and return the path."""
    temp_dir = tempfile.mkdtemp(prefix="git-history-")
    git.Repo.clone_from(url, temp_dir)
    return temp_dir


def resolve_parent_hash(commit, parent_index):
    """Return the hexsha of the explicitly selected Git parent edge.

    parent_index follows Git's own ordering (0 = first parent). Returns
    None for a root commit. A walk mixes merges with single-parent commits,
    so a requested edge that does not exist falls back to the only parent
    rather than aborting; the hash actually used is stored in the database
    and can be audited there.
    """
    parents = commit.parents
    if not parents:
        return None
    if parent_index is not None and parent_index < 0:
        raise click.ClickException(
            "--parent must be a non-negative parent index"
        )
    if parent_index is None or parent_index >= len(parents):
        return parents[0].hexsha
    return parents[parent_index].hexsha


def read_blob_bytes(repo, relative_path, commit, purpose="commit"):
    """Read one file blob at a commit, or None if the file is absent there.

    ``purpose`` is "commit" for the commit being ingested and "parent" for an
    explicit parent-edge lookup. It is a single seam so the extra parent-edge
    reads can be counted and benchmarked independently from a full replay.
    """
    try:
        return commit.tree[relative_path].data_stream.read()
    except KeyError:
        return None


def iterate_file_versions(
    repo_path, filepath, ref="main", commits_to_skip=None, show_progress=False,
    parent_index=None,
):
    relative_path = str(Path(filepath).relative_to(repo_path))
    repo = git.Repo(repo_path, odbt=git.GitDB)
    # topo_order + reverse: every parent is emitted before every child, so
    # edges never depend on commit/publish timestamps. full_history keeps
    # merge commits (history simplification would otherwise hide them).
    ordered = list(
        repo.iter_commits(
            ref,
            paths=[relative_path],
            topo_order=True,
            full_history=True,
        )
    )
    commits = reversed(ordered)
    progress_bar = None
    if commits_to_skip:
        # Filter down to just the ones we haven't seen
        new_commits = [
            commit for commit in commits if commit.hexsha not in commits_to_skip
        ]
        commits = new_commits
    if show_progress:
        progress_bar = click.progressbar(commits, show_pos=True, show_percent=True)

    previous_commit = None
    for commit in commits:
        if progress_bar:
            progress_bar.update(1)
        parent_hash = resolve_parent_hash(commit, parent_index)
        content = read_blob_bytes(repo, relative_path, commit, purpose="commit")
        if content is None:
            # This commit doesn't have a copy of the requested file
            previous_commit = commit
            continue

        # Fast path: on a linear first-parent walk the selected edge is the
        # commit we just yielded, so no extra Git read is needed. The parent
        # blob is only fetched when the edge points somewhere else (a merge's
        # second parent, or a reordered topology), keeping edge reads rare.
        parent_content = None
        if parent_hash is not None and (
            previous_commit is None or previous_commit.hexsha != parent_hash
        ):
            parent_content = read_blob_bytes(
                repo,
                relative_path,
                repo.commit(parent_hash),
                purpose="parent",
            )

        previous_commit = commit
        yield (
            commit.committed_datetime,
            commit.hexsha,
            content,
            parent_hash,
            parent_content,
        )


@click.group()
@click.version_option()
def cli():
    "Tools for analyzing Git history using SQLite"


@cli.command()
@click.argument(
    "database",
    type=click.Path(file_okay=True, dir_okay=False, allow_dash=False),
    required=True,
)
@click.argument(
    "filepath",
    type=click.Path(file_okay=True, dir_okay=False, allow_dash=False),
    required=True,
)
@click.option(
    "--repo",
    default=".",
    help="Path to Git repo, or a URL to clone (e.g. https://github.com/user/repo or git@github.com:user/repo)",
)
@click.option(
    "-n",
    "--namespace",
    default="item",
    help="Used as part of the table names - defaults to item, but can be changed to use one database to store changes to more than one file",
)
@click.option("--branch", default="main", help="Git branch to use (defaults to main)")
@click.option(
    "--parent",
    "parent_index",
    type=int,
    default=None,
    help=(
        "Which Git parent edge to diff against at merge commits, "
        "0-indexed in Git order (0 = first parent, 1 = second parent). "
        "Defaults to the first parent."
    ),
)
@click.option(
    "ids", "--id", multiple=True, help="Columns (can be multiple) to use as an ID"
)
@click.option("--start-at", help="Skip commits prior to this one")
@click.option(
    "--start-after", help="Skip commits up to this one, then start at the next one"
)
@click.option(
    "skip_hashes", "--skip", multiple=True, help="Skip specific commit hashes"
)
@click.option(
    "--full-versions",
    is_flag=True,
    help="Record full copies in the item_version table, not just the columns that changed since the previous version",
)
@click.option("ignore", "--ignore", multiple=True, help="Columns to ignore")
@click.option(
    "csv_",
    "--csv",
    is_flag=True,
    help="Expect CSV/TSV data, not JSON",
)
@click.option(
    "--dialect",
    type=click.Choice(["excel", "excel-tab", "unix"]),
    help="CSV dialect to use - default is to auto-detect",
)
@click.option(
    "--encoding",
    help="Character encoding to use when reading CSV files (e.g. latin-1, utf-16). Defaults to utf-8.",
)
@click.option(
    "--convert",
    help="Python code to read each file version content and return it as a list of dicts. Defaults to json.loads(content)",
)
@click.option(
    "--import",
    "imports",
    type=str,
    multiple=True,
    help="Python modules to import for --convert",
)
@click.option(
    "--ignore-duplicate-ids",
    is_flag=True,
    help="Keep going if same ID occurs more than once in a single version of a file",
)
@click.option(
    "--wal",
    is_flag=True,
    help="Enable WAL mode on the created database file",
)
@click.option(
    "--debug",
    is_flag=True,
    help="Debug mode",
)
@click.option(
    "--silent",
    is_flag=True,
    help="Don't show progress bar",
)
@click.version_option()
def file(
    database,
    filepath,
    repo,
    namespace,
    branch,
    parent_index,
    ids,
    ignore,
    start_at,
    start_after,
    skip_hashes,
    full_versions,
    csv_,
    dialect,
    encoding,
    convert,
    imports,
    ignore_duplicate_ids,
    wal,
    debug,
    silent,
):
    "Analyze the history of a specific file and write it to SQLite"
    if csv_ and convert:
        raise click.ClickException("Cannot use both --csv and --convert")

    if encoding and not csv_ and not dialect:
        raise click.ClickException("--encoding requires --csv or --dialect")

    if dialect:
        csv_ = True

    if start_at and start_after:
        raise click.ClickException(
            "Cannot use --start-at and --start-after at the same time"
        )

    db = sqlite_utils.Database(database)
    if wal:
        db.enable_wal()

    namespace_id = db["namespaces"].lookup({"name": namespace})

    commits_to_skip = get_commit_hashes(db, namespace)
    if skip_hashes:
        commits_to_skip.update(skip_hashes)

    item_table = namespace
    version_table = "{}_version".format(namespace)
    version_detail_view = "{}_version_detail".format(namespace)
    changed_table = "{}_changed".format(namespace)
    field_table = "{}_version_field".format(namespace)

    ensure_commits_parent_column(db)

    if csv_:
        convert = build_csv_convert_string(dialect, encoding)
        imports = ["io", "csv"]

    if not convert:
        convert = "json.loads(content)"

    convert_function = compile_convert(convert, imports)

    # Handle URL-based repos by cloning to a temp directory
    if is_repo_url(repo):
        if not silent:
            click.echo(f"Cloning {repo}...")
        resolved_repo = clone_repo_url(repo)
        # For URL repos, filepath should be relative to the repo root
        resolved_filepath = str(Path(resolved_repo) / filepath)
    else:
        resolved_repo = str(Path(repo).resolve())
        resolved_filepath = str(Path(resolved_repo) / filepath)

    # Verify the file exists
    if not Path(resolved_filepath).exists():
        raise click.ClickException(f"File not found: {resolved_filepath}")

    # In-memory caches of the most recent version and last full hash for each item_id
    item_id_to_version, item_id_to_last_full_hash = get_versions_and_hashes(
        db, namespace
    )

    # In-memory cache for db["columns"].lookup(...)
    column_name_to_id = {}

    def column_id(column):
        if column not in column_name_to_id:
            id = db["columns"].lookup(
                {"namespace": namespace_id, "name": column},
                foreign_keys=(("namespace", "namespaces", "id"),),
            )
            column_name_to_id[column] = id
        return column_name_to_id[column]

    can_proceed = not (start_after or start_at)

    for (
        git_commit_at,
        git_hash,
        content,
        parent_hash,
        parent_content,
    ) in iterate_file_versions(
        resolved_repo,
        resolved_filepath,
        branch,
        commits_to_skip=commits_to_skip,
        show_progress=not silent,
        parent_index=parent_index,
    ):
        if not can_proceed:
            if git_hash == start_after:
                can_proceed = True
                # But skip this one and start at the next one
                continue
            elif git_hash == start_at:
                can_proceed = True
            else:
                continue

        if True:  # with db.conn:  # One transaction per git commit processed
            commit_pk = record_commit(
                db, namespace_id, git_hash, git_commit_at, parent_hash
            )
            if not content.strip():
                # Skip empty files
                continue

            # list() to resolve generators for repeated access later
            try:
                items = list(convert_function(content))
            except Exception:
                print("\nError in commit: {}".format(git_hash))
                raise

            # Remove any --ignore columns
            items = remove_ignore_columns(items, ignore)

            if not ids:
                # no --id - so just populate item_table and add item["_commit"]
                items = [
                    {
                        **jsonify_all(fix_reserved_columns(item)),
                        "_commit": commit_pk,
                    }
                    for item in items
                ]
                db[item_table].insert_all(
                    items,
                    column_order=("_id",),
                    alter=True,
                    foreign_keys=(("_commit", "commits", "id"),),
                )
                continue

            # --id is specified, so populate item_version with changes over time
            # Any --id that is a reserved column needs to be renamed first
            fixed_ids = set(
                fix_reserved_columns(
                    {id: 1 for id in ids},
                ).keys()
            )
            # Validate all items in the commit have ID columns - raises ClickException if not
            validate_items_have_id_columns(items, ids, git_hash)

            # True parent-edge state for a non-linear edge: the iterator
            # supplies the parent blob only when the edge does not point at
            # the commit we just yielded. For an ordinary linear edge there
            # is no parent blob, and parent state is reconstructed on demand
            # for changed items from SQLite instead of held all in memory.
            edge_state_by_id = None
            if parent_content is not None and parent_content.strip():
                parent_items = remove_ignore_columns(
                    list(convert_function(parent_content)), ignore
                )
                edge_state_by_id = index_items_by_id(parent_items, fixed_ids)

            # Use this to detect IDs that are duplicated in the same commit
            item_ids_seen_in_this_commit = set()

            # Which of these are new versions of things we have seen before?
            for item in items:
                item = fix_reserved_columns(item)
                item_id = _hash(dict((id, item.get(id)) for id in fixed_ids))
                if item_id in item_ids_seen_in_this_commit:
                    # Ensure there are not multiple items in this commit with the same ID
                    if not ignore_duplicate_ids:
                        raise DuplicateIdsException(
                            git_hash, items, fixed_ids, item_id
                        )
                    else:
                        # Skip this one
                        continue

                item_ids_seen_in_this_commit.add(item_id)

                # Has it changed along the explicitly selected parent edge?
                item_full_hash = _hash(item)

                # JSONify any lists/dicts to assist later comparison with row from DB
                item_flattened = jsonify_all(item)

                if debug:
                    db["debug"].insert(
                        {
                            "hash": item_full_hash,
                            "content": json.dumps(
                                item, default=repr, sort_keys=True
                            ),
                        },
                        pk="hash",
                        replace=True,
                    )

                if edge_state_by_id is not None:
                    # Non-linear edge: diff against the exact parent blob
                    parent_item = edge_state_by_id.get(item_id)
                    item_is_new = parent_item is None
                    field_rows, changed_columns = diff_item_against_parent(
                        item, parent_item
                    )
                    has_changes = item_is_new or bool(changed_columns)
                else:
                    # Linear edge: a cheap full-hash comparison first so that
                    # unchanged items never trigger a SQLite reconstruction.
                    item_is_new = item_id not in item_id_to_last_full_hash
                    if not item_is_new and (
                        item_id_to_last_full_hash.get(item_id) == item_full_hash
                    ):
                        continue
                    parent_item = (
                        None
                        if item_is_new
                        else get_latest_item_state(db, namespace, item_id)
                    )
                    field_rows, changed_columns = diff_item_against_parent(
                        item, parent_item
                    )
                    has_changes = item_is_new or bool(changed_columns)

                if not has_changes:
                    # Identical to the selected parent edge: no new version.
                    item_id_to_last_full_hash[item_id] = item_full_hash
                    continue

                item_id_to_last_full_hash[item_id] = item_full_hash
                version = item_id_to_version.get(item_id, 0) + 1
                item_id_to_version[item_id] = version

                # Add or update item
                item_pk = db[item_table].lookup(
                    {"_item_id": item_id},
                    column_order=("_id", "_item_id"),
                    foreign_keys=(("_commit", "commits", "id"),),
                    pk="_id",
                )
                db[item_table].update(
                    item_pk,
                    dict(item_flattened, _item_id=item_id, _commit=commit_pk),
                    alter=True,
                )

                # Legacy sparse item_version table: only changed columns carry
                # a value; unchanged columns stay NULL there. The full typed
                # picture lives in the field table.
                updated_values = sparse_changed_values(item_flattened, field_rows)

                if full_versions:
                    # Record full copies in item_version
                    item_version = dict(
                        item_flattened,
                        _item=item_pk,
                        _version=version,
                        _commit=commit_pk,
                    )
                else:
                    item_version = dict(
                        updated_values,
                        _item=item_pk,
                        _version=version,
                        _commit=commit_pk,
                        _item_full_hash=item_full_hash,
                    )

                item_version_id = (
                    db[version_table]
                    .insert(
                        item_version,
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

                # Persist the typed field-level audit trail (absolute values)
                db[field_table].insert_all(
                    (
                        {
                            "item_version": item_version_id,
                            "column": column_id(column),
                            "kind": kind,
                            "value": value,
                            "changed": 1 if changed else 0,
                        }
                        for column, kind, value, changed in field_rows
                    ),
                    pk=("item_version", "column"),
                    alter=True,
                    foreign_keys=(
                        ("item_version", version_table, "_id"),
                        ("column", "columns", "id"),
                    ),
                )

                # Record which columns changed in the changed m2m table
                db[changed_table].insert_all(
                    (
                        {
                            "item_version": item_version_id,
                            "column": column_id(column),
                        }
                        for column in changed_columns
                    ),
                    pk=("item_version", "column"),
                    foreign_keys=(
                        ("item_version", version_table, "_id"),
                        ("column", "columns", "id"),
                        ("namespace", "namespaces", "id"),
                    ),
                )

    # Create any necessary views
    create_views(db, namespace)
    # ... and indexes
    if db[version_table].exists():
        db[version_table].create_index(["_item"], if_not_exists=True)
        db[version_table].create_index(["_commit"], if_not_exists=True)
    if db[field_table].exists():
        db[field_table].create_index(["item_version"], if_not_exists=True)


def _hash(record):
    return hashlib.sha1(
        json.dumps(record, separators=(",", ":"), sort_keys=True, default=repr).encode(
            "utf8"
        )
    ).hexdigest()


def jsonify_all(item):
    return {key: jsonify_if_needed(value) for key, value in item.items()}


def ensure_commits_parent_column(db):
    """Make sure the commits table can store the chosen Git parent edge."""
    if db["commits"].exists() and "parent" not in db["commits"].columns_dict:
        db.execute("ALTER TABLE commits ADD COLUMN parent TEXT")


def record_commit(db, namespace_id, git_hash, git_commit_at, parent_hash):
    """Record a commit together with the explicitly selected parent edge.

    Re-running an import (same commit ingested twice) finds the existing row
    instead of inserting a duplicate, and backfills the parent edge if an
    older database did not have one yet.
    """
    commit_pk = db["commits"].lookup(
        {"namespace": namespace_id, "hash": git_hash},
        {"commit_at": git_commit_at.isoformat(), "parent": parent_hash},
        foreign_keys=(("namespace", "namespaces", "id"),),
    )
    if parent_hash is not None:
        existing = db["commits"].get(commit_pk)
        if existing.get("parent") is None:
            db["commits"].update(commit_pk, {"parent": parent_hash})
    return commit_pk


def index_items_by_id(items, fixed_ids):
    """Build an item_id -> fixed item dict for a parsed file version."""
    indexed = {}
    for raw_item in items:
        item = fix_reserved_columns(raw_item)
        item_id = _hash(dict((id, item.get(id)) for id in fixed_ids))
        indexed[item_id] = item
    return indexed


def diff_item_against_parent(item, parent_item):
    """Diff one item against its true parent-edge state.

    Returns (field_rows, changed_columns). Each field row is a
    (column, kind, encoded_value, changed) tuple holding the absolute value
    in this version (never a placeholder), so the snapshot can be rebuilt
    from SQLite alone. Comparison uses the original parsed values, so the
    same text with different JSON types (true/"true", 1/"1", [1]/'[1]')
    counts as a real change, and deleting a key is distinct from setting it
    to null.
    """
    field_rows = []
    changed_columns = set()

    if parent_item is None:
        for column, raw_value in item.items():
            if column in RESERVED_SET:
                continue
            kind = value_kind(raw_value)
            encoded = None if kind == KIND_NULL else encode_field_value(raw_value)
            field_rows.append((column, kind, encoded, 1))
            changed_columns.add(column)
        return field_rows, changed_columns

    all_columns = set(item.keys()) | set(parent_item.keys())
    for column in sorted(all_columns):
        if column in RESERVED_SET:
            continue
        if column not in item:
            # Key deleted along this edge: distinct from an explicit null.
            field_rows.append((column, KIND_ABSENT, None, 1))
            changed_columns.add(column)
            continue
        new_raw = item[column]
        kind = value_kind(new_raw)
        encoded = None if kind == KIND_NULL else encode_field_value(new_raw)
        if column not in parent_item or values_differ(
            parent_item[column], new_raw
        ):
            field_rows.append((column, kind, encoded, 1))
            changed_columns.add(column)
        else:
            field_rows.append((column, kind, encoded, 0))
    return field_rows, changed_columns


def sparse_changed_values(item_flattened, field_rows):
    """Legacy sparse item_version payload: only changed, present columns."""
    updated_values = {}
    for column, kind, value, changed in field_rows:
        if changed and kind != KIND_ABSENT:
            updated_values[column] = item_flattened[column]
    return updated_values


def iter_item_field_records(db, namespace, item_id):
    """Yield (version, commit_pk, column, kind, value, changed) from SQLite only."""
    field_table = "{}_version_field".format(namespace)
    version_table = "{}_version".format(namespace)
    item_table = namespace
    if not db[field_table].exists():
        return
    sql = """
    select
        v._version as version,
        v._commit as commit_pk,
        c.name as column,
        f.kind as kind,
        f.value as value,
        f.changed as changed
    from [{field_table}] f
    join [{version_table}] v on f.item_version = v._id
    join [{item_table}] i on v._item = i._id
    join columns c on f.column = c.id
    where i._item_id = ?
    order by v._version, f.rowid
    """.format(
        field_table=field_table,
        version_table=version_table,
        item_table=item_table,
    )
    for row in db.query(sql, [item_id]):
        yield (
            row["version"],
            row["commit_pk"],
            row["column"],
            row["kind"],
            row["value"],
            row["changed"],
        )


def get_latest_item_state(db, namespace, item_id):
    """Return one item's latest stored state via a single indexed query.

    Called only for items whose full hash changed, so the working set stays
    small even on a million-item archive instead of holding every item in
    memory. Returns an empty dict when the item has no stored version.
    """
    field_table = "{}_version_field".format(namespace)
    version_table = "{}_version".format(namespace)
    if not db[field_table].exists():
        return {}
    sql = """
    select c.name as column, f.kind as kind, f.value as value
    from [{field_table}] f
    join [{version_table}] v on f.item_version = v._id
    join [{item_table}] i on v._item = i._id
    join columns c on f.column = c.id
    where i._item_id = ?
      and v._version = (
        select max(vv._version) from [{version_table}] vv
        where vv._item = i._id
      )
    """.format(
        field_table=field_table,
        version_table=version_table,
        item_table=namespace,
    )
    state = {}
    for row in db.query(sql, [item_id]):
        if row["kind"] != KIND_ABSENT:
            state[row["column"]] = decode_field_value(
                row["kind"], row["value"]
            )
    return state


def reconstruct_item_states(db, namespace, item_id):
    """Rebuild one full snapshot per stored version, from SQLite only.

    Field rows hold absolute typed values, so each version reconstructs
    directly without Git and without replaying placeholder markers; an
    absent key is simply omitted from that version's state.
    """
    result = []
    current = None
    for version, commit_pk, column, kind, value, changed in iter_item_field_records(
        db, namespace, item_id
    ):
        if current is None or version != current[0]:
            if current is not None:
                result.append(current)
            current = (version, commit_pk, {})
        if kind != KIND_ABSENT:
            current[2][column] = decode_field_value(kind, value)
    if current is not None:
        result.append(current)
    return result


def build_csv_convert_string(dialect, encoding=None):
    encoding = encoding or "utf-8"
    return textwrap.dedent(
        """
        decoded = content.decode("{encoding}")
        dialect = {dialect}
        reader = csv.DictReader(io.StringIO(decoded), dialect=dialect)
        return reader
        """.format(
            encoding=encoding,
            dialect=(
                '"{}"'.format(dialect)
                if dialect
                else "csv.Sniffer().sniff(decoded[:1024])"
            ),
        )
    ).strip()


def compile_convert(convert, imports):
    # Clean up the provided code
    # If single line and no 'return', add the return
    if "\n" not in convert and not convert.strip().startswith("return "):
        convert = "return {}".format(convert)
    # Compile the code into a function body called fn(content)
    new_code = ["def fn(content):"]
    for line in convert.split("\n"):
        new_code.append("    {}".format(line))
    code_o = compile("\n".join(new_code), "<string>", "exec")
    locals = {}
    globals = {"json": json}
    for import_ in imports:
        globals[import_.split(".")[0]] = __import__(import_)
    exec(code_o, globals, locals)
    return locals["fn"]


def remove_ignore_columns(items, ignore):
    if ignore:
        new_items = []
        for item in items:
            new_item = dict(
                (key, value) for key, value in item.items() if key not in ignore
            )
            new_items.append(new_item)
        return new_items
    else:
        return items


def create_views(db, namespace):
    if db["{}_version".format(namespace)].exists():
        sql = textwrap.dedent(
            """
            select
              commits.commit_at as _commit_at,
              commits.hash as _commit_hash,
              {namespace}_version.*,
              (
                select json_group_array(name) from columns
                where id in (
                  select column from {namespace}_changed
                  where item_version = {namespace}_version._id
                )
            ) as _changed_columns
            from {namespace}_version
              join commits on commits.id = {namespace}_version._commit
            """.format(
                namespace=namespace
            )
        ).strip()
        db.create_view(
            "{namespace}_version_detail".format(namespace=namespace),
            sql,
            ignore=True,
        )
    if db["commits"].exists():
        # Pure-SQL view of the explicitly selected Git parent edge for every
        # ingested commit, so edges can be audited without opening Git again.
        edge_sql = textwrap.dedent(
            """
            select
              commits.id as commit_id,
              commits.hash as commit_hash,
              commits.commit_at as commit_at,
              commits.parent as parent_hash
            from commits
            where commits.namespace = (
              select id from namespaces where name = '{namespace}'
            )
            """.format(
                namespace=namespace.replace("'", "''")
            )
        ).strip()
        db.create_view(
            "{namespace}_edge".format(namespace=namespace),
            edge_sql,
            ignore=True,
        )


def get_commit_hashes(db, namespace):
    return (
        set(
            r[0]
            for r in db.execute(
                """
            select hash from commits
            where namespace = (
                select id from namespaces where name = ?
            )
        """,
                [namespace],
            ).fetchall()
        )
        if db["commits"].exists()
        else set()
    )


def get_versions_and_hashes(db, namespace):
    item_id_to_version = {}
    item_id_to_last_full_hash = {}
    if db[namespace + "_version"].exists():
        sql = """
        select
            {namespace}._item_id as item_id,
            max({namespace}_version._version) as max_version,
            {namespace}_version._item_full_hash as item_full_hash
        from
            {namespace}_version
            join {namespace} on {namespace}_version._item = {namespace}._id
        group by
            _item_id
        """.format(
            namespace=namespace
        )
        for row in db.query(sql):
            item_id_to_version[row["item_id"]] = row["max_version"]
            item_id_to_last_full_hash[row["item_id"]] = row["item_full_hash"]
    return item_id_to_version, item_id_to_last_full_hash


def validate_items_have_id_columns(items, ids, git_hash):
    _ids_set = set(ids)
    bad_items = [
        bad_item for bad_item in items if not _ids_set.issubset(bad_item.keys())
    ]
    if bad_items:
        raise click.ClickException(
            "Commit: {} - every item must have the --id keys. These items did not:\n{}".format(
                git_hash, json.dumps(bad_items[:5], indent=4, default=str)
            )
        )


class DuplicateIdsException(click.ClickException):
    def __init__(self, git_hash, items, fixed_ids, item_id):
        message = "Commit: {} - found multiple items with the same ID:\n{}".format(
            git_hash,
            json.dumps(
                [
                    item
                    for item in items
                    if _hash(dict((id, item.get(id)) for id in fixed_ids)) == item_id
                ][:5],
                indent=4,
                default=str,
            ),
        )
        super().__init__(message)


@cli.command("edges")
@click.argument("database", type=click.Path(exists=True, dir_okay=False))
@click.option(
    "-n",
    "--namespace",
    default="item",
    help="Namespace used when the history was imported",
)
def edges(database, namespace):
    """Print the selected Git parent edge of every ingested commit."""
    db = sqlite_utils.Database(database)
    edge_view = "{}_edge".format(namespace)
    if not db[edge_view].exists():
        raise click.ClickException(
            "No edge view for namespace '{}' in this database".format(namespace)
        )
    rows = db.query(
        "select commit_hash, parent_hash, commit_at from [{}] "
        "order by commit_id".format(edge_view)
    )
    for row in rows:
        click.echo(
            "{} <- {}".format(
                row["commit_hash"], row["parent_hash"] or "(root)"
            )
        )


@cli.command("reconstruct")
@click.argument("database", type=click.Path(exists=True, dir_okay=False))
@click.argument("item_id")
@click.option(
    "-n",
    "--namespace",
    default="item",
    help="Namespace used when the history was imported",
)
def reconstruct(database, item_id, namespace):
    """Reconstruct every stored version of one item from SQLite only.

    The output is JSON with original JSON types restored, proving that the
    field-level audit trail can be replayed without re-opening Git.
    """
    db = sqlite_utils.Database(database)
    states = reconstruct_item_states(db, namespace, item_id)
    if not states:
        raise click.ClickException(
            "No versions found for item_id {} in namespace '{}'".format(
                item_id, namespace
            )
        )
    payload = [
        {"_version": version, "_commit": commit_pk, "state": state}
        for version, commit_pk, state in states
    ]
    click.echo(json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2))
