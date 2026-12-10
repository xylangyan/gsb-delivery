# frozen_string_literal: true

require 'spec_helper'
require 'rsolr/intake'
require 'tmpdir'
require 'json'
require 'stringio'

RSpec.describe RSolr::Intake::Desk, 'versioned ledger and replay' do
  SPEC_PATH = File.expand_path('../../data/intake_batch_62439.json', __dir__)

  let(:spec) { RSolr::Intake::BatchSpec.load(SPEC_PATH) }
  let(:planner) { RSolr::Intake::Planner.new(spec) }
  let(:desk) { RSolr::Intake::Desk.new(spec) }

  def run_version(version_id, profile_id, result)
    desk.register_version(version_id, spec.profile(profile_id), result.assignment)
    result.ticket_plans.map { |plan| desk.submit(plan.ticket, version_id, plan.route) }
  end

  it 'issues real receipts that reconstruct every original value, count and order' do
    original = planner.plan('original')
    receipts = run_version('v1', 'original', original)

    expect(receipts.size).to eq(6)
    receipts.each do |receipt|
      expect(receipt.round_trip_ok).to be(true)
      expect(receipt.to_h['reconstruction']['merged_pairs']).to eq(spec.ticket(receipt.ticket_id).pairs)
    end

    by_id = receipts.to_h { |receipt| [receipt.ticket_id, receipt] }
    expect(by_id['T-001'].status).to eq('accepted')
    expect(by_id['T-003'].status).to eq('rejected')
    expect(by_id['T-004'].status).to eq('rejected')
    t006 = by_id['T-006'].to_h['reconstruction']['key_counts']
    expect(t006).to eq('kw' => 1, 'cat' => 1, 'tag' => 3)
  end

  it 'keeps repeated identical fetches on the same version on the original receipt without resending' do
    expanded = planner.plan('expanded')
    receipts = run_version('v2', 'expanded', expanded)
    accepted_ticket = receipts.find { |receipt| receipt.ticket_id == 'T-002' }

    sends_before = desk.send_count
    repeats = desk.repeat_fetch('T-002', 'v2', 10)

    expect(repeats.size).to eq(10)
    expect(repeats.all? { |receipt| receipt.receipt_id == accepted_ticket.receipt_id }).to be(true)
    expect(repeats.all?(&:replayed?)).to be(true)
    expect(desk.send_count).to eq(sends_before)
    expect(desk.replay_count).to eq(10)
  end

  it 'preserves a rejected result on repeat and still reconciles across versions' do
    original = planner.plan('original')
    v1 = run_version('v1', 'original', original)
    rejected = v1.find { |receipt| receipt.ticket_id == 'T-003' }

    repeats = desk.repeat_fetch('T-003', 'v1', 3)
    expect(repeats.first.status).to eq('rejected')
    expect(repeats.map(&:receipt_id).uniq).to eq([rejected.receipt_id])

    expanded = planner.plan('expanded')
    run_version('v2', 'expanded', expanded)

    trail = desk.reconcile('T-003')
    expect(trail.map(&:version_id)).to eq(%w[v1 v2])
    expect(trail.map(&:status)).to eq(%w[rejected accepted])
    expect(desk.ledger.receipt(rejected.receipt_id)).to eq(rejected)
  end

  it 'runs the canonical Runner and writes a complete artifact bundle' do
    bundle = RSolr::Intake::Runner.new(spec).call

    expect(bundle[:answer][:original_capacity][:submittable_common_batch]).to be(false)
    expect(bundle[:answer][:original_capacity][:minimum_required_cost]).to eq(68)
    expect(bundle[:answer][:expanded_capacity][:minimum_cost]).to eq(30)
    expect(bundle[:runs][:expanded][:receipts].all? { |receipt| receipt['status'] == 'accepted' }).to be(true)
    expect(bundle[:transport_counters][:unique_transmission_sends]).to eq(12)
    expect(bundle[:transport_counters][:replay_hits]).to eq(13)

    Dir.mktmpdir do |tmpdir|
      written = RSolr::Intake::Report.new(bundle, tmpdir).write!
      expect(File.file?(File.join(tmpdir, 'answer.json'))).to be(true)
      expect(File.file?(File.join(tmpdir, 'RECEIPTS.md'))).to be(true)
      expect(File.file?(File.join(tmpdir, 'receipts_expanded', 'T-003.json'))).to be(true)
      answer = JSON.parse(File.read(File.join(tmpdir, 'answer.json')))
      expect(answer['expanded_capacity']['all_tickets_accepted']).to be(true)
      expect(written.size).to be >= 9
    end
  end

  it 'CLI run produces the receipt artifacts and exits successfully' do
    Dir.mktmpdir do |tmpdir|
      stdout = StringIO.new
      original_stdout = $stdout
      $stdout = stdout
      begin
        exit_code = RSolr::Intake::CLI.start(['run', '--spec', SPEC_PATH, '--out', tmpdir])
      ensure
        $stdout = original_stdout
      end
      expect(exit_code).to eq(0)
      expect(stdout.string).to include('minimum_cost=30')
      expect(JSON.parse(File.read(File.join(tmpdir, 'answer.json')))['budget']).to eq(60)
    end
  end
end
