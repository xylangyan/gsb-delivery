# frozen_string_literal: true

module Hanami
  module Utils
    module Receiving
      # A supervisor approval to continue an old receipt under another recipe.
      #
      # The approval lists only checks that have genuinely not started. Every
      # approved entry records the target recipe number, target check number,
      # and original item number.
      #
      # @since 3.0.2
      class Approval
        attr_reader :id, :receipt_id, :target, :checks, :source, :issued_at

        # @since 3.0.2
        def initialize(id:, receipt_id:, target:, checks:, source:, issued_at: Time.now)
          @id = id.to_s
          @receipt_id = receipt_id.to_s
          @target = target
          @checks = normalize(checks)
          @source = source.to_s
          @issued_at = issued_at
          freeze
        end

        # @return [String]
        #
        # @since 3.0.2
        def recipe_no
          target.recipe_no
        end

        # @return [String, Integer]
        #
        # @since 3.0.2
        def version
          target.version
        end

        # @param check_no [String]
        #
        # @return [Hash, nil]
        #
        # @since 3.0.2
        def check(check_no)
          checks.find { |entry| entry[:check_no] == check_no.to_s }
        end

        # @param name [String]
        #
        # @return [Hash, nil]
        #
        # @since 3.0.2
        def check_named(name)
          checks.find { |entry| entry[:name] == name.to_s }
        end

        # @return [Hash]
        #
        # @since 3.0.2
        def to_h
          {
            id: id,
            receipt_id: receipt_id,
            recipe_no: target.recipe_no,
            version: target.version,
            checks: checks.map(&:dup),
            source: source,
            issued_at: issued_at
          }
        end

        private

        def normalize(checks)
          checks.map do |entry|
            attributes = entry.transform_keys(&:to_sym)
            {
              recipe_no: attributes.fetch(:recipe_no, target.recipe_no).to_s,
              version: attributes.fetch(:version, target.version),
              check_no: attributes.fetch(:check_no).to_s,
              original_no: attributes.fetch(:original_no).to_s,
              name: attributes.fetch(:name).to_s
            }.freeze
          end.freeze
        end
      end
    end
  end
end
