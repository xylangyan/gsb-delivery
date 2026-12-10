module Kiba
  # Opt-in run receipt. When attached through
  # +config :kiba, receipt: Kiba::Receipt.new+, the streaming runner
  # records, for every stage of the run:
  #
  # - a snapshot of the arguments the stage was actually instantiated
  #   with (taken at instantiation time, before any later mutation),
  # - every row the stage really received and emitted/wrote, also stored
  #   as deep copies so later in-place transforms cannot rewrite history,
  # - monotonic timestamps and a sequence number giving the exact
  #   ordering of instantiation, row processing and close events.
  #
  # The receipt is populated as the run progresses, so it stays
  # inspectable even if a stage raises midway. When no receipt is
  # configured, the runner behaves exactly as before.
  class Receipt
    attr_reader :stages

    def initialize
      @stages = []
      @sequence = 0
    end

    def record_stage(section, index, definition, args)
      stage = {
        section: section,
        index: index,
        klass: definition[:klass],
        block: !definition[:block].nil?,
        args: DeepCopy.copy(args),
        sequence: next_sequence,
        instantiated_at: monotonic_time,
        interactions: []
      }
      @stages << stage
      stage
    end

    def record_interaction(stage, kind, payload)
      stage[:interactions] << {
        kind: kind,
        sequence: next_sequence,
        at: monotonic_time,
        **DeepCopy.copy(payload)
      }
    end

    def stages_for(section)
      @stages.find_all { |stage| stage[:section] == section }
    end

    private

    def next_sequence
      value = @sequence
      @sequence += 1
      value
    end

    def monotonic_time
      Process.clock_gettime(Process::CLOCK_MONOTONIC)
    end

    # Wraps a source and records every row it emits.
    class RecordingSource
      def initialize(source, stage, receipt)
        @source = source
        @stage = stage
        @receipt = receipt
      end

      def each
        @source.each do |row|
          @receipt.record_interaction(@stage, :emitted, row: row)
          yield row
        end
      end
    end

    # Wraps a transform (class or block) and records each input row with
    # the row(s) it produces through return, yield or close-time yield.
    class RecordingTransform
      def initialize(transform, stage, receipt)
        @transform = transform
        @stage = stage
        @receipt = receipt
      end

      def process(row)
        # snapshot before delegating so a stage that mutates its input
        # in place cannot rewrite what the receipt says it received
        input_snapshot = DeepCopy.copy(row)
        yielded = []
        returned = @transform.process(row) do |yielded_row|
          yielded << DeepCopy.copy(yielded_row)
          yield yielded_row
        end
        @receipt.record_interaction(
          @stage, :processed,
          input: input_snapshot, returned: returned, yielded: yielded
        )
        returned
      end

      def close
        return unless @transform.respond_to?(:close)
        close_rows = []
        @transform.close do |close_row|
          close_rows << DeepCopy.copy(close_row)
          yield close_row
        end
        @receipt.record_interaction(@stage, :closed, yielded: close_rows)
      end

      def respond_to?(name, include_private = false)
        name == :close ? @transform.respond_to?(:close) : super
      end
    end

    # Wraps a destination and records every written row and its close.
    class RecordingDestination
      def initialize(destination, stage, receipt)
        @destination = destination
        @stage = stage
        @receipt = receipt
      end

      def write(row)
        @receipt.record_interaction(@stage, :written, row: row)
        @destination.write(row)
      end

      def close
        return unless @destination.respond_to?(:close)
        @receipt.record_interaction(@stage, :closing, row: nil)
        @destination.close
      end

      def respond_to?(name, include_private = false)
        name == :close ? @destination.respond_to?(:close) : super
      end
    end

    # Wraps a pre/post process block and records its execution.
    class RecordingCallable
      def initialize(callable, stage, receipt)
        @callable = callable
        @stage = stage
        @receipt = receipt
      end

      def call(*args)
        @receipt.record_interaction(@stage, :called, args: args)
        @callable.call(*args)
      end
    end
  end
end
