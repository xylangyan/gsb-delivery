"""
Holds custom pyconll errors. These errors include parsing errors when reading
treebanks, and errors when outputting CoNLL objects.
"""


class ParseError(ValueError):
    """Error that results from an improper value into a parsing routine."""


class FormatError(ValueError):
    """Error that results from trying to format a CoNLL object to a string."""


class SchemaError(ValueError):
    """Error that results from an invalid schema being compiled."""


class ProofreadError(ValueError):
    """Base error for proofreading table and batch verification problems."""


class TableError(ProofreadError):
    """Error that results from an invalid or incomplete proofreading table."""


class UnsatisfiableError(ProofreadError):
    """Error raised when an operation requires a batch with at least one completion."""


class AmbiguousError(ProofreadError):
    """Error raised when a slot has more than one possible HEAD."""


class CandidateError(ProofreadError):
    """Error raised when a requested HEAD is not a candidate for a slot."""
