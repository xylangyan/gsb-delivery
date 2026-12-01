# frozen_string_literal: true

require "test/unit"
require "base64"
require "base64/length_plan"

class TestLengthPlan < Test::Unit::TestCase
  include Base64::LengthPlan

  # The shipped encoder is the ground truth: the predicted size must equal
  # the real encoded size for every small length. None of these predictions
  # look at content, only at byte lengths.
  def test_mime_length_matches_real_encoder
    (0..300).each do |n|
      bin = "\xAB".b * n
      assert_equal Base64.encode64(bin).bytesize,
                   mime_length(n),
                   "mime_length(#{n})"
    end
  end

  def test_strict_length_matches_real_encoder
    (0..300).each do |n|
      bin = "\xAB".b * n
      assert_equal Base64.strict_encode64(bin).bytesize,
                   strict_length(n),
                   "strict_length(#{n})"
    end
  end

  def test_urlsafe_unpadded_length_matches_real_encoder
    (0..300).each do |n|
      bin = "\xAB".b * n
      assert_equal Base64.urlsafe_encode64(bin, padding: false).bytesize,
                   urlsafe_unpadded_length(n),
                   "urlsafe_unpadded_length(#{n})"
    end
  end

  # One 6-byte image read as three streams of 1, 2, 3 bytes. Encoding the
  # fragments separately (each restarts wrapping and a final newline) differs
  # from encoding the one whole attachment, which is what the wire requires.
  def test_one_image_three_fragments_separate_vs_whole
    fragments = ["A".b, "BC".b, "DEF".b]
    whole = "ABCDEF".b
    assert_equal 6, whole.bytesize

    fragment_mime_sizes = fragments.map { |f| Base64.encode64(f).bytesize }
    assert_equal [5, 5, 5], fragment_mime_sizes
    assert_equal mime_length(1) + mime_length(2) + mime_length(3),
                 fragment_mime_sizes.sum

    # Whole image: 8 padded characters on one line + one trailing newline.
    assert_equal 9, Base64.encode64(whole).bytesize
    assert_equal 9, mime_length(fragments.sum(&:bytesize))
    assert_equal 8, strict_length(6)

    # Same split expressed through the planner: one attachment, three reads,
    # sized as a single encoded unit of 6 source bytes.
    attachment = Attachment.new(id: "img-1", fragment_lengths: [1, 2, 3])
    assert_equal 6, attachment.source_bytes
    report = plan_mime_batch([attachment], 100)
    assert_equal 9, report.used_bytes
    assert_equal 3, report.items.first.fragment_count
  end

  # 46 source bytes -> 64 padded characters, which cannot fit one 60-char
  # line, so a second line and a second newline are required.
  def test_attachment_crossing_wrap_boundary
    assert_equal [60, 4],
                 Base64.encode64("\x00".b * 46).split("\n").map(&:length)
    assert_equal 66, Base64.encode64("\x00".b * 46).bytesize
    assert_equal 66, mime_length(46)
    assert_equal 2, mime_line_count(46)

    # One byte earlier the output is exactly one full line: adding one source
    # byte costs 4 characters plus one extra newline (61 -> 66).
    assert_equal 61, mime_length(45)
    assert_equal 1, mime_line_count(45)
    assert_equal 5, mime_length(46) - mime_length(45)

    # 91 and 93 source bytes share the same padded size (124 chars, 3 lines)
    # because padding collapses the partial final triple.
    assert_equal mime_length(91), mime_length(93)
    assert_equal 127, mime_length(93)
  end

  # An attachment ending on an exact 60-character line is still terminated by
  # "\n"; the next attachment starts at column 0 of a brand new line.
  def test_full_line_then_next_attachment_starts_fresh
    first = Attachment.new(id: "full", fragment_lengths: [45])
    second = Attachment.new(id: "next", fragment_lengths: [1])
    report = plan_mime_batch([first, second], 200)

    assert_equal 61, report.items[0].encoded_bytes # "60 chars\n"
    assert_equal 5, report.items[1].encoded_bytes  # "QQ==\n"
    assert_equal 66, report.used_bytes

    # End-to-end truth: real per-attachment encodings concatenated have the
    # exact total the length-only plan predicted.
    real_total = Base64.encode64("x".b * 45).bytesize +
                 Base64.encode64("A".b).bytesize
    assert_equal real_total, report.used_bytes
  end

  # Unpadded URL encoding: one trailing source byte emits two characters with
  # no "=" and no newline. Padded MIME would emit four.
  def test_urlsafe_unpadded_one_byte_tail
    assert_equal "QQ", Base64.urlsafe_encode64("A".b, padding: false)
    assert_equal 2, urlsafe_unpadded_length(1)
    assert_equal 4, strict_length(1)

    assert_equal 3, urlsafe_unpadded_length(2)
    assert_equal 4, urlsafe_unpadded_length(3)
    assert_equal 6, urlsafe_unpadded_length(4)
    assert_equal 7, urlsafe_unpadded_length(5)

    url_report = plan_urlsafe_batch(
      [Attachment.new(id: "u", fragment_lengths: [1])], 10
    )
    assert_equal 2, url_report.used_bytes
    assert url_report.fits?
  end

  def test_batch_report_flags_overflow_and_shortfall_without_content
    # Planned from fragment lengths alone; no payload string is ever supplied.
    attachments = [
      Attachment.new(id: "a", fragment_lengths: [45]),       # 61 encoded
      Attachment.new(id: "b", fragment_lengths: [20, 26]),   # 46B -> 66
      Attachment.new(id: "c", fragment_lengths: [1])         # 5
    ]
    limit = 130
    report = plan_mime_batch(attachments, limit)

    assert_equal [61, 66, 5], report.items.map(&:encoded_bytes)
    assert_equal [61, 127, 132], report.items.map(&:cumulative_bytes)
    assert_equal [true, true, false], report.items.map(&:fits?)

    failing = report.over_limit_items
    assert_equal ["c"], failing.map(&:id)
    assert_equal 2, failing.first.shortfall # 132 - 130
    assert_equal 2, report.total_shortfall
    assert_equal(-2, report.headroom)
    assert_not_predicate report, :fits?

    # Raising the limit by exactly the shortfall makes the batch fit.
    assert plan_mime_batch(attachments, limit + 2).fits?
  end

  def test_empty_attachment_costs_nothing
    assert_equal 0, mime_length(0)
    assert_equal 0, strict_length(0)
    assert_equal 0, urlsafe_unpadded_length(0)
    assert_equal 0, mime_line_count(0)
    assert_equal "", Base64.encode64("".b)
  end
end
