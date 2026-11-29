# frozen_string_literal: true

module Zip
  module Package
    class Error < ::Zip::Error; end

    class InvalidOptionError < Error; end

    class InvalidCardError < Error; end

    class InvalidLookupError < Error; end

    class InvalidOrderError < Error; end

    class VerificationError < Error; end

    # Raised by the convenience build/write entry points when no selection can
    # satisfy every lookup requirement.
    class InfeasibleError < Error
      attr_reader :report

      def initialize(report)
        @report = report
        super(report.message)
      end

      def requirements
        report.requirements
      end

      def conflicts
        report.conflicts
      end
    end
  end
end
