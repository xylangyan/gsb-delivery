module Treetop
  module Runtime
    # An occurrence-based lookup entry point layered on top of a native
    # parse result, without touching SyntaxNode, its elements, or the
    # existing parent semantics.
    #
    # Because the parser memoizes rule applications, one SyntaxNode
    # instance can be referenced from several parent positions; the
    # accepted result is really a DAG. This index counts each marked node
    # once per referencing position (so a shared instance used by two
    # parents counts twice), while its own memory and construction work
    # stay proportional to the distinct nodes and references that
    # actually exist -- never to the expanded occurrence total.
    #
    # The marker may be a Module/Class (matched with ===) or any object
    # responding to ===, e.g. a predicate lambda.
    class OccurrenceIndex
      # A single located occurrence of a marked node.
      class Occurrence
        attr_reader :path, :text, :byte_interval, :node

        def initialize(path, node, byte_interval)
          @path = path.dup.freeze
          @node = node
          @text = node.text_value
          @byte_interval = byte_interval
        end
      end

      attr_reader :root, :marker, :size
      alias count size
      alias total size

      def initialize(root, marker)
        @root = root
        @marker = marker
        @occurrence_counts = {}.compare_by_identity
        @size = occurrence_count(root)
      end

      # Returns the Occurrence at the given zero-based preorder index
      # (preorder along elements, left to right). The occurrence's path
      # is the chain of child indices from the root down to the marked
      # node; its byte_interval is the half-open UTF-8 byte range.
      def occurrence_at(index)
        unless index.is_a?(Integer) && index >= 0 && index < size
          raise IndexError, "occurrence index #{index.inspect} out of range (size #{size})"
        end
        locate(root, index, [])
      end
      alias [] occurrence_at

      # The half-open UTF-8 byte interval of any node in the indexed
      # result, so plain (including lazily instantiated) elements reached
      # via a returned path can be verified in byte terms too.
      def byte_interval(node)
        interval = node.interval
        first = byte_offset(interval.first)
        last = byte_offset(interval.exclude_end? ? interval.last : interval.last + 1)
        first...last
      end

      private

      def marked?(node)
        marker === node
      end

      def occurrence_count(node)
        @occurrence_counts.fetch(node) do
          @occurrence_counts[node] =
            (node.elements || []).inject(marked?(node) ? 1 : 0) do |sum, child|
              sum + occurrence_count(child)
            end
        end
      end

      def locate(node, remaining, path)
        if marked?(node)
          return Occurrence.new(path, node, byte_interval(node)) if remaining == 0
          remaining -= 1
        end
        (node.elements || []).each_with_index do |child, child_index|
          child_count = occurrence_count(child)
          if remaining < child_count
            path << child_index
            return locate(child, remaining, path)
          end
          remaining -= child_count
        end
        raise IndexError, "occurrence index inconsistent with tree" # unreachable
      end

      def byte_offset(char_index)
        utf8_byte_offsets[char_index]
      end

      def utf8_byte_offsets
        @utf8_byte_offsets ||= begin
          input = root.input
          input = input.encode(Encoding::UTF_8) unless input.encoding == Encoding::UTF_8
          offsets = [0]
          input.each_char { |char| offsets << offsets[-1] + char.bytesize }
          offsets
        end
      end
    end
  end
end
