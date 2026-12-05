# frozen_string_literal: true

module DBF
  module Provenance
    # The stable identity of one logical ledger record.
    #
    # Identities compare by reference, never by field bytes: two records
    # whose values — even whose raw field bytes — are identical still carry
    # different identities, and a record appended after a purge can never
    # impersonate the purged original.
    class Identity
      include Comparable

      attr_reader :ref

      # Identity of a record that already existed in the first volume of
      # +database+, at physical row +row+ (counted from zero, deletion flag
      # included).
      def self.original(database, row)
        new("orig:#{database}:#{row}")
      end

      # Identity of a record appended later; +sequence+ is its independent
      # occurrence number (发生号) within +database+.
      def self.appended(database, sequence)
        new("add:#{database}:#{sequence}")
      end

      def initialize(ref)
        @ref = ref.dup.freeze
      end

      def original?
        @ref.start_with?('orig:')
      end

      def appended?
        @ref.start_with?('add:')
      end

      def <=>(other)
        ref <=> other.ref
      end

      def eql?(other)
        other.is_a?(Identity) && ref == other.ref
      end
      alias == eql?

      def hash
        @ref.hash
      end

      def to_s
        @ref
      end
      alias inspect to_s
    end
  end
end
