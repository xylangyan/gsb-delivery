module Ox
  module Relay
    # The correction/collection engine.
    #
    # The roster is consumed once: each submitted document is parsed on the
    # way in and the store keeps only its current version, so a correction
    # never re-reads an original it replaced.
    #
    # A ticket replaces whole documents as one unit. Every replacement is
    # parsed and version-checked first, then the next equipment state is
    # computed against a staged copy of the store and resolvers. The live
    # store and published snapshot are swapped only after the whole ticket has
    # succeeded, so downstream sees the state before or after it, never in
    # between.
    #
    # Corrections rebuild only the equipment that can be affected, using a
    # reverse index from definition keys and ref targets to the equipment
    # that reached them. Unchanged equipment keeps its previous immutable
    # result and is not re-published.
    class Engine
      attr_reader :store, :permissions, :snapshot, :state, :stats, :revision

      def initialize(permissions: {})
        @store = Store.new
        @permissions = permissions.each_with_object({}) do |(area, value), h|
          h[area.to_s] = Permission.from(value)
        end
        @resolvers = {}
        @snapshot = nil
        @state = {}
        @revision = 0
        @stats = { rebuilt: [], reused: [], documents_parsed: 0, tickets: 0 }
        # Reverse index: key => { equipment_key => true }. Keys are definition
        # keys and ref target keys.
        @dependents = Hash.new { |h, k| h[k] = {} }
      end

      def permission(area)
        @permissions[area.to_s] || Permission::DECLINE
      end

      # Collect a roster (or any full feed). Documents in one call apply and
      # publish together.
      def collect(ticket:, documents:, revision: nil)
        apply(ticket: ticket, documents: documents, revision: revision)
      end

      # Apply one correction ticket atomically.
      def correct(ticket:, documents:, revision: nil)
        apply(ticket: ticket, documents: documents, revision: revision)
      end

      def apply(ticket:, documents:, revision: nil)
        staged = stage(documents)
        return @snapshot if staged.empty?

        revision ||= @revision + 1
        publish(staged, ticket, revision)
      end

      private

      def stage(documents)
        staged = []
        seen = {}
        Array(documents).each do |spec|
          doc_id = fetch(spec, :doc_id, :doc)
          version = fetch(spec, :version)
          xml = fetch(spec, :xml)
          name = fetch(spec, :source, :name)
          raise Ox::ArgError, 'document is missing a doc id' if doc_id.nil?
          raise Ox::ArgError, "document #{doc_id} is missing a version" if version.nil?
          raise Ox::ArgError, "document #{doc_id} is missing XML" if xml.nil?

          version = Integer(version)
          if seen.key?(doc_id) && seen[doc_id] != version
            raise Ox::ArgError, "ticket replaces #{doc_id} with two versions"
          end
          seen[doc_id] = version
          current = @store.current_version(doc_id)
          next if current && version <= current

          staged << Document.new(doc_id: doc_id, version: version, source_name: name, xml: xml)
        end
        staged
      end

      def fetch(spec, *keys)
        keys.each do |key|
          next unless spec.respond_to?(:key?)

          return spec[key] if spec.key?(key)

          sym = key.to_sym
          str = key.to_s
          return spec[sym] if spec.key?(sym)
          return spec[str] if spec.key?(str)
        end
        nil
      end

      def publish(staged, ticket, revision)
        old = @snapshot
        previous = @state

        changed = changed_keys(staged)

        # Work against copies so a failure anywhere in the ticket leaves the
        # live store and published state untouched.
        staged_store = @store.dup
        staged.each { |doc| staged_store.install(doc) }
        staged_resolvers = {}

        affected = {}
        staged.each { |doc| doc.entries.each { |entry| affected[entry.key] = true } }
        changed.each do |key|
          @dependents[key].each_key { |equipment_key| affected[equipment_key] = true } if @dependents.key?(key)
        end

        visible = visible_entries(staged_store)
        previous.each_key { |key| affected[key] = true unless visible.key?(key) }

        rebuilt = {}
        touched = []
        visible.each_pair do |key, entry|
          if affected.key?(key)
            rebuilt[key] = build_result(staged_store, staged_resolvers, entry)
            touched << entry.id
          else
            rebuilt[key] = previous[key]
          end
        end

        removed = previous.keys.reject { |key| visible.key?(key) }
        delta = []
        visible.each_pair do |key, _|
          result = rebuilt[key]
          prior = previous[key]
          delta << result unless prior && prior.same_result?(result)
        end
        removed.each { |key| delta << RemovedEquipment.new(previous[key]) }

        dependents = Hash.new { |h, k| h[k] = {} }
        rebuilt.each_value { |result| record_dependencies(dependents, result) }

        definitions = {}
        delta.each do |result|
          result.delivered_definitions.each { |definition| definitions[definition.key] ||= definition }
        end

        # Commit: nothing above this line mutated published state.
        @store = staged_store
        @resolvers = staged_resolvers
        @state = rebuilt
        @dependents = dependents
        @revision = revision
        @stats = {
          rebuilt: touched,
          reused: visible.keys.reject { |key| affected.key?(key) }.map { |key| visible[key].id },
          documents_parsed: @stats[:documents_parsed] + staged.length,
          tickets: @stats[:tickets] + 1
        }
        @snapshot = Snapshot.new(
          ticket: ticket,
          revision: revision,
          baseline: old&.ticket,
          equipment: delta,
          definitions: definitions.values,
          state: rebuilt
        )
      end

      # Definition identities whose content (including source line) changed
      # between the old and new version of a staged document. A definition
      # that merely stayed the same is not included, so a route edit does not
      # invalidate equipment that only reaches chain definitions.
      def changed_keys(staged)
        keys = {}
        staged.each do |doc|
          old = @store.document(doc.doc_id)
          before = old ? definition_fingerprints(old) : {}
          after = definition_fingerprints(doc)
          (before.keys | after.keys).each do |key|
            keys[key] = true unless before[key] == after[key]
          end
        end
        keys.keys
      end

      def definition_fingerprints(doc)
        doc.all_definitions.each_with_object({}) do |definition, h|
          h[definition.key] = definition.fingerprint
        end
      end

      def visible_entries(store = @store)
        entries = {}
        store.documents.each do |doc|
          doc.entries.each { |entry| entries[entry.key] = entry }
        end
        entries
      end

      def build_result(store, resolvers, entry)
        area = entry.area_id
        resolver = (resolvers[area] ||= Resolver.new(store, permission(area)))
        ref_states = []
        graph_refs = []
        definitions = {}

        entry.refs.each do |ref|
          state = resolver.resolve(ref)
          ref_states << state
          graph_refs << state
          next unless state.satisfied?

          closure = resolver.closure_for(state.definition)
          closure.definitions.each_value { |definition| definitions[definition.key] ||= definition }
          graph_refs.concat(closure.refs)
        end

        EquipmentResult.new(entry, ref_states, definitions.values, dedupe_states(graph_refs))
      end

      def dedupe_states(states)
        seen = {}
        states.each_with_object([]) do |state, list|
          identity = [state.ref.owner&.key, state.ref.uri, state.ref.target_doc, state.ref.id, state.ref.node.line]
          next if seen.key?(identity)

          seen[identity] = true
          list << state
        end
      end

      def record_dependencies(index, result)
        result.graph_definitions.each do |definition|
          index[definition.key][result.key] = true
        end
        result.graph_refs.each do |state|
          index[state.ref.key][result.key] = true
        end
      end
    end
  end
end
