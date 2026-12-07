import pickle

import pytest
from lxml import etree

from tests.utils import load_xml
from zeep import xsd
from zeep.settings import Settings
from zeep.transports import Transport
from zeep.wsdl import wsdl
from zeep.xsd.evidence import TypeEvidence, get_evidence

STATION_V1 = "tests/wsdl_files/station/station_v1.xsd"
STATION_V2 = "tests/wsdl_files/station/station_v2.xsd"
OTHER_V1 = "tests/wsdl_files/station/other_v1.xsd"
STATION_V1_WSDL = "tests/wsdl_files/station/station_v1.wsdl"
STATION_V2_WSDL = "tests/wsdl_files/station/station_v2.wsdl"

XSIT = "http://www.w3.org/2001/XMLSchema-instance"


def schema_for(*paths, location=None):
    """Load one or more local schema files exactly as Zeep does."""
    docs = [etree.parse(path).getroot() for path in paths]
    schema = xsd.Schema(docs[0], location=location or paths[0])
    for path, doc in zip(paths[1:], docs[1:]):
        schema.add_documents([doc], path)
    return schema


def element_for(schema, qname, version=None, location=None):
    return schema.get_element(qname, version=version, location=location)


def parse(schema, qname, xml, settings=None, version=None, location=None):
    element = element_for(schema, qname, version=version, location=location)
    context = None
    if settings is not None:
        from zeep.xsd.context import XmlParserContext

        context = XmlParserContext(settings=settings)
    return element.parse(load_xml(xml), schema, context=context)


def render(schema, qname, value, version=None, location=None):
    element = element_for(schema, qname, version=version, location=location)
    node = etree.Element("document")
    element.render(node, value)
    return node


def test_old_and_new_generation_have_distinct_evidence():
    schema = schema_for(STATION_V1, STATION_V2)

    old = parse(
        schema,
        "{urn:station}Reading",
        """
        <s:Reading xmlns:s="urn:station" xmlns:xsi="%(xsi)s"
                   xsi:type="s:Reading">
          <s:meter>7</s:meter>
          <s:pulses xsi:nil="true"/>
        </s:Reading>
        """
        % {"xsi": XSIT},
        version="1",
    )
    new = parse(
        schema,
        "{urn:station}Reading",
        """
        <s:Reading xmlns:s="urn:station" xmlns:xsi="%(xsi)s"
                   xsi:type="s:Reading">
          <s:meter>7</s:meter>
          <s:detail><s:unit>kWh</s:unit></s:detail>
        </s:Reading>
        """
        % {"xsi": XSIT},
        version="2",
    )

    # Both replies decode meter=7...
    assert old.meter == 7
    assert new.meter == 7

    # ...but the evidence identifies different generations and types.
    old_sig = get_evidence(old).type_signature
    new_sig = get_evidence(new).type_signature
    assert "pulses" in old_sig
    assert "detail" in new_sig
    assert get_evidence(old).schema_version != get_evidence(new).schema_version


def test_parsed_value_records_full_identity():
    schema = schema_for(STATION_V2)
    value = parse(
        schema,
        "{urn:station}Reading",
        """
        <s:Reading xmlns:s="urn:station" xmlns:xsi="%(xsi)s" xsi:type="s:Reading">
          <s:meter>7</s:meter>
          <s:detail><s:unit>kWh</s:unit></s:detail>
        </s:Reading>
        """
        % {"xsi": XSIT},
    )
    evidence = get_evidence(value)

    assert isinstance(evidence, TypeEvidence)
    assert evidence.identity == (
        "urn:station",
        STATION_V2,
        "2",
        "{urn:station}Reading",
    )
    assert evidence.namespace == "urn:station"
    assert evidence.schema_location.endswith("station_v2.xsd")
    assert evidence.schema_version == "2"
    assert evidence.type_qname_text == "{urn:station}Reading"
    assert evidence.type_signature == (
        "{urn:station}Reading(meter: xsd:int, detail: {urn:station}Detail(unit: xsd:string))"
    )
    assert evidence.pending is False


def test_queue_old_then_reload_new_and_reply_together():
    schema = schema_for(STATION_V1)

    # Queue the old reply first.
    old = parse(
        schema,
        "{urn:station}Reading",
        """
        <s:Reading xmlns:s="urn:station" xmlns:xsi="%(xsi)s" xsi:type="s:Reading">
          <s:meter>7</s:meter>
          <s:pulses xsi:nil="true"/>
        </s:Reading>
        """
        % {"xsi": XSIT},
    )

    # Then reload the new generation into the same schema.
    schema.add_documents([etree.parse(STATION_V2).getroot()], STATION_V2)

    # Both replies can still be parsed.
    new = parse(
        schema,
        "{urn:station}Reading",
        """
        <s:Reading xmlns:s="urn:station" xmlns:xsi="%(xsi)s" xsi:type="s:Reading">
          <s:meter>7</s:meter>
          <s:detail><s:unit>kWh</s:unit></s:detail>
        </s:Reading>
        """
        % {"xsi": XSIT},
    )
    assert new.meter == 7
    assert new.detail.unit == "kWh"
    assert get_evidence(new).schema_version == "2"

    # The queued old reply still reports the old generation's fields.
    assert old.meter == 7
    assert "pulses" in old.__values__
    assert "detail" not in old.__values__
    assert old.pulses is None
    assert get_evidence(old).schema_version == "1"
    assert STATION_V1 in get_evidence(old).schema_location

    # Re-send the batch.  The old reply goes back with the old definition
    # (empty pulses/nil), the new reply with its detail.
    node = etree.Element("document")
    schema.get_element("{urn:station}Reading").render(node, old)
    schema.get_element("{urn:station}Reading").render(node, new)

    old_node, new_node = list(node)
    old_children = {etree.QName(child.tag).localname for child in old_node}
    new_children = {etree.QName(child.tag).localname for child in new_node}

    # The old reply may not borrow the new Reading definition: it has pulses
    # (an explicit nil) but no ``detail``/``unit``.
    assert old_children == {"meter", "pulses"}
    assert old_node.find("{urn:station}pulses").get("{%s}nil" % XSIT) == "true"

    # The new reply keeps its detail and never gains the old pulses field.
    assert new_children == {"meter", "detail"}
    assert new_node.find("{urn:station}detail/{urn:station}unit").text == "kWh"


def test_new_reply_does_not_borrow_old_reading():
    old_schema = schema_for(STATION_V1)
    new_schema = schema_for(STATION_V2)

    new = parse(
        new_schema,
        "{urn:station}Reading",
        """
        <s:Reading xmlns:s="urn:station" xmlns:xsi="%(xsi)s" xsi:type="s:Reading">
          <s:meter>7</s:meter>
          <s:detail><s:unit>kWh</s:unit></s:detail>
        </s:Reading>
        """
        % {"xsi": XSIT},
    )

    # New reply sent via the old schema's element: the evidence still selects
    # the new type, so the detail survives.
    node = etree.Element("document")
    old_schema.get_element("{urn:station}Reading").render(node, new)
    assert b"detail" in etree.tostring(node)

    # And the old schema cannot decode a new reply as its own Reading when
    # parsing with the old definition only.
    with pytest.raises(Exception) as exc:
        parse(
            old_schema,
            "{urn:station}Reading",
            """
            <s:Reading xmlns:s="urn:station" xmlns:xsi="%(xsi)s">
              <s:meter>7</s:meter>
              <s:detail><s:unit>kWh</s:unit></s:detail>
            </s:Reading>
            """
            % {"xsi": XSIT},
        )
    assert "detail" in str(exc.value)


def test_other_namespace_reading_is_not_used():
    station = schema_for(STATION_V1)
    other = schema_for(OTHER_V1)

    other_value = parse(
        other,
        "{urn:other}Reading",
        """
        <s:Reading xmlns:s="urn:other" xmlns:xsi="%(xsi)s" xsi:type="s:Reading">
          <s:meter>7</s:meter>
          <s:label>alpha</s:label>
        </s:Reading>
        """
        % {"xsi": XSIT},
    )
    assert other_value.meter == 7
    assert other_value.label == "alpha"
    assert get_evidence(other_value).namespace == "urn:other"

    # The station reply without an explicit type must not resolve to the
    # other URI's Reading.
    station_value = parse(
        station,
        "{urn:station}Reading",
        """
        <s:Reading xmlns:s="urn:station" xmlns:xsi="%(xsi)s">
          <s:meter>7</s:meter>
          <s:pulses xsi:nil="true"/>
        </s:Reading>
        """
        % {"xsi": XSIT},
    )
    assert station_value.meter == 7
    assert "pulses" in station_value.__values__
    assert "label" not in station_value.__values__
    assert get_evidence(station_value).namespace == "urn:station"


def test_declared_base_uses_xsi_type_to_select_model():
    schema = schema_for(STATION_V2)

    # MeterReading is declared as ReadingBase, but the reply selects Reading.
    value = parse(
        schema,
        "{urn:station}MeterReading",
        """
        <s:MeterReading xmlns:s="urn:station" xmlns:xsi="%(xsi)s"
                        xsi:type="s:Reading">
          <s:meter>7</s:meter>
          <s:detail><s:unit>kWh</s:unit></s:detail>
        </s:MeterReading>
        """
        % {"xsi": XSIT},
    )
    assert value.meter == 7
    assert value.detail.unit == "kWh"
    evidence = get_evidence(value)
    assert evidence.type_qname_text == "{urn:station}Reading"
    assert evidence.declared_type_qname_text == "{urn:station}ReadingBase"

    # Rendering back emits the selected type (the prefix is schema-local).
    node = render(schema, "{urn:station}MeterReading", value)
    root = node[0]
    xsi_type = etree.QName(
        "urn:station", root.get("{%s}type" % XSIT).rsplit(":", 1)[-1]
    )
    assert xsi_type == etree.QName("{urn:station}Reading")


def test_explicit_unknown_type_is_pending():
    schema = schema_for(STATION_V1)

    value = parse(
        schema,
        "{urn:station}Reading",
        """
        <s:Reading xmlns:s="urn:station" xmlns:o="urn:station"
                   xmlns:xsi="%(xsi)s" xsi:type="o:UnknownReading">
          <s:meter>7</s:meter>
        </s:Reading>
        """
        % {"xsi": XSIT},
    )

    # The old base type can still decode meter...
    assert value.meter == 7
    evidence = get_evidence(value)
    assert evidence.pending is True
    assert evidence.type_qname_text == "{urn:station}UnknownReading"
    assert evidence.explicit is True

    # ...but it must not be confused with the old Reading model.
    node = render(schema, "{urn:station}Reading", value)
    xsi_type = node[0].get("{%s}type" % XSIT)
    assert xsi_type is None
    assert b"pulses" not in etree.tostring(node)


def test_explicit_unknown_type_without_evidence_setting_matches_legacy():
    schema = schema_for(STATION_V1)
    settings = Settings(type_evidence=False)

    value = parse(
        schema,
        "{urn:station}Reading",
        """
        <s:Reading xmlns:s="urn:station" xmlns:o="urn:station"
                   xmlns:xsi="%(xsi)s" xsi:type="o:UnknownReading">
          <s:meter>7</s:meter>
        </s:Reading>
        """
        % {"xsi": XSIT},
        settings=settings,
    )
    assert value.meter == 7
    assert get_evidence(value) is None


def test_declared_nil_stays_allowed():
    schema = schema_for(STATION_V1)

    value = parse(
        schema,
        "{urn:station}Reading",
        """
        <s:Reading xmlns:s="urn:station" xmlns:xsi="%(xsi)s" xsi:nil="true"/>
        """
        % {"xsi": XSIT},
    )
    # Zeep keeps the historical representation for a declared nil: the empty
    # compound value.  It must not raise, and it must not be mistaken for a
    # typed instance of another generation.
    assert value["meter"] is None
    assert "pulses" in value.__values__

    # A nil child of a nillable declaration remains a nil on re-render.
    parent = parse(
        schema,
        "{urn:station}Reading",
        """
        <s:Reading xmlns:s="urn:station" xmlns:xsi="%(xsi)s">
          <s:meter>7</s:meter>
          <s:pulses xsi:nil="true"/>
        </s:Reading>
        """
        % {"xsi": XSIT},
    )
    node = render(schema, "{urn:station}Reading", parent)
    assert node[0].find("{urn:station}meter").text == "7"


def test_inner_prefix_rebinding_uses_real_namespace():
    schema = schema_for(STATION_V2)

    # At the root ``q`` is bound to urn:station, so xsi:type="q:Reading"
    # resolves to the station Reading.  Inside ``detail`` the same prefix is
    # rebound to the wrong namespace; that must not change the type identity
    # recorded for the outer element (nor make it resolve to the other
    # generation's QName).
    value = parse(
        schema,
        "{urn:station}Reading",
        """
        <s:Reading xmlns:s="urn:station" xmlns:q="urn:station"
                   xmlns:xsi="%(xsi)s" xsi:type="q:Reading">
          <s:meter>7</s:meter>
          <s:detail>
            <s:unit xmlns:q="urn:not-station" q:kind="rebound">kWh</s:unit>
          </s:detail>
        </s:Reading>
        """
        % {"xsi": XSIT},
    )
    assert value.meter == 7
    assert value.detail.unit == "kWh"

    evidence = get_evidence(value)
    # The namespace is the real tag namespace of the element itself, not a
    # prefix which was rebound in a nested scope.
    assert evidence.namespace == "urn:station"
    assert evidence.type_qname_text == "{urn:station}Reading"


def test_evidence_survives_local_reopen():
    schema = schema_for(STATION_V1)
    value = parse(
        schema,
        "{urn:station}Reading",
        """
        <s:Reading xmlns:s="urn:station" xmlns:xsi="%(xsi)s" xsi:type="s:Reading">
          <s:meter>7</s:meter>
          <s:pulses xsi:nil="true"/>
        </s:Reading>
        """
        % {"xsi": XSIT},
    )

    reopened = pickle.loads(pickle.dumps(value))
    assert reopened.meter == 7
    assert "pulses" in reopened.__values__

    evidence = get_evidence(reopened)
    assert isinstance(evidence, TypeEvidence)
    assert evidence.identity == (
        "urn:station",
        STATION_V1,
        "1",
        "{urn:station}Reading",
    )
    assert evidence.type_signature == (
        "{urn:station}Reading(meter: xsd:int, pulses: xsd:int)"
    )


def test_pending_type_survives_local_reopen():
    schema = schema_for(STATION_V1)
    value = parse(
        schema,
        "{urn:station}Reading",
        """
        <s:Reading xmlns:s="urn:station" xmlns:o="urn:station"
                   xmlns:xsi="%(xsi)s" xsi:type="o:UnknownReading">
          <s:meter>7</s:meter>
        </s:Reading>
        """
        % {"xsi": XSIT},
    )
    reopened = pickle.loads(pickle.dumps(value))
    assert reopened.meter == 7
    assert get_evidence(reopened).pending is True
    assert get_evidence(reopened).type_qname_text == "{urn:station}UnknownReading"


def test_wsdl_reply_uses_evidence_after_reload():
    # Load the old WSDL, read a reply, then reload the new WSDL and read
    # another reply.  Both replies are converted back with their own type.
    def read_reply(document, envelope):
        binding = document.bindings["{urn:station}StationBinding"]
        operation = binding.get("GetReading")
        return operation.output.deserialize(load_xml(envelope))

    old_client = wsdl.Document(STATION_V1_WSDL, Transport())
    old_value = read_reply(
        old_client,
        """
        <soap-env:Envelope xmlns:soap-env="http://schemas.xmlsoap.org/soap/envelope/"
                           xmlns:s="urn:station"
                           xmlns:xsi="%(xsi)s">
          <soap-env:Body>
            <s:Reading xsi:type="s:Reading">
              <s:meter>7</s:meter>
              <s:pulses xsi:nil="true"/>
            </s:Reading>
          </soap-env:Body>
        </soap-env:Envelope>
        """
        % {"xsi": XSIT},
    )

    new_client = wsdl.Document(STATION_V2_WSDL, Transport())
    new_value = read_reply(
        new_client,
        """
        <soap-env:Envelope xmlns:soap-env="http://schemas.xmlsoap.org/soap/envelope/"
                           xmlns:s="urn:station"
                           xmlns:xsi="%(xsi)s">
          <soap-env:Body>
            <s:Reading xsi:type="s:Reading">
              <s:meter>7</s:meter>
              <s:detail><s:unit>kWh</s:unit></s:detail>
            </s:Reading>
          </soap-env:Body>
        </soap-env:Envelope>
        """
        % {"xsi": XSIT},
    )

    assert old_value.meter == 7
    assert "pulses" in old_value.__values__
    assert "detail" not in old_value.__values__
    assert new_value.meter == 7
    assert new_value.detail.unit == "kWh"
    assert "pulses" not in new_value.__values__
    assert "station_v1" in get_evidence(old_value).schema_location
    assert "station_v2" in get_evidence(new_value).schema_location
    assert get_evidence(old_value).schema_version == "1"
    assert get_evidence(new_value).schema_version == "2"
