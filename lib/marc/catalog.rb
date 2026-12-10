require "json"
require "digest"
require "set"

require_relative "constants"
require_relative "exception"
require_relative "subfield"
require_relative "record"
require_relative "datafield"
require_relative "controlfield"
require_relative "reader"
require_relative "writer"
require_relative "xmlwriter"
require_relative "unsafe_xmlwriter"
require_relative "xmlreader"
require_relative "dublincore"
require_relative "xml_parsers"
require_relative "jsonl_reader"
require_relative "jsonl_writer"

module MARC
  # Physical provenance for a field occurrence: where the field came from in
  # the source catalog (file, volume/record and row position). Source values
  # travel with catalog JSON round-trips and are re-attached when a MARC file
  # is read back, so a field can always be traced to its physical source.
  class Source
    attr_reader :path, :volume_id, :volume_name, :record_index, :field_index,
                :offset, :length, :kind, :replaced_uid

    def initialize(path: nil, volume_id: nil, volume_name: nil, record_index: nil,
                   field_index: nil, offset: nil, length: nil, kind: "marc-field",
                   replaced_uid: nil)
      @path = path
      @volume_id = volume_id.to_s unless volume_id.nil?
      @volume_name = volume_name
      @record_index = record_index
      @field_index = field_index
      @offset = offset
      @length = length
      @kind = kind
      @replaced_uid = replaced_uid
    end

    def self.coerce(value)
      return nil if value.nil?
      return value if value.is_a?(Source)
      return from_h(value) if value.is_a?(Hash)
      new(path: value.to_s)
    end

    def self.from_h(hash)
      hash = hash.each_with_object({}) { |(key, value), out| out[key.to_s] = value }
      new(
        path: hash["path"],
        volume_id: hash["volume_id"] || hash["volume"],
        volume_name: hash["volume_name"],
        record_index: hash["record_index"] || hash["record"],
        field_index: hash["field_index"] || hash["position"],
        offset: hash["offset"],
        length: hash["length"],
        kind: hash["kind"] || "marc-field",
        replaced_uid: hash["replaced_uid"]
      )
    end

    def to_h
      {
        "path" => @path,
        "volume_id" => @volume_id,
        "volume_name" => @volume_name,
        "record_index" => @record_index,
        "field_index" => @field_index,
        "offset" => @offset,
        "length" => @length,
        "kind" => @kind,
        "replaced_uid" => @replaced_uid
      }.compact
    end

    def ==(other)
      other.is_a?(Source) && to_h == other.to_h
    end
    alias eql? ==

    def hash
      to_h.hash
    end

    def to_s
      [@path, @volume_id, @record_index, @field_index].compact.join(":")
    end

    # Resolve the physical source of one catalog occurrence. Catalog coordinates
    # (file, volume, record/row) are authoritative for the occurrence; explicit
    # field provenance contributes descriptive metadata such as a replacement
    # marker. This keeps a shared original's Jia and Yi occurrences distinct
    # even though the same field object carries one identity-level source.
    def self.for_occurrence(location, explicit)
      explicit_source = Source.coerce(explicit)
      return location unless explicit_source

      new(
        path: location.path || explicit_source.path,
        volume_id: location.volume_id || explicit_source.volume_id,
        volume_name: location.volume_name || explicit_source.volume_name,
        record_index: location.record_index.nil? ? explicit_source.record_index : location.record_index,
        field_index: location.field_index.nil? ? explicit_source.field_index : location.field_index,
        offset: explicit_source.offset || location.offset,
        length: explicit_source.length || location.length,
        kind: explicit_source.kind || location.kind,
        replaced_uid: explicit_source.replaced_uid
      )
    end

    def inspect
      "#<MARC::Source #{to_s} kind=#{@kind}>"
    end
  end

  # Immutable, content-addressed snapshot of one field's state. The tag,
  # indicators and subfield values are the versioned content that the
  # FieldStore deduplicates and reference-counts.
  class FieldContent
    attr_reader :type, :tag, :ind1, :ind2, :subfields, :value

    def initialize(type:, tag:, ind1: nil, ind2: nil, subfields: [], value: nil)
      @type = type.to_s
      @tag = tag
      @ind1 = ind1
      @ind2 = ind2
      @subfields = subfields.map { |code, val| [code.to_s, val] }
      @value = value
    end

    def self.from_field(field)
      case field
      when MARC::DataField
        new(
          type: "data",
          tag: field.tag,
          ind1: field.indicator1,
          ind2: field.indicator2,
          subfields: field.subfields.map { |subfield| [subfield.code, subfield.value] }
        )
      when MARC::ControlField
        new(type: "control", tag: field.tag, value: field.value)
      else
        raise ArgumentError, "cannot store content for #{field.class}"
      end
    end

    def canonical
      if @type == "control"
        JSON.generate(["C", @tag, @value])
      else
        JSON.generate(["D", @tag, @ind1, @ind2, @subfields])
      end
    end

    def digest
      Digest::SHA256.hexdigest(canonical)
    end

    def key
      "sha256:#{digest}"
    end

    def bytesize
      canonical.bytesize
    end

    # Rebuild a live MARC field object from this immutable content copy.
    def to_field
      if @type == "control"
        MARC::ControlField.new(@tag, @value)
      else
        field = MARC::DataField.new(@tag, @ind1 || " ", @ind2 || " ")
        @subfields.each do |code, val|
          field.append(MARC::Subfield.new(code, val))
        end
        field
      end
    end

    def to_h
      if @type == "control"
        { "type" => "control", "tag" => @tag, "value" => @value }
      else
        {
          "type" => "data",
          "tag" => @tag,
          "ind1" => @ind1,
          "ind2" => @ind2,
          "subfields" => @subfields.map { |code, val| [code, val] }
        }
      end
    end

    def self.from_h(hash)
      hash = hash.each_with_object({}) { |(key, value), out| out[key.to_s] = value }
      if hash["type"] == "control"
        new(type: "control", tag: hash["tag"], value: hash["value"])
      else
        new(
          type: "data",
          tag: hash["tag"],
          ind1: hash["ind1"],
          ind2: hash["ind2"],
          subfields: Array(hash["subfields"])
        )
      end
    end
  end

  # Resident storage for field content. Each distinct field state occupies
  # exactly one Entry regardless of how many live volumes or active previews
  # reference it. Owners (the live Catalog and each open Preview) pin the keys
  # their versions need; when the last owner releases a key the unique entry
  # is reclaimed.
  class FieldStore
    class Entry
      attr_reader :key, :state, :digest, :bytes
      attr_accessor :refcount

      def initialize(key, state)
        @key = key
        @state = state
        @digest = state.digest
        @bytes = state.bytesize
        @refcount = 0
      end

      def to_h
        {
          "key" => @key,
          "digest" => @digest,
          "refcount" => @refcount,
          "bytes" => @bytes,
          "state" => @state.to_h
        }
      end
    end

    def initialize
      @entries = {}
      @owner_keys = {}
    end

    def entry(key)
      @entries[key]
    end

    def key_for(field)
      FieldContent.from_field(field).key
    end

    # Pin the content of +field+ (or a FieldContent) for +owner+. Repeated
    # acquisition by the same owner is idempotent.
    def acquire(field_or_content, owner)
      state = field_or_content.is_a?(FieldContent) ? field_or_content : FieldContent.from_field(field_or_content)
      key = state.key
      @entries[key] ||= Entry.new(key, state)
      owner_set = (@owner_keys[owner] ||= Set.new)
      if owner_set.add?(key)
        @entries[key].refcount += 1
      end
      key
    end

    # Release one pinned key for an owner.
    def release(owner, key)
      owner_set = @owner_keys[owner]
      return unless owner_set&.delete?(key)

      decrement(key)
    end

    # Release every content version pinned by an owner (used when a preview
    # closes or a catalog reconciles away a version).
    def release_owner(owner)
      keys = @owner_keys.delete(owner)
      keys&.each { |key| decrement(key) }
    end

    def owner_keys(owner)
      @owner_keys[owner]&.to_a || []
    end

    def refcount(key)
      @entries[key]&.refcount || 0
    end

    # Number of distinct content copies currently resident.
    def size
      @entries.size
    end
    alias count size
    alias alive_count size

    def keys
      @entries.keys
    end

    def entries
      @entries.values
    end
    alias alive_entries entries
    alias alive entries

    # Plain-data inspection records for probes and diagnostics.
    def contents
      @entries.values.map(&:to_h)
    end
    alias inventory contents
    alias alive_contents_list contents

    def alive_states
      @entries.values.map(&:state)
    end

    def stats
      {
        copies: @entries.size,
        pinned_references: @owner_keys.sum { |_owner, keys| keys.size },
        bytes: @entries.values.sum(&:bytes)
      }
    end

    # Remove any entry whose pin count has already reached zero.
    def gc!
      @entries.delete_if { |_key, entry| entry.refcount <= 0 }
      self
    end

    # Verify that entry refcounts exactly match the owner pin sets and that no
    # orphaned or over-counted content remains.
    def check!
      expected = Hash.new(0)
      @owner_keys.each_value do |keys|
        keys.each { |key| expected[key] += 1 }
      end
      @entries.each do |key, entry|
        unless entry.refcount == expected[key]
          raise MARC::Exception,
                "store refcount mismatch for #{key}: entry=#{entry.refcount} owners=#{expected[key]}"
        end
      end
      expected.each_key do |key|
        raise MARC::Exception, "pinned key #{key} has no resident entry" unless @entries.key?(key)
      end
      true
    end

    private

    def decrement(key)
      entry = @entries[key]
      return unless entry

      entry.refcount -= 1
      @entries.delete(key) if entry.refcount <= 0
    end
  end

  # A tag correction that can be proposed and later approved, or applied
  # immediately through Catalog#correct_tag. Applying the correction mutates
  # the one shared original field identity; independent fields carrying the
  # same old tag are never touched.
  class TagCorrection
    attr_reader :field, :old_tag, :new_tag, :status

    def initialize(field, new_tag, old_tag: field.tag, applied: false)
      @field = field
      @old_tag = old_tag
      @new_tag = new_tag
      @status = applied ? :applied : :proposed
    end

    def proposed?
      @status == :proposed
    end

    def applied?
      @status == :applied
    end

    def approved?
      @status == :approved || @status == :applied
    end

    def approve!
      raise MARC::Exception, "tag correction already applied" if applied?

      @field.tag = @new_tag
      @status = :applied
    end
    alias apply! approve!

    def to_h
      {
        "field_uid" => @field.uid,
        "old_tag" => @old_tag,
        "new_tag" => @new_tag,
        "status" => @status.to_s
      }
    end
  end

  # A fixed-order, point-in-time read model of a Catalog. A preview captures
  # every field occurrence in catalog order and pins the exact content versions
  # it needs in the FieldStore; later edits to the live catalog (relabels,
  # removals, equal-content replacements) never change what the preview reads.
  class Preview
    include Enumerable

    # One captured field occurrence with its order, lineage uid, pinned content
    # key and physical source at capture time.
    Occurrence = Struct.new(
      :number, :volume, :volume_index, :position, :origin_uid,
      :key, :source, :tag, :kind, keyword_init: true
    ) do
      def physical_source
        source
      end
    end

    # One page of a paged preview traversal.
    Page = Struct.new(
      :number, :fields, :offset, :page_size, :total, :total_pages, keyword_init: true
    ) do
      include Enumerable

      def each(&block)
        fields.each(&block)
      end

      def size
        fields.size
      end
      alias length size
    end

    # Stateful page cursor, matching an editor flipping through a preview.
    class Pager
      def initialize(preview, page_size)
        @preview = preview
        @page_size = page_size.to_i
        raise ArgumentError, "page_size must be positive" if @page_size <= 0

        @cursor = 0
        @page_number = 0
      end

      attr_reader :preview, :page_size, :cursor, :page_number

      def total
        @preview.occurrences.size
      end

      def page_count
        return 0 if total.zero?

        (total + @page_size - 1) / @page_size
      end

      def finished?
        @cursor >= total
      end

      def progress
        total.zero? ? 1.0 : (@cursor.to_f / total)
      end

      def next_page
        return nil if finished?

        slice = @preview.occurrences[@cursor, @page_size]
        offset = @cursor
        @cursor += slice.size
        @page_number += 1

        Page.new(
          number: @page_number,
          fields: slice.map { |occurrence| @preview.materialize(occurrence) },
          offset: offset,
          page_size: @page_size,
          total: total,
          total_pages: page_count
        )
      end

      def each_page
        return enum_for(:each_page) unless block_given?

        while (page = next_page)
          yield page
        end
      end

      def page(number)
        start = (number - 1) * @page_size
        slice = @preview.occurrences[start, @page_size]
        return nil if slice.nil? || slice.empty?

        Page.new(
          number: number,
          fields: slice.map { |occurrence| @preview.materialize(occurrence) },
          offset: start,
          page_size: @page_size,
          total: total,
          total_pages: page_count
        )
      end

      def rewind!
        @cursor = 0
        @page_number = 0
      end
    end

    attr_reader :id, :catalog, :occurrences, :created_at

    def initialize(catalog)
      @catalog = catalog
      @id = "preview-#{catalog.next_preview_sequence}"
      @created_at = Time.now
      @occurrences = []
      @materialized = {}
      @closed = false

      catalog.each_volume_with_index do |volume, volume_index|
        volume_id = catalog.volume_id(volume)
        volume_name = catalog.volume_name(volume)

        volume.each_with_index do |field, position|
          key = catalog.store.acquire(field, self)
          source = catalog.occurrence_source(volume, volume_index, field, position)

          @occurrences << Occurrence.new(
            number: @occurrences.size,
            volume: volume,
            volume_index: volume_index,
            position: position,
            origin_uid: field.uid,
            key: key,
            source: source,
            tag: field.tag,
            kind: field.is_a?(MARC::ControlField) ? "control" : "data"
          )
        end
      end
    end

    def closed?
      @closed
    end

    # Release this preview's pins on content unique to its version. The last
    # owner of a version causes its resident entries to be reclaimed.
    def close
      return if @closed

      @catalog.store.release_owner(self)
      @closed = true
      @catalog.deregister_preview(self)
      nil
    end
    alias dispose close
    alias close! close

    # Materialize (and cache) the MARC field view for one captured occurrence.
    def materialize(occurrence)
      @materialized[occurrence] ||= begin
        entry = @catalog.store.entry(occurrence.key)
        field = entry ? entry.state.to_field : MARC::DataField.new(occurrence.tag, " ", " ")
        field.uid = occurrence.origin_uid
        field.source = occurrence.source
        field
      end
    end

    def each(&block)
      return enum_for(:each) unless block_given?

      occurrences.each do |occurrence|
        yield materialize(occurrence)
      end
    end

    # All captured fields in original catalog order.
    def fields
      occurrences.map { |occurrence| materialize(occurrence) }
    end

    def field_at(index)
      occurrence = occurrences[index]
      occurrence && materialize(occurrence)
    end

    def size
      occurrences.size
    end
    alias length size

    # Snapshot records grouped by the volume they were captured from, preserving
    # each volume's original row order.
    def records
      grouped = {}
      occurrences.each { |occurrence| (grouped[occurrence.volume] ||= []) << occurrence }

      grouped.map do |volume, occs|
        record = MARC::Record.new
        record.leader = volume.leader if volume.respond_to?(:leader)
        occs.each { |occurrence| record.append(materialize(occurrence)) }
        record
      end
    end

    def each_record(&block)
      return enum_for(:each_record) unless block_given?

      records.each { |record| yield record }
    end

    def pager(page_size: 50)
      Pager.new(self, page_size)
    end

    def each_page(page_size: 50, &block)
      pager(page_size: page_size).each_page(&block)
    end

    def page(number, page_size: 50)
      pager(page_size: page_size).page(number)
    end

    def occurrence_for(field)
      occurrences.find { |occurrence| materialize(occurrence).equal?(field) }
    end

    def source_for(field)
      occurrence = occurrence_for(field)
      occurrence && occurrence.source
    end

    def sources
      occurrences.map(&:source)
    end

    def content_keys
      occurrences.map(&:key).uniq
    end

    def inspect
      "#<MARC::Preview #{@id} fields=#{size} closed=#{@closed}>"
    end
  end

  # A named volume (one catalog/record) that can participate in a Catalog.
  # Plain MARC::Record instances are accepted as volumes too; this subclass
  # adds the 甲/乙 style identity used by the catalog workflow.
  class Volume < Record
    attr_accessor :volume_id, :volume_name

    def initialize(id: nil, name: nil)
      super()
      @volume_id = id.nil? ? nil : id.to_s
      @volume_name = name
    end
  end

  # The live working catalog: an ordered set of volumes (MARC records), a
  # shared FieldStore and any number of retained Preview versions. Edits made
  # through this class are identity-based, keep by-tag indexes consistent and
  # reconcile store pins; previews remain isolated snapshots.
  class Catalog
    @@uid_sequence = 0

    def self.next_uid
      @@uid_sequence += 1
      format("marc-field-%06d", @@uid_sequence)
    end

    attr_reader :store, :volumes, :previews, :name, :path

    def initialize(volumes = [], store: nil, name: nil, path: nil)
      @store = store || FieldStore.new
      @volumes = []
      @volume_meta = {}
      @previews = []
      @preview_sequence = 0
      @name = name
      @path = path

      Array(volumes).each { |volume| add_volume(volume) }
      reconcile!
    end

    def next_preview_sequence
      @preview_sequence += 1
    end

    # Add a volume (MARC::Record or MARC::Volume) to the live catalog.
    def add_volume(volume, id: nil, name: nil, source: nil)
      volume_index = @volumes.size
      @volumes << volume

      resolved_id = if id
        id.to_s
      elsif volume.respond_to?(:volume_id) && !volume.volume_id.nil?
        volume.volume_id.to_s
      else
        volume_index.to_s
      end
      resolved_name = name || (volume.respond_to?(:volume_name) ? volume.volume_name : nil)

      @volume_meta[volume] = {
        id: resolved_id,
        name: resolved_name,
        source: Source.coerce(source)
      }
      annotate_volume(volume, volume_index, resolved_id, resolved_name)
      reconcile!
      volume
    end

    def volume_at(index)
      @volumes[index]
    end

    def volume_by_id(id)
      @volumes.find { |volume| volume_id(volume) == id.to_s }
    end
    alias volume volume_by_id

    def volume_id(volume)
      meta = @volume_meta[volume]
      return meta[:id] if meta

      index = @volumes.index(volume)
      index&.to_s
    end

    def volume_name(volume)
      @volume_meta[volume]&.dig(:name)
    end

    def volume_source(volume)
      @volume_meta[volume]&.dig(:source)
    end

    def each_volume(&block)
      @volumes.each(&block)
    end

    def each_volume_with_index(&block)
      @volumes.each_with_index(&block)
    end

    # Iterate every live field with its location descriptor.
    def each_field
      return enum_for(:each_field) unless block_given?

      @volumes.each_with_index do |volume, volume_index|
        volume.each_with_index do |field, field_index|
          yield field, {
            volume: volume,
            volume_index: volume_index,
            field_index: field_index,
            volume_id: volume_id(volume)
          }
        end
      end
    end

    def all_fields
      result = []
      each_field { |field, _location| result << field }
      result
    end

    # Catalog-wide tag lookup in volume and row order.
    def fields_for_tag(tag)
      key = tag.to_s
      result = []
      @volumes.each { |volume| volume.each_by_tag([key]) { |field| result << field } }
      result
    end

    def each_by_tag(tag, &block)
      @volumes.each { |volume| volume.each_by_tag(tag, &block) }
    end
    alias find_by_tag fields_for_tag
    alias query_by_tag fields_for_tag
    alias tagged_fields fields_for_tag
    alias lookup_tag fields_for_tag

    def find_field(uid)
      each_field do |field, _location|
        return field if field.uid == uid
      end
      nil
    end

    def field_source(field)
      Source.coerce(field.source) || derive_source(field)
    end
    alias physical_source field_source
    alias source_for field_source

    # Physical source of a specific (volume, row) occurrence. Coordinates come
    # from the catalog traversal so a field shared by several volumes reports the
    # correct source at every occurrence.
    def occurrence_source(volume, volume_index, field, field_index)
      location = Source.new(
        path: @path,
        volume_id: volume_id(volume),
        volume_name: volume_name(volume),
        record_index: volume_index,
        field_index: field_index,
        kind: "marc-field"
      )
      Source.for_occurrence(location, field.source)
    end

    def derive_source(field)
      each_field do |candidate, location|
        next unless candidate.equal?(field)

        return Source.new(
          path: @path,
          volume_id: location[:volume_id],
          record_index: location[:volume_index],
          field_index: location[:field_index],
          kind: "marc-field"
        )
      end
      nil
    end

    def assign_uid(field)
      field.uid ||= Catalog.next_uid
    end

    # Add a new field to a volume as a distinct original identity.
    def add_field(volume, field, source: nil)
      assign_uid(field)
      field.source = Source.coerce(source) if source
      volume.append(field)

      position = volume.fields.index_of_identity(field)
      field.source ||= Source.new(
        path: @path,
        volume_id: volume_id(volume),
        record_index: @volumes.index(volume),
        field_index: position,
        kind: "marc-field"
      )
      reconcile!
      field
    end

    # Remove one specific field reference from one volume by object identity.
    # A shared field remains in every other volume that still references it.
    def remove_field(volume, field)
      removed = volume.fields.delete_identity(field)
      raise ArgumentError, "field is not referenced by this volume" if removed.nil?

      reconcile!
      removed
    end

    # Replace one field in place with a new, independent field (often carrying
    # identical content). The replacement gets its own uid and physical source
    # so it can never be conflated with the removed original.
    def replace_field(volume, old_field, new_field, source: nil)
      index = volume.fields.index_of_identity(old_field)
      raise ArgumentError, "old field is not referenced by this volume" if index.nil?

      assign_uid(new_field)
      volume.fields[index] = new_field
      new_field.source = Source.coerce(source) || Source.new(
        path: @path,
        volume_id: volume_id(volume),
        record_index: @volumes.index(volume),
        field_index: index,
        kind: "replacement",
        replaced_uid: old_field.uid
      )
      reconcile!
      new_field
    end

    # Move a field reference to a new row position without changing identity.
    def move_field(volume, field, new_position)
      map = volume.fields
      current = map.index_of_identity(field)
      raise ArgumentError, "field is not referenced by this volume" if current.nil?

      map.delete_at(current)
      map.insert(new_position, field)
      map
    end

    # Replace the complete ordered row list of a volume using field identities.
    def reorder_fields(volume, ordered_fields)
      volume.fields.replace(Array(ordered_fields))
      volume.fields.reindex
      reconcile!
      volume
    end

    # Apply the approved tag correction to the one shared original field. The
    # FieldMap observers propagate the new tag to every live volume and frozen
    # order view that references the field.
    def correct_tag(field, new_tag)
      old_tag = field.tag
      field.tag = new_tag
      correction = TagCorrection.new(field, new_tag, old_tag: old_tag, applied: true)
      reconcile!
      correction
    end
    alias retag correct_tag
    alias change_tag correct_tag
    alias relabel correct_tag

    def propose_tag_change(field, new_tag)
      TagCorrection.new(field, new_tag)
    end

    def approve_tag_change(correction)
      correction.approve!
      reconcile!
      correction
    end

    # Retain a new isolated publish preview of the current catalog state.
    def preview
      preview = Preview.new(self)
      @previews << preview
      preview
    end
    alias create_preview preview
    alias snapshot preview
    alias new_preview preview

    # Run a block with a preview and always release it afterwards.
    def with_preview
      preview = preview
      begin
        yield preview
      ensure
        preview.close unless preview.closed?
      end
    end

    def close_preview(preview)
      preview.close
    end

    def deregister_preview(preview)
      @previews.delete(preview)
    end

    def active_previews
      @previews.reject(&:closed?)
    end
    alias open_previews active_previews

    # Reconcile the live catalog owner's content pins with the fields currently
    # present. New states acquire resident copies; states no longer used by the
    # live catalog are released for this owner (but survive while a preview pins
    # them).
    def reconcile!
      desired = Set.new
      each_field do |field, _location|
        desired << @store.acquire(field, self)
      end

      current = Set.new(@store.owner_keys(self))
      (current - desired).each { |key| @store.release(self, key) }
      @store.check! if ENV["MARC_CATALOG_CHECK_STORE"]
      self
    end

    def verify_store!
      @store.check!
    end

    def alive_contents
      @store.alive_states.map(&:to_h)
    end

    def store_report
      @store.contents
    end

    # ---- Catalog serialization with provenance ----

    def to_h
      {
        "format" => "marc-catalog",
        "format_version" => 1,
        "name" => @name,
        "path" => @path,
        "volumes" => @volumes.each_with_index.map { |volume, index| serialize_volume(volume, index) }
      }
    end

    def to_json_string(*args)
      JSON.pretty_generate(to_h, *args)
    end

    def save_json(path)
      File.write(path, to_json_string)
      path
    end
    alias write_catalog save_json
    alias dump_json save_json

    def write(path)
      if path.to_s.end_with?(".json")
        save_json(path)
      else
        write_marc(path)
      end
    end

    def write_marc(path)
      MARC::Writer.new(path) do |writer|
        @volumes.each { |volume| writer.write(volume) }
      end
      path
    end

    def self.from_h(hash)
      catalog = new(name: hash["name"], path: hash["path"])
      Array(hash["volumes"]).each do |volume_hash|
        volume = Volume.new(id: volume_hash["id"], name: volume_hash["name"])
        volume.leader = volume_hash["leader"] if volume_hash["leader"]

        Array(volume_hash["fields"]).each do |field_hash|
          field = deserialize_field(field_hash)
          field.uid = field_hash["uid"] if field_hash["uid"]
          field.source = Source.from_h(field_hash["source"]) if field_hash["source"]
          volume.append(field)
        end

        volume_source = volume_hash["source"] ? Source.from_h(volume_hash["source"]) : nil
        catalog.add_volume(
          volume,
          id: volume_hash["id"],
          name: volume_hash["name"],
          source: volume_source
        )
      end
      catalog.reconcile!
      catalog
    end

    def self.load_json(path)
      from_h(JSON.parse(File.read(path)))
    end

    class << self
      alias_method :read_catalog, :load_json
      alias_method :from_json, :load_json
    end

    # Open a catalog file: JSON catalog bundles carry provenance; any other
    # path is read as MARC21 binary and its fields are annotated with physical
    # source positions.
    def self.open(path)
      if path.to_s.end_with?(".json")
        load_json(path)
      else
        from_marc(path)
      end
    end

    class << self
      alias_method :load, :open
      alias_method :read, :open
    end

    def self.from_marc(path, name: nil)
      catalog = new(name: name || File.basename(path), path: path)
      reader = MARC::Reader.new(path)
      reader.each_with_index do |record, index|
        volume = Volume.new(id: index.to_s, name: "record-#{index}")
        volume.leader = record.leader
        record.fields.each { |field| volume.append(field) }
        catalog.add_volume(
          volume,
          id: index.to_s,
          name: "record-#{index}",
          source: Source.new(path: path, volume_id: index.to_s, record_index: index, kind: "marc21")
        )
      end
      catalog.reconcile!
      catalog
    end

    def inspect
      "#<MARC::Catalog volumes=#{@volumes.size} fields=#{all_fields.size} previews=#{@previews.size} store=#{@store.size}>"
    end

    private

    def annotate_volume(volume, volume_index, resolved_id, resolved_name)
      volume.fields.each_with_index do |field, field_index|
        field.uid ||= Catalog.next_uid
        next if field.source

        field.source = Source.new(
          path: @path,
          volume_id: resolved_id,
          volume_name: resolved_name,
          record_index: volume_index,
          field_index: field_index,
          kind: "marc-field"
        )
      end
    end

    def serialize_volume(volume, index)
      meta = @volume_meta[volume] || {}
      {
        "id" => meta[:id] || index.to_s,
        "name" => meta[:name],
        "source" => meta[:source]&.to_h,
        "leader" => volume.leader,
        "fields" => volume.each_with_index.map do |field, field_index|
          serialize_field(field, occurrence_source(volume, index, field, field_index))
        end
      }.compact
    end

    def serialize_field(field, source = field.source)
      data = {
        "uid" => field.uid,
        "source" => source ? Source.coerce(source).to_h : nil
      }

      if field.is_a?(MARC::DataField)
        data.merge(
          "kind" => "data",
          "tag" => field.tag,
          "ind1" => field.indicator1,
          "ind2" => field.indicator2,
          "subfields" => field.subfields.map { |subfield| [subfield.code, subfield.value] }
        )
      else
        data.merge("kind" => "control", "tag" => field.tag, "value" => field.value)
      end
    end

    def self.deserialize_field(hash)
      hash = hash.each_with_object({}) { |(key, value), out| out[key.to_s] = value }
      if hash["kind"] == "control"
        MARC::ControlField.new(hash["tag"], hash["value"] || "")
      else
        field = MARC::DataField.new(hash["tag"], hash["ind1"] || " ", hash["ind2"] || " ")
        Array(hash["subfields"]).each do |code, value|
          field.append(MARC::Subfield.new(code, value))
        end
        field
      end
    end
  end

  # Ergonomic aliases for the catalog workflow vocabulary.
  CatalogSession = Catalog
  Snapshot = Preview
  PreviewSnapshot = Preview
  PreviewPager = Preview::Pager
  PreviewPage = Preview::Page
  FieldOccurrence = Preview::Occurrence
  ContentStore = FieldStore
  Store = FieldStore
  Provenance = Source
  Origin = Source

  class Catalog
    Preview = ::MARC::Preview
    Pager = ::MARC::Preview::Pager
    Page = ::MARC::Preview::Page
    Occurrence = ::MARC::Preview::Occurrence
    Store = ::MARC::FieldStore
    Content = ::MARC::FieldContent
    Source = ::MARC::Source
    Correction = ::MARC::TagCorrection
    Volume = ::MARC::Volume
  end
end
