# frozen_string_literal: true

require "fileutils"
require_relative "types"

module Open3
  module Preflight
    # A receiver slot that a stage diagnostic may be redirected to.
    #
    # +io+ is an optional live, pre-opened handle supplied by the operator's
    # scenario (the "actual receiving piece"). The engine only inspects it
    # (fd/stat/position probe); every trial run writes to sandbox replicas
    # built from +topology+, never to the formal path.
    class ReceiverSlot
      attr_reader :id, :label, :formal_path, :seed, :io, :topology,
                  :dup_of, :same_path_as, :mode, :replica_path

      def initialize(id, label:, formal_path: nil, seed: nil, io: nil,
                     topology: :distinct, dup_of: nil, same_path_as: nil,
                     mode: "r+")
        @id = id.to_s
        @label = label || id.to_s
        @formal_path = formal_path
        @seed = seed.to_s.b unless seed.nil?
        @io = io
        @topology = topology.to_sym
        @dup_of = dup_of.to_s if dup_of
        @same_path_as = same_path_as.to_s if same_path_as
        @mode = mode
        @replica_path = nil
      end

      def seeded?
        !@seed.nil?
      end

      def seed_bytes
        @seed || "".b
      end

      def assign_replica_path!(path)
        @replica_path = path
      end

      def to_h
        {
          id: id,
          label: label,
          formal_path: formal_path,
          replica_path: replica_path,
          topology: topology,
          dup_of: dup_of,
          same_path_as: same_path_as,
          mode: mode,
          seeded: seeded?,
          seed_hex: seed_bytes.unpack1("H*")
        }
      end
    end

    # One selectable configuration: global redirect fragments plus per-stage
    # redirect fragments, an additive change cost and the parent fd-lifecycle
    # policy under test.
    class Candidate
      attr_reader :id, :label, :cost, :changes, :global_redirects,
                  :stage_redirects, :retain_parent_write_end, :tags, :note

      def initialize(id, cost, label:, changes: [], global_redirects: {},
                     stage_redirects: {}, retain_parent_write_end: false,
                     tags: [], note: nil)
        @id = id.to_s
        @label = label || id.to_s
        @cost = cost.to_i
        @changes = changes
        @global_redirects = global_redirects
        @stage_redirects = stage_redirects
        @retain_parent_write_end = retain_parent_write_end
        @tags = tags
        @note = note
      end

      # Merged redirect spec for one stage: global fragment first, then the
      # per-stage override.
      def redirects_for(stage_id)
        (@global_redirects || {}).merge(@stage_redirects.fetch(stage_id, {}))
      end

      def redirect_plan_h
        plan = {}
        stage_redirects.each do |stage_id, ports|
          plan[stage_id.to_s] = ports.transform_values { |spec| describe_spec(spec) }
        end
        if global_redirects.any?
          plan["_global"] = global_redirects.transform_values { |spec| describe_spec(spec) }
        end
        plan["retain_parent_write_end"] = retain_parent_write_end
        plan
      end

      def describe_spec(spec)
        case spec
        when ReceiverBinding then spec.describe
        when ReceiverSlot then "receiver:#{spec.id}"
        when Symbol then ":#{spec}"
        when Array
          if spec.size == 2 && spec.first.to_s == "child"
            "[:child, :#{spec[1].to_s}]"
          else
            spec.map { |part| part.is_a?(Symbol) ? ":#{part}" : part.to_s }.inspect
          end
        when IO then "#<IO:fd #{spec.fileno} #{spec.inspect}>"
        else spec.to_s
        end
      end
    end

    class Stage
      attr_reader :id, :label, :command, :expected_diagnostic

      def initialize(id, label:, command:, expected_diagnostic: nil)
        @id = id.to_s
        @label = label || id.to_s
        @command = command
        @expected_diagnostic = expected_diagnostic
      end

      def command_h
        @command.map { |part| part.to_s }
      end
    end

    class Scenario
      attr_accessor :name, :timeout, :eof_timeout, :workdir, :formal_root,
                    :expected_product, :first_input, :first_input_encoding,
                    :diagnostic_markers

      attr_reader :stages, :receivers, :candidates

      def initialize(name = "open3-three-stage-preflight")
        @name = name
        @timeout = 8.0
        @eof_timeout = 1.5
        @workdir = nil
        @formal_root = nil
        @expected_product = nil
        @first_input = nil
        @first_input_encoding = "binary"
        @stages = []
        @receivers = []
        @candidates = []
      end

      def add_stage(stage)
        @stages << stage
        stage
      end

      def stage(id)
        @stages.find { |s| s.id == id.to_s } or raise ScenarioLoadError, "unknown stage #{id.inspect}"
      end

      def add_receiver(slot)
        @receivers << slot
        slot
      end

      def receiver(id)
        @receivers.find { |r| r.id == id.to_s } or raise ScenarioLoadError, "unknown receiver #{id.inspect}"
      end

      def add_candidate(candidate)
        @candidates << candidate
        candidate
      end

      def candidate(id)
        @candidates.find { |c| c.id == id.to_s }
      end

      def validate!
        raise ScenarioLoadError, "scenario needs at least one stage" if @stages.empty?
        ids = @stages.map(&:id)
        raise ScenarioLoadError, "stage ids must be unique" if ids.uniq.size != ids.size
        @candidates.each do |c|
          c.stage_redirects.keys.each { |sid| stage(sid) }
          c.stage_redirects.each_value do |ports|
            ports.each_value { |spec| assert_known_spec!(spec) }
          end
          c.global_redirects.each_value { |spec| assert_known_spec!(spec) }
        end
        @receivers.each do |r|
          if r.dup_of && !receiver?(r.dup_of)
            raise ScenarioLoadError, "receiver #{r.id} dup_of unknown receiver #{r.dup_of}"
          end
          if r.same_path_as && !receiver?(r.same_path_as)
            raise ScenarioLoadError, "receiver #{r.id} same_path_as unknown receiver #{r.same_path_as}"
          end
        end
        true
      end

      def receiver?(id)
        @receivers.any? { |r| r.id == id.to_s }
      end

      def to_h
        {
          name: name,
          timeout: timeout,
          eof_timeout: eof_timeout,
          expected_product_hex: expected_product&.unpack1("H*"),
          first_input_hex: first_input&.unpack1("H*"),
          stages: stages.map { |s| { id: s.id, label: s.label, command: s.command_h } },
          receivers: receivers.map(&:to_h),
          candidates: candidates.map { |c| c.redirect_plan_h.merge(id: c.id, label: c.label, cost: c.cost) }
        }
      end

      private

      def assert_known_spec!(spec)
        case spec
        when ReceiverBinding, ReceiverSlot, IO, String, Symbol, Array, NilClass
          true
        else
          raise ScenarioLoadError, "unsupported redirect spec: #{spec.inspect}"
        end
      end
    end

    # DSL used by Ruby scenario files and the built-in narrative scenario.
    class ScenarioDSL
      def initialize(scenario = Scenario.new)
        @scenario = scenario
      end

      attr_reader :scenario

      def self.build(name = nil, &block)
        dsl = new(Scenario.new(name || "dsl-scenario"))
        dsl.instance_eval(&block) if block
        dsl.scenario.validate!
        dsl.scenario
      end

      def name(value)
        @scenario.name = value
      end

      def timeout(value)
        @scenario.timeout = value.to_f
      end

      def eof_timeout(value)
        @scenario.eof_timeout = value.to_f
      end

      def workdir(value)
        @scenario.workdir = value
      end

      def formal_root(value)
        @scenario.formal_root = value
      end

      def expected_product(bytes)
        @scenario.expected_product = bytes.to_s.b
      end

      def diagnostic_markers(markers)
        @scenario.diagnostic_markers = markers
      end

      def first_input(bytes)
        @scenario.first_input = bytes.to_s.b
      end

      def stage(id, label: nil, command:, expected_diagnostic: nil)
        @scenario.add_stage(Stage.new(id, label: label, command: command,
                                     expected_diagnostic: expected_diagnostic))
      end

      def receiver(id, **kwargs)
        @scenario.add_receiver(ReceiverSlot.new(id, **kwargs))
      end

      def recv(id)
        ReceiverBinding.new(slot_id: id.to_s)
      end

      alias_method :binding, :recv

      def candidate(id, cost:, label: nil, changes: [], retain_parent_write_end: false,
                    tags: [], note: nil, &block)
        cand = Candidate.new(id, cost, label: label, changes: changes,
                             retain_parent_write_end: retain_parent_write_end,
                             tags: tags, note: note)
        if block
          builder = CandidateDSL.new(cand)
          builder.instance_exec(builder, &block)
        end
        @scenario.add_candidate(cand)
        cand
      end

      def method_missing(method, *args, &block)
        if @scenario.respond_to?(method)
          @scenario.public_send(method, *args, &block)
        else
          super
        end
      end

      def respond_to_missing?(method, include_private = false)
        @scenario.respond_to?(method) || super
      end
    end

    class CandidateDSL
      def initialize(candidate)
        @candidate = candidate
      end

      def recv(id)
        ReceiverBinding.new(slot_id: id.to_s)
      end
      alias_method :binding, :recv

      def global(port, spec)
        @candidate.global_redirects[port.to_sym] = spec
      end

      def redirect(stage_id, port, spec)
        @candidate.stage_redirects[stage_id.to_s] ||= {}
        @candidate.stage_redirects[stage_id.to_s][port.to_sym] = spec
      end

      def stage(stage_id, ports)
        ports.each { |port, spec| redirect(stage_id, port, spec) }
      end

      def err(stage_id, spec)
        redirect(stage_id, :err, spec)
      end

      def out(stage_id, spec)
        redirect(stage_id, :out, spec)
      end

      def in(stage_id, spec)
        redirect(stage_id, :in, spec)
      end
    end
  end
end
