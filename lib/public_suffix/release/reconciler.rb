# frozen_string_literal: true

module PublicSuffix
  module Release

    # Line-by-line reconciliation of sign-off rows against receipts produced by
    # the two actual reading mouths reopening the same finished rulebook.
    class Reconciler

      attr_reader :book, :rows, :batch_hosts, :selected_rules

      def initialize(book:, signoff_rows:, batch_hosts: nil, selected_rules: nil)
        @book = book
        @rows = SignOffRow.expand_all(signoff_rows)
        @batch_hosts = Array(batch_hosts)
        @selected_rules = selected_rules
        @started_at = Process.clock_gettime(Process::CLOCK_MONOTONIC)
      end

      def run
        readers = open_readers
        comparisons = @rows.map do |row|
          receipt = readers[row.caliber].classify(row.raw_host)
          Comparison.new(row, receipt)
        end

        batch_receipts = @batch_hosts.flat_map do |host|
          [readers[PUBLIC].classify(host), readers[PRIVATE].classify(host)]
        end

        mismatches = comparisons.reject(&:matched)
        stuck = mismatches.map { |comparison| stuck_from_comparison(comparison, readers) }

        elapsed = Process.clock_gettime(Process::CLOCK_MONOTONIC) - @started_at
        Report.new(
          comparisons: comparisons,
          batch_receipts: batch_receipts,
          stuck: stuck,
          elapsed: elapsed
        )
      end

      private

      def open_readers
        if @book.is_a?(Rulebook)
          @book.readers
        elsif @book.is_a?(String) && File.file?(@book)
          Classifier.both_from_file(@book)
        else
          content = @book.to_s
          {
            PUBLIC  => Classifier.from_content(content, caliber: PUBLIC),
            PRIVATE => Classifier.from_content(content, caliber: PRIVATE)
          }
        end
      end

      def book_specs_for(caliber)
        specs = @selected_rules || specs_from_book
        specs.select { |spec| spec.visible_in?(caliber) }
      end

      def specs_from_book
        source = @book.is_a?(Rulebook) ? @book.content : File.read(@book, encoding: Encoding::UTF_8)
        section = PUBLIC
        specs = []
        source.each_line do |line|
          text = line.strip
          if text.include?(BookWriter::PRIVATE_BEGIN)
            section = PRIVATE
            next
          end
          next if text.empty? || text.start_with?("//")

          specs << RuleSpec.new(pattern: text, section: section, cost: 0, approved: true,
                                source: @book.is_a?(String) ? @book : "rulebook")
        end
        specs
      end

      def stuck_from_comparison(comparison, _readers)
        row = comparison.row
        related =
          begin
            index = RuleIndex.new(book_specs_for(row.caliber))
            index.matches(row.host).map do |spec|
              result = ReceiptCalculator.for_spec(row.host, spec)
              spec.to_h.merge("outcome" => result)
            end
          rescue StandardError
            []
          end

        actual_h = comparison.receipt.to_h.slice(
          "suffix", "actual_suffix", "domain", "registrable_domain",
          "registrable", "status", "rule_text", "rule_kind"
        )

        StuckHost.new(
          host: row.host, raw_host: row.raw_host, caliber: row.caliber,
          reason: "reopened receipt disagrees with sign-off: #{comparison.differences.join('; ')}",
          expected: row.expected_h, actual: actual_h,
          related_rules: related, row_index: row.index
        )
      end

    end

    # Reconciliation outcome with every comparison, every batch receipt and the
    # verifiable stuck hosts (with related source rules).
    class Report

      attr_reader :comparisons, :batch_receipts, :stuck, :elapsed

      def initialize(comparisons:, batch_receipts:, stuck:, elapsed:)
        @comparisons = comparisons
        @batch_receipts = batch_receipts
        @stuck = stuck
        @elapsed = elapsed
      end

      def passed?
        @stuck.empty? && @comparisons.all?(&:matched)
      end

      def matched_count
        @comparisons.count(&:matched)
      end

      def mismatch_count
        @comparisons.size - matched_count
      end

      def to_h
        {
          "status" => passed? ? "passed" : "failed",
          "passed" => passed?,
          "signoff_rows" => @comparisons.size,
          "matched_rows" => matched_count,
          "mismatch_rows" => mismatch_count,
          "batch_receipt_count" => @batch_receipts.size,
          "stuck_hosts" => @stuck.map(&:to_h),
          "comparisons" => @comparisons.map(&:to_h),
          "batch_receipts" => @batch_receipts.map(&:to_h),
          "elapsed_seconds" => @elapsed.round(6)
        }
      end

    end

  end
end
