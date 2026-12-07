"""
Type evidence for XML values parsed by zeep.

Zeep resolves a ``xsi:type`` against a single schema namespace.  That is not
enough when a station keeps more than one generation of the same WSDL around:
the same QName (``{urn:station}Reading``) may exist in two schema documents
with different definitions.  This module records *which* definition was used
so the value can later be rendered back with the exact same type, and so an
explicit ``xsi:type`` which is not registered in the active schema can be
flagged as pending verification instead of being silently coerced.
"""

from __future__ import annotations

from lxml import etree


def _qname_text(qname):
    if qname is None:
        return None
    if isinstance(qname, etree.QName):
        return qname.text
    return str(qname)


class TypeEvidence:
    """Identity of the type definition used to parse an XML element.

    The identity is the tuple of the real namespace at the element, the schema
    document/version which provided the definition, and the complete type
    QName.  The parsed type signature is kept as well so values can be
    inspected after they are persisted and reopened without a live schema.

    :param namespace: Namespace of the element at the point where it was
        parsed.  This is the real namespace of ``xmlelement.tag``; prefix
        rebinding in a child scope is not used here.
    :param schema_location: Location of the schema document which owns the
        definition.  This is the actual schema generation used for this
        response.
    :param schema_version: The ``version`` attribute of that schema document.
    :param type_qname: Complete QName of the type which was selected.
    :param declared_type_qname: Type declared by the element, if it differs
        from the selected type.
    :param type_signature: Complete field signature captured at parse time.
    :param pending: True when the document contained an explicit ``xsi:type``
        which could not be resolved in the active schema.
    :param explicit: True when the document explicitly carried ``xsi:type``.
    """

    __slots__ = (
        "namespace",
        "schema_location",
        "schema_version",
        "type_qname_text",
        "declared_type_qname_text",
        "type_signature",
        "pending",
        "explicit",
        "_schema_ref",
        "_type",
    )

    def __init__(
        self,
        namespace,
        schema_location,
        schema_version,
        type_qname,
        declared_type_qname=None,
        type_signature=None,
        pending=False,
        explicit=False,
        schema=None,
        resolved_type=None,
    ):
        self.namespace = namespace
        self.schema_location = schema_location
        self.schema_version = schema_version
        self.type_qname_text = _qname_text(type_qname)
        self.declared_type_qname_text = _qname_text(declared_type_qname)
        self.type_signature = type_signature
        self.pending = pending
        self.explicit = explicit
        self._type = resolved_type
        self._schema_ref = None
        if schema is not None:
            import weakref

            self._schema_ref = weakref.ref(schema)

    @property
    def type_qname(self):
        return etree.QName(self.type_qname_text) if self.type_qname_text else None

    @property
    def declared_type_qname(self):
        if not self.declared_type_qname_text:
            return None
        return etree.QName(self.declared_type_qname_text)

    @property
    def schema(self):
        if self._schema_ref is None:
            return None
        return self._schema_ref()

    @property
    def type_object(self):
        """The exact type object used at parse time.

        This is retained so a value which is queued before the schema is
        reloaded can still be sent back with the definition it was parsed
        with.  It is intentionally excluded from pickling; a reopened value
        re-resolves via :meth:`resolve_evidence_type` instead.

        """
        return self._type

    @property
    def identity(self):
        """The combined identity: namespace, schema generation and type."""
        return (
            self.namespace,
            self.schema_location,
            self.schema_version,
            self.type_qname_text,
        )

    def signature(self):
        """Human readable identity, used by tests and diagnostics."""
        parts = [self.namespace, self.schema_location, self.schema_version or "-"]
        parts.append(self.type_qname_text or "-")
        if self.pending:
            parts.append("pending")
        return "|".join(str(part) for part in parts)

    def as_dict(self):
        return {
            "namespace": self.namespace,
            "schema_location": self.schema_location,
            "schema_version": self.schema_version,
            "type_qname": self.type_qname_text,
            "declared_type_qname": self.declared_type_qname_text,
            "type_signature": self.type_signature,
            "pending": self.pending,
            "explicit": self.explicit,
        }

    def __getstate__(self):
        return self.as_dict()

    def __setstate__(self, state):
        for key, value in state.items():
            if key == "type_qname":
                self.type_qname_text = value
            elif key == "declared_type_qname":
                self.declared_type_qname_text = value
            else:
                setattr(self, key, value)
        self._schema_ref = None
        self._type = None

    def __repr__(self):
        return "<TypeEvidence(%s)>" % self.signature()

    def __eq__(self, other):
        if not isinstance(other, TypeEvidence):
            return NotImplemented
        return self.identity == other.identity and self.pending == other.pending

    def __hash__(self):
        return hash((self.identity, self.pending))


class PendingType:
    """Wrapper for values parsed under an unregistered explicit ``xsi:type``.

    The wrapped value keeps the declared base type's data (e.g. ``meter``) so
    callers can still inspect it, while :attr:`__evidence__` is marked pending
    and the original ``xsi:type`` is retained for later verification.

    This wrapper is only used for immutable values (strings, lists); compound
    values carry the evidence directly so their type identity is unchanged.
    """

    _xsd_type = None
    _xsd_elm = None

    def __init__(self, value, evidence, pending_type):
        object.__setattr__(self, "_value", value)
        object.__setattr__(self, "__evidence__", evidence)
        object.__setattr__(self, "__pending_type__", pending_type)

    def __repr__(self):
        return "<PendingType(type=%r, value=%r)>" % (
            self.__pending_type__,
            self._value,
        )

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return getattr(self._value, name)

    def __contains__(self, key):
        return key in self._value

    def __iter__(self):
        return iter(self._value)

    def __len__(self):
        return len(self._value)

    def __getitem__(self, key):
        return self._value[key]

    def __eq__(self, other):
        if isinstance(other, PendingType):
            other = other._value
        return self._value == other

    def __hash__(self):
        return hash(self._value)

    def __str__(self):
        return str(self._value)


def get_evidence(value):
    """Return the type evidence attached to the value, if any."""
    if isinstance(value, PendingType):
        return value.__evidence__
    return getattr(value, "__evidence__", None)


def attach_evidence(value, evidence, allow_none=True):
    """Attach type evidence to a parsed value.

    Evidence is recorded on compound values, which is where the type identity
    (which definition and which fields) matters.  Simple values are returned
    untouched; they can't carry attributes and the schema generation is
    already unambiguous for them.  An unregistered explicit ``xsi:type`` is
    the exception: it is wrapped as :class:`PendingType` so it can't be
    confused with the declared type.
    """
    if evidence is None:
        return value

    if isinstance(value, PendingType):
        object.__setattr__(value, "__evidence__", evidence)
        return value

    if value is None:
        return value

    try:
        value.__evidence__ = evidence
        return value
    except (AttributeError, TypeError):
        if evidence.pending:
            return PendingType(value, evidence, evidence.type_qname)
        return value


_XSD_NAMESPACE = "http://www.w3.org/2001/XMLSchema"


def _signature_qname(qname):
    """Render a QName for evidence: short for XSD, full otherwise."""
    if qname is None:
        return None
    if isinstance(qname, etree.QName):
        namespace, localname = qname.namespace, qname.localname
    else:
        namespace, localname = None, str(qname)
    if namespace == _XSD_NAMESPACE:
        return "xsd:%s" % localname
    if namespace:
        return "{%s}%s" % (namespace, localname)
    return localname


def _type_reference(element_type):
    """Return the evidence reference for a field's type.

    Global types are referenced by QName, and their complete field set is
    expanded inline as well so the captured evidence really contains the full
    type and fields (and stays readable after a local reopen, where the schema
    object may no longer be loaded).
    """
    qname = getattr(element_type, "qname", None)
    if qname is None:
        qname = getattr(element_type, "_default_qname", None)

    nested = getattr(element_type, "elements", None)
    name = _signature_qname(qname)
    if nested:
        fields = _render_fields(nested)
        if name:
            return "%s%s" % (name, fields)
        return fields
    return name


def _render_fields(elements):
    parts = []
    for name, element in elements:
        field_type = _type_reference(getattr(element, "type", None))
        parts.append("%s: %s" % (name, field_type))
    return "(%s)" % ", ".join(parts)


def type_signature(xsd_type, schema=None):
    """Return a complete, prefix-independent description of a type.

    The QNames are rendered in full (``{namespace}local``, builtins as
    ``xsd:local``) so the signature doesn't depend on whichever prefix map
    happened to be active at parse time.  That makes it usable as evidence
    after a local reopen.  Anonymous nested complex types are expanded so the
    captured evidence contains the complete field set.

    """
    if xsd_type is None:
        return None

    elements = getattr(xsd_type, "elements", None)
    attributes = getattr(xsd_type, "attributes", None)

    if elements or attributes:
        parts = []
        for name, element in elements or []:
            parts.append(
                "%s: %s" % (name, _type_reference(getattr(element, "type", None)))
            )
        for name, attribute in attributes or []:
            attr_type = getattr(attribute, "type", None)
            parts.append(
                "%s: %s" % (name, _signature_qname(getattr(attr_type, "qname", None)))
            )
        qname = _signature_qname(getattr(xsd_type, "qname", None))
        if qname:
            return "%s(%s)" % (qname, ", ".join(parts))
        return "(%s)" % ", ".join(parts)

    try:
        signature = xsd_type.signature(schema=schema, standalone=True)
    except (AttributeError, TypeError, ValueError):
        signature = None
    return signature or _qname_text(getattr(xsd_type, "qname", None))


def document_for_type(xsd_type):
    document = getattr(xsd_type, "_schema_document", None)
    if document is not None:
        return document
    return None


def evidence_for_type(
    xsd_type,
    schema=None,
    namespace=None,
    declared_type=None,
    pending=False,
    explicit=False,
    type_qname=None,
    type_signature_value=None,
):
    """Build evidence for a type resolved by a schema."""
    if xsd_type is None and type_qname is None:
        return None

    document = document_for_type(xsd_type) if xsd_type is not None else None
    if document is None and schema is not None:
        document = getattr(schema, "root_document", None)

    signature = type_signature_value
    if signature is None and xsd_type is not None:
        signature = type_signature(xsd_type, schema)

    if type_qname is None and xsd_type is not None:
        type_qname = getattr(xsd_type, "qname", None)

    if document is not None:
        schema_location = getattr(document, "_location", None)
        schema_version = getattr(document, "_schema_version", None)
    else:
        schema_location = None
        schema_version = None

    return TypeEvidence(
        namespace=namespace
        or (
            etree.QName(xsd_type.qname).namespace
            if xsd_type and xsd_type.qname
            else None
        ),
        schema_location=schema_location,
        schema_version=schema_version,
        type_qname=type_qname,
        declared_type_qname=getattr(declared_type, "qname", None),
        type_signature=signature,
        pending=pending,
        explicit=explicit,
        schema=schema,
        resolved_type=xsd_type,
    )


def resolve_evidence_type(evidence, schema=None, fallback=None):
    """Resolve the exact type recorded in the evidence.

    The type object captured at parse time is preferred.  If the value was
    persisted and reopened, an explicit ``version``/``location`` lookup is
    performed instead so a newer generation never silently replaces the type
    used for this response.
    """
    if evidence is None:
        return fallback

    if evidence.type_object is not None and not evidence.pending:
        return evidence.type_object

    if schema is None:
        schema = evidence.schema

    if schema is not None and evidence.type_qname_text:
        try:
            return schema.get_type(
                evidence.type_qname,
                version=evidence.schema_version,
                location=evidence.schema_location,
                fail_silently=True,
            )
        except TypeError:
            pass
    return fallback
