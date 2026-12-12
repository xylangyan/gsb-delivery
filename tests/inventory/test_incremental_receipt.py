"""Regression sample: incremental receipt around a warehouse shutdown.

The round A C discrepancy is delivered to the on-duty side before the whole
round A receipt has been submitted. While the B lookup keeps timing out, the
already delivered C payload stays inspectable and the round A receipt never
reaches its final receipt. The recovered round B list and discrepancy sheet
must then share one version.
"""

from __future__ import annotations

from asyncio import Future

import pytest

from graphql import (
    ExperimentalIncrementalExecutionResults,
    GraphQLSchema,
    build_schema,
    experimental_execute_incrementally,
    parse,
)
from graphql.pyutils import is_awaitable

from .model import (
    ACCEPTANCE_ROUND_B,
    C_ORIGINAL,
    ROUND_B_POSITIONS,
    Disposition,
    ImportState,
    LineItem,
    ReceiptError,
    ReceiptRecord,
    build_round_a_discrepancy,
    build_round_b_discrepancy,
    positions_of,
)
from .receipts import (
    FAILURE,
    value_field_resolver,
)

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


incremental_schema: GraphQLSchema = build_schema(
    """
    type Item { sku: String!, id: String, note: String }
    type Query { items(kind: String!): [Item!] maybe(kind: String!): [Item] }
    """
)

ROUND_A_INCREMENTAL = """
query RoundA {
  ... @defer(label: "C") {
    C: maybe(kind: "C") { sku id note }
  }
  ... @defer(label: "B") {
    B: items(kind: "B") { sku id }
  }
}
"""


def failing_item(_item, _info) -> None:
    raise RuntimeError(FAILURE)


def round_a_root(b_timeout: Future[list] | None = None):
    def items(_root, _info, kind: str):
        if kind == "B":
            return [b_timeout] if b_timeout is not None else [
                {"sku": failing_item, "id": "S11", "note": "old"}
            ]
        return []

    def maybe(_root, _info, kind: str):
        return [
            {"sku": failing_item, "id": "R11", "note": "手工核对"},
            {"sku": "S12", "id": "R12", "note": None},
        ]

    return {"items": items, "maybe": maybe}


def describe_round_a_delivery_before_submission():
    async def delivers_the_c_patch_before_the_final_receipt():
        b_timeout: Future[list] = Future()

        result = experimental_execute_incrementally(
            incremental_schema,
            parse(ROUND_A_INCREMENTAL),
            round_a_root(b_timeout),
            field_resolver=value_field_resolver,
        )
        if is_awaitable(result):
            result = await result
        assert isinstance(result, ExperimentalIncrementalExecutionResults)

        initial = result.initial_result.formatted
        assert initial["data"] == {}
        assert initial["hasNext"] is True
        labels = {
            pending["label"]: pending["id"] for pending in initial["pending"]
        }
        assert labels == {"C": "0", "B": "1"}

        stream = result.subsequent_results
        patch = await anext(stream)
        formatted = patch.formatted
        incremental = formatted["incremental"]
        c_payload = next(item for item in incremental if item["id"] == labels["C"])
        assert c_payload["data"] == {
            "C": [None, {"sku": "S12", "id": "R12", "note": None}]
        }
        error = c_payload["errors"][0]
        assert error["message"] == FAILURE
        assert error["path"] == ["C", 0, "sku"]

        # Shutdown before the B timeout settles and before the final receipt.
        await stream.aclose()
        assert formatted["hasNext"] is True

        # The delivered C patch stays inspectable after the shutdown.
        assert c_payload["data"]["C"][1]["sku"] == "S12"
        assert c_payload["errors"][0]["path"][0] == "C"
        assert c_payload["errors"][0]["path"][1] == 0
        b_timeout.cancel()

    async def round_a_receipt_stays_unsubmitted_after_shutdown():
        b_timeout: Future[list] = Future()
        result = experimental_execute_incrementally(
            incremental_schema,
            parse(ROUND_A_INCREMENTAL),
            round_a_root(b_timeout),
            field_resolver=value_field_resolver,
        )
        if is_awaitable(result):
            result = await result
        assert isinstance(result, ExperimentalIncrementalExecutionResults)
        initial = result.initial_result.formatted
        assert initial["data"] == {}
        assert len(initial["pending"]) == 2
        # No final receipt is available while B is still pending.
        assert initial["hasNext"] is True
        await result.subsequent_results.aclose()
        b_timeout.cancel()

    async def the_delivered_c_patch_matches_the_round_a_sheet():
        round_a_record = ReceiptRecord(
            "A-RUN-001",
            published_list=None,
            errors=(
                ReceiptError("C", 0, "sku", FAILURE),
                ReceiptError("B", 0, "sku", FAILURE),
            ),
            submitted=False,
        )
        sheet = build_round_a_discrepancy()
        assert sheet.by_alias("C").rows[0].line_no == "R11"
        assert sheet.by_alias("C").rows[1].after is None
        assert round_a_record.submitted is False
        assert round_a_record.errors[0].alias == "C"
        assert round_a_record.errors[0].index == 0


def describe_round_b_recovery():
    def accepts_r12_then_r11():
        assert positions_of(ACCEPTANCE_ROUND_B, "B-RUN-002") == {"R12": 0, "R11": 1}
        assert ROUND_B_POSITIONS == (0, 1)

    def recovered_list_and_sheet_share_the_same_version():
        state = ImportState()
        round_a = ReceiptRecord(
            "A-RUN-001", published_list=None, errors=(), submitted=False
        )
        sheet_a = build_round_a_discrepancy()
        state.record_round_a(round_a, sheet_a)
        state.deliver(sheet_a)
        round_b = ReceiptRecord(
            "B-RUN-002", published_list={"B": None}, errors=(), submitted=True
        )
        sheet_b = build_round_b_discrepancy(version=state.version + 1)
        state.record_round_b(round_b, sheet_b)

        assert state.version == 2
        assert state.current_sheet.version == 2
        assert state.current_c["R11"] == LineItem("C", "R11", "S21", None)
        assert state.current_c["R12"] == LineItem("C", "R12", "S12", None)

    def b_keeps_its_original_valid_goods():
        state = ImportState()
        sheet = build_round_b_discrepancy()
        assert sheet.by_alias("B").disposition is Disposition.RETAINED_INCOMPLETE
        assert state.current_c.keys() == {"R11", "R12"}

    def original_c_lines_are_unchanged_by_recovery():
        # The current list is a separate mapping; the original C snapshot is
        # kept for inspections and comparisons.
        state = ImportState()
        state.current_c["R11"] = LineItem("C", "R11", "S21", None)
        assert C_ORIGINAL[0].sku == "S11"
        assert state.current_c["R11"].sku == "S21"
