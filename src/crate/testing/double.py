# -*- coding: utf-8; -*-
#
# Licensed to CRATE Technology GmbH ("Crate") under one or more contributor
# license agreements.  See the NOTICE file distributed with this work for
# additional information regarding copyright ownership.  Crate licenses
# this file to you under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.  You may
# obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.  See the
# License for the specific language governing permissions and limitations
# under the License.
#
# However, if you have executed another commercial license agreement
# with Crate these terms will supersede the license and you may use the
# software solely pursuant to the terms of the relevant commercial agreement.

"""
In-process test double for the Crate SQL service.

The double does not parse SQL.  Instead it records, for every received
request, one receipt per positional placeholder ($1, $2, ...) with the
actual value and its resolved Python type, so tests can verify what the
wire would have received without standing up a database.
"""

import re
import typing as t
from dataclasses import dataclass, field

_POSITIONAL_RE = re.compile(r"\$(\d+)")


@dataclass(frozen=True)
class PositionReceipt:
    """What the service received at one positional placeholder slot."""

    request_index: int
    statement: str
    position: int
    value: t.Any
    type_name: str
    row_index: t.Optional[int] = None


@dataclass
class RequestReceipt:
    """The decoded contents of one ``sql()`` call."""

    request_index: int
    stmt: str
    args: t.Optional[t.List[t.Any]]
    bulk_args: t.List[t.List[t.Any]]
    positions: t.List[PositionReceipt] = field(default_factory=list)


class RecordingClient:
    """Drop-in replacement for :class:`crate.client.http.Client`.

    Only ``sql`` and the small surface exercised by
    :class:`crate.client.connection.Connection` are implemented.  Every call
    appends a :class:`RequestReceipt` describing the actual received
    positions; ``sql`` returns a minimal successful response so cursors keep
    working.
    """

    active_servers = ["http://recording.test:4200"]

    def __init__(self) -> None:
        self.receipts: t.List[RequestReceipt] = []

    def sql(
        self,
        stmt: str,
        parameters: t.Any = None,
        bulk_parameters: t.Any = None,
    ) -> t.Dict[str, t.Any]:
        request_index = len(self.receipts)
        positions = self._positions(
            request_index, stmt, parameters, bulk_parameters
        )
        self.receipts.append(
            RequestReceipt(
                request_index=request_index,
                stmt=stmt,
                args=list(parameters) if parameters is not None else None,
                bulk_args=(
                    [list(row) for row in bulk_parameters]
                    if bulk_parameters
                    else []
                ),
                positions=positions,
            )
        )
        return {
            "cols": [],
            "col_types": [],
            "rows": [],
            "rowcount": 0,
            "duration": 0,
            "results": [{"rowcount": 0}],
        }

    @staticmethod
    def _positions(
        request_index: int,
        stmt: str,
        parameters: t.Any,
        bulk_parameters: t.Any,
    ) -> t.List[PositionReceipt]:
        markers = sorted({int(match) for match in _POSITIONAL_RE.findall(stmt)})
        receipts: t.List[PositionReceipt] = []
        if parameters:
            for position in markers:
                value = parameters[position - 1]
                receipts.append(
                    PositionReceipt(
                        request_index=request_index,
                        statement=stmt,
                        position=position,
                        value=value,
                        type_name=type(value).__name__,
                    )
                )
        elif bulk_parameters:
            for row_index, row in enumerate(bulk_parameters):
                for position in markers:
                    value = row[position - 1]
                    receipts.append(
                        PositionReceipt(
                            request_index=request_index,
                            statement=stmt,
                            position=position,
                            value=value,
                            type_name=type(value).__name__,
                            row_index=row_index,
                        )
                    )
        return receipts

    def values_for(
        self, position: int
    ) -> t.List[t.Tuple[t.Any, str, t.Optional[int]]]:
        """All ``(value, type_name, row_index)`` receipts for one position."""
        return [
            (receipt.value, receipt.type_name, receipt.row_index)
            for request in self.receipts
            for receipt in request.positions
            if receipt.position == position
        ]

    def close(self) -> None:
        return None
