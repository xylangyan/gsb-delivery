module Kiba
  class Control
    # An atomic, validated set of handover orders applied to one job.
    #
    # All orders are validated before anything is mutated. If any order
    # cannot be completed, {#apply} raises {InvalidChange} and the job is
    # restored to its exact previous state: a rejected change order never
    # leaves a half-finished job and never touches any other (e.g. the
    # original plan or another derived shift version), since a change set
    # only ever references the single control it was built for.
    class ChangeSet
      class InvalidChange < StandardError
      end

      SECTIONS = %i[sources transforms destinations].freeze

      # @return [Array<Hash>] the approved redirects, in application order
      attr_reader :redirects

      def initialize(control)
        @control = control
        @orders = []
        @redirects = []
      end

      # Approve a single stage to read from another table of the same job,
      # replacing exactly one of its registered arguments while preserving
      # its positional/keyword passing position.
      #
      # @param section [Symbol] one of +:sources+, +:transforms+, +:destinations+
      # @param stage_index [Integer] index of the stage inside the section
      # @param at [Integer, Symbol] positional argument index or keyword name
      # @param to [#object_id] the replacement table already used by this job
      def redirect_stage(section, stage_index, at:, to:)
        @orders << {
          kind: :redirect,
          section: section,
          stage_index: stage_index,
          at: at,
          to: to
        }
        self
      end

      # Add business columns to a registered option table. Stages genuinely
      # sharing the table all observe the columns, as they share the object.
      def add_columns(table, **columns)
        @orders << {kind: :add_columns, table: table, columns: columns}
        self
      end

      def apply
        validate!
        @undo = []
        begin
          @orders.each { |order| perform(order) }
        rescue StandardError => error
          rollback
          raise InvalidChange, error.message
        end
        self
      end

      private

      def rollback
        @undo.reverse_each(&:call)
      end

      def validate!
        @orders.each do |order|
          case order.fetch(:kind)
          when :redirect then validate_redirect!(order)
          when :add_columns then validate_add_columns!(order)
          end
        end
      end

      def validate_redirect!(order)
        section = order.fetch(:section)
        assert!(SECTIONS.include?(section),
          "Unknown section #{section.inspect}, expected one of #{SECTIONS.inspect}")
        stages = @control.public_send(section)
        index = order.fetch(:stage_index)
        definition = stages[index]
        assert!(definition,
          "No stage at #{section}[#{index}]")
        args = definition.fetch(:args)
        slot = order.fetch(:at)
        if slot.is_a?(Symbol)
          keyword_hash = args.last
          assert!(keyword_hash.is_a?(Hash) && keyword_hash.key?(slot),
            "Stage #{section}[#{index}] has no keyword argument #{slot.inspect}")
        else
          assert!(slot.is_a?(Integer) && slot >= 0 && slot < args.size,
            "Stage #{section}[#{index}] has no argument at position #{slot.inspect}")
        end
        assert!(registered_table?(order.fetch(:to)),
          "Redirect target must be a table already registered in the same job")
      end

      def validate_add_columns!(order)
        table = order.fetch(:table)
        assert!(table.is_a?(Hash),
          "Business columns can only be added to a Hash option table")
        assert!(registered_table?(table),
          "Columns can only be added to a table registered in this job")
        assert!(order.fetch(:columns).any?,
          "No columns were provided to add")
      end

      def perform(order)
        case order.fetch(:kind)
        when :redirect then perform_redirect(order)
        when :add_columns then perform_add_columns(order)
        end
      end

      def perform_add_columns(order)
        table = order.fetch(:table)
        previous = order.fetch(:columns).map do |key, value|
          existed = table.key?(key)
          old_value = table[key]
          table[key] = value
          [key, existed, old_value]
        end
        @undo << lambda do
          previous.each do |key, existed, old_value|
            existed ? table[key] = old_value : table.delete(key)
          end
        end
      end

      def perform_redirect(order)
        definition = @control.public_send(order.fetch(:section))[order.fetch(:stage_index)]
        args = definition.fetch(:args)
        slot = order.fetch(:at)
        target = order.fetch(:to)
        if slot.is_a?(Symbol)
          from = args.last[slot]
          # mutate the flagged keyword hash in place to keep the flag
          args.last[slot] = target
          @undo << -> { args.last[slot] = from }
        else
          from = args[slot]
          args[slot] = target
          @undo << -> { args[slot] = from }
        end
        @redirects << {
          section: order.fetch(:section),
          stage_index: order.fetch(:stage_index),
          at: slot,
          from: from,
          to: target
        }
      end

      def registered_table?(candidate)
        registered_tables.any? { |table| table.equal?(candidate) }
      end

      def registered_tables
        @registered_tables ||= SECTIONS.flat_map do |section|
          @control.public_send(section).flat_map do |definition|
            definition.fetch(:args).flat_map { |arg| tables_in(arg) }
          end
        end
      end

      def tables_in(value)
        case value
        when Hash then [value] + value.values.flat_map { |item| tables_in(item) }
        when Array then value.flat_map { |item| tables_in(item) }
        else [value]
        end
      end

      def assert!(condition, message)
        raise InvalidChange, message unless condition
      end
    end
  end
end
