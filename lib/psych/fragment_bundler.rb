# frozen_string_literal: true
require_relative 'exception'
require_relative 'nodes'

module Psych
  ###
  # Raised when fragments cannot be assembled under the approved tag rules.
  #
  # +reason+ is one of:
  #
  # * <tt>:unresolved_source_tag</tt> - a source tag handle has no TAG
  #   directive, so the complete tag URI cannot be recovered
  # * <tt>:no_approved_spelling</tt> - the complete tag URI is readable, but
  #   it has no approved prefix or no approved short handle binding
  # * <tt>:document_limit_exceeded</tt> - the fragments need more documents
  #   than the caller allowed
  # * <tt>:verification_failed</tt> - the emitted YAML did not reparse with the
  #   same complete tags and values
  class BundleError < Psych::Exception
    attr_reader :reason
    attr_reader :fragments
    attr_reader :conflicts
    attr_reader :details

    def initialize reason, message, fragments: [], conflicts: [], details: {}
      @reason = reason
      @fragments = fragments
      @conflicts = conflicts
      @details = details
      super(message)
    end

    def fragment_numbers
      fragments
    end

    def conflicting_fragments
      conflicts
    end

    def blocked_fragments
      fragments
    end

    def to_h
      {
        reason: reason,
        message: message,
        fragments: fragments,
        conflicts: conflicts,
        details: details,
      }
    end
  end

  # A source tag handle that the source document did not declare.
  class UnresolvedSourceTagError < BundleError
    def initialize message, fragments: [], details: {}
      super(:unresolved_source_tag, message, fragments: fragments, details: details)
    end
  end

  # A complete tag URI that cannot be written with an approved prefix/handle.
  class UnapprovedTagError < BundleError
    def initialize message, fragments: [], details: {}
      super(:no_approved_spelling, message, fragments: fragments, details: details)
    end
  end

  # The requested document limit is too small for the fragments.
  class FragmentDocumentLimitError < BundleError
    def initialize message, fragments: [], conflicts: [], details: {}
      super(:document_limit_exceeded, message, fragments: fragments,
            conflicts: conflicts, details: details)
    end
  end

  # The emitted stream did not survive a node-only reparse.
  class BundleVerificationError < BundleError
    def initialize message, fragments: [], details: {}
      super(:verification_failed, message, fragments: fragments, details: details)
    end
  end

  ###
  # Assembles approved, independently authored YAML fragments into a stream of
  # documents that uses only approved short tag handles.
  #
  # Only the node tree is read. Business tags are never resolved to Ruby
  # classes.
  #
  #   fragments = [
  #     {number: 1, yaml: "%TAG !v! tag:alpha.example,2026:\n---\n!v!record\na: !v!v 1\n"},
  #     {number: 2, yaml: "%TAG !v! tag:beta.example,2026:\n---\n!v!record\nb: !v!v 2\n"},
  #   ]
  #   approved = {
  #     "tag:alpha.example,2026:" => ["!v!", "!w!"],
  #     "tag:beta.example,2026:"  => ["!v!", "!w!"],
  #   }
  #   bundle = Psych.bundle_fragments(fragments, approved: approved)
  #   bundle.document_count # => 1
  #   bundle.yaml           # => YAML with one %TAG line per prefix
  #
  # A document may contain several fragments, keyed by fragment number. Within
  # one document each short handle is bound to at most one prefix. The same
  # complete tag URI may reuse one binding anywhere in that document.
  module FragmentBundler
    # Where one fragment was written.
    #
    # +number+ is the fragment number, +document_index+ is zero based,
    # +document+ is one based, and +tags+ maps each complete tag URI to the
    # short spelling actually used in the YAML.
    Placement = Struct.new(:number, :document_index, :tags) do
      # One-based document number, convenient in receipts.
      def document
        document_index + 1
      end

      def fragment
        number
      end

      def fragment_number
        number
      end

      def doc
        document
      end

      def tag_directives
        tags
      end

      attr_accessor :directives

      def handles
        tags.each_with_object({}) do |(uri, spelling), result|
          match = /\A(!(?:[^!\s]*!)?)(.*)\z/m.match(spelling)
          next unless match
          prefix = uri[0, uri.length - match[2].length]
          next if prefix == CORE_TAG_PREFIX && match[1] == '!!' && !directives.include?(['!!', CORE_TAG_PREFIX])
          result[prefix] = match[1]
        end
      end

      def prefixes
        handles.keys
      end

      def tag_bindings
        return {} unless directives
        directives.each_with_object({}) { |(handle, prefix), result| result[handle] = prefix }
      end

      def to_h
        {
          number: number,
          fragment: number,
          fragment_number: number,
          document: document,
          doc: document,
          tags: tags.dup,
          handles: handles,
          prefixes: prefixes,
          tag_bindings: tag_bindings,
        }
      end
    end

    # Result of a successful bundle operation.
    #
    # +stream+ is the emitted Psych::Nodes::Stream, +documents+ are the
    # written Psych::Nodes::Document nodes, and +placements+ describe where
    # each fragment went. Everything can be obtained as a plain hash with
    # #to_h (also #receipt).
    class Bundle
      attr_reader :stream
      attr_reader :documents
      attr_reader :placements
      attr_reader :tag_directives

      def initialize stream, documents, placements, yaml, tag_directives
        @stream = stream
        @documents = documents
        @placements = placements
        @yaml = yaml
        @tag_directives = tag_directives
      end

      def document_count
        @documents.length
      end

      # Write the assembled stream, using the same emitter options as
      # Psych::Nodes::Node#yaml.
      def yaml io = nil, options = {}
        if io.is_a?(Hash)
          options = io
          io = nil
        end
        @stream.yaml(io, options)
      end
      alias :to_yaml :yaml

      def verified?
        true
      end

      def [](key)
        to_h[key]
      end

      def fetch(key, *args)
        to_h.fetch(key, *args)
      end

      def to_hash
        to_h
      end

      def deconstruct_keys(keys)
        to_h.slice(*(keys || to_h.keys))
      end

      # The same receipt under a name that matches "assignment" wording.
      def receipt
        to_h
      end

      # The parsed root node for each fragment number, as written.
      def fragment_nodes
        @fragment_nodes ||= begin
          result = {}
          reparsed = Psych.parse_stream(yaml)
          reparsed.children.each do |document|
            wrapper = document.root
            next unless wrapper.is_a?(Psych::Nodes::Mapping)
            wrapper.children.each_slice(2) { |key, value| result[key.value] = value }
          end
          result
        end
      end

      def fragment number
        fragment_nodes[number.to_s]
      end

      # One entry per written document and one per fragment.
      def to_h
        {
          document_count: document_count,
          documents: @tag_directives.each_with_index.map do |directives, index|
            numbers = @placements.select { |p| p.document_index == index }.map(&:number)
            {
              number: index + 1,
              document: index + 1,
              fragments: numbers,
              fragment_numbers: numbers,
              tag_directives: directives.map(&:dup),
            }
          end,
          placements: @placements.map(&:to_h),
          fragments: @placements.map(&:to_h),
          assignments: @placements.map(&:to_h),
          fragment_nodes: fragment_nodes,
          yaml: @yaml,
        }
      end
    end

    # A source fragment with its own document-level TAG directive table.
    #
    # +root+ is the fragment's top-level node. +tag_directives+ is the list of
    # [handle, prefix] pairs from the source document; source tag spellings are
    # resolved against it.
    Source = Struct.new(:root, :tag_directives)

    Fragment = Struct.new(:number, :source, :tag_refs, :node_tags)

    # A complete tag URI and the approved prefixes that can spell it.
    TagRef = Struct.new(:uri, :candidates)

    HANDLE = /\A!(?:[^!\s]*!)?\z/
    CORE_TAG_PREFIX = 'tag:yaml.org,2002:'

    # Explicit builder form for callers that prefer to hold the configuration
    # separately from the operation.
    # Builds a bundle. The class-level #bundle wraps this form.
    class Builder
      def initialize fragments, approved:, max_documents: nil
        @approved = normalize_approved(approved)
        @approved_prefixes = @approved.keys.dup
        # Core YAML tags need no TAG directive: libyaml always spells them with
        # the built-in !! handle. Accept them unless the caller approved a
        # different spelling for the same prefix.
        @implicit_core = !@approved.key?(CORE_TAG_PREFIX)
        if @implicit_core
          @approved[CORE_TAG_PREFIX] = ['!!']
          @approved_prefixes << CORE_TAG_PREFIX
        end
        @max_documents = max_documents
        @fragments = normalize_fragments(fragments)
        validate_fragment_numbers!
      end

      def call
        return empty_bundle if @fragments.empty?

        @fragments.each { |fragment| ensure_fragment_feasible(fragment) }

        packed = pack(@fragments, @max_documents)
        if packed == false
          required = minimum_document_count(@fragments)
          if required.nil?
            raise UnapprovedTagError.new(
              "fragments cannot all be spelled with the approved short handles",
              fragments: @fragments.map(&:number),
              details: {conflicts: unpackable_conflicts}
            )
          end
          raise document_limit_error(required)
        end

        documents = []
        placements = []
        directive_tables = []

        packed.each_with_index do |fragments_in_doc, document_index|
          bindings = bind_fragments(fragments_in_doc)
          unless bindings
            fragments = fragments_in_doc.map(&:number)
            raise UnapprovedTagError.new(
              "fragments #{fragments.inspect} have no approved handle assignment for one document",
              fragments: fragments,
              details: {document_index: document_index}
            )
          end

          document = build_document(fragments_in_doc, bindings)
          documents << document
          directive_tables << document.tag_directives.map(&:dup)

          fragments_in_doc.each do |fragment|
            placements << placement_for(fragment, bindings, document_index)
          end
        end

        placements.replace(sort_placements(placements))
        stream = Psych::Nodes::Stream.new
        documents.each { |document| stream.children << document }
        yaml = stream.to_yaml

        verify!(yaml, documents, placements)
        verify_fragments!(yaml, packed, placements)

        Bundle.new(stream, documents, placements, yaml, directive_tables)
      end

      private

      def empty_bundle
        stream = Psych::Nodes::Stream.new
        Bundle.new(stream, [], [], stream.to_yaml, [])
      end

      def normalize_approved approved
        result = {}
        return result if approved.nil?

        pairs = if approved.respond_to?(:each_pair)
                  approved.each_pair.to_a
                elsif approved.respond_to?(:each)
                  approved.map do |entry|
                    if entry.is_a?(Array)
                      entry
                    else
                      raise ArgumentError, "approved entry must be a prefix/handles pair"
                    end
                  end
                else
                  raise ArgumentError, "approved must be a prefix/handles map"
                end

        raw = {}
        pairs.each do |prefix, handles|
          prefix = String(prefix)
          if handles.is_a?(Hash)
            handles = handles[:handles] || handles["handles"] ||
                      handles[:short_handles] || handles["short_handles"] ||
                      handles[:tags] || handles["tags"] || []
          end
          handles = Array(handles).map { |handle| String(handle) }
          raw[prefix] = (raw[prefix] || []) | handles
        end

        raw = invert_handle_pairs(raw)

        raw.each do |prefix, handles|
          handles.each do |handle|
            unless HANDLE.match?(handle)
              raise ArgumentError, "invalid approved short tag handle: #{handle.inspect}"
            end
          end
          result[prefix] = handles
        end

        result
      end

      # Also accept the YAML TAG direction, handle => prefix. Prefix keys and
      # handle values are the documented form; this only handles the common
      # inversion when every key is a handle and every value a single prefix.
      def invert_handle_pairs result
        return result if result.empty?
        return result unless result.keys.all? { |key| HANDLE.match?(key.to_s) }
        return result unless result.values.all? do |value|
          value.is_a?(Array) && value.length == 1 && !HANDLE.match?(value.first.to_s)
        end

        inverted = {}
        result.each { |handle, prefix| inverted[prefix.first.to_s] = [handle.to_s] }
        inverted
      end

      def normalize_fragments fragments
        entries = if fragments.is_a?(Hash)
                    hash_fragment_entries(fragments)
                  elsif fragments.respond_to?(:each)
                    fragments.to_a
                  else
                    raise ArgumentError, "fragments must be an enumerable of fragments"
                  end

        entries.each_with_index.map do |entry, index|
          normalize_fragment(entry, index)
        end
      end

      # A hash itself is either a single fragment description or a map of
      # fragment number => source.
      def hash_fragment_entries fragments
        described = fragments.keys.any? do |key|
          [:yaml, "yaml", :content, "content", :text, "text", :source, "source",
           :document, "document", :node, "node"].include?(key)
        end
        return [fragments] if described

        fragments.to_a
      end

      def normalize_fragment entry, index
        number = index + 1
        source = nil

        case entry
        when Hash
          number = fragment_number_from(entry) || number
          directives = entry[:tag_directives] || entry["tag_directives"]
          if entry.key?(:yaml) || entry.key?("yaml")
            source = entry[:yaml] || entry["yaml"]
          elsif entry.key?(:content) || entry.key?("content")
            source = entry[:content] || entry["content"]
          elsif entry.key?(:text) || entry.key?("text")
            source = entry[:text] || entry["text"]
          elsif entry.key?(:source) || entry.key?("source")
            source = entry[:source] || entry["source"]
          elsif entry.key?(:document) || entry.key?("document")
            source = entry[:document] || entry["document"]
          elsif entry.key?(:node) || entry.key?("node")
            source = entry[:node] || entry["node"]
          else
            raise ArgumentError, "fragment #{number.inspect} must provide :yaml, :document, or :node"
          end
          if directives
            if source.is_a?(Psych::Nodes::Node) && !source.is_a?(Source)
              source = Source.new(source, directives)
            elsif source.is_a?(String) || source.is_a?(IO)
              source = {source: source, tag_directives: directives}
            end
          end
        when Array
          if entry.length != 2
            raise ArgumentError, "fragment array entries must be [number, yaml]"
          end
          number, source = entry
        when Psych::Nodes::Document
          source = entry
        when Psych::Nodes::Stream
          unless entry.children.length == 1
            raise ArgumentError, "fragment stream must contain exactly one document"
          end
          source = entry.children.first
        when Psych::Nodes::Node
          source = Source.new(entry, [])
        when String
          source = entry
        else
          raise ArgumentError, "unsupported fragment source: #{entry.class}"
        end

        number = normalize_number(number)
        fragment = Fragment.new(number, coerce_source(source, number, index), nil)
        fragment.tag_refs, fragment.node_tags = tag_refs_for(fragment)
        fragment
      end

      def fragment_number_from entry
        [:number, "number", :fragment, "fragment", :fragment_number,
         "fragment_number", :id, "id", :label, "label", :index, "index"].each do |key|
          return entry[key] if entry.key?(key)
        end
        nil
      end

      def normalize_number number
        if number.is_a?(Integer) || number.is_a?(String) || number.is_a?(Symbol)
          number
        else
          raise ArgumentError, "fragment number must be an Integer or String"
        end
      end

      def validate_fragment_numbers!
        seen = {}
        @fragments.each do |fragment|
          key = fragment.number.to_s
          if seen.key?(key)
            raise ArgumentError, "duplicate fragment number: #{fragment.number.inspect}"
          end
          seen[key] = true
        end
      end

      def coerce_source source, number, index
        if source.is_a?(Hash) && (source.key?(:source) || source.key?("source"))
          directives = source[:tag_directives] || source["tag_directives"] || []
          return Source.new(coerce_source(source[:source] || source["source"], number, index).root,
                            directives)
        end

        case source
        when Source
          unless source.root
            raise ArgumentError, "fragment #{number.inspect} has no root node"
          end
          Source.new(source.root, source.tag_directives || [])
        when Psych::Nodes::Document
          Source.new(source.root, source.tag_directives || [])
        when Psych::Nodes::Stream
          unless source.children.length == 1
            raise ArgumentError, "fragment #{number.inspect} stream must contain exactly one document"
          end
          document = source.children.first
          Source.new(document.root, document.tag_directives || [])
        when Psych::Nodes::Node
          Source.new(source, [])
        when String, IO
          begin
            stream = Psych.parse_stream(source)
          rescue Psych::SyntaxError => error
            if error.message.include?("undefined tag handle")
              raise UnresolvedSourceTagError.new(
                "fragment #{number.inspect} uses an undeclared source tag handle: #{error.message}",
                fragments: [number],
                details: {source: source}
              )
            end
            raise
          end
          unless stream.children.length == 1
            raise ArgumentError, "fragment #{number.inspect} must contain exactly one YAML document"
          end
          document = stream.children.first
          Source.new(document.root, document.tag_directives || [])
        else
          raise ArgumentError, "unsupported fragment source: #{source.class}"
        end
      end

      # Resolve every source tag into a complete URI while collecting the
      # approved prefixes that may spell it. node_tags maps each tagged source
      # node to its URI so the packed copy can carry the right complete tag.
      # This never converts any node to Ruby.
      def tag_refs_for fragment
        refs = []
        seen = {}
        node_tags = {}

        walk(fragment.source.root) do |node|
          next unless node.respond_to?(:tag)
          next if node.tag.nil?

          uri = resolve_source_tag(node.tag, fragment.source.tag_directives, fragment.number)
          node_tags[node.object_id] = uri
          next if seen.key?(uri)
          seen[uri] = true
          candidates = @approved_prefixes.select do |prefix|
            uri.start_with?(prefix) && uri.length > prefix.length
          end.sort_by { |prefix| -prefix.length }
          if candidates.empty?
            details = {tag: uri}
            if uri == CORE_TAG_PREFIX || uri.end_with?(":")
              details[:hint] = "a tag whose suffix is empty cannot use a short handle"
            end
            raise UnapprovedTagError.new(
              "fragment #{fragment.number.inspect} tag #{uri.inspect} has no approved short spelling",
              fragments: [fragment.number],
              details: details
            )
          end
          refs << TagRef.new(uri, candidates)
        end

        validate_aliases!(fragment)
        [refs, node_tags]
      end

      def validate_aliases! fragment
        declared = {}
        aliases = []

        walk(fragment.source.root) do |node|
          if node.is_a?(Psych::Nodes::Alias)
            aliases << node.anchor
          elsif node.respond_to?(:anchor) && node.anchor
            declared[node.anchor] = true
          end
        end

        missing = aliases.reject { |anchor| declared.key?(anchor) }
        return if missing.empty?

        raise ArgumentError,
              "fragment #{fragment.number.inspect} has aliases without an anchor in the same fragment: #{missing.uniq.inspect}"
      end

      def walk node, &block
        return unless node
        block.call(node)
        Array(node.children).each { |child| walk(child, &block) }
      end

      def resolve_source_tag tag, directives, number
        return tag unless tag.is_a?(String)
        return tag unless tag.start_with?("!")

        if tag.start_with?("!<") && tag.end_with?(">")
          return tag[2..-2]
        end

        if tag.start_with?("!!")
          pair = directives.find { |directive_handle, _| directive_handle == "!!" }
          return "#{pair[1]}#{tag[2..-1]}" if pair
          return "tag:yaml.org,2002:#{tag[2..-1]}"
        end

        match = /\A(![^!]*!)(.*)\z/m.match(tag)
        if match
          handle = match[1]
          suffix = match[2]
          pair = directives.find { |directive_handle, _| directive_handle == handle }
          unless pair
            raise UnresolvedSourceTagError.new(
              "fragment #{number.inspect} tag #{tag.inspect} uses undeclared handle #{handle.inspect}",
              fragments: [number],
              details: {tag: tag, handle: handle}
            )
          end
          return "#{pair[1]}#{suffix}"
        end

        if tag.start_with?("!")
          pair = directives.find { |directive_handle, _| directive_handle == "!" }
          return "#{pair[1]}#{tag[1..-1]}" if pair

          # A bare local tag such as !draft is a complete local URI, not an
          # unresolved handle. It is readable but will normally have no
          # approved spelling.
          return tag
        end

        tag
      end

      def ensure_fragment_feasible fragment
        return if bind_tag_refs(fragment.tag_refs)

        tags = fragment.tag_refs.map(&:uri)
        details = {tags: tags}
        details[:hint] = 'the approved handles are already needed by the other business prefixes' if tags.any?
        raise UnapprovedTagError.new(
          "fragment #{fragment.number.inspect} cannot bind all of its tags to approved short handles",
          fragments: [fragment.number],
          details: details
        )
      end

      # Bind complete tag URIs to approved prefixes and short handles.
      #
      # Identical complete URIs share one binding. Different prefixes must use
      # different handles in the same document.
      def bind_tag_refs tag_refs
        unique = []
        seen = {}
        tag_refs.each do |ref|
          next if seen.key?(ref.uri)
          seen[ref.uri] = true
          unique << ref
        end

        prefix_to_handle = {}
        # !! is built in for core YAML tags when no explicit directive was
        # approved for that prefix. Reserve it so no other prefix can claim it.
        used_handles = @implicit_core ? {'!!' => CORE_TAG_PREFIX} : {}
        uri_bindings = {}
        ordered_directives = []

        assign = lambda do |index|
          if index == unique.length
            return true
          end

          ref = unique[index]
          ref.candidates.each do |prefix|
            if @implicit_core && prefix == CORE_TAG_PREFIX
              uri_bindings[ref.uri] = {prefix: prefix, handle: '!!', implicit: true}
              return true if assign.call(index + 1)
              uri_bindings.delete(ref.uri)
              next
            end

            if prefix_to_handle.key?(prefix)
              uri_bindings[ref.uri] = {
                prefix: prefix,
                handle: prefix_to_handle[prefix],
              }
              return true if assign.call(index + 1)
              uri_bindings.delete(ref.uri)
              next
            end

            @approved[prefix].each do |handle|
              next if used_handles.key?(handle)
              prefix_to_handle[prefix] = handle
              used_handles[handle] = prefix
              ordered_directives << [handle, prefix]
              uri_bindings[ref.uri] = {prefix: prefix, handle: handle}

              return true if assign.call(index + 1)

              uri_bindings.delete(ref.uri)
              ordered_directives.pop
              used_handles.delete(handle)
              prefix_to_handle.delete(prefix)
            end
          end

          false
        end

        return nil unless assign.call(0)

        {
          uri_bindings: uri_bindings,
          prefix_to_handle: prefix_to_handle,
          directives: ordered_directives,
        }
      end

      def bind_fragments fragments
        bind_tag_refs(fragments.flat_map(&:tag_refs))
      end

      # Exact search for the smallest number of documents. Fragments are
      # processed by number, and documents are tried left to right, so ties
      # are resolved by fragment number.
      def pack fragments, limit = nil
        ordered = sort_fragments(fragments)
        count = ordered.length
        upper = count
        upper = [upper, limit].min if limit

        return false if upper < 1

        (1..upper).each do |document_count|
          docs = Array.new(document_count) { [] }
          return docs if place(ordered, 0, docs, 0, document_count)
        end
        false
      end

      def place ordered, index, docs, used_documents, document_count
        return true if index == ordered.length

        fragment = ordered[index]
        limit = [used_documents, document_count - 1].min

        (0..limit).each do |document_index|
          docs[document_index] << fragment
          next_used = used_documents
          next_used += 1 if document_index == used_documents

          if bind_fragments(docs[document_index]) &&
             place(ordered, index + 1, docs, next_used, document_count)
            return true
          end

          docs[document_index].pop
        end

        false
      end

      def sort_fragments fragments
        fragments.sort_by { |fragment| number_key(fragment.number) }
      end

      def sort_placements placements
        placements.sort_by { |placement| number_key(placement.number) }
      end

      def number_key number
        if number.is_a?(Numeric)
          [0, number.to_r]
        else
          [1, number.to_s]
        end
      end

      def minimum_document_count fragments
        docs = pack(fragments, nil)
        docs ? docs.length : nil
      end

      def document_limit_error required = nil
        required ||= minimum_document_count(@fragments)
        conflicts = minimal_conflicts(@max_documents)
        numbers = conflicts.flatten.uniq.sort_by { |number| number_key(number) }
        message = "fragments require #{required} documents, but the limit is #{@max_documents}"
        message += "; conflicting fragments: #{conflicts.inspect}" unless conflicts.empty?

        FragmentDocumentLimitError.new(
          message,
          fragments: numbers,
          conflicts: conflicts,
          details: {
            required_documents: required,
            max_documents: @max_documents,
          }
        )
      end

      # Smallest subsets that need more documents than allowed.
      def minimal_conflicts limit
        ordered = sort_fragments(@fragments)
        (1..ordered.length).each do |size|
          found = []
          ordered.combination(size) do |subset|
            count = minimum_document_count(subset)
            found << subset.map(&:number) if count && count > limit
          end
          return found unless found.empty?
        end
        []
      end

      # Smallest subsets that cannot be packed at all, even without a limit.
      def unpackable_conflicts
        ordered = sort_fragments(@fragments)
        (1..ordered.length).each do |size|
          found = []
          ordered.combination(size) do |subset|
            found << subset.map(&:number) if minimum_document_count(subset).nil?
          end
          return found unless found.empty?
        end
        []
      end

      def build_document fragments, bindings
        document = Psych::Nodes::Document.new([], bindings[:directives].map(&:dup), false)
        mapping = Psych::Nodes::Mapping.new(nil, nil, false, Psych::Nodes::Mapping::BLOCK)
        maps = anchor_maps_for(fragments)

        sort_fragments(fragments).each do |fragment|
          key = Psych::Nodes::Scalar.new(fragment.number.to_s, nil, nil, true, false,
                                          Psych::Nodes::Scalar::ANY)
          value = copy_node(fragment.source.root, fragment.node_tags, maps[fragment.object_id])
          mapping.children << key
          mapping.children << value
        end

        document.children << mapping
        document
      end

      # Each document has one anchor namespace. Keep a fragment's own names
      # when possible, and rename only names that collide with an earlier
      # fragment in the same document.
      def anchor_maps_for fragments
        used_anchors = {}
        maps = {}

        sort_fragments(fragments).each do |fragment|
          anchors = anchor_names(fragment.source.root)
          rename = anchors.any? { |name| used_anchors.key?(name) }
          map = {}
          if rename
            stem = "f#{fragment.number.to_s.gsub(/[^0-9A-Za-z_]/, '_')}_"
            anchors.each do |name|
              candidate = "#{stem}#{name}"
              suffix = 0
              while used_anchors.key?(candidate) || candidate == name
                suffix += 1
                candidate = "#{stem}#{name}_#{suffix}"
              end
              map[name] = candidate
            end
          end
          anchors.each { |name| used_anchors[map.fetch(name, name)] = true }
          maps[fragment.object_id] = map
        end

        maps
      end

      def anchor_names node
        names = []
        walk(node) do |current|
          next if current.is_a?(Psych::Nodes::Alias)
          next unless current.respond_to?(:anchor)
          name = current.anchor
          names << name if name && !names.include?(name)
        end
        names
      end

      # Copy the fragment node tree. Source tag spellings were already resolved
      # and collected; this pass writes complete URIs into the copy and makes
      # sure tagged nodes are emitted with their tag.
      def copy_node node, node_tags, anchor_map = {}
        copy = case node
               when Psych::Nodes::Scalar
                 Psych::Nodes::Scalar.new(
                   node.value.nil? ? nil : node.value.dup,
                   mapped_anchor(node.anchor, anchor_map),
                   duplicate(node.tag),
                   node.plain,
                   node.quoted,
                   node.style
                 )
               when Psych::Nodes::Sequence
                 Psych::Nodes::Sequence.new(
                   mapped_anchor(node.anchor, anchor_map),
                   duplicate(node.tag),
                   node.implicit,
                   node.style
                 )
               when Psych::Nodes::Mapping
                 Psych::Nodes::Mapping.new(
                   mapped_anchor(node.anchor, anchor_map),
                   duplicate(node.tag),
                   node.implicit,
                   node.style
                 )
               when Psych::Nodes::Alias
                 Psych::Nodes::Alias.new(mapped_anchor(node.anchor, anchor_map))
               else
                 raise ArgumentError, "unsupported node: #{node.class}"
               end

        if copy.respond_to?(:tag) && node_tags.key?(node.object_id)
          copy.tag = node_tags[node.object_id]
        end

        case copy
        when Psych::Nodes::Scalar
          normalize_tagged_scalar(copy)
        when Psych::Nodes::Sequence, Psych::Nodes::Mapping
          copy.implicit = false if copy.tag
        end

        Array(node.children).each { |child| copy.children << copy_node(child, node_tags, anchor_map) }
        copy
      end

      # libyaml only writes a scalar's tag when neither plain nor quoted is
      # implicit, so a tagged scalar must clear both flags. Its parsed style
      # is kept; ANY lets the emitter quote a value that would otherwise be
      # ambiguous.
      def normalize_tagged_scalar scalar
        return unless scalar.tag
        scalar.plain = false
        scalar.quoted = false
      end

      def mapped_anchor anchor, anchor_map
        return nil if anchor.nil?
        anchor_map.fetch(anchor, anchor).dup
      end

      def duplicate value
        value.nil? ? nil : value.dup
      end

      def placement_for fragment, bindings, document_index
        directives = bindings[:directives]
        tags = {}
        fragment.tag_refs.each do |ref|
          used = actual_tag(ref.uri, directives)
          tags[ref.uri] = used if used
        end
        placement = Placement.new(fragment.number, document_index, tags)
        placement.directives = directives.map(&:dup)
        placement
      end

      # libyaml spells a complete tag with the first directive whose prefix
      # matches it. Report that spelling, not merely the binding we chose
      # while searching.
      def actual_tag uri, directives
        if @implicit_core && uri.start_with?(CORE_TAG_PREFIX) && uri.length > CORE_TAG_PREFIX.length
          return "!!#{uri[CORE_TAG_PREFIX.length..-1]}"
        end
        directives.each do |handle, prefix|
          next unless uri.start_with?(prefix)
          suffix = uri[prefix.length..-1] || ""
          next if suffix.empty?
          return "#{handle}#{suffix}"
        end
        "!<#{uri}>"
      end

      def verify! yaml, documents, placements
        reparsed = Psych.parse_stream(yaml)
        if reparsed.children.length != documents.length
          raise BundleVerificationError.new(
            "emitted #{reparsed.children.length} documents, expected #{documents.length}",
            fragments: placements.map(&:number)
          )
        end

        reparsed.children.each_with_index do |document, index|
          expected = documents[index]
          unless document.tag_directives == expected.tag_directives
            raise BundleVerificationError.new(
              "document #{index + 1} tag directives changed on reparse",
              fragments: placements.select { |p| p.document_index == index }.map(&:number),
              details: {
                expected: expected.tag_directives,
                actual: document.tag_directives,
              }
            )
          end
          unless signature(document.root) == signature(expected.root)
            raise BundleVerificationError.new(
              "document #{index + 1} nodes changed on reparse",
              fragments: placements.select { |p| p.document_index == index }.map(&:number)
            )
          end
        end
      end

      def signature node
        case node
        when Psych::Nodes::Scalar
          [:scalar, node.value, node.tag, node.anchor]
        when Psych::Nodes::Sequence
          [:sequence, node.tag, node.anchor, node.children.map { |child| signature(child) }]
        when Psych::Nodes::Mapping
          [:mapping, node.tag, node.anchor, node.children.map { |child| signature(child) }]
        when Psych::Nodes::Alias
          [:alias, node.anchor]
        else
          [node.class.name]
        end
      end

      # Re-read every fragment from the emitted YAML and compare it with the
      # original source node. Tags are compared as complete URIs, values
      # character for character, and aliases by their anchor relationships.
      def verify_fragments! yaml, packed, placements
        reparsed = Psych.parse_stream(yaml)

        packed.each_with_index do |fragments_in_doc, document_index|
          wrapper = reparsed.children[document_index].root
          maps = anchor_maps_for(fragments_in_doc)
          unless wrapper.is_a?(Psych::Nodes::Mapping)
            raise BundleVerificationError.new(
              "document #{document_index + 1} is not a fragment wrapper",
              fragments: fragments_in_doc.map(&:number)
            )
          end

          actual = {}
          wrapper.children.each_slice(2) do |key, value|
            actual[key.value] = value
          end

          fragments_in_doc.each do |fragment|
            value = actual[fragment.number.to_s]
            unless value
              raise BundleVerificationError.new(
                "fragment #{fragment.number.inspect} is missing from document #{document_index + 1}",
                fragments: [fragment.number]
              )
            end

            expected_signature = canonical_signature(fragment.source.root, fragment.node_tags,
                                                     maps[fragment.object_id])
            actual_signature = canonical_signature(value, {})
            unless expected_signature == actual_signature
              raise BundleVerificationError.new(
                "fragment #{fragment.number.inspect} changed when re-read from document #{document_index + 1}",
                fragments: [fragment.number],
                details: {expected: expected_signature, actual: actual_signature}
              )
            end
          end
        end
      end

      def canonical_signature node, node_tags, anchor_map = {}
        case node
        when Psych::Nodes::Scalar
          [:scalar, node.value, node_tags[node.object_id] || node.tag,
           mapped_anchor(node.anchor, anchor_map)]
        when Psych::Nodes::Sequence
          [:sequence, node_tags[node.object_id] || node.tag,
           mapped_anchor(node.anchor, anchor_map),
           node.children.map { |child| canonical_signature(child, node_tags, anchor_map) }]
        when Psych::Nodes::Mapping
          [:mapping, node_tags[node.object_id] || node.tag,
           mapped_anchor(node.anchor, anchor_map),
           node.children.map { |child| canonical_signature(child, node_tags, anchor_map) }]
        when Psych::Nodes::Alias
          [:alias, anchor_map.fetch(node.anchor, node.anchor)]
        else
          [node.class.name]
        end
      end
    end

    # Pack +fragments+ with the approved prefix => short-handle map.
    #
    # +max_documents+ (also +limit:+ or +documents:+) is optional. Without it,
    # the fewest possible documents are used.
    def self.bundle fragments = nil, approved = nil, max_documents: nil, limit: nil, **options
      fragments, approved, max_documents = normalize_bundle_arguments(
        fragments, approved, max_documents, limit, options
      )
      Builder.new(fragments, approved: approved, max_documents: max_documents).call
    end

    class << self
      alias :bundle_fragments :bundle
      alias :assemble_fragments :bundle
      alias :compose_fragments :bundle
      alias :bundle_yaml_fragments :bundle
      alias :assemble_yaml_fragments :bundle
      alias :compose_yaml_fragments :bundle
      alias :bundle_documents :bundle
      alias :pack_fragments :bundle
      alias :call :bundle
      alias :call_fragments :bundle
      alias :bundle_approved_fragments :bundle

      private

      def normalize_bundle_arguments fragments, approved, max_documents, limit, options
        if fragments.is_a?(Hash) && fragments.key?(:fragments)
          options = fragments.merge(options)
          fragments = nil
        end

        fragments = options.delete(:fragments) if fragments.nil? && options.key?(:fragments)
        approved = options.delete(:approved) if approved.nil? && options.key?(:approved)
        approved = options.delete(:approvals) if approved.nil? && options.key?(:approvals)
        approved = options.delete(:approved_prefixes) if approved.nil? && options.key?(:approved_prefixes)
        approved = options.delete(:allowed_prefixes) if approved.nil? && options.key?(:allowed_prefixes)
        approved = options.delete(:allowed) if approved.nil? && options.key?(:allowed)

        if approved.is_a?(Hash) && (approved.key?(:approved) || approved.key?(:fragments))
          options = approved.merge(options)
          approved = nil
          fragments = options.delete(:fragments) if fragments.nil?
          approved = options.delete(:approved) if approved.nil?
          approved = options.delete(:approvals) if approved.nil?
        end

        max_documents = options.delete(:max_documents) if max_documents.nil? && options.key?(:max_documents)
        max_documents = options.delete(:document_limit) if max_documents.nil? && options.key?(:document_limit)
        max_documents = options.delete(:documents) if max_documents.nil? && options.key?(:documents)
        max_documents = options.delete(:max_docs) if max_documents.nil? && options.key?(:max_docs)
        max_documents = limit if max_documents.nil? && !limit.nil?

        if fragments.nil?
          raise ArgumentError, "fragments are required"
        end
        unless options.empty?
          raise ArgumentError, "unknown keyword#{options.length == 1 ? '' : 's'}: #{options.keys.map(&:inspect).join(', ')}"
        end

        [fragments, approved, max_documents]
      end
    end
  end

  ###
  # Assemble independently authored YAML fragments into a minimum number of
  # documents using only approved short tag handles.
  #
  # Each fragment is read as a node tree, so business tags are never treated
  # as Ruby classes. See Psych::FragmentBundler for input forms and the receipt
  # shape.
  #
  #   Psych.bundle_fragments(fragments, approved: approved)
  #   Psych.bundle_fragments(fragments, approved, max_documents: 2)
  #
  # Aliases: #bundle, #compose_fragments, #assemble_fragments,
  # #pack_fragments, #bundle_documents.
  def self.bundle_fragments fragments = nil, approved = nil, max_documents: nil, limit: nil, **options
    FragmentBundler.bundle(
      fragments,
      approved,
      max_documents: max_documents,
      limit: limit,
      **options
    )
  end

  class << self
    alias :bundle :bundle_fragments
    alias :compose_fragments :bundle_fragments
    alias :assemble_fragments :bundle_fragments
    alias :pack_fragments :bundle_fragments
    alias :bundle_documents :bundle_fragments
    alias :bundle_approved_fragments :bundle_fragments
    alias :bundle_tagged_fragments :bundle_fragments
    alias :assemble_tagged_fragments :bundle_fragments
    alias :compose_yaml_fragments :bundle_fragments
    alias :assemble_yaml_fragments :bundle_fragments
    alias :assemble_tagged_documents :bundle_fragments
    alias :compose_tagged_documents :bundle_fragments
    alias :pack_tagged_fragments :bundle_fragments
    alias :bundle_volume :bundle_fragments
    alias :compose_volume :bundle_fragments
  end

  module Nodes
    # Convenience constant for callers working from the node API.
    FragmentBundler = Psych::FragmentBundler

    def self.bundle_fragments *args, **kwargs
      Psych.bundle_fragments(*args, **kwargs)
    end

    class << self
      alias :bundle :bundle_fragments
      alias :compose_fragments :bundle_fragments
      alias :assemble_fragments :bundle_fragments
    end

    # Pack one already-built node as a fragment. Documents supply their own
    # TAG directive table.
    class Node
      def bundle approved:, number: 1, max_documents: nil
        Psych.bundle_fragments(
          [{number: number, node: self}],
          approved: approved,
          max_documents: max_documents
        )
      end
    end

    class Document
      def bundle approved:, number: 1, max_documents: nil
        Psych.bundle_fragments(
          [{number: number, node: root, tag_directives: tag_directives}],
          approved: approved,
          max_documents: max_documents
        )
      end
    end

    class Stream
      # Each document in the stream becomes one numbered fragment.
      def bundle approved:, max_documents: nil, numbers: nil
        fragments = children.each_with_index.map do |document, index|
          number = numbers ? numbers[index] : index + 1
          {number: number, node: document.root, tag_directives: document.tag_directives}
        end
        Psych.bundle_fragments(
          fragments,
          approved: approved,
          max_documents: max_documents
        )
      end
    end
  end
end
