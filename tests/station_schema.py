"""Helpers for building protoc requests without invoking ``protoc``.

The split generation tests need a ``CodeGeneratorRequest``.  Building the
descriptors by hand keeps the tests independent of a local protobuf compiler
while exercising exactly the same code path the plugin uses.
"""

from betterproto.lib.google.protobuf import (
    DescriptorProto,
    FieldDescriptorProto,
    FieldDescriptorProtoLabel,
    FieldDescriptorProtoType,
    FileDescriptorProto,
    MethodDescriptorProto,
    ServiceDescriptorProto,
)
from betterproto.lib.google.protobuf.compiler import CodeGeneratorRequest


def field(
    name: str,
    number: int,
    type_: int,
    label: int = FieldDescriptorProtoLabel.LABEL_OPTIONAL,
    type_name: str = "",
) -> FieldDescriptorProto:
    result = FieldDescriptorProto()
    result.name = name
    result.number = number
    result.type = type_
    result.label = label
    if type_name:
        result.type_name = type_name
    return result


def make_station_proto() -> FileDescriptorProto:
    proto_file = FileDescriptorProto()
    proto_file.name = "station.proto"
    proto_file.package = "acq.edge"
    proto_file.syntax = "proto3"

    reading = DescriptorProto()
    reading.name = "Reading"
    reading.field.extend(
        [
            field("id", 1, FieldDescriptorProtoType.TYPE_STRING),
            field("count", 2, FieldDescriptorProtoType.TYPE_INT32),
        ]
    )

    packet = DescriptorProto()
    packet.name = "Packet"
    map_entry = DescriptorProto()
    map_entry.name = "ByStationEntry"
    map_entry.options.map_entry = True
    map_entry.field.extend(
        [
            field("key", 1, FieldDescriptorProtoType.TYPE_STRING),
            field(
                "value",
                2,
                FieldDescriptorProtoType.TYPE_MESSAGE,
                type_name=".acq.edge.Reading",
            ),
        ]
    )
    packet.nested_type.append(map_entry)
    packet.field.extend(
        [
            field(
                "by_station",
                1,
                FieldDescriptorProtoType.TYPE_MESSAGE,
                FieldDescriptorProtoLabel.LABEL_REPEATED,
                ".acq.edge.Packet.ByStationEntry",
            ),
            field(
                "prior",
                2,
                FieldDescriptorProtoType.TYPE_MESSAGE,
                FieldDescriptorProtoLabel.LABEL_REPEATED,
                ".acq.edge.Receipt",
            ),
        ]
    )

    receipt = DescriptorProto()
    receipt.name = "Receipt"
    receipt.field.append(
        field(
            "packet",
            1,
            FieldDescriptorProtoType.TYPE_MESSAGE,
            type_name=".acq.edge.Packet",
        )
    )

    service = ServiceDescriptorProto()
    service.name = "Uplink"
    method = MethodDescriptorProto()
    method.name = "Push"
    method.input_type = ".acq.edge.Packet"
    method.output_type = ".acq.edge.Receipt"
    service.method.append(method)

    proto_file.message_type.extend([reading, packet, receipt])
    proto_file.service.append(service)
    return proto_file


def make_request(parameter: str) -> CodeGeneratorRequest:
    request = CodeGeneratorRequest()
    request.parameter = parameter
    request.proto_file.append(make_station_proto())
    request.file_to_generate.append("station.proto")
    return request
