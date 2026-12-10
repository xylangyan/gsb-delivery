# frozen_string_literal: true

module RGeo
  module Shapefile
    # A junction known to the archivist. Its XY position is the physical
    # location it may join; its Z, when measured, is the level of that
    # junction. +tolerance+ is the permitted vertical difference for
    # endpoints whose Z was actually measured.
    class Junction
      attr_reader :id, :x, :y, :z, :tolerance

      def initialize(id_ = nil, x_ = nil, y_ = nil, z_ = nil, measured_z_ = nil, tolerance_ = 0.0, **opts_)
        id_ = opts_[:id] if id_.nil? && opts_.key?(:id)
        x_ = opts_[:x] if x_.nil? && opts_.key?(:x)
        y_ = opts_[:y] if y_.nil? && opts_.key?(:y)
        z_ = opts_[:z] if z_.nil? && opts_.key?(:z)
        measured_z_ = opts_[:measured_z] if measured_z_.nil? && opts_.key?(:measured_z)
        tolerance_ = opts_[:tolerance] if tolerance_.nil? && opts_.key?(:tolerance)
        @id = id_.to_s
        @x = x_
        @y = y_
        @z = z_
        @z_measured = measured_z_.nil? ? !z_.nil? : measured_z_
        @tolerance = tolerance_.nil? ? 0.0 : tolerance_.to_f
      end

      def z_measured?
        @z_measured
      end
      alias measured_z? z_measured?

      def has_position?
        !@x.nil? && !@y.nil?
      end

      def same_position?(x_, y_)
        return true unless has_position?
        _near?(@x, x_) && _near?(@y, y_)
      end

      def with_tolerance(value_)
        Junction.new(@id, @x, @y, @z, @z_measured, value_)
      end

      def to_h
        {
          id: @id,
          x: @x,
          y: @y,
          z: @z,
          z_measured: z_measured?,
          tolerance: @tolerance
        }
      end

      private

      def _near?(a_, b_)
        return false if a_.nil? || b_.nil?
        (a_.to_f - b_.to_f).abs <= 1e-9
      end
    end

    # One endpoint's permission to join one junction, with an optional
    # per-candidate vertical allowance.
    class JunctionCandidate
      attr_reader :endpoint, :junction, :max_z_difference

      def initialize(endpoint_, junction_, max_z_difference_ = nil)
        @endpoint = endpoint_
        @junction = junction_
        @max_z_difference = max_z_difference_
      end

      def tolerance
        @max_z_difference.nil? ? @junction.tolerance : @max_z_difference.to_f
      end

      def position_ok?
        @junction.same_position?(@endpoint.x, @endpoint.y)
      end

      def z_difference
        return nil unless @endpoint.z_measured? && @junction.z_measured?
        (@endpoint.z - @junction.z).abs
      end

      def z_ok?
        return true unless @endpoint.z_measured?
        return false unless @junction.z_measured?
        z_difference <= tolerance
      end

      def valid?
        position_ok? && z_ok?
      end

      def invalid_reason
        return nil if valid?
        return :position_mismatch unless position_ok?
        return :junction_z_unknown if @endpoint.z_measured? && !@junction.z_measured?
        :z_difference_exceeds_tolerance
      end

      def to_h
        {
          endpoint: @endpoint.id,
          junction: @junction.id,
          max_z_difference: @max_z_difference,
          tolerance: tolerance,
          z_difference: z_difference,
          valid: valid?,
          invalid_reason: invalid_reason
        }
      end
    end

    # A junction registry plus connectivity and separation tickets. It never
    # fabricates nodes at crossings or shared XY coordinates: only approved,
    # selected junctions and the original parts connect endpoints.
    class Network
      attr_reader :inventory, :junctions, :connection_tickets, :isolation_tickets

      def initialize(inventory_ = nil)
        @inventory = inventory_ || Inventory.new
        if @inventory.is_a?(Array) || @inventory.is_a?(Hash)
          @inventory = Inventory.new(@inventory)
        end
        @junctions = {}
        @candidates = {}
        @connection_tickets = []
        @isolation_tickets = []
        @pins = {}
        @component_cache = {}
        @audit = nil
      end

      def add_source(path_, name_ = nil)
        @inventory.add_source(path_, name_)
        @component_cache.clear
        _invalidate
        self
      end

      def add_junction(id_, endpoints: nil, x: nil, y: nil, z: nil,
                       measured_z: nil, tolerance: 0.0, **opts_)
        endpoints ||= opts_[:endpoint]
        junction_ = Junction.new(id_, x, y, z, measured_z, tolerance)
        if @junctions.key?(junction_.id)
          existing_ = @junctions[junction_.id]
          unless existing_.to_h == junction_.to_h
            raise ArgumentError, "junction #{junction_.id.inspect} already registered differently"
          end
          junction_ = existing_
        else
          @junctions[junction_.id] = junction_
        end
        Array(endpoints).each { |endpoint_| approve(endpoint_, junction_.id) }
        _invalidate
        junction_
      end
      alias register_junction add_junction
      alias junction add_junction
      alias define_junction add_junction

      def junction_for(id_)
        @junctions[id_.to_s]
      end

      def approve(endpoint_, junction_, max_z_difference: nil, **opts_)
        endpoint_ref_ = endpoint_reference(endpoint_)
        junction_id_ = junction_.is_a?(Junction) ? junction_.id : junction_.to_s
        junction_obj_ = @junctions[junction_id_]
        raise ArgumentError, "unknown junction #{junction_id_.inspect}" unless junction_obj_
        if max_z_difference.nil?
          max_z_difference = opts_[:max_dz] || opts_[:tolerance]
        end
        candidate_ = JunctionCandidate.new(endpoint_ref_, junction_obj_, max_z_difference)
        list_ = (@candidates[endpoint_ref_.key] ||= [])
        index_ = list_.index { |choice_| choice_.junction.id == junction_id_ }
        if index_
          list_[index_] = candidate_
        else
          list_ << candidate_
        end
        _invalidate
        candidate_
      end
      alias approve_endpoint approve
      alias add_candidate approve
      alias permit approve

      def candidates_for(endpoint_, valid_only_ = false)
        endpoint_ref_ = endpoint_reference(endpoint_)
        list_ = @candidates[endpoint_ref_.key] || []
        valid_only_ ? list_.select(&:valid?) : list_
      end

      def candidates
        @candidates
      end

      def invalid_candidates
        @candidates.values.flatten.reject(&:valid?)
      end

      def connect(a_, b_, note_ = nil)
        _add_ticket(@connection_tickets, [endpoint_reference(a_), endpoint_reference(b_)], note_)
      end
      alias require_connected connect
      alias add_connection connect
      alias route_ticket connect
      alias connect_endpoints connect

      def separate(a_, b_, note_ = nil)
        _add_ticket(@isolation_tickets, [endpoint_reference(a_), endpoint_reference(b_)], note_)
      end
      alias require_separate separate
      alias add_isolation separate
      alias isolate separate
      alias isolation_ticket separate

      def remove_isolation(a_, b_ = nil)
        if b_.nil?
          target_ = endpoint_reference(a_)
          @isolation_tickets.reject! { |ticket_| ticket_[:endpoints].include?(target_) }
        else
          pair_ = [endpoint_reference(a_).key, endpoint_reference(b_).key]
          @isolation_tickets.reject! do |ticket_|
            keys_ = ticket_[:endpoints].map(&:key)
            keys_ == pair_ || keys_.reverse == pair_
          end
        end
        _invalidate
        self
      end
      alias withdraw_isolation remove_isolation
      alias remove_isolation_ticket remove_isolation

      def clear_isolations
        @isolation_tickets.clear
        _invalidate
        self
      end

      # Force one endpoint's selected junction. Tickets still have to hold in
      # the same registry, and the junction must be one already approved for
      # this endpoint.
      def pin(endpoint_, junction_, **opts_)
        endpoint_ref_ = endpoint_reference(endpoint_)
        junction_id_ = junction_.is_a?(Junction) ? junction_.id : junction_.to_s
        choices_ = @candidates[endpoint_ref_.key] || []
        candidate_ = choices_.find { |choice_| choice_.junction.id == junction_id_ }
        unless candidate_
          # A per-component tolerance can still be supplied when the
          # junction was approved only globally.
          junction_obj_ = @junctions[junction_id_]
          raise ArgumentError, "unknown junction #{junction_id_.inspect}" unless junction_obj_
          candidate_ = approve(endpoint_ref_, junction_obj_, **opts_)
        end
        raise ArgumentError, "#{endpoint_ref_.id} is not approved for #{junction_id_}" if candidate_.nil?
        @pins[endpoint_ref_.key] = junction_id_
        _invalidate
        self
      end
      alias select_junction pin
      alias choose pin

      def unpin(endpoint_)
        @pins.delete(endpoint_reference(endpoint_).key)
        _invalidate
        self
      end

      def pins
        @pins.dup
      end
      alias withdraw_isolations clear_isolations

      def connections
        @connection_tickets.map { |ticket_| ticket_[:endpoints].map(&:id) }
      end

      def isolations
        @isolation_tickets.map { |ticket_| ticket_[:endpoints].map(&:id) }
      end

      def audit
        @audit ||= ComponentAuditor.new(self, @component_cache).run
      end
      alias solve audit
      alias verify audit
      alias check audit

      def components
        audit.components
      end

      def connected?(a_, b_)
        audit.connected?(a_, b_)
      end

      def path_between(a_, b_)
        audit.path_between(a_, b_)
      end

      def endpoint_reference(ref_, _side_ = nil, _part_index_ = nil, _record_index_ = nil) # :nodoc:
        key_ =
          if ref_.is_a?(Endpoint)
            ref_.key
          elsif ref_.is_a?(String)
            pieces_ = ref_.split(":")
            raise ArgumentError, "endpoint reference must be source:record:part:side" unless pieces_.size == 4
            [pieces_[0], Integer(pieces_[1]), Integer(pieces_[2]), pieces_[3].to_sym]
          elsif ref_.is_a?(Array)
            [ref_[0].to_s, Integer(ref_[1]), Integer(ref_[2]), ref_[3].to_sym]
          else
            raise ArgumentError, "invalid endpoint reference #{ref_.inspect}"
          end
        @inventory.send(:_find_endpoint, key_) ||
          raise(ArgumentError, "unknown endpoint #{key_.inspect}")
      end
      alias endpoint endpoint_reference
      alias find_endpoint endpoint_reference

      def part_edges # :nodoc:
        @inventory.parts.map { |part_| [part_.start, part_.end, part_] }
      end

      def candidate_map # :nodoc:
        @candidates
      end

      def component_cache # :nodoc:
        @component_cache
      end

      def pins_map # :nodoc:
        @pins
      end

      private

      def _add_ticket(collection_, endpoints_, note_)
        raise ArgumentError, "a ticket needs two endpoints" unless endpoints_.size == 2
        if endpoints_[0].key == endpoints_[1].key
          raise ArgumentError, "a ticket cannot name the same endpoint twice"
        end
        collection_ << { endpoints: endpoints_, note: note_ }
        _invalidate
        self
      end

      def _invalidate
        @audit = nil
      end
    end

    JunctionNetwork = Network
    ConnectivityNetwork = Network

    # The result of evaluating one complete endpoint registry.
    class NetworkSolution
      attr_reader :network, :choices, :selected, :connection_paths, :isolation_paths, :notes

      def initialize(network_, choices_, selected_, connection_paths_, isolation_paths_, notes_ = {})
        @network = network_
        @choices = choices_
        @selected = selected_
        @connection_paths = connection_paths_
        @isolation_paths = isolation_paths_
        @notes = notes_
      end

      def junction_for(endpoint_)
        @choices[_key(endpoint_)]
      end
      alias choice_for junction_for

      def connected?(a_, b_)
        pair_ = _ordered_pair(a_, b_)
        @connection_paths.each do |x_, y_, path_|
          return true if _pair_equal?([x_, y_], pair_) && path_
        end
        !PathFinder.new(@network, self).path_between(pair_[0], pair_[1]).nil?
      end

      def path_between(a_, b_)
        pair_ = _ordered_pair(a_, b_)
        @connection_paths.each do |x_, y_, path_|
          return path_ if _pair_equal?([x_, y_], pair_)
        end
        PathFinder.new(@network, self).path_between(pair_[0], pair_[1])
      end

      def registry
        junction_entries_ = @network.junctions.keys.sort.map do |id_|
          [id_, (@selected[id_] || []).map(&:id).sort]
        end
        endpoint_entries_ = @network.inventory.endpoints.map do |endpoint_|
          [endpoint_.id, @choices[endpoint_.key]]
        end
        {
          junctions: junction_entries_.to_h,
          endpoints: endpoint_entries_.sort.to_h,
          connections: @network.connections,
          isolations: @network.isolations
        }
      end

      def to_h
        {
          choices: @choices.map { |key_, id_| [_id_for(key_), id_] }.sort.to_h,
          junctions: @selected.transform_values { |endpoints_| endpoints_.map(&:id) },
          connections: @connection_paths.map do |x_, y_, path_|
            { from: _id_for(x_), to: _id_for(y_), path: path_ ? path_.map { |step_| _step_id(step_) } : nil }
          end,
          isolations: @isolation_paths.map do |x_, y_, path_|
            { from: _id_for(x_), to: _id_for(y_), path: path_ ? path_.map { |step_| _step_id(step_) } : nil }
          end,
          registry: registry
        }
      end

      private

      def _key(ref_)
        ref_.is_a?(Endpoint) ? ref_.key : @network.endpoint_reference(ref_).key
      end

      def _ordered_pair(a_, b_)
        [_key(a_), _key(b_)]
      end

      def _pair_equal?(a_, b_)
        a_ == b_ || a_.reverse == b_
      end

      def _id_for(key_)
        "#{key_[0]}:#{key_[1]}:#{key_[2]}:#{key_[3]}"
      end

      def _step_id(step_)
        step_[:type] == :part ? step_[:line_id] : "junction:#{step_[:junction]}"
      end
    end

    # The result of a full audit. It carries either one determinate registry,
    # two reviewable registries when choices genuinely remain ambiguous, or
    # conflict diagnostics naming the original lines involved.
    class NetworkAudit
      attr_reader :status, :solutions, :conflicts, :invalid_candidates, :network, :components,
                  :recomputed_components

      def initialize(status_, solutions_, conflicts_, invalid_candidates_, network_,
                     components_ = [], recomputed_components_ = [])
        @status = status_
        @solutions = solutions_
        @conflicts = conflicts_
        @invalid_candidates = invalid_candidates_
        @network = network_
        @components = components_
        @recomputed_components = recomputed_components_
      end

      def ok?
        @status == :ok
      end
      alias determinate? ok?
      alias resolved? ok?

      def ambiguous?
        @status == :ambiguous
      end

      def conflict?
        @status == :conflict
      end
      alias conflicted? conflict?

      def solution
        @solutions.first
      end
      alias resolved_solution solution

      def registry
        solution ? solution.registry : nil
      end

      def registries
        @solutions.map(&:registry)
      end
      alias registers registries
      alias complete_registries registries

      def alternatives
        @solutions
      end

      def junction_for(endpoint_)
        solution&.junction_for(endpoint_)
      end

      def connected?(a_, b_)
        solution ? solution.connected?(a_, b_) : false
      end

      def path_between(a_, b_)
        solution&.path_between(a_, b_)
      end

      # Endpoints whose selected junction differs between the two registries.
      def changing_junctions
        return [] unless @solutions.size >= 2
        first_ = @solutions[0].choices
        second_ = @solutions[1].choices
        (first_.keys | second_.keys).sort.select { |key_| first_[key_] != second_[key_] }.map do |key_|
          {
            endpoint: _id_for(key_),
            first: first_[key_],
            second: second_[key_]
          }
        end
      end
      alias changing_junction changing_junctions

      # Connection tickets whose path (or absence of one) actually differs.
      def changing_paths
        return [] unless @solutions.size >= 2
        first_ = @solutions[0]
        second_ = @solutions[1]
        @network.connection_tickets.filter_map do |ticket_|
          pair_ = ticket_[:endpoints].map(&:id)
          path_a_ = first_.path_between(pair_[0], pair_[1])
          path_b_ = second_.path_between(pair_[0], pair_[1])
          next if _path_ids(path_a_) == _path_ids(path_b_)
          {
            connection: pair_,
            first: _path_ids(path_a_),
            second: _path_ids(path_b_)
          }
        end
      end
      alias changing_path changing_paths

      def to_h
        result_ = {
          status: @status,
          solutions: @solutions.map(&:to_h),
          conflicts: @conflicts,
          invalid_candidates: @invalid_candidates.map(&:to_h),
          components: @components
        }
        if ambiguous?
          result_[:changing_junctions] = changing_junctions
          result_[:changing_paths] = changing_paths
        end
        result_
      end

      private

      def _id_for(key_)
        "#{key_[0]}:#{key_[1]}:#{key_[2]}:#{key_[3]}"
      end

      def _path_ids(path_)
        return nil if path_.nil?
        path_.map do |step_|
          step_[:type] == :part ? step_[:line_id] : "junction:#{step_[:junction]}"
        end
      end
    end

    # Finds an original-part / junction path between two endpoints in one
    # solution. Junction nodes are synthetic hyperedges used only for
    # traversal and reporting; interior crossings never appear as nodes.
    class PathFinder
      def initialize(network_, solution_)
        @network = network_
        @solution = solution_
        @adjacency = {}
        _build
      end

      def path_between(a_, b_)
        a_ = @network.endpoint_reference(a_).key
        b_ = @network.endpoint_reference(b_).key
        return [] if a_ == b_
        queue_ = [[a_, []]]
        visited_ = { a_ => true }
        until queue_.empty?
          node_, steps_ = queue_.shift
          (@adjacency[node_] || []).each do |next_node_, step_|
            if next_node_ == b_
              return _collapse(steps_ + [step_])
            end
            next if visited_[next_node_]
            visited_[next_node_] = true
            queue_ << [next_node_, steps_ + [step_]]
          end
        end
        nil
      end

      private

      def _build
        @network.part_edges.each do |start_, end_, part_|
          step_ = {
            type: :part,
            line_id: part_.id,
            source: part_.source,
            source_path: @network.inventory.source_path(part_.source),
            record_index: part_.record_index,
            part_index: part_.part_index,
            record_offset: part_.record_offset,
            record_length: part_.record_length,
            from: start_.id,
            to: end_.id,
            coordinates: part_.coordinates
          }
          _link(start_.key, end_.key, step_)
        end
        @solution.selected.each do |junction_id_, endpoints_|
          endpoints_.combination(2) do |a_, b_|
            step_ = {
              type: :junction,
              junction: junction_id_,
              from: a_.id,
              to: b_.id,
              x: a_.x,
              y: a_.y,
              z: a_.z,
              z_measured: a_.z_measured?,
              endpoints: [a_.id, b_.id]
            }
            _link(a_.key, b_.key, step_)
          end
        end
      end

      def _link(a_, b_, step_)
        raise ArgumentError, "path link cannot join an endpoint to itself" if a_ == b_
        (@adjacency[a_] ||= []) << [b_, step_]
        reverse_ = step_.transform_values { |value_| value_ }.merge(from: step_[:to], to: step_[:from])
        reverse_[:endpoints] = step_[:endpoints].reverse if step_[:endpoints]
        (@adjacency[b_] ||= []) << [a_, reverse_]
      end

      def _collapse(steps_)
        collapsed_ = []
        steps_.each do |step_|
          if step_[:type] == :junction && collapsed_.last &&
             collapsed_.last[:type] == :junction && collapsed_.last[:junction] == step_[:junction]
            next
          end
          collapsed_ << step_
        end
        collapsed_
      end
    end

    # Evaluates complete registries independently per constraint component.
    # One source is scanned once; adding a local ticket re-evaluates only the
    # endpoints its tickets and approved junctions can reach.
    class ComponentAuditor
      SEARCH_LIMIT = 100_000

      def initialize(network_, cache_ = nil)
        @network = network_
        @inventory = network_.inventory
        @endpoints = @inventory.endpoints
        @candidates = network_.candidate_map
        @cache = cache_ || {}
        @recomputed = []
      end

      def run
        invalid_ = @network.invalid_candidates
        connector_ = _connector_union
        groups_ = _groups(connector_)
        base_ = _base_union
        component_results_ = groups_.map do |endpoints_|
          _cached_or_solve(endpoints_, base_, connector_)
        end

        if component_results_.any? { |result_| result_[:solutions].empty? }
          failures_ = component_results_.select { |result_| result_[:solutions].empty? }
          conflicts_ = failures_.flat_map { |result_| _diagnose_component(result_) }
          conflicts_ = _generic_conflict if conflicts_.empty?
          return NetworkAudit.new(:conflict, [], conflicts_, invalid_, @network,
                                  _component_report(component_results_), @recomputed)
        end

        combinations_ = component_results_.count { |result_| result_[:solutions].size >= 2 }
        if combinations_ > 0
          first_parts_ = []
          second_parts_ = []
          changed_one_ = false
          component_results_.each do |result_|
            first_parts_ << result_[:solutions][0]
            if !changed_one_ && result_[:solutions].size >= 2
              second_parts_ << result_[:solutions][1]
              changed_one_ = true
            else
              second_parts_ << result_[:solutions][0]
            end
          end
          solutions_ = [
            _finalize(_merge_solutions(first_parts_)),
            _finalize(_merge_solutions(second_parts_))
          ]
          NetworkAudit.new(:ambiguous, solutions_, [], invalid_, @network,
                           _component_report(component_results_), @recomputed)
        else
          parts_ = component_results_.map { |result_| result_[:solutions][0] }
          solution_ = _finalize(_merge_solutions(parts_))
          NetworkAudit.new(:ok, [solution_], [], invalid_, @network,
                           _component_report(component_results_), @recomputed)
        end
      end

      private

      def _base_union
        union_ = UnionFind.new
        @endpoints.each { |endpoint_| union_.add(endpoint_.key) }
        @inventory.parts.each { |part_| union_.union(part_.start.key, part_.end.key) }
        union_
      end

      def _connector_union
        union_ = _base_union
        _valid_junction_groups.each_value do |endpoints_|
          endpoints_.each_with_index do |a_, a_index_|
            endpoints_[(a_index_ + 1)..].to_a.each do |b_|
              union_.union(a_.key, b_.key)
            end
          end
        end

        (@network.connection_tickets + @network.isolation_tickets).each do |ticket_|
          union_.union(ticket_[:endpoints][0].key, ticket_[:endpoints][1].key)
        end
        union_
      end

      def _valid_junction_groups
        groups_ = Hash.new { |hash_, key_| hash_[key_] = [] }
        @candidates.each_value do |list_|
          list_.select(&:valid?).each do |candidate_|
            groups_[candidate_.junction.id] << candidate_.endpoint
          end
        end
        groups_.each_value { |endpoints_| endpoints_.uniq!(&:key) }
        groups_
      end

      def _cached_or_solve(endpoints_, base_, connector_)
        signature_ = _component_signature(endpoints_)
        cached_ = @cache[signature_]
        return cached_ if cached_
        @recomputed << endpoints_.map(&:id).min
        result_ = _solve_component(endpoints_, base_)
        @cache[signature_] = result_
        result_
      end

      def _component_signature(endpoints_)
        endpoint_ids_ = endpoints_.map(&:id).sort
        candidate_signature_ = endpoints_.map do |endpoint_|
          list_ = @candidates[endpoint_.key] || []
          [endpoint_.id, @network.pins_map[endpoint_.key],
           list_.map do |candidate_|
             junction_ = candidate_.junction
             [candidate_.junction.id, candidate_.valid?, candidate_.tolerance,
              junction_.x, junction_.y, junction_.z, junction_.z_measured?]
           end.sort_by(&:to_s)]
        end.sort
        ticket_signature_ = (@network.connection_tickets + @network.isolation_tickets).select do |ticket_|
          ids_ = ticket_[:endpoints].map(&:id)
          endpoint_ids_.include?(ids_[0]) && endpoint_ids_.include?(ids_[1])
        end.map { |ticket_| [ticket_[:endpoints].map(&:id).sort, ticket_[:note]] }.sort
        [endpoint_ids_, candidate_signature_, ticket_signature_]
      end

      def _groups(union_)
        grouped_ = Hash.new { |hash_, root_| hash_[root_] = [] }
        @endpoints.each { |endpoint_| grouped_[union_.find(endpoint_.key)] << endpoint_ }
        grouped_.values.sort_by { |endpoints_| endpoints_.map(&:id).min }
      end

      def _solve_component(endpoints_, static_)
        candidate_keys_ = endpoints_.map(&:key).select { |key_| (@candidates[key_] || []).any?(&:valid?) }
        blocked_ = endpoints_.select do |endpoint_|
          list_ = @candidates[endpoint_.key] || []
          next false if list_.empty?
          allowed_ = list_.select(&:valid?)
          pinned_ = @network.pins_map[endpoint_.key]
          allowed_ = allowed_.select { |candidate_| candidate_.junction.id == pinned_ } if pinned_
          allowed_.empty?
        end
        candidates_by_key_ = {}
        candidate_keys_.each do |key_|
          list_ = @candidates[key_].select(&:valid?)
          pinned_ = @network.pins_map[key_]
          list_ = list_.select { |candidate_| candidate_.junction.id == pinned_ } if pinned_
          next if list_.empty?
          candidates_by_key_[key_] = list_
        end
        candidate_keys_ = candidates_by_key_.keys
        tickets_ = _component_tickets(endpoints_)
        solutions_ = []
        state_ = { count: 0, overflow: false }
        _search(candidate_keys_, 0, {}, candidates_by_key_, tickets_, static_, solutions_, state_)
        # Every endpoint with approved junctions must select exactly one valid
        # junction, so a registry that leaves one unselectable is incomplete.
        solutions_ = [] if blocked_.any?
        {
          endpoints: endpoints_,
          candidate_keys: candidate_keys_,
          blocked: blocked_,
          tickets: tickets_,
          solutions: solutions_,
          overflow: state_[:overflow]
        }
      end

      def _component_tickets(endpoints_)
        keys_ = endpoints_.map(&:key).to_h { |key_| [key_, true] }
        {
          connections: @network.connection_tickets.select do |ticket_|
            keys_[ticket_[:endpoints][0].key] && keys_[ticket_[:endpoints][1].key]
          end,
          isolations: @network.isolation_tickets.select do |ticket_|
            keys_[ticket_[:endpoints][0].key] && keys_[ticket_[:endpoints][1].key]
          end
        }
      end

      def _search(keys_, index_, choices_, candidates_by_key_, tickets_, static_, solutions_, state_)
        return if state_[:overflow] || solutions_.size >= 2
        if index_ == keys_.size
          state_[:count] += 1
          if state_[:count] > SEARCH_LIMIT
            state_[:overflow] = true
            return
          end
          solution_ = _evaluate(choices_, static_, tickets_)
          solutions_ << solution_ if solution_
          return
        end

        key_ = keys_[index_]
        candidates_by_key_[key_].each do |candidate_|
          choices_[key_] = candidate_
          _search(keys_, index_ + 1, choices_, candidates_by_key_, tickets_, static_, solutions_, state_)
          choices_.delete(key_)
          break if solutions_.size >= 2
        end
      end

      def _evaluate(choices_, static_, tickets_)
        selected_ = Hash.new { |hash_, key_| hash_[key_] = [] }
        chosen_ = {}
        choices_.each do |key_, candidate_|
          endpoint_ = @inventory.send(:_find_endpoint, key_)
          selected_[candidate_.junction.id] << endpoint_
          chosen_[key_] = candidate_.junction.id
        end
        union_ = static_.dup
        selected_.each_value do |endpoints_|
          endpoints_[1..].to_a.each { |endpoint_| union_.union(endpoints_[0].key, endpoint_.key) }
        end
        tickets_[:connections].each do |ticket_|
          return nil unless union_.connected?(ticket_[:endpoints][0].key, ticket_[:endpoints][1].key)
        end
        tickets_[:isolations].each do |ticket_|
          return nil if union_.connected?(ticket_[:endpoints][0].key, ticket_[:endpoints][1].key)
        end
        NetworkSolution.new(@network, chosen_, selected_, [], [], {})
      end

      def _finalize(solution_)
        pathfinder_ = PathFinder.new(@network, solution_)
        connections_ = @network.connection_tickets.map do |ticket_|
          a_ = ticket_[:endpoints][0]
          b_ = ticket_[:endpoints][1]
          [a_.key, b_.key, pathfinder_.path_between(a_, b_)]
        end
        isolations_ = @network.isolation_tickets.map do |ticket_|
          a_ = ticket_[:endpoints][0]
          b_ = ticket_[:endpoints][1]
          [a_.key, b_.key, pathfinder_.path_between(a_, b_)]
        end
        NetworkSolution.new(@network, solution_.choices, solution_.selected, connections_, isolations_, {})
      end

      def _merge_solutions(parts_)
        choices_ = {}
        selected_ = {}
        parts_.each do |part_|
          choices_.merge!(part_.choices)
          part_.selected.each do |id_, endpoints_|
            selected_[id_] ||= []
            selected_[id_] += endpoints_
          end
        end
        selected_.each_value(&:uniq!)
        NetworkSolution.new(@network, choices_, selected_, [], [], {})
      end

      def _component_report(results_)
        results_.map do |result_|
          {
            endpoints: result_[:endpoints].map(&:id).sort,
            solutions_found: result_[:solutions].size,
            ambiguous: result_[:solutions].size >= 2,
            blocked_endpoints: result_[:blocked].map(&:id),
            overflow: result_[:overflow]
          }
        end
      end

      def _diagnose_component(result_)
        messages_ = []
        result_[:blocked].each do |endpoint_|
          messages_ << {
            kind: :no_valid_junction,
            endpoint: endpoint_.id,
            line: endpoint_.line_id,
            lines: [endpoint_.line_id],
            candidates: @network.candidates_for(endpoint_).map(&:to_h),
            detail: "the endpoint's approved junctions either miss its position or exceed its measured-Z tolerance"
          }
        end

        static_ = _base_union
        result_[:tickets][:isolations].each do |ticket_|
          a_ = ticket_[:endpoints][0]
          b_ = ticket_[:endpoints][1]
          next unless static_.connected?(a_.key, b_.key)
          messages_ << {
            kind: :isolation_violated_by_original_part,
            lines: [a_.line_id, b_.line_id].uniq,
            endpoints: [a_.id, b_.id],
            detail: "the original parts already join these endpoints, so the isolation ticket cannot hold"
          }
        end

        union_max_ = static_.dup
        junction_groups_ = Hash.new { |hash_, key_| hash_[key_] = [] }
        result_[:candidate_keys].each do |key_|
          list_ = (@candidates[key_] || []).select(&:valid?)
          list_.each { |candidate_| junction_groups_[candidate_.junction.id] << @inventory.send(:_find_endpoint, key_) }
        end
        junction_groups_.each_value do |endpoints_|
          endpoints_.uniq!
          endpoints_[1..].to_a.each { |endpoint_| union_max_.union(endpoints_[0].key, endpoint_.key) }
        end

        result_[:tickets][:connections].each do |ticket_|
          a_ = ticket_[:endpoints][0]
          b_ = ticket_[:endpoints][1]
          next if union_max_.connected?(a_.key, b_.key)
          messages_ << {
            kind: :connection_unreachable,
            lines: [a_.line_id, b_.line_id].uniq,
            endpoints: [a_.id, b_.id],
            detail: "no approved, valid junction reaches both endpoints",
            candidates: {
              a_.id => @network.candidates_for(a_).map(&:to_h),
              b_.id => @network.candidates_for(b_).map(&:to_h)
            }
          }
        end

        result_[:tickets][:isolations].each do |ticket_|
          a_ = ticket_[:endpoints][0]
          b_ = ticket_[:endpoints][1]
          next unless union_max_.connected?(a_.key, b_.key)
          messages_ << {
            kind: :isolation_conflicts_with_connections,
            lines: [a_.line_id, b_.line_id].uniq,
            endpoints: [a_.id, b_.id],
            connections: result_[:tickets][:connections].map { |item_| item_[:endpoints].map(&:id) },
            detail: "honoring the connection tickets forces these two originally separate lines together"
          }
        end

        if result_[:overflow]
          messages_ << {
            kind: :search_overflow,
            endpoints: result_[:endpoints].map(&:id).sort,
            detail: "the junction-choice combinations exceed the audit search limit"
          }
        end

        messages_ << _generic_conflict_for(result_) if messages_.empty?
        messages_
      end

      def _generic_conflict_for(result_)
        lines_ = result_[:endpoints].map(&:line_id).uniq
        {
          kind: :conflicting_tickets,
          lines: lines_.first(2),
          connections: result_[:tickets][:connections].map { |ticket_| ticket_[:endpoints].map(&:id) },
          isolations: result_[:tickets][:isolations].map { |ticket_| ticket_[:endpoints].map(&:id) },
          detail: "these tickets cannot all hold in one registry"
        }
      end

      def _generic_conflict
        [
          {
            kind: :conflicting_tickets,
            lines: @endpoints.map(&:line_id).uniq.first(2),
            connections: @network.connections,
            isolations: @network.isolations,
            detail: "connection and isolation tickets cannot all hold in one registry"
          }
        ]
      end
    end

    # A deliberately small union-find used only for endpoint connectivity.
    class UnionFind
      def initialize(other_ = nil)
        @parent = other_ ? other_.parent.dup : {}
      end

      protected

      attr_reader :parent

      public

      def add(key_)
        @parent[key_] ||= key_
        key_
      end

      def find(key_)
        parent_ = @parent[key_] ||= key_
        parent_ == key_ ? key_ : (@parent[key_] = find(parent_))
      end

      def union(a_, b_)
        a_root_ = find(a_)
        b_root_ = find(b_)
        return false if a_root_ == b_root_
        @parent[b_root_] = a_root_
        true
      end

      def connected?(a_, b_)
        find(a_) == find(b_)
      end

      def dup
        UnionFind.new(self)
      end
    end
  end
end
