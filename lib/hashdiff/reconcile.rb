# frozen_string_literal: true

module Hashdiff
  # Offline reconciliation of native Hashdiff.patch! change streams.
  #
  # Every station owns an ordered list of native changes. A station applies a
  # strict prefix of its list, each change is atomic (a single patch! call),
  # and stations may interleave. The engine enumerates every interleaving that
  # is compatible with the surviving observations, never computing a diff from
  # a final state.
  module Reconcile
    # Marker recorded as the replaced value when a '+' change creates a leaf
    # that did not exist before.
    ADDED_MARKER = :__hashdiff_reconcile_added__

    # Audit which changes were durably applied before the machine stopped.
    #
    # @param options [Hash]
    # @option options [Object] :original document both machines read first
    # @option options [Hash] :stations station id => ordered native changes
    # @option options [Hash] :prefixes station id => Integer, Range, [min, max]
    # @option options [Array] :observations partial surviving field checks
    # @option options [String] :delimiter property path delimiter
    # @return [Hash] certain conclusions, witness interleavings or a deadlock
    def self.audit(options = {})
      opts = options.each_with_object({}) { |(key, value), result| result[key.to_sym] = value }
      Runner.new(
        opts[:original],
        opts[:stations] || {},
        opts[:prefixes] || {},
        opts[:observations] || [],
        opts[:delimiter] || '.'
      ).run
    end

    # Render identity path parts in a stable, disambiguated string form.
    # Integer segments become array indices; string segments containing the
    # delimiter are quoted so literal keys stay distinct from nested paths.
    def self.format_parts(parts)
      string = String.new
      parts.each do |segment|
        if segment.is_a?(Integer)
          string << "[#{segment}]"
        else
          string << '.' unless string.empty?
          text = segment.to_s
          string << (text =~ /[.\[\]]/ ? text.inspect : text)
        end
      end
      string
    end

    # @private
    class IdentityNode
      attr_accessor :parts, :children

      def initialize(parts, children)
        @parts = parts
        @children = children
      end

      def hash
        [@parts, @children].hash
      end

      def eql?(other)
        other.is_a?(IdentityNode) && @parts == other.parts && @children == other.children
      end

      alias == eql?

      def deep_copy
        IdentityNode.new(@parts.dup, copy_children(@children))
      end

      private

      def copy_children(children)
        case children
        when Array
          children.map(&:deep_copy)
        when Hash
          children.each_with_object({}) do |(key, child), result|
            result[key.dup] = child.deep_copy
          end
        end
      end
    end

    # @private
    class Runner
      def initialize(original, stations, prefixes, observations, delimiter, explain: true)
        @original = original
        @delimiter = delimiter
        @explain = explain
        @stations = normalize_stations(stations)
        @prefixes = normalize_prefixes(prefixes)
        @observations = observations.map { |item| normalize_observation(item) }
        @step_order = []
        @station_gids = {}
        @stations.each do |station_id, changes|
          gids = []
          changes.each_with_index do |change, index|
            gid = "#{station_id}##{index}"
            @step_order << [station_id, index, change, gid]
            gids << gid
          end
          @station_gids[station_id] = gids
        end
      end

      def run
        @states = {}
        @good_memo = {}
        @profiles = Hash.new { |hash, key| hash[key] = {} }

        root_document = Marshal.load(Marshal.dump(@original))
        root_identity = build_identity(@original, [])
        @root_key = ensure_state(root_document, root_identity, empty_counts)
        @satisfiable = can_good?(@root_key)
        return assemble unless @satisfiable

        @back = build_spanning_tree
        build_witnesses
        assemble
      end

      private

      # A single applied change in the state graph.
      Edge = Struct.new(:gid, :change, :target_parts, :replaced, :child_key, keyword_init: true)

      def normalize_stations(stations)
        stations.each_with_object({}) do |(station_id, changes), result|
          result[station_id.to_s] = changes.map(&:dup)
        end
      end

      def normalize_prefixes(prefixes)
        @stations.each_with_object({}) do |(station_id, changes), result|
          spec =
            if prefixes.key?(station_id)
              prefixes[station_id]
            elsif prefixes.key?(station_id.to_sym)
              prefixes[station_id.to_sym]
            end
          min, max =
            case spec
            when Integer then [spec, spec]
            when Range then [spec.min, spec.max]
            when Array then [spec.first, spec.last]
            when Hash then [fetch_key(spec, :min, 'min'), fetch_key(spec, :max, 'max')]
            else [0, changes.size]
            end
          result[station_id] = [[min.to_i, 0].max, [max.to_i, changes.size].min]
        end
      end

      def normalize_observation(item)
        if item.key?('stable_parts')
          parts = item['stable_parts'].dup
          stable = true
        elsif item.key?(:stable_parts)
          parts = item[:stable_parts].dup
          stable = true
        else
          parts =
            if item.key?('parts')
              item['parts'].dup
            else
              to_parts(fetch_key(item, :path, 'path'))
            end
          stable = fetch_key(item, :stable, 'stable') == true
        end
        state = fetch_key(item, :state, 'state')
        state = state.nil? ? 'present' : state.to_s
        {
          'parts' => parts,
          'stable' => stable,
          'state' => state,
          'value' => fetch_key(item, :value, 'value')
        }
      end

      def fetch_key(item, symbol, string)
        return item[symbol] if item.key?(symbol)
        item[string] if item.key?(string)
      end

      def to_parts(path)
        return path.dup if path.is_a?(Array)
        Hashdiff.decode_property_path(path, @delimiter)
      end

      def empty_counts
        @stations.each_with_object({}) { |(station_id, _), counts| counts[station_id] = 0 }
      end

      def ensure_state(document, identities, counts)
        key = [counts, document, identities]
        return key if @states.key?(key)

        terminal_ok =
          if prefix_satisfied?(counts)
            violations(document, identities).empty?
          end
        @states[key] = {
          document: document,
          identities: identities,
          counts: counts,
          terminal_ok: terminal_ok,
          edges: []
        }
        expand_state(key)
        key
      end

      def expand_state(key)
        state = @states[key]
        @stations.each do |station_id, changes|
          applied = state[:counts][station_id]
          next if applied >= changes.size
          next if applied + 1 > @prefixes[station_id].last

          document = Marshal.load(Marshal.dump(state[:document]))
          identities = state[:identities].deep_copy
          event = try_apply(document, identities, changes[applied], station_id, applied)
          next unless event

          child_key = ensure_state(document, identities, state[:counts].merge(station_id => applied + 1))
          state[:edges] << Edge.new(
            gid: event[:gid],
            change: event[:change],
            target_parts: event[:target_parts],
            replaced: event[:replaced],
            child_key: child_key
          )
        end
      end

      # Whether a good terminal (prefix in range and every observation met) is
      # reachable from this state, including stopping here. Memoized over the
      # content-addressed state graph, which never exceeds 2**total_orders.
      def can_good?(key)
        return @good_memo[key] if @good_memo.key?(key)

        state = @states[key]
        @good_memo[key] =
          if state[:terminal_ok]
            true
          else
            state[:edges].any? { |edge| can_good?(edge.child_key) }
          end
      end

      # Spanning tree over the reachable state graph so any state has a valid
      # replayable prefix from the root.
      def build_spanning_tree
        back = {}
        pending = [@root_key]
        until pending.empty?
          key = pending.pop
          @states[key][:edges].each do |edge|
            next if back.key?(edge.child_key) || edge.child_key == @root_key

            back[edge.child_key] = [key, edge]
            pending << edge.child_key
          end
        end
        back
      end

      def prefix_events(key)
        events = []
        while key != @root_key
          parent_key, edge = @back.fetch(key)
          events << edge
          key = parent_key
        end
        events.reverse
      end

      # Extend a good state along good edges until a good terminal is reached.
      def suffix_events(key)
        events = []
        until @states[key][:terminal_ok]
          edge = @states[key][:edges].find { |item| can_good?(item.child_key) }
          raise 'inconsistent goodness' unless edge

          events << edge
          key = edge.child_key
        end
        events
      end

      def build_witnesses
        event_lists = {}

        good_variant_edges.each do |source_key, edge|
          events = prefix_events(source_key) + [edge] + suffix_events(edge.child_key)
          event_lists[events.map(&:gid)] = events
        end

        good_terminal_keys = @states.keys.select { |key| @states[key][:terminal_ok] }
        never_applied_witness = {}
        @step_order.each do |station_id, index, _change, gid|
          next unless good_terminal_keys.any? { |key| @states[key][:counts][station_id] <= index }

          terminal_key = good_terminal_keys.find { |key| @states[key][:counts][station_id] <= index }
          events = prefix_events(terminal_key)
          event_lists[events.map(&:gid)] = events
          never_applied_witness[gid] = events.map(&:gid)
        end

        @witness_list = event_lists.values.map { |events| build_witness(events) }
        @witness_list.each_with_index do |witness, witness_id|
          witness['id'] = witness_id
        end
        witness_id_by_order = {}
        @witness_list.each { |witness| witness_id_by_order[witness['applied_order']] = witness['id'] }

        @witness_list.each do |witness|
          witness['events'].each do |event|
            profile = {
              'applied' => true,
              'target_parts' => event['target_parts'],
              'target_path' => event['target_path'],
              'replaced' => event['replaced']
            }
            @profiles[event['step']][profile] ||= profile.merge('witness_id' => witness['id'])
          end
        end

        never_applied_witness.each do |gid, order|
          profile = {
            'applied' => false,
            'target_parts' => nil,
            'target_path' => nil,
            'replaced' => nil
          }
          @profiles[gid][profile] ||= profile.merge('witness_id' => witness_id_by_order[order])
        end
      end

      # Every edge that is itself on some valid path: both ends can still
      # reach a good terminal. Each distinct (order, profile) appears here.
      def good_variant_edges
        seen = {}
        @states.each do |key, state|
          next unless can_good?(key)

          state[:edges].each do |edge|
            next unless can_good?(edge.child_key)

            variant = [edge.gid, edge.target_parts, edge.replaced]
            seen[variant] ||= [key, edge]
          end
        end
        seen.values
      end

      def build_witness(events)
        last_key = events.empty? ? @root_key : events.last.child_key
        document = @states[last_key][:document]
        counts = @states[last_key][:counts]
        {
          'id' => 0,
          'applied_order' => events.map(&:gid),
          'events' => events.map do |event|
            {
              'step' => event.gid,
              'change' => Marshal.load(Marshal.dump(event.change)),
              'target_parts' => event.target_parts,
              'target_path' => Reconcile.format_parts(event.target_parts),
              'replaced' => render_value(event.replaced)
            }
          end,
          'replay' => events.map { |event| Marshal.load(Marshal.dump(event.change)) },
          'final_document' => Marshal.load(Marshal.dump(document)),
          'applied_prefix_lengths' => counts.dup
        }
      end

      def prefix_satisfied?(counts)
        @prefixes.all? do |station_id, (min, max)|
          applied = counts[station_id]
          applied >= min && applied <= max
        end
      end

      def violations(document, identities)
        @observations.each_with_index.each_with_object([]) do |(observation, index), result|
          next if observation['state'] == 'unknown'

          exists, value =
            if observation['stable']
              resolve_stable_leaf(identities, document, observation['parts'], observation['state'])
            else
              resolve_leaf(document, observation['parts'])
            end
          ok =
            if observation['state'] == 'absent'
              !exists
            else
              exists && value == observation['value']
            end
          result << { 'index' => index, 'observation' => observation } unless ok
        end
      end

      def resolve_stable_leaf(identities, document, wanted_parts, state)
        if state == 'absent'
          [identity_contains?(identities, wanted_parts), nil]
        else
          find_stable_value(identities, document, wanted_parts)
        end
      end

      def identity_contains?(node, wanted_parts)
        return true if node.parts.size >= wanted_parts.size &&
                       node.parts[0...wanted_parts.size] == wanted_parts

        case node.children
        when Array
          node.children.any? { |child| identity_contains?(child, wanted_parts) }
        when Hash
          node.children.values.any? { |child| identity_contains?(child, wanted_parts) }
        else
          false
        end
      end

      def find_stable_value(id_node, doc_node, wanted_parts)
        return [true, doc_node] if id_node.parts == wanted_parts

        case id_node.children
        when Array
          return [false, nil] unless doc_node.is_a?(Array)

          id_node.children.each_with_index do |child, index|
            found, value = find_stable_value(child, doc_node[index], wanted_parts)
            return [true, value] if found
          end
          [false, nil]
        when Hash
          return [false, nil] unless doc_node.is_a?(Hash)

          id_node.children.each do |key, child|
            next unless doc_node.key?(key)

            found, value = find_stable_value(child, doc_node[key], wanted_parts)
            return [true, value] if found
          end
          [false, nil]
        else
          [false, nil]
        end
      end

      def resolve_leaf(document, parts)
        parent = resolve_container(document, parts[0...-1])
        return [false, nil] unless parent

        leaf = parts.last
        if leaf_exists?(parent, leaf)
          [true, parent[leaf]]
        else
          [false, nil]
        end
      end

      def resolve_container(document, parts)
        current = document
        parts.each do |segment|
          if segment.is_a?(Integer)
            return nil unless current.is_a?(Array) && segment >= 0 && segment < current.size
          else
            return nil unless current.is_a?(Hash) && current.key?(segment)
          end
          current = current[segment]
        end
        current
      end

      def leaf_exists?(container, leaf)
        if container.is_a?(Array)
          leaf.is_a?(Integer) && leaf >= 0 && leaf < container.size
        else
          container.is_a?(Hash) && container.key?(leaf)
        end
      end

      # Applies exactly one native change through Hashdiff.patch! so the
      # operation semantics stay identical to production. Returns nil when the
      # change cannot apply (broken path, wrong container, out of range).
      def try_apply(document, identities, change, station_id, index)
        parts = to_parts(change[1])
        return nil if parts.empty?

        parent = resolve_container(document, parts[0...-1])
        return nil unless parent

        leaf = parts.last
        case change[0]
        when '~', '-'
          return nil unless leaf_exists?(parent, leaf)
          replaced = parent[leaf]
        when '+'
          if parent.is_a?(Array)
            return nil unless leaf.is_a?(Integer) && leaf >= 0 && leaf <= parent.size
          end
          replaced = leaf_exists?(parent, leaf) ? parent[leaf] : ADDED_MARKER
        else
          return nil
        end

        target_node = identity_at(identities, parts)
        target_parts = target_node ? target_node.parts : parts
        Hashdiff.patch!(document, [change], delimiter: @delimiter)
        update_identities!(identities, parts, change[0], change)

        {
          gid: "#{station_id}##{index}",
          station: station_id,
          index: index,
          change: change,
          target_parts: target_parts,
          replaced: replaced
        }
      rescue StandardError
        nil
      end

      # Parallel identity tree: every node carries the stable path parts it
      # had in the original document, surviving inserts and deletes.
      def build_identity(object, parts)
        children =
          case object
          when Array
            object.each_with_index.map { |value, index| build_identity(value, parts + [index]) }
          when Hash
            object.each_with_object({}) do |(key, value), result|
              result[key] = build_identity(value, parts + [key])
            end
          end
        IdentityNode.new(parts, children)
      end

      def identity_at(identities, parts)
        current = identities
        parts.each do |segment|
          container = current.children
          if segment.is_a?(Integer)
            return nil unless container.is_a?(Array) && segment >= 0 && segment < container.size
          else
            return nil unless container.is_a?(Hash) && container.key?(segment)
          end
          current = container[segment]
        end
        current
      end

      def update_identities!(identities, parts, operation, change)
        parent = identity_at(identities, parts[0...-1])
        return unless parent

        leaf = parts.last
        case operation
        when '~'
          existing = parent.children[leaf]
          base_parts = existing ? existing.parts : parts
          parent.children[leaf] = build_identity(change[3], base_parts)
        when '+'
          if parent.children.is_a?(Array)
            parent.children.insert(leaf, build_identity(change[2], parts))
          else
            existing = parent.children[leaf]
            base_parts = existing ? existing.parts : parts
            parent.children[leaf] = build_identity(change[2], base_parts)
          end
        when '-'
          if parent.children.is_a?(Array)
            parent.children.delete_at(leaf)
          else
            parent.children.delete(leaf)
          end
        end
      end

      def render_value(value)
        value == ADDED_MARKER ? '@added' : value
      end

      def assemble
        report = {
          'satisfiable' => @satisfiable,
          'orders' => build_orders,
          'witnesses' => @satisfiable ? @witness_list : []
        }
        return report if @satisfiable || !@explain

        report['unsatisfiable'] = build_unsatisfiable
        report
      end

      def build_orders
        @station_gids.each_with_object({}) do |(station_id, gids), result|
          result[station_id] = gids.map do |gid|
            variants = @profiles[gid].values
            cell = { 'order' => gid.split('#').last.to_i, 'change' => change_for(gid) }
            if variants.size == 1
              cell.merge!(variant_fields(variants.first).merge('status' => 'certain'))
            else
              sorted = variants.sort_by { |variant| Marshal.dump(variant) }
              cell.merge!(
                'status' => 'uncertain',
                'profiles' => sorted.map { |variant| variant_fields(variant) },
                'witness_pair' => sorted.first(2).map { |variant| variant['witness_id'] }
              )
            end
            cell
          end
        end
      end

      def variant_fields(variant)
        {
          'applied' => variant['applied'],
          'target_path' => variant['target_path'],
          'target_parts' => variant['target_parts'],
          'replaced' => variant['replaced'],
          'witness_id' => variant['witness_id']
        }
      end

      def change_for(gid)
        step = @step_order.find { |item| item[3] == gid }
        Marshal.load(Marshal.dump(step[2]))
      end

      def build_unsatisfiable
        {
          'observations' => @observations,
          'prefix_ranges' => @prefixes,
          'terminal_states_checked' => @states.count { |_key, state| !state[:terminal_ok].nil? },
          'blocking_constraints' => blocking_constraints
        }
      end

      # A constraint is blocking when removing it alone makes the audit
      # satisfiable; jointly deadlocked sets are reported via the full lists.
      def blocking_constraints
        blocking = []
        @observations.each_with_index do |_observation, index|
          remaining = @observations.reject.with_index { |_, other| other == index }
          next unless satisfiable_with?(@prefixes, remaining)

          blocking << {
            'kind' => 'observation',
            'index' => index,
            'constraint' => @observations[index]
          }
        end
        @prefixes.each do |station_id, range|
          relaxed = @prefixes.dup
          relaxed[station_id] = [0, @stations[station_id].size]
          next unless satisfiable_with?(relaxed, @observations)

          blocking << {
            'kind' => 'prefix',
            'station' => station_id,
            'range' => range
          }
        end
        blocking
      end

      def satisfiable_with?(prefixes, observations)
        Runner.new(
          @original,
          @stations,
          prefixes,
          observations,
          @delimiter,
          explain: false
        ).run['satisfiable']
      end
    end
  end
end
