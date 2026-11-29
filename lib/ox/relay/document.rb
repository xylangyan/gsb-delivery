module Ox
  module Relay
    # A single reference element found under a definition or an equipment.
    class Ref
      attr_reader :uri, :doc_id, :id, :node, :document, :owner

      def initialize(uri, doc_id, id, node, document, owner: nil)
        @uri = uri.to_s
        @doc_id = doc_id
        @id = id.to_s
        @node = node
        @document = document
        @owner = owner
      end

      # A ref without a doc attribute targets its own document.
      def target_doc
        @doc_id || @document.doc_id
      end

      def key
        [@uri, target_doc, @id].freeze
      end

      def evidence
        @document.evidence(@node.line)
      end
    end

    # A definition element found in a source document.
    class Definition
      attr_reader :uri, :id, :doc_id, :version, :line, :node, :document

      def initialize(uri, id, doc_id, version, node, document)
        @uri = uri.to_s
        @id = id.to_s
        @doc_id = doc_id.to_s
        @version = version
        @node = node
        @line = node.line
        @document = document
        @refs = nil
      end

      def key
        [@uri, @doc_id, @id].freeze
      end

      def value
        @node.text_content.strip
      end

      def evidence
        @document.evidence(@line)
      end

      # Every ref below this definition, tied back to the definition's key.
      def refs
        @refs ||= @document.refs_under(@node, owner: self)
      end

      # Changes whenever the source line moves or the content changes.
      def fingerprint
        [@doc_id, @version, @uri, @id, @line, @node.standalone_xml].freeze
      end
    end

    # An equipment entry collected from /feed/area/equipment.
    class Entry
      attr_reader :id, :area_id, :node, :document

      def initialize(id, area_id, node, document)
        @id = id.to_s
        @area_id = area_id.to_s
        @node = node
        @document = document
      end

      def key
        [@area_id, @id].freeze
      end

      def version
        @document.version
      end

      def line
        @node.line
      end

      def refs
        @document.refs_under(@node)
      end

      def fingerprint
        [@document.doc_id, @document.version, @area_id, @id, @node.line, equipment_xml].freeze
      end

      # The equipment element alone, safe to parse without the roster.
      def equipment_xml
        @equipment_xml ||= @node.standalone_xml
      end
    end

    # One immutable version of one submitted document.
    class Document
      attr_reader :doc_id, :version, :source_name, :root, :lines

      def initialize(doc_id:, version:, source_name: nil, xml:)
        @doc_id = doc_id.to_s
        @version = Integer(version)
        @source_name = (source_name || @doc_id).to_s
        @lines = xml.lines
        @root = Scan.parse(xml)
        raise Ox::ParseError, "#{@source_name} has no root element" if @root.nil?

        @defs = {}
        @entries = []
        @refs_cache = {}
        index(@root)
      end

      def evidence(line)
        text = @lines[line - 1] || ''
        { 'source' => @source_name, 'version' => @version, 'line' => line, 'text' => text.chomp }
      end

      def definitions(uri, id)
        @defs.fetch([uri.to_s, id.to_s], [])
      end

      def all_definitions
        @defs.values.flatten
      end

      def entries
        @entries
      end

      def refs_under(node, owner: nil)
        cache_key = [node.object_id, owner&.key]
        return @refs_cache[cache_key] if @refs_cache.key?(cache_key)

        refs = []
        walk_refs(node, owner, refs)
        @refs_cache[cache_key] = refs.freeze
      end

      private

      def index(node)
        return unless node.element?

        uri = node.namespace_uri
        case node.local_name
        when 'def'
          id = node['id']
          if id
            definition = Definition.new(uri, id, @doc_id, @version, node, self)
            (@defs[[uri, id]] ||= []) << definition
          end
        when 'equipment'
          index_equipment(node)
        end
        node.children.each { |child| index(child) }
      end

      def index_equipment(node)
        area = node.parent
        return unless area&.element? && 'area' == area.name
        return unless area.parent&.element? && 'feed' == area.parent.name
        return unless '' == area.parent.namespace_uri && '' == area.namespace_uri

        id = node['id']
        return if id.nil?

        area_id = area['id'] || area['code'] || area['name'] || ''
        @entries << Entry.new(id, area_id, node, self)
      end

      def walk_refs(node, owner, found)
        node.children.each do |child|
          next unless child.element?

          if 'ref' == child.local_name && child['id'] && child.prefix
            found << Ref.new(child.namespace_uri, child['doc'], child['id'], child, self, owner: owner)
          end
          walk_refs(child, owner, found)
        end
      end
    end
  end
end
