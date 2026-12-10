# frozen_string_literal: true

require_relative "hash_transformations"

module Dry
  module Transformer
    # Compares two ordered +rename_keys+ chains over every column shape accepted
    # by an input pattern, without materializing the Cartesian product of columns.
    #
    # The analysis mirrors {HashTransformations.rename_keys} exactly, including
    # Ruby Hash insertion order, collision overwrites and identity renames that
    # delete and re-insert a key. A binary decision diagram represents all possible
    # presence masks while symbolic rank and provenance expressions track output
    # order and the original column that supplied each value.
    #
    # @api public
    module RenameKeysComparison
      BddFalse = 0
      BddTrue = 1

      # A minimal ordered binary decision diagram over the declared column variables.
      #
      # @api private
      class Bdd
        attr_reader :variable_count, :nodes

        def initialize(variable_count)
          @variable_count = variable_count
          @nodes = [nil, nil]
          @unique = {}
          @intersect_cache = {}
          @neg_cache = {}
        end

        def variable(index)
          make_node(index, BddFalse, BddTrue)
        end

        def negate(id)
          return BddTrue if id == BddFalse
          return BddFalse if id == BddTrue

          cache_key = [:negate, id]
          return @neg_cache[cache_key] if @neg_cache.key?(cache_key)

          variable, low, high = @nodes[id]
          result = make_node(variable, negate(low), negate(high))
          @neg_cache[cache_key] = result
        end
        alias neg negate

        def intersect(left, right)
          return BddFalse if left == BddFalse || right == BddFalse
          return left if right == BddTrue
          return right if left == BddTrue

          cache_key = [left, right].sort
          cached = @intersect_cache[cache_key]
          return cached if cached

          left_variable, left_low, left_high = @nodes[left]
          right_variable, right_low, right_high = @nodes[right]

          result =
            if left_variable < right_variable
              make_node(left_variable, intersect(left_low, right), intersect(left_high, right))
            elsif right_variable < left_variable
              make_node(right_variable, intersect(left, right_low), intersect(left, right_high))
            else
              make_node(
                left_variable,
                intersect(left_low, right_low),
                intersect(left_high, right_high)
              )
            end

          @intersect_cache[cache_key] = result
        end

        def union(left, right)
          negate(intersect(negate(left), negate(right)))
        end

        def xor(left, right)
          union(intersect(left, negate(right)), intersect(negate(left), right))
        end

        def iff(left, right)
          negate(xor(left, right))
        end

        def implies(antecedent, consequent)
          union(negate(antecedent), consequent)
        end

        def evaluate(id, mask)
          current = id

          while current != BddTrue && current != BddFalse
            variable, low, high = @nodes[current]
            bit = (mask >> variable) & 1
            current = bit == 1 ? high : low
          end

          current == BddTrue
        end

        # Returns a satisfying mask that keeps every variable not encountered on
        # the chosen path present. This prefers the fullest legal shape while still
        # following the BDD's satisfying decisions.
        def maximal_assignment(id)
          values = Array.new(@variable_count, true)
          current = id

          while current != BddTrue && current != BddFalse
            variable, low, high = @nodes[current]

            if high != BddFalse
              values[variable] = true
              current = high
            else
              values[variable] = false
              current = low
            end
          end

          mask = 0
          values.each_with_index do |present, index|
            mask |= (1 << index) if present
          end
          mask
        end

        private

        def make_node(variable, low, high)
          return low if low == high

          key = [variable, low, high]
          existing = @unique[key]
          return existing if existing

          id = @nodes.size
          @nodes << [variable, low, high]
          @unique[key] = id
          id
        end
      end

      # Declared columns and the presence constraints a cleaning station accepts.
      #
      # @api public
      class Pattern
        attr_reader :columns, :required, :optional, :co_occurrences, :mutual_exclusions

        def initialize(
          columns,
          required: [],
          optional: nil,
          co_occur: [],
          mutually_exclusive: [],
          co_occurrences: nil,
          mutual_exclusions: nil,
          exclusive: nil
        )
          @columns = columns.dup.freeze
          @index = {}
          @columns.each_with_index do |column, index|
            if @index.key?(column)
              raise ArgumentError, "duplicate original column key: #{column.inspect}"
            end
            @index[column] = index
          end

          @required = normalize_columns(required, :required)
          optional_values = optional.nil? ? @columns.reject { |column| @required.include?(column) } : Array(optional)
          @optional = normalize_columns(optional_values, :optional)
          @co_occurrences = normalize_pairs(co_occurrences || co_occur, :co_occur)
          @mutual_exclusions = normalize_pairs(
            mutual_exclusions || mutually_exclusive || exclusive,
            :mutually_exclusive
          )

          validate_classification!
        end

        def index_of(column)
          @index.fetch(column) do
            raise ArgumentError, "column is not part of the declared original order: #{column.inspect}"
          end
        end

        def to_bdd(bdd)
          expression = BddTrue

          @required.each do |column|
            expression = bdd.intersect(expression, bdd.variable(index_of(column)))
          end

          @co_occurrences.each do |left, right|
            expression = bdd.intersect(
              expression,
              bdd.iff(bdd.variable(index_of(left)), bdd.variable(index_of(right)))
            )
          end

          @mutual_exclusions.each do |left, right|
            forbidden = bdd.intersect(bdd.variable(index_of(left)), bdd.variable(index_of(right)))
            expression = bdd.intersect(expression, bdd.negate(forbidden))
          end

          expression
        end

        # A human-readable explanation for a pattern whose Boolean constraints
        # have no satisfying column mask.
        def contradiction_reason
          parent = (0...@columns.size).to_a

          find_root = lambda do |index|
            if parent[index] == index
              index
            else
              parent[index] = find_root.call(parent[index])
            end
          end

          union = lambda do |left, right|
            left_root = find_root.call(left)
            right_root = find_root.call(right)
            parent[right_root] = left_root if left_root != right_root
          end

          @co_occurrences.each { |left, right| union.call(index_of(left), index_of(right)) }

          forced = Array.new(@columns.size, false)
          @required.each { |column| forced[find_root.call(index_of(column))] = true }

          @mutual_exclusions.each do |left, right|
            left_index = index_of(left)
            right_index = index_of(right)
            left_root = find_root.call(left_index)
            right_root = find_root.call(right_index)

            if left_root == right_root
              return "输入模式无解：#{label(left)} 与 #{label(right)} 被声明为同现，但又要求互斥。"
            end

            if forced[left_root] && forced[right_root]
              return "输入模式无解：必有列 #{label(left)} 与必有列 #{label(right)} 被要求互斥。"
            end
          end

          nil
        end

        def to_h
          {
            columns: @columns,
            required: @required,
            optional: @optional,
            co_occurrences: @co_occurrences,
            mutual_exclusions: @mutual_exclusions
          }
        end

        private

        def label(column)
          column.inspect
        end

        def normalize_columns(values, name)
          Array(values).map do |column|
            index_of(column)
            column
          end.uniq(&:hash)
        rescue ArgumentError => error
          raise ArgumentError, "invalid #{name} column: #{error.message}"
        end

        def normalize_pairs(values, name)
          entries = Array(values)

          if single_pair?(entries)
            entries = [entries]
          end

          entries.map do |pair|
            pair = Array(pair)
            if pair.size != 2
              raise ArgumentError, "#{name} constraint must contain exactly two columns: #{pair.inspect}"
            end

            pair.each { |column| index_of(column) }
            [pair[0], pair[1]]
          end
        end

        def single_pair?(entries)
          entries.size == 2 &&
            entries.all? { |entry| entry.is_a?(String) || entry.is_a?(Symbol) }
        end

        def validate_classification!
          overlap = @required & @optional
          return if overlap.empty?

          raise ArgumentError, "columns cannot be both required and optional: #{overlap.inspect}"
        end
      end

      # An ordered chain of native +rename_keys+ mappings. Group boundaries are
      # retained for replay; flattened rules are used by the symbolic model.
      #
      # @api private
      class Chain
        attr_reader :source, :steps, :rules

        def initialize(source, steps)
          @source = source
          @steps = steps
          @rules = steps.flat_map(&:to_a)
          validate_keys!
        end

        def self.coerce(source)
          return source if source.is_a?(Chain)

          steps = normalize_steps(source)
          new(source, steps)
        end

        def execute(row)
          @steps.reduce(row) do |current, mapping|
            HashTransformations.rename_keys(current, mapping)
          end
        end

        private

        def self.normalize_steps(source)
          case source
          when Hash
            [source]
          when Array
            if source.empty?
              []
            elsif source.all? { |step| step.is_a?(Hash) }
              source
            elsif source.all? { |step| step.is_a?(Array) && pair_like?(step) }
              source.map { |from, to| { from => to } }
            elsif source.all? { |step| step.is_a?(Array) } && source.all? { |step| step.all? { |entry| entry.is_a?(Array) && pair_like?(entry) } }
              source.map { |pairs| pairs.to_h }
            else
              raise ArgumentError, "rename chain must be a Hash, an array of Hash mappings, or ordered [from, to] pairs"
            end
          else
            raise ArgumentError, "rename chain must be a Hash or an ordered array of rename mappings"
          end
        end

        def self.pair_like?(pair)
          pair.size == 2 &&
            (pair[0].is_a?(String) || pair[0].is_a?(Symbol)) &&
            (pair[1].is_a?(String) || pair[1].is_a?(Symbol))
        end

        def validate_keys!
          @rules.each do |from, to|
            unless (from.is_a?(String) || from.is_a?(Symbol)) &&
                   (to.is_a?(String) || to.is_a?(Symbol))
              raise ArgumentError, "rename keys must be strings or symbols: #{[from, to].inspect}"
            end
          end
        end
      end

      # Exact symbolic execution of one rename chain over all presence masks.
      #
      # @api private
      class SymbolicChain
        attr_reader :states, :keys

        def initialize(chain, columns, bdd)
          @chain = chain
          @columns = columns
          @bdd = bdd
          @column_count = columns.size
          @rank_count = @column_count + chain.rules.size
          @states = {}

          columns.each_with_index do |column, index|
            @states[column] = initial_state(index)
          end

          chain.rules.each_with_index do |(from, to), rule_index|
            apply_rule(from, to, @column_count + rule_index)
          end

          @keys = @states.keys
        end

        def signature(mask)
          entries = []

          @states.each do |key, state|
            next unless @bdd.evaluate(state[:exists], mask)

            source_index = state[:sources].index { |expression| @bdd.evaluate(expression, mask) }
            rank = state[:ranks].index { |expression| @bdd.evaluate(expression, mask) }

            raise "symbolic rename state did not select a source for #{key.inspect}" if source_index.nil?
            raise "symbolic rename state did not select an order rank for #{key.inspect}" if rank.nil?

            entries << [rank, key, source_index]
          end

          entries.sort_by { |rank, _key, _source| rank }.map { |_rank, key, source| [key, source] }
        end

        private

        def initial_state(index)
          {
            exists: @bdd.variable(index),
            sources: Array.new(@column_count) { |source_index| source_index == index ? BddTrue : BddFalse },
            ranks: Array.new(@rank_count) { |rank| rank == index ? BddTrue : BddFalse }
          }
        end

        def blank_state
          {
            exists: BddFalse,
            sources: Array.new(@column_count, BddFalse),
            ranks: Array.new(@rank_count, BddFalse)
          }
        end

        def state_for(key)
          @states[key] ||= blank_state
        end

        def same_key?(left, right)
          left.eql?(right)
        end

        def apply_rule(from, to, event_rank)
          source_state = state_for(from)
          destination_state = state_for(to)
          fire = source_state[:exists]
          same_key = same_key?(from, to)

          destination_existence_before_delete = same_key ? BddFalse : destination_state[:exists]
          insert_at_end = @bdd.intersect(fire, @bdd.negate(destination_existence_before_delete))

          new_exists =
            if same_key
              fire
            else
              @bdd.union(destination_state[:exists], fire)
            end

          new_sources = Array.new(@column_count) do |source_index|
            from_source = @bdd.intersect(fire, source_state[:sources][source_index])
            unchanged_source = @bdd.intersect(@bdd.negate(fire), destination_state[:sources][source_index])
            @bdd.union(from_source, unchanged_source)
          end

          new_ranks = Array.new(@rank_count) do |rank|
            inserted_rank = rank == event_rank ? insert_at_end : BddFalse
            preserved_rank = @bdd.intersect(@bdd.negate(insert_at_end), destination_state[:ranks][rank])
            @bdd.union(inserted_rank, preserved_rank)
          end

          @states[to] = {
            exists: new_exists,
            sources: new_sources,
            ranks: new_ranks
          }

          return if same_key

          source_entry = @states[from]
          @states[from] = source_entry.merge(exists: BddFalse)
        end
      end

      # Builds a BDD predicate describing exact equality of two ordered output
      # hashes: same output key set, same pairwise key order and same origin for
      # every key. Pairwise order avoids materializing a position/count BDD for
      # every column.
      #
      # @api private
      class OutputEquivalence
        def initialize(bdd, column_count, old_model, new_model)
          @bdd = bdd
          @column_count = column_count
          @old_model = old_model
          @new_model = new_model
          @keys = union_keys(old_model, new_model)
          @rank_less_cache = {}
        end

        def predicate
          equivalence = BddTrue

          @keys.each do |key|
            old_exists = exists(@old_model, key)
            new_exists = exists(@new_model, key)

            equivalence = @bdd.intersect(
              equivalence,
              @bdd.iff(old_exists, new_exists)
            )
            equivalence = @bdd.intersect(
              equivalence,
              source_agreement(key, old_exists, new_exists)
            )
          end

          @keys.each_with_index do |left, left_index|
            ((left_index + 1)...@keys.size).each do |right_index|
              right = @keys[right_index]
              equivalence = @bdd.intersect(
                equivalence,
                order_agreement(left, right)
              )
            end
          end

          equivalence
        end

        private

        def union_keys(old_model, new_model)
          keys = []

          [old_model.keys, new_model.keys].each do |model_keys|
            model_keys.each do |key|
              keys << key unless keys.any? { |existing| same_key?(existing, key) }
            end
          end

          keys
        end

        def source_agreement(key, old_exists, new_exists)
          both_present = @bdd.intersect(old_exists, new_exists)
          source_match = BddFalse

          @column_count.times do |source_index|
            old_source = source_expression(@old_model, key, source_index)
            new_source = source_expression(@new_model, key, source_index)
            source_match = @bdd.union(
              source_match,
              @bdd.intersect(old_source, new_source)
            )
          end

          @bdd.implies(both_present, source_match)
        end

        def order_agreement(left, right)
          all_present = [
            exists(@old_model, left),
            exists(@old_model, right),
            exists(@new_model, left),
            exists(@new_model, right)
          ].reduce(BddTrue) { |expression, presence| @bdd.intersect(expression, presence) }

          old_order = rank_less_than(@old_model, left, right)
          new_order = rank_less_than(@new_model, left, right)
          order_matches = @bdd.iff(old_order, new_order)

          @bdd.implies(all_present, order_matches)
        end

        def exists(model, key)
          state = model.states[key]
          state ? state[:exists] : BddFalse
        end

        def source_expression(model, key, source_index)
          state = model.states[key]
          state ? state[:sources][source_index] : BddFalse
        end

        def rank_less_than(model, left, right)
          cache_key = [model, left, right]
          return @rank_less_cache[cache_key] if @rank_less_cache.key?(cache_key)

          left_cases = sparse_rank_cases(model, left)
          right_cases = sparse_rank_cases(model, right)
          expression = BddFalse

          left_cases.each do |left_rank_expression, left_rank|
            right_cases.each do |right_rank_expression, right_rank|
              next if left_rank >= right_rank

              expression = @bdd.union(
                expression,
                @bdd.intersect(left_rank_expression, right_rank_expression)
              )
            end
          end

          @rank_less_cache[cache_key] = expression
        end

        def sparse_rank_cases(model, key)
          state = model.states[key]
          return [] unless state

          state[:ranks].each_with_index.reject do |rank_expression, _rank|
            rank_expression == BddFalse
          end
        end

        def same_key?(left, right)
          left.eql?(right)
        end
      end

      # A concrete, native-executed counterexample for a shape mismatch.
      #
      # @api public
      class Witness
        attr_reader :mask, :original_row, :old_output, :new_output, :lineage_old, :lineage_new, :differences

        def initialize(mask, original_row, old_output, new_output, lineage_old, lineage_new, differences)
          @mask = mask
          @original_row = original_row
          @old_output = old_output
          @new_output = new_output
          @lineage_old = lineage_old
          @lineage_new = lineage_new
          @differences = differences
        end

        def present_columns
          @original_row.keys
        end

        def replay_script
          <<~RUBY
            require "dry-transformer"

            columns = #{present_columns.inspect}
            original_row = #{@original_row.inspect}
            old_chain = #{@old_chain_source.inspect}
            new_chain = #{@new_chain_source.inspect}

            rename = ->(chain, row) {
              chain.reduce(row) do |current, mapping|
                Dry::Transformer::HashTransformations.rename_keys(current, mapping)
              end
            }

            old_result = rename.call(old_chain, original_row)
            new_result = rename.call(new_chain, original_row)
          RUBY
        end

        def attach_chain_sources(old_source, new_source)
          @old_chain_source = old_source
          @new_chain_source = new_source
          self
        end

        def to_h
          {
            mask: @mask,
            present_columns: present_columns,
            original_row: @original_row,
            old_output: @old_output,
            new_output: @new_output,
            lineage_old: @lineage_old,
            lineage_new: @lineage_new,
            differences: @differences,
            replay_script: replay_script
          }
        end
      end

      # The result of a replacement comparison.
      #
      # @api public
      class Result
        attr_reader :status, :reason, :pattern, :witness, :old_chain, :new_chain, :stats

        def initialize(status, pattern:, old_chain:, new_chain:, reason: nil, witness: nil, stats: {})
          @status = status
          @pattern = pattern
          @old_chain = old_chain
          @new_chain = new_chain
          @reason = reason
          @witness = witness
          @stats = stats
        end

        def compatible?
          @status == :compatible
        end

        def incompatible?
          @status == :incompatible
        end

        def invalid_pattern?
          @status == :invalid_pattern
        end

        def replaceable?
          compatible?
        end

        def verdict
          @status
        end

        def to_h
          {
            status: @status,
            compatible: compatible?,
            reason: @reason,
            pattern: @pattern&.to_h,
            witness: @witness&.to_h,
            stats: @stats
          }
        end
      end

      # Runs the symbolic equivalence check and produces native replay evidence.
      #
      # @api public
      class Comparator
        def initialize(old_chain, new_chain, pattern, witness_value_builder: nil)
          @old_chain_input = old_chain
          @new_chain_input = new_chain
          @pattern = pattern
          @witness_value_builder = witness_value_builder || ->(_index, column) { column }
        end

        def call
          bdd = Bdd.new(@pattern.columns.size)
          mode = @pattern.to_bdd(bdd)

          if mode == BddFalse
            reason = @pattern.contradiction_reason || "输入模式的必有、同现和互斥约束没有任何合法列组合。"
            return Result.new(
              :invalid_pattern,
              pattern: @pattern,
              old_chain: nil,
              new_chain: nil,
              reason: reason,
              stats: stats({ mode_satisfiable: false })
            )
          end

          old_chain = Chain.coerce(@old_chain_input)
          new_chain = Chain.coerce(@new_chain_input)
          old_model = SymbolicChain.new(old_chain, @pattern.columns, bdd)
          new_model = SymbolicChain.new(new_chain, @pattern.columns, bdd)
          equivalence = OutputEquivalence.new(
            bdd,
            @pattern.columns.size,
            old_model,
            new_model
          ).predicate
          mismatch = bdd.negate(equivalence)
          search = bdd.intersect(mode, mismatch)

          stats = stats(
            mode_satisfiable: true,
            column_count: @pattern.columns.size,
            old_rule_count: old_chain.rules.size,
            new_rule_count: new_chain.rules.size,
            old_key_count: old_model.keys.size,
            new_key_count: new_model.keys.size,
            bdd_node_count: bdd.nodes.size
          )

          if search == BddFalse
            return Result.new(
              :compatible,
              pattern: @pattern,
              old_chain: old_chain,
              new_chain: new_chain,
              stats: stats
            )
          end

          mask = bdd.maximal_assignment(search)
          original_row = build_row(mask)
          old_output = old_chain.execute(original_row)
          new_output = new_chain.execute(original_row)
          lineage_old = old_model.signature(mask)
          lineage_new = new_model.signature(mask)
          differences = build_differences(lineage_old, lineage_new)

          witness = Witness.new(
            mask,
            original_row,
            old_output,
            new_output,
            lineage_old,
            lineage_new,
            differences
          ).attach_chain_sources(old_chain.source, new_chain.source)

          Result.new(
            :incompatible,
            pattern: @pattern,
            old_chain: old_chain,
            new_chain: new_chain,
            witness: witness,
            stats: stats.merge(witness_mask: mask)
          )
        end

        private

        def stats(extra)
          {
            algorithm: :pairwise_order_lineage_bdd,
            enumerated_shapes: 0
          }.merge(extra)
        end

        def build_row(mask)
          row = {}

          @pattern.columns.each_with_index do |column, index|
            next if ((mask >> index) & 1).zero?

            row[column] = @witness_value_builder.call(index, column)
          end

          row
        end

        def build_differences(old_lineage, new_lineage)
          positions = [old_lineage.size, new_lineage.size].max
          differences = []

          positions.times do |position|
            old_entry = old_lineage[position]
            new_entry = new_lineage[position]

            next if lineage_entry_equal?(old_entry, new_entry)

            differences << {
              position: position,
              kind: difference_kind(old_entry, new_entry),
              old_key: old_entry&.first,
              old_source_index: old_entry&.last,
              old_source_column: source_column(old_entry),
              new_key: new_entry&.first,
              new_source_index: new_entry&.last,
              new_source_column: source_column(new_entry)
            }
          end

          differences
        end

        def lineage_entry_equal?(left, right)
          return false if left.nil? || right.nil?
          same_key?(left.first, right.first) && left.last == right.last
        end

        def difference_kind(old_entry, new_entry)
          if old_entry.nil? || new_entry.nil?
            :output_length
          elsif !same_key?(old_entry.first, new_entry.first)
            :output_key_or_order
          else
            :source_column
          end
        end

        def source_column(entry)
          return nil if entry.nil?

          @pattern.columns[entry.last]
        end

        def same_key?(left, right)
          left.eql?(right)
        end
      end

      # Builds a {Pattern} and runs {Comparator}.
      #
      # @example
      #   result = Dry::Transformer::RenameKeysComparison.compare(
      #     [{ a: :u, c: :u }, { u: :x, b: :x }],
      #     [{ a: :x, b: :x, c: :x }],
      #     [:a, :b, :c],
      #     required: [:c],
      #     optional: [:a, :b]
      #   )
      #
      #   result.compatible? # => false
      #   result.witness.original_row # => { a: :a, b: :b, c: :c }
      #
      # @api public
      def compare(old_chain, new_chain, columns = nil, mode = nil, **options)
        columns ||= options.delete(:columns)
        mode ||= options.delete(:mode)
        pattern_options = extract_pattern_options(mode, options)
        pattern =
          if pattern_options.is_a?(Pattern)
            pattern_options
          else
            Pattern.new(columns, **pattern_options)
          end

        Comparator.new(
          old_chain,
          new_chain,
          pattern,
          witness_value_builder: options[:witness_value_builder]
        ).call
      end
      module_function :compare

      def self.extract_pattern_options(mode, options)
        merged = options.dup
        merged.delete(:witness_value_builder)

        case mode
        when nil
          merged
        when Pattern
          mode
        when Hash
          mode.merge(merged)
        else
          raise ArgumentError, "mode must be a Pattern or Hash"
        end
      end

      # Convenience alias for callers that prefer the comparator noun.
      def self.compare_rename_keys(old_chain, new_chain, columns, mode = nil, **options)
        compare(old_chain, new_chain, columns, mode, **options)
      end
    end

    RenameKeysComparator = RenameKeysComparison::Comparator

    def self.compare_rename_keys(old_chain, new_chain, columns, mode = nil, **options)
      RenameKeysComparison.compare(old_chain, new_chain, columns, mode, **options)
    end
  end
end
