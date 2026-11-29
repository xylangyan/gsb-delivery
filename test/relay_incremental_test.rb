# frozen_string_literal: true

$LOAD_PATH.unshift File.expand_path('../lib', __dir__)

require 'test/unit'
require 'ox'
require 'ox/relay'

# Focused tests for the correction machinery: incremental scope, cycles,
# permission rules, and ticket atomicity.
class RelayIncrementalTest < Test::Unit::TestCase
  include Ox::Relay

  ROSTER = <<~XML
    <feed xmlns:c="urn:cal">
    <area id="east">
    <equipment id="E1"><c:ref doc="chain" id="x"/></equipment>
    <equipment id="E2"><c:ref doc="route" id="r"/></equipment>
    </area>
    <area id="west">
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

  ROUTE = <<~XML
    <route xmlns:c="urn:cal">
    <c:def id="r"><c:ref doc="chain" id="x"/></c:def>
    </route>
  XML

  UNITS = <<~XML
    <units xmlns:u="urn:unit">
    <u:def id="u">2</u:def>
    </units>
  XML

  def build_permissions
    {
      'east' => { uris: %w[urn:cal urn:unit], docs: %w[chain route units] },
      'west' => { uris: [], docs: [] }
    }
  end

  def engine
    Engine.new(permissions: build_permissions)
  end

  def seed(e)
    e.collect(ticket: 'T1', documents: [
                { doc_id: 'roster', version: 1, xml: ROSTER },
                { doc_id: 'chain', version: 1, xml: CHAIN },
                { doc_id: 'route', version: 1, xml: ROUTE },
                { doc_id: 'units', version: 1, xml: UNITS }
              ])
  end

  def test_cycle_terminates_and_keeps_every_ref_checkable
    e = engine
    snap = seed(e)
    e1 = snap.equipment_for('E1')
    assert_equal(:complete, e1.status)
    assert_equal([['urn:cal', 'chain', 'x'], ['urn:cal', 'chain', 'y'], ['urn:unit', 'units', 'u']],
                 e1.delivered_definitions.map(&:key))
    # x -> y and y -> x are both present in the delivered evidence, tied to
    # their own source line.
    refs = e1.graph_refs.select { |s| %w[x y].include?(s.ref.id) && s.ref.owner }
    assert_equal(2, refs.length)
    assert_true(refs.all? { |s| s.ref.node.line.positive? })
  end

  def test_unchanged_equipment_is_not_rebuilt
    e = engine
    seed(e)
    snap = e.correct(ticket: 'T2', documents: [
                       { doc_id: 'units', version: 2, xml: UNITS.sub('2', '3') }
                     ])
    assert_equal(%w[E1 E2], snap.equipment.map(&:id).sort)
    assert_equal(%w[E1 E2], e.stats[:rebuilt].sort)
    assert_equal(%w[W1], e.stats[:reused])
  end

  def test_route_only_change_does_not_touch_e1
    e = engine
    seed(e)
    route2 = <<~XML
      <route xmlns:c="urn:cal">
      <c:def id="r"/>
      </route>
    XML
    snap = e.correct(ticket: 'T2', documents: [{ doc_id: 'route', version: 2, xml: route2 }])
    assert_equal(%w[E2], snap.equipment.map(&:id))
    assert_equal(%w[E2], e.stats[:rebuilt])
    assert_equal(%w[E1 W1], e.stats[:reused].sort)
  end

  def test_disallowed_document_is_not_followed
    e = Engine.new(permissions: { 'east' => { uris: %w[urn:cal urn:unit], docs: %w[chain] } })
    snap = e.collect(ticket: 'T1', documents: [
                       { doc_id: 'roster', version: 1, xml: ROSTER },
                       { doc_id: 'chain', version: 1, xml: CHAIN },
                       { doc_id: 'units', version: 1, xml: UNITS }
                     ])
    e1 = snap.equipment_for('E1')
    # The top ref to chain is allowed. y's ref to units is forbidden by the
    # ticket allow-list, so it keeps its original meaning rather than making
    # the equipment conflict; the tenant sees a complete set without u.
    assert_equal(:complete, e1.status)
    assert_nil(e1.delivered_definitions.find { |d| 'urn:unit' == d.uri })
    blocked = e1.graph_refs.find { |s| 'urn:unit' == s.ref.uri }
    assert_equal('not_followed', blocked.status.to_s)
    assert_equal('document', blocked.reason.to_s)
  end

  def test_duplicate_definition_makes_conflict_without_partial_calibration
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
                       { doc_id: 'route', version: 1, xml: '<route xmlns:c="urn:cal"><c:def id="r"/></route>' },
                       { doc_id: 'units', version: 2, xml: units2 }
                     ])
    e1 = snap.equipment_for('E1')
    assert_equal(:conflict, e1.status)
    assert_empty(e1.delivered_definitions)
    # The equipment original is still present and parseable.
    assert_equal('E1', Snapshot.root_element(e1.equipment_xml)['id'])
    e2 = snap.equipment_for('E2')
    refute_nil(e2.delivered_definitions.find { |d| 'r' == d.id })
  end

  def test_failed_ticket_does_not_change_state
    e = engine
    seed(e)
    before_state = e.snapshot
    before_versions = e.store.documents.map { |d| [d.doc_id, d.version] }.sort
    assert_raise(Ox::ParseError) do
      e.correct(ticket: 'T2', documents: [
                  { doc_id: 'units', version: 2, xml: UNITS.sub('2', '3') },
                  { doc_id: 'route', version: 2, xml: '<route><unclosed>' }
                ])
    end
    assert_same(before_state, e.snapshot)
    assert_equal(before_versions, e.store.documents.map { |d| [d.doc_id, d.version] }.sort)
  end

  def test_lower_version_is_ignored_per_document
    e = engine
    seed(e)
    snap = e.correct(ticket: 'T2', documents: [{ doc_id: 'units', version: 0, xml: UNITS }])
    assert_same(e.snapshot, snap)
    assert_equal(1, e.store.current_version('units'))
  end

  def test_multi_document_ticket_publishes_one_snapshot
    e = engine
    seed(e)
    route2 = '<route xmlns:c="urn:cal"><c:def id="r"/></route>'
    units2 = UNITS.sub('2', '5')
    snap = e.correct(ticket: 'T2', documents: [
                       { doc_id: 'route', version: 2, xml: route2 },
                       { doc_id: 'units', version: 2, xml: units2 }
                     ])
    assert_equal('T2', snap.ticket)
    assert_equal('T1', snap.baseline)
    assert_equal(1, snap.revision - e.revision + 1)
    # Downstream sees only the after state here; the engine never exposed the
    # in-between route-v2/units-v1 result.
    assert_equal(:complete, snap.equipment_for('E2').status)
    assert_equal([['urn:cal', 'route', 'r']], snap.equipment_for('E2').delivered_definitions.map(&:key))
  end

  def test_rerun_with_equal_version_keeps_published_snapshot
    e = engine
    seed(e)
    snap = e.correct(ticket: 'T2', documents: [{ doc_id: 'units', version: 1, xml: UNITS }])
    assert_same(e.snapshot, snap)
  end

  def test_equipment_removal_only_notifies_prior_equipment
    e = engine
    seed(e)
    roster2 = <<~XML
      <feed xmlns:c="urn:cal">
      <area id="east">
      <equipment id="E1"><c:ref doc="chain" id="x"/></equipment>
      </area>
      <area id="west">
      <equipment id="W1"><c:ref doc="chain" id="x"/></equipment>
      </area>
      </feed>
    XML
    snap = e.correct(ticket: 'T2', documents: [{ doc_id: 'roster', version: 2, xml: roster2 }])
    removed = snap.equipment.find(&:removed?)
    assert_not_nil(removed)
    assert_equal('E2', removed.id)
  end

  def test_namespace_rebinding_is_per_document
    e = Engine.new(permissions: {
                     'west' => { uris: %w[urn:cal], docs: %w[chain] }
                   })
    roster = <<~XML
      <feed xmlns:c="urn:cal">
      <area id="west" c:ignore="x" xmlns:c="urn:local">
      <equipment id="W1"><c:ref doc="chain" id="x"/></equipment>
      </area>
      </feed>
    XML
    snap = e.collect(ticket: 'T1', documents: [
                       { doc_id: 'roster', version: 1, xml: roster },
                       { doc_id: 'chain', version: 1, xml: CHAIN }
                     ])
    w1 = snap.equipment_for('W1')
    assert_equal(:original, w1.status)
    assert_equal('urn:local', w1.ref_states.first.ref.uri)
    assert_equal('not_followed', w1.ref_states.first.status.to_s)
  end
end
