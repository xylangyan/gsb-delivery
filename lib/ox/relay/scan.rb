require 'stringio'

module Ox
  module Relay
    # A parsed XML node that keeps the source line and the in-scope namespace
    # bindings. Ox::Element does not expose either of those after a generic
    # parse, so Relay builds its own light tree while the SAX parser walks the
    # input once.
    class InfoNode
      attr_reader :kind, :name, :line, :attrs, :children
      attr_accessor :parent, :scope, :value

      def initialize(kind, name = nil, value = nil, line = 0)
        @kind = kind
        @name = name
        @value = value
        @line = line
        @attrs = {}
        @children = []
        @scope = {}
        @parent = nil
      end

      def element?
        :element == @kind
      end

      def [](attr)
        @attrs[attr.to_s]
      end

      def local_name
        return nil unless element?

        i = @name.index(':')
        i.nil? ? @name : @name[(i + 1)..]
      end

      def prefix
        return nil unless element?

        i = @name.index(':')
        i.nil? ? nil : @name[0...i]
      end

      def namespace_uri
        return nil unless element?

        @scope[prefix || ''] || ''
      end

      def append(child)
        child.parent = self
        @children << child
      end

      def descendant_elements
        found = []
        @children.each do |child|
          next unless child.element?

          found << child
          found.concat(child.descendant_elements)
        end
        found
      end

      def text_content
        @children.map do |child|
          if child.element?
            child.text_content
          elsif :text == child.kind || :cdata == child.kind
            child.value
          else
            ''
          end
        end.join
      end

      def standalone_element
        el = to_ox
        used_prefixes.each do |pfx|
          attr = pfx.empty? ? 'xmlns' : "xmlns:#{pfx}"
          next if @attrs.key?(attr)

          uri = @scope[pfx]
          el[attr] = uri if uri && !uri.empty?
        end
        el
      end

      def standalone_xml(indent: -1)
        Ox.dump(standalone_element, indent: indent)
      end

      # Prefixes whose bindings matter for this subtree, including the
      # default namespace when an unprefixed element relies on it.
      def used_prefixes
        found = {}
        collect_prefixes(found)
        found.keys
      end

      def to_ox
        case @kind
        when :element
          el = Ox::Element.new(@name)
          @attrs.each_pair { |k, v| el[k] = v }
          @children.each { |child| el << child.to_ox }
          el
        when :text
          @value
        when :cdata
          Ox::CData.new(@value)
        when :comment
          Ox::Comment.new(@value)
        when :instruct
          instruct = Ox::Instruct.new(@name)
          instruct.content = @value unless @value.nil?
          instruct
        end
      end

      protected

      def collect_prefixes(found)
        if element?
          found[prefix || ''] = true
          @attrs.each_key do |name|
            if 'xmlns' == name
              found[''] = true
            elsif name.start_with?('xmlns:')
              found[name[6..]] = true
            end
          end
        end
        @children.each { |child| child.collect_prefixes(found) if child.element? }
      end
    end

    # A forward-only SAX handler that turns an input stream into InfoNode
    # trees. It records the line of every element, keeps all text (including
    # whitespace), and tracks namespace declarations in scope.
    class Scanner < Ox::Sax
      def initialize
        super()
        @line = 0
        @stack = []
        @root = nil
        @pending = nil
        @errors = []
      end

      def root
        @root
      end

      def errors
        @errors
      end

      def error(message, line, column)
        @errors << { message: message, line: line, column: column }
      end

      def start_element(name)
        node = InfoNode.new(:element, name.to_s, nil, @line)
        if @stack.empty?
          @root = node
        else
          @stack.last.append(node)
        end
        @stack.push(node)
        @pending = node
      end

      def attr(name, value)
        @pending.attrs[name.to_s] = value if @pending
      end

      def attrs_done
        return unless @pending
        return unless :element == @pending.kind

        parent_scope = @stack.length > 1 ? @stack[-2].scope : {}
        scope = parent_scope.dup
        @pending.attrs.each_pair do |name, value|
          if 'xmlns' == name
            scope[''] = value
          elsif name.start_with?('xmlns:')
            scope[name[6..]] = value
          end
        end
        @pending.scope = scope
      end

      def end_element(_name)
        @stack.pop
        @pending = @stack.last
      end

      def text(value)
        if @stack.empty?
          return
        elsif @pending && :instruct == @pending.kind
          @pending.value = [@pending.value, value].compact.join
        else
          append_text(:text, value)
        end
      end

      def cdata(value)
        append_child(InfoNode.new(:cdata, nil, value, @line))
      end

      def comment(value)
        append_child(InfoNode.new(:comment, nil, value, @line))
      end

      def instruct(target)
        node = InfoNode.new(:instruct, target.to_s, nil, @line)
        append_child(node)
        @pending = node
      end

      def end_instruct(_target)
        @pending = @stack.last
      end

      private

      def collect_prefixes(found)
        if element?
          found[prefix || ''] = true
          @attrs.each_key do |name|
            if 'xmlns' == name
              found[''] = true
            elsif name.start_with?('xmlns:')
              found[name[6..]] = true
            end
          end
        end
        @children.each { |child| child.collect_prefixes(found) if child.element? }
      end

      def append_text(kind, value)
        last = @stack.last.children.last
        if last && :text == kind && :text == last.kind
          last.value << value
        else
          append_child(InfoNode.new(kind, nil, value.dup, @line))
        end
      end

      def append_child(node)
        return if @stack.empty?

        @stack.last.append(node)
      end
    end

    module Scan
      module_function

      def parse(source)
        io = source.respond_to?(:read) ? source : StringIO.new(source)
        handler = Scanner.new
        Ox.sax_parse(handler, io, skip: :skip_none, convert_special: true)
        unless handler.errors.empty?
          first = handler.errors.first
          raise Ox::ParseError, "#{first[:message]} at line #{first[:line]} column #{first[:column]}"
        end

        handler.root
      end
    end
  end
end
