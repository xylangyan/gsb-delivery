# frozen_string_literal: true

module Zip
  module Package
    # A name that must resolve to a particular card on a particular machine.
    #
    # +machine+ is :a or :b. +name+ is the lookup name as handed to the
    # machine, or :self to use the card's selected primary name (machine A)
    # or selected B path (machine B). For :a a fixed name is folded after
    # CP437 decoding; for :b it is compared case-sensitively as UTF-8.
    class LookupRequirement
      attr_reader :machine, :name, :card_key

      def initialize(machine:, name:, card_key:)
        @machine = machine.to_sym
        unless %i[a b].include?(@machine)
          raise InvalidLookupError, "Unknown machine #{machine.inspect}; expected :a or :b"
        end

        @name = name == :self ? :self : name.to_s
        @card_key = card_key
        validate_name!
        freeze
      end

      def a?
        @machine == :a
      end

      def b?
        @machine == :b
      end

      def self_name?
        @name == :self
      end

      def to_h
        { machine: @machine, name: @name, card_key: @card_key }
      end

      def inspect
        "#<#{self.class.name} #{@machine}:#{@name.inspect} => #{@card_key.inspect}>"
      end

      private

      def validate_name!
        return if self_name?

        if @name.empty?
          raise InvalidLookupError, 'Lookup names must not be empty'
        end

        return unless b?

        path = Package.valid_utf8_path(Package.utf8_path_bytes(@name))
        raise InvalidLookupError, "B lookup name #{@name.inspect} is not valid UTF-8" unless path
      end
    end
  end
end
