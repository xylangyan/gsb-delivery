# frozen_string_literal: true

require "dry/schema/constants"
require "dry/schema/path"

module Dry
  module Schema
    # An authorized log of server-side adjustments applied to the original
    # input before validation
    #
    # When a service transforms the uploaded input before validating it
    # (moving fields to new keys, duplicating values, removing internal
    # fields or computing new values), the resulting error locations point
    # at the *transformed* document. A source map records those adjustments
    # so that every error can be traced back to the original input field it
    # came from, or be marked as a server-generated value.
    #
    # @example
    #   map = Dry::Schema::SourceMap.new
    #   map.move(:scan_qty, :quantity)
    #   map.copy(:scan_qty, :quantity_check)
    #   map.delete(:internal_note)
    #   map.generate(:total, from: %i[price count], reason: "sum")
    #
    #   result = schema.call(adjusted_input, source_map: map)
    #   result.source_for(:quantity) # => #<SourceRef status=:moved ...>
    #
    # The map itself is only a log - it never changes the processed output,
    # the validation rules or the compiled error messages.
    #
    # @api public
    class SourceMap
      # A single recorded adjustment
      #
      # @api public
      class Operation
        # @return [Symbol] one of :move, :copy, :delete or :generate
        attr_reader :kind

        # @return [Array] keys of the field the operation produced/removed
        attr_reader :target

        # @return [Array<Array>] keys of the original fields that were used
        attr_reader :sources

        # @return [String, nil] optional description of a generated value
        attr_reader :reason

        # @api private
        def initialize(kind:, target:, sources: EMPTY_ARRAY, reason: nil)
          @kind = kind
          @target = target
          @sources = sources
          @reason = reason
          freeze
        end

        # @api private
        def to_h
          hash = {kind: kind, target: target, sources: sources}
          reason.nil? ? hash : hash.merge(reason: reason)
        end
      end

      # A confirmed reference to an original input field
      #
      # @api public
      class Source
        # @return [Array] keys of the original field
        attr_reader :path

        # @return [Object] the original value, Undefined when not captured
        attr_reader :value

        # @api private
        def initialize(path:, value: Undefined)
          @path = path
          @value = value
          freeze
        end

        # Whether the original value was captured and can be verified
        #
        # @return [Boolean]
        #
        # @api public
        def value?
          !value.equal?(Undefined)
        end

        # @api private
        def to_h
          hash = {path: path}
          value? ? hash.merge(value: value) : hash
        end
      end

      # Resolution result for a single output path
      #
      # @api public
      class SourceRef
        # Statuses a reference can have:
        #
        # - `:direct`    - the field reached validation untouched
        # - `:moved`     - the field was moved from an original key
        # - `:copied`    - the field was copied from an original key
        # - `:generated` - the value was computed by the server
        # - `:deleted`   - the original field was removed before validation
        # - `:pending`   - no source fact could be confirmed ("source pending
        #   verification")
        STATUSES = %i[direct moved copied generated deleted pending].freeze

        # @return [Symbol] one of STATUSES
        attr_reader :status

        # @return [Array] keys of the output path this reference describes
        attr_reader :path

        # @return [Object] the value found at the path in the actual input,
        #   Undefined when the path was not present
        attr_reader :input

        # @return [Array<Source>] confirmed original fields
        attr_reader :sources

        # @return [String, nil] reason registered for a generated value
        attr_reader :reason

        # @api private
        def initialize(status:, path:, input: Undefined, sources: EMPTY_ARRAY, reason: nil)
          @status = status
          @path = path
          @input = input
          @sources = sources
          @reason = reason
          freeze
        end

        # Whether any source fact could be confirmed
        #
        # @return [Boolean]
        #
        # @api public
        def known?
          !pending?
        end

        # Whether the source is pending verification
        #
        # @return [Boolean]
        #
        # @api public
        def pending?
          status.equal?(:pending)
        end

        # Whether the value was registered as server-generated
        #
        # @return [Boolean]
        #
        # @api public
        def generated?
          status.equal?(:generated)
        end

        # @api private
        def to_h
          hash = {status: status, path: path, sources: sources.map(&:to_h)}
          hash[:input] = input unless input.equal?(Undefined)
          hash[:reason] = reason unless reason.nil?
          hash
        end
      end

      # A source map resolved against the actual input of one service call
      #
      # Resolution happens once per `Processor#call` and its outcome is
      # frozen together with the result, so concurrent or nested calls and
      # retries never share resolution state.
      #
      # @api public
      class Resolved
        # @return [Hash{Array => SourceRef}] references by output path keys
        attr_reader :refs

        # @return [Array<Array>] key lists of deleted original fields
        attr_reader :deleted

        # @api private
        def initialize(refs:, deleted:, fallback:)
          @refs = refs
          @deleted = deleted
          @fallback = fallback
          freeze
        end

        # Resolve the source reference for an output path
        #
        # Paths not covered by any recorded operation fall back to the
        # actual input: a field that is present is reported as `:direct`,
        # otherwise the reference is `:pending` (source pending
        # verification).
        #
        # @param path [Symbol, String, Array, Hash, Path]
        #
        # @return [SourceRef]
        #
        # @api public
        def for(path)
          keys = SourceMap.keys(path)
          refs.fetch(keys) { @fallback.call(keys) }
        end
        alias_method :[], :for

        # @api private
        def to_h
          refs.transform_values(&:to_h)
        end
      end

      # @return [Array<Operation>] the recorded adjustments
      attr_reader :operations

      # @return [Hash, nil] the original input bound via #with_source
      attr_reader :source_input

      # @api public
      def initialize(operations: EMPTY_ARRAY.dup, source_input: nil)
        @operations = operations
        @source_input = source_input
      end

      # Record that an original field was moved to a new key
      #
      # @param from [Symbol, String, Array, Hash, Path] original field
      # @param to [Symbol, String, Array, Hash, Path] new field
      #
      # @return [SourceMap] self
      #
      # @api public
      def move(from, to)
        record(:move, target: to, sources: [from])
      end

      # Record that an original field was copied to another key
      #
      # @param from [Symbol, String, Array, Hash, Path] original field
      # @param to [Symbol, String, Array, Hash, Path] new field
      #
      # @return [SourceMap] self
      #
      # @api public
      def copy(from, to)
        record(:copy, target: to, sources: [from])
      end

      # Record that an original field was removed before validation
      #
      # @param path [Symbol, String, Array, Hash, Path] original field
      #
      # @return [SourceMap] self
      #
      # @api public
      def delete(path)
        record(:delete, target: path)
      end

      # Record that the server computed a new value
      #
      # @param path [Symbol, String, Array, Hash, Path] the generated field
      # @param from [Array] original fields that were actually used
      # @param reason [String, nil] optional description of the computation
      #
      # @return [SourceMap] self
      #
      # @api public
      def generate(path, from: EMPTY_ARRAY, reason: nil)
        record(:generate, target: path, sources: from, reason: reason)
      end

      # Whether no adjustments were recorded
      #
      # @return [Boolean]
      #
      # @api public
      def empty?
        operations.empty?
      end

      # Return a copy of the log bound to the original input
      #
      # Binding the original input lets the resolution cross-check recorded
      # sources and capture their original values. Recorded sources that
      # are absent from the bound input are not reported as having
      # participated.
      #
      # @param input [Hash] the original, unadjusted input
      #
      # @return [SourceMap]
      #
      # @api public
      def with_source(input)
        self.class.new(operations: operations.dup, source_input: input)
      end

      # Resolve the log against the actual input of one service call
      #
      # @param input [Hash] the input the service actually validated
      # @param source [Hash, nil] original input overriding the bound one
      #
      # @return [Resolved]
      #
      # @api public
      def resolve(input, source: source_input)
        refs = {}
        deleted = EMPTY_ARRAY.dup

        operations.each do |operation|
          refs[operation.target] = resolve_operation(operation, input, source)
          deleted << operation.target if operation.kind.equal?(:delete)
        end

        Resolved.new(
          refs: refs.freeze,
          deleted: deleted.freeze,
          fallback: ->(keys) { fallback_ref(keys, input) }
        )
      end

      # @api private
      def self.keys(spec)
        Path[spec].keys.dup.freeze
      end

      private

      # @api private
      def record(kind, target:, sources: EMPTY_ARRAY, reason: nil)
        raise ::FrozenError, "can't modify a frozen SourceMap" if frozen?

        operations << Operation.new(
          kind: kind,
          target: self.class.keys(target),
          sources: sources.map { |source| self.class.keys(source) }.freeze,
          reason: reason
        )
        self
      end

      # @api private
      def resolve_operation(operation, input, source)
        found, value = fetch_value(input, operation.target)

        case operation.kind
        when :delete
          SourceRef.new(status: :deleted, path: operation.target)
        when :generate
          return pending_ref(operation.target) unless found

          SourceRef.new(
            status: :generated,
            path: operation.target,
            input: value,
            sources: resolve_sources(operation.sources, source),
            reason: operation.reason
          )
        else
          return pending_ref(operation.target) unless found

          SourceRef.new(
            status: operation.kind.equal?(:move) ? :moved : :copied,
            path: operation.target,
            input: value,
            sources: resolve_sources(operation.sources, source)
          )
        end
      end

      # @api private
      def resolve_sources(sources, source_input)
        sources.each_with_object(EMPTY_ARRAY.dup) do |keys, resolved|
          if source_input.nil?
            resolved << Source.new(path: keys)
          else
            found, value = fetch_value(source_input, keys)
            resolved << Source.new(path: keys, value: value) if found
          end
        end.freeze
      end

      # @api private
      def fallback_ref(keys, input)
        found, value = fetch_value(input, keys)

        if found
          SourceRef.new(
            status: :direct,
            path: keys,
            input: value,
            sources: [Source.new(path: keys, value: value)].freeze
          )
        else
          pending_ref(keys)
        end
      end

      # @api private
      def pending_ref(keys)
        SourceRef.new(status: :pending, path: keys)
      end

      # @api private
      def fetch_value(input, keys)
        current = input

        keys.each do |key|
          found =
            case current
            when ::Hash
              current.key?(key)
            when ::Array
              key.is_a?(::Integer) && key >= 0 && key < current.length
            else
              false
            end

          return [false, Undefined] unless found

          current = current[key]
        end

        [true, current]
      end
    end
  end
end
