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
from .sparql_dataframe import get_sparql_dataframe
from .SPARQLExceptions import (
    NegotiationEndPointInternalError,
    NegotiationEndPointNotFound,
    NegotiationError,
    NegotiationHTTPError,
    NegotiationNetworkError,
    NegotiationQueryBadFormed,
    NegotiationUnauthorized,
    NegotiationURITooLong,
)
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
    RESULTS_JSON,
    RESULTS_XML,
    SELECT,
    TSV,
    TURTLE,
    URLENCODED,
    XML,
    AttemptReceipt,
    QueryResult,
    SPARQLWrapper,
)

__all__ = [
    "SPARQLWrapper2",
    "get_sparql_dataframe",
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
    "RESULTS_JSON",
    "RESULTS_XML",
    "SELECT",
    "TSV",
    "TURTLE",
    "URLENCODED",
    "XML",
    "AttemptReceipt",
    "QueryResult",
    "SPARQLWrapper",
    "NegotiationError",
    "NegotiationHTTPError",
    "NegotiationQueryBadFormed",
    "NegotiationUnauthorized",
    "NegotiationEndPointNotFound",
    "NegotiationURITooLong",
    "NegotiationEndPointInternalError",
    "NegotiationNetworkError",
]
