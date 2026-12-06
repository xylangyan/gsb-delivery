# frozen_string_literal: true

$LOAD_PATH.unshift(File.expand_path('../../lib', __FILE__))
require 'gsb_handoff/gem_bootstrap'
GsbHandoff::GemBootstrap.ensure!

require File.expand_path('helper', File.dirname(__FILE__))

require 'fileutils'
require 'json'
require 'tmpdir'
require 'stringio'

require 'gsb_handoff'

module GsbHandoffTestSupport
  FIXTURE_ROOT = File.expand_path('../../fixtures/gsb-handoff', __FILE__)

  module_function

  def world(root: FIXTURE_ROOT)
    @worlds ||= {}
    @worlds[root] ||= build_world(root)
  end

  def build_world(root)
    suite = GsbHandoff::ShiftSuite.from_file(File.join(root, 'shifts.json'))
    registry = GsbHandoff::PermissionRegistry.from_file(File.join(root, 'permissions.json'))
    bindings = JSON.parse(File.binread(File.join(root, 'bindings.json')))
    clock = GsbHandoff::Clock.new(suite.clock_anchor_unix)
    store = GsbHandoff::DocumentStore.new(base_dir: root, clock: clock)
    replay = GsbHandoff::Replay.new(clock: clock, document_store: store)
    primary = store.for(suite.shifts.first.artifact)
    optimizer = GsbHandoff::Optimizer.new(suite, registry, replay: replay, primary_document: primary)
    solution = optimizer.solve
    reports = replay.run_suite(suite, solution.supplement.override_map)
    diagnosis = optimizer.diagnose_revocation(solution, GsbHandoff::Scenario::REVOCATION_PERMIT)
    {
      root: root, suite: suite, registry: registry, bindings: bindings, clock: clock,
      store: store, replay: replay, primary: primary, optimizer: optimizer,
      solution: solution, reports: reports, diagnosis: diagnosis,
    }
  end

  def record_no_by_fixture(world, fixture_id)
    world[:bindings]['records'].find { |r| r['fixture_id'] == fixture_id }['record_no']
  end

  # Builds a tiny isolated world with hand-written standard records and
  # expectation refs derived from a truth replay (the same way the
  # fixture builder works).
  def tiny_world(tmp, records:, steps:, truth_overrides:)
    FileUtils.mkdir_p(File.join(tmp, 'handoff'))
    lines = ['# HTTP Cookie File']
    records.each do |r|
      domain_field = r[:domain_field] || r[:domain]
      lines << [
        domain_field,
        r[:for_domain] == false ? 'FALSE' : 'TRUE',
        r[:path] || '/',
        r[:secure] ? 'TRUE' : 'FALSE',
        r[:expires_integer].to_s,
        r[:name],
        r[:value],
      ].join("\t")
    end
    File.write(File.join(tmp, 'handoff', 'cookies.txt'), lines.join("\n") + "\n")

    clock = GsbHandoff::Clock.new(GsbHandoff::Scenario::CLOCK_ANCHOR_UNIX)
    store = GsbHandoff::DocumentStore.new(base_dir: tmp, clock: clock)
    replay = GsbHandoff::Replay.new(clock: clock, document_store: store)
    document = store.for('handoff/cookies.txt')

    provisional = steps.each_with_index.map do |step, index|
      GsbHandoff::ShiftDefinition.new(
        id: step[:id] || "T#{index}", title: step[:title] || 'tiny',
        artifact: 'handoff/cookies.txt', tags: step[:tags] || [],
        steps: [GsbHandoff::StepDefinition.new(
          index: 0, at: step[:at], url: step[:url], work_orders: [], expected_order: []
        )]
      )
    end

    truth_reports = provisional.map { |shift| replay.run_shift(shift, truth_overrides) }
    shifts = provisional.zip(truth_reports).map do |shift, report|
      refs = report.step_reports.first.actual_refs
      step = GsbHandoff::StepDefinition.new(
        index: 0, at: shift.steps.first.at, url: shift.steps.first.url,
        work_orders: [], expected_order: refs
      )
      GsbHandoff::ShiftDefinition.new(
        id: shift.id, title: shift.title, artifact: shift.artifact,
        tags: shift.tags, steps: [step]
      )
    end

    suite = GsbHandoff::ShiftSuite.new(shifts, clock_anchor_unix: clock.anchor_unix, base_dir: tmp)
    { tmp: tmp, clock: clock, store: store, replay: replay, document: document, suite: suite }
  end

  def registry_from_specs(specs)
    permits = specs.map.with_index do |spec, index|
      entries = spec[:entries].map do |e|
        GsbHandoff::PermitEntry.new(record_no: e[:record_no], field: e[:field], value: e[:value])
      end
      GsbHandoff::Permit.new(
        seq: spec[:seq] || index + 1, id: spec[:id],
        kind: spec[:kind] || 'single', cost: spec[:cost], entries: entries
      )
    end
    GsbHandoff::PermissionRegistry.new(permits)
  end
end

class TestStandardFileAndBindings < Test::Unit::TestCase
  include GsbHandoffTestSupport

  def test_standard_file_is_native_cookiestxt_and_roundtrips_byte_for_byte
    cookies = File.binread(File.join(FIXTURE_ROOT, 'handoff', 'cookies.txt'))
    assert cookies.start_with?("# HTTP Cookie File\n")

    # Disable the gem's RFC-scale GC so the four-thousand-record
    # synthetic fixture is retained; format handling itself is native.
    jar = HTTP::CookieJar.new(store: :hash, gc_threshold: 10**9)
    jar.load(File.join(FIXTURE_ROOT, 'handoff', 'cookies.txt'), :cookiestxt)
    assert_equal 4004, jar.each.to_a.size

    roundtrip = StringIO.new
    jar.save(roundtrip, :cookiestxt)
    assert_equal cookies, roundtrip.string, 'native cookiestxt round-trip must preserve the standard format bytes'
  end

  def test_binding_scan_records_occurrence_bytes_and_hashes
    document = GsbHandoff::HandoffDocument.new(File.join(FIXTURE_ROOT, 'handoff', 'cookies.txt'))
    scan = document.scan
    assert_equal 4004, scan.size

    a_no = record_no_by_fixture(world, GsbHandoff::Scenario::A_ID)
    binding = scan[a_no]
    assert_equal 1001, a_no
    assert_equal 1002, binding.line_no # header line plus 1001 records
    assert_equal 'pair', binding.fields[:name]
    assert_equal '.g1-parent.gsb', binding.fields[:domain_field]
    assert_equal 1_893_456_103, binding.fields[:expires_integer]

    sliced = document.bytes.byteslice(binding.byte_start...binding.byte_end)
    assert_equal binding.line_bytes, sliced
    assert_equal Digest::SHA256.hexdigest(binding.line_bytes), binding.sha256

    # Byte spans are contiguous across records.
    scan.records.each_cons(2) do |first, second|
      assert_equal first.byte_end, second.byte_start
    end
  end

  def test_supplement_binding_verification_runs_before_restore
    supplement = GsbHandoff::Supplement.from_json(
      File.binread(File.join(FIXTURE_ROOT, 'out', 'supplement.chosen.json'))
    )
    document = GsbHandoff::HandoffDocument.new(File.join(FIXTURE_ROOT, 'handoff', 'cookies.txt'))
    assert supplement.verify_bindings!(document.scan)

    tampered_json = JSON.parse(File.binread(File.join(FIXTURE_ROOT, 'out', 'supplement.chosen.json')))
    tampered_json['entries'].first['binding']['sha256'] = '0' * 64
    tampered = GsbHandoff::Supplement.from_json(tampered_json.to_json)
    error = assert_raises(GsbHandoff::BindingVerificationError) do
      tampered.verify_bindings!(document.scan)
    end
    assert error.problems.any? { |p| p.record_no == 1001 && p.reason.include?('sha256') }

    assert_raises(GsbHandoff::BindingVerificationError) do
      GsbHandoff::HandoffDocument.load(
        File.join(FIXTURE_ROOT, 'handoff', 'cookies.txt'), supplement: tampered
      )
    end
  end

  def test_tampered_standard_bytes_fail_binding
    Dir.mktmpdir do |tmp|
      tampered_path = File.join(tmp, 'cookies.txt')
      bytes = File.binread(File.join(FIXTURE_ROOT, 'handoff', 'cookies.txt'))
      # Flip a byte inside A's record line (record 1001).
      a_binding = GsbHandoff::BindingScanner.scan(bytes)[1001]
      tampered = bytes.dup
      tampered.setbyte(a_binding.byte_start + 10, (tampered.getbyte(a_binding.byte_start + 10) ^ 0x01))
      File.binwrite(tampered_path, tampered)

      supplement = GsbHandoff::Supplement.from_json(
        File.binread(File.join(FIXTURE_ROOT, 'out', 'supplement.chosen.json'))
      )
      document = GsbHandoff::HandoffDocument.new(tampered_path)
      assert_raises(GsbHandoff::BindingVerificationError) { supplement.verify_bindings!(document.scan) }
    end
  end
end

class TestCanonicalMultiShiftPipeline < Test::Unit::TestCase
  include GsbHandoffTestSupport

  def world
    GsbHandoffTestSupport.world
  end

  def test_optimum_selection_cost_and_scale_shape
    solution = world[:solution]
    assert solution.feasible?
    assert_equal 11, solution.cost
    assert_equal [1, 2, 3, 4, 5], solution.tie_key[1]
    assert_equal %w[P-A-EXP P-A-CRE P-B-CRE P-B-EXP P-G2-BATCH],
                 solution.selected_permits.map(&:id)
    stats = solution.stats
    assert_equal 4010, stats['registry_permit_count']
    assert_equal 4, stats['implicated_record_count']
    assert_equal 10, stats['active_permit_count']
    assert_equal 1024, stats['subsets_enumerated']
    assert_equal 4000, stats['routine_permits_excluded']
  end

  def test_one_supplement_passes_every_shift_with_strict_fields
    reports = world[:reports]
    assert reports.all?(&:passed?)
    by_id = reports.each_with_object({}) { |r, h| h[r.shift_id] = r }

    a_no = record_no_by_fixture(world, GsbHandoff::Scenario::A_ID)
    b_no = record_no_by_fixture(world, GsbHandoff::Scenario::B_ID)

    s1 = by_id['S1-main-chain']
    child_102 = s1.step_reports.find { |s| s.at == '102.00' && s.url == GsbHandoff::Scenario::G1_CHILD_URL }
    assert child_102.passed
    assert_equal [a_no, b_no], child_102.actual_refs.map { |r| r['record_no'] }
    assert_equal '100.5', child_102.actual_refs[0]['created_at']
    assert_equal '101.5', child_102.actual_refs[1]['created_at']
    assert_equal '103.5', child_102.actual_refs[0]['expires_at']

    at_10325 = s1.step_reports.find { |s| s.at == '103.25' }
    assert at_10325.passed
    assert_equal [a_no, b_no], at_10325.actual_refs.map { |r| r['record_no'] }

    at_1035 = s1.step_reports.find { |s| s.at == '103.50' }
    assert at_1035.passed
    assert_equal [b_no], at_1035.actual_refs.map { |r| r['record_no'] }

    s4 = by_id['S4-bulk-scale']
    assert s4.passed?
    total = s4.step_reports.map { |s| s.actual_refs.size }.sum
    assert_equal 4000, total
  end

  def test_restored_jar_carries_exact_precision_and_native_precedence
    jar = world[:primary].load_supplement(world[:solution].supplement)
    cookies = GsbHandoff::StoreSnapshot.all_cookies(jar)
    a = cookies.find { |c| c.instance_variable_get(:@gsb_record_no) == 1001 }
    b = cookies.find { |c| c.instance_variable_get(:@gsb_record_no) == 1002 }
    clock = world[:clock]

    assert_equal clock.rational_offset('100.5'), clock.rational_of(a.created_at)
    assert_equal clock.rational_offset('103.5'), clock.rational_of(a.expires)
    assert_equal clock.rational_offset('101.5'), clock.rational_of(b.created_at)

    # Native comparator precedence: same name and path length, so the
    # older creation time decides A before B even though B's value
    # sorts earlier byte-wise.
    assert_equal(-1, a <=> b)
    assert b.value < a.value

    outbound = GsbHandoff::Outbound.new(clock)
    assert_equal [1001, 1002], outbound.select_refs(jar, GsbHandoff::Scenario::G1_CHILD_URL, '102.00').map { |r| r['record_no'] }
    assert_equal [1001, 1002], outbound.select_refs(jar, GsbHandoff::Scenario::G1_CHILD_URL, '103.25').map { |r| r['record_no'] }
    assert_equal [1002], outbound.select_refs(jar, GsbHandoff::Scenario::G1_CHILD_URL, '103.50').map { |r| r['record_no'] }
  end

  def test_correction_shift_uses_native_replacement_and_keeps_prior_evidence
    by_id = world[:reports].each_with_object({}) { |r, h| h[r.shift_id] = r }
    s2 = by_id['S2-correction-b']
    assert s2.passed?
    wo_step = s2.step_reports.find { |s| s.at == '102.75' }
    assert_equal ['rec:1001', 'wo:WO-B-REV2'], wo_step.actual_refs.map { |r| r['ref'] }
    assert_equal 'aaa-B-child-rev2', wo_step.actual_refs[1]['value']

    # Direct replay exposes the native store key replacement: exactly
    # one cookie exists for the B scope and it carries the work order.
    document = world[:store].for('handoff/cookies.txt')
    live_jar = document.jar_with_overrides(world[:solution].supplement.override_map)
    shift = world[:suite].find('S2-correction-b')
    shift.steps.each do |step|
      step.work_orders.each { |wo| wo.apply(live_jar, world[:clock], step.at) }
    end
    scope = live_jar.store.instance_variable_get(:@jar)['child.g1-parent.gsb']['/']
    assert_equal ['pair'], scope.keys
    assert_equal 'aaa-B-child-rev2', scope['pair'].value
    assert_equal 'wo:WO-B-REV2', scope['pair'].instance_variable_get(:@gsb_ref_key)

    # The earlier S1 evidence still records B's original value.
    s1 = by_id['S1-main-chain']
    s1_step0 = s1.step_reports.first
    assert_equal 'aaa-B-child', s1_step0.actual_refs[1]['value']

    # Replaying shifts in reverse order yields identical per-shift
    # evidence, proving no cross-shift mutation.
    reversed = world[:suite].shifts.reverse.map do |shift_def|
      world[:replay].run_shift(shift_def, world[:solution].supplement.override_map)
    end
    forward_by_id = world[:reports].sort_by(&:shift_id).map(&:to_h).to_json
    reversed_json = reversed.sort_by(&:shift_id).map(&:to_h).to_json
    assert_equal forward_by_id, reversed_json
  end

  def test_revoking_a_expiry_permit_diagnoses_real_shift_time_and_field
    diagnosis = world[:diagnosis]
    assert diagnosis['revoked_permit_was_selected']
    assert_equal 'S1-main-chain', diagnosis['first_failure_shift_id']
    first = diagnosis['first_failure']
    assert_equal '103.25', first['at']
    assert_equal GsbHandoff::Scenario::G1_CHILD_URL, first['url']
    diff = first['first_diff']
    assert_equal 'missing_member', diff['kind']
    assert_equal 1001, diff['record_no']
    assert_equal 'expires_at', diff['field']
    assert_equal '103.5', diff['expected_value']
    assert_equal '103', diff['actual_value']
    assert diff['binding']['sha256'].is_a?(String) && diff['binding']['sha256'].size == 64
  end

  def test_solve_with_revoked_permit_is_infeasible_and_names_uncovered_slot
    revoked = GsbHandoff::PermissionRegistry.new(
      world[:registry].permits.reject { |p| p.id == GsbHandoff::Scenario::REVOCATION_PERMIT }
    )
    optimizer = GsbHandoff::Optimizer.new(
      world[:suite], revoked, replay: world[:replay], primary_document: world[:primary]
    )
    solution = optimizer.solve
    refute solution.feasible?
    assert_includes solution.uncovered_slots, [1001, 'expires_at']
  end

  def test_scale_registry_growth_does_not_grow_enumeration
    extra_permits = 5000.times.map do |i|
      GsbHandoff::Permit.new(
        seq: world[:registry].size + i + 1,
        id: format('P-EXTRA-%05d', i),
        kind: 'single', cost: 1,
        entries: [GsbHandoff::PermitEntry.new(record_no: (i % 1000) + 1, field: 'expires_at', value: '100000.0')]
      )
    end
    big_registry = GsbHandoff::PermissionRegistry.new(world[:registry].permits + extra_permits)
    optimizer = GsbHandoff::Optimizer.new(
      world[:suite], big_registry, replay: world[:replay], primary_document: world[:primary]
    )

    start = Process.clock_gettime(Process::CLOCK_MONOTONIC)
    solution = optimizer.solve
    elapsed = Process.clock_gettime(Process::CLOCK_MONOTONIC) - start

    assert solution.feasible?
    assert_equal 11, solution.cost
    stats = solution.stats
    assert_equal 10, stats['active_permit_count']
    assert_equal 1024, stats['subsets_enumerated']
    assert_equal 9000, stats['routine_permits_excluded']
    assert_operator elapsed, :<, 15, "optimizer took #{elapsed.round(2)}s with 9010 permits"
  end
end

class TestPermitOptimizationRules < Test::Unit::TestCase
  include GsbHandoffTestSupport

  ANCHOR = GsbHandoff::Scenario::CLOCK_ANCHOR_UNIX

  def mini_records
    [{ domain: 'mini.gsb', domain_field: '.mini.gsb', for_domain: true, path: '/',
       name: 'k', value: 'v', expires_integer: ANCHOR + 100 }]
  end

  def mini_step
    [{ at: '100.25', url: 'http://mini.gsb/' }]
  end

  def test_equal_cost_tie_breaks_by_registration_order
    Dir.mktmpdir do |tmp|
      world = tiny_world(
        tmp, records: mini_records, steps: mini_step,
        truth_overrides: { [1, 'expires_at'] => '100.5' }
      )
      registry = registry_from_specs([
        { id: 'P-LATE-SEQ', cost: 3, entries: [{ record_no: 1, field: 'expires_at', value: '100.5' }], seq: 2 },
        { id: 'P-EARLY-SEQ', cost: 3, entries: [{ record_no: 1, field: 'expires_at', value: '100.5' }], seq: 1 },
      ])
      solution = GsbHandoff::Optimizer.new(world[:suite], registry,
                                           replay: world[:replay], primary_document: world[:document]).solve
      assert solution.feasible?
      assert_equal 3, solution.cost
      assert_equal ['P-EARLY-SEQ'], solution.selected_permits.map(&:id)
      assert_equal [3, [1]], solution.tie_key
    end
  end

  def test_cheaper_permit_wins_over_equal_priced_alternatives
    Dir.mktmpdir do |tmp|
      world = tiny_world(
        tmp, records: mini_records, steps: mini_step,
        truth_overrides: { [1, 'expires_at'] => '100.5' }
      )
      registry = registry_from_specs([
        { id: 'P-DEAR', cost: 5, entries: [{ record_no: 1, field: 'expires_at', value: '100.5' }] },
        { id: 'P-CHEAP', cost: 1, entries: [{ record_no: 1, field: 'expires_at', value: '100.5' }] },
      ])
      solution = GsbHandoff::Optimizer.new(world[:suite], registry,
                                           replay: world[:replay], primary_document: world[:document]).solve
      assert_equal ['P-CHEAP'], solution.selected_permits.map(&:id)
      assert_equal 1, solution.cost
    end
  end

  def test_overlapping_permits_must_agree_on_one_original_value
    Dir.mktmpdir do |tmp|
      world = tiny_world(
        tmp, records: mini_records, steps: mini_step,
        truth_overrides: { [1, 'expires_at'] => '100.5' }
      )
      correct = GsbHandoff::Permit.new(
        seq: 1, id: 'P-CORRECT', kind: 'single', cost: 1,
        entries: [GsbHandoff::PermitEntry.new(record_no: 1, field: 'expires_at', value: '100.5')]
      )
      conflicting = GsbHandoff::Permit.new(
        seq: 2, id: 'P-CONFLICT', kind: 'single', cost: 1,
        entries: [GsbHandoff::PermitEntry.new(record_no: 1, field: 'expires_at', value: '99.0')]
      )
      registry = GsbHandoff::PermissionRegistry.new([correct, conflicting])

      _by_slot, conflicts = registry.overlap_report([correct, conflicting])
      assert_equal 1, conflicts.size
      assert_includes conflicts.first.message, 'different values'

      solution = GsbHandoff::Optimizer.new(world[:suite], registry,
                                           replay: world[:replay], primary_document: world[:document]).solve
      assert solution.feasible?
      assert_equal ['P-CORRECT'], solution.selected_permits.map(&:id)
      assert_equal '100.5', solution.supplement.entries.first.value
    end
  end

  def test_batch_permit_is_adopted_as_a_whole_group
    Dir.mktmpdir do |tmp|
      records = [
        { domain: 'batch.gsb', domain_field: '.batch.gsb', for_domain: true, path: '/',
          name: 'k1', value: 'v1', expires_integer: ANCHOR + 100 },
        { domain: 'batch.gsb', domain_field: '.batch.gsb', for_domain: true, path: '/',
          name: 'k2', value: 'v2', expires_integer: ANCHOR + 999 },
      ]
      world = tiny_world(
        tmp, records: records, steps: [{ at: '100.25', url: 'http://batch.gsb/' }],
        truth_overrides: { [1, 'expires_at'] => '100.5', [2, 'expires_at'] => '999.0' }
      )
      registry = registry_from_specs([
        {
          id: 'P-BATCH-GROUP', kind: 'batch', cost: 2,
          entries: [
            { record_no: 1, field: 'expires_at', value: '100.5' },
            { record_no: 2, field: 'expires_at', value: '999.0' },
          ],
        },
        { id: 'P-SOLO-R1', kind: 'single', cost: 5,
          entries: [{ record_no: 1, field: 'expires_at', value: '100.5' }] },
      ])
      solution = GsbHandoff::Optimizer.new(world[:suite], registry,
                                           replay: world[:replay], primary_document: world[:document]).solve
      assert solution.feasible?
      assert_equal ['P-BATCH-GROUP'], solution.selected_permits.map(&:id)
      written_records = solution.supplement.entries.map(&:record_no).sort
      assert_equal [1, 2], written_records, 'batch group must be written in full, not only the needed member'
    end
  end

  def test_single_permit_validates_exactly_one_field
    assert_raises(ArgumentError) do
      GsbHandoff::PermitEntry.new(record_no: 1, field: 'value', value: 'x')
    end

    assert_raises(ArgumentError) do
      GsbHandoff::Permit.new(seq: 1, id: 'P-BAD', kind: 'single', cost: 1,
                             entries: [
                               GsbHandoff::PermitEntry.new(record_no: 1, field: 'created_at', value: '1'),
                               GsbHandoff::PermitEntry.new(record_no: 1, field: 'expires_at', value: '2'),
                             ])
    end
  end
end

class TestCliAcceptance < Test::Unit::TestCase
  include GsbHandoffTestSupport

  def capture_stdout
    original = $stdout
    $stdout = StringIO.new
    yield
  ensure
    $stdout = original
  end

  def test_verify_command_on_committed_fixture_exits_zero
    exit_code = nil
    capture_stdout do
      exit_code = GsbHandoff::Cli.run(['--root', FIXTURE_ROOT, 'verify'])
    end
    assert_equal 0, exit_code
    summary = JSON.parse(File.binread(File.join(FIXTURE_ROOT, 'out', 'verify-summary.json')))
    assert summary['ok']
    assert summary['checks'].all? { |c| c['passed'] }
  end

  def test_build_and_verify_from_scratch_in_tmpdir
    Dir.mktmpdir do |tmp|
      build_code = nil
      verify_code = nil
      capture_stdout do
        build_code = GsbHandoff::Cli.run(['--root', tmp, 'build'])
        verify_code = GsbHandoff::Cli.run(['--root', tmp, 'verify'])
      end
      assert_equal 0, build_code
      assert File.exist?(File.join(tmp, 'shifts.json'))
      assert File.exist?(File.join(tmp, 'permissions.json'))
      assert_equal 4005, File.binread(File.join(tmp, 'handoff', 'cookies.txt')).each_line.count
      assert_equal 0, verify_code
      summary = JSON.parse(File.binread(File.join(tmp, 'out', 'verify-summary.json')))
      assert summary['ok']
      diagnosis = JSON.parse(File.binread(File.join(tmp, 'out', 'diagnosis-P-A-EXP.json')))
      assert_equal 'S1-main-chain', diagnosis['first_failure_shift_id']
      assert_equal '103.25', diagnosis['first_failure']['at']
    end
  end
end
