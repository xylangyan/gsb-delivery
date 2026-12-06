require 'digest'
require 'rexml/document'

module OAI
  module Catalog
    # A single archived OAI-PMH response page together with the signature
    # metadata that accompanied it when it reached the union library:
    # library, set, metadataPrefix, publication generation and harvest scope.
    #
    # Header locations are byte offsets translated back into the original XML
    # file's 1-based line and column, so a report can cite the exact response
    # line that supported a conclusion.
    class Page
      FULL_WORDS = ['full', 'full_harvest', 'full-harvest', 'fullharvest', '全收'].freeze
      PARTIAL_WORDS = ['partial', 'increment', 'incremental', 'partial_increment',
                       'partial-increment', '局部增收', '局部'].freeze

      attr_reader :page_id, :library, :set_spec, :metadata_prefix, :generation,
                  :scope, :request_token, :next_token, :headers, :path,
                  :resolved_path, :digest, :received_at, :verb, :response_date,
                  :locations, :xml

      def initialize(page_id:, library:, set_spec:, metadata_prefix:, generation:,
                     scope:, request_token:, next_token:, headers:, path:,
                     resolved_path:, digest:, received_at: nil, verb: nil,
                     response_date: nil, xml: nil)
        @page_id = page_id
        @library = library
        @set_spec = set_spec
        @metadata_prefix = metadata_prefix
        @generation = generation
        @scope = scope
        @request_token = request_token
        @next_token = next_token
        @headers = headers
        @path = path
        @resolved_path = resolved_path
        @digest = digest
        @received_at = received_at
        @verb = verb
        @response_date = response_date
        @xml = xml
        @locations = [path]
      end

      # Two archived copies of the same response are the same page. Divergent
      # responses to the same request token have different digests, so they
      # remain distinct coverage possibilities.
      def uid
        [library, set_spec, metadata_prefix, generation, scope, request_token, digest]
      end

      def full?
        scope == :full
      end

      def partial?
        scope == :partial
      end

      def first_page?
        request_token.nil?
      end

      def terminal?
        next_token.nil?
      end

      def evidence_key
        [library, set_spec, metadata_prefix]
      end

      def group_key
        [library, set_spec, metadata_prefix, generation, scope]
      end

      def add_location(path)
        @locations << path unless @locations.include?(path)
      end

      class << self
        def from_manifest(entry, base_dir: nil)
          entry = normalize(entry)
          library = required(entry, :library)
          set_spec = required(entry, :set)
          metadata_prefix = required(entry, :format)
          generation = Integer(required(entry, :generation))
          scope = parse_scope(required(entry, :scope))
          path = required(entry, :path)
          resolved_path = base_dir ? File.expand_path(path, base_dir) : File.expand_path(path)
          raise PageError, "page file not found: #{resolved_path}" unless File.file?(resolved_path)

          xml = File.read(resolved_path)
          digest = Digest::SHA256.hexdigest(xml)
          parsed = parse_xml(xml, resolved_path)
          manifest_token = token_value(entry)

          if manifest_token && parsed[:request_token] && manifest_token != parsed[:request_token]
            raise PageError,
                  "request token mismatch in #{path}: manifest #{manifest_token.inspect} " \
                  "but the response request element says #{parsed[:request_token].inspect}"
          end
          if parsed[:request_token] && manifest_token.nil? && entry.key?(:request_token)
            raise PageError,
                  "manifest #{path} declares a first page but the response was requested " \
                  "with token #{parsed[:request_token].inspect}"
          end

          request_token = manifest_token || parsed[:request_token]
          page_id = entry[:id] || entry[:page_id] ||
                    "#{library}:#{request_token || 'first'}:#{digest[0, 8]}"

          headers = parsed[:headers].map do |header|
            header.merge(page_id: page_id, path: path, library: library,
                         set_spec: set_spec, metadata_prefix: metadata_prefix,
                         generation: generation, scope: scope,
                         request_token: request_token, next_token: parsed[:next_token])
          end

          new(
            page_id: page_id,
            library: library,
            set_spec: set_spec,
            metadata_prefix: metadata_prefix,
            generation: generation,
            scope: scope,
            request_token: request_token,
            next_token: parsed[:next_token],
            headers: headers,
            path: path,
            resolved_path: resolved_path,
            digest: digest,
            received_at: entry[:received_at],
            verb: parsed[:verb],
            response_date: parsed[:response_date],
            xml: xml
          )
        end

        def parse_scope(value)
          word = value.to_s.strip.downcase
          return :full if FULL_WORDS.include?(word)
          return :partial if PARTIAL_WORDS.include?(word)
          raise PageError, "unknown harvest scope #{value.inspect} (expected full or partial)"
        end

        private

        def normalize(hash)
          hash.each_with_object({}) do |(key, value), out|
            name = key.to_s.downcase
            case name
            when 'metadata_prefix', 'metadata-prefix', 'metadataformat', 'format'
              out[:format] = value
            when 'set_spec', 'set_specs', 'set'
              out[:set] = value
            when 'requesttoken', 'request_token', 'resumption_token'
              out[:request_token] = value
            when 'receivedat', 'received_at'
              out[:received_at] = value
            else
              out[name.to_sym] = value
            end
          end
        end

        def required(entry, key)
          value = entry[key]
          value = entry[:set_spec] if key == :set && value.nil?
          value = entry[:metadata_prefix] if key == :format && value.nil?
          if value.nil? || (value.respond_to?(:empty?) && value.empty?)
            raise PageError, "page manifest is missing #{key}"
          end
          value
        end

        def token_value(entry)
          return nil unless entry.key?(:request_token)
          value = entry[:request_token]
          return nil if value.nil?
          value = value.to_s.strip
          value.empty? ? nil : value
        end

        def parse_xml(xml, path)
          doc = REXML::Document.new(xml)
          root = doc.root
          raise PageError, "#{path}: response has no XML root element" unless root
          unless local_name(root.name) == 'OAI-PMH'
            raise PageError, "#{path}: unexpected root element #{root.name.inspect}"
          end

          error = first_with_local_name(root, 'error')
          if error && first_with_local_name(root, 'record').nil? &&
             first_with_local_name(root, 'header').nil?
            raise PageError,
                  "#{path}: OAI error response (#{error.attributes['code']}): " \
                  "#{text_of(error)}"
          end

          request = first_with_local_name(root, 'request')
          verb = request && request.attributes['verb']
          request_token = request && request.attributes['resumptionToken']
          request_token = nil if request_token.to_s.strip.empty?
          request_set = request && request.attributes['set']
          request_prefix = request && request.attributes['metadataPrefix']

          response_date = text_of(first_with_local_name(root, 'responseDate'))
          token_element = first_with_local_name(root, 'resumptionToken')
          next_token = text_of(token_element)
          next_token = nil if next_token.to_s.strip.empty?

          header_elements = []
          walk_headers(root, header_elements)
          offsets = header_offsets(xml)

          if offsets.size != header_elements.size
            raise PageError,
                  "#{path}: found #{header_elements.size} OAI headers but " \
                  "#{offsets.size} header start tags in the source"
          end

          headers = header_elements.each_with_index.map do |element, index|
            offset = offsets[index]
            line, column = line_column(xml, offset)
            {
              identifier: text_of(child_with_local_name(element, 'identifier')),
              datestamp: text_of(child_with_local_name(element, 'datestamp')),
              status: header_status(element),
              set_specs: children_with_local_name(element, 'setSpec').map { |e| text_of(e) },
              line: line,
              column: column,
              offset: offset
            }
          end

          { request_token: request_token, next_token: next_token, verb: verb,
            response_date: response_date, headers: headers,
            request_set: request_set, request_prefix: request_prefix }
        end

        def walk_headers(element, out)
          element.each_element do |child|
            parent = local_name(element.name)
            if local_name(child.name) == 'header' &&
               %w[record ListIdentifiers].include?(parent)
              out << child
            end
            walk_headers(child, out)
          end
        end

        def header_status(element)
          value = element.attributes['status']
          value = nil if value.to_s.strip.empty?
          value && value.to_s
        end

        def first_with_local_name(element, name)
          found = nil
          element.each_element do |child|
            if local_name(child.name) == name
              found = child
              break
            end
            found = first_with_local_name(child, name)
            break if found
          end
          found
        end

        def child_with_local_name(element, name)
          return nil unless element
          element.each_element do |child|
            return child if local_name(child.name) == name
          end
          nil
        end

        def children_with_local_name(element, name)
          out = []
          element.each_element do |child|
            out << child if local_name(child.name) == name
          end
          out
        end

        def local_name(name)
          name.to_s.split(':').last
        end

        def text_of(element)
          return nil unless element
          element.texts.map(&:value).join.strip
        end

        # Byte offsets of header start tags whose direct parent is either
        # record (ListRecords) or ListIdentifiers (ListIdentifiers).
        def header_offsets(xml)
          offsets = []
          stack = []
          index = 0
          while (lt = xml.index('<', index))
            if xml[lt, 4] == '<!--'
              index = skip_past(xml, '-->', lt)
            elsif xml[lt, 9] == '<![CDATA['
              index = skip_past(xml, ']]>', lt)
            elsif xml[lt, 2] == '<?'
              index = skip_past(xml, '?>', lt)
            elsif xml[lt, 2] == '<!'
              index = tag_end(xml, lt) + 1
            else
              gt = tag_end(xml, lt)
              tag = xml[lt..gt]
              name = local_name(tag[1..].to_s.split(/[\s\/>]/).first)
              if tag.start_with?('</')
                stack.pop
              else
                if name == 'header' && %w[record ListIdentifiers].include?(stack.last)
                  offsets << lt
                end
                stack.push(name) unless tag.end_with?('/>')
              end
              index = gt + 1
            end
          end
          offsets
        end

        def skip_past(xml, marker, from)
          position = xml.index(marker, from)
          position ? position + marker.length : xml.length
        end

        def tag_end(xml, start)
          index = start + 1
          quote = nil
          while index < xml.length
            character = xml[index]
            if quote
              quote = nil if character == quote
            elsif character == '"' || character == "'"
              quote = character
            elsif character == '>'
              return index
            end
            index += 1
          end
          xml.length - 1
        end

        def line_column(xml, offset)
          prefix = xml[0...offset]
          line = prefix.count("\n") + 1
          last_newline = prefix.rindex("\n")
          column = last_newline ? offset - last_newline : offset + 1
          [line, column]
        end
      end
    end
  end
end
