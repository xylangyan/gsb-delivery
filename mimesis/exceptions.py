"""Custom exceptions used by Mimesis."""

import typing as t

from mimesis.enums import Locale


class LocaleError(ValueError):
    """Raised when a locale isn't supported."""

    def __init__(self, locale: Locale | str) -> None:
        """Initialize attributes for informative output.

        :param locale: Locale.
        """
        self.locale = locale

    def __str__(self) -> str:
        return f"Invalid locale «{self.locale}»"


class SchemaError(ValueError):
    """Raised when a schema is invalid."""

    def __str__(self) -> str:
        return "The schema must be a callable object that returns a dict."


class NonEnumerableError(TypeError):
    """Raised when an object is not a member of the expected Enum."""

    def __init__(self, enum_obj: t.Any) -> None:
        """Initialize attributes for informative output.

        :param enum_obj: Enum object.
        """
        if enum_obj:
            self.name = enum_obj
            self.items = ", ".join(map(str, enum_obj))
        else:
            self.name = None
            self.items = ""

    def __str__(self) -> str:
        if not self.name:
            return "Expected a member of an Enum."
        return (
            f"Argument must be a member of mimesis.enums.{self.name.__name__}: "
            f"«{self.items}»"
        )


class FieldError(ValueError):
    """Raised when a field is missing or invalid."""

    def __init__(self, name: str | None = None) -> None:
        """Initialize attributes for more informative output.

        :param name: Name of the field.
        """
        self.name = name

    def __str__(self) -> str:
        if self.name is None:
            return "A field name is required."
        return f"Field «{self.name}» is not supported."


class FieldsetError(ValueError):
    """Raised when the fieldset iteration count is invalid."""

    def __str__(self) -> str:
        return "The «i» parameter must be at least 1."


class FieldNameError(ValueError):
    """Raised when a field name is invalid."""

    def __init__(self, name: str | None = None) -> None:
        """Initialize attributes for more informative output.

        :param name: Name of the field.
        """
        self.name = name

    def __str__(self) -> str:
        return f"The field name «{self.name}» is not a valid Python identifier."


class FieldArityError(ValueError):
    """Raised when a registered field handler has incompatible arity."""

    def __str__(self) -> str:
        return (
            "The custom handler must accept at least two arguments: "
            "'random' and '**kwargs'"
        )


class AliasesTypeError(TypeError):
    """Raised when aliases is not a flat dictionary."""

    def __str__(self) -> str:
        return (
            "The 'aliases' attribute must be a non-nested dictionary where "
            "keys are aliases and values are the corresponding field names."
        )


class ReplayDeclarationError(ValueError):
    """Base class for invalid replay schema declarations.

    Raised before any value is generated, so a failed declaration
    never leaves a partially generated page behind.
    """


class ReplayCycleError(ReplayDeclarationError):
    """Raised when a replay field declares a circular dependency.

    :ivar fields: Field identifiers that actually take part in the cycle,
        each listed once.
    :ivar cycle: The closed cycle path, including the repeated endpoint.
    """

    def __init__(self, fields: t.Sequence[str]) -> None:
        """Initialize the cycle with the fields that form it.

        :param fields: Identifiers of the fields that form the cycle.
            A closed path (``a -> b -> a``) is accepted and normalized.
        """
        cycle = list(fields)
        unique = list(dict.fromkeys(cycle))
        if cycle and unique and cycle[0] != unique[-1]:
            cycle = [*unique, unique[0]]
        self.fields = unique
        self.cycle = cycle

    def __str__(self) -> str:
        return "Circular field dependency detected: " + " -> ".join(self.cycle)


class ReplayFieldError(ReplayDeclarationError):
    """Raised when a replay declaration references an unknown field.

    :ivar field: The offending field identifier.
    """

    def __init__(self, field: str, message: str | None = None) -> None:
        """Initialize the error.

        :param field: The offending field identifier.
        :param message: Optional human-readable explanation.
        """
        self.field = field
        self.message = message

    def __str__(self) -> str:
        if self.message:
            return self.message
        return f"Unknown replay field «{self.field}»."
