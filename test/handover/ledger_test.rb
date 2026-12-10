# frozen_string_literal: true

require_relative 'helper'
require 'tmpdir'

class LedgerTest < Minitest::Test
  include HandoverFixture

  def with_ledger
    Dir.mktmpdir do |dir|
      path = File.join(dir, 'ledger.jsonl')
      yield Ridgepole::Handover::Ledger.new(path)
    end
  end

  def test_append_chains_records
    with_ledger do |ledger|
      ledger.append('night' => '2026-12-07', 'status' => 'idle')
      ledger.append('night' => '2026-12-14', 'status' => 'conflict')

      assert_equal 2, ledger.records.size
      assert_equal Ridgepole::Handover::Ledger::GENESIS, ledger.records.first['prev_hash']
      assert_equal ledger.records.first['hash'], ledger.records.last['prev_hash']
      assert ledger.verify!
    end
  end

  def test_tampered_record_breaks_verification
    with_ledger do |ledger|
      ledger.append('night' => '2026-12-07', 'status' => 'idle')
      lines = File.readlines(ledger.path)
      lines[0] = lines[0].sub('idle', 'accepted')
      File.write(ledger.path, lines.join)

      assert_raises(Ridgepole::Handover::Error) { ledger.verify! }
    end
  end

  def test_records_are_append_only
    with_ledger do |ledger|
      ledger.append('night' => '2026-12-07', 'status' => 'idle')
      before = File.read(ledger.path)
      ledger.append('night' => '2026-12-14', 'status' => 'idle')
      after = File.read(ledger.path)

      assert(after.start_with?(before))
    end
  end
end
