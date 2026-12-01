# frozen_string_literal: true

require 'fugit'
require 'fugit/reconcile/cli'
require 'json'
require 'stringio'

class Probatio::Context

  def recon_scenario(name)

    path = File.expand_path(
      "../examples/reconcile/scenarios/#{name}.json", __dir__)
    Fugit::Reconcile.reconcile(File.read(path))
  end

  def recon_verdict(report, id)

    report.verdicts.find { |v| v.candidate.id == id }
  end

  def recon_query_iso(report, id)

    recon_verdict(report, id).query_table.map { |d| d[:iso] }
  end

  def recon_hash(h)

    Fugit::Reconcile.reconcile(h)
  end

  def recon_base_spec(segments, extra = {})

    base = {
      boundary: 'half_open',
      query: { start: '2026-08-01T00:00:00Z', end: '2026-12-01T00:00:00Z' },
      candidates: [
        { id: 'month_end', source: '0 0 L * *' },
        { id: 'last_monday', source: '0 0 * * 1#L' },
        { id: 'joint_or', source: '0 0 L * 1' },
        { id: 'joint_and', source: '0 0 L * 1&' }
      ],
      segments: []
    }
    base.merge(extra).merge(segments: segments)
  end

  def recon_scenario_path(name)

    File.expand_path(
      "../examples/reconcile/scenarios/#{name}.json", __dir__)
  end

  def recon_edge_report(policy)

    recon_hash({
      boundary: policy,
      query: { start: '2026-08-31T00:00:00Z', end: '2026-09-30T00:00:00Z' },
      candidates: [ { id: 'month_end', source: '0 0 L * *' } ],
      segments: [
        { id: 'context', kind: 'partial',
          start: '2026-08-01T00:00:00Z', end: '2026-12-01T00:00:00Z',
          moments: [] }
      ]
    })
  end
end

group Fugit::Reconcile do

  group 'UTC fixed replay' do

    test 'timezone-less candidates are replayed in UTC midnight instants' do

      candidate = Fugit::Reconcile::Candidate.new(0, '0 0 L * *')

      assert_equal 'UTC', candidate.cron.timezone.name
      assert_true candidate.utc_pinned

      lo = Fugit::Reconcile::TimeUtil.parse('2026-08-01T00:00:00Z')
      hi = Fugit::Reconcile::TimeUtil.parse('2026-12-01T00:00:00Z')
      times = candidate.occurrences(lo, hi, 'half_open')
        .map { |t| Fugit::Reconcile::TimeUtil.iso(t) }

      assert_equal [
        '2026-08-31T00:00:00Z',
        '2026-09-30T00:00:00Z',
        '2026-10-31T00:00:00Z',
        '2026-11-30T00:00:00Z'
      ], times
    end

    test 'the four sample candidates reproduce the two-three month native table' do

      report = recon_scenario('stage-b-complete-sep')

      assert_equal [
        '2026-08-31T00:00:00Z', '2026-09-30T00:00:00Z',
        '2026-10-31T00:00:00Z', '2026-11-30T00:00:00Z'
      ], recon_query_iso(report, 'month_end')

      assert_equal [
        '2026-08-31T00:00:00Z', '2026-09-28T00:00:00Z',
        '2026-10-26T00:00:00Z', '2026-11-30T00:00:00Z'
      ], recon_query_iso(report, 'last_monday')

      assert_equal [
        '2026-08-31T00:00:00Z', '2026-11-30T00:00:00Z'
      ], recon_query_iso(report, 'joint_and')

      or_times = recon_query_iso(report, 'joint_or')
      assert_include '2026-09-28T00:00:00Z', or_times
      assert_include '2026-09-30T00:00:00Z', or_times
      assert_equal or_times.size, or_times.uniq.size
    end

    test 'dual date restrictions produce one window with both conditions tagged' do

      report = recon_scenario('stage-b-complete-sep')
      and_verdict = recon_verdict(report, 'joint_and')

      assert_equal 2, and_verdict.query_table.size
      and_verdict.query_table.each do |d|
        assert_equal %w[ dom dow ], d[:conditions][:matched_conditions]
        assert_true d[:conditions][:dom_hit]
        assert_true d[:conditions][:dow_hit]
        assert_true d[:conditions][:day_and]
        assert_true d[:month_end]
        assert_true d[:last_weekday_of_month]
      end

      or_sep28 = recon_verdict(report, 'joint_or').query_table
        .find { |d| d[:iso] == '2026-09-28T00:00:00Z' }
      assert_equal %w[ dow ], or_sep28[:conditions][:matched_conditions]

      or_sep30 = recon_verdict(report, 'joint_or').query_table
        .find { |d| d[:iso] == '2026-09-30T00:00:00Z' }
      assert_equal %w[ dom ], or_sep30[:conditions][:matched_conditions]

      or_aug31 = recon_verdict(report, 'joint_or').query_table
        .find { |d| d[:iso] == '2026-08-31T00:00:00Z' }
      assert_equal %w[ dom dow ], or_aug31[:conditions][:matched_conditions]
    end

    test 'ordinary fugit cron parsing keeps working alongside the entry' do

      cron = Fugit::Cron.do_parse('30 4 1,15 * 5')
      assert_equal '30 4 1,15 * 5', cron.to_cron_s

      utc_cron = Fugit::Cron.parse('0 0 L * * UTC')
      at = utc_cron.next_time(
        Fugit::Reconcile::TimeUtil.parse('2026-09-01T00:00:00Z'))
      assert_equal '2026-09-30T00:00:00Z',
        Fugit::Reconcile::TimeUtil.iso(at)
    end
  end

  group 'partial and complete segment semantics' do

    test 'stage A keeps the over-sending OR rule when the different-day month is partial' do

      report = recon_scenario('stage-a-partial')

      assert_equal %w[ month_end joint_or ],
        report.survivors.map { |v| v.candidate.id }

      lm = recon_verdict(report, 'last_monday')
      assert_false lm.survives?
      assert_equal 'under_sent', lm.evidence[:direction]
      assert_equal '2026-09-30T00:00:00Z', lm.evidence[:moment]
      assert_equal 'sep-diff-partial', lm.evidence[:segment_id]

      ja = recon_verdict(report, 'joint_and')
      assert_false ja.survives?
      assert_equal 'under_sent', ja.evidence[:direction]
      assert_equal '2026-09-30T00:00:00Z', ja.evidence[:moment]

      jo = recon_verdict(report, 'joint_or')
      assert_true jo.survives?
      sep_check = jo.segment_checks.find { |c| c[:segment_id] == 'sep-diff-partial' }
      assert_equal 4, sep_check[:unproven_predicted].size
    end

    test 'stage B complete different-day receipt excludes OR via the extra last-Monday window' do

      report = recon_scenario('stage-b-complete-sep')

      assert_equal %w[ month_end ],
        report.survivors.map { |v| v.candidate.id }

      jo = recon_verdict(report, 'joint_or')
      assert_false jo.survives?
      assert_equal 'over_sent', jo.evidence[:direction]

      sep_check = jo.segment_checks.find { |c| c[:segment_id] == 'sep-diff-complete' }
      over_moments = sep_check[:over_sent].map { |d| d[:iso] }
      assert_include '2026-09-28T00:00:00Z', over_moments
      sep28 = sep_check[:over_sent].find { |d| d[:iso] == '2026-09-28T00:00:00Z' }
      assert_equal %w[ dow ], sep28[:conditions][:matched_conditions]

      lm = recon_verdict(report, 'last_monday')
      assert_equal 'under_sent', lm.evidence[:direction]
      assert_equal '2026-09-30T00:00:00Z', lm.evidence[:moment]
      lm_sep = lm.segment_checks.find { |c| c[:segment_id] == 'sep-diff-complete' }
      assert_include '2026-09-28T00:00:00Z',
        lm_sep[:over_sent].map { |d| d[:iso] }

      ja = recon_verdict(report, 'joint_and')
      assert_false ja.survives?
      assert_equal '2026-09-30T00:00:00Z', ja.evidence[:moment]
    end

    test 'a partial segment never treats unlisted replayed windows as over-send' do

      spec = recon_base_spec([
        { id: 'sep-mondays', kind: 'partial',
          start: '2026-09-01T00:00:00Z', end: '2026-10-01T00:00:00Z',
          moments: [ '2026-09-28T00:00:00Z' ] }
      ], candidates: [ { id: 'every_monday', source: '0 0 * * 1' } ])

      report = recon_hash(spec)
      v = recon_verdict(report, 'every_monday')
      assert_true v.survives?
      check = v.segment_checks.first
      assert_equal 3, check[:unproven_predicted].size
      assert_nil check[:under_sent]
      assert_nil check[:over_sent]
    end

    test 'a complete segment demands exact set equality and reports both directions' do

      spec = recon_base_spec([
        { id: 'sep-full', kind: 'complete',
          start: '2026-09-01T00:00:00Z', end: '2026-10-01T00:00:00Z',
          moments: [ '2026-09-30T00:00:00Z' ] }
      ], candidates: [
        { id: 'last_monday', source: '0 0 * * 1#L' },
        { id: 'month_end', source: '0 0 L * *' }
      ])

      report = recon_hash(spec)

      lm = recon_verdict(report, 'last_monday')
      assert_false lm.survives?
      assert_equal 'under_sent', lm.evidence[:direction]
      assert_equal '2026-09-30T00:00:00Z', lm.evidence[:moment]

      me = recon_verdict(report, 'month_end')
      assert_true me.survives?
    end

    test 'an invalid candidate is reported as invalid without aborting the audit' do

      spec = recon_base_spec([
        { id: 'aug', kind: 'partial',
          start: '2026-08-01T00:00:00Z', end: '2026-09-01T00:00:00Z',
          moments: [ '2026-08-31T00:00:00Z' ] }
      ], candidates: [
        { id: 'bad', source: 'not a cron at all' },
        { id: 'month_end', source: '0 0 L * *' }
      ])

      report = recon_hash(spec)
      bad = recon_verdict(report, 'bad')
      assert_false bad.valid?
      assert_equal 'invalid', bad.to_h[:status]
      assert_true recon_verdict(report, 'month_end').survives?

      json = JSON.parse(report.to_json)
      assert_equal 'fugit-reconcile/1', json['schema']
      assert_equal 2, json['candidates'].size
    end

    test 'malformed specs raise SpecError with a readable message' do

      assert_error(
        lambda {
          recon_hash(query: { start: '2026-08-01T00:00:00Z',
                              end: '2026-12-01T00:00:00Z' },
                     candidates: [], segments: [])
        },
        Fugit::Reconcile::SpecError, /at least one candidate/)

      assert_error(
        lambda {
          recon_hash(recon_base_spec([
            { id: 'x', kind: 'weird',
              start: '2026-08-01T00:00:00Z', end: '2026-09-01T00:00:00Z',
              moments: [] }
          ]))
        },
        Fugit::Reconcile::SpecError, /unknown kind/)

      assert_error(
        lambda {
          recon_hash(recon_base_spec([
            { id: 'x', kind: 'partial',
              start: '2026-09-01T00:00:00Z', end: '2026-08-01T00:00:00Z',
              moments: [] }
          ]))
        },
        Fugit::Reconcile::SpecError, /start must be before end/)
    end
  end

  group 'supplement window tie-break' do

    test 'december supplement names the earliest distinguishing moment and rule pairs' do

      report = recon_scenario('tie-dec-distinguish')

      assert_equal %w[ month_end last_monday joint_and ],
        report.survivors.map { |v| v.candidate.id }

      analysis = report.supplement_analyses.first
      assert_false analysis.agreement
      ed = analysis.earliest
      assert_equal '2026-12-28T00:00:00Z', ed[:moment]
      assert_equal [ 'last_monday' ], ed[:firing].map { |f| f[:id] }
      assert_equal %w[ month_end joint_and ],
        ed[:not_firing].map { |f| f[:id] }
      assert_true ed[:rule_pairs].include?(
        [ '0 0 * * 1#L', '0 0 L * *' ])
      assert_true ed[:rule_pairs].include?(
        [ '0 0 * * 1#L', '0 0 L * 1&' ])
    end

    test 'may 2027 supplement agrees and emits common plaintext with originals retained' do

      report = recon_scenario('tie-may-agree')

      analysis = report.supplement_analyses.first
      assert_true analysis.agreement
      assert_equal [ '2027-05-31T00:00:00Z' ], analysis.common_occurrences
      assert_true analysis.plaintext.include?('2027-05-31T00:00:00Z')
      assert_true analysis.plaintext.include?('0 0 L * *')
      assert_true analysis.plaintext.include?('0 0 * * 1#L')
      assert_true analysis.plaintext.include?('0 0 L * 1&')
      assert_true analysis.plaintext.include?('共同')
    end

    test 'supplement analysis also works from a raw hash spec' do

      spec = recon_base_spec([
        { id: 'aug', kind: 'complete',
          start: '2026-08-01T00:00:00Z', end: '2026-09-01T00:00:00Z',
          moments: [ '2026-08-31T00:00:00Z' ] },
        { id: 'nov', kind: 'complete',
          start: '2026-11-01T00:00:00Z', end: '2026-12-01T00:00:00Z',
          moments: [ '2026-11-30T00:00:00Z' ] }
      ], supplement: { start: '2026-12-01T00:00:00Z', end: '2027-01-01T00:00:00Z' })

      report = recon_hash(spec)
      ed = report.supplement_analyses.first.earliest
      assert_equal '2026-12-28T00:00:00Z', ed[:moment]
    end
  end

  group 'boundary conventions' do

    test 'half_open counts a start-edge occurrence and excludes an end-edge one' do

      report = recon_edge_report('half_open')
      assert_equal [ '2026-08-31T00:00:00Z' ], recon_query_iso(report, 'month_end')

      start_edge = report.boundary_audit.find { |e| e[:edge] == 'start' && e[:window_id] == '__query__' }
      end_edge = report.boundary_audit.find { |e| e[:edge] == 'end' && e[:window_id] == '__query__' }
      assert_include 'month_end', start_edge[:candidates_firing_at_edge]
      assert_include 'month_end', end_edge[:candidates_firing_at_edge]
      assert_true start_edge[:counted][:half_open]
      assert_false end_edge[:counted][:half_open]
    end

    test 'inclusive_end counts both boundary occurrences' do

      report = recon_edge_report('inclusive_end')
      assert_equal [
        '2026-08-31T00:00:00Z', '2026-09-30T00:00:00Z'
      ], recon_query_iso(report, 'month_end')
    end

    test 'fugit_native parity skips the exact start and strictly excludes the end' do

      report = recon_edge_report('fugit_native')
      assert_empty recon_query_iso(report, 'month_end')

      start_edge = report.boundary_audit.find { |e| e[:edge] == 'start' && e[:window_id] == '__query__' }
      assert_false start_edge[:counted][:fugit_native]
    end

    test 'a segment moment exactly at the start is matched under half_open' do

      spec = recon_base_spec([
        { id: 'start-edge', kind: 'partial',
          start: '2026-08-31T00:00:00Z', end: '2026-09-01T00:00:00Z',
          moments: [ '2026-08-31T00:00:00Z' ] }
      ])

      report = recon_hash(spec)
      assert_true recon_verdict(report, 'month_end').survives?
    end

    test 'a complete segment ending exactly on a trigger excludes it under half_open but not inclusive_end' do

      segment = { id: 'end-edge', kind: 'complete',
                  start: '2026-09-01T00:00:00Z', end: '2026-09-30T00:00:00Z',
                  moments: [ '2026-09-30T00:00:00Z' ] }

      half = recon_hash(recon_base_spec([ segment ]))
      assert_false recon_verdict(half, 'month_end').survives?
      assert_equal 'under_sent', recon_verdict(half, 'month_end').evidence[:direction]

      inclusive = recon_hash(recon_base_spec([ segment ], boundary: 'inclusive_end'))
      assert_true recon_verdict(inclusive, 'month_end').survives?
    end

    test 'the shipped boundary scenario reports the aligned edges with firing candidates' do

      report = recon_scenario('boundary-edges')
      query_start = report.boundary_audit.find do |e|
        e[:window_id] == '__query__' && e[:edge] == 'start'
      end
      query_end = report.boundary_audit.find do |e|
        e[:window_id] == '__query__' && e[:edge] == 'end'
      end
      assert_equal '2026-08-31T00:00:00Z', query_start[:instant]
      assert_equal %w[ month_end last_monday ], query_start[:candidates_firing_at_edge]
      assert_equal '2026-09-30T00:00:00Z', query_end[:instant]
      assert_equal [ 'month_end' ], query_end[:candidates_firing_at_edge]
    end
  end

  group 'cli entry' do

    test 'cli prints json report for a scenario file' do

      out = StringIO.new
      err = StringIO.new
      status = Fugit::Reconcile::CLI.run(
        [ recon_scenario_path('stage-b-complete-sep'), '--json' ], out, err)

      assert_equal 0, status
      assert_empty err.string
      parsed = JSON.parse(out.string)
      assert_equal [ 'month_end' ],
        parsed['surviving_configs'].map { |c| c['id'] }
    end

    test 'cli prints the chinese text report with the conclusion' do

      out = StringIO.new
      err = StringIO.new
      status = Fugit::Reconcile::CLI.run(
        [ recon_scenario_path('tie-may-agree'), '--text' ], out, err)

      assert_equal 0, status
      text = out.string
      assert_true text.include?('Fugit 本地核账报告')
      assert_true text.include?('2027-05-31T00:00:00Z')
      assert_true text.include?('0 0 L * 1&')
    end

    test 'cli reports a missing spec file with a nonzero exit' do

      out = StringIO.new
      err = StringIO.new
      status = Fugit::Reconcile::CLI.run(
        [ recon_scenario_path('does-not-exist.json'), '--json' ],
        out, err)

      assert_include [ 1, 2 ], status
      assert_false err.string.empty?
    end
  end
end
