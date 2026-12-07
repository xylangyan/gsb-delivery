# frozen_string_literal: true

require_relative "test_helper"

class VerifierTest < Minitest::Test
  def test_core_plan_seals_real_zip_and_reopens_with_exact_bytes
    wo = load_fixture("gsb1109-60178-core.json")
    plan = Dispatch::Planner.new(wo).exhaustive.plan
    path, dir = temp_zip_path("core.zip")
    begin
      seal = Dispatch::Verifier.seal(wo, plan.sequence, path)

      assert File.exist?(path)
      assert seal.bytes > 0
      assert seal.rows.all?(&:ok)
      assert_equal ["plan.tar.gz", "plan (1).tar.gz/receipt.txt", "plan (2).tar.gz"],
                   seal.reopened.map { |entry| entry[:name] }

      seal.receipt_checks.each do |check|
        assert check[:readable_at_signed_path], "receipt #{check[:item_id]} failed: #{check}"
      end

      b_entry = seal.reopened.find { |entry| entry[:name] == "plan (2).tar.gz" }
      assert_equal wo.item("B").body, b_entry[:body]
      a_entry = seal.reopened.find { |entry| entry[:name] == "plan.tar.gz" }
      assert_equal wo.item("A").body, a_entry[:body]
    ensure
      FileUtils.rm_rf(dir)
    end
  end

  def test_conflict_sequence_seals_archive_with_only_successful_entries
    wo = load_fixture("gsb1109-60178.json")
    path, dir = temp_zip_path("conflict.zip")
    begin
      seal = Dispatch::Verifier.seal(wo, %w[A C B D], path)
      d_row = seal.rows.find { |row| row.item_id == "D" }
      assert !d_row.ok
      assert_equal "ZipKit::PathSet::DirectoryClobbersFile", d_row.error_class

      # The failed D attempt wrote no entry; the archive reopens cleanly with A/B/C.
      names = seal.reopened.map { |entry| entry[:name] }
      assert_equal ["plan.tar.gz", "plan (1).tar.gz/receipt.txt", "plan (2).tar.gz"], names
    ensure
      FileUtils.rm_rf(dir)
    end
  end

  def test_identical_body_literal_probe_produces_two_distinct_entries_same_crc
    wo = load_fixture("literal_one_probe.json")
    plan = Dispatch::Planner.new(wo).exhaustive.plan
    path, dir = temp_zip_path("probe.zip")
    begin
      seal = Dispatch::Verifier.seal(wo, plan.sequence, path)
      assert seal.receipt_checks.all? { |check| check[:readable_at_signed_path] }
      entries = seal.reopened
      assert_equal ["plan (1).tar.gz", "plan (2).tar.gz"], entries.map { |entry| entry[:name] }
      assert_equal entries[0][:crc], entries[1][:crc]
      assert_equal entries[0][:body], entries[1][:body]
    ensure
      FileUtils.rm_rf(dir)
    end
  end

  def test_utf8_relative_name_and_empty_directory_round_trip
    wo = Dispatch::WorkOrder.new({
      "ticket" => "UTF8", "cost_mode" => "flat",
      "windows" => [{ "id" => "W", "label" => "w", "cost" => 1, "approval_index" => 0 }],
      "items" => [
        { "id" => "U", "approval_index" => 0, "requested" => "客户回执/签收说明.txt", "kind" => "file",
          "body" => "中文正文 UTF-8\n", "receipt" => "客户回执/签收说明.txt" },
        { "id" => "E", "approval_index" => 1, "requested" => "空目录/交付件", "kind" => "directory",
          "receipt" => "空目录/交付件" }
      ]
    })
    path, dir = temp_zip_path("utf8.zip")
    begin
      seal = Dispatch::Verifier.seal(wo, wo.item_ids, path)
      assert seal.receipt_checks.all? { |check| check[:readable_at_signed_path] },
             seal.receipt_checks.inspect
      utf8_entry = seal.reopened.find { |entry| entry[:name] == "客户回执/签收说明.txt" }
      refute_nil utf8_entry
      assert_equal "中文正文 UTF-8\n".b, utf8_entry[:body]
      dir_entry = seal.reopened.find { |entry| entry[:directory] }
      refute_nil dir_entry
      assert_equal "空目录/交付件/", dir_entry[:name]
    ensure
      FileUtils.rm_rf(dir)
    end
  end

  def test_real_zip_is_openable_by_zipkit_file_reader_too
    wo = load_fixture("gsb1109-60178-core.json")
    plan = Dispatch::Planner.new(wo).exhaustive.plan
    path, dir = temp_zip_path("zipkit-reader.zip")
    begin
      Dispatch::Verifier.seal(wo, plan.sequence, path)
      entries = File.open(path, "rb") { |io| ZipKit::FileReader.read_zip_structure(io: io) }
      names = entries.map { |entry| entry.filename.dup.force_encoding(Encoding::UTF_8) }
      assert_includes names, "plan (2).tar.gz"
    ensure
      FileUtils.rm_rf(dir)
    end
  end
end
