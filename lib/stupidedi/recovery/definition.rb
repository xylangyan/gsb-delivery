# frozen_string_literal: true
module Stupidedi
  module Recovery
    #
    # A local transaction definition recognized by the recovery archive.
    #
    # The definition describes a single transaction set bounded by a header
    # segment (`ST`) and footer segment (`SE`). Inside the envelope there are
    # two optional loops, in fixed order. Each loop:
    #
    #   * occurs at most once,
    #   * begins with a mandatory anchor segment of the same shape in every
    #     loop (by default `CC*7`),
    #   * may additionally contain one loop-specific segment (by default
    #     `PA` in the first loop `LA`, `PB` in the second loop `LB`).
    #
    # Every substitute material permitted at a worn segment position carries
    # the approval fee that is charged when it is used.
    #
    class Definition
      # @return [Symbol] segment identifier that opens an envelope
      attr_reader :header

      # @return [Symbol] segment identifier that closes an envelope
      attr_reader :footer

      # @return [Symbol] segment identifier every loop must start with
      attr_reader :anchor

      # @return [String] required value of the anchor's first element
      attr_reader :anchor_value

      # @return [Array<Hash>] loop descriptors, in permitted order
      attr_reader :loops

      # @return [Hash{Symbol => Numeric}] approval fee per substitute code
      attr_reader :fees

      def initialize(fees: { PA: 2, PB: 1 },
                     header: :ST,
                     footer: :SE,
                     anchor: :CC,
                     anchor_value: "7",
                     loops: nil)
        @header       = header
        @footer       = footer
        @anchor       = anchor
        @anchor_value = anchor_value
        @fees         = fees.transform_keys(&:to_sym)
        @loops        = loops || default_loops

        unless @loops.length == @loops.uniq { |l| l[:name] }.length
          raise ArgumentError, "loop names must be unique and ordered"
        end

        @loops.each do |loop|
          unless @fees.key?(loop[:code])
            raise ArgumentError, "no approval fee defined for #{loop[:code]}"
          end
        end
      end

      # @return [Array<Symbol>] substitute segment identifiers that may be
      #   used to repair a worn segment
      def substitute_codes
        @loops.map { |loop| loop[:code] }
      end

      # @return [Boolean] whether `code` is an approved substitute material
      def allowed?(code)
        @fees.key?(code.to_sym)
      end

      # @return [Numeric] approval fee charged when `code` fills a worn spot
      def fee(code)
        @fees.fetch(code.to_sym)
      end

      # @return [Symbol, nil] name of the loop whose optional segment is
      #   `code`, or nil when `code` is not a loop-specific segment
      def loop_for(code)
        loop = @loops.find { |l| l[:code] == code.to_sym }
        loop && loop[:name]
      end

      # @return [Symbol, nil] the optional segment code allowed in `loop_name`
      def code_for(loop_name)
        loop = @loops.find { |l| l[:name] == loop_name }
        loop && loop[:code]
      end

      # @return [Boolean] whether the token has the mandatory anchor shape
      def anchor?(segment_tok)
        segment_tok.id == @anchor and
          segment_tok.element_toks.first &&
          segment_tok.element_toks.first.value == @anchor_value
      end

      # @return [Boolean] whether the identifier opens or closes an envelope
      def boundary?(id)
        id == @header || id == @footer
      end

      private

      def default_loops
        [
          { name: :LA, code: :PA },
          { name: :LB, code: :PB },
        ]
      end
    end
  end
end
