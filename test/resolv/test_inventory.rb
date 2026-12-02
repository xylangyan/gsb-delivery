# frozen_string_literal: false
require 'test/unit'
require 'resolv'

class TestResolvDNSInventory < Test::Unit::TestCase
  A = Resolv::DNS::Resource::IN::A
  MX = Resolv::DNS::Resource::IN::MX
  CNAME = Resolv::DNS::Resource::IN::CNAME
  Status = Resolv::DNS::Inventory::Result::Status

  def noerror_reply
    message = Resolv::DNS::Message.new
    message.qr = 1
    message.ra = 1
    message
  end

  def nxdomain_reply
    message = noerror_reply
    message.rcode = Resolv::DNS::RCode::NXDomain
    message
  end

  def inventory
    Resolv::DNS::Inventory.new(
      names: %w[no-mx.example empty.example missing.example silent.example alias.example],
      types: [A, MX],
    )
  end

  # A name that has A but no MX must not be confused with a name that does not
  # exist: both surface no MX resource, but only NXDOMAIN is a deletion cue.
  def test_no_data_is_distinct_from_name_error
    inv = inventory
    view = inv.view('primary')

    only_a = noerror_reply
    only_a.add_answer('no-mx.example', 600, A.new('192.0.2.10'))
    view.reply('no-mx.example', MX, only_a)

    truly_empty = noerror_reply # NoError with an empty answer section
    view.reply('empty.example', MX, truly_empty)

    view.reply('missing.example', MX, nxdomain_reply)

    results = inv.run
    no_mx = inv.result_for(results, 'primary', 'no-mx.example', MX)
    empty = inv.result_for(results, 'primary', 'empty.example', MX)
    missing = inv.result_for(results, 'primary', 'missing.example', MX)

    assert_equal Status::NO_DATA, no_mx.status
    assert_equal Status::NO_DATA, empty.status
    assert_equal Status::NAME_ERROR, missing.status

    # The no-MX name still proves it exists through its A record.
    assert_equal ['no-mx.example'], no_mx.records.map { |r| r.name.to_s }
    assert_equal A, no_mx.records.first.type
    assert_empty empty.records
    assert_empty missing.records

    deletion_candidates = results.select { |r| r.status == Status::NAME_ERROR }
    assert_equal ['missing.example'], deletion_candidates.map { |r| r.name.to_s }.uniq
  end

  def test_timeout_is_distinct_and_carries_no_fact
    inv = inventory
    view = inv.view('primary')
    view.timeout('silent.example', MX)
    view.reply('missing.example', MX, nxdomain_reply)
    noerror = noerror_reply
    view.reply('empty.example', MX, noerror)

    results = inv.run
    timed_out = inv.result_for(results, 'primary', 'silent.example', MX)

    assert_equal Status::TIMEOUT, timed_out.status
    assert_empty timed_out.records
    assert_not_equal Status::NAME_ERROR, timed_out.status
    assert_not_equal Status::NO_DATA, timed_out.status

    # A timeout must never be treated as a reason to change the directory.
    timed_out_results = results.select { |r| r.status == Status::TIMEOUT }
    assert(timed_out_results.all? { |r| r.records.empty? })
  end

  def test_found_reports_type_and_its_own_validity_window
    inv = inventory
    view = inv.view('primary')
    reply = noerror_reply
    reply.add_answer('no-mx.example', 600, A.new('192.0.2.10'))
    view.reply('no-mx.example', A, reply)

    result = inv.result_for(inv.run, 'primary', 'no-mx.example', A)
    assert_equal Status::FOUND, result.status
    assert_equal 1, result.records.size

    record = result.records.first
    assert_equal 'no-mx.example', record.name.to_s
    assert_equal A, record.type
    assert_equal 600, record.ttl
    assert_equal 600, record.valid_until - record.valid_from
  end

  # The alias's own TTL (30s) must not be reported as the target's TTL (300s).
  def test_cname_keeps_alias_ttl_separate_from_target
    inv = inventory
    view = inv.view('primary')
    reply = noerror_reply
    reply.add_answer('alias.example', 30, CNAME.new(Resolv::DNS::Name.create('target.example')))
    reply.add_answer('target.example', 300, A.new('192.0.2.20'))
    view.reply('alias.example', A, reply)

    result = inv.result_for(inv.run, 'primary', 'alias.example', A)
    assert_equal Status::FOUND, result.status

    alias_record = result.records.find { |r| r.name.to_s == 'alias.example' }
    target_record = result.records.find { |r| r.name.to_s == 'target.example' }

    assert_equal CNAME, alias_record.resource.class
    assert_equal 30, alias_record.ttl
    assert_equal 30, alias_record.valid_until - alias_record.valid_from
    assert_equal A, target_record.type
    assert_equal 300, target_record.ttl
    assert_not_equal 300, alias_record.ttl
  end

  # A second configuration end answering the same name differently must stay a
  # separate fact rather than being merged into one global record.
  def test_views_are_not_merged_into_one_global_fact
    inv = inventory
    primary = inv.view('primary')
    secondary = inv.view('secondary')

    primary_reply = noerror_reply
    primary_reply.add_answer('no-mx.example', 600, A.new('192.0.2.10'))
    primary.reply('no-mx.example', A, primary_reply)

    secondary_reply = noerror_reply
    secondary_reply.add_answer('no-mx.example', 900, A.new('198.51.100.7'))
    secondary.reply('no-mx.example', A, secondary_reply)

    results = inv.run
    same_name_and_type = results.select do |r|
      r.name.to_s == 'no-mx.example' && r.typeclass == A
    end

    assert_equal 2, same_name_and_type.size
    assert_equal %w[primary secondary], same_name_and_type.map(&:view).sort
    assert_equal %w[192.0.2.10 198.51.100.7],
                 same_name_and_type.map { |r| r.records.first.resource.address.to_s }.sort
    assert_equal [600, 900], same_name_and_type.flat_map { |r| r.records.map(&:ttl) }.sort
  end

  def test_run_covers_every_view_name_type_tuple
    inv = inventory
    inv.view('primary')
    inv.view('secondary')
    results = inv.run

    assert_equal 2 * 5 * 2, results.size
    assert(results.all? { |r| %w[primary secondary].include?(r.view) })
    assert(results.all? { |r| r.respond_to?(:status) })
  end

  # The original resolver path keeps handing back plain resource objects; the
  # inventory's Record wrapper never leaks into what getresources returns.
  def test_getresources_still_returns_resource_list
    dns = Resolv::DNS.allocate
    def dns.each_resource(name, typeclass)
      yield Resolv::DNS::Resource::IN::A.new('192.0.2.10')
      yield Resolv::DNS::Resource::IN::A.new('192.0.2.11')
    end

    list = dns.getresources('alias.example', A)
    assert_kind_of Array, list
    assert_equal [A, A], list.map(&:class)
    assert(list.all? { |r| r.is_a?(Resolv::DNS::Resource) })
    assert(list.none? { |r| r.is_a?(Resolv::DNS::Inventory::Record) })
  end
end
