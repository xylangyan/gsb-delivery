# frozen_string_literal: true

module Dry
  module Schema
    class ReceivingDesk
      # Plans a correction against the currently published revision.
      #
      # The planner never calls a schema. It decides which entries are
      # withdrawn, which lines must be revalidated (changed or added lines,
      # and lines of a group whose rule version actually changed) and which
      # lines only move to a new sequence number, then hands those build
      # specs back to the desk.
      #
      # Every lookup is indexed: untouched entries and the members of
      # untouched groups or box codes are never enumerated.
      #
      # @api private
      class Correction
        # @api private
        Build = Struct.new(:entry, :raw, :group, :order, :rule_version,
                          :revalidate, keyword_init: true)

        # @api private
        Plan = Struct.new(:withdrawals, :builds, :rule_versions, :effective?,
                          keyword_init: true)

        # @api private
        def initialize(current:, lines:, order_entries:, schemas:, withdraws:,
                       changes:, moves:, rule_version_changes:, group_field:,
                       entry_field:, order_field:)
          @current = current
          @lines = lines
          @order_entries = order_entries
          @schemas = schemas
          @withdraws = withdraws
          @changes = changes
          @moves = moves
          @rule_version_changes = rule_version_changes
          @group_field = group_field
          @entry_field = entry_field
          @order_field = order_field
        end

        # @api private
        def plan
          normalize_request
          validate_targets
          validate_final_orders

          rule_versions = next_rule_versions
          builds = collect_builds(rule_versions)
          withdrawals = @withdraws.uniq

          effective = !withdrawals.empty? ||
                      builds.any?(&:revalidate) ||
                      builds.any? { |build| moved?(build) } ||
                      version_changed?

          Plan.new(withdrawals: withdrawals, builds: builds,
                   rule_versions: rule_versions, effective?: effective)
        end

        private

        # @api private
        def normalize_request
          @withdraws = @withdraws.map(&:itself)
          @moves = @moves.transform_keys(&:itself)
          @rule_version_changes = @rule_version_changes.transform_keys(&:to_s)
                                               .transform_values(&:to_s)
        end

        # @api private
        def touched_entries
          @touched_entries ||=
            (@withdraws + @moves.keys + @changes.map { |line| line.fetch(@entry_field) }).uniq
        end

        # @api private
        def touched?(entry)
          touched_entries.include?(entry)
        end

        # @api private
        def validate_targets
          unknown = (@withdraws + @moves.keys).reject { |entry| @lines.key?(entry) }
          raise ArgumentError, "unknown entry number(s): #{unknown.inspect}" unless unknown.empty?

          conflict = @withdraws.intersection(@moves.keys)
          raise ArgumentError, "entry withdrawn and moved: #{conflict.inspect}" unless conflict.empty?

          @rule_version_changes.each do |group, version|
            unless @schemas.key?(version)
              raise ArgumentError, "unknown rule version #{version.inspect} for group #{group.inspect}"
            end
          end

          @changes.each do |line|
            entry = line.fetch(@entry_field)
            if @withdraws.include?(entry)
              raise ArgumentError, "entry #{entry.inspect} is both changed and withdrawn"
            end
          end

          @changes.map { |line| line.fetch(@entry_field) }.tally.each do |entry, count|
            raise ArgumentError, "entry #{entry.inspect} appears in changes more than once" if count > 1
          end
        end

        # Only the orders introduced by this correction are inspected: the
        # untouched orders were already unique in the published revision.
        #
        # @api private
        def validate_final_orders
          changed_entries = @changes.map { |line| line.fetch(@entry_field) }
          move_only = @moves.reject { |entry, _| changed_entries.include?(entry) }
          final_orders = @changes.map { |line| line.fetch(@order_field) } + move_only.values

          final_orders.tally.each do |order, count|
            raise ArgumentError, "duplicate final sequence number #{order.inspect}" if count > 1
          end

          final_orders.uniq.each do |order|
            holder = @order_entries[order]
            next if holder.nil? || touched?(holder)

            raise ArgumentError, "duplicate final sequence number #{order.inspect}"
          end
        end

        # @api private
        def next_rule_versions
          @rule_version_changes.reduce(@current.rule_versions) do |index, (group, version)|
            current_version = HAMT.get(index, group)
            current_version == version ? index : HAMT.set(index, group, version)
          end
        end

        # @api private
        def version_changed?
          @rule_version_changes.any? do |group, version|
            HAMT.get(@current.rule_versions, group) != version
          end
        end

        # @api private
        def collect_builds(rule_versions)
          changed = @changes.map { |line| change_build(line, rule_versions) }
          changed_entries = changed.map(&:entry)

          switched = switch_builds(rule_versions, changed_entries)
          moved = move_builds(changed_entries + switched.map(&:entry))

          changed + switched + moved
        end

        # @api private
        def change_build(line, rule_versions)
          entry = line.fetch(@entry_field)
          group = line.fetch(@group_field).to_s
          old_line = @lines[entry]
          version = HAMT.get(rule_versions, group)

          revalidate = old_line.nil? ||
                       old_line.fields != line ||
                       old_line.group != group ||
                       old_line.rule_version != version

          Build.new(entry: entry, raw: line, group: group,
                    order: line.fetch(@order_field), rule_version: version,
                    revalidate: revalidate)
        end

        # @api private
        def switch_builds(rule_versions, changed_entries)
          @rule_version_changes.keys.flat_map do |group|
            version = HAMT.get(rule_versions, group)
            @current.group_lines(group).filter_map do |line|
              entry = line.entry
              next if @withdraws.include?(entry) || changed_entries.include?(entry)
              next if line.rule_version == version

              Build.new(entry: entry, raw: line.fields, group: line.group,
                        order: @moves.fetch(entry, line.order),
                        rule_version: version, revalidate: true)
            end
          end
        end

        # @api private
        def move_builds(already_built)
          @moves.reject { |entry, _| already_built.include?(entry) }
                .reject { |entry, _| @withdraws.include?(entry) }
                .filter_map do |entry, new_order|
            line = @lines.fetch(entry)
            next if line.order == new_order

            Build.new(entry: entry, raw: line.fields, group: line.group,
                      order: new_order, rule_version: line.rule_version,
                      revalidate: false)
          end
        end

        # @api private
        def moved?(build)
          @lines[build.entry]&.order != build.order
        end
      end
    end
  end
end
