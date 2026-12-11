"""End-to-end tests for the quality control qualification service.

The tests cover the two independently manageable device qualifications
(inspected and temporary sampling), scope isolation, idempotent processing
by business run number and the standard GraphQL response shape.
"""

from __future__ import annotations

import asyncio

import pytest

from graphql import graphql
from graphql.quality import (
    DEFAULT_SCOPE,
    QualificationKind,
    QualificationService,
    SamplingDelivery,
    build_quality_schema,
    quality_context,
)

pytestmark = pytest.mark.anyio


@pytest.fixture
def service():
    return QualificationService()


@pytest.fixture
def schema(service):
    return build_quality_schema(service)


@pytest.fixture
def context(service):
    return quality_context(service)


async def run(schema, source, context, variables=None):
    result = await graphql(
        schema, source, context_value=context, variable_values=variables
    )
    assert result.errors is None
    return result.data


def describe_independent_qualifications():
    async def two_aliases_show_one_device_with_two_qualifications(
        schema, context, service
    ):
        await service.submit_inspected("run-1", ["A"])
        await service.submit_sampling(
            "run-2",
            [
                _delivery("A", True),
            ],
        )

        data = await run(
            schema,
            """
            query {
                first: device(deviceId: "A") {
                    deviceId
                    inspected { kind status confirmedVersion }
                    spotSample { kind status pendingSupplement }
                }
                second: device(deviceId: "A") {
                    deviceId
                    qualifications { kind status }
                }
            }
            """,
            context,
        )

        assert data["first"]["deviceId"] == "A"
        assert data["second"]["deviceId"] == "A"
        assert data["first"]["inspected"] == {
            "kind": "INSPECTED",
            "status": "GRANTED",
            "confirmedVersion": None,
        }
        assert data["first"]["spotSample"] == {
            "kind": "SPOT_SAMPLE",
            "status": "GRANTED",
            "pendingSupplement": False,
        }
        kinds = {
            qualification["kind"] for qualification in data["second"]["qualifications"]
        }
        assert kinds == {"INSPECTED", "SPOT_SAMPLE"}

    async def single_qualification_queried_independently(schema, context, service):
        await service.submit_inspected("run-1", ["A"])
        await service.submit_sampling("run-2", [_delivery("A", True)])

        data = await run(
            schema,
            """
            query {
                device(deviceId: "A") {
                    inspectedOnly: qualifications(kind: INSPECTED) { kind }
                    samplingOnly: qualifications(kind: SPOT_SAMPLE) { kind }
                }
            }
            """,
            context,
        )

        assert data["device"]["inspectedOnly"] == [{"kind": "INSPECTED"}]
        assert data["device"]["samplingOnly"] == [{"kind": "SPOT_SAMPLE"}]


def describe_sampling_receipt():
    async def failed_required_detail_keeps_order_and_nulls_position(schema, context):
        data = await run(
            schema,
            """
            mutation {
                submitSampling(
                    runId: "duty-list"
                    deliveries: [
                        { deviceId: "A", detailsComplete: true }
                        { deviceId: "B", detailsComplete: false }
                    ]
                ) {
                    runId
                    scope
                    positions { deviceId detailsComplete }
                    responses {
                        deviceId status pendingSupplement confirmedVersion
                    }
                }
            }
            """,
            context,
        )

        receipt = data["submitSampling"]
        assert receipt["runId"] == "duty-list"
        assert receipt["scope"] == DEFAULT_SCOPE
        assert receipt["positions"] == [
            {"deviceId": "A", "detailsComplete": True},
            None,
        ]
        assert [response["deviceId"] for response in receipt["responses"]] == ["A", "B"]
        assert receipt["responses"][0]["status"] == "GRANTED"
        b_response = receipt["responses"][1]
        assert b_response["status"] == "PENDING_SUPPLEMENT"
        assert b_response["pendingSupplement"] is True

    async def failed_detail_never_revokes_sampling_permission(schema, context, service):
        await service.submit_sampling(
            "duty-list",
            [_delivery("A", True), _delivery("B", False)],
        )

        data = await run(
            schema,
            """
            query { device(deviceId: "B") {
                deviceId
                spotSample { kind status pendingSupplement }
            } }
            """,
            context,
        )

        spot_sample = data["device"]["spotSample"]
        assert spot_sample["status"] == "PENDING_SUPPLEMENT"
        assert spot_sample["pendingSupplement"] is True

    async def inspected_confirmation_can_arrive_first(schema, context, service):
        await service.submit_sampling(
            "duty-list",
            [_delivery("A", True), _delivery("B", False)],
        )
        await service.submit_inspected("inspection-run", ["A", "B"])

        data = await run(
            schema,
            """
            mutation {
                confirmQualifications(runId: "inspection-run", inspected: ["A", "B"]) {
                    changedKinds
                    changes { deviceId kind status confirmedVersion }
                }
            }
            """,
            context,
        )

        receipt = data["confirmQualifications"]
        assert receipt["changedKinds"] == ["INSPECTED"]
        assert {change["deviceId"] for change in receipt["changes"]} == {"A", "B"}
        assert all(change["confirmedVersion"] == 1 for change in receipt["changes"])

        data = await run(
            schema,
            """
            query { device(deviceId: "B") {
                inspected { status confirmedVersion }
                spotSample { status pendingSupplement }
            } }
            """,
            context,
        )
        assert data["device"]["inspected"]["confirmedVersion"] == 1
        assert data["device"]["spotSample"]["status"] == "PENDING_SUPPLEMENT"


def describe_confirmation():
    async def empty_sampling_list_revokes_scope_sampling(schema, context, service):
        await service.submit_sampling(
            "duty-list", [_delivery("A", True), _delivery("B", False)]
        )
        await service.submit_inspected("inspection-run", ["A", "B"])
        await service.confirm("inspection-run", inspected=["A", "B"])

        data = await run(
            schema,
            """
            mutation {
                confirmQualifications(runId: "empty-sampling", sampling: []) {
                    changedKinds
                    changes { deviceId kind status }
                }
            }
            """,
            context,
        )

        receipt = data["confirmQualifications"]
        assert receipt["changedKinds"] == ["SPOT_SAMPLE"]
        assert {change["deviceId"] for change in receipt["changes"]} == {"A", "B"}
        assert all(change["status"] == "REVOKED" for change in receipt["changes"])

        data = await run(
            schema,
            """
            query {
                a: device(deviceId: "A") {
                    inspected { status } spotSample { status }
                }
            }
            """,
            context,
        )
        assert data["a"]["inspected"]["status"] == "GRANTED"
        assert data["a"]["spotSample"] is None

    async def unrequested_qualification_keeps_its_state(schema, context, service):
        await service.submit_sampling("duty-list", [_delivery("A", True)])
        await service.submit_inspected("inspection-run", ["A"])

        await run(
            schema,
            """
            mutation {
                confirmQualifications(runId: "inspection-run", inspected: ["A"]) {
                    changedKinds
                }
            }
            """,
            context,
        )

        data = await run(
            schema,
            """
            query { device(deviceId: "A") {
                inspected { confirmedVersion }
                spotSample { status confirmedVersion }
            } }
            """,
            context,
        )
        assert data["device"]["inspected"]["confirmedVersion"] == 1
        assert data["device"]["spotSample"]["confirmedVersion"] is None
        assert data["device"]["spotSample"]["status"] == "GRANTED"

    async def scopes_are_confirmed_independently(schema, context, service):
        await service.submit_sampling(
            "duty-list", [_delivery("A", True)], scope=DEFAULT_SCOPE
        )
        await service.submit_sampling(
            "duty-list", [_delivery("A", True)], scope="line-2"
        )

        await run(
            schema,
            """
            mutation {
                confirmQualifications(runId: "r", scope: "line-2", sampling: []) {
                    scope changedKinds
                }
            }
            """,
            context,
        )

        default_device = await service.get_device("A", scope=DEFAULT_SCOPE)
        line_two_device = await service.get_device("A", scope="line-2")
        assert QualificationKind.SPOT_SAMPLE in default_device
        assert QualificationKind.SPOT_SAMPLE not in line_two_device

        data = await run(
            schema,
            """
            query {
                defaultScope: device(deviceId: "A") {
                    spotSample { scope status }
                }
                otherScope: device(deviceId: "A", scope: "line-2") {
                    spotSample { scope status }
                }
            }
            """,
            context,
        )
        assert data["defaultScope"]["spotSample"]["status"] == "GRANTED"
        assert data["otherScope"]["spotSample"] is None


def describe_idempotency():
    async def redelivered_submission_returns_stored_response(service):
        first = await service.submit_sampling(
            "duty-list", [_delivery("A", True), _delivery("B", False)]
        )
        redelivered = await service.submit_sampling(
            "duty-list", [_delivery("A", True), _delivery("B", False)]
        )

        assert redelivered == first
        device = await service.get_device("A")
        assert device[QualificationKind.SPOT_SAMPLE].response_version == 1

        later = await service.submit_sampling("next-list", [_delivery("A", True)])
        assert later.responses[0].response_version == 2

        redelivered_old = await service.submit_sampling(
            "duty-list", [_delivery("A", True), _delivery("B", False)]
        )
        assert redelivered_old.responses[0].response_version == 1
        device = await service.get_device("A")
        assert device[QualificationKind.SPOT_SAMPLE].response_version == 2

    async def redelivered_confirmation_returns_original_receipt(service):
        await service.submit_inspected("inspection-run", ["A", "B"])

        first = await service.confirm("inspection-run", inspected=["A", "B"])
        redelivered = await service.confirm("inspection-run", inspected=["A", "B"])

        assert redelivered == first
        device = await service.get_device("A")
        assert device[QualificationKind.INSPECTED].confirmed_version == 1

    async def run_responses_and_confirmations_are_lookup_up_by_run_and_scope(
        schema, context, service
    ):
        await service.submit_sampling(
            "duty-list", [_delivery("A", True)], scope=DEFAULT_SCOPE
        )
        await service.submit_sampling(
            "duty-list", [_delivery("A", True)], scope="line-2"
        )
        await service.confirm("confirm-1", sampling=["A"], scope=DEFAULT_SCOPE)

        data = await run(
            schema,
            """
            query {
                defaultResponses: runResponses(
                    runId: "duty-list", kind: SPOT_SAMPLE
                ) { deviceId scope responseVersion }
                lineResponses: runResponses(
                    runId: "duty-list", kind: SPOT_SAMPLE, scope: "line-2"
                ) { deviceId scope responseVersion }
                defaultConfirmation: confirmation(
                    runId: "confirm-1", kind: SPOT_SAMPLE
                ) { runId scope changes { deviceId confirmedVersion } }
                missingConfirmation: confirmation(
                    runId: "confirm-1", kind: SPOT_SAMPLE, scope: "line-2"
                ) { runId }
            }
            """,
            context,
        )

        assert data["defaultResponses"][0]["scope"] == DEFAULT_SCOPE
        assert data["lineResponses"][0]["scope"] == "line-2"
        assert data["defaultConfirmation"]["changes"][0]["confirmedVersion"] == 1
        assert data["missingConfirmation"] is None

    async def concurrent_clients_see_stable_device_identity(schema, context, service):
        await service.submit_inspected("run-1", ["A"])
        await service.submit_sampling("run-2", [_delivery("A", True)])

        query = """
            query { device(deviceId: "A") {
                deviceId inspected { kind } spotSample { kind }
            } }
            """
        results = await _gather(
            run(schema, query, context),
            run(schema, query, context),
        )

        assert all(result["device"]["deviceId"] == "A" for result in results)
        for result in results:
            assert result["device"]["inspected"]["kind"] == "INSPECTED"
            assert result["device"]["spotSample"]["kind"] == "SPOT_SAMPLE"

    async def concurrent_redelivery_of_same_run_is_idempotent(service):
        deliveries = [_delivery("A", True), _delivery("B", False)]
        first, redelivered = await _gather(
            service.submit_sampling("duty-list", deliveries),
            service.submit_sampling("duty-list", deliveries),
        )

        assert redelivered == first
        device = await service.get_device("A")
        assert device[QualificationKind.SPOT_SAMPLE].response_version == 1

        confirmed, redelivered_confirmation = await _gather(
            service.confirm("confirm-1", sampling=["A", "B"]),
            service.confirm("confirm-1", sampling=["A", "B"]),
        )

        assert redelivered_confirmation == confirmed
        device = await service.get_device("A")
        assert device[QualificationKind.SPOT_SAMPLE].confirmed_version == 1


def describe_large_scope():
    async def single_kind_confirmation_reports_only_that_kind(schema, context, service):
        device_ids = [f"D{index}" for index in range(10_000)]
        await service.submit_inspected("bulk-run", device_ids, scope=DEFAULT_SCOPE)
        await service.submit_sampling(
            "other-run", [_delivery("Z", True)], scope="line-2"
        )

        data = await run(
            schema,
            """
            mutation ($deviceIds: [ID!]!) {
                confirmQualifications(runId: "bulk-run", inspected: $deviceIds) {
                    changedKinds
                    changes { deviceId kind }
                }
            }
            """,
            context,
            variables={"deviceIds": device_ids},
        )

        receipt = data["confirmQualifications"]
        assert receipt["changedKinds"] == ["INSPECTED"]
        assert len(receipt["changes"]) == 10_000
        assert {change["kind"] for change in receipt["changes"]} == {"INSPECTED"}

        other = await run(
            schema,
            """
            mutation {
                confirmQualifications(
                    runId: "other-run", scope: "line-2", sampling: ["Z"]
                ) { scope changedKinds changes { deviceId } }
            }
            """,
            context,
        )
        other_receipt = other["confirmQualifications"]
        assert other_receipt["scope"] == "line-2"
        assert other_receipt["changedKinds"] == ["SPOT_SAMPLE"]
        assert other_receipt["changes"] == [{"deviceId": "Z"}]


def _delivery(device_id, details_complete):
    return SamplingDelivery(device_id=device_id, details_complete=details_complete)


async def _gather(*awaitables):
    return await asyncio.gather(*awaitables)
