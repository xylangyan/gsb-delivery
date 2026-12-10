# frozen_string_literal: true

module Ridgepole
  module Handover
    # Append-only, hash-chained ledger. One record per night records the
    # observed facts, the decision, the real writes that were accepted, and
    # the writes the run refused to attempt. Records are never rewritten.
    class Ledger
      GENESIS = '0' * 64

      attr_reader :path

      def initialize(path)
        @path = path
      end

      def records
        return [] unless File.file?(@path)

        File.readlines(@path, chomp: true).reject(&:empty?).map do |line|
          JSON.parse(line)
        end
      end

      def last
        records.last
      end

      def head_hash
        last ? last['hash'] : GENESIS
      end

      def append(entry)
        record = entry.merge('prev_hash' => head_hash)
        record['hash'] = Canonical.digest(record.except('hash'))
        FileUtils.mkdir_p(File.dirname(@path))
        File.open(@path, 'a') do |file|
          file.puts(JSON.generate(record))
        end
        record
      end

      def verify!
        previous = GENESIS
        records.each_with_index do |record, index|
          expected = Canonical.digest(record.except('hash'))
          raise Error, "ledger record #{index + 1} hash does not match its contents" unless record['hash'] == expected
          raise Error, "ledger record #{index + 1} does not chain to its predecessor" unless record['prev_hash'] == previous

          previous = record['hash']
        end
        true
      end

      def nights
        records.map { |record| record['night'] }
      end

      def for_night(night)
        records.select { |record| record['night'] == night }
      end

      def index_by_night(night)
        for_night(night).last
      end

      def sequences
        records.each_with_index.to_h { |record, index| [record['night'], index + 1] }
      end
    end
  end
end
