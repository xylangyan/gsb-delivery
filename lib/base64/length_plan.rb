# frozen_string_literal: true

require "base64"

module Base64
  # Length-only planning for Base64 payloads.
  #
  # Every calculation in this module takes byte lengths (integers) and never
  # reads or encodes attachment content. It answers the batching question --
  # which attachments fit inside a container's byte limit, and by how many
  # bytes an over-limit attachment overflows -- before any body is uploaded.
  #
  # Two wire formats are supported:
  #
  # - Base64.encode64 (RFC 2045, "m"): padded output wrapped at 60 characters,
  #   every line terminated by "\n", including the last. A new attachment
  #   restarts wrapping at column 0; fragments of the same attachment must be
  #   summed first, because only the whole attachment is encoded as one unit.
  # - Base64.urlsafe_encode64(padding: false) (RFC 4648): one line, no
  #   newlines and no "=" padding.
  module LengthPlan
    # Encoded characters per RFC 2045 line, excluding the newline.
    MIME_LINE_CHARS = 60

    # Total bytes of a full RFC 2045 line: 60 encoded characters + "\n".
    MIME_LINE_BYTES = MIME_LINE_CHARS + 1

    # One planned attachment.
    #
    # +fragment_lengths+ are the byte lengths of the stream reads that make up
    # one image; several fragments are still encoded as a single attachment.
    Attachment = Struct.new(:id, :fragment_lengths, keyword_init: true) do
      def source_bytes
        fragment_lengths.sum
      end
    end

    # One row of a batch plan.
    ItemReport = Struct.new(
      :id, :source_bytes, :fragment_count, :encoded_bytes,
      :cumulative_bytes, :fits, :shortfall,
      keyword_init: true
    ) do
      def fits?
        fits
      end
    end

    # The full plan for one sorted container against its byte limit.
    BatchReport = Struct.new(:byte_limit, :used_bytes, :items, keyword_init: true) do
      def fits?
        used_bytes <= byte_limit
      end

      # Positive when the batch overflows the limit, zero or negative
      # (remaining headroom) otherwise.
      def total_shortfall
        used_bytes - byte_limit
      end

      def headroom
        byte_limit - used_bytes
      end

      def over_limit_items
        items.reject(&:fits?)
      end
    end

    module_function

    # Number of 4-character Base64 quartets (including a padding quartet)
    # produced from +byte_length+ source bytes.
    def quartets(byte_length)
      (byte_length + 2) / 3
    end

    # Size of Base64.strict_encode64 output: padded characters, no newlines.
    def strict_length(byte_length)
      quartets(byte_length) * 4
    end

    # Number of "\n" characters Base64.encode64 emits for +byte_length+
    # bytes: one per output line, zero for empty input.
    def mime_line_count(byte_length)
      return 0 if byte_length.zero?

      (strict_length(byte_length) + MIME_LINE_CHARS - 1) / MIME_LINE_CHARS
    end

    # Size of Base64.encode64 output: 60 characters per line plus one "\n"
    # per line. Empty input encodes to the empty string.
    def mime_length(byte_length)
      strict_length(byte_length) + mime_line_count(byte_length)
    end

    # Size of Base64.urlsafe_encode64(bin, padding: false) output:
    # no newlines and no trailing "=" characters.
    #
    # A remainder of 1 source byte adds 2 characters; a remainder of 2 adds 3.
    def urlsafe_unpadded_length(byte_length)
      full_triples, remainder = byte_length.divmod(3)
      full_triples * 4 + (remainder.zero? ? 0 : remainder + 1)
    end

    # Plan regular attachments (RFC 2045 wire format) against +byte_limit+.
    #
    # Each attachment's fragments are summed before sizing, so fragments of
    # one image share its line wrapping instead of restarting it.
    def plan_mime_batch(attachments, byte_limit)
      build_report(attachments, byte_limit) { |length| mime_length(length) }
    end

    # Plan URL fields (RFC 4648, unpadded) against +byte_limit+.
    def plan_urlsafe_batch(attachments, byte_limit)
      build_report(attachments, byte_limit) do |length|
        urlsafe_unpadded_length(length)
      end
    end

    def build_report(attachments, byte_limit, &sizer)
      used = 0
      items = attachments.map do |attachment|
        source_bytes = attachment.source_bytes
        encoded_bytes = sizer.call(source_bytes)
        cumulative = used + encoded_bytes
        fits = cumulative <= byte_limit
        ItemReport.new(
          id: attachment.id,
          source_bytes: source_bytes,
          fragment_count: attachment.fragment_lengths.length,
          encoded_bytes: encoded_bytes,
          cumulative_bytes: cumulative,
          fits: fits,
          shortfall: fits ? 0 : cumulative - byte_limit
        ).tap { used = cumulative }
      end
      BatchReport.new(byte_limit: byte_limit, used_bytes: used, items: items)
    end

    private_class_method :build_report
  end
end
