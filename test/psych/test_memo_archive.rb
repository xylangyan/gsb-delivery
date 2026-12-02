# frozen_string_literal: true

require_relative 'helper'

module Psych
  class TestMemoArchive < TestCase
    LITERAL = Nodes::Scalar::LITERAL
    DOUBLE_QUOTED = Nodes::Scalar::DOUBLE_QUOTED

    def setup
      super
      @memo_text = "   首行带前导空格\n第二行读数 12.8\n第三行备注完毕\n"
      @data = {
        "station" => "取样站 A-07",
        "flag" => "yes",
        "code" => "123",
        "state" => "off",
        "shallow" => @memo_text,
        "batch" => {
          "seq" => "1.5",
          "deep" => { "memo" => @memo_text },
          "cr_memo" => "回车备注首行\r\n第二行含\r收尾",
          "tail_memo" => "尾备注标题\n正文一行\n\n\n"
        },
        "items" => [
          { "note" => "数组内备注\n第二行\n" },
          "yes"
        ]
      }
      @shallow_path = ["shallow"]
      @deep_path = ["batch", "deep", "memo"]
      @cr_path = ["batch", "cr_memo"]
      @tail_path = ["batch", "tail_memo"]
      @array_path = ["items", 0, "note"]
      @paths = [@shallow_path, @deep_path, @cr_path, @tail_path, @array_path]
      @notes = [
        MemoArchive::Note.new(@shallow_path, score: 10),
        MemoArchive::Note.new(@deep_path, score: 10),
        MemoArchive::Note.new(@cr_path, score: 20),
        MemoArchive::Note.new(@tail_path, score: 15),
        MemoArchive::Note.new(@array_path, score: 5)
      ]
      @note_index = @notes.each_with_index.to_h { |note, index| [note.path, index] }
      @plain_safe = MemoArchive.send(:plain_safe_paths, @data, @note_index)
    end

    def render(choices)
      MemoArchive.send(:render, @data, @notes, @note_index, choices, @plain_safe)
    end

    def all_strings(value, path = [], output = {})
      case value
      when Hash
        value.each { |key, child| all_strings(child, path + [key], output) }
      when Array
        value.each_with_index { |child, index| all_strings(child, path + [index], output) }
      when String
        output[path] = value
      end
      output
    end

    def actual_style_at(yaml, path)
      MemoArchive.dig_node(Psych.parse(yaml), path).style
    end

    def archive_with(notes, byte_limit = 10_000)
      MemoArchive.archive(@data, notes: notes, byte_limit: byte_limit)
    end

    def test_every_combination_round_trips_character_for_character
      originals = all_strings(@data)
      (0...(1 << @notes.size)).each do |mask|
        choices = @notes.each_index.map { |index| mask[index].zero? ? DOUBLE_QUOTED : LITERAL }
        result = render(choices)
        refute_nil result, "mask #{mask.to_s(2)} must render"
        assert_equal Encoding::UTF_8, result.yaml.encoding
        reloaded = Psych.safe_load(result.yaml)
        originals.each do |path, string|
          assert_equal string, MemoArchive.dig_value(reloaded, path),
                       "mask #{mask.to_s(2)} changed #{path.inspect}: #{MemoArchive.dig_value(reloaded, path).inspect}"
        end
      end
    end

    def test_boolean_and_number_looking_strings_stay_strings
      result = render(Array.new(@notes.size, DOUBLE_QUOTED))
      reloaded = Psych.safe_load(result.yaml)
      assert_equal "yes", reloaded["flag"]
      assert_equal "123", reloaded["code"]
      assert_equal "off", reloaded["state"]
      assert_equal "1.5", reloaded["batch"]["seq"]
      assert_equal "yes", reloaded["items"][1]
      assert_instance_of String, reloaded["flag"]
      assert_instance_of String, reloaded["code"]
      assert_equal DOUBLE_QUOTED, actual_style_at(result.yaml, ["flag"])
      assert_equal DOUBLE_QUOTED, actual_style_at(result.yaml, ["batch", "seq"])
    end

    def test_literal_requests_are_verified_on_emitted_nodes_not_requests
      result = render(Array.new(@notes.size, LITERAL))

      assert_equal LITERAL, result.actual_styles[@shallow_path]
      assert_equal LITERAL, result.actual_styles[@deep_path]
      assert_equal DOUBLE_QUOTED, result.actual_styles[@cr_path]
      assert_equal LITERAL, result.actual_styles[@tail_path]
      assert_equal LITERAL, result.actual_styles[@array_path]

      assert_include result.yaml, "shallow: |2\n"
      assert_include result.yaml, "memo: |2\n"
      assert_include result.yaml, "tail_memo: |+\n"
      assert_include result.yaml, "note: |\n"
      assert_include result.yaml, '"回车备注首行\r\n第二行含\r收尾"'
      assert_equal [@shallow_path, @deep_path, @tail_path, @array_path].sort, result.literal_paths.sort
      assert_equal [@cr_path], result.double_quoted_paths
      assert_equal 10 + 10 + 15 + 5, result.score
    end

    def test_same_memo_at_two_depths_shows_indentation_cost
      shallow_only = render([LITERAL, DOUBLE_QUOTED, DOUBLE_QUOTED, DOUBLE_QUOTED, DOUBLE_QUOTED])
      deep_only = render([DOUBLE_QUOTED, LITERAL, DOUBLE_QUOTED, DOUBLE_QUOTED, DOUBLE_QUOTED])
      assert_operator deep_only.bytesize, :>, shallow_only.bytesize
      assert_equal shallow_only.yaml.bytesize, shallow_only.bytesize
      assert_equal @memo_text, Psych.safe_load(shallow_only.yaml)["shallow"]
      assert_equal @memo_text, Psych.safe_load(deep_only.yaml)["batch"]["deep"]["memo"]
    end

    def exhaustive(notes)
      note_index = notes.each_with_index.to_h { |note, index| [note.path, index] }
      plain_safe = MemoArchive.send(:plain_safe_paths, @data, note_index)
      (0...(1 << notes.size)).map do |mask|
        choices = notes.each_index.map { |index| mask[index].zero? ? DOUBLE_QUOTED : LITERAL }
        MemoArchive.send(:render, @data, notes, note_index, choices, plain_safe)
      end
    end

    def test_limits_defined_from_real_archive_output_lengths
      @paths.each do |path|
        next if path == @cr_path

        note = MemoArchive::Note.new(path, score: 10, required_literal: true)
        produced = archive_with([note])
        exact = archive_with([note], produced.bytesize)
        assert_equal LITERAL, exact.actual_styles[path]
        assert_equal produced.bytesize, exact.bytesize

        assert_raise(MemoArchive::ImpossibleArchive) do
          archive_with([note], produced.bytesize - 1)
        end
      end

      joint = @paths.reject { |path| path == @cr_path }.map { |path| MemoArchive::Note.new(path, score: 10, required_literal: true) }
      joint_candidates = exhaustive(joint).select { |result| result.literal_paths.sort == joint.map(&:path).sort }
      joint_size = joint_candidates.map(&:bytesize).min

      overflow = assert_raise(MemoArchive::ImpossibleArchive) do
        archive_with(joint, joint_size - 1)
      end
      assert_equal :byte_limit, overflow.reasons.first[:kind]
      assert_include overflow.reasons.first[:message], (joint_size - 1).to_s

      fits = archive_with(joint, joint_size)
      assert_equal joint_size, fits.bytesize
      assert_equal joint.map(&:path).sort, fits.literal_paths.sort
    end

    def test_archive_maximises_score_under_the_budget
      candidates = exhaustive(@notes)
      chosen = candidates.min_by(&:bytesize).bytesize.succ
      expected = candidates.select { |result| result.bytesize <= chosen }.max_by(&:score)

      result = MemoArchive.archive(@data, notes: @notes, byte_limit: chosen)
      assert_operator result.bytesize, :<=, chosen
      assert_equal expected.score, result.score
      assert_equal expected.literal_paths.sort, result.literal_paths.sort
      assert_equal @data, Psych.safe_load(result.yaml)
    end

    def test_tie_break_follows_declared_path_order
      shallow_note = MemoArchive::Note.new(@shallow_path, score: 10)
      deep_note = MemoArchive::Note.new(@deep_path, score: 10)
      shallow_size = archive_with([shallow_note]).bytesize
      deep_size = archive_with([deep_note]).bytesize
      assert_operator deep_size, :>, shallow_size
      both_size = archive_with([shallow_note, deep_note]).bytesize
      assert_operator both_size, :>, deep_size

      ordered = archive_with([shallow_note, deep_note], deep_size)
      assert_equal [@shallow_path], ordered.literal_paths
      assert_equal 10, ordered.score

      reversed = archive_with([deep_note, shallow_note], deep_size)
      assert_equal [@deep_path], reversed.literal_paths
      assert_equal 10, reversed.score

      together = archive_with([shallow_note, deep_note], both_size)
      assert_equal [@shallow_path, @deep_path].sort, together.literal_paths.sort
      assert_equal 20, together.score
    end

    def test_required_literal_with_carriage_returns_is_rejected_without_output
      required = [MemoArchive::Note.new(@cr_path, score: 20, required_literal: true)]
      error = assert_raise(MemoArchive::ImpossibleArchive) do
        archive_with(required)
      end
      assert_equal 1, error.reasons.size
      reason = error.reasons.first
      assert_equal @cr_path, reason[:path]
      assert_equal :carriage_return, reason[:kind]
      assert_include reason[:message], "回车"
      assert_include reason[:message], @cr_path.inspect
    end

    def test_carriage_return_memo_can_still_archive_as_double_quoted
      result = archive_with([MemoArchive::Note.new(@cr_path, score: 20)])
      assert_equal DOUBLE_QUOTED, result.actual_styles[@cr_path]
      assert_equal 0, result.score
      reloaded = Psych.safe_load(result.yaml)
      assert_equal @data["batch"]["cr_memo"], reloaded["batch"]["cr_memo"]
      assert_equal @data, reloaded
    end

    def test_three_trailing_newlines_are_kept_in_a_literal_block
      required = [MemoArchive::Note.new(@tail_path, score: 15, required_literal: true)]
      result = archive_with(required)
      assert_equal LITERAL, result.actual_styles[@tail_path]
      assert_include result.yaml, "tail_memo: |+\n"
      reloaded = Psych.safe_load(result.yaml)
      assert_equal "尾备注标题\n正文一行\n\n\n", reloaded["batch"]["tail_memo"]
      assert_equal @data, reloaded
    end

    def test_byte_limit_below_baseline_fails_cleanly
      baseline_size = render(Array.new(@notes.size, DOUBLE_QUOTED)).bytesize
      error = assert_raise(MemoArchive::ImpossibleArchive) do
        MemoArchive.archive(@data, notes: @notes, byte_limit: baseline_size - 1)
      end
      assert_equal :byte_limit, error.reasons.first[:kind]
      assert_include error.reasons.first[:message], baseline_size.to_s
    end

    def test_receipt_reports_real_bytes_and_styles
      result = archive_with(@notes)
      assert_equal result.yaml.bytesize, result.bytesize
      assert_kind_of Hash, result.actual_styles
      assert_kind_of Hash, result.requested_styles
      @notes.each do |note|
        assert_include [LITERAL, DOUBLE_QUOTED], result.actual_styles[note.path]
      end
      assert result.literal?(@shallow_path)
      refute result.literal?(@cr_path)
      assert_equal @data, Psych.safe_load(result.yaml)
    end

    def test_rejects_paths_that_do_not_reach_string_leaves
      error = assert_raise(ArgumentError) do
        MemoArchive.archive(@data, notes: [MemoArchive::Note.new(["batch"], score: 1)], byte_limit: 10_000)
      end
      assert_include error.message, "String leaf"
    end

    def test_dump_usage_is_unchanged
      dumped = Psych.dump(["yes", 123, true, nil])
      assert_equal ["yes", 123, true, nil], Psych.safe_load(dumped)
      assert_include Psych.dump(@data), "shallow:"
    end

    def test_input_must_be_utf8_transcodable
      data = @data.dup
      data["bad"] = "\xff".dup.force_encoding(Encoding::UTF_8)
      assert_raise(ArgumentError) do
        MemoArchive.archive(data, notes: @notes, byte_limit: 10_000)
      end
    end

    def test_other_required_literal_blockers_are_explained
      {
        ["empty"] => ["", :empty],
        ["nul"] => ["a\x00b", :control_character],
        ["trailing"] => ["行尾有空格  \n下一行", :trailing_whitespace]
      }.each do |path, (string, kind)|
        data = @data.merge(path.first => string)
        error = assert_raise(MemoArchive::ImpossibleArchive) do
          MemoArchive.archive(data, notes: [MemoArchive::Note.new(path, score: 1, required_literal: true)], byte_limit: 10_000)
        end
        assert_equal kind, error.reasons.first[:kind]
        assert_equal path, error.reasons.first[:path]
      end
    end

    def test_unrequired_control_character_round_trips_double_quoted
      data = @data.merge("nul_memo" => "a\x00b")
      result = MemoArchive.archive(
        data,
        notes: [MemoArchive::Note.new(["nul_memo"], score: 10)],
        byte_limit: 10_000
      )
      assert_equal DOUBLE_QUOTED, result.actual_styles[["nul_memo"]]
      assert_equal 0, result.score
      assert_equal "a\x00b", Psych.safe_load(result.yaml)["nul_memo"]
    end

    def test_transcodable_input_is_emitted_as_utf8
      data = { "memo" => "テスト".encode(Encoding::Shift_JIS) }
      result = MemoArchive.archive(data, notes: [], byte_limit: 10_000)
      assert_equal Encoding::UTF_8, result.yaml.encoding
      assert_equal({ "memo" => "テスト" }, Psych.safe_load(result.yaml))
    end

    def test_non_finite_float_is_rejected_upfront
      assert_raise(ArgumentError) do
        MemoArchive.archive({ "x" => Float::INFINITY }, notes: [], byte_limit: 10_000)
      end
    end

    def test_hash_keyword_style_note_construction
      result = MemoArchive.archive(
        @data,
        notes: [{ path: ["shallow"], score: 3, required_literal: true }],
        byte_limit: 10_000
      )
      assert_equal [@shallow_path], result.literal_paths
      assert_equal 3, result.score
    end
  end
end
