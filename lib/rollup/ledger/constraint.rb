class Rollup
  module Ledger
    class Constraint
      OPERATORS = %i[eq gte lte between null].freeze
      METRICS = %i[count amount].freeze

      attr_reader :metric, :operator, :value, :min, :max

      def initialize(metric:, operator: :eq, value: nil, min: nil, max: nil, range: nil, null: false)
        @metric = metric.to_sym
        unless METRICS.include?(@metric)
          raise ArgumentError, "Unknown constraint metric: #{metric.inspect}"
        end

        if null || operator.to_sym == :null || (value.nil? && min.nil? && max.nil? && range.nil? && operator.nil?)
          @operator = :null
          @value = nil
          @min = nil
          @max = nil
          return
        end

        if range
          range = Range === range ? range : Range.new(range.first, range.last)
          @operator = :between
          @min = Support.normalize_amount(range.begin)
          @max = Support.normalize_amount(range.end)
          @max -= 1 if range.exclude_end? && @max.is_a?(Integer)
          return
        end

        op = operator.to_sym
        if op == :between
          @operator = :between
          @min = Support.normalize_amount(min || value&.first)
          @max = Support.normalize_amount(max || value&.last)
        elsif %i[eq gte lte].include?(op)
          @operator = op
          @value = Support.normalize_amount(value)
          @min = Support.normalize_amount(min) if min
          @max = Support.normalize_amount(max) if max
        elsif op == :null
          @operator = :null
        else
          raise ArgumentError, "Unknown constraint operator: #{operator.inspect}"
        end
      end

      def null?
        @operator == :null
      end

      def exact?
        @operator == :eq
      end

      # Allowed interval for the summed metric over the constrained window.
      def allowed_bounds
        case @operator
        when :eq then [@value, @value]
        when :gte then [@value, INFINITY]
        when :lte then [-INFINITY, @value]
        when :between then [@min, @max]
        when :null then [nil, nil]
        end
      end

      def satisfied?(actual)
        actual = Support.normalize_amount(actual)
        case @operator
        when :eq then actual == @value
        when :gte then actual >= @value
        when :lte then actual <= @value
        when :between then actual >= @min && actual <= @max
        when :null then actual.nil?
        else false
        end
      end

      def describe
        case @operator
        when :eq then "#{@metric}=#{@value.inspect}"
        when :gte then "#{@metric}>=#{@value.inspect}"
        when :lte then "#{@metric}<=#{@value.inspect}"
        when :between then "#{@metric} in #{@min.inspect}..#{@max.inspect}"
        when :null then "#{@metric} is explicit null"
        end
      end

      def to_h
        h = {metric: @metric, operator: @operator}
        case @operator
        when :eq then h[:value] = @value
        when :gte, :lte then h[:value] = @value
        when :between then h[:min] = @min, h[:max] = @max
        when :null then h[:null] = true
        end
        h
      end

      def as_json(*)
        Support.canonical_hash(to_h)
      end

      def self.coerce(spec)
        return spec if spec.is_a?(Constraint)
        if spec.is_a?(Hash)
          h = spec.transform_keys(&:to_sym)
          metric = h.delete(:metric) || :amount
          new(metric: metric, **h)
        else
          raise ArgumentError, "Cannot coerce constraint: #{spec.inspect}"
        end
      end

      def self.coerce_all(specs)
        Array(specs).map { |s| coerce(s) }
      end

      # Build constraints from friendly count/amount arguments.
      def self.from_totals(count: nil, amount: nil, count_range: nil, amount_range: nil,
                           count_min: nil, count_max: nil, amount_min: nil, amount_max: nil,
                           null: false)
        list = []
        if null
          list << new(metric: :amount, null: true)
          list << new(metric: :count, null: true)
          return list
        end
        if !count.nil?
          list << (count.is_a?(Range) ? new(metric: :count, range: count) : new(metric: :count, operator: :eq, value: count))
        elsif count_range
          list << new(metric: :count, range: count_range)
        elsif count_min || count_max
          list << new(metric: :count, operator: count_min ? :gte : :lte, value: count_min || count_max,
                      min: count_min, max: count_max)
        end
        if !amount.nil?
          list << (amount.is_a?(Range) ? new(metric: :amount, range: amount) : new(metric: :amount, operator: :eq, value: amount))
        elsif amount_range
          list << new(metric: :amount, range: amount_range)
        elsif amount_min || amount_max
          if amount_min && amount_max
            list << new(metric: :amount, operator: :between, min: amount_min, max: amount_max)
          else
            list << new(metric: :amount, operator: amount_min ? :gte : :lte, value: amount_min || amount_max)
          end
        end
        list
      end
    end
  end
end
