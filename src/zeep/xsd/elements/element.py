import copy
import logging

from lxml import etree

from zeep import exceptions
from zeep.exceptions import UnexpectedElementError
from zeep.utils import qname_attr
from zeep.xsd.const import Nil, NotSet, xsi_ns
from zeep.xsd.context import XmlParserContext
from zeep.xsd.elements.base import Base
from zeep.xsd.evidence import (
    PendingType,
    attach_evidence,
    evidence_for_type,
    get_evidence,
    resolve_evidence_type,
)
from zeep.xsd.utils import create_prefixed_name, max_occurs_iter
from zeep.xsd.valueobjects import CompoundValue

logger = logging.getLogger(__name__)

__all__ = ["Element"]


class Element(Base):
    def __init__(
        self,
        name,
        type_=None,
        min_occurs=1,
        max_occurs=1,
        nillable=False,
        default=None,
        is_global=False,
        attr_name=None,
    ):

        if name is None:
            raise ValueError("name cannot be None", self.__class__)
        if not isinstance(name, etree.QName):
            name = etree.QName(name)

        self.name = name.localname if name else None
        self.qname = name
        self.type = type_
        self.min_occurs = min_occurs
        self.max_occurs = max_occurs
        self.nillable = nillable
        self.is_global = is_global
        self.default = default
        self.attr_name = attr_name or self.name
        # Do not decide nil rendering in __init__: the schema is not resolved
        # yet and an element may be retyped during reference resolution.
        # assert type_

    def __str__(self):
        if self.type:
            if self.type.is_global:
                return "%s(%s)" % (self.name, self.type.qname)
            else:
                return "%s(%s)" % (self.name, self.type.signature())
        return "%s()" % self.name

    def __call__(self, *args, **kwargs):
        instance = self.type(*args, **kwargs)
        if isinstance(instance, CompoundValue):
            instance._xsd_elm = self
        return instance

    def __repr__(self):
        return "<%s(name=%r, type=%r)>" % (
            self.__class__.__name__,
            self.name,
            self.type,
        )

    def __eq__(self, other):
        return (
            other is not None
            and self.__class__ == other.__class__
            and self._comparison_dict() == other._comparison_dict()
        )

    def _comparison_dict(self):
        return {
            key: value
            for key, value in self.__dict__.items()
            if key != "_schema_document"
        }

    def get_prefixed_name(self, schema):
        return create_prefixed_name(self.qname, schema)

    @property
    def default_value(self):
        if self.accepts_multiple:
            return []
        if self.is_optional:
            return None
        return self.default

    def clone(self, name=None, min_occurs=1, max_occurs=1):
        new = copy.copy(self)

        if name:
            if not isinstance(name, etree.QName):
                name = etree.QName(name)
            new.name = name.localname
            new.qname = name
            new.attr_name = new.name

        new.min_occurs = min_occurs
        new.max_occurs = max_occurs
        return new

    def parse(self, xmlelement, schema, allow_none=False, context=None):
        """Process the given xmlelement. If it has an xsi:type attribute then
        use that for further processing. This should only be done for subtypes
        of the defined type but for now we just accept everything.

        The type which was actually used is recorded as evidence on the
        resulting value.  An explicit ``xsi:type`` which isn't registered in
        the active schema is flagged as pending instead of being silently
        parsed as the declared base type.

        This is the entrypoint for parsing an xml document.

        :param xmlelement: The XML element to parse
        :type xmlelements: lxml.etree._Element
        :param schema: The parent XML schema
        :type schema: zeep.xsd.Schema
        :param allow_none: Allow none
        :type allow_none: bool
        :param context: Optional parsing context (for inline schemas)
        :type context: zeep.xsd.context.XmlParserContext
        :return: dict or None

        """
        context = context or XmlParserContext(
            settings=getattr(schema, "settings", None)
        )
        settings = context.settings
        use_evidence = getattr(settings, "type_evidence", True)
        instance_type = qname_attr(xmlelement, xsi_ns("type"))
        namespace = etree.QName(xmlelement.tag).namespace
        xsd_type = None
        explicit = instance_type is not None

        declared_schema = getattr(self.type, "_schema_document", None)
        if instance_type:
            xsd_type = schema.get_type(
                instance_type,
                fail_silently=True,
                prefer_document=declared_schema,
            )

        if instance_type and xsd_type is None and use_evidence:
            # Only an explicit type which differs from the declared one needs
            # an xsi:type.  A response may simply echo the declared type; in
            # that case use the declared definition (never another
            # generation's definition of the same QName).
            declared_qname = getattr(self.type, "qname", None)
            if self._qnames_equal(instance_type, declared_qname):
                xsd_type = self.type
            else:
                # The response explicitly selects a type which is not
                # registered in the active schema.  Keep the data which the
                # declared base type can decode (e.g. ``meter``) but mark the
                # result as pending verification.
                return self._parse_pending(
                    xmlelement, schema, instance_type, context, allow_none
                )

        resolved_type = xsd_type or self.type
        result = resolved_type.parse_xmlelement(
            xmlelement,
            schema,
            allow_none=allow_none,
            context=context,
            schema_type=self.type,
        )

        if not use_evidence:
            return result

        evidence = evidence_for_type(
            resolved_type,
            schema,
            namespace=namespace,
            declared_type=self.type,
            explicit=explicit,
            pending=False,
        )
        return attach_evidence(result, evidence, allow_none=allow_none)

    def _parse_pending(self, xmlelement, schema, instance_type, context, allow_none):
        """Parse an element whose explicit ``xsi:type`` isn't registered."""
        result = self.type.parse_xmlelement(
            xmlelement,
            schema,
            allow_none=allow_none,
            context=context,
            schema_type=self.type,
        )

        declared_doc = getattr(self.type, "_schema_document", None)
        namespace = etree.QName(xmlelement.tag).namespace
        evidence = evidence_for_type(
            self.type,
            schema,
            namespace=namespace,
            declared_type=self.type,
            explicit=True,
            pending=True,
            type_qname=instance_type,
        )
        if declared_doc is not None and evidence.schema_location is None:
            evidence.schema_location = declared_doc._location
            evidence.schema_version = declared_doc._schema_version

        if isinstance(result, CompoundValue):
            attach_evidence(result, evidence)
            return result
        return PendingType(result, evidence, instance_type)

    def parse_kwargs(self, kwargs, name, available_kwargs):
        return self.type.parse_kwargs(kwargs, name or self.attr_name, available_kwargs)

    def parse_xmlelements(self, xmlelements, schema, name=None, context=None):
        """Consume matching xmlelements and call parse() on each of them

        :param xmlelements: Dequeue of XML element objects
        :type xmlelements: collections.deque of lxml.etree._Element
        :param schema: The parent XML schema
        :type schema: zeep.xsd.Schema
        :param name: The name of the parent element
        :type name: str
        :param context: Optional parsing context (for inline schemas)
        :type context: zeep.xsd.context.XmlParserContext
        :return: dict or None

        """
        result = []
        num_matches = 0
        for _unused in max_occurs_iter(self.max_occurs):
            if not xmlelements:
                break

            # Workaround for SOAP servers which incorrectly use unqualified
            # or qualified elements in the responses (#170, #176). To make the
            # best of it we compare the full uri's if both elements have a
            # namespace. If only one has a namespace then only compare the
            # localname.

            # If both elements have a namespace and they don't match then skip
            element_tag = etree.QName(xmlelements[0].tag)
            if (
                element_tag.namespace
                and self.qname.namespace
                and element_tag.namespace != self.qname.namespace
                and schema.settings.strict
            ):
                break

            # Only compare the localname
            if element_tag.localname == self.qname.localname:
                xmlelement = xmlelements.popleft()
                num_matches += 1
                item = self.parse(xmlelement, schema, allow_none=True, context=context)
                result.append(item)
            elif (
                schema is not None
                and schema.settings.xsd_ignore_sequence_order
                and list(
                    filter(
                        lambda elem: (
                            etree.QName(elem.tag).localname == self.qname.localname
                        ),
                        xmlelements,
                    )
                )
            ):
                # Search for the field in remaining elements, not only the leftmost
                xmlelement = list(
                    filter(
                        lambda elem: (
                            etree.QName(elem.tag).localname == self.qname.localname
                        ),
                        xmlelements,
                    )
                )[0]
                xmlelements.remove(xmlelement)
                num_matches += 1
                item = self.parse(xmlelement, schema, allow_none=True, context=context)
                result.append(item)
            else:
                # If the element passed doesn't match and the current one is
                # not optional then throw an error
                if num_matches == 0 and not self.is_optional:
                    raise UnexpectedElementError(
                        "Unexpected element %r, expected %r"
                        % (element_tag.text, self.qname.text)
                    )
                break

        if not self.accepts_multiple:
            result = result[0] if result else None
        return result

    def render(self, parent, value, render_path=None):
        """Render the value(s) on the parent lxml.Element.

        This actually just calls _render_value_item for each value.

        """
        if not render_path:
            render_path = [self.qname.localname]

        assert parent is not None
        self.validate(value, render_path)

        if self.accepts_multiple and isinstance(value, list):
            for val in value:
                self._render_value_item(parent, val, render_path)
        else:
            self._render_value_item(parent, value, render_path)

    def _render_value_item(self, parent, value, render_path):
        """Render the value on the parent lxml.Element"""

        if value is Nil:
            elm = etree.SubElement(parent, self.qname)
            elm.set(xsi_ns("nil"), "true")
            return

        if value is None or value is NotSet:
            if self.is_optional:
                return

            elm = etree.SubElement(parent, self.qname)
            if self.nillable:
                elm.set(xsi_ns("nil"), "true")
            return

        node = etree.SubElement(parent, self.qname)
        evidence = get_evidence(value)
        parsed_type = getattr(value, "_xsd_type", None)
        xsd_type = parsed_type or self.type

        if evidence is not None and evidence.pending:
            # A parsed value with an unregistered explicit xsi:type stays
            # pending until verified; send back only the data the declared
            # base type can represent and don't claim the unknown type.
            xsd_type = self.type
        elif evidence is not None:
            evidence_type = resolve_evidence_type(evidence, self._schema())
            if evidence_type is not None and evidence_type is not self.type:
                if self._same_type_generation(evidence_type, self.type):
                    xsd_type = self.type
                else:
                    xsd_type = evidence_type
            elif parsed_type is None:
                xsd_type = self.type

        if xsd_type != self.type:
            return xsd_type.render(node, value, xsd_type, render_path)
        return self.type.render(node, value, None, render_path)

    @staticmethod
    def _qnames_equal(left, right):
        if left is None or right is None:
            return False
        if isinstance(left, etree.QName):
            left = (left.namespace, left.localname)
        else:
            left = (None, str(left))
        if isinstance(right, etree.QName):
            right = (right.namespace, right.localname)
        else:
            right = (None, str(right))
        return left == right

    @staticmethod
    def _same_type_generation(left, right):
        """Return True when both types come from the same schema generation."""
        left_doc = getattr(left, "_schema_document", None)
        right_doc = getattr(right, "_schema_document", None)
        if left_doc is None or right_doc is None:
            return left.qname == right.qname
        return (
            left.qname == right.qname
            and left_doc._location == right_doc._location
            and left_doc._schema_version == right_doc._schema_version
        )

    def _schema(self):
        document = getattr(self.type, "_schema_document", None)
        schema = getattr(document, "_schema", None) if document is not None else None
        return schema or getattr(self, "_schema", None)

    def validate(self, value, render_path=None):
        """Validate that the value is valid"""
        if self.accepts_multiple and isinstance(value, list):
            # Validate bounds
            if len(value) < self.min_occurs:
                raise exceptions.ValidationError(
                    "Expected at least %d items (minOccurs check) %d items found."
                    % (self.min_occurs, len(value)),
                    path=render_path,
                )
            elif (
                self.max_occurs != "unbounded"
                and isinstance(self.max_occurs, int)
                and len(value) > self.max_occurs
            ):
                raise exceptions.ValidationError(
                    "Expected at most %d items (maxOccurs check) %d items found."
                    % (self.max_occurs, len(value)),
                    path=render_path,
                )

            for val in value:
                self._validate_item(val, render_path)
        else:
            if not self.is_optional and not self.nillable and value in (None, NotSet):
                raise exceptions.ValidationError(
                    "Missing element %s" % (self.name), path=render_path
                )

            self._validate_item(value, render_path)

    def _validate_item(self, value, render_path):
        if self.nillable and value in (None, NotSet):
            return

        try:
            self.type.validate(value, required=True)
        except exceptions.ValidationError as exc:
            raise exceptions.ValidationError(
                "The element %s is not valid: %s" % (self.qname, exc.message),
                path=render_path,
            )

    def resolve_type(self):
        self.type = self.type.resolve()

    def resolve(self):
        self.resolve_type()
        return self

    def signature(self, schema=None, standalone=True):
        from zeep.xsd import ComplexType

        if self.type.is_global or (not standalone and self.is_global):
            value = self.type.get_prefixed_name(schema)
        else:
            value = self.type.signature(schema, standalone=False)

            if not standalone and isinstance(self.type, ComplexType):
                value = "{%s}" % value

        if standalone:
            value = "%s(%s)" % (self.get_prefixed_name(schema), value)

        if self.accepts_multiple:
            return "%s[]" % value
        return value
