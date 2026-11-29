# frozen_string_literal: true

module Dry
  module Schema
    class ReceivingDesk
      # Persistent hash array mapped trie backing the box-code index and the
      # per-group rule version map.
      #
      # Each +set+ or +delete+ copies only the nodes on the key's path (five
      # bits per level), so publishing a correction never copies the entries
      # of untouched box codes, while old revisions keep referencing the old
      # root.
      #
      # @api private
      module HAMT
        # @api private
        Leaf = Struct.new(:key, :value)

        # @api private
        Collision = Struct.new(:hash_code, :leaves) do
          def find(key)
            leaves.find { |leaf| leaf.key == key }
          end
        end

        # @api private
        BitmapNode = Struct.new(:bitmap, :children)

        # @api private
        EMPTY = BitmapNode.new(0, []).freeze

        # @api private
        def self.empty
          EMPTY
        end

        # @api private
        def self.get(node, key)
          leaf = find_leaf(node, key, key.hash, 0)
          leaf&.value
        end

        # @api private
        def self.set(node, key, value)
          set_node(node, key, value, key.hash, 0)
        end

        # @api private
        def self.delete(node, key)
          delete_node(node, key, key.hash, 0)
        end

        # @api private
        def self.find_leaf(node, key, hash_code, level)
          case node
          when BitmapNode
            return nil if node.equal?(EMPTY)

            index = segment(hash_code, level)
            bit = 1 << index
            return nil unless node.bitmap & bit != 0

            child = node.children[popcount(node.bitmap & (bit - 1))]
            find_leaf(child, key, hash_code, level + 1)
          when Leaf
            node.key == key ? node : nil
          when Collision
            node.find(key)
          end
        end

        # @api private
        def self.set_node(node, key, value, hash_code, level)
          if node.equal?(EMPTY)
            return bitmap_with(0, [], segment(hash_code, level), Leaf.new(key, value).freeze)
          end

          case node
          when Leaf
            return Leaf.new(key, value).freeze if node.key == key

            promote_leaves(node, Leaf.new(key, value).freeze, hash_code, level)
          when Collision
            existing = node.find(key)
            leaves = if existing
                       node.leaves.map { |leaf| leaf.key == key ? Leaf.new(key, value).freeze : leaf }
                     else
                       node.leaves + [Leaf.new(key, value).freeze]
                     end
            Collision.new(node.hash_code, leaves.freeze).freeze
          when BitmapNode
            set_bitmap(node, key, value, hash_code, level)
          end
        end

        # @api private
        def self.set_bitmap(node, key, value, hash_code, level)
          index = segment(hash_code, level)
          bit = 1 << index
          position = popcount(node.bitmap & (bit - 1))

          if node.bitmap & bit == 0
            return bitmap_with(node.bitmap, node.children, index,
                               Leaf.new(key, value).freeze)
          end

          child = node.children[position]
          updated = set_node(child, key, value, hash_code, level + 1)
          children = node.children.dup
          children[position] = updated
          BitmapNode.new(node.bitmap, children.freeze).freeze
        end

        # @api private
        def self.promote_leaves(first, second, hash_code, level)
          first_hash = first.key.hash
          second_hash = second.key.hash

          if first_hash == second_hash
            return Collision.new(hash_code, [first, second]).freeze
          end

          first_index = segment(first_hash, level)
          second_index = segment(second_hash, level)

          if first_index == second_index
            child = promote_leaves(first, second, hash_code, level + 1)
            bitmap_with(0, [], first_index, child)
          else
            node = bitmap_with(0, [], first_index, first)
            bitmap_with(node.bitmap, node.children, second_index, second)
          end
        end

        # @api private
        def self.delete_node(node, key, hash_code, level)
          case node
          when BitmapNode
            return EMPTY if node.equal?(EMPTY)

            index = segment(hash_code, level)
            bit = 1 << index
            return node if node.bitmap & bit == 0

            position = popcount(node.bitmap & (bit - 1))
            child = node.children[position]
            updated = delete_node(child, key, hash_code, level + 1)
            return node if updated.equal?(child)

            children = node.children.dup
            if updated.nil?
              children.delete_at(position)
              bitmap = node.bitmap ^ bit
              return EMPTY if bitmap.zero?

              BitmapNode.new(bitmap, children.freeze).freeze
            else
              children[position] = updated
              BitmapNode.new(node.bitmap, children.freeze).freeze
            end
          when Leaf
            node.key == key ? nil : node
          when Collision
            leaves = node.leaves.reject { |leaf| leaf.key == key }
            return node if leaves.size == node.leaves.size
            return EMPTY if leaves.empty?
            return leaves.first if leaves.size == 1

            Collision.new(node.hash_code, leaves.freeze).freeze
          end
        end

        # @api private
        def self.bitmap_with(bitmap, children, index, child)
          bit = 1 << index
          position = popcount(bitmap & (bit - 1))
          updated = children.dup.insert(position, child)
          BitmapNode.new(bitmap | bit, updated.freeze).freeze
        end

        # @api private
        def self.segment(hash_code, level)
          (hash_code >> (level * 5)) & 31
        end

        # @api private
        def self.popcount(value)
          count = 0
          while value.positive?
            value &= value - 1
            count += 1
          end
          count
        end
      end
    end
  end
end
