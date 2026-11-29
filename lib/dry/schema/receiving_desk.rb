# frozen_string_literal: true

module Dry
  module Schema
    class ReceivingDesk
      # Workload counters. Schema validations count the per-line Dry::Schema
      # calls performed during publishes; row reads count the lines expanded
      # while paging receipts, so the per-publish and per-page work can be
      # audited independently of list size.
      #
      # @api public
      class Metrics
        # @return [Integer]
        attr_reader :validation_count

        # @return [Integer]
        attr_reader :row_read_count

        # @api private
        def initialize
          @validation_count = 0
          @row_read_count = 0
        end

        # @api private
        def record_validation!
          @validation_count += 1
        end

        # @api private
        def record_row_read!
          @row_read_count += 1
        end

        # @return [Hash{Symbol => Integer}]
        #
        # @api public
        def snapshot
          { validation_count: @validation_count, row_read_count: @row_read_count }
        end

        # @return [Hash{Symbol => Integer}] counters before the reset
        #
        # @api public
        def reset!
          snapshot.tap do
            @validation_count = 0
            @row_read_count = 0
          end
        end
      end

      # Receives supplier packing lists, validates them with per-supplier-group
      # +Dry::Schema.Params+ rule versions and publishes immutable receipts.
      #
      # @param schemas [Hash{#to_s => Dry::Schema::Processor}] rule versions
      #   keyed by rule version name
      # @param rule_versions [Hash{#to_s => #to_s}] initial rule version name
      #   per supplier group
      # @param code_field [Symbol] field holding the raw box code
      # @param converter [#call] converts a validated raw box code
      # @param group_field [Symbol] field holding the supplier group
      # @param entry_field [Symbol] field holding the fixed entry number
      # @param order_field [Symbol] field holding the ordering sequence number
      #
      # @api public
      def initialize(schemas:, rule_versions:, code_field: :code,
                     converter: :to_i.to_proc, group_field: :group,
                     entry_field: :entry, order_field: :order)
        @schemas = schemas.transform_keys(&:to_s)
        @initial_rule_versions = normalize_versions(rule_versions)
        @initial_groups = rule_versions.keys.map(&:to_s)
        validate_initial_versions
        @code_field = code_field
        @converter = converter
        @group_field = group_field
        @entry_field = entry_field
        @order_field = order_field

        @metrics = Metrics.new
        @lines = {}
        @entry_orders = {}
        @order_entries = {}
        @receipts = {}
        @current = nil
        @received = false
      end

      # @return [Metrics]
      #
      # @api public
      attr_reader :metrics

      # Receives an initial packing list. Every line is validated exactly
      # once; this is the only operation allowed to read the whole list.
      #
      # @param lines [Array<Hash>]
      # @return [Receipt] the published receipt
      #
      # @api public
      def receive(lines)
        raise ArgumentError, "initial packing list was already received" if @received

        entries = lines.map { |line| normalize(line) }
        validate_unique(entries, @entry_field, "entry number")
        validate_unique(entries, @order_field, "sequence number")

        built = entries.map { |entry| validate_line(entry, version_for(entry)) }
        built.each do |line|
          @lines[line.entry] = line
          @entry_orders[line.entry] = line.order
          @order_entries[line.order] = line.entry
        end

        @current = Revision.seed(number: 1, lines: built,
                                 rule_versions: @initial_rule_versions,
                                 rng: Random.new(1))
        publish_current
        @received = true
        latest_receipt
      end

      # Applies a correction and publishes a new receipt when it is effective.
      #
      # Only withdrawn, changed, added or moved lines and lines whose group
      # actually switched rule version are touched; every other line keeps its
      # cached {Line}, converted code and duplicate membership.
      #
      # @param withdraws [Array] entry numbers to remove
      # @param changes [Array<Hash>] changed or added lines, each carrying the
      #   final sequence number
      # @param moves [Hash] entry number to new sequence number
      # @param rule_version_changes [Hash{#to_s => #to_s}] supplier group to
      #   new rule version name
      # @return [Receipt, nil] the new receipt, or +nil+ when the correction
      #   changes nothing
      #
      # @api public
      def correct(withdraws: [], changes: [], moves: {}, rule_version_changes: {})
        raise ArgumentError, "receive the initial packing list first" unless @received

        plan = Correction.new(
          current: @current,
          lines: @lines,
          order_entries: @order_entries,
          schemas: @schemas,
          withdraws: withdraws,
          changes: changes.map { |line| normalize(line) },
          moves: moves,
          rule_version_changes: rule_version_changes,
          group_field: @group_field,
          entry_field: @entry_field,
          order_field: @order_field
        ).plan

        return nil unless plan.effective?

        actions = withdrawal_actions(plan.withdrawals) + build_actions(plan.builds)
        @current = Revision.derive(previous: @current, number: @current.number + 1,
                                   rule_versions: plan.rule_versions,
                                   actions: actions,
                                   rng: Random.new(@current.number + 1))
        apply_scratch!(actions)
        publish_current
      end

      # @return [Receipt] the most recently published receipt
      #
      # @api public
      def latest_receipt
        @receipts.fetch(@current.number)
      end

      # @param revision_number [Integer]
      # @return [Receipt]
      #
      # @api public
      def receipt(revision_number)
        @receipts.fetch(revision_number)
      end

      private

      # @api private
      def normalize_versions(versions)
        versions.reduce(HAMT.empty) do |index, (group, version)|
          group = group.to_s
          version = version.to_s
          HAMT.get(index, group) == version ? index : HAMT.set(index, group, version)
        end
      end

      # @api private
      def normalize(line)
        line.each_with_object({}) { |(key, value), memo| memo[key.to_sym] = value }
      end

      # @api private
      def validate_unique(entries, field, label)
        entries.map { |entry| entry.fetch(field) }.tally.each do |value, count|
          raise ArgumentError, "duplicate #{label} #{value.inspect}" if count > 1
        end
      end

      # @api private
      def validate_initial_versions
        @initial_groups.each do |group|
          version = HAMT.get(@initial_rule_versions, group)
          unless @schemas.key?(version)
            raise ArgumentError,
                  "unknown rule version #{version.inspect} for group #{group.inspect}"
          end
        end
      end

      # @api private
      def version_for(entry)
        group = entry.fetch(@group_field).to_s
        HAMT.get(@current ? @current.rule_versions : @initial_rule_versions, group)
      end

      # @api private
      def validate_line(entry, rule_version)
        schema = @schemas.fetch(rule_version)
        @metrics.record_validation!
        result = schema.call(entry)

        Line.new(
          entry: entry.fetch(@entry_field),
          group: entry.fetch(@group_field).to_s,
          order: entry.fetch(@order_field),
          fields: entry,
          rule_version: rule_version,
          valid: result.success?,
          errors: result.errors.to_h,
          converted_code: result.success? ? @converter.call(entry.fetch(@code_field)) : nil
        )
      end

      # @api private
      def withdrawal_actions(entries)
        entries.map do |entry|
          Action.new(entry: entry, old_order: @entry_orders.fetch(entry),
                     old_line: @lines.fetch(entry), line: nil)
        end
      end

      # @api private
      def build_actions(builds)
        builds.filter_map do |build|
          old_line = @lines[build.entry]
          old_order = @entry_orders[build.entry]
          line =
            if build.revalidate
              validate_line(build.raw, build.rule_version)
            else
              rebuild_moved_line(old_line, build.order)
            end

          next if old_line && same_line?(old_line, line) && old_order == line.order

          Action.new(entry: build.entry, old_order: old_order,
                     old_line: old_line, line: line)
        end
      end

      # @api private
      def same_line?(old_line, line)
        old_line.fields == line.fields &&
          old_line.group == line.group &&
          old_line.rule_version == line.rule_version &&
          old_line.valid? == line.valid? &&
          old_line.errors == line.errors &&
          old_line.converted_code == line.converted_code &&
          old_line.order == line.order
      end

      # @api private
      def rebuild_moved_line(line, new_order)
        Line.new(entry: line.entry, group: line.group, order: new_order,
                 fields: line.fields, rule_version: line.rule_version,
                 valid: line.valid?, errors: line.errors,
                 converted_code: line.converted_code)
      end

      # Updates only the scratch entries touched by the published actions, so
      # the next correction can locate lines and orders without enumerating
      # the cached revision.
      #
      # @api private
      def apply_scratch!(actions)
        actions.each do |action|
          if action.withdraw?
            @lines.delete(action.entry)
            @entry_orders.delete(action.entry)
            @order_entries.delete(action.old_order)
          else
            @lines[action.entry] = action.line
            if action.old_order && action.old_order != action.line.order
              @order_entries.delete(action.old_order)
            end
            @entry_orders[action.entry] = action.line.order
            @order_entries[action.line.order] = action.entry
          end
        end
      end

      # @api private
      def publish_current
        receipt = Receipt.new(@current, @metrics)
        @receipts[@current.number] = receipt
        receipt
      end
    end
  end
end
