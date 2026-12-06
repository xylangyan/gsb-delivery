# -*- coding: utf8 -*-

"""

**SPARQLWrapper** is a simple Python wrapper around a `SPARQL <https://www.w3.org/TR/sparql11-overview/>`_ service to
remotelly execute your queries. It helps in creating the query
invokation and, possibly, convert the result into a more manageable
format.

"""

__version__ = "2.0.1a0"
"""The version of SPARQLWrapper"""

__agent__: str = f"sparqlwrapper/{__version__} (rdflib.github.io/sparqlwrapper)"


from .SmartWrapper import SPARQLWrapper2

_HANDOFF_EXPORTS = (
    "BNODE",
    "HANDOFF_FORMAT",
    "HANDOFF_VERSION",
    "LITERAL",
    "TYPED_LITERAL",
    "UNBOUND",
    "URI",
    "CellAnalysis",
    "CandidateMapping",
    "DocumentAnalysis",
    "Handoff",
    "HandoffDocument",
    "HandoffExporter",
    "Receipt",
    "ReconciliationReport",
    "Row",
    "RowLink",
    "Sheet",
    "Term",
    "analyze_document",
    "collect_bnode_provenance",
    "collect_datatype_provenance",
    "compare_with_bindings",
    "evaluate_link",
    "export_handoff",
    "handoff_export",
    "handoff_import",
    "load_handoff",
    "reconcile",
    "receipts_from_data",
    "sheet_from_json",
)


def __getattr__(name):
    if name == "handoff" or name in _HANDOFF_EXPORTS:
        import importlib

        handoff_module = importlib.import_module(".handoff", __name__)
        if name == "handoff":
            return handoff_module
        return getattr(handoff_module, name)
    raise AttributeError("module %r has no attribute %r" % (__name__, name))


from .sparql_dataframe import get_sparql_dataframe
from .Wrapper import (
    ASK,
    BASIC,
    CONSTRUCT,
    CSV,
    DELETE,
    DESCRIBE,
    DIGEST,
    GET,
    INSERT,
    JSON,
    JSONLD,
    N3,
    POST,
    POSTDIRECTLY,
    RDF,
    RDFXML,
    SELECT,
    TSV,
    TURTLE,
    URLENCODED,
    XML,
    QueryResult,
    SPARQLWrapper,
)

__all__ = [
    "SPARQLWrapper2",
    "get_sparql_dataframe",
    "BNODE",
    "HANDOFF_FORMAT",
    "HANDOFF_VERSION",
    "LITERAL",
    "TYPED_LITERAL",
    "UNBOUND",
    "URI",
    "CellAnalysis",
    "CandidateMapping",
    "DocumentAnalysis",
    "Handoff",
    "HandoffDocument",
    "HandoffExporter",
    "Receipt",
    "ReconciliationReport",
    "Row",
    "RowLink",
    "Sheet",
    "Term",
    "analyze_document",
    "collect_bnode_provenance",
    "collect_datatype_provenance",
    "compare_with_bindings",
    "evaluate_link",
    "export_handoff",
    "handoff_export",
    "handoff_import",
    "load_handoff",
    "reconcile",
    "receipts_from_data",
    "sheet_from_json",
    "ASK",
    "BASIC",
    "CONSTRUCT",
    "CSV",
    "DELETE",
    "DESCRIBE",
    "DIGEST",
    "GET",
    "INSERT",
    "JSON",
    "JSONLD",
    "N3",
    "POST",
    "POSTDIRECTLY",
    "RDF",
    "RDFXML",
    "SELECT",
    "TSV",
    "TURTLE",
    "URLENCODED",
    "XML",
    "QueryResult",
    "SPARQLWrapper",
]
