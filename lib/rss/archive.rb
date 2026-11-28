# frozen_string_literal: false
require "stringio"
require "tempfile"

require_relative "parser"
require_relative "atom"

module RSS
  # ArchiveResult is the result of an archiving parse (see
  # RSS::Parser.parse with the +:archive+ option).
  #
  # It keeps the entries of an Atom feed that are still valid in
  # their original order, and describes each rejected entry together
  # with its original position and the reason why it was rejected.
  #
  # Accepted entries are spooled to a temporary file while the feed
  # is being processed, and are delivered one by one via #each once
  # the whole feed has been validated. Nothing is delivered before
  # the entire document has been checked: if the document is not
  # well formed or the feed itself is invalid, RSS::Parser.parse
  # raises an error and no entry is archived at all.
  class ArchiveResult
    include Enumerable

    # A rejected entry: the entry at #position in the original
    # document was sent back for #reason. #id is the entry's
    # atom:id (nil when the entry has none), so that two
    # occurrences of the same id can still be told apart by
    # #position.
    class Rejection
      # The 0-based position of the entry in the original document.
      attr_reader :position
      # The entry's atom:id, or nil.
      attr_reader :id
      # The RSS::Error describing why the entry was rejected.
      attr_reader :reason

      def initialize(position, id, reason)
        @position = position
        @id = id
        @reason = reason
      end

      alias_method :entry_id, :id
    end

    # An accepted entry: the entry at #position in the original
    # document was archived. #id is the entry's atom:id.
    class Acceptance
      # The 0-based position of the entry in the original document.
      attr_reader :position
      # The entry's atom:id, or nil.
      attr_reader :id

      def initialize(position, id)
        @position = position
        @id = id
      end

      alias_method :entry_id, :id
    end

    # Internal reference to a spooled entry.
    EntryRef = Struct.new(:position, :id, :offset, :length) # :nodoc:

    # The RSS::Atom::Feed with feed level metadata. Its entries
    # were detached while parsing; read the archived entries from
    # the result itself.
    attr_reader :feed
    # The accepted entries' ids and original positions, in
    # original order.
    attr_reader :acceptances
    # The rejected entries, in original order.
    attr_reader :rejections

    def initialize(feed, spool, accepted, rejections) # :nodoc:
      @feed = feed
      @spool = spool
      @accepted = accepted
      @acceptances = accepted.map do |ref|
        Acceptance.new(ref.position, ref.id)
      end
      @rejections = rejections
    end

    # Yields each archived RSS::Atom::Feed::Entry in original
    # order. Entries are read back from the temporary spool one at
    # a time; each yielded entry's parent is #feed, so inherited
    # xml:base and xml:lang are available as usual.
    def each
      return to_enum(:each) unless block_given?
      @accepted.each do |ref|
        yield(load_entry(ref))
      end
      self
    end

    # The archived entries in original order.
    def entries
      to_a
    end

    # The number of archived entries.
    def size
      @accepted.size
    end
    alias_method :length, :size

    # Whether no entry was archived.
    def empty?
      @accepted.empty?
    end

    # Releases the temporary spool. The result must not be used
    # afterwards.
    def close
      @spool.close! if @spool and !@spool.closed?
    end

    private
    def load_entry(ref)
      @spool.seek(ref.offset)
      xml = @spool.read(ref.length).force_encoding(Encoding::UTF_8)
      document = "<feed xmlns=\"#{Atom::URI}\">" \
                 "<id>urn:rss-archive:spool</id>" \
                 "<title>rss-archive spool</title>" \
                 "<updated>2000-01-01T00:00:00Z</updated>" \
                 "#{xml}</feed>"
      entry = Parser.parse(document, false).entries.first
      entry.parent = @feed
      entry
    end
  end

  # ArchiveParser implements the archiving read of an Atom feed.
  # Use RSS::Parser.parse with the +:archive+ option instead of
  # using this class directly.
  class ArchiveParser # :nodoc:
    # Extended onto the backend listener. It records the raw XML
    # of each entry as it is parsed, so that accepted entries can
    # be spooled exactly as they were received, and intercepts
    # each entry element as it is closed.
    module EntryInterceptor
      attr_accessor :archive_entry_handler
      attr_reader :archive_entry_xml

      def tag_start(name, attributes)
        if @archive_record_depth
          @archive_record_depth += 1
          record_tag_start(name, attributes)
        elsif atom_entry_start?(name, attributes)
          @archive_record_depth = 1
          @archive_record_buffer = String.new
          record_tag_start(name, attributes, namespace_fixup: true)
        end
        super
      end

      def tag_end(name)
        entry_closed = false
        if @archive_record_depth
          record_tag_end(name)
          @archive_record_depth -= 1
          if @archive_record_depth.zero?
            @archive_record_depth = nil
            @archive_entry_xml = @archive_record_buffer
            @archive_record_buffer = nil
            entry_closed = true
          end
        end
        super
        if entry_closed and @archive_entry_handler
          feed = @last_element
          entry = feed.entries.last
          @archive_entry_handler.call(entry, feed) if entry
        end
      end

      def text(data)
        record_text(data)
        super
      end
      alias_method :cdata, :text
      alias_method :on_chardata, :text
      alias_method :on_cdata, :text

      private
      # Mirrors how ListenerMixin decides whether an entry element
      # of the feed is instantiated (see #check_ns).
      def atom_entry_start?(name, attributes)
        return false unless @last_element.is_a?(Atom::Feed)
        prefix, local = split_name(name)
        return false unless local == "entry"
        ns = @ns_stack.last.dup
        attributes.each do |attribute_name, value|
          if /\Axmlns(?:\z|:)/ =~ attribute_name
            ns[$POSTMATCH] = value
          end
        end
        return true if _ns(ns, prefix) == Atom::URI
        !@ignore_unknown_element and !@do_validate
      end

      def record_tag_start(name, attributes, namespace_fixup: false)
        @archive_record_buffer << "<" << name
        record_namespace_fixup(attributes) if namespace_fixup
        attributes.each do |attribute_name, value|
          @archive_record_buffer << " " << attribute_name << "=\"" <<
            CGI.escapeHTML(value) << "\""
        end
        @archive_record_buffer << ">"
      end

      # Makes the recorded entry self contained by declaring the
      # namespace bindings that were in scope at the entry start.
      def record_namespace_fixup(attributes)
        declared = {}
        attributes.each_key do |attribute_name|
          if attribute_name == "xmlns"
            declared[""] = true
          elsif attribute_name.start_with?("xmlns:")
            declared[attribute_name[6..-1]] = true
          end
        end
        @ns_stack.last.each do |prefix, uri|
          next if prefix == "xml"
          next if declared.include?(prefix)
          if prefix.empty?
            @archive_record_buffer << " xmlns=\"" << CGI.escapeHTML(uri) << "\""
          else
            @archive_record_buffer << " xmlns:" << prefix << "=\"" <<
              CGI.escapeHTML(uri) << "\""
          end
        end
      end

      def record_tag_end(name)
        @archive_record_buffer << "</" << name << ">"
      end

      def record_text(data)
        @archive_record_buffer << CGI.escapeHTML(data) if @archive_record_depth
      end
    end

    Candidate = Struct.new(:position, :id, :has_own_author, :offset, :length)

    class << self
      def parse(rss, ignore_unknown_element=true, parser_class=nil)
        new(ignore_unknown_element, parser_class).parse(rss)
      end
    end

    def initialize(ignore_unknown_element=true, parser_class=nil)
      @ignore_unknown_element = ignore_unknown_element
      @parser_class = parser_class || Parser.default_parser
      @candidates = []
      @rejections = []
      @position = 0
      @spool = nil
    end

    def parse(rss)
      input, close_input = normalize_source(rss)
      begin
        @spool = Tempfile.new(["rss-archive", ".atom"])
        @spool.binmode
        feed = parse_feed(input)
        validate_feed(feed)
        accepted = resolve_entries(feed)
        @spool.flush
        ArchiveResult.new(feed, @spool, accepted, @rejections)
      ensure
        input.close if close_input and input.respond_to?(:close)
      end
    rescue Exception
      @spool.close! if @spool
      raise
    end

    private
    def parse_feed(input)
      parser = @parser_class.new(input)
      listener = parser.listener
      listener.extend(EntryInterceptor)
      listener.archive_entry_handler = lambda do |entry, feed|
        handle_entry(entry, feed, listener.archive_entry_xml)
      end
      # Validation is performed per entry as entries are
      # completed, and for the whole feed once the document has
      # been read, so that a single invalid entry does not abort
      # the parse.
      parser.do_validate = false
      parser.ignore_unknown_element = @ignore_unknown_element
      feed = parser.parse
      unless feed.is_a?(Atom::Feed)
        raise InvalidRSSError.new("archive parsing requires an Atom feed " \
                                  "document, got #{feed.class}")
      end
      feed
    end

    def handle_entry(entry, feed, xml)
      position = @position
      @position += 1
      id = entry.id.content if entry.id
      candidate = Candidate.new(position, id, entry.have_author?(false))
      error = validate_entry(entry)
      if error
        @rejections << ArchiveResult::Rejection.new(position, id, error)
      else
        candidate.offset = @spool.pos
        @spool.write(xml)
        candidate.length = @spool.pos - candidate.offset
        @candidates << candidate
      end
      feed.entries.delete(entry)
      entry.parent = nil
    end

    # Validates an entry with the library's own rules. The author
    # requirement is checked separately once the whole feed has
    # been read, because a feed level author may appear after the
    # last entry, and because rejected entries must not provide
    # authors for the entries that stay.
    def validate_entry(entry)
      prepare_validation(entry)
      without_author_requirement(entry) do
        entry.validate(@ignore_unknown_element)
      end
      nil
    rescue Error => error
      error
    end

    # Validates the feed itself with the library's own rules,
    # except the author requirement: a missing feed level author
    # is not fatal, it only rejects the entries that have no
    # other author source.
    def validate_feed(feed)
      prepare_validation(feed)
      without_author_requirement(feed) do
        feed.validate(@ignore_unknown_element)
      end
    end

    # An entry stays when it has its own (or its source's) author,
    # or when an author is available from the feed or from any
    # entry that stays. Rejected entries never provide authors.
    def resolve_entries(feed)
      author_available = feed.authors.any? {|author| !author.to_s.empty?}
      author_available ||= @candidates.any? {|candidate| candidate.has_own_author}
      accepted = []
      @candidates.each do |candidate|
        if author_available or candidate.has_own_author
          accepted << ArchiveResult::EntryRef.new(candidate.position,
                                                  candidate.id,
                                                  candidate.offset,
                                                  candidate.length)
        else
          @rejections <<
            ArchiveResult::Rejection.new(candidate.position,
                                         candidate.id,
                                         MissingTagError.new("author", "entry"))
        end
      end
      @rejections.sort_by!(&:position)
      accepted
    end

    def prepare_validation(element)
      element.do_validate = true
      element.__send__(:children).each do |child|
        prepare_validation(child)
      end
    end

    def without_author_requirement(element)
      singleton = class << element; self; end
      singleton.__send__(:define_method, :have_author?) {|*| true}
      begin
        yield
      ensure
        singleton.__send__(:remove_method, :have_author?)
      end
    end

    # Returns an IO like object to read the document from, and
    # whether this object must be closed after parsing. The input
    # is only read forward.
    def normalize_source(rss)
      return [rss, false] if rss.respond_to?(:read)
      return [StringIO.new(rss), true] if rss.is_a?(String) and /</ =~ rss
      if rss.is_a?(String) and File.readable?(rss)
        return [File.open(rss), true]
      end
      uri = to_uri(rss)
      if uri and uri.respond_to?(:open)
        [uri.open, true]
      else
        [StringIO.new(rss.to_s), true]
      end
    end

    def to_uri(rss)
      return rss if rss.is_a?(::URI::Generic)
      ::URI.parse(rss)
    rescue ::URI::Error, TypeError
      nil
    end
  end
end
