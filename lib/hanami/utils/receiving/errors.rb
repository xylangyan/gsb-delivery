# frozen_string_literal: true

module Hanami
  module Utils
    module Receiving
      # Base error for the receiving service.
      #
      # @since 3.0.2
      class Error < StandardError
      end

      # Raised when a recipe cannot be found or is withdrawn.
      #
      # @since 3.0.2
      class UnknownRecipe < Error
      end

      # Raised when a recipe version has already been registered.
      #
      # @since 3.0.2
      class RecipeConflict < Error
      end

      # Raised when a recipe does not contain a requested check.
      #
      # @since 3.0.2
      class UnknownCheck < Error
      end

      # Raised when a receipt cannot be found.
      #
      # @since 3.0.2
      class UnknownReceipt < Error
      end

      # Raised when an approval or callback belongs to another item.
      #
      # @since 3.0.2
      class ReceiptMismatch < Error
      end

      # Raised when a transition is not possible in the current state.
      #
      # @since 3.0.2
      class InvalidTransition < Error
      end

      # Raised when an item has no right to resume.
      #
      # @since 3.0.2
      class NotResumable < Error
      end

      # Raised when an approval cannot be issued.
      #
      # @since 3.0.2
      class InvalidApproval < Error
      end

      # Raised when a transfer is refused. The original receipt keeps its
      # checks, state, and signature basis.
      #
      # @since 3.0.2
      class TransferRejected < Error
        # @return [Array<Hash>]
        attr_reader :reasons

        # @param reasons [Array<Hash>]
        #
        # @since 3.0.2
        def initialize(reasons)
          @reasons = reasons.freeze
          super(@reasons.map { |reason| reason[:message] }.join("; "))
        end
      end
    end
  end
end
