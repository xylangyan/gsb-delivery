# frozen_string_literal: true
require "digest"

module Stupidedi
  module Recovery
    #
    # Accumulates recovered envelopes into a single, versioned archive.
    #
    # The archive retains every viable interpretation of an in-progress
    # envelope prefix. A prefix may therefore be sealed and left waiting for a
    # tail piece without re-reading the source: all viable hypotheses are
    # already held in memory. When the closing segment arrives, each surviving
    # hypothesis becomes a complete roll.
    #
    # Only rolls recognized by the current {Definition} are released. Among
    # complete rolls of one envelope, the minimum approval fee is selected; if
    # distinct loop attributions tie on fee, a readable roll is kept for each
    # of them as evidence rather than guessing one.
    #
    class Archive
      # @return [Definition]
      attr_reader :definition

      # @return [Array<Roll>] released, readable rolls across all envelopes
      attr_reader :rolls

      # @return [Integer] source offsets consumed from the ingested stream
      attr_reader :bytes_read

      # @return [String] deterministic content version of the released rolls
      attr_reader :version

      def initialize(definition)
        @definition       = definition
        @rolls            = []
        @open             = []
        @sealed_prefixes  = {}
        @bytes_read       = 0
        @version          = Digest::SHA1.hexdigest("")
        @published        = false
      end

      # @group Prefix state
      #########################################################################

      # @return [Array<Hypothesis>] viable interpretations of the open prefix
      def prefixes
        @open
      end

      # @return [Boolean] whether an envelope prefix is currently held
      def open?
        !@open.empty?
      end

      # Freeze the viable interpretations of the current prefix under `key`,
      # so a tail piece delivered later can resume without re-reading source.
      #
      # @return [Integer] number of sealed interpretations
      def seal!(key)
        @sealed_prefixes[key] = @open.map { |hypothesis| copy_hypothesis(hypothesis) }
        @sealed_prefixes[key].length
      end

      # @return [Array<Hash>] sealed prefix keys and their hypothesis counts
      def sealed_prefixes
        @sealed_prefixes.transform_values(&:length)
      end

      # Resume an envelope from a previously sealed prefix.
      def resume!(key)
        @open = @sealed_prefixes.fetch(key).map { |hypothesis| hypothesis }
        @sealed_prefixes.delete(key)
        self
      end

      # @endgroup
      #########################################################################

      # Ingest one token: a legible {Reader::SegmentTok}, a {WearTok}, or a
      # {Substitution}. Envelope boundaries (`ST`/`SE`) are honored here, so
      # unrelated envelopes are never blocked by one that is still waiting.
      #
      # @return [Archive] self
      def ingest(token)
        raise "cannot ingest into a published archive" if @published

        if token.is_a?(WearTok)
          advance { |hypothesis| hypothesis.apply_wear(token, @definition) }
        elsif token.id == @definition.header
          begin_envelope(token)
        elsif token.id == @definition.footer
          end_envelope(token)
        else
          advance { |hypothesis| hypothesis.apply(token, @definition) }
        end

        self
      end

      # @return [Integer] source offset reached after ingesting `token`
      def note_position(token)
        offset = token.remainder.offset
        @bytes_read = offset if offset > @bytes_read
        offset
      end

      # Finalize the archive. Re-publishing the same content yields the same
      # version, so a complete source ingested more than once produces the
      # same current archive.
      #
      # @return [Archive] self
      def publish
        @version = current_version
        @published = true
        self
      end

      def published?
        @published
      end

      private

      def begin_envelope(header_token)
        # A previous envelope never reached its footer; its prefix stays on
        # record but cannot delay this unrelated transaction.
        @open = [Hypothesis.start(header_token)]
      end

      def end_envelope(footer_token)
        complete = @open.map { |hypothesis| hypothesis.close(footer_token) }
        release(select_minimum(complete))
        @open = []
      end

      def advance
        successors = @open.flat_map { |hypothesis| yield(hypothesis) }
        @open = dedupe(successors)
      end

      # Keep one hypothesis per distinct interpretation. The anchor ordering
      # and the optional code used in each loop fully identify a state, since
      # every hypothesis sees the same concrete segment stream.
      def dedupe(hypotheses)
        hypotheses.uniq { |hypothesis| [hypothesis.anchors, hypothesis.used_codes] }
      end

      def select_minimum(rolls)
        minimum = rolls.map(&:fee).min
        rolls.select { |roll| roll.fee == minimum }
             .uniq { |roll| roll.attribution }
      end

      def release(rolls)
        start_index = @rolls.length

        rolls.each_with_index do |roll, offset|
          roll.index      = start_index + offset
          roll.bytes_read = @bytes_read
          @rolls << roll
        end
      end

      def current_version
        content = @rolls.each_with_index.map do |roll, index|
          "#{index}:#{roll.fee}:#{roll.attribution.inspect}:#{roll_x12(roll)}"
        end.join("\n")

        Digest::SHA1.hexdigest(content)
      end

      def roll_x12(roll)
        roll.to_x12(Reader::Separators.default)
      end

      def copy_hypothesis(hypothesis)
        Hypothesis.new(hypothesis.anchors.dup,
                       hypothesis.used_codes.dup,
                       hypothesis.segments.dup,
                       hypothesis.fee)
      end
    end
  end
end
