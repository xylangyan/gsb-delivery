# frozen_string_literal: true

$LOAD_PATH.unshift File.expand_path('../lib', __dir__)

require 'test/unit'
require 'ox'
require 'ox/relay'

class RelayScenarioTest < Test::Unit::TestCase
  include Ox::Relay

  ROSTER = <<~XML
    <feed xmlns:c="urn:cal">
    <area id="east">
    <equipment id="E1"><c:ref doc="chain" id="x"/></equipment>
    <equipment id="E2"><c:ref doc="route" id="r"/></equipment>
    </area>
    <area id="west" xmlns:c="urn:local">
    <equipment id="W1"><c:ref doc="chain" id="x"/></equipment>
    </area>
    </feed>
  XML

  CHAIN = <<~XML
    <chain xmlns:c="urn:cal" xmlns:u="urn:unit">
    <c:def id="x"><c:ref doc="chain" id="y"/></c:def>
    <c:def id="y"><c:ref doc="chain" id="x"/><u:ref doc="units" id="u"/></c:def>
    </chain>
  XML

  ROUTE1 = <<~XML
    <route xmlns:c="urn:cal">
    <c:def id="r"><c:ref doc="chain" id="x"/><c:ref doc="chain" id="y"/></c:def>
    </route>
  XML

  UNITS1 = <<~XML
    <units xmlns:u="urn:unit">
    <u:def id="u">2</u:def>
    </units>
  XML

  def engine
    Engine.new(permissions: {
                  'east' => { uris: %w[urn:cal urn:unit], docs: %w[chain route units] },
                  'west' => { uris: %w[urn:cal], docs: [] }
                })
  end

  def first_version
    engine.collect(ticket: 'T1', documents: [
                     { doc_id: 'roster', version: 1, source: 'roster.xml', xml: ROSTER },
                     { doc_id: 'chain', version: 1, source: 'chain.xml', xml: CHAIN },
                     { doc_id: 'route', version: 1, source: 'route.xml', xml: ROUTE1 },
                     { doc_id: 'units', version: 1, source: 'units.xml', xml: UNITS1 }
                   ])
  end

  def test_first_delivery_has_expected_definitions
    snapshot = first_version
    assert_equal(%w[E1 E2 W1], snapshot.equipment.map(&:id))

    e1 = snapshot.equipment_for('E1')
    assert_true(e1.complete?)
    assert_equal([['urn:cal', 'chain', 'x'], ['urn:cal', 'chain', 'y'], ['urn:unit', 'units', 'u']],
                 e1.delivered_definitions.map(&:key))

    e2 = snapshot.equipment_for('E2')
    assert_equal([['urn:cal', 'route', 'r'], ['urn:cal', 'chain', 'x'], ['urn:cal', 'chain', 'y'],
                  ['urn:unit', 'units', 'u']], e2.delivered_definitions.map(&:key))

    w1 = snapshot.equipment_for('W1')
    assert_equal(:original, w1.status)
    assert_empty(w1.delivered_definitions)
    assert_equal('not_followed', w1.ref_states.first.status.to_s)
    assert_equal('urn:local', w1.ref_states.first.ref.uri)
  end

  # Compares element names, attributes, and text meaning while ignoring the
  # namespace declaration the delivery adds so the item can stand alone.
  def semantic_tree(node)
    case node
    when String
      [:text, node]
    when Ox::CData
      [:cdata, node.value]
    when Ox::Comment
      [:comment, node.value]
    else
      attrs = node.attributes.map { |k, v| [k.to_s, v] }.reject { |k, _| 'xmlns' == k || k.start_with?('xmlns:') }
      [:el, node.name, attrs.sort, node.nodes.map { |child| semantic_tree(child) }]
    end
  end

  def test_delivered_item_preserves_element_attribute_and_text_meaning
    snapshot = first_version
    entry = snapshot.equipment_for('E1').entry
    expected = semantic_tree(entry.node.to_ox)
    reread = Ox.load(snapshot.equipment_for('E1').equipment_xml, mode: :generic, skip: :skip_none)
    assert_equal(expected, semantic_tree(reread))
  end

  def test_every_equipment_reparses_alone_with_ox
    snapshot = first_version
    snapshot.reread.each_pair do |id, element|
      assert_equal('equipment', element.name)
      assert_equal(id, element['id'])
    end
    # W1's prefix stays bound to urn:local rather than the roster's urn:cal.
    assert_equal('urn:local', snapshot.reread['W1']['xmlns:c'])
    snapshot.reread_definitions.each_value do |element|
      assert_equal('def', element.name.split(':').last)
    end
  end

  def test_definition_delivered_once
    snapshot = first_version
    keys = snapshot.definitions.map(&:key)
    assert_equal(keys.uniq, keys)
    assert_equal(4, keys.length)
  end

  def test_correction_batch_replaces_documents_together
    e = engine
    e.collect(ticket: 'T1', documents: [
                { doc_id: 'roster', version: 1, xml: ROSTER },
                { doc_id: 'chain', version: 1, xml: CHAIN },
                { doc_id: 'route', version: 1, xml: ROUTE1 },
                { doc_id: 'units', version: 1, xml: UNITS1 }
              ])
    route2 = <<~XML
      <route xmlns:c="urn:cal">
      <c:def id="r"/>
      </route>
    XML
    units2 = <<~XML
      <units xmlns:u="urn:unit">
      <u:def id="u">2</u:def>
      <u:def id="u">3</u:def>
      </units>
    XML
    snap = e.correct(ticket: 'T2', documents: [
                       { doc_id: 'route', version: 2, xml: route2 },
                       { doc_id: 'units', version: 2, xml: units2 }
                     ])
    # E1 is blocked by the duplicate u and withholds its whole set; E2 no
    # longer reaches it and is complete with just the new r.
    assert_equal(:conflict, snap.equipment_for('E1').status)
    assert_empty(snap.equipment_for('E1').delivered_definitions)
    assert_equal(:complete, snap.equipment_for('E2').status)
    assert_equal([['urn:cal', 'route', 'r']], snap.equipment_for('E2').delivered_definitions.map(&:key))
    assert_equal(%w[E1 E2], snap.equipment.map(&:id))
  end

  def test_units_correction_reports_moved_line
    e = engine
    e.collect(ticket: 'T1', documents: [
                { doc_id: 'roster', version: 1, xml: ROSTER },
                { doc_id: 'chain', version: 1, xml: CHAIN },
                { doc_id: 'route', version: 1, xml: ROUTE1 },
                { doc_id: 'units', version: 1, xml: UNITS1 }
              ])
    units3 = <<~XML
      <units xmlns:u="urn:unit">
      <!-- moved -->
      <!-- gap -->


      <u:def id="u">2</u:def>
      </units>
    XML
    snap = e.correct(ticket: 'T3', documents: [{ doc_id: 'units', version: 3, xml: units3 }])
    assert_equal(%w[E1 E2], snap.equipment.map(&:id))
    u = snap.definitions.find { |d| 'u' == d.id }
    assert_equal(3, u.version)
    assert_equal(6, u.line)
    assert_equal(6, u.evidence['line'])
    assert_equal('<u:def id="u">2</u:def>', u.evidence['text'])
  end

  def test_route_correction_delivers_current_units
    e = engine
    e.collect(ticket: 'T1', documents: [
                { doc_id: 'roster', version: 1, xml: ROSTER },
                { doc_id: 'chain', version: 1, xml: CHAIN },
                { doc_id: 'route', version: 1, xml: ROUTE1 },
                { doc_id: 'units', version: 1, xml: UNITS1 }
              ])
    units3 = %(<units xmlns:u="urn:unit">\n<u:def id="u">2</u:def>\n</units>\n)
    e.correct(ticket: 'T2', documents: [{ doc_id: 'units', version: 3, xml: units3 }])
    route3 = <<~XML
      <route xmlns:c="urn:cal">
      <c:def id="r"><c:ref doc="chain" id="y"/></c:def>
      </route>
    XML
    snap = e.correct(ticket: 'T3', documents: [{ doc_id: 'route', version: 3, xml: route3 }])
    assert_equal(%w[E2], snap.equipment.map(&:id))
    keys = snap.definitions.map(&:key)
    assert_equal([['urn:cal', 'route', 'r'], ['urn:cal', 'chain', 'y'], ['urn:cal', 'chain', 'x'],
                  ['urn:unit', 'units', 'u']], keys)
    u = snap.definitions.find { |d| 'u' == d.id }
    assert_equal(3, u.version)
  end

  def test_missing_definition_reports_ref_and_keeps_original
    e = engine
    snap = e.collect(ticket: 'T1', documents: [
                       { doc_id: 'roster', version: 1, xml: ROSTER },
                       { doc_id: 'chain', version: 1, xml: CHAIN }
                     ])
    e1 = snap.equipment_for('E1')
    assert_equal(:conflict, e1.status)
    blocked = e1.conflicts.first
    assert_equal('missing', blocked.status.to_s)
    assert_equal('no_definition', blocked.reason.to_s)
    assert_equal('urn:unit', blocked.ref.uri)
    assert_equal('u', blocked.ref.id)
    assert_equal('E1', Ox::Relay::Snapshot.root_element(e1.equipment_xml)["id"])
    assert_empty(e1.delivered_definitions)
  end

  def test_ambiguous_ref_lists_candidate_evidence
    e = engine
    units2 = <<~XML
      <units xmlns:u="urn:unit">
      <u:def id="u">2</u:def>
      <u:def id="u">3</u:def>
      </units>
    XML
    snap = e.collect(ticket: 'T1', documents: [
                       { doc_id: 'roster', version: 1, xml: ROSTER },
                       { doc_id: 'chain', version: 1, xml: CHAIN },
                       { doc_id: 'units', version: 2, xml: units2 }
                     ])
    e1 = snap.equipment_for('E1')
    assert_equal(:conflict, e1.status)
    conflict = e1.conflicts.first
    assert_equal('ambiguous', conflict.status.to_s)
    assert_equal(%w[2 3], conflict.candidates.map(&:value))
    assert_equal([2, 3], conflict.candidates.map(&:line))
    xml = Ox.parse(snap.to_xml)
    assert_not_nil(xml)
  end

  def test_stale_or_equal_version_is_ignored
    e = engine
    e.collect(ticket: 'T1', documents: [{ doc_id: 'units', version: 2, xml: UNITS1 }])
    before = e.snapshot
    snap = e.correct(ticket: 'T2', documents: [{ doc_id: 'units', version: 2, xml: UNITS1 }])
    assert_same(before, snap)
    assert_equal(2, e.store.current_version('units'))
  end

  def test_rejected_ticket_leaves_previous_snapshot
    e = engine
    before = e.collect(ticket: 'T1', documents: [
                         { doc_id: 'roster', version: 1, xml: ROSTER }
                       ])
    assert_raise(Ox::ParseError) do
      e.correct(ticket: 'T2', documents: [
                  { doc_id: 'route', version: 2, xml: '<route>' },
                  { doc_id: 'units', version: 2 }
                ])
    end
    assert_same(before, e.snapshot)
  end
end
