module MARC
  # The FieldMap is an Array of DataFields and Controlfields.
  # It also contains a Hash representation
  # of the fields for faster lookups (under certain conditions)
  class FieldMap < Array
    attr_reader :tags
    attr_accessor :clean
    attr_reader :reindex_count

    def initialize
      @tags = {}
      @clean = true
      @reindex_count = 0
    end

    # Rebuild the HashWithChecksumAttribute with the current
    # values of the fields Array
    def reindex
      @tags = {}
      @reindex_count += 1
      each_with_index do |field, i|
        @tags[tag_key(field.tag)] ||= []
        @tags[tag_key(field.tag)] << i
        field.add_tag_observer(self) if field.respond_to?(:add_tag_observer)
      end
      @clean = true
    end

    # Returns an array of all of the tags that appear in the record (not in the order they appear, however).
    def tag_list
      reindex unless @clean
      @tags.keys
    end

    # Called by a field when its tag changes. The index stores positions, and
    # a relabel does not move rows, so the index can be updated in place --
    # even when the Array (and therefore the fixed row order) has been frozen.
    def __marc_field_tag_changed(field, old_tag, new_tag)
      return unless @clean

      key_old = tag_key(old_tag)
      key_new = tag_key(new_tag)
      return if key_old == key_new

      positions = []
      each_with_index do |candidate, index|
        positions << index if candidate.equal?(field)
      end

      positions.each do |position|
        old_indices = @tags[key_old]
        if old_indices
          old_indices.delete(position)
          @tags.delete(key_old) if old_indices.empty?
        end
        @tags[key_new] ||= []
        @tags[key_new] << position
      end
      @tags[key_new]&.sort!
    end

    # Identity-based removal, unlike Array#delete which compares fields by
    # value (DataField#== compares tag and content). A shared original and an
    # equal-content replacement must never be removed or swapped by content
    # equality.
    def delete_identity(field)
      index = index_of_identity(field)
      return nil if index.nil?

      deleted = delete_at(index)
      @clean = false
      deleted
    end

    def index_of_identity(field)
      each_with_index { |candidate, index| return index if candidate.equal?(field) }
      nil
    end

    # Returns an array of fields, in the order they appear, according to their tag.
    # The tags argument can be a string (e.g. '245'), an array (['100','700','800'])
    # or a range (('600'..'699')).

    def each_by_tag(tags)
      reindex unless @clean
      indices = []
      # Get all the indices associated with the tags
      Array(tags).each do |t|
        key = tag_key(t)
        indices.concat @tags[key] if @tags[key]
      end

      # Remove any nils
      indices.compact!
      return [] if indices.empty?

      # Sort it, so we get the fields back in the order they appear in the record
      indices.sort!

      indices.each do |tag|
        yield self[tag]
      end
    end

    # Freeze for immutability, first reindexing if needed.
    # A frozen FieldMap is safe for concurrent access, and also
    # can more easily avoid accidental reindexing on even read-only use.
    def freeze
      reindex unless @clean
      super
    end

    # Duplicated maps start with an unbuilt index; field observer lists still
    # contain the source map, and the new map registers itself on next reindex.
    def initialize_copy(source)
      super
      @tags = {}
      @clean = false
      @reindex_count = 0
    end

    private

    # Index keys are always the string form of a three-character MARC tag.
    # Coercing integers (e.g. 245) keeps integer and string filters equivalent.
    def tag_key(tag)
      tag.to_s
    end

    # Structural mutations invalidate the cached position index. Overriding the
    # common Array mutators means direct manipulation of the FieldMap can never
    # leave tag lookups reporting stale positions.
    def mark_dirty
      @clean = false
    end

    %i[push append << unshift prepend insert concat replace].each do |mutator|
      define_method(mutator) do |*args, &block|
        mark_dirty
        super(*args, &block)
      end
    end

    %i[[]= delete_at delete delete_if keep_if select! reject! sort! reverse!
       rotate! shuffle! compact! flatten! uniq! map! collect! fill slice!].each do |mutator|
      define_method(mutator) do |*args, &block|
        mark_dirty
        super(*args, &block)
      end
    end

    def clear
      mark_dirty
      super
    end

    def pop(*args)
      mark_dirty
      super(*args)
    end

    def shift
      mark_dirty
      super
    end

    public :push, :append, :<<, :unshift, :prepend, :insert, :concat, :replace, :[]=,
           :delete_at, :delete, :delete_if, :keep_if, :select!, :reject!,
           :sort!, :reverse!, :rotate!, :shuffle!, :compact!, :flatten!,
           :uniq!, :map!, :collect!, :fill, :slice!, :clear, :pop, :shift
  end

  # A class that represents an individual MARC record. Every record
  # is made up of a collection of MARC::DataField objects.
  #
  # MARC::Record mixes in Enumerable to enable access to constituent
  # DataFields. For example, to return a list of all subject DataFields:
  #
  #   record.find_all {|field| field.tag =~ /^6../}
  #
  # The accessor 'fields' is also an Array of MARC::DataField objects which
  # the client can modify if neccesary.
  #
  #   record.fields.delete(field)
  #
  # Other accessor attribute: 'leader' for record leader as String
  #
  # == High-performance lookup by tag
  #
  # A frequent use case is looking up fields in a MARC record by tag, such
  # as 'all the 500 fields'.  Certain methods can use a hash keyed by
  # tag name for higher performance lookup by tag.  The hash is lazily
  # created on first access -- there is some cost of creating the hash,
  # testing shows you get a performance advantage to using the hash-based
  # methods if you are doing at least a dozen lookups.
  #
  #     record.fields("500")  # returns an array
  #     record.each_by_tag("500") {|field| ... }
  #     record.fields(['100', '700'])   # can also use an array in both methods
  #     record.each_by_tag( 600..699 )  # or a range
  #
  # == Freezing for thread-safety and high performance
  #
  # MARC::Record is not generally safe for sharing between threads.
  # Even if you think you are just acccessing it read-only,
  # you may accidentally trigger a reindex of the by-tag cache (see above).
  #
  # However, after you are done constructing a Record, you can mark
  # the `fields` array as immutable. This makes a Record safe for sharing
  # between threads for read-only use, and also helps you avoid accidentally
  # triggering a reindex, as accidental reindexes can harm by-tag
  # lookup performance.
  #
  #     record.fields.freeze
  class Record
    include Enumerable

    # the record fields
    # attr_reader :fields

    # the record leader
    attr_accessor :leader

    def initialize
      @fields = FieldMap.new
      # leader is 24 bytes
      @leader = " " * 24
      # leader defaults:
      # http://www.loc.gov/marc/bibliographic/ecbdldrd.html
      @leader[10..11] = "22"
      @leader[20..23] = "4500"
    end

    # Returns true if there are no error messages associated with the record
    def valid?
      errors.none?
    end

    # Returns an array of validation errors for all fields in the record
    def errors
      @fields.flat_map(&:errors)
    end

    # add a field to the record
    #   record.append(MARC::DataField.new( '100', '2', '0', ['a', 'Fred']))

    def append(field)
      @fields.push(field)
      @fields.clean = false
    end

    # alias to append

    def <<(field)
      append(field)
    end

    # each() is here to support iterating and searching since MARC::Record
    # mixes in Enumerable
    #
    # iterating through the fields in a record:
    #   record.each { |f| print f }
    #
    # getting the 245
    #   title = record.find {|f| f.tag == '245'}
    #
    # getting all subjects
    #   subjects = record.find_all {|f| ('600'..'699') === f.tag}

    def each
      @fields.each do |field|
        yield field
      end
    end

    # A more convenient way to iterate over each field with a given tag.
    # The filter argument can be a string, array or range.
    def each_by_tag(filter)
      @fields.each_by_tag(filter) { |tag| yield tag }
    end

    # You can lookup fields using this shorthand:
    #   title = record['245']
    #
    # A numeric tag may be passed as an Integer or a short String; it is
    # normalized to the three-character tag used by the fields.

    def [](tag)
      key = normalize_query_tag(tag)
      find { |f| f.tag == key }
    end

    # Provides a backwards compatible means to access the FieldMap.
    # No argument returns the FieldMap array in entirety.  Providing
    # a string, array or range of tags will return an array of fields
    # in the order they appear in the record.
    def fields(filter = nil)
      unless filter
        # Returning the FieldMap does not invalidate the by-tag index: FieldMap
        # marks itself dirty from every mutating Array operation. Read-only
        # traversal (including preview capture and reconciliation) therefore
        # keeps a warm index for repeated tag queries.
        return @fields
      end
      @fields.reindex unless @fields.clean
      flds = []
      if filter.is_a?(String) && @fields.tags[filter]
        @fields.tags[filter].each do |idx|
          flds << @fields[idx]
        end
      elsif filter.is_a?(Integer) && @fields.tags[normalize_query_tag(filter)]
        @fields.tags[normalize_query_tag(filter)].each do |idx|
          flds << @fields[idx]
        end
      elsif filter.is_a?(Array) || filter.is_a?(Range)
        @fields.each_by_tag(filter) do |tag|
          flds << tag
        end
      elsif filter.is_a?(String) || filter.is_a?(Integer)
        key = normalize_query_tag(filter)
        @fields.each_by_tag([key]) { |tag| flds << tag }
      end
      flds
    end

    # Normalize a query tag to the three-character form stored on fields.
    def normalize_query_tag(tag)
      if tag.is_a?(Integer)
        "%03d" % tag
      elsif tag.is_a?(String) && tag.length < 3 && /^[0-9]+$/ =~ tag
        "%03d" % tag
      else
        tag.to_s
      end
    end

    # Returns an array of all of the tags that appear in the record (not necessarily in the order they appear).
    def tags
      @fields.tag_list
    end

    # Fix the current row order of the record's fields. This freezes the
    # FieldMap array and bakes the by-tag index, but does not freeze the field
    # objects themselves: a shared field that later receives an approved tag
    # correction is still reported under its new tag through this fixed order.
    def freeze_order
      @fields.freeze
      self
    end
    alias freeze_row_order freeze_order

    # Factory method for creating a MARC::Record from MARC21 in
    # transmission format.
    #
    #   record = MARC::Record.new_from_marc(marc21)
    #
    # in cases where you might be working with somewhat flawed
    # MARC data you may want to use the :forgiving parameter which
    # will bypass using field byte offsets and simply look for the
    # end of field byte to figure out the end of fields.
    #
    #  record = MARC::Record.new_from_marc(marc21, :forgiving => true)

    def self.new_from_marc(raw, params = {})
      MARC::Reader.decode(raw, params)
    end

    # Returns a record in MARC21 transmission format (ANSI Z39.2).
    # Really this is just a wrapper around MARC::MARC21::encode
    #
    #   marc = record.to_marc()

    def to_marc
      MARC::Writer.encode(self)
    end

    # Handy method for returning the MARCXML serialization for a
    # MARC::Record object. You'll get back a REXML::Document object.
    # Really this is just a wrapper around MARC::XMLWriter::encode
    #
    #   xml_doc = record.to_xml()
    def to_xml(include_namespace: true)
      MARC::XMLWriter.encode(self, include_namespace: include_namespace)
    end

    # Create the actual XML string (as opposed to #to_xml which, for historic reasons,
    # returns an REXML document)
    # @param [Boolean] fast_but_unsafe Use the fast MARC::UnsafeXMLWriter code
    # @param [Boolean] include_namespace Include namespaces on the <record> tag?
    # @return [String] MARC-XML encoding of the record
    def to_xml_string(fast_but_unsafe: false, include_namespace: true)
      if fast_but_unsafe
        MARC::UnsafeXMLWriter.encode(self, include_namespace: include_namespace)
      else
        MARC::XMLWriter.encode(self, include_namespace: include_namespace).to_s
      end
    end

    # Handy method for returning a hash mapping this records values
    # to the Dublin Core.
    #
    #   dc = record.to_dublin_core()
    #   print dc['title']

    def to_dublin_core
      MARC::DublinCore.map(self)
    end

    # Return a marc-hash version of the record
    def to_marchash
      {"type" => "marc-hash", "version" => [MARCHASH_MAJOR_VERSION, MARCHASH_MINOR_VERSION], "leader" => leader, "fields" => map { |f| f.to_marchash }}
    end

    # Factory method for creating a new MARC::Record from
    # a marchash object
    #
    # record = MARC::Record->new_from_marchash(mh)

    def self.new_from_marchash(mh)
      r = new
      r.leader = mh["leader"]
      mh["fields"].each do |f|
        if f.length == 2
          r << MARC::ControlField.new(f[0], f[1])
        elsif r << MARC::DataField.new(f[0], f[1], f[2], *f[3])
        end
      end
      r
    end

    # Returns a (roundtrippable) hash representation for MARC-in-JSON
    def to_hash
      record_hash = {"leader" => @leader, "fields" => []}
      @fields.each do |field|
        record_hash["fields"] << field.to_hash
      end
      record_hash
    end

    # Return an actual json-encoded string.
    def to_json_string
      MARC::JSONLWriter.encode(self)
    end

    def self.new_from_hash(h)
      r = new
      r.leader = h["leader"]
      h["fields"]&.each do |position|
        position.each_pair do |tag, field|
          if field.is_a?(Hash)
            f = MARC::DataField.new(tag, field["ind1"], field["ind2"])
            field["subfields"].each do |pos|
              pos.each_pair do |code, value|
                f.append MARC::Subfield.new(code, value)
              end
            end
            r << f
          else
            r << MARC::ControlField.new(tag, field)
          end
        end
      end
      r
    end

    # Returns a string version of the record, suitable for printing

    def to_s
      str = "LEADER #{leader}\n"
      each do |field|
        str += field.to_s + "\n"
      end
      str
    end

    # For testing if two records can be considered equal.

    def ==(other)
      to_s == other.to_s
    end

    # Handy for using a record in a regex:
    #   if record =~ /Gravity's Rainbow/ then print "Slothrop" end

    def =~(regex)
      to_s =~ regex
    end
  end
end
