# frozen_string_literal: true

module Open3
  module Preflight
    # Static analysis of Ruby 4.x-style child port references such as
    # `[:child, :out]`. Such a reference makes one descriptor follow the
    # redirect action of another descriptor of the *same* spawned child; the
    # native spawn implementation builds a small graph and rejects cycles
    # with `ArgumentError: cyclic child fd redirection from N`.
    #
    # The analyzer mirrors that graph so the preflight can report the cycle
    # before (or alongside) the real spawn attempt.
    module RedirectGraph
      PORT_FDS = {
        in: 0, stdin: 0, in_fd: 0,
        out: 1, stdout: 1, out_fd: 1,
        err: 2, stderr: 2, err_fd: 2
      }.freeze

      FD_PORTS = { 0 => :in, 1 => :out, 2 => :err }.freeze

      module_function

      def child_port_ref(spec)
        return nil unless spec.is_a?(Array) && spec.size == 2
        return nil unless spec.first.respond_to?(:to_s) && spec.first.to_s == "child"
        port = spec[1].is_a?(Symbol) ? spec[1] : spec[1].to_s.to_sym
        PORT_FDS.key?(port) ? port : nil
      end

      # +opts+ is the effective spawn option hash for one stage with keys
      # :in/:out/:err already merged with the pipeline-fixed ports.
      def analyze_stage(opts)
        actions = {}
        { in: 0, out: 1, err: 2 }.each do |port, fd|
          actions[fd] = opts[port]
        end
        edges = {}
        refs = {}
        actions.each do |fd, spec|
          ref = child_port_ref(spec)
          next unless ref
          target_fd = PORT_FDS[ref]
          edges[fd] = target_fd
          refs[fd] = ref
        end
        cycle_nodes = find_cycle(edges)
        {
          edges: edges,
          refs: refs,
          cycle: cycle_nodes,
          cycle_path: cycle_nodes ? cycle_path(cycle_nodes, edges) : nil,
          err_follows_own_out: refs[2] == :out
        }
      end

      def find_cycle(edges)
        visited = {}
        edges.each_key do |start|
          stack = []
          seen = {}
          node = start
          while node
            if seen.key?(node)
              idx = stack.index(node)
              return stack[idx..] if idx
            end
            break if visited[node]
            visited[node] = true
            seen[node] = true
            stack << node
            node = edges[node]
          end
        end
        nil
      end

      def cycle_path(cycle_nodes, edges)
        path = cycle_nodes.dup
        node = cycle_nodes.last
        loop do
          nxt = edges[node]
          break if nxt.nil? || nxt == cycle_nodes.first
          path << nxt
          node = nxt
        end
        path << cycle_nodes.first
        path.map { |fd| "fd#{fd}(:#{FD_PORTS[fd]})" }.join(" -> ")
      end

      # Human-readable description of a redirect spec for reports.
      def describe(spec)
        case spec
        when nil then "<inherit>"
        when ReceiverBinding then spec.describe
        when ReceiverSlot then "receiver:#{spec.id}"
        when Symbol then ":#{spec}"
        when IO then "#<IO:fd #{spec.fileno}>"
        when Array
          if (ref = child_port_ref(spec))
            "[:child, :#{ref}]"
          else
            spec.inspect
          end
        else spec.to_s
        end
      end
    end
  end
end
