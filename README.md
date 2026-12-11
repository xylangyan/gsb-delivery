# sqlite-transform

![No longer maintained](https://img.shields.io/badge/no%20longer-maintained-red)
[![PyPI](https://img.shields.io/pypi/v/sqlite-transform.svg)](https://pypi.org/project/sqlite-transform/)
[![Changelog](https://img.shields.io/github/v/release/simonw/sqlite-transform?include_prereleases&label=changelog)](https://github.com/simonw/sqlite-transform/releases)
[![Tests](https://github.com/simonw/sqlite-transform/workflows/Test/badge.svg)](https://github.com/simonw/sqlite-transform/actions?query=workflow%3ATest)
[![License](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](https://github.com/dogsheep/sqlite-transform/blob/main/LICENSE)

Tool for running transformations on columns in a SQLite database.

> **:warning: This tool is no longer maintained**
>
> I added a new tool to [sqlite-utils](https://sqlite-utils.datasette.io/) called [sqlite-utils convert](https://sqlite-utils.datasette.io/en/stable/cli.html#converting-data-in-columns) which provides a super-set of the functionality originally provided here. `sqlite-transform` is no longer maintained, and I recommend switching to using `sqlite-utils convert` instead.

## How to install

    pip install sqlite-transform

## parsedate and parsedatetime

These subcommands will run all values in the specified column through `dateutils.parser.parse()` and replace them with the result, formatted as an ISO timestamp or ISO date.

For example, if a row in the database has an `opened` column which contains `10/10/2019 08:10:00 PM`, running the following command:

    sqlite-transform parsedatetime my.db mytable opened

Will result in that value being replaced by `2019-10-10T20:10:00`.

Using the `parsedate` subcommand here would result in `2019-10-10` instead.

In the case of ambiguous dates such as `03/04/05` these commands both default to assuming American-style `mm/dd/yy` format. You can pass `--dayfirst` to specify that the day should be assumed to be first, or `--yearfirst` for the year.

## jsonsplit

The `jsonsplit` subcommand takes columns that contain a comma-separated list, for example a `tags` column containing records like `"trees,park,dogs"` and converts it into a JSON array `["trees", "park", "dogs"]`.

This is useful for taking advantage of Datasette's [Facet by JSON array](https://docs.datasette.io/en/stable/facets.html#facet-by-json-array) feature.

    sqlite-transform jsonsplit my.db mytable tags

It defaults to splitting on commas, but you can specify a different delimiter character using the `--delimiter` option, for example:

    sqlite-transform jsonsplit \
        my.db mytable tags --delimiter ';'

Values within the array will be treated as strings, so a column containing `123,552,775` will be converted into the JSON array `["123", "552", "775"]`.

You can specify a different type for these values using `--type int` or `--type float`, for example:

    sqlite-transform jsonsplit \
        my.db mytable tags --type int

This will result in that column being converted into `[123, 552, 775]`.

## lambda for executing your own code

The `lambda` subcommand lets you specify Python code which will be executed against the column.

Here's how to convert a column to uppercase:

    sqlite-transform lambda my.db mytable mycolumn --code='str(value).upper()'

The code you provide will be compiled into a function that takes `value` as a single argument. You can break your function body into multiple lines, provided the last line is a `return` statement:

    sqlite-transform lambda my.db mytable mycolumn --code='value = str(value)
    return value.upper()'

You can also specify Python modules that should be imported and made available to your code using one or more `--import` options:

    sqlite-transform lambda my.db mytable mycolumn \
        --code='"\n".join(textwrap.wrap(value, 10))' \
        --import=textwrap

The `--dry-run` option will output a preview of the transformation against the first ten rows, without modifying the database.

## Saving the result to a separate column

Each of these commands accepts optional `--output` and `--output-type` options. These can be used to save the result of the transformation to a separate column, which will be created if the column does not already exist.

To save the result of `jsonsplit` to a new column called `json_tags`, use the following:

    sqlite-transform jsonsplit my.db mytable tags \
      --output json_tags

The type of the created column defaults to `text`, but a different column type can be specified using `--output-type`. This example will create a new floating point column called `float_id` with a copy of each item's ID increased by 0.5:

    sqlite-transform lambda my.db mytable id \
      --code 'float(value) + 0.5' \
      --output float_id \
      --output-type float

You can drop the original column at the end of the operation by adding `--drop`.

## Splitting a column into multiple columns

Sometimes you may wish to convert a single column into multiple derived columns. For example, you may have a `location` column containing `latitude,longitude` values which you wish to split out into separate `latitude` and `longitude` columns.

You can achieve this using the `--multi` option to `sqlite-transform lambda`. This option expects your `--code` function to return a Python dictionary: new columns well be created and populated for each of the keys in that dictionary.

For the `latitude,longitude` example you would use the following:

    sqlite-transform lambda demo.db places location \
      --code 'return {
        "latitude": float(value.split(",")[0]),
        "longitude": float(value.split(",")[1]),
      }' --multi

The type of the returned values will be taken into account when creating the new columns. In this example, the resulting database schema will look like this:

```sql
CREATE TABLE [places] (
    [location] TEXT,
    [latitude] FLOAT,
    [longitude] FLOAT
);
```
The code function can also return `None`, in which case its output will be ignored.

You can drop the original column at the end of the operation by adding `--drop`.

## Warehouse relocation approval engine (`sqlite_transform.warehouse`)

A self-contained SQLite-backed engine for the warehouse reorganization scenario
(task `GSB1109-PERSONAL-62492`). It models warehouse-scoped location numbers
(`UNIQUE(warehouse, loc_code)`, so another warehouse may also have location
`10`), physical originals (`a`–`e`), subordinate tickets linked to an item
through its original location and following the item's actual location,
approval orders with pre-switch value conditions, per-item transit-slot
grants (`b -> W:99`, `e -> W:98`), and work-order precedence chains.

The canonical fixtures are seeded by `seed_prompt_world(engine, scenario="full")`:
`W:10/20/30` hold `a/b/c` with the approved rotation to `W:20/30/10`;
`W:40/50` hold `d/e`; transit slots `W:98/99` exist, are marked
`slot_kind='transit'` and `allow_empty=1`; warehouse `X` also has `X:10` with
item `x`; every item has subordinate tickets whose `original_location_id` stays
fixed while `location_id` follows the move.

```python
from sqlite_transform.warehouse import WarehouseEngine, prompt_spec
from sqlite_transform.warehouse import seed_prompt_world

engine = WarehouseEngine("warehouse.db")          # creates schema with real constraints
seed_prompt_world(engine, scenario="full")

receipt = engine.submit(prompt_spec("rotation"))  # atomic complete before/after publish
receipt = engine.submit(prompt_spec("b99"))        # staged via the granted W:99 for b
receipt = engine.run_work_orders(prompt_spec("rings-ok"))          # e->98, b->99
receipt = engine.run_work_orders(prompt_spec("rings-deadlock"))    # only shared W:99
print(receipt.ok, receipt.wait_cycle)            # False ['b','c','d','e'] on deadlock

engine.get_item_versions("a")
# {"before": {"warehouse":"W","code":10,...}, "after": {"warehouse":"W","code":20,...},
#  "tickets": [{"ticket_id":"TICKET-a","original_code":10,"current_code":20, ...}]}
```

Behavior guarantees implemented by `sqlite_transform/warehouse.py`:

- One transaction per submission: every reader connection sees either the
  complete pre-switch table or the complete post-switch table; a blocked or
  invalid submission rolls back and leaves the tables logically unchanged
  (no partial publication).
- Original-value conditions and move origins are evaluated against the full
  pre-switch table, never against intermediate staged states.
- The schema enforces composite location uniqueness, foreign keys
  (`PRAGMA foreign_keys=ON`), and `CHECK` rules live; violations surface as
  `ConstraintViolationError` / `sqlite3.IntegrityError`.
- The staged planner (BFS over occupancy states) only moves an item into an
  empty slot, only uses transit slots listed in the approval's grants, and
  honors work-order precedence (e.g. `d` reaches `W:50` before `c` reaches
  `W:10`; `a` reaches `W:20` before `e` reaches `W:40`).
- Infeasible work orders return a blocked receipt (`status="blocked"`) with
  `stuck_group`, `wait_cycle`, `mutual_wait_items`, `transit_contention` and
  typed `edges` (target occupancy / precedence / transit contention), so the
  receipt points at the mutually waiting originals. With only `W:99` shared
  by `b` and `e`, the reported cycle is `b -> c -> d -> e -> b`.
- Duplicate target numbers are rejected up front with both item ids and the
  conflict `(warehouse, code)` (`DuplicateTargetError` in strict mode).
- Ordinary multi-field writes keep working via
  `WarehouseEngine.multi_field_write` / `generic_insert` and the module-level
  `multi_field_write(db_path, table, key_column, key_value, fields)`; all
  validation rules and unrelated rows/data are untouched.

Built-in specs: `rotation`, `b99`, `blocked`, `rings-ok`, `rings-deadlock`,
`shared-99-ok`, `duplicate`. Specs are JSON mappings and accept the Chinese
domain keys (`原件`, `目标库位`, `原库位`, `仓库`, `库位号`, `过渡位许可`,
`工单`, `原值条件`) as well as string slots like `"W:99"`.

Command line:

```bash
python -m sqlite_transform.warehouse demo          # runs and self-checks every scenario
python -m sqlite_transform.warehouse init w.db --scenario full
python -m sqlite_transform.warehouse apply w.db --spec approval.json --mode planned
python -m sqlite_transform.warehouse query w.db a
python -m sqlite_transform.warehouse scenario rings-deadlock
sqlite-transform warehouse demo                   # same engine via the package CLI
```

The scenario suite is `tests/test_warehouse_relocation.py` (18 tests covering
rotation, tickets/versions, preconditions, grants, both two-ring outcomes, the
deadlock cycle, duplicate targets, reader visibility during an open
transaction, live constraints, generic writes and the CLI). Run it with:

```bash
pytest tests/test_warehouse_relocation.py
```

## Disabling the progress bar

By default each command will show a progress bar. Pass `-s` or `--silent` to hide that progress bar.
