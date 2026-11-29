module Ox
  module Relay
    # A ref plus the result of its lookup. A satisfied ref carries the unique
    # definition version; a blocked ref carries the evidence needed to explain
    # why no definition can be delivered.
    class RefState
      attr_reader :ref, :status, :definition, :candidates, :reason

      # status is one of :satisfied, :missing, :ambiguous, or :not_followed.
      def initialize(ref, status, definition = nil, candidates: [], reason: nil)
        @ref = ref
        @status = status
        @definition = definition
        @candidates = candidates
        @reason = reason
      end

      def satisfied?
        :satisfied == @status
      end

      # A blocking state holds the whole calibration set back. A ref that the
      # permission forbids is not a defect in the data, so it is reported but
      # does not block; it simply keeps its original meaning.
      def blocking?
        :missing == @status || :ambiguous == @status
      end

      def followed?
        :not_followed != @status
      end

      def fingerprint
        [
          @ref.owner&.key,
          @ref.uri,
          @ref.target_doc,
          @ref.id,
          @ref.node.line,
          @status,
          @reason,
          @definition&.fingerprint,
          @candidates.map(&:fingerprint)
        ]
      end

      def to_h
        record = {
          'uri' => @ref.uri,
          'doc' => @ref.target_doc,
          'id' => @ref.id,
          'status' => @status.to_s,
          'source' => @ref.evidence
        }
        record['reason'] = @reason.to_s if @reason
        record['definition'] = @definition.evidence if @definition
        unless @candidates.empty?
          record['candidates'] = @candidates.map do |candidate|
            candidate.evidence.merge(
              'uri' => candidate.uri,
              'doc' => candidate.doc_id,
              'id' => candidate.id,
              'value' => candidate.value
            )
          end
        end
        record
      end
    end

    # The transitive result of expanding one definition. Definitions are keyed
    # by [uri, doc, id]; a graph cycle adds each definition and each reference
    # once, so it terminates and still lets every ref be checked.
    class Closure
      attr_reader :root, :definitions, :refs

      def initialize(root, definitions, refs)
        @root = root
        @definitions = definitions
        @refs = refs
      end

      def root_key
        @root.key
      end

      # Identity of the whole expansion. If two closures share this value the
      # delivered graph is identical and neither needs rebuilding.
      def fingerprint
        [
          @root.fingerprint,
          @definitions.keys.sort_by(&:to_s),
          @definitions.values.map(&:fingerprint).sort_by(&:to_s),
          @refs.map(&:fingerprint).sort_by(&:to_s)
        ].freeze
      end
    end

    # Resolves refs for one permission and memoizes expansions by definition.
    # A cached expansion is reused only while the definition that rooted it is
    # still current. Definition and ref lookups always read the store's
    # current versions, so a correction invalidates only what it touched.
    class Resolver
      def initialize(store, permission)
        @store = store
        @permission = permission
        @cache = {}
      end

      attr_reader :permission

      def resolve(ref)
        unless @permission.follow_uri?(ref.uri)
          return RefState.new(ref, :not_followed, nil, reason: :namespace)
        end
        unless @permission.follow_doc?(ref.target_doc)
          return RefState.new(ref, :not_followed, nil, reason: :document)
        end

        candidates = @store.definitions(ref.uri, ref.target_doc, ref.id)
        case candidates.length
        when 0
          RefState.new(ref, :missing, nil, reason: :no_definition)
        when 1
          RefState.new(ref, :satisfied, candidates.first)
        else
          RefState.new(ref, :ambiguous, nil, candidates: candidates)
        end
      end

      # Expand a definition into every definition reachable from it. Cycles
      # are handled by the visited set, so a definition is expanded once and
      # each occurrence of a ref is still recorded.
      def closure_for(definition)
        cached = @cache[definition.key]
        return cached if cached && cached.root.fingerprint == definition.fingerprint

        closure = build(definition)
        @cache[definition.key] = closure
        closure
      end

      # Drop cached expansions rooted at any of +keys+. A stale root is also
      # rejected by closure_for(), so this is only a memory bound.
      def invalidate(keys)
        keys.each { |key| @cache.delete(key) } if keys
      end

      private

      def build(root)
        definitions = {}
        refs = []
        ref_seen = {}
        queue = [root]

        until queue.empty?
          definition = queue.shift
          next if definitions.key?(definition.key)

          definitions[definition.key] = definition
          definition.refs.each do |ref|
            occurrence = ref_fingerprint(ref)
            next if ref_seen.key?(occurrence)

            ref_seen[occurrence] = true
            state = resolve(ref)
            refs << state
            next unless state.satisfied?

            target = state.definition
            next if definitions.key?(target.key)

            reused = reusable(target)
            if reused
              merge(reused, definitions, refs, ref_seen)
            else
              queue << target
            end
          end
        end

        Closure.new(root, definitions, refs.freeze)
      end

      def ref_fingerprint(ref)
        [ref.owner&.key, ref.uri, ref.target_doc, ref.id, ref.node.line]
      end

      # An expansion shared by another equipment under the same permission can
      # be merged instead of walking its refs again. It is only reusable while
      # its root is still the current definition version.
      def reusable(definition)
        closure = @cache[definition.key]
        return nil if closure.nil?
        return nil unless closure.root.fingerprint == definition.fingerprint

        closure
      end

      def merge(closure, definitions, refs, ref_seen)
        closure.definitions.each_pair { |key, value| definitions[key] ||= value }
        closure.refs.each do |state|
          occurrence = ref_fingerprint(state.ref)
          next if ref_seen.key?(occurrence)

          ref_seen[occurrence] = true
          refs << state
        end
      end
    end

    # The immutable per-equipment result. All states are computed before this
    # object is handed out, so downstream never observes a half-expanded entry.
    class EquipmentResult
      attr_reader :entry, :equipment_xml, :ref_states, :definitions, :status, :graph_refs

      def initialize(entry, ref_states, definitions, graph_refs = nil)
        @entry = entry
        @equipment_xml = entry.equipment_xml
        @ref_states = ref_states
        @definitions = definitions
        @graph_refs = graph_refs || ref_states
        @status = decide_status
      end

      def key
        @entry.key
      end

      def id
        @entry.id
      end

      def area
        @entry.area_id
      end

      def complete?
        :complete == @status
      end

      def removed?
        false
      end

      def source
        @entry.document.evidence(@entry.line)
      end

      def conflicts
        @graph_refs.select(&:blocking?)
      end

      def graph_definitions
        @definitions
      end

      # A conflict withholds the calibration set as a whole. The equipment
      # original is still delivered.
      def delivered_definitions
        complete? ? @definitions : []
      end

      def fingerprint
        @fingerprint ||= [
          @entry.fingerprint,
          @status,
          @equipment_xml,
          @ref_states.map(&:fingerprint),
          @definitions.map(&:fingerprint).sort_by(&:to_s),
          @graph_refs.map(&:fingerprint).sort_by(&:to_s)
        ].freeze
      end

      def same_result?(other)
        !other.nil? && !other.is_a?(RemovedEquipment) && other.fingerprint == fingerprint
      end

      def to_h
        {
          'id' => @entry.id,
          'area' => @entry.area_id,
          'status' => @status.to_s,
          'source' => source,
          'equipment' => @equipment_xml,
          'refs' => @ref_states.map(&:to_h),
          'definitions' => delivered_definitions.map(&:key)
        }
      end

      private

      def decide_status
        return :conflict if @graph_refs.any?(&:blocking?)

        @ref_states.any?(&:followed?) ? :complete : :original
      end
    end

    # A removal notice for equipment downstream saw in an earlier delivery.
    class RemovedEquipment
      attr_reader :key, :id, :area, :source

      def initialize(previous)
        @key = previous.key
        @id = previous.id
        @area = previous.area
        @source = previous.source
      end

      def removed?
        true
      end

      def status
        :removed
      end

      def definitions
        []
      end

      def delivered_definitions
        []
      end

      def ref_states
        []
      end

      def fingerprint
        [:removed, @key]
      end

      def to_h
        {
          'id' => @id,
          'area' => @area,
          'status' => 'removed',
          'source' => @source
        }
      end
    end
  end
end
