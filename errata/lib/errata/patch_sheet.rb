# frozen_string_literal: true

module Errata
  # One erratum: id plus the approved replacement strings in priority order
  # (highest priority first). Every occurrence of the same erratum id across
  # the whole hand-off must use the same variant, so the sheet owns the
  # ordered variant list and the Patcher picks exactly one index per id.
  class Erratum
    attr_reader :id, :variants

    def initialize(id, variants)
      raise SheetError, "erratum #{id} needs variants" if variants.nil? || variants.empty?

      @id = id.to_s
      @variants = variants.map { |v| encode(v) }
      @variants.each do |v|
        if !v.valid_encoding?
          raise SheetError, "variant for #{id} is not valid UTF-8: #{v.inspect}"
        elsif v.include?(MARC::SUBFIELD_INDICATOR) ||
            v.include?(MARC::END_OF_FIELD) ||
            v.include?(MARC::END_OF_RECORD)
          raise SheetError, "variant for #{id} contains a MARC delimiter"
        end
      end
    end

    # Byte size of a variant by its priority index.
    def size_at(index)
      pick(index).bytesize
    end

    def pick(index)
      @variants.fetch(index) do
        raise SheetError, "erratum #{@id} has no variant index #{index}"
      end
    end

    private

    def encode(value)
      s = value.to_s
      s.encoding == Encoding::UTF_8 ? s.dup : s.encode(Encoding::UTF_8)
    end
  end

  # The full approved hand-off sheet: erratum id -> Erratum.
  class PatchSheet
    attr_reader :errata

    def initialize(definitions)
      @errata = {}
      definitions.each do |entry|
        erratum = entry.is_a?(Erratum) ? entry : Erratum.new(entry["id"], entry["variants"])
        raise SheetError, "duplicate erratum id #{erratum.id}" if @errata.key?(erratum.id)

        @errata[erratum.id] = erratum
      end
    end

    def ids
      @errata.keys
    end

    def [](id)
      @errata.fetch(id) { raise SheetError, "unknown erratum id #{id}" }
    end

    # Priority-0 variant of an erratum (the single-byte choice when one is
    # approved first).
    def preferred(id)
      self[id].pick(0)
    end
  end
end
