# frozen_string_literal: true

module BSON
  class Error

    # Raised when a Decimal128 column checklist finds finite values that cannot
    # be stored exactly at the column's integer and decimal digit limits.
    #
    # @since 5.2.0
    class ColumnRejected < Error

      # The report containing the rejected rows.
      #
      # @return [ BSON::Decimal128::ColumnAcceptance::Report ]
      attr_reader :report

      # Create the error from a column report.
      #
      # @param [ BSON::Decimal128::ColumnAcceptance::Report ] report The report.
      def initialize(report)
        @report = report
        super("Column acceptance failed: #{report.rejected.length} of " \
              "#{report.rows.length} rows cannot be stored exactly")
      end
    end
  end
end
