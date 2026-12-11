# SPDX-FileCopyrightText: 2026 spdx contributors
#
# SPDX-License-Identifier: Apache-2.0
"""Command-line helper for legacy verification-code reconciliation.

Reads a ticket JSON file, prints a compact receipt, and, only for a unique
result, writes a normal SPDX JSON supplement.
"""

from __future__ import annotations

import json
import sys

import click

from spdx_tools.spdx.legacy_verification.document import write_supplement
from spdx_tools.spdx.legacy_verification.model import ReconciliationStatus
from spdx_tools.spdx.legacy_verification.ticket import reconcile_ticket


@click.command()
@click.option(
    "--ticket",
    "-t",
    required=True,
    type=click.File("r", encoding="utf-8"),
    help="Ticket JSON containing revisions and original-identity evidence (use '-' for stdin).",
)
@click.option(
    "--outfile",
    "-o",
    help="Write a normal SPDX JSON supplement here. Only a unique reconciliation may be written.",
)
@click.option(
    "--allow-multiple/--exactly-once",
    default=False,
    help=(
        "Allow an original to participate in several packages instead of requiring exactly once."
    ),
)
@click.option("--pretty/--compact", default=True, help="Pretty-print the receipt JSON.")
def main(ticket, outfile: str, allow_multiple: bool, pretty: bool):
    """Reconcile an old Tag-Value exclusion line with package evidence."""
    try:
        result = reconcile_ticket(ticket.read(), require_exactly_once=not allow_multiple)
        receipt = result.to_dict()
        text = json.dumps(receipt, indent=2 if pretty else None, sort_keys=False)
        click.echo(text)
        if result.status == ReconciliationStatus.UNIQUE:
            if outfile:
                write_supplement(result, outfile)
        elif outfile:
            click.echo(
                "No supplement written: the reconciliation is "
                f"{result.status.value}. See the receipt above.",
                err=True,
            )
            sys.exit(1)
    except (OSError, ValueError, KeyError) as error:
        click.echo(f"Reconciliation failed: {error}", err=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
