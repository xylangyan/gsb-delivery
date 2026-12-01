# frozen_string_literal: true

module JSON
  # JSON::Projection provides an opt-in, record-at-a-time writer that projects
  # each record of a sequence down to an approved set of field paths and
  # appends the result as \JSON Lines to an output that only needs to respond
  # to +write+.
  #
  # Every record is reported back through a Projection::Receipt, in input
  # order, so a rejected record never reaches the output and never disturbs
  # the records that follow it:
  #
  #   shared = {"code" => "A17", "boxes" => 2}
  #   detail = Detail.new("B02") # a custom object
  #   records = [
  #     {"summary" => shared, "detail" => shared},
  #     {"detail" => detail},
  #     {"detail" => detail},
  #   ]
  #   rules = [
  #     %w[summary.code detail.code detail.boxes],
  #     %w[detail],
  #     %w[detail.code],
  #   ]
  #   receipts = JSON::Projection.write_each(
  #     records,
  #     paths: ->(record, index) { rules[index] },
  #     to: output, # any object responding to #write
  #     as_json: ->(object, is_key) { {"code" => object.code, "related" => [object]} },
  #   )
  #   receipts.map(&:accepted?) # => [true, false, true]
  #
  # === Field paths
  #
  # Paths use a \JSONPath-like syntax: dot-separated object keys with optional
  # array indexes, such as <tt>"summary.code"</tt>, <tt>"detail"</tt> or
  # <tt>"$.detail.related[0]"</tt>. A path that ends at an object or an array
  # selects that whole subtree. +paths:+ may be a single list of paths applied
  # to every record, or a callable (or block) invoked with the record and its
  # index to choose the rules per record.
  #
  # === Converting custom objects
  #
  # Records may contain arbitrary Ruby objects. Pass the same +as_json:+
  # callback that JSON::Generator::State accepts: it is called with the
  # object, or with the object and a boolean key flag, depending on its arity,
  # and must return an object with a native \JSON counterpart. Only values
  # that are actually selected are visited and converted; the fields of the
  # converted value decide which edges of the object graph are followed.
  #
  # === Circular references
  #
  # If expanding a selected value leads back to an object that is already
  # being expanded, the record is rejected: not a single byte is written for
  # it, the conversion callback is not called again for the repeated object,
  # and the receipt reports the path where the expansion started and the path
  # where the circle was detected. The same object may still appear at
  # several sibling paths of one record, or again in later records of the
  # same batch, and removing the circular field from the selection is enough
  # to export such records successfully.
  module Projection
    # The outcome of projecting a single record, as reported by
    # Projection.write_each. Receipts are returned in input order.
    class Receipt
      # The zero-based position of the record in the input sequence.
      attr_reader :index

      # For a rejected record, the path where the expansion of the circular
      # object started, e.g. <tt>"$.detail"</tt>; +nil+ when accepted.
      attr_reader :expansion_path

      # For a rejected record, the path at which the traversal reached the
      # same object again, e.g. <tt>"$.detail.related[0]"</tt>;
      # +nil+ when accepted.
      attr_reader :cycle_path

      def initialize(index, expansion_path: nil, cycle_path: nil) # :nodoc:
        @index = index
        @expansion_path = expansion_path
        @cycle_path = cycle_path
      end

      # Whether the record was projected and appended to the output.
      def accepted?
        @cycle_path.nil?
      end

      # Whether the record was rejected and nothing was written for it.
      def rejected?
        !accepted?
      end

      # The rejection reason, +:circular_reference+, or +nil+ when accepted.
      def reason
        rejected? ? :circular_reference : nil
      end

      # A human-readable description of the rejection, or +nil+ when accepted.
      def message
        return nil if accepted?

        "circular reference detected: expansion started at #{expansion_path} " \
          "reached the same object again at #{cycle_path}"
      end
    end

    MISSING = Object.new.freeze
    private_constant :MISSING

    class CircularReferenceError < StandardError # :nodoc:
      attr_reader :expansion_path, :cycle_path

      def initialize(expansion_path, cycle_path)
        @expansion_path = expansion_path
        @cycle_path = cycle_path
        super("circular reference detected: expansion started at #{expansion_path} " \
              "reached the same object again at #{cycle_path}")
      end
    end
    private_constant :CircularReferenceError

    class RuleNode # :nodoc:
      attr_accessor :select_all
      attr_reader :children

      def initialize
        @select_all = false
        @children = {}
      end
    end
    private_constant :RuleNode

    class Projector # :nodoc:
      def initialize(as_json)
        @as_json = as_json
      end

      def project(record, rules)
        project_node(record, rules, [], {})
      end

      private

      def project_node(value, node, path, trail)
        return expand_all(value, path, trail) if node.select_all

        case value
        when Hash
          select_from_hash(value, node, path, trail)
        when Array
          select_from_array(value, node, path, trail)
        when nil, true, false, String, Integer, Float, Symbol
          MISSING
        else
          # Guard before converting, so that a back edge is reported without
          # calling the as_json callback for the repeated object.
          with_guard(value, path, trail) do
            case (converted = convert(value))
            when Hash
              select_from_hash(converted, node, path, trail)
            when Array
              select_from_array(converted, node, path, trail)
            else
              MISSING
            end
          end
        end
      end

      def expand_all(value, path, trail)
        case value
        when Hash
          with_guard(value, path, trail) do
            result = {}
            value.each do |key, element|
              result[key] = expand_all(element, path + [key.to_s], trail)
            end
            result
          end
        when Array
          with_guard(value, path, trail) do
            value.each_with_index.map do |element, index|
              expand_all(element, path + [index], trail)
            end
          end
        when nil, true, false, String, Integer, Float, Symbol
          value
        else
          with_guard(value, path, trail) do
            converted = convert(value)
            case converted
            when Hash, Array
              expand_all(converted, path, trail)
            else
              converted
            end
          end
        end
      end

      def select_from_hash(hash, node, path, trail)
        with_guard(hash, path, trail) do
          result = {}
          node.children.each do |segment, child|
            next unless segment.is_a?(String) && hash.key?(segment)

            projected = project_node(hash[segment], child, path + [segment], trail)
            result[segment] = projected unless MISSING.equal?(projected)
          end
          result
        end
      end

      def select_from_array(array, node, path, trail)
        with_guard(array, path, trail) do
          selected = []
          node.children.each do |segment, child|
            next unless segment.is_a?(Integer) && segment >= 0 && segment < array.size

            projected = project_node(array[segment], child, path + [segment], trail)
            selected << [segment, projected] unless MISSING.equal?(projected)
          end
          selected.sort_by!(&:first)
          selected.map!(&:last)
        end
      end

      def convert(value)
        return value unless @as_json

        if @as_json.arity == 1
          @as_json.call(value)
        else
          @as_json.call(value, false)
        end
      end

      def with_guard(value, path, trail)
        id = value.object_id
        if (started = trail[id])
          raise CircularReferenceError.new(format_path(started), format_path(path))
        end
        trail[id] = path
        begin
          yield
        ensure
          trail.delete(id)
        end
      end

      def format_path(segments)
        formatted = +"$"
        segments.each do |segment|
          case segment
          when Integer
            formatted << "[" << segment.to_s << "]"
          when /\A[A-Za-z_][A-Za-z0-9_]*\z/
            formatted << "." << segment
          else
            formatted << "[" << segment.to_s.inspect << "]"
          end
        end
        formatted
      end
    end
    private_constant :Projector

    class << self
      # :call-seq:
      #   JSON::Projection.write_each(records, paths:, to:, as_json: nil, **generate_options) -> array_of_receipts
      #   JSON::Projection.write_each(records, to:, as_json: nil, **generate_options) { |record, index| ... } -> array_of_receipts
      #
      # Projects each record of +records+ down to the selected field paths and
      # appends the accepted ones to +to+ as \JSON Lines (one \JSON document
      # followed by a newline per accepted record). +to+ is only ever appended
      # to: it must respond to +write+, and rejected records cause no write at
      # all.
      #
      # The selection rules are given either with +paths:+ — a single path, a
      # list of paths, or a callable invoked with the record and its index —
      # or with a block, which takes precedence over +paths:+.
      #
      # Keyword argument +as_json:+, if given, is the same conversion callback
      # JSON::Generator::State accepts; it is applied to selected values that
      # have no native \JSON counterpart. Remaining keyword arguments are
      # passed to JSON.generate.
      #
      # Returns an Array of Projection::Receipt, one per record, in input
      # order.
      def write_each(records, paths: nil, to:, as_json: nil, **generate_options, &selector)
        selector ||= paths_selector(paths)
        projector = Projector.new(as_json)
        receipts = []
        last_paths = nil
        rules = nil
        records.each_with_index do |record, index|
          record_paths = selector.arity == 1 ? selector.call(record) : selector.call(record, index)
          record_paths = [record_paths] unless record_paths.is_a?(Array)
          unless record_paths == last_paths
            rules = build_rules(record_paths)
            last_paths = record_paths.dup
          end
          begin
            projected = projector.project(record, rules)
            projected = {} if MISSING.equal?(projected)
            to.write(JSON.generate(projected, generate_options) << "\n")
            receipts << Receipt.new(index)
          rescue CircularReferenceError => error
            receipts << Receipt.new(
              index,
              expansion_path: error.expansion_path,
              cycle_path: error.cycle_path,
            )
          end
        end
        receipts
      end

      private

      def paths_selector(paths)
        if paths.nil?
          raise ArgumentError, "pass field selection rules as paths: or as a block"
        elsif paths.respond_to?(:call)
          paths
        else
          constant = paths.is_a?(Array) ? paths : [paths]
          ->(_record, _index) { constant }
        end
      end

      def build_rules(paths)
        root = RuleNode.new
        paths.each do |path|
          segments = parse_segments(path)
          node = root
          segments.each do |segment|
            node = (node.children[segment] ||= RuleNode.new)
          end
          node.select_all = true
        end
        root
      end

      def parse_segments(path)
        path = path.to_s.sub(/\A\$\.?/, "")
        segments = []
        path.split(".").each do |part|
          part.scan(/([^\[\]]+)|\[(\d+)\]/) do |name, index|
            segments << (index ? index.to_i : name)
          end
        end
        segments
      end
    end
  end
end
