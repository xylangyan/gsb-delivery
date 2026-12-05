require "kiba/managed/run"

module Kiba
  module Managed
    # ManagedRunner is an optional runner. The default Kiba::StreamingRunner
    # is untouched; this one is selected through the job config.
    #
    # On the happy path it behaves exactly like the standard runner: sources,
    # transform output (including close tail rows), destination close and
    # post_process all run normally, and destination close is what settles the
    # books.
    #
    # On failure it never calls a tail-writing destination close as a remedy.
    # It only invokes the registered resource revokers, in dependency order,
    # and records everything in the receipt.
    class ManagedRunner
      AliasingProc = Class.new(Proc) do
        alias_method :process, :call
      end

      def initialize(run = nil)
        @injected_run = run
      end

      # Allows selecting this runner through the standard job config
      # (`config :kiba, runner: Kiba::Managed::ManagedRunner`).
      def self.run(control)
        new.run(control)
      end

      def run(control)
        managed = @injected_run || Run.new
        Run.activate!(managed)
        begin
          run_pre_processes(control, managed)
          sources = build_sources(control, managed)
          transforms, transform_names = build_transforms(control, managed)
          destinations, destination_names = build_destinations(control, managed)

          process_rows(managed, sources, transforms, transform_names,
            destinations, destination_names)
          close_destinations(managed, destinations, destination_names)
          run_post_processes(control, managed)

          managed.complete!
          managed.receipt
        rescue StandardError => error
          # Inner phase handlers record the precise location first; this keeps
          # the first failure and is the single place cleanup is triggered.
          managed.fail!(error, {phase: :run})
          managed.cleanup!(:failure)
          raise
        ensure
          Run.deactivate!
        end
      end

      private

      def run_pre_processes(control, managed)
        control.pre_processes.each do |definition|
          call_block(AliasingProc.new(&definition.fetch(:block)), :pre_process, managed)
        end
      end

      def run_post_processes(control, managed)
        control.post_processes.each do |definition|
          call_block(AliasingProc.new(&definition.fetch(:block)), :post_process, managed)
        end
      end

      def call_block(block, phase, managed)
        managed.mark_entered(phase, :block)
        managed.with_origin(phase: phase, component: :block) { block.call }
      rescue StandardError => error
        managed.fail!(error, {phase: phase, component: :block})
        raise
      end

      def build_sources(control, managed)
        control.sources.map do |definition|
          construct(definition, :source_instantiation, managed)
        end
      end

      def build_transforms(control, managed)
        transforms = []
        names = []
        control.transforms.each do |definition|
          if definition.fetch(:klass)
            names << component_name(definition.fetch(:klass))
            transforms << construct(definition, :transform_instantiation, managed)
          else
            names << :block
            managed.mark_entered(:transform_instantiation, :block)
            transforms << AliasingProc.new(&definition.fetch(:block))
          end
        end
        [transforms, names]
      end

      def build_destinations(control, managed)
        destinations = []
        names = []
        control.destinations.each do |definition|
          names << component_name(definition.fetch(:klass))
          destinations << construct(definition, :destination_instantiation, managed)
        end
        [destinations, names]
      end

      def construct(definition, phase, managed)
        klass = definition.fetch(:klass)
        args = definition.fetch(:args)
        name = component_name(klass)
        managed.mark_entered(phase, name)
        managed.with_origin(phase: phase, component: name) { klass.new(*args) }
      rescue StandardError => error
        managed.fail!(error, {phase: phase, component: name})
        raise
      end

      def process_rows(managed, sources, transforms, transform_names,
        destinations, destination_names)
        stream = source_stream(sources)
        transforms.each_with_index do |transform, index|
          stream = transform_stream(stream, transform, transform_names.fetch(index), managed)
        end

        stream.each do |row|
          managed.record_row_attempt(row, destination_names)
          destinations.each_with_index do |destination, index|
            begin
              destination.write(row)
            rescue StandardError => error
              managed.fail!(error, {phase: :destination_write, component: destination_names.fetch(index)})
              raise
            end
          end
        end
      rescue StandardError => error
        managed.fail!(error, {phase: :row_processing})
        raise
      end

      def close_destinations(managed, destinations, names)
        destinations.each_with_index do |destination, index|
          name = names.fetch(index)
          if destination.respond_to?(:close)
            managed.mark_entered(:destination_close, name)
            begin
              destination.close
            rescue StandardError => error
              managed.fail!(error, {phase: :destination_close, component: name})
              raise
            end
          end
          # A destination only acknowledges once its books are settled.
          managed.acknowledge(name)
        end
      end

      def source_stream(sources)
        Enumerator.new do |yielder|
          sources.each { |source| source.each { |row| yielder << row } }
        end
      end

      def transform_stream(stream, transform, name, managed)
        Enumerator.new do |yielder|
          stream.each do |input_row|
            begin
              returned_row = transform.process(input_row) do |yielded_row|
                yielder << yielded_row
              end
              yielder << returned_row if returned_row
            rescue StandardError => error
              managed.fail!(error, {phase: :transform, component: name})
              raise
            end
          end
          if transform.respond_to?(:close)
            begin
              transform.close { |close_row| yielder << close_row }
            rescue StandardError => error
              managed.fail!(error, {phase: :transform_close, component: name})
              raise
            end
          end
        end
      end

      def component_name(klass)
        (klass.name || klass.inspect).to_sym
      end
    end
  end
end
