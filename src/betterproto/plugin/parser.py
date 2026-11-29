import pathlib
import sys
from typing import (
    Generator,
    List,
    Optional,
    Set,
    Tuple,
    Union,
)

from betterproto.lib.google.protobuf import (
    DescriptorProto,
    EnumDescriptorProto,
    FieldDescriptorProto,
    FileDescriptorProto,
    ServiceDescriptorProto,
)
from betterproto.lib.google.protobuf.compiler import (
    CodeGeneratorRequest,
    CodeGeneratorResponse,
    CodeGeneratorResponseFeature,
    CodeGeneratorResponseFile,
)

from .compiler import outputfile_compiler
from .models import (
    EnumDefinitionCompiler,
    FieldCompiler,
    MapEntryCompiler,
    MessageCompiler,
    OneOfFieldCompiler,
    OutputTemplate,
    PluginRequestCompiler,
    PydanticOneOfFieldCompiler,
    ServiceCompiler,
    ServiceMethodCompiler,
    is_map,
    is_oneof,
)
from .split import (
    SplitOwnership,
    collect_declared_types,
    parse_split_options,
    split_plugin_options,
    validate_ownership,
)
from .typing_compiler import (
    DirectImportTypingCompiler,
    NoTyping310TypingCompiler,
    TypingCompiler,
    TypingImportTypingCompiler,
)


def traverse(
    proto_file: FileDescriptorProto,
) -> Generator[
    Tuple[Union[EnumDescriptorProto, DescriptorProto], List[int]], None, None
]:
    # Todo: Keep information about nested hierarchy
    def _traverse(
        path: List[int],
        items: Union[List[EnumDescriptorProto], List[DescriptorProto]],
        prefix: str = "",
    ) -> Generator[
        Tuple[Union[EnumDescriptorProto, DescriptorProto], List[int]], None, None
    ]:
        for i, item in enumerate(items):
            # Adjust the name since we flatten the hierarchy.
            # Todo: don't change the name, but include full name in returned tuple
            item.name = next_prefix = f"{prefix}_{item.name}"
            yield item, [*path, i]

            if isinstance(item, DescriptorProto):
                # Get nested types.
                yield from _traverse([*path, i, 4], item.enum_type, next_prefix)
                yield from _traverse([*path, i, 3], item.nested_type, next_prefix)

    yield from _traverse([5], proto_file.enum_type)
    yield from _traverse([4], proto_file.message_type)


def generate_code(request: CodeGeneratorRequest) -> CodeGeneratorResponse:
    response = CodeGeneratorResponse()

    plugin_options = split_plugin_options(request.parameter)
    response.supported_features = CodeGeneratorResponseFeature.FEATURE_PROTO3_OPTIONAL

    split = parse_split_options(plugin_options)

    request_data = PluginRequestCompiler(plugin_request_obj=request)
    # Gather output packages
    for proto_file in request.proto_file:
        output_package_name = proto_file.package
        if output_package_name not in request_data.output_packages:
            # Create a new output if there is no output for this package
            request_data.output_packages[output_package_name] = OutputTemplate(
                parent_request=request_data, package_proto_obj=proto_file
            )
        # Add this input file to the output corresponding to this package
        request_data.output_packages[output_package_name].input_files.append(proto_file)

        if (
            proto_file.package == "google.protobuf"
            and "INCLUDE_GOOGLE" not in plugin_options
        ):
            # If not INCLUDE_GOOGLE,
            # skip outputting Google's well-known types
            request_data.output_packages[output_package_name].output = False

        if "pydantic_dataclasses" in plugin_options:
            request_data.output_packages[
                output_package_name
            ].pydantic_dataclasses = True

        # Gather any typing generation options.
        typing_opts = [
            opt[len("typing.") :] for opt in plugin_options if opt.startswith("typing.")
        ]

        if len(typing_opts) > 1:
            raise ValueError("Multiple typing options provided")
        # Set the compiler type.
        typing_opt = typing_opts[0] if typing_opts else "direct"
        if typing_opt == "direct":
            request_data.output_packages[
                output_package_name
            ].typing_compiler = DirectImportTypingCompiler()
        elif typing_opt == "root":
            request_data.output_packages[
                output_package_name
            ].typing_compiler = TypingImportTypingCompiler()
        elif typing_opt == "310":
            request_data.output_packages[
                output_package_name
            ].typing_compiler = NoTyping310TypingCompiler()

    if split is not None:
        return _generate_split_code(request_data, split)

    # Read Messages and Enums
    # We need to read Messages before Services in so that we can
    # get the references to input/output messages for each service
    for output_package_name, output_package in request_data.output_packages.items():
        for proto_input_file in output_package.input_files:
            for item, path in traverse(proto_input_file):
                read_protobuf_type(
                    source_file=proto_input_file,
                    item=item,
                    path=path,
                    output_package=output_package,
                )

    # Read Services
    for output_package_name, output_package in request_data.output_packages.items():
        for proto_input_file in output_package.input_files:
            for index, service in enumerate(proto_input_file.service):
                read_protobuf_service(proto_input_file, service, index, output_package)

    # Generate output files
    output_paths: Set[pathlib.Path] = set()
    for output_package_name, output_package in request_data.output_packages.items():
        if not output_package.output:
            continue

        # Add files to the response object
        output_path = pathlib.Path(*output_package_name.split("."), "__init__.py")
        output_paths.add(output_path)

        response.file.append(
            CodeGeneratorResponseFile(
                name=str(output_path),
                # Render and then format the output file
                content=outputfile_compiler(output_file=output_package),
            )
        )

    # Make each output directory a package with __init__ file
    init_files = {
        directory.joinpath("__init__.py")
        for path in output_paths
        for directory in path.parents
        if not directory.joinpath("__init__.py").exists()
    } - output_paths

    for init_file in init_files:
        response.file.append(CodeGeneratorResponseFile(name=str(init_file)))

    for output_package_name in sorted(output_paths.union(init_files)):
        print(f"Writing {output_package_name}", file=sys.stderr)

    return response


def _generate_split_code(
    request_data: PluginRequestCompiler,
    split: SplitOwnership,
) -> CodeGeneratorResponse:
    """Generate one response per owned python module.

    Every emitted module reuses the regular message/service compilers; the
    difference is that the ownership map decides which classes are emitted and
    how references to types owned by another module are spelled.
    """
    response = CodeGeneratorResponse()
    response.supported_features = CodeGeneratorResponseFeature.FEATURE_PROTO3_OPTIONAL

    proto_files = [
        proto_file
        for proto_file in request_data.plugin_request_obj.proto_file
        if not (
            proto_file.package == "google.protobuf"
            and "INCLUDE_GOOGLE" not in _request_options(request_data)
        )
    ]
    validate_ownership(split, proto_files)

    emit_modules = split.resolved_emit_modules()
    if not emit_modules:
        raise ValueError(
            "Split generation did not identify a module to emit; pass "
            "`split=<python.module>` naming the module this build owns."
        )

    written: Set[pathlib.Path] = set()

    for module_name in sorted(emit_modules):
        first_file = next(
            (
                proto_file
                for proto_file in proto_files
                if any(
                    split.module_for_type(name) == module_name
                    for name, _kind in collect_declared_types([proto_file])
                )
                or any(
                    split.module_for_service(proto_file.package, service) == module_name
                    for service in proto_file.service
                )
            ),
            proto_files[0] if proto_files else None,
        )
        if first_file is None:
            continue

        output = OutputTemplate(
            parent_request=request_data,
            package_proto_obj=first_file,
            pydantic_dataclasses=_uses_pydantic(request_data),
            python_module_name=module_name,
            split_ownership=split,
        )
        output.typing_compiler = _typing_compiler(_request_options(request_data))
        output.input_files = list(proto_files)

        for proto_file in proto_files:
            pristine = _clone_file_descriptor(proto_file)
            emitted_proto_file = _clone_file_descriptor(proto_file)
            for item, path in traverse(emitted_proto_file):
                original = _proto_name_at_path(pristine, path)
                if original is None:
                    continue
                qualified_name = _flattened_type_name(proto_file.package, original)
                if split.module_for_type(qualified_name) != module_name:
                    continue
                read_protobuf_type(
                    source_file=proto_file,
                    item=item,
                    path=path,
                    output_package=output,
                )

        for proto_file in proto_files:
            for index, service in enumerate(proto_file.service):
                if split.module_for_service(proto_file.package, service) == module_name:
                    read_protobuf_service(proto_file, service, index, output)

        output_path = pathlib.Path(*module_name.split("."), "__init__.py")
        written.add(output_path)
        response.file.append(
            CodeGeneratorResponseFile(
                name=str(output_path),
                content=outputfile_compiler(output_file=output),
            )
        )

    # Split builds intentionally ship only the leaf module for the wheel they
    # own.  Parent packages are implicit namespace packages, so two wheels can
    # share the ``station_wire`` prefix without either one owning (and later
    # removing) the other's files.
    for output_path in sorted(written):
        print(f"Writing {output_path}", file=sys.stderr)

    return response


def _request_options(request_data: PluginRequestCompiler) -> List[str]:
    return split_plugin_options(request_data.plugin_request_obj.parameter)


def _uses_pydantic(request_data: PluginRequestCompiler) -> bool:
    return "pydantic_dataclasses" in _request_options(request_data)


def _typing_compiler(options: List[str]) -> TypingCompiler:
    typing_opts = [
        opt[len("typing.") :] for opt in options if opt.startswith("typing.")
    ]
    if len(typing_opts) > 1:
        raise ValueError("Multiple typing options provided")
    typing_opt = typing_opts[0] if typing_opts else "direct"
    if typing_opt == "root":
        return TypingImportTypingCompiler()
    if typing_opt == "310":
        return NoTyping310TypingCompiler()
    return DirectImportTypingCompiler()


def _flattened_type_name(package: str, name: str) -> str:
    return f"{package}.{name}" if package else name


def _proto_name_at_path(
    proto_file: FileDescriptorProto, path: List[int]
) -> Optional[str]:
    """Return the dotted proto name at a descriptor path.

    ``traverse`` mutates message names (it prefixes nested types), so prototype
    ownership must be resolved from an untouched descriptor using the path that
    ``traverse`` reports.
    """
    if not path:
        return None
    if path[0] == 5:
        if len(path) != 2 or path[1] >= len(proto_file.enum_type):
            return None
        return proto_file.enum_type[path[1]].name
    if path[0] != 4:
        return None

    messages = proto_file.message_type
    index = path[1]
    if index >= len(messages):
        return None
    message = messages[index]
    names = [message.name]
    position = 2
    while position < len(path):
        kind = path[position]
        item_index = path[position + 1] if position + 1 < len(path) else None
        if item_index is None:
            break
        if kind == 3:
            if item_index >= len(message.nested_type):
                return None
            message = message.nested_type[item_index]
            names.append(message.name)
        elif kind == 4:
            if item_index >= len(message.enum_type):
                return None
            names.append(message.enum_type[item_index].name)
            return ".".join(names)
        else:
            return None
        position += 2
    return ".".join(names)


def _clone_file_descriptor(
    proto_file: FileDescriptorProto,
) -> FileDescriptorProto:
    clone = FileDescriptorProto()
    clone.parse(bytes(proto_file))
    return clone


def _make_one_of_field_compiler(
    output_package: OutputTemplate,
    source_file: "FileDescriptorProto",
    parent: MessageCompiler,
    proto_obj: "FieldDescriptorProto",
    path: List[int],
) -> FieldCompiler:
    pydantic = output_package.pydantic_dataclasses
    Cls = PydanticOneOfFieldCompiler if pydantic else OneOfFieldCompiler
    return Cls(
        source_file=source_file,
        parent=parent,
        proto_obj=proto_obj,
        path=path,
        typing_compiler=output_package.typing_compiler,
    )


def read_protobuf_type(
    item: DescriptorProto,
    path: List[int],
    source_file: "FileDescriptorProto",
    output_package: OutputTemplate,
) -> None:
    if isinstance(item, DescriptorProto):
        if item.options.map_entry:
            # Skip generated map entry messages since we just use dicts
            return
        # Process Message
        message_data = MessageCompiler(
            source_file=source_file,
            parent=output_package,
            proto_obj=item,
            path=path,
            typing_compiler=output_package.typing_compiler,
        )
        for index, field in enumerate(item.field):
            if is_map(field, item):
                MapEntryCompiler(
                    source_file=source_file,
                    parent=message_data,
                    proto_obj=field,
                    path=path + [2, index],
                    typing_compiler=output_package.typing_compiler,
                )
            elif is_oneof(field):
                _make_one_of_field_compiler(
                    output_package, source_file, message_data, field, path + [2, index]
                )
            else:
                FieldCompiler(
                    source_file=source_file,
                    parent=message_data,
                    proto_obj=field,
                    path=path + [2, index],
                    typing_compiler=output_package.typing_compiler,
                )
    elif isinstance(item, EnumDescriptorProto):
        # Enum
        EnumDefinitionCompiler(
            source_file=source_file,
            parent=output_package,
            proto_obj=item,
            path=path,
            typing_compiler=output_package.typing_compiler,
        )


def read_protobuf_service(
    source_file: FileDescriptorProto,
    service: ServiceDescriptorProto,
    index: int,
    output_package: OutputTemplate,
) -> None:
    service_data = ServiceCompiler(
        source_file=source_file,
        parent=output_package,
        proto_obj=service,
        path=[6, index],
    )
    for j, method in enumerate(service.method):
        ServiceMethodCompiler(
            source_file=source_file,
            parent=service_data,
            proto_obj=method,
            path=[6, index, 2, j],
        )
