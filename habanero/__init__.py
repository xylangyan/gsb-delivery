# habanero

"""
habanero library
~~~~~~~~~~~~~~~~~~~~~

habanero is a low level client for the Crossref search API.

Usage::

   from habanero import Crossref
   cr = Crossref()

   # setup a different base URL
   Crossref(base_url = "http://some.other.url")

   # Make request against works route
   cr.works(ids = '10.1371/journal.pone.0033693')

   # curl options
   ## verbose curl output
   ### setup first
   import logging
   import httpx2
   logging.basicConfig(
      format="%(levelname)s [%(asctime)s] %(name)s - %(message)s",
      datefmt="%Y-%m-%d %H:%M:%S",
      level=logging.DEBUG
   )
   ### then make request
   cr.works(query = "ecology")
"""

__title__ = "habanero"
__version__ = "2.9.3.4"
__author__ = "Scott Chamberlain"
__license__ = "MIT"

from .cn import content_negotiation, csl_styles
from .counts import citation_count
from .crossref import Crossref, WorksContainer, WorksQuery
from .exceptions import Error, RequestError
from .monthly_ranking import (
    CollectedFacet,
    Conflict,
    EditionInReviewError,
    EditionReport,
    FacetReceipt,
    FacetRequest,
    FacetRow,
    FeasibleShare,
    MonthlyRanking,
    MonthlyRankingError,
    PartitionSpec,
    RankAnswer,
    RankingOrder,
    UnknownTypeError,
    canonical_ranking,
    canonicalize_rows,
    collect_facet,
    collect_receipts,
    coerce_receipt,
    order_from_dict,
    parse_type_facet_response,
    query_rank,
    reconcile,
    solve_dict,
)

__all__ = [
    "Crossref",
    "Error",
    "RequestError",
    "WorksContainer",
    "WorksQuery",
    "citation_count",
    "content_negotiation",
    "csl_styles",
    # monthly journal-type ranking reconciliation (GSB1109)
    "MonthlyRanking",
    "MonthlyRankingError",
    "EditionInReviewError",
    "UnknownTypeError",
    "RankingOrder",
    "PartitionSpec",
    "FacetRequest",
    "FacetReceipt",
    "FacetRow",
    "Conflict",
    "FeasibleShare",
    "RankAnswer",
    "EditionReport",
    "CollectedFacet",
    "canonicalize_rows",
    "coerce_receipt",
    "order_from_dict",
    "parse_type_facet_response",
    "canonical_ranking",
    "reconcile",
    "query_rank",
    "solve_dict",
    "collect_facet",
    "collect_receipts",
]
