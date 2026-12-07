# frozen_string_literal: true

require_relative "test_helper"

class NameFamilyTest < Minitest::Test
  def test_probe_chain_matches_real_uniquify_on_narrative_paths
    cases = [
      ["plan.tar.gz", []],
      ["plan.tar.gz", ["plan.tar.gz"]],
      ["plan.tar.gz", ["plan.tar.gz", "plan (1).tar.gz"]],
      ["plan (1).tar.gz", ["plan (1).tar.gz"]],
      ["plan (1).tar.gz", ["plan (1).tar.gz", "plan (2).tar.gz"]],
      ["plan (1).tar.gz/receipt.txt", []],
      ["plan (1).tar.gz/receipt.txt", ["plan (1).tar.gz"]],
      ["plan (2).tar.gz/preview.txt", ["plan (2).tar.gz"]],
      ["invoice (1).txt", ["invoice (1).txt"]],
      ["a.b.plan.tar.gz", ["a.b.plan.tar.gz"]],
      ["README", ["README"]]
    ]

    cases.each do |path, occupied|
      set = ZipKit::PathSet.new
      occupied.each do |entry|
        set.instance_variable_get(:@known_files) << entry
      end
      expected = ZipKit::UniquifyFilename.call(path, set)

      chain = Dispatch::NameFamily.probe_chain(path, ->(candidate) { set.include?(candidate) })
      assert_equal expected, chain.last[:candidate],
                   "chain hit for #{path.inspect} with #{occupied.inspect}"
    end
  end

  def test_differential_random_occupancy_against_real_renamer
    names = ["plan.tar.gz", "plan (1).tar.gz", "report.txt", "data.tar.zip", "photo (3).jpg", "dir/plan.tar.gz"]
    200.times do |seed|
      occupied = names.sample(rand(0..names.size))
      set = ZipKit::PathSet.new
      occupied.each { |name| set.instance_variable_get(:@known_files) << name }
      path = names[seed % names.size]

      expected = ZipKit::UniquifyFilename.call(path, set)
      chain = Dispatch::NameFamily.probe_chain(path, ->(candidate) { set.include?(candidate) })
      assert_equal expected, chain.last[:candidate], "seed #{seed} path=#{path} occupied=#{occupied.inspect}"
    end
  end

  def test_literal_existing_counter_is_bumped_in_place_without_extra_segment
    chain = Dispatch::NameFamily.probe_chain("plan (1).tar.gz", ->(candidate) { candidate == "plan (1).tar.gz" })
    assert_equal "plan (2).tar.gz", chain.last[:candidate]
    assert chain.all? { |probe| probe[:candidate] !~ /\(1\) \(|\(\d+\) \(\d+\)/ }
  end

  def test_family_key_groups_base_and_numbered_segments
    assert_equal Dispatch::NameFamily.family_key("plan.tar.gz"),
                 Dispatch::NameFamily.family_key("plan (7).tar.gz")
    assert_equal "plan.tar.gz", Dispatch::NameFamily.base_path_for(Dispatch::NameFamily.family_key("plan (7).tar.gz"))
    assert_equal 3, Dispatch::NameFamily.trailing_counter("plan (3).tar.gz")
    assert_equal 0, Dispatch::NameFamily.trailing_counter("plan.tar.gz")
  end

  def test_ledger_compresses_consecutive_counters_into_runs
    ledger = Dispatch::FamilyLedger.new
    40.times do |index|
      path = index.zero? ? "dup.tar.gz" : format("dup (%d).tar.gz", index)
      ledger.record(path, format("D%02d", index), :file)
    end
    summary = ledger.summaries.first
    assert_equal "dup.tar.gz", summary.base_path
    assert_equal 1, summary.base_entries.size
    assert_equal 1, summary.segments.size
    segment = summary.segments.first
    assert_equal 1, segment.from
    assert_equal 39, segment.to
    assert_equal 39, segment.entries.size
    assert_equal "(1..39)", segment.rendered
  end
end
