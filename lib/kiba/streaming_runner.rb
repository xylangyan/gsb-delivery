module Kiba
  module StreamingRunner
    extend self

    # allow to handle a block form just like a regular transform
    class AliasingProc < Proc
      alias_method :process, :call
    end

    def run(control)
      receipt = control.config.fetch(:kiba, {}).fetch(:receipt, nil)
      run_pre_processes(control, receipt)
      process_rows(
        to_instances(control.sources, false, true, :sources, 0, receipt),
        to_instances(control.transforms, true, true, :transforms, 0, receipt),
        destinations = to_instances(control.destinations, false, true, :destinations, 0, receipt)
      )
      close_destinations(destinations)
      run_post_processes(control, receipt)
    end

    def run_pre_processes(control, receipt = nil)
      to_instances(control.pre_processes, true, false, :pre_processes, 0, receipt).each(&:call)
    end

    def run_post_processes(control, receipt = nil)
      to_instances(control.post_processes, true, false, :post_processes, 0, receipt).each(&:call)
    end

    def close_destinations(destinations)
      destinations
        .find_all { |d| d.respond_to?(:close) }
        .each(&:close)
    end

    def transform_stream(stream, t)
      Enumerator.new do |y|
        stream.each do |input_row|
          returned_row = t.process(input_row) do |yielded_row|
            y << yielded_row
          end
          y << returned_row if returned_row
        end
        if t.respond_to?(:close)
          t.close do |close_row|
            y << close_row
          end
        end
      end
    end

    def source_stream(sources)
      Enumerator.new do |y|
        sources.each do |source|
          source.each { |r| y << r }
        end
      end
    end

    def process_rows(sources, transforms, destinations)
      stream = source_stream(sources)
      recurser = lambda { |s, t| transform_stream(s, t) }
      transforms.inject(stream, &recurser).each do |r|
        destinations.each { |d| d.write(r) }
      end
    end

    def to_instances(definitions, allow_block = false, allow_class = true,
      section = nil, start_index = 0, receipt = nil)
      definitions.each_with_index.map do |definition, index|
        instance = to_instance(
          *definition.values_at(:klass, :args, :block),
          allow_block, allow_class
        )
        next instance unless receipt
        stage = receipt.record_stage(
          section, start_index + index, definition, definition.fetch(:args, [])
        )
        wrap_for_receipt(section, instance, stage, receipt)
      end
    end

    def to_instance(klass, args, block, allow_block, allow_class)
      if klass && block
        fail "Class and block form cannot be used together at the moment"
      elsif klass
        fail "Class form is not allowed here" unless allow_class
        klass.new(*args)
      elsif block
        fail "Block form is not allowed here" unless allow_block
        AliasingProc.new(&block)
      else
        fail "Nil parameters not allowed here"
      end
    end

    private

    def wrap_for_receipt(section, instance, stage, receipt)
      case section
      when :sources then Receipt::RecordingSource.new(instance, stage, receipt)
      when :transforms then Receipt::RecordingTransform.new(instance, stage, receipt)
      when :destinations then Receipt::RecordingDestination.new(instance, stage, receipt)
      else Receipt::RecordingCallable.new(instance, stage, receipt)
      end
    end
  end
end
