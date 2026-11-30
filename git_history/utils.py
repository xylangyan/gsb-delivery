import hashlib
import json
import re
import textwrap

RESERVED = (
    "_id",
    "_item_full_hash",
    "_item",
    "_item_id",
    "_version",
    "_commit",
    "_item_id",
    "_commit_at",
    "_commit_hash",
    "_changed_columns",
    "rowid",
)
reserved_with_suffix_re = re.compile("^({})_*$".format("|".join(RESERVED)))
RESERVED_SET = set(RESERVED)


def fix_reserved_columns(item):
    if not any(reserved_with_suffix_re.match(key) for key in item):
        return item

    return {_fix_key(key): item[key] for key in item}


def _fix_key(key):
    # Add a trailing _ if it's reserved or reserved with _ suffix
    if reserved_with_suffix_re.match(key):
        return key + "_"
    else:
        return key


def jsonify_if_needed(value):
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, default=repr, ensure_ascii=False, sort_keys=True)
    else:
        return value


def hash_record(record):
    """Stable hash used to identify an item or a full item version."""
    return hashlib.sha1(
        json.dumps(
            record, separators=(",", ":"), sort_keys=True, default=repr
        ).encode("utf8")
    ).hexdigest()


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
