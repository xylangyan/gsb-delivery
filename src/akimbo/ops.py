import awkward as ak


def rename(arr: ak.Array, where: str, to: str) -> ak.Array:
    """Assign new field name to given location in the structure

    Parameters
    ----------
    arr: array to change
    where: str | tuple[str]
        location we would like to rename
    to: str
        new name
    """
    lay = ak.copy(arr.layout)
    where = list(where) if isinstance(where, tuple) else [where]
    parent = None
    bit = lay
    this = None
    while where:
        if getattr(bit, "contents", None):
            this = bit.fields.index(where.pop(0))
            parent, bit = bit, bit.contents[this]
        else:
            parent, bit = bit, bit.content
    parent.fields[this] = to
    return ak.Array(lay)


def join(
    arr: ak.Array,
    other: ak.Array,
    key: str,
    colname: str = "match",
    sort: bool = False,
    rkey: str | None = None,
    numba: bool = True,
    plan: bool = False,
    **plan_kwargs,
):
    """DB ORM-style left join to other dataframe/series with nesting but no copy

    Related records of the ``other`` table will appear as a list under the new field
    ``colname`` for all matching keys. This is the speed and memory efficient way
    to doing a pandas-style merge/join, which explodes out the values to a much
    bigger memory footprint.

    The left rows - and their positions and pandas labels - are preserved in
    their original order. Every left row receives the full group of matches
    for its key, including when several left rows share that key. Right records
    inside each nested list keep their original right-table order.

    Parameters
    ----------
    other: series or table
    key: name of the field in this table to match on
    colname: the field that will be added to each record. This field will exist even
        if there are no matches, in which case the list will be empty.
    sort: accepted for backwards compatibility. Grouping is always performed
        internally without reordering either table, so this flag no longer
        changes the result.
    rkey: if the name of the field to match on is different in the ``other`` table.
    numba: accepted for backwards compatibility; the join is vectorised with
        numpy and does not require numba.
    plan: if True, return a :class:`akimbo.joins.NestedJoinPlan` for on-demand
        windows instead of materialising the whole nested table.
    """
    from akimbo.joins import NestedJoinPlan, join_array

    if key not in arr.fields:
        raise ValueError(f"key {key!r} not found in left table")
    if (rkey or key) not in other.fields:
        raise ValueError(f"key {rkey or key!r} not found in right table")
    if plan:
        return NestedJoinPlan(
            arr, other, key, colname=colname, rkey=rkey, **plan_kwargs
        )
    if plan_kwargs:
        raise TypeError(
            f"unexpected arguments without plan=True: {sorted(plan_kwargs)}"
        )
    out = join_array(arr, other, key, colname=colname, rkey=rkey)
    return out
