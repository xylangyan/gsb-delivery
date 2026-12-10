# frozen_string_literal: true

module Marcel
  # A detected attachment type together with the physical archive ranges that detection
  # actually relied on. It compares equal to its type label so existing callers can use it
  # as a plain type, while receipts and callers that need provenance can ask for the runs.
  class AttachmentResult
    attr_reader :type, :range, :part

    def initialize(type, range = nil, part = nil)
      @type = type
      @range = range
      @part = part
    end

    def physical_ranges
      @range ? @range.physical_ranges : []
    end

    alias archive_ranges physical_ranges

    def sparse_ranges
      @range ? @range.sparse_ranges : []
    end

    def logical_size
      @range ? @range.size : nil
    end

    alias size logical_size

    def attachment
      @range ? @range.attachment : nil
    end

    alias label attachment

    def receipt
      @range ? @range.receipt : "attachment type #{@type}"
    end

    def to_h
      {
        type: @type,
        attachment: attachment,
        logical_size: logical_size,
        physical_ranges: physical_ranges,
        sparse_ranges: sparse_ranges
      }
    end

    def to_s
      @type
    end

    def to_str
      @type
    end

    def ==(other)
      other = other.type if other.is_a?(AttachmentResult)
      @type == other.to_s
    end

    alias eql? ==

    def hash
      @type.hash
    end

    def inspect
      "#<#{self.class} #{@type.inspect} logical_size=#{logical_size.inspect} " \
        "physical_ranges=#{physical_ranges.inspect}>"
    end
  end
end
