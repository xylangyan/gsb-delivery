module Rover
  # Maintains grouped counts and subtotals incrementally.
  #
  # The initial state is built with one pass over the data frame. Later
  # corrections are applied to the specific row indexes that changed: only the
  # groups owning those rows are adjusted, so confirmed-unaffected groups are
  # never re-read from the detail.
  #
  # Result rows use the same key columns, `count` and `sum_<value>` naming and
  # the same first-appearance ordering as `DataFrame#group`. Ordering is derived
  # from the smallest current row index of each group, which stays correct when
  # a row moves into a group that did not exist before.
  class IncrementalGroup
    attr_reader :df, :columns, :value

    def initialize(df, columns, value: nil)
      @df = df
      @columns = Array(columns).flatten.map(&:to_s)
      @value = value&.to_s
      check_columns

      @key_vectors = @columns.map { |column| @df[column] }
      @value_vector = @value ? @df[@value] : nil
      build_state!
    end

    def sync!(indices = nil)
      ensure_current!
      changed_indexes = indices.nil? ? (0...@df.size).to_a : Array(indices).flatten
      changed_indexes.each do |index|
        index = index.to_i
        next unless index >= 0 && index < @df.size

        current_key = key_at(index)
        current_value = contribution_at(index)
        previous_key = @row_keys[index]
        previous_value = @row_values[index]
        next if current_key == previous_key && current_value == previous_value

        remove_contribution(index, previous_key, previous_value)
        add_contribution(index, current_key, current_value)
        @row_keys[index] = current_key
        @row_values[index] = current_value
      end
      self
    end
    alias_method :refresh!, :sync!

    def count_df
      ensure_current!
      DataFrame.new(ordered_keys.map { |key| key_row(key).merge("count" => @members[key].size) })
    end

    def sum_df
      ensure_current!
      raise ArgumentError, "No value column given" if @value.nil?

      DataFrame.new(
        ordered_keys.map { |key| key_row(key).merge("sum_#{@value}" => @sums[key]) }
      )
    end

    def to_df
      ensure_current!
      rows = ordered_keys.map do |key|
        row = key_row(key).merge("count" => @members[key].size)
        row["sum_#{@value}"] = @sums[key] if @value
        row
      end
      DataFrame.new(rows)
    end
    alias_method :subtotals, :to_df

    def to_h
      ensure_current!
      ordered_keys.to_h do |key|
        stats = {"count" => @members[key].size}
        stats["sum_#{@value}"] = @sums[key] if @value
        [key_to_hash(key), stats]
      end
    end

    def group_keys
      ensure_current!
      ordered_keys.map { |key| key_to_hash(key) }
    end

    private

    def build_state!
      @members = {}
      @sums = {}
      @row_keys = Array.new(@df.size)
      @row_values = Array.new(@df.size)

      @df.size.times do |index|
        key = key_at(index)
        contribution = contribution_at(index)
        add_contribution(index, key, contribution)
        @row_keys[index] = key
        @row_values[index] = contribution
      end
    end

    # A frame may replace a grouping or value column directly
    # (`frame[:location] = new_values`). In that case the tracked vectors are
    # different objects and the whole bookkeeping is rebuilt from the frame's
    # current columns; in-place cell edits keep the same vectors and use deltas.
    def ensure_current!
      key_vectors_changed =
        @columns.each_with_index.any? { |column, position| !@df[column].equal?(@key_vectors[position]) }
      value_vector_changed = @value && !@df[@value].equal?(@value_vector)
      return unless key_vectors_changed || value_vector_changed

      @key_vectors = @columns.map { |column| @df[column] }
      @value_vector = @value ? @df[@value] : nil
      build_state!
    end

    def check_columns
      raise ArgumentError, "No columns given" if @columns.empty?

      missing_keys = @columns - @df.keys
      raise ArgumentError, "Missing keys: #{missing_keys.join(", ")}" if missing_keys.any?

      if @value && !@df.include?(@value)
        raise KeyError.new("Missing column: #{@value}", receiver: self, key: @value)
      end
    end

    def key_at(index)
      @columns.map { |column| @df[column][index] }.freeze
    end

    def contribution_at(index)
      return 0 if @value.nil?

      cell = @df[@value][index]
      cell.nil? ? 0 : cell
    end

    def add_contribution(index, key, contribution)
      members = @members[key] ||= {}
      members[index] = true
      @sums[key] = (@sums[key] || 0) + contribution if @value
    end

    def remove_contribution(index, key, contribution)
      members = @members[key]
      return unless members

      members.delete(index)
      if members.empty?
        @members.delete(key)
        @sums.delete(key)
      elsif @value
        @sums[key] -= contribution
      end
    end

    def ordered_keys
      @members.keys.sort_by { |key| @members[key].keys.min }
    end

    def key_row(key)
      row = {}
      @columns.each_with_index { |column, position| row[column] = key[position] }
      row
    end

    def key_to_hash(key)
      key_row(key)
    end
  end
end
