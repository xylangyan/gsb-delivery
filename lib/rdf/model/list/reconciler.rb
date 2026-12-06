# coding: utf-8
module RDF
  class List
    ##
    # Reconciles RDF lists stored in named graphs when some of those graphs
    # may later be merged into one plain graph for reading.
    #
    # A named graph may deliberately reuse a blank node from another graph,
    # typically a shared list tail.  Each graph reads correctly on its own,
    # but after a merge every root reaching the shared cell makes it a
    # non-head node with more than one incoming reference, so
    # {RDF::List#valid?} rejects the merged result.
    #
    # The reconciler works on the actual blank nodes of the catalog.  Within
    # one RDF document a blank-node label denotes one node; two cells are
    # never merged merely because their `rdf:first` values are equal.  Roots
    # are always kept; their original numbering remains traceable.
    #
    # Decisions are incremental.  Each call to {#receive!} adds one receiving
    # view and only examines the lists that view mentions.  Copies already
    # committed remain fixed, so a new view adds only the nodes that its own
    # merge actually requires.
    #
    # No write is performed.  {#change_orders} returns complete
    # {ChangeOrder}s: every source node, every replacement, every deleted
    # cell, every inserted cell, and every incoming reference that must be
    # rewired.  {#catalog} returns a new repository with the named graphs and
    # all committed replacements applied.
    #
    # A node pinned with {#pin} keeps its original occurrence and is never
    # replaced.  If two pinned occurrences of the same node would land in one
    # view, that view is refused with a {Conflict}; an equivalent node from
    # another source is never substituted for the signed occurrence.
    #
    # @example
    #   reconciler = RDF::List::Reconciler.new(repository)
    #   reconciler.pin(east_tail, east_graph)
    #   reconciler.receive!([east_graph, middle_graph])
    #   reconciler.change_orders.each {|order| order.changeset.apply(repository)}
    #
    # @since 3.4.0
    class Reconciler
      ##
      # A declared receiving view.
      #
      # @!attribute [r] graphs
      #   Named graphs merged into one plain graph.
      # @!attribute [r] roots
      #   Hash of graph name to the roots read from that graph.
      View = Struct.new(:graphs, :roots, keyword_init: true) do
        def inspect
          "#<View graphs=#{graphs.map(&:to_s).inspect} roots=#{roots.inspect}>"
        end
      end

      ##
      # Raised when a receiving view cannot be reconciled.
      #
      # @!attribute [r] view
      # @!attribute [r] node
      #   The shared node that could not be reconciled.
      # @!attribute [r] pinned
      #   The signed graph occurrences that block the view.
      class Conflict < StandardError
        attr_reader :view, :node, :pinned

        def initialize(message, view: nil, node: nil, pinned: [])
          super(message)
          @view = view
          @node = node
          @pinned = pinned
        end
      end

      ##
      # A complete change order for one graph.
      #
      # Every deleted statement and its inserted replacement are listed, as
      # are the incoming references rewired by the change.
      #
      # @!attribute [r] graph
      # @!attribute [r] sources
      #   Original nodes replaced in this graph.
      # @!attribute [r] replacements
      #   Fresh nodes, one per source.
      # @!attribute [r] deleted
      # @!attribute [r] inserted
      # @!attribute [r] references
      #   Incoming statements whose object changed.
      # @!attribute [r] views
      #   Receiving views unlocked by this order.
      class ChangeOrder
        attr_reader :graph, :sources, :replacements, :deleted, :inserted,
                    :references, :views

        def initialize(graph:, sources:, replacements:, deleted:, inserted:,
                       references: [], views: [])
          @graph        = graph
          @sources      = sources.dup
          @replacements = replacements.dup
          @deleted      = deleted.to_a
          @inserted     = inserted.to_a
          @references   = references.to_a
          @views        = views.to_a
        end

        ##
        # @return [RDF::Changeset] the complete replacement
        def changeset
          RDF::Changeset.new(delete: @deleted.dup, insert: @inserted.dup)
        end

        ##
        # @return [Integer] actual blank nodes introduced
        def added_nodes
          @replacements.length
        end

        def inspect
          sprintf("#<%s:%#0x(%s: %d node(s), -%d/+%d, refs %d)>",
            self.class.name, __id__, @graph, @replacements.length,
            @deleted.length, @inserted.length, @references.length)
        end
      end

      ##
      # @return [Array<View>]
      attr_reader :views

      ##
      # @return [Array<Conflict>]
      attr_reader :conflicts

      ##
      # @param [RDF::Repository] repository
      # @param [Hash] roots
      #   Graph name => root or roots.  For graphs not listed, the roots are
      #   discovered as blank-node subjects with `rdf:first` that are not the
      #   object of `rdf:rest` in the same graph.
      # @param [Array<RDF::Resource>] graphs
      #   Restrict the catalog to these graph names.
      def initialize(repository, roots: {}, graphs: nil, **options)
        @repository = repository
        @only_graphs = graphs && graphs.map(&:to_s)
        @graph_objects = {}
        repository.graph_names.each do |graph|
          next if @only_graphs && !@only_graphs.include?(graph.to_s)
          @graph_objects[graph.to_s] = graph
        end
        @graphs = @graph_objects.keys.sort
        @pins = {}
        @copies = {}
        @views = []
        @orders = []
        @conflicts = []
        @index = {}
        @labels = {}
        @explicit_roots = normalize_roots(roots)
        index_repository
      end

      ##
      # Pins a node occurrence to its graph.  Pinned occurrences keep their
      # original blank-node identity.
      #
      # @param [RDF::Node] node
      # @param [RDF::Resource] graph
      # @return [self]
      def pin(node, graph)
        @pins[[node.to_s, graph_resource(graph).to_s]] = true
        self
      end

      ##
      # @return [Array<RDF::Resource>] graphs in which a node is pinned
      def pinned_graphs(node)
        @pins.keys.select {|label, _| label == node.to_s}.map {|_label, graph| @graph_objects[graph]}
      end

      ##
      # Declares and reconciles a receiving view, raising {Conflict} when it
      # cannot be satisfied.
      #
      # @param [Array<RDF::Resource>] graphs
      # @param [Hash, nil] roots
      #   Optional graph-name => root or roots override.
      # @return [self]
      def receive!(graphs, roots: nil)
        view = View.new(
          graphs: graphs.map {|g| graph_resource(g)},
          roots: normalize_view_roots(graphs, roots)
        )
        @views << view
        begin
          reconcile_view!(view)
        rescue Conflict
          @views.delete(view)
          raise
        end
        self
      end

      ##
      # Declares a view, recording rather than raising a conflict.
      #
      # @return [self]
      def receive(graphs, roots: nil)
        receive!(graphs, roots: roots)
      rescue Conflict
        self
      end

      ##
      # @return [Array<ChangeOrder>]
      def change_orders
        @orders
      end

      ##
      # @return [Integer] distinct actual nodes introduced
      def added_nodes
        @copies.length
      end

      ##
      # @return [Boolean] whether every declared view is satisfiable
      def compatible?
        @conflicts.empty?
      end

      ##
      # Returns the fresh node used for a source occurrence, if any.
      #
      # @return [RDF::Node, nil]
      def replacement_for(node, graph)
        @copies[[node.to_s, graph_resource(graph).to_s]]
      end

      ##
      # Returns source => replacement for a graph.
      #
      # @return [Hash{RDF::Node => RDF::Node}]
      def replacements(graph)
        graph = graph_resource(graph).to_s
        @copies.each_with_object({}) do |((label, copy_graph), copy), memo|
          memo[@labels[label]] = copy if copy_graph == graph
        end
      end

      ##
      # Returns a new repository with every committed replacement applied.
      #
      # @return [RDF::Repository]
      def catalog
        out = RDF::Repository.new
        @repository.each_statement do |statement|
          graph = statement.graph_name
          next unless graph && @graph_objects.key?(graph.to_s)
          mapped = map_statement(statement, mapping_for(graph))
          out << RDF::Statement(
            mapped.subject, mapped.predicate, mapped.object,
            graph_name: graph
          )
        end
        out
      end

      ##
      # Returns per-root provenance for every declared view.
      #
      # @return [Array<Hash>]
      def provenance
        catalog_repo = catalog
        seen = {}
        @views.flat_map do |view|
          view.graphs.flat_map do |graph|
            roots_for_graph(graph, view).map do |root|
              key = [graph.to_s, root.to_s]
              next if seen[key]
              seen[key] = true
              source = RDF::List.new(subject: root, graph: graph_view(graph))
              final  = RDF::List.new(
                subject: root,
                graph: RDF::Graph.new(graph_name: graph, data: catalog_repo)
              )
              {
                views: @views.select {|v| v.graphs.any? {|g| g.to_s == graph.to_s}}
                         .map {|v| v.graphs.map(&:to_s)},
                graph: graph.to_s,
                root_original: root.to_s,
                root: root.to_s,
                root_changed: false,
                element_order_original: source.to_a.map(&:to_s),
                element_order: final.to_a.map(&:to_s),
                cells_original: source.each_subject.map(&:to_s),
                cells: final.each_subject.map(&:to_s),
                replacements: replacements(graph).map {|old, new| [old.to_s, new.to_s]},
              }
            end
          end
        end.compact
      end

      ##
      # Returns the list roots for a graph.
      #
      # @return [Array<RDF::Node>]
      def roots_for_graph(graph, view = nil)
        graph = graph_resource(graph)
        (view && view.roots && view.roots[graph]) ||
          @explicit_roots[graph] || discovered_roots(graph)
      end

      private

      ##
      # Indexes statements and blank-node labels per graph.
      def index_repository
        @repository.each_statement do |statement|
          graph = statement.graph_name
          next unless graph
          graph_key = graph.to_s
          next unless @graph_objects.key?(graph_key)
          @index[graph_key] ||= []
          @index[graph_key] << statement
          remember(statement.subject)
          remember(statement.object)
        end
        @graphs = @index.keys.sort
      end

      ##
      # Remembers the term used for a label.
      def remember(term)
        @labels[term.to_s] ||= term if term.node?
      end

      ##
      # Normalizes explicit roots.
      def normalize_roots(roots)
        return {} unless roots
        unless roots.is_a?(Hash)
          raise ArgumentError, 'roots must map graph names to root nodes'
        end
        roots.each_with_object({}) do |(graph, values), memo|
          memo[graph_resource(graph)] = Array(values).map do |value|
            remember(value)
            value
          end
        end
      end

      ##
      # Normalizes roots for a view.
      def normalize_view_roots(graphs, roots)
        return normalize_roots(roots) if roots
        @explicit_roots
      end

      ##
      # Returns discovered list heads for a graph.
      def discovered_roots(graph)
        statements = @index[graph.to_s] || []
        firsts = statements.select {|st| st.predicate == RDF.first && st.subject.node?}.map(&:subject)
        rests  = statements.select {|st| st.predicate == RDF.rest && st.object.node?}.map(&:object)
        firsts.reject {|subject| rests.any? {|object| object.to_s == subject.to_s}}.uniq
      end

      ##
      # Reconciles a view with the smallest number of additional nodes.
      def reconcile_view!(view)
        ensure_sources_valid!(view)
        shared = shared_root(view)
        unless shared.empty?
          conflict = Conflict.new(
            "view #{view_label(view)} is blocked because root #{shared.first} " \
              'is shared between graphs; roots are never renumbered',
            view: view, node: shared.first
          )
          @conflicts << conflict
          raise conflict
        end

        best = nil
        root_orders(view).each do |orders|
          plan = plan_copies(view, orders)
          next unless plan
          next unless view_valid?(view, plan[:copies])
          best = plan if best.nil? || plan[:added].length < best[:added].length
        end

        unless best
          node, pinned = blocked_occurrence(view)
          conflict = Conflict.new(
            (node ? "view #{view_label(view)} is blocked by signed occurrence #{node} in #{pinned.join(', ')}" :
                    "view #{view_label(view)} has no valid minimal copy assignment"),
            view: view, node: node, pinned: pinned
          )
          @conflicts << conflict
          raise conflict
        end

        commit_plan!(view, best)
        view
      end

      ##
      # @return [String]
      def view_label(view)
        view.graphs.map(&:to_s).join('+')
      end

      ##
      # Ensures every source list is valid before a merge is attempted.
      def ensure_sources_valid!(view)
        view.graphs.each do |graph|
          roots_for_graph(graph, view).each do |root|
            next if RDF::List.new(subject: root, graph: graph_view(graph)).valid?
            conflict = Conflict.new(
              "source list #{root} in #{graph} is not valid",
              view: view, node: root.to_s
            )
            @conflicts << conflict
            raise conflict
          end
        end
      end

      ##
      # Returns root orderings to try for a view.
      def root_orders(view)
        roots = view.graphs.flat_map do |graph|
          roots_for_graph(graph, view).map {|root| [graph, root]}
        end
        return [[]] if roots.empty?
        if roots.length <= 6
          roots.permutation.to_a
        else
          [roots.sort_by {|g, r| [-chain_length(r, g), r.to_s]},
           roots.sort_by {|g, r| [chain_length(r, g), r.to_s]}]
        end
      end

      ##
      # Returns the length of the chain rooted at `root`.
      def chain_length(root, graph)
        chain(root, graph).length
      end

      ##
      # Returns the [label, graph] occurrences of a chain, including the root.
      #
      # The root is always first.  Walking stops at rdf:nil, a non-blank
      # node, a loop, or a missing rdf:rest.
      def chain(root, graph)
        key = graph.to_s
        out = []
        seen = {}
        node = root
        while node.node?
          break if seen[node.to_s]
          seen[node.to_s] = true
          out << [node.to_s, key]
          rest = rest_target(node, graph)
          break if rest.nil? || rest == RDF.nil || !rest.node?
          node = rest
        end
        out
      end

      ##
      # Plans copies for one root ordering.  Returns nil when a pinned
      # occurrence would have to be copied.
      def plan_copies(view, orders)
        claimed = {}
        copies = {}
        added = []

        # Existing copies remain fixed.
        @copies.each do |occurrence, replacement|
          next unless view.graphs.any? {|graph| graph.to_s == occurrence[1]}
          copies[occurrence] = replacement
        end

        # Roots are never renumbered.
        view.graphs.each do |graph|
          roots_for_graph(graph, view).each do |root|
            occurrence = [root.to_s, graph.to_s]
            claimant = claimed[occurrence[0]]
            return nil if claimant && claimant != occurrence
            claimed[occurrence[0]] = occurrence
          end
        end

        orders.each do |graph, root|
          copied = false
          chain(root, graph).each do |occurrence|
            label, graph_key = occurrence
            if copies.key?(occurrence)
              copied = true
              next
            end

            if copied
              if chain_graphs(label, view).length > 1
                return nil if @pins[occurrence]
                copies[occurrence] = fresh_node(label, graph_key)
                added << occurrence
              else
                copied = false
                claimed[label] ||= occurrence
              end
              next
            end

            claimant = claimed[label]
            if claimant && claimant != occurrence
              return nil if @pins[occurrence]
              copies[occurrence] = fresh_node(label, graph_key)
              added << occurrence
              copied = true
            else
              claimed[label] ||= occurrence
            end
          end
        end

        {copies: copies, added: added.uniq.sort_by(&:join), orders: orders}
      end

      ##
      # Returns the graphs whose root chains contain `label`.
      def chain_graphs(label, view)
        view.graphs.select do |graph|
          roots_for_graph(graph, view).any? do |root|
            chain(root, graph).any? {|occurrence| occurrence[0] == label}
          end
        end
      end

      ##
      # Verifies a proposed assignment with the existing reader.
      def view_valid?(view, copies)
        merged = RDF::Graph.new
        view.graphs.each do |graph|
          mapping = {}
          copies.each do |(label, copy_graph), replacement|
            mapping[label] = replacement if copy_graph == graph.to_s && replacement
          end
          (@index[graph.to_s] || []).each do |statement|
            merged << map_statement(statement, mapping)
          end
        end

        view.graphs.all? do |graph|
          roots_for_graph(graph, view).all? do |root|
            list = RDF::List.new(subject: root, graph: merged)
            next false unless list.valid?
            source = RDF::List.new(subject: root, graph: graph_view(graph))
            list.to_a == source.to_a
          end
        end
      end

      ##
      # Commits a plan.
      def commit_plan!(view, plan)
        added = plan[:added].reject {|occurrence| @copies.key?(occurrence)}
        return if added.empty?

        added.each do |occurrence|
          @copies[occurrence] = plan[:copies][occurrence]
        end

        added.map(&:last).uniq.each do |graph_key|
          committed = added.select {|_label, g| g == graph_key}
          @orders << build_order(view, graph_key, committed)
        end
      end

      ##
      # Builds a complete change order for one graph.
      def build_order(view, graph_key, committed)
        mapping = {}
        committed.each {|label, _| mapping[label] = @copies[[label, graph_key]]}

        sources = committed.map {|label, _| @labels[label]}
        replacements = committed.map {|label, _| @copies[[label, graph_key]]}
        deleted = []
        inserted = []
        references = []

        (@index[graph_key] || []).each do |statement|
          subject_label = statement.subject.node? ? statement.subject.to_s : nil
          object_label  = statement.object.node? ? statement.object.to_s : nil
          changed_subject = subject_label && mapping.key?(subject_label)
          changed_object  = object_label && mapping.key?(object_label)
          next unless changed_subject || changed_object

          only = {}
          only[subject_label] = mapping[subject_label] if changed_subject
          only[object_label]  = mapping[object_label]  if changed_object
          mapped = map_statement(statement, only)
          mapped.graph_name = statement.graph_name
          deleted << statement
          inserted << mapped
          references << statement if changed_object && !changed_subject
        end

        ChangeOrder.new(
          graph: @graph_objects[graph_key],
          sources: sources,
          replacements: replacements,
          deleted: deleted,
          inserted: inserted,
          references: references,
          views: [view]
        )
      end

      ##
      # Returns the shared occurrence blocked by a pin, if any.
      def blocked_occurrence(view)
        shared = view.graphs.flat_map do |graph|
          roots_for_graph(graph, view).flat_map do |root|
            chain(root, graph).map {|occurrence| occurrence}
          end
        end.group_by(&:first).select do |label, occurrences|
          occurrences.map(&:last).uniq.length > 1
        end
        pinned_hit = shared.find do |label, occurrences|
          occurrences.any? {|occurrence| @pins[occurrence]}
        end
        return [nil, []] unless pinned_hit
        label, occurrences = pinned_hit
        [label, occurrences.select {|occurrence| @pins[occurrence]}.map(&:last).uniq]
      end

      ##
      # Returns root labels shared by more than one graph in a view.
      def shared_root(view)
        roots = view.graphs.flat_map do |graph|
          roots_for_graph(graph, view).map {|root| root.to_s}
        end
        roots.group_by(&:itself).select {|_label, list| list.length > 1}.keys
      end

      ##
      # Maps a statement's blank nodes through `mapping`.
      def map_statement(statement, mapping)
        subject = statement.subject.node? && mapping.key?(statement.subject.to_s) ?
          mapping[statement.subject.to_s] : statement.subject
        object = statement.object.node? && mapping.key?(statement.object.to_s) ?
          mapping[statement.object.to_s] : statement.object
        RDF::Statement(subject, statement.predicate, object)
      end

      ##
      # Returns the label => replacement mapping for a graph.
      def mapping_for(graph)
        graph_key = graph_resource(graph).to_s
        @copies.each_with_object({}) do |((label, copy_graph), replacement), memo|
          memo[label] = replacement if copy_graph == graph_key
        end
      end

      ##
      # Returns a graph view over the source repository.
      def graph_view(graph)
        RDF::Graph.new(graph_name: graph, data: @repository)
      end

      ##
      # Returns the first rdf:rest object of a node.
      def rest_target(node, graph)
        statement = (@index[graph.to_s] || []).find do |candidate|
          candidate.subject.to_s == node.to_s && candidate.predicate == RDF.rest
        end
        statement && statement.object
      end

      ##
      # Creates a deterministic fresh node.
      def fresh_node(label, graph_key)
        graph_name = @graph_objects[graph_key]
        base = "#{graph_name.to_s.split('/').last}-#{label.sub(/\A_:/, '')}"
        base = base.gsub(/[^A-Za-z0-9._-]+/, '-')
        candidate = base
        suffix = 1
        while @labels.key?("_:#{candidate}") || @copies.values.any? {|node| node.to_s == "_:#{candidate}"}
          suffix += 1
          candidate = "#{base}-#{suffix}"
        end
        RDF::Node.new(candidate)
      end

      ##
      # Resolves a graph argument to the indexed graph resource.
      def graph_resource(graph)
        return graph if graph.respond_to?(:graph_name)
        found = @graph_objects[graph.to_s]
        found || graph
      end
    end
  end
end
