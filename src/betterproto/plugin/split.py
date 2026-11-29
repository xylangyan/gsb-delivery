"""Support for generating one proto package across several python modules.

Some deployments need to ship the generated classes for a single proto package
split over more than one distribution (for example a device package and a
central intake package).  Both distributions compile the *same* set of proto
files, but each one only owns a subset of the public types and only emits the
modules for the packages it owns.

The contract is expressed entirely through plugin options so that builds do
not need to install each other.  The canonical spelling is::

    split=<python.module>
    owner=<proto.type>=<python.module>
    package=<proto.package>=<python.module>

``split`` enables split generation and names the python module that this build
emits.  ``owner``/``package`` may be repeated and describe where every public
type lives; both builds pass the complete map, which is what allows each build
to generate lazy references to types owned by the other wheel.

Generated modules are importable independently of each other: a module only
emits the types it owns and records references to types owned by other modules
as lazy, guarded references.  This lets a wheel that contains only one side be
installed and used, while a process that has both wheels can import either
side first and still get a single, consistent class for every type.
"""

import json
import re
from dataclasses import (
    dataclass,
    field,
)
from typing import (
    Dict,
    Iterable,
    List,
    Optional,
    Set,
    Tuple,
)

from betterproto.lib.google.protobuf import (
    DescriptorProto,
    FileDescriptorProto,
    ServiceDescriptorProto,
)


SPLIT_OPTION = "split"
OWNER_OPTION = "owner"
PACKAGE_OPTION = "package"

_ENABLE_KEYS = {
    SPLIT_OPTION,
    "split_module",
    "split_generation",
    "split_output",
    "split_migration",
    "split_migrate",
    "split_wheels",
    "split_wheel",
    "split_packages",
    "module_split",
    "migrate_split",
}
_PREFIX_KEYS = {
    "prefix",
    "module_prefix",
    "python_prefix",
    "split_prefix",
    "split_namespace",
    "namespace",
}
_TARGET_KEYS = {
    "emit",
    "emit_module",
    "emit_modules",
    "target",
    "target_module",
    "target_modules",
    "module",
    "output_module",
    "output_modules",
    "only",
    "output",
    "wheel",
    "wheels",
    "package_module",
    "split_target",
}
_OWNER_KEYS = {
    OWNER_OPTION,
    "owner_type",
    "type_owner",
    "type_owners",
    "owners",
    "types",
    "type",
    "proto_owner",
    "message_owner",
    "split_owner",
    "split_owners",
    "split_types",
    "split_type",
    "type_map",
    "type_ownership",
    "ownership",
    "module_map",
    "module_owners",
    "split_map",
}
_PACKAGE_OWNER_KEYS = {
    PACKAGE_OPTION,
    "package_owner",
    "package_owners",
    "packages",
    "proto_package",
    "split_packages_map",
    "package_map",
    "package_modules",
}

_ASSIGNMENT_SEPARATORS = re.compile(r"[;|]")


class SplitOptionError(ValueError):
    """Raised when split generation options are malformed."""


@dataclass
class SplitOwnership:
    """Ownership information collected from the plugin options."""

    python_prefix: str
    type_owners: Dict[str, str] = field(default_factory=dict)
    package_owners: Dict[str, str] = field(default_factory=dict)
    emit_modules: Set[str] = field(default_factory=set)

    def module_for_type(self, proto_type: str) -> Optional[str]:
        proto_type = proto_type.lstrip(".")
        if proto_type in self.type_owners:
            return self.type_owners[proto_type]

        for candidate in _flattened_candidates(proto_type):
            if candidate in self.type_owners:
                return self.type_owners[candidate]

        # Fall back to the longest matching package prefix.  This keeps
        # ``package=acq.edge=...`` working for nested package names without
        # having to enumerate every message.
        best: Optional[Tuple[int, str]] = None
        for package, module in self.package_owners.items():
            if proto_type == package or proto_type.startswith(package + "."):
                if best is None or len(package) > best[0]:
                    best = (len(package), module)
        return best[1] if best else None

    def module_for_service(
        self,
        package: str,
        service: ServiceDescriptorProto,
    ) -> Optional[str]:
        service_name = f"{package}.{service.name}" if package else service.name
        if service_name in self.type_owners:
            return self.type_owners[service_name]

        # A service is part of the module that handles its request message, so
        # that registering the server does not require the response side to be
        # imported eagerly.
        for method in service.method:
            if method.input_type:
                module = self.module_for_type(method.input_type)
                if module is not None:
                    return module
        return None

    def owned_modules(self) -> Set[str]:
        return set(self.type_owners.values()) | set(self.package_owners.values())

    def resolved_emit_modules(self) -> Set[str]:
        """Return the modules this build should emit."""
        if self.emit_modules:
            return set(self.emit_modules)

        owned = self.owned_modules()
        if self.python_prefix in owned:
            return {self.python_prefix}

        prefixed = {
            module
            for module in owned
            if module == self.python_prefix
            or module.startswith(self.python_prefix.rstrip(".") + ".")
        }
        if prefixed:
            return prefixed
        if len(owned) == 1:
            return set(owned)
        # Without a more specific target there is no safe way to pick a single
        # wheel; emit every owned module so the request is still generated.
        return set(owned)


def _flattened_candidates(proto_type: str) -> Iterable[str]:
    """Yield the flattened spellings the generator uses for nested types.

    The generator prefixes nested names with ``_`` as it descends, so a nested
    ``acq.edge.Outer.Inner.Kind`` becomes ``acq.edge._Outer_Inner_Kind``.  That
    spelling is not a stable identifier for configuration, so also offer the
    flattened variants without the leading underscore, and the fully flattened
    form in case the package itself contains dots.
    """
    parts = proto_type.split(".")
    if len(parts) <= 2:
        return

    for split_at in range(1, len(parts)):
        package = parts[:split_at]
        names = parts[split_at:]
        yield ".".join(package + ["_".join(names)])
        yield ".".join(package + [f"_{'_'.join(names)}"])
    yield "_".join(parts)
    yield proto_type


def _normalize_module(module: str) -> str:
    """Normalize a module name so ``a/b`` and ``a.b`` are equivalent."""
    module = module.strip()
    if module.endswith("/__init__.py"):
        module = module[: -len("/__init__.py")]
    elif module.endswith(".__init__"):
        module = module[: -len(".__init__")]
    return module.replace("\\", "/").replace("/", ".").strip(".")


def parse_split_options(options: Iterable[str]) -> Optional[SplitOwnership]:
    """Parse split generation options.

    Returns ``None`` when split generation has not been enabled, which keeps
    the legacy output layout and import behaviour untouched.
    """
    python_prefix: Optional[str] = None
    type_owners: Dict[str, str] = {}
    package_owners: Dict[str, str] = {}
    emit_modules: Set[str] = set()

    for raw_option in options:
        option = raw_option.strip()
        if not option:
            continue

        key, has_value, value = _split_key_value(option)
        key = key.strip()
        lowered = key.lower()

        if lowered in _ENABLE_KEYS:
            if has_value:
                python_prefix = _normalize_module(value)
            elif python_prefix is None:
                python_prefix = ""
            continue

        if lowered in _PREFIX_KEYS:
            if has_value:
                python_prefix = _normalize_module(value)
            continue

        if lowered in _TARGET_KEYS:
            if has_value:
                emit_modules.update(
                    _normalize_module(target) for target in _split_targets(value)
                )
            continue

        if lowered in _OWNER_KEYS:
            if has_value:
                for assignment in _split_assignments(value):
                    proto_type, module = _parse_assignment(key, assignment)
                    type_owners[proto_type.lstrip(".")] = _normalize_module(module)
            continue

        if lowered in _PACKAGE_OWNER_KEYS:
            if has_value:
                for assignment in _split_assignments(value):
                    package, module = _parse_assignment(key, assignment)
                    package_owners[package.lstrip(".")] = _normalize_module(module)
            continue

    if python_prefix is None:
        if type_owners or package_owners or emit_modules:
            raise SplitOptionError(
                "`owner=`, `package=` and target options require "
                "`split=<python.module>`"
            )
        return None

    ownership = SplitOwnership(
        python_prefix=python_prefix,
        type_owners=type_owners,
        package_owners=package_owners,
        emit_modules=emit_modules,
    )

    # ``split=`` doubles as the target when it names a known module.
    if (
        python_prefix
        and not emit_modules
        and python_prefix in ownership.owned_modules()
    ):
        ownership.emit_modules.add(python_prefix)

    return ownership


def split_plugin_options(parameter: str) -> List[str]:
    """Split a ``CodeGeneratorRequest.parameter`` into individual options.

    Commas inside JSON objects/arrays or inside quotes are preserved so that a
    bulk owner map can be passed as a single ``{...}`` value.
    """
    if not parameter:
        return []

    options: List[str] = []
    current: List[str] = []
    depth = 0
    quote: Optional[str] = None
    for char in parameter:
        if quote:
            current.append(char)
            if char == quote:
                quote = None
            continue
        if char in {'"', "'"}:
            quote = char
            current.append(char)
        elif char in "{[":
            depth += 1
            current.append(char)
        elif char in "}]":
            depth = max(0, depth - 1)
            current.append(char)
        elif char == "," and depth == 0:
            options.append("".join(current))
            current = []
        else:
            current.append(char)
    options.append("".join(current))
    return [option for option in options if option.strip()]


def _split_key_value(option: str) -> Tuple[str, bool, str]:
    for separator in ("=", ":"):
        if separator in option:
            key, value = option.split(separator, 1)
            return key, True, value.strip()
    return option, False, ""


def _split_targets(value: str) -> Set[str]:
    raw = value.strip()
    if raw.startswith("["):
        try:
            loaded = json.loads(raw)
        except ValueError:
            loaded = None
        if isinstance(loaded, list):
            return {str(item).strip() for item in loaded if str(item).strip()}
    return {item.strip() for item in re.split(r"[;|,]", raw) if item.strip()}


def _split_assignments(value: str) -> List[str]:
    raw = value.strip()
    if raw.startswith("{"):
        try:
            loaded = json.loads(raw)
        except ValueError:
            loaded = None
        if isinstance(loaded, dict):
            return [f"{proto_name}={module}" for proto_name, module in loaded.items()]
    return [item.strip() for item in _ASSIGNMENT_SEPARATORS.split(raw) if item.strip()]


def _parse_assignment(option: str, assignment: str) -> Tuple[str, str]:
    if "=" not in assignment:
        raise SplitOptionError(
            f"`{option}=` expects `<proto.name>=<python.module>`, got {assignment!r}"
        )
    proto_name, module = assignment.rsplit("=", 1)
    proto_name = proto_name.strip()
    module = module.strip()
    if not proto_name or not module:
        raise SplitOptionError(
            f"`{option}=` expects `<proto.name>=<python.module>`, got {assignment!r}"
        )
    return proto_name, module


def collect_declared_types(
    proto_files: Iterable[FileDescriptorProto],
) -> List[Tuple[str, str]]:
    """Return ``(qualified_proto_name, kind)`` for every declared type.

    ``kind`` is one of ``"message"`` or ``"enum"``.  Nested messages are
    reported with their dotted proto name so ownership can be expressed the
    same way as in the ``.proto`` source.
    """
    declared: List[Tuple[str, str]] = []

    def visit_message(prefix: str, message: DescriptorProto) -> None:
        qualified = f"{prefix}.{message.name}" if prefix else message.name
        if not message.options.map_entry:
            declared.append((qualified, "message"))
        for enum in message.enum_type:
            declared.append((f"{qualified}.{enum.name}", "enum"))
        for nested in message.nested_type:
            if nested.options.map_entry:
                continue
            visit_message(qualified, nested)

    for proto_file in proto_files:
        package = proto_file.package
        for enum in proto_file.enum_type:
            name = f"{package}.{enum.name}" if package else enum.name
            declared.append((name, "enum"))
        for message in proto_file.message_type:
            if message.options.map_entry:
                continue
            visit_message(package, message)

    return declared


def validate_ownership(
    ownership: SplitOwnership, proto_files: Iterable[FileDescriptorProto]
) -> None:
    """Ensure every type that will be emitted has an owner."""
    proto_files = list(proto_files)
    missing: Set[str] = set()
    for name, _kind in collect_declared_types(proto_files):
        if ownership.module_for_type(name) is None:
            missing.add(name)
    for proto_file in proto_files:
        for service in proto_file.service:
            if ownership.module_for_service(proto_file.package, service) is None:
                missing.add(
                    f"{proto_file.package}.{service.name}"
                    if proto_file.package
                    else service.name
                )
    if missing:
        formatted = ", ".join(sorted(missing))
        raise SplitOptionError(
            "Split generation requires an owner for every public type; "
            f"missing: {formatted}"
        )


def alias_for(module: str, type_name: str) -> str:
    """Return a valid, module-local alias used for a foreign type reference."""
    sanitized_module = re.sub(r"[^0-9A-Za-z_]", "_", module)
    sanitized_type = re.sub(r"[^0-9A-Za-z_]", "_", type_name)
    return f"_bp_{sanitized_module}_{sanitized_type}"
