import click
import json as std_json
import os
from . import load_csv, load_json, compare, human_text
from .rehearsal import rehearse as run_rehearsal, RehearsalError


@click.command()
@click.version_option()
@click.argument(
    "previous",
    type=click.Path(exists=True, file_okay=True, dir_okay=False, allow_dash=False),
    required=False,
)
@click.argument(
    "current",
    type=click.Path(exists=True, file_okay=True, dir_okay=False, allow_dash=False),
    required=False,
)
@click.option(
    "--key", type=str, default=None, help="Column to use as a unique ID for each row"
)
@click.option(
    "--format",
    type=click.Choice(["csv", "tsv", "json"]),
    default=None,
    help="Explicitly specify input format (csv, tsv, json) instead of auto-detecting",
)
@click.option(
    "--json", type=bool, default=False, help="Output changes as JSON", is_flag=True
)
@click.option(
    "--singular",
    type=str,
    default=None,
    help="Singular word to use, e.g. 'tree' for '1 tree'",
)
@click.option(
    "--plural",
    type=str,
    default=None,
    help="Plural word to use, e.g. 'trees' for '2 trees'",
)
@click.option(
    "--show-unchanged",
    is_flag=True,
    help="Show unchanged fields for rows with at least one change",
)
@click.option(
    "extras",
    "--extra",
    type=(str, str),
    multiple=True,
    help="key: format string - define extra fields to display",
)
@click.option(
    "--rehearse",
    type=click.Path(exists=True, file_okay=True, dir_okay=False, allow_dash=False),
    default=None,
    help="Run an offline rehearsal work order described by this JSON file",
)
def cli(
    previous,
    current,
    key,
    format,
    json,
    singular,
    plural,
    show_unchanged,
    extras,
    rehearse,
):
    "Diff two CSV or JSON files"
    dialect = {
        "csv": "excel",
        "tsv": "excel-tab",
    }

    if rehearse:
        if previous or current or key or extras:
            raise click.UsageError(
                "Rehearsal mode takes a work order file and cannot be combined with two input files, --key or --extra",
                ctx=click.get_current_context(),
            )
        try:
            with open(rehearse, encoding="utf-8") as fp:
                work_order = std_json.load(fp)
            result = run_rehearsal(
                work_order, base_dir=os.path.dirname(os.path.abspath(rehearse))
            )
        except RehearsalError as error:
            raise click.ClickException(str(error))
        except std_json.JSONDecodeError as error:
            raise click.ClickException("Invalid work order JSON: {}".format(error))
        if json:
            print(std_json.dumps(result, indent=4, ensure_ascii=False, default=str))
        else:
            print(_rehearsal_text(result))
        if not result.get("ok"):
            raise click.exceptions.Exit(1)
        return

    if previous is None or current is None:
        raise click.UsageError(
            "Two input files are required unless --rehearse is used",
            ctx=click.get_current_context(),
        )
    if extras and json:
        raise click.UsageError(
            "Extra fields are not supported in JSON output mode",
            ctx=click.get_current_context(),
        )

    def load(filename):
        if format == "json":
            return load_json(open(filename), key=key)
        else:
            return load_csv(
                open(filename, newline=""), key=key, dialect=dialect.get(format)
            )

    previous_data = load(previous)
    current_data = load(current)

    diff = compare(previous_data, current_data, show_unchanged)
    if json:
        print(std_json.dumps(diff, indent=4))
    else:
        print(
            human_text(diff, key, singular, plural, current=current_data, extras=extras)
        )


def _rehearsal_text(result):
    lines = []
    if result.get("ok"):
        lines.append(
            "columns: {}".format(
                ", ".join(result["columns"]) if result["columns"] else "(none)"
            )
        )
        lines.append("cost: {}".format(result["cost"]))
        for volume in result["volumes"]:
            lines.append("")
            lines.append("volume: {}".format(volume["volume"]))
            diff = volume["diff"]
            if diff["added"]:
                lines.append("  added: {}".format(std_json.dumps(diff["added"], ensure_ascii=False)))
            if diff["removed"]:
                lines.append("  removed: {}".format(std_json.dumps(diff["removed"], ensure_ascii=False)))
            if diff["changed"]:
                lines.append("  changed: {}".format(std_json.dumps(diff["changed"], ensure_ascii=False)))
            if not (diff["added"] or diff["removed"] or diff["changed"]):
                lines.append("  no differences")
            for digest, info in volume.get("current_summary", {}).get("digests", {}).items():
                lines.append(
                    "  digest {}: originals={} representative={}".format(
                        digest[:12], info["originals"], info["representative"]
                    )
                )
        for report in result.get("reports", []):
            lines.append("")
            checkpoint = report.get("checkpoint") or {}
            suffix = " @ {}".format(checkpoint["through"]) if checkpoint.get("through") else ""
            lines.append("report: {}{}".format(report["report"], suffix))
            lines.append("  received: {}".format(report.get("received", [])))
            lines.append("  ok: {}".format(report.get("ok")))

    else:
        lines.append("rehearsal failed")
        for failure in result.get("failures", []):
            lines.append(
                "  {}: {}{}".format(
                    failure.get("volume", failure.get("report", "?")),
                    failure.get("reason", "failure"),
                    " originals={}".format(failure["originals"])
                    if failure.get("originals")
                    else "",
                )
            )
    return "\n".join(lines)
