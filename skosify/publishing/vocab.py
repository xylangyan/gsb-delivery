# -*- coding: utf-8 -*-
"""Vocabulary used by the shared-vocabulary publishing layer."""

from rdflib import Namespace
from rdflib.namespace import SKOS

PUB = Namespace("http://example.org/ns/skos-publishing#")

# Reader modes
SIMPLIFIED = PUB.Simplified
TRADITIONAL = PUB.Traditional
MODE_SIMPLIFIED = "simplified"
MODE_TRADITIONAL = "traditional"
MODE_IRI = {
    MODE_SIMPLIFIED: SIMPLIFIED,
    MODE_TRADITIONAL: TRADITIONAL,
}
MODE_NAME = {
    str(SIMPLIFIED): MODE_SIMPLIFIED,
    str(TRADITIONAL): MODE_TRADITIONAL,
}

# RDF types
COLLECTION = SKOS.ConceptScheme
READER = PUB.Reader
LABEL_CHANGE = PUB.LabelChange
APPROVAL = PUB.Approval
SIGNED_REDIRECT = PUB.SignedRedirect
LOCKED_NAME = PUB.LockedName

# Properties
LOOKUP_BASE = PUB.lookupBase
READER_PROP = PUB.reader
COLLECTION_PROP = PUB.collection
MODE = PUB.mode
CONCEPT = PUB.concept
LANGUAGE = PUB.language
VALUE = PUB.value
SOURCE_LABEL = PUB.sourceLabel
SIGNED = PUB.signed
AUTHORIZED_CONCEPT = PUB.authorizedConcept
APPROVAL_PROP = PUB.approval
APPROVED = PUB.approved
FEE = PUB.fee
TICKET = PUB.ticket
LOCKED_NAME_PROP = PUB.lockedName
LOCKED_LABEL = PUB.lockedLabel
CHANGE = PUB.change
REDIRECT = PUB.redirect
CONFIRMED = PUB.confirmed
CHANGE_SET = PUB.ChangeSet
LABEL_PROPERTIES = (SKOS.prefLabel, SKOS.altLabel, SKOS.hiddenLabel)

__all__ = [
    "PUB", "SKOS",
    "SIMPLIFIED", "TRADITIONAL", "MODE_SIMPLIFIED", "MODE_TRADITIONAL",
    "MODE_IRI", "MODE_NAME", "COLLECTION", "READER", "LABEL_CHANGE",
    "APPROVAL", "SIGNED_REDIRECT", "LOCKED_NAME", "LOOKUP_BASE",
    "READER_PROP", "COLLECTION_PROP", "MODE", "CONCEPT", "LANGUAGE",
    "VALUE", "SOURCE_LABEL", "SIGNED", "AUTHORIZED_CONCEPT",
    "APPROVAL_PROP", "APPROVED", "FEE", "TICKET", "LOCKED_NAME_PROP",
    "LOCKED_LABEL", "CHANGE", "REDIRECT", "CONFIRMED", "CHANGE_SET",
    "LABEL_PROPERTIES",
]
