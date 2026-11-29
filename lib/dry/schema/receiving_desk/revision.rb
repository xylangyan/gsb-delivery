# frozen_string_literal: true

module Dry
  module Schema
    class ReceivingDesk
      # One published state of a packing list.
      #
      # A revision is a bundle of persistent structures shared with its
      # previous revision:
      #
      # - an order treap keyed by sequence number whose payload is the frozen
      #   {Line},
      # - a HAMT from converted box code to the membership treap,
      # - a HAMT from supplier group to its membership treap,
      # - a HAMT from supplier group to its rule version.
      #
      # A correction rewrites only the treap paths and HAMT paths of the
      # touched entries, codes and groups, so old revisions remain fully
      # pageable without copying untouched rows.
      #
      # @api private
      class Revision
        # @return [Integer]
        attr_reader :number

        # @return [HAMT] supplier group to rule version
        attr_reader :rule_versions

        # @return [Revision, nil]
        attr_reader :previous

        # @api private
        attr_reader :order_root, :code_index, :group_index

        # @api private
        def initialize(number:, order_root:, code_index:, group_index:,
                       rule_versions:, previous:)
          @number = number
          @order_root = order_root
          @code_index = code_index
          @group_index = group_index
          @rule_versions = rule_versions
          @previous = previous
          freeze
        end

        # @api private
        def self.seed(number:, lines:, rule_versions:, rng:)
          order_root = nil
          code_index = HAMT.empty
          group_index = HAMT.empty

          lines.each do |line|
            order_root = Treap.insert(order_root, line.order, line, rng)
            group_index = insert_member(group_index, line.group, line, rng)
            next unless line.valid?

            code = line.converted_code
            code_index = insert_member(code_index, code, line, rng)
          end

          new(number: number, order_root: order_root, code_index: code_index,
              group_index: group_index, rule_versions: rule_versions, previous: nil)
        end

        # Builds the next revision. Every action already carries the frozen
        # {Line} to publish (or +nil+ for a withdrawal); no schema validation
        # happens here.
        #
        # Removals are applied before insertions so sequence numbers freed by
        # a withdrawal or a move never collide with the new positions inside
        # the same correction.
        #
        # @api private
        def self.derive(previous:, number:, rule_versions:, actions:, rng:)
          order_root = previous.order_root
          code_index = previous.code_index
          group_index = previous.group_index

          actions.each do |action|
            next unless action.old_order

            order_root = Treap.delete(order_root, action.old_order)
            old_line = action.old_line
            next unless old_line

            group_index = remove_member(group_index, old_line.group,
                                        action.old_order, old_line)
            next unless old_line.valid?

            code_index = remove_member(code_index, old_line.converted_code,
                                       action.old_order, old_line)
          end

          actions.each do |action|
            next if action.withdraw?

            line = action.line
            order_root = Treap.insert(order_root, line.order, line, rng)
            group_index = insert_member(group_index, line.group, line, rng)
            next unless line.valid?

            code_index = insert_member(code_index, line.converted_code, line, rng)
          end

          new(number: number, order_root: order_root, code_index: code_index,
              group_index: group_index, rule_versions: rule_versions,
              previous: previous)
        end

        # @api private
        def self.insert_member(index, key, line, rng)
          root = Treap.insert(HAMT.get(index, key), line.order, line, rng)
          HAMT.set(index, key, root)
        end

        # @api private
        def self.remove_member(index, key, order, line)
          root = Treap.delete(HAMT.get(index, key), order)
          return HAMT.delete(index, key) if Treap.size(root).zero?

          HAMT.set(index, key, root)
        end

        # @return [Integer]
        #
        # @api private
        def total_count
          Treap.size(@order_root)
        end

        # @return [Integer] zero-based line position of the given sequence
        #
        # @api private
        def position_of(order)
          Treap.rank(@order_root, order)
        end

        # Expands exactly +limit+ rows starting at zero-based +offset+, one
        # treap lookup per requested row.
        #
        # @return [Array<Array(Object, Line)>] sequence number and line pairs
        #
        # @api private
        def page(offset, limit)
          Treap.page(@order_root, offset, limit)
        end

        # @return [Integer]
        #
        # @api private
        def member_count(code)
          Treap.size(HAMT.get(@code_index, code))
        end

        # @return [Boolean]
        #
        # @api private
        def duplicate?(line)
          line.valid? && member_count(line.converted_code) > 1
        end

        # @return [Array<Array(Object, Line)>] sequence number and line pairs
        #
        # @api private
        def code_page(code, offset, limit)
          root = HAMT.get(@code_index, code)
          return [] if root.nil?

          Treap.page(root, offset, limit)
        end

        # Enumerates only the lines currently belonging to one supplier group.
        #
        # @api private
        def group_lines(group)
          root = HAMT.get(@group_index, group)
          return [] if root.nil?

          Treap.each(root).map { |_order, line| line }
        end
      end
    end
  end
end
