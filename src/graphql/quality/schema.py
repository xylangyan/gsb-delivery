"""GraphQL schema for the quality control qualification service.

The schema exposes the two qualifications as independently queryable and
confirmable fields.  A single request can use two aliases for the same device
to fetch both qualifications at once while the response keeps the standard
GraphQL shape of one device with two qualification entries.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from graphql import (
    GraphQLArgument,
    GraphQLBoolean,
    GraphQLEnumType,
    GraphQLField,
    GraphQLID,
    GraphQLInputField,
    GraphQLInputObjectType,
    GraphQLInt,
    GraphQLList,
    GraphQLNonNull,
    GraphQLObjectType,
    GraphQLResolveInfo,
    GraphQLSchema,
    GraphQLString,
)

from .models import (
    DEFAULT_SCOPE,
    ConfirmationReceipt,
    QualificationChange,
    QualificationKind,
    QualificationRecord,
    QualificationStatus,
    RunResponse,
    SamplingDelivery,
)
from .service import QualificationService, SamplingReceipt

if TYPE_CHECKING:
    from collections.abc import Collection

__all__ = ["build_quality_schema", "quality_context"]

qualification_kind_enum = GraphQLEnumType(
    "QualificationKind",
    {
        "INSPECTED": QualificationKind.INSPECTED,
        "SPOT_SAMPLE": QualificationKind.SPOT_SAMPLE,
    },
)

qualification_status_enum = GraphQLEnumType(
    "QualificationStatus",
    {
        "GRANTED": QualificationStatus.GRANTED,
        "PENDING_SUPPLEMENT": QualificationStatus.PENDING_SUPPLEMENT,
        "REVOKED": QualificationStatus.REVOKED,
    },
)


def _service(info: GraphQLResolveInfo) -> QualificationService:
    return info.context["quality_service"]


def _scope_argument(description: str) -> GraphQLArgument:
    return GraphQLArgument(
        GraphQLString, default_value=DEFAULT_SCOPE, description=description
    )


def _qualification_data(
    record: QualificationRecord | QualificationChange,
) -> dict[str, Any]:
    return {
        "deviceId": record.device_id,
        "kind": record.kind,
        "scope": record.scope,
        "status": record.status,
        "runId": record.run_id,
        "responseVersion": record.response_version,
        "confirmedVersion": record.confirmed_version,
        "pendingSupplement": record.status is QualificationStatus.PENDING_SUPPLEMENT,
    }


def _response_data(response: RunResponse) -> dict[str, Any]:
    return {
        "deviceId": response.device_id,
        "kind": response.kind,
        "scope": response.scope,
        "status": response.status,
        "runId": response.run_id,
        "responseVersion": response.response_version,
        "confirmedVersion": None,
        "pendingSupplement": response.pending_supplement,
    }


def _position_data(delivery: SamplingDelivery) -> dict[str, Any] | None:
    if not delivery.details_complete:
        return None
    return {
        "deviceId": delivery.device_id,
        "detailsComplete": delivery.details_complete,
    }


def _receipt_data(receipt: ConfirmationReceipt) -> dict[str, Any]:
    return {
        "runId": receipt.run_id,
        "scope": receipt.scope,
        "changedKinds": list(receipt.changed_kinds),
        "changes": [_qualification_data(change) for change in receipt.changes],
    }


async def resolve_device(
    _root: Any,
    info: GraphQLResolveInfo,
    deviceId: str,  # noqa: N803
    scope: str,
) -> dict[str, Any] | None:
    records = await _service(info).get_device(deviceId, scope=scope)
    if records is None:
        return None
    return {"deviceId": deviceId, "scope": scope, "_records": records}


def resolve_device_qualifications(
    device: dict[str, Any],
    _info: GraphQLResolveInfo,
    kind: QualificationKind | None = None,
) -> list[dict[str, Any]]:
    records = device["_records"]
    if kind is not None:
        record = records.get(kind)
        return [_qualification_data(record)] if record else []
    return [_qualification_data(record) for record in records.values()]


def resolve_device_inspected(
    device: dict[str, Any], _info: GraphQLResolveInfo
) -> dict[str, Any] | None:
    record = device["_records"].get(QualificationKind.INSPECTED)
    return _qualification_data(record) if record else None


def resolve_device_spot_sample(
    device: dict[str, Any], _info: GraphQLResolveInfo
) -> dict[str, Any] | None:
    record = device["_records"].get(QualificationKind.SPOT_SAMPLE)
    return _qualification_data(record) if record else None


async def resolve_run_responses(
    _root: Any,
    info: GraphQLResolveInfo,
    runId: str,  # noqa: N803
    kind: QualificationKind,
    scope: str,
) -> list[dict[str, Any]] | None:
    service = _service(info)
    result = await service.get_run_responses(runId, kind, scope=scope)
    if result is None:
        return None
    if isinstance(result, SamplingReceipt):
        return [_response_data(response) for response in result.responses]
    return [_response_data(response) for response in result]


async def resolve_sampling_receipt(
    _root: Any,
    info: GraphQLResolveInfo,
    runId: str,  # noqa: N803
    scope: str,
) -> dict[str, Any] | None:
    result = await _service(info).get_run_responses(
        runId, QualificationKind.SPOT_SAMPLE, scope=scope
    )
    if not isinstance(result, SamplingReceipt):
        return None
    receipt = result
    return {
        "runId": receipt.run_id,
        "scope": receipt.scope,
        "positions": [_position_data(position) for position in receipt.positions],
        "responses": [_response_data(response) for response in receipt.responses],
    }


async def resolve_confirmation(
    _root: Any,
    info: GraphQLResolveInfo,
    runId: str,  # noqa: N803
    kind: QualificationKind,
    scope: str,
) -> dict[str, Any] | None:
    receipt = await _service(info).get_confirmation(runId, kind, scope=scope)
    return _receipt_data(receipt) if receipt else None


async def resolve_submit_inspected(
    _root: Any,
    info: GraphQLResolveInfo,
    runId: str,  # noqa: N803
    deviceIds: Collection[str],  # noqa: N803
    scope: str,
) -> list[dict[str, Any]]:
    responses = await _service(info).submit_inspected(
        runId, list(deviceIds), scope=scope
    )
    return [_response_data(response) for response in responses]


async def resolve_submit_sampling(
    _root: Any,
    info: GraphQLResolveInfo,
    runId: str,  # noqa: N803
    deliveries: Collection[dict[str, Any]],
    scope: str,
) -> dict[str, Any]:
    sampling_deliveries = [
        SamplingDelivery(
            device_id=delivery.get("deviceId"),
            details_complete=delivery["detailsComplete"],
        )
        for delivery in deliveries
    ]
    receipt = await _service(info).submit_sampling(
        runId, sampling_deliveries, scope=scope
    )
    return {
        "runId": receipt.run_id,
        "scope": receipt.scope,
        "positions": [_position_data(position) for position in receipt.positions],
        "responses": [_response_data(response) for response in receipt.responses],
    }


async def resolve_confirm(
    _root: Any,
    info: GraphQLResolveInfo,
    runId: str,  # noqa: N803
    scope: str,
    inspected: Collection[str] | None = None,
    sampling: Collection[str] | None = None,
) -> dict[str, Any]:
    receipt = await _service(info).confirm(
        runId,
        scope=scope,
        inspected=list(inspected) if inspected is not None else None,
        sampling=list(sampling) if sampling is not None else None,
    )
    return _receipt_data(receipt)


qualification_type = GraphQLObjectType(
    "Qualification",
    {
        "deviceId": GraphQLField(GraphQLNonNull(GraphQLID)),
        "kind": GraphQLField(GraphQLNonNull(qualification_kind_enum)),
        "scope": GraphQLField(GraphQLNonNull(GraphQLString)),
        "status": GraphQLField(GraphQLNonNull(qualification_status_enum)),
        "runId": GraphQLField(GraphQLNonNull(GraphQLString)),
        "responseVersion": GraphQLField(GraphQLNonNull(GraphQLInt)),
        "confirmedVersion": GraphQLField(GraphQLInt),
        "pendingSupplement": GraphQLField(GraphQLNonNull(GraphQLBoolean)),
    },
)

sampling_position_type = GraphQLObjectType(
    "SamplingPosition",
    {
        "deviceId": GraphQLField(GraphQLID),
        "detailsComplete": GraphQLField(GraphQLNonNull(GraphQLBoolean)),
    },
)

sampling_receipt_type = GraphQLObjectType(
    "SamplingReceipt",
    {
        "runId": GraphQLField(GraphQLNonNull(GraphQLString)),
        "scope": GraphQLField(GraphQLNonNull(GraphQLString)),
        "positions": GraphQLField(GraphQLList(sampling_position_type)),
        "responses": GraphQLField(
            GraphQLNonNull(GraphQLList(GraphQLNonNull(qualification_type)))
        ),
    },
)

change_receipt_type = GraphQLObjectType(
    "ChangeReceipt",
    {
        "runId": GraphQLField(GraphQLNonNull(GraphQLString)),
        "scope": GraphQLField(GraphQLNonNull(GraphQLString)),
        "changedKinds": GraphQLField(
            GraphQLNonNull(GraphQLList(GraphQLNonNull(qualification_kind_enum)))
        ),
        "changes": GraphQLField(
            GraphQLNonNull(GraphQLList(GraphQLNonNull(qualification_type)))
        ),
    },
)

device_type = GraphQLObjectType(
    "Device",
    {
        "deviceId": GraphQLField(GraphQLNonNull(GraphQLID)),
        "scope": GraphQLField(GraphQLNonNull(GraphQLString)),
        "qualifications": GraphQLField(
            GraphQLNonNull(GraphQLList(GraphQLNonNull(qualification_type))),
            args={"kind": GraphQLArgument(qualification_kind_enum)},
            resolve=resolve_device_qualifications,
        ),
        "inspected": GraphQLField(qualification_type, resolve=resolve_device_inspected),
        "spotSample": GraphQLField(
            qualification_type, resolve=resolve_device_spot_sample
        ),
    },
)

sampling_delivery_input_type = GraphQLInputObjectType(
    "SamplingDeliveryInput",
    {
        "deviceId": GraphQLInputField(GraphQLID),
        "detailsComplete": GraphQLInputField(GraphQLNonNull(GraphQLBoolean)),
    },
)


def build_quality_schema(service: QualificationService | None = None) -> GraphQLSchema:
    """Build the GraphQL schema bound to a qualification service."""
    if service is None:
        service = QualificationService()

    query_type = GraphQLObjectType(
        "QualityQuery",
        {
            "device": GraphQLField(
                device_type,
                args={
                    "deviceId": GraphQLArgument(GraphQLNonNull(GraphQLID)),
                    "scope": _scope_argument("Effective scope of the qualifications"),
                },
                resolve=resolve_device,
            ),
            "runResponses": GraphQLField(
                GraphQLList(GraphQLNonNull(qualification_type)),
                args={
                    "runId": GraphQLArgument(GraphQLNonNull(GraphQLString)),
                    "kind": GraphQLArgument(GraphQLNonNull(qualification_kind_enum)),
                    "scope": _scope_argument("Effective scope of the run"),
                },
                resolve=resolve_run_responses,
            ),
            "samplingReceipt": GraphQLField(
                sampling_receipt_type,
                args={
                    "runId": GraphQLArgument(GraphQLNonNull(GraphQLString)),
                    "scope": _scope_argument("Effective scope of the run"),
                },
                resolve=resolve_sampling_receipt,
            ),
            "confirmation": GraphQLField(
                change_receipt_type,
                args={
                    "runId": GraphQLArgument(GraphQLNonNull(GraphQLString)),
                    "kind": GraphQLArgument(GraphQLNonNull(qualification_kind_enum)),
                    "scope": _scope_argument("Effective scope of the confirmation"),
                },
                resolve=resolve_confirmation,
            ),
        },
    )

    mutation_type = GraphQLObjectType(
        "QualityMutation",
        {
            "submitInspected": GraphQLField(
                GraphQLNonNull(GraphQLList(GraphQLNonNull(qualification_type))),
                args={
                    "runId": GraphQLArgument(GraphQLNonNull(GraphQLString)),
                    "deviceIds": GraphQLArgument(
                        GraphQLNonNull(GraphQLList(GraphQLNonNull(GraphQLID)))
                    ),
                    "scope": _scope_argument("Effective scope of the submission"),
                },
                resolve=resolve_submit_inspected,
            ),
            "submitSampling": GraphQLField(
                GraphQLNonNull(sampling_receipt_type),
                args={
                    "runId": GraphQLArgument(GraphQLNonNull(GraphQLString)),
                    "deliveries": GraphQLArgument(
                        GraphQLNonNull(
                            GraphQLList(GraphQLNonNull(sampling_delivery_input_type))
                        )
                    ),
                    "scope": _scope_argument("Effective scope of the submission"),
                },
                resolve=resolve_submit_sampling,
            ),
            "confirmQualifications": GraphQLField(
                GraphQLNonNull(change_receipt_type),
                args={
                    "runId": GraphQLArgument(GraphQLNonNull(GraphQLString)),
                    "scope": _scope_argument("Effective scope of the confirmation"),
                    "inspected": GraphQLArgument(
                        GraphQLList(GraphQLNonNull(GraphQLID))
                    ),
                    "sampling": GraphQLArgument(GraphQLList(GraphQLNonNull(GraphQLID))),
                },
                resolve=resolve_confirm,
            ),
        },
    )

    return GraphQLSchema(query=query_type, mutation=mutation_type)


def quality_context(service: QualificationService) -> dict[str, QualificationService]:
    """Build the GraphQL context value for a qualification service."""
    return {"quality_service": service}
