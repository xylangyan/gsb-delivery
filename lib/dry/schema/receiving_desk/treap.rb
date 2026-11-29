# frozen_string_literal: true

module Dry
  module Schema
    class ReceivingDesk
      # Persistent randomized order-statistics tree used as page-facing index
      # information. Keys are the unique sequence numbers of a revision, so
      # tree order is the published line order and node rank is the line
      # position.
      #
      # Every update rebuilds only the nodes on the affected paths and shares
      # all other nodes with the previous root, which lets old receipts keep
      # paging their own revision without copying untouched rows.
      #
      # @api private
      module Treap
        # @api private
        Node = Struct.new(:key, :payload, :priority, :left, :right, :size)

        # @api private
        def self.size(node)
          node ? node.size : 0
        end

        # @api private
        def self.find(node, key)
          return nil if node.nil?

          case key <=> node.key
          when -1 then find(node.left, key)
          when 1 then find(node.right, key)
          else node
          end
        end

        # @api private
        def self.insert(root, key, payload, rng)
          left, right = split(root, key)
          node = Node.new(key, payload, rng.rand, nil, nil, 1)
          merge(merge(left, node), right)
        end

        # @api private
        def self.delete(root, key)
          left, greater_or_equal = split(root, key)
          _equal, greater = split_le(greater_or_equal, key)
          merge(left, greater)
        end

        # Number of keys strictly smaller than +key+.
        #
        # @api private
        def self.rank(node, key)
          return 0 if node.nil?

          case key <=> node.key
          when -1 then rank(node.left, key)
          when 1 then size(node.left) + 1 + rank(node.right, key)
          else size(node.left)
          end
        end

        # Zero-based key lookup.
        #
        # @api private
        def self.kth(node, index)
          return nil if node.nil?

          left_size = size(node.left)
          if index < left_size
            kth(node.left, index)
          elsif index == left_size
            node
          else
            kth(node.right, index - left_size - 1)
          end
        end

        # Returns exactly the requested nodes, one lookup per requested row.
        #
        # @api private
        def self.page(node, offset, limit)
          limit.times.filter_map do |index|
            found = kth(node, offset + index)
            found && [found.key, found.payload]
          end
        end

        # @api private
        def self.keys(node)
          return [] if node.nil?

          keys(node.left) + [node.key] + keys(node.right)
        end

        # In-order traversal yielding +[key, payload]+ pairs. Used only for
        # index entries that are actually affected (for example the members
        # of a supplier group whose rule version changed).
        #
        # @api private
        def self.each(node, &block)
          return enum_for(:each, node) unless block

          return [] if node.nil?

          each(node.left, &block)
          block.call([node.key, node.payload])
          each(node.right, &block)
        end

        # Splits into keys smaller than +key+ and keys greater than or equal.
        #
        # @api private
        def self.split(node, key)
          return [nil, nil] if node.nil?

          if (node.key <=> key) < 0
            left, right = split(node.right, key)
            [rebuild(node, node.left, left), right]
          else
            left, right = split(node.left, key)
            [left, rebuild(node, right, node.right)]
          end
        end

        # Splits into keys smaller than or equal to +key+ and keys greater.
        #
        # @api private
        def self.split_le(node, key)
          return [nil, nil] if node.nil?

          if (node.key <=> key) > 0
            left, right = split_le(node.left, key)
            [left, rebuild(node, right, node.right)]
          else
            left, right = split_le(node.right, key)
            [rebuild(node, node.left, left), right]
          end
        end

        # @api private
        def self.merge(left, right)
          return right if left.nil?
          return left if right.nil?

          if left.priority > right.priority
            rebuild(left, left.left, merge(left.right, right))
          else
            rebuild(right, merge(left, right.left), right.right)
          end
        end

        # @api private
        def self.rebuild(node, left, right)
          Node.new(node.key, node.payload, node.priority, left, right,
                   size(left) + 1 + size(right))
        end
      end
    end
  end
end
