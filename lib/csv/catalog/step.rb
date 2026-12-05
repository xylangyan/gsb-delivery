# frozen_string_literal: true

require_relative "condition"

class CSV
  class Catalog
    # The output produced by a conversion step when its condition matches.
    #
    # Allowed outputs:
    # - +:original+ / +:source+: the raw value from the source record
    # - +:current+: the value entering the step
    # - +:keep+ / +:unchanged+: leave the value as it is
    # - any \String: a marker
    # - any \Integer: an integer
    # - +nil+
    #
    # A Hash may be used for an explicit choice: <tt>{marker: "R007"}</tt>,
    # <tt>{integer: 7}</tt>, <tt>{original: true}</tt>, <tt>{nil: true}</tt>.
    class Output
      attr_reader :kind, :value

      def initialize(specification = :original)
        @kind, @value = normalize(specification)
        freeze
      end

      def call(field, original_field)
        case kind
        when :original
          original_field
        when :current, :keep
          field
        when :integer_of
          integer_of(field)
        when :marker, :integer
          value
        when :nil
          nil
        else
          raise "unknown output kind: #{kind.inspect}"
        end
      end

      def integer_of(field)
        Integer(field)
      rescue ArgumentError, TypeError
        field
      end

      def to_h
        {kind: kind, value: value}
      end

      private

      def normalize(specification)
        case specification
        when Hash
          if specification.key?(:kind)
            kind = specification[:kind]
            kind = kind.to_sym if kind.is_a?(String)
            value = specification[:value]
            return [kind, String(value)] if kind == :marker
            return [kind, value]
          end
        end
        case specification
        when :original, :source, :raw
          [:original, nil]
        when :current
          [:current, nil]
        when :keep, :unchanged
          [:keep, nil]
        when :integer
          [:integer_of, nil]
        when nil
          [:nil, nil]
        when String
          [:marker, specification]
        when Integer
          [:integer, specification]
        when Hash
          normalize_hash(specification)
        else
          raise ArgumentError,
                "step output must be :original, :current, :keep, :integer, " +
                "a String, an Integer, nil or a Hash: #{specification.inspect}"
        end
      end

      def normalize_hash(specification)
        if specification.key?(:marker)
          [:marker, String(specification[:marker])]
        elsif specification.key?(:integer)
          integer = specification[:integer]
          unless integer.is_a?(Integer) or integer == :convert
            raise ArgumentError,
                  "integer output must be an Integer or :convert: " +
                  "#{integer.inspect}"
          end
          integer == :convert ? [:integer_of, nil] : [:integer, integer]
        elsif specification.key?(:nil)
          [:nil, nil]
        elsif specification.key?(:original)
          [:original, nil]
        elsif specification.key?(:current)
          [:current, nil]
        elsif specification.key?(:keep)
          [:keep, nil]
        else
          raise ArgumentError,
                "unknown output specification: #{specification.inspect}"
        end
      end
    end

    # A single converter in a pipeline.
    class Step
      attr_reader :condition, :output

      def initialize(condition: nil, output: :original, **condition_options)
        if condition.is_a?(Condition)
          if condition_options.any?
            raise ArgumentError,
                  "condition options can't be mixed with a Condition"
          end
          @condition = condition
        elsif condition.is_a?(Hash)
          @condition = Condition.new(**condition)
        elsif condition.nil?
          @condition = Condition.new(**condition_options)
        else
          raise ArgumentError,
                "condition must be a Condition, Hash or nil: " +
                "#{condition.inspect}"
        end
        @output = output.is_a?(Output) ? output : Output.new(output)
        freeze
      end

      def match?(field_info, field, original_field)
        condition.match?(field_info, field, original_field)
      end

      def apply(field_info, field, original_field)
        return field unless match?(field_info, field, original_field)
        output.call(field, original_field)
      end

      def to_h
        {condition: condition.to_h, output: output.to_h}
      end
    end

    Rule = Step

    # An ordered list of Steps.
    #
    # Steps short-circuit exactly like CSV converters: once a step produces
    # a non-String value, later steps never receive the field.  A nil value
    # never enters the first step.
    #
    # +accept_nil+ mirrors CSV::FieldsConverter: when false (the default),
    # a nil field does enter the pipeline.
    class Pipeline
      include Enumerable

      attr_reader :steps, :accept_nil

      def initialize(steps = [], accept_nil: false)
        @steps = steps.map do |step|
          step.is_a?(Step) ? step : Step.new(**step)
        end
        @accept_nil = accept_nil
        freeze
      end

      def each(&block)
        steps.each(&block)
      end

      def empty?
        steps.empty?
      end

      def size
        steps.size
      end

      # Runs the pipeline.  Returns [result, trace].  +trace+ contains one
      # entry per step that actually received the field.
      def call(field, field_info, original_field, trace = nil)
        current = field
        skip_nil = current.nil? && accept_nil

        steps.each_with_index do |step, step_index|
          if skip_nil
            trace << {
              step: step_index,
              received: current,
              matched: false,
              produced: current,
              halted_after: true,
              skipped: true,
            } if trace
            next
          end
          if step_index > 0 and !current.is_a?(String)
            break
          end
          matched = step.match?(field_info, current, original_field)
          received = current
          current = step.apply(field_info, current, original_field) if matched
          if trace
            trace << {
              step: step_index,
              received: received,
              matched: matched,
              produced: current,
              halted_after: current.is_a?(String) ? false : true,
            }
          end
          break unless current.is_a?(String)
        end
        current
      end

      def to_a
        steps
      end
    end
  end
end
