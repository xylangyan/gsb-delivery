# frozen_string_literal: true

module Errata
  # Byte-level view of one MARC21 (ISO 2709) record. Everything is parsed from
  # raw bytes with binary encoding so multi-byte UTF-8 values never disturb the
  # directory arithmetic. The record is only ever rebuilt field by field in its
  # original order; field order, indicators and untouched subfields are kept
  # byte-for-byte.
  class RawRecord
    class Field
      attr_reader :tag, :dir_index, :start, :length

      def initialize(tag, dir_index, start, length)
        @tag = tag
        @dir_index = dir_index
        @start = start
        @length = length
      end

      def stop
        @start + @length
      end

      def control?
        MARC::ControlField.control_tag?(@tag)
      end
    end

    class SubfieldLocation
      attr_reader :field, :code, :occurrence, :value_start, :value_stop

      def initialize(field, code, occurrence, value_start, value_stop)
        @field = field
        @code = code
        @occurrence = occurrence
        @value_start = value_start
        @value_stop = value_stop
      end

      def original_bytes(raw)
        raw.byteslice(@value_start, @value_stop - @value_start).dup
      end
    end

    attr_reader :raw, :leader, :base_address, :fields, :record_length
    attr_accessor :tape_offset

    def initialize(raw)
      @raw = raw.dup.force_encoding(Encoding::BINARY)
      parse
    end

    def size
      @raw.bytesize
    end

    def record_end
      (tape_offset || 0) + size - 1
    end

    def absolute_field_start(field)
      (tape_offset || 0) + field.start
    end

    def absolute_field_end(field)
      absolute_field_start(field) + field.length - 1
    end

    # 1-based occurrence of a tag within the record.
    def field_at(tag, occurrence)
      matches = @fields.select { |f| f.tag == tag }
      matches.fetch(occurrence - 1) do
        raise TargetError, "field #{tag} occurrence #{occurrence} not found"
      end
    end

    # Locate the nth subfield (1-based) of the given code inside a field.
    def subfield(field, code, occurrence = 1)
      raise TargetError, "cannot index subfields of control field #{field.tag}" if field.control?

      pos = field.start + 2 # skip the two indicator bytes
      seen = 0
      while pos < field.stop - 1 # last byte is END_OF_FIELD
        delimiter = @raw.getbyte(pos)
        raise TargetError, "malformed field #{field.tag}" unless delimiter == 0x1F

        sf_code = @raw.byteslice(pos + 1, 1)
        value_start = pos + 2
        value_stop = scan_value_end(value_start, field.stop - 1)
        if sf_code == code
          seen += 1
          return SubfieldLocation.new(field, code, seen, value_start, value_stop) if seen == occurrence
        end
        pos = value_stop
      end
      raise TargetError, "subfield $#{code} occurrence #{occurrence} not found in #{field.tag}"
    end

    # Rebuild the record with the given value replacements applied.
    #
    # replacements:    Hash mapping SubfieldLocation -> new UTF-8 value string.
    # pinned_starts:   Set of absolute byte positions that must remain field
    #                  starts.
    # pinned_ends:     Set of absolute byte positions that must remain the end
    #                  (last byte) of a directory range, or the record end.
    #
    # Returns a new RawRecord. Raises SlotOverflow when a real MARC21 slot
    # cannot hold the new number, and InfeasibleLayout when an anchor moves or
    # the record length changes. Slots are never zeroed.
    def rebuild(replacements, pinned_starts, pinned_ends)
      new_data = +"".b
      directory = +"".b
      offset = 0
      new_lengths = []

      @fields.each do |field|
        field_bytes = rebuilt_field_bytes(field, replacements)
        length = field_bytes.bytesize
        raise SlotOverflow, "field #{field.tag} length #{length} exceeds the 4-digit directory slot" if
          length > 9999

        directory << field.tag.b << format4(length) << format5(offset)
        new_data << field_bytes
        new_lengths << length
        offset += length
      end

      base = MARC::LEADER_LENGTH + directory.bytesize + 1
      raise SlotOverflow, "base address #{base} exceeds the 5-digit leader slot" if base > 99999

      built = @leader.dup << directory << MARC::END_OF_FIELD << new_data << MARC::END_OF_RECORD
      raise SlotOverflow, "record length #{built.bytesize} exceeds the 5-digit leader slot" if
        built.bytesize > 99999

      built[12..16] = format5(base)
      built[0..4] = format5(built.bytesize)

      record = RawRecord.new(built)
      record.tape_offset = tape_offset
      verify_anchors(record, new_lengths, pinned_starts, pinned_ends)
      record
    end

    private

    def parse
      raise Error, "record shorter than leader" if @raw.bytesize < MARC::LEADER_LENGTH

      @record_length = @raw.byteslice(0, 5).to_i
      @leader = @raw.byteslice(0, MARC::LEADER_LENGTH)
      @base_address = @raw.byteslice(12, 5).to_i
      raise Error, "record length slot does not match raw bytes" unless @record_length == @raw.bytesize
      raise Error, "record must end with END_OF_RECORD" unless @raw.getbyte(-1) == 0x1D
      raise Error, "directory must end with END_OF_FIELD" unless @raw.getbyte(@base_address - 1) == 0x1E

      directory = @raw.byteslice(MARC::LEADER_LENGTH, @base_address - MARC::LEADER_LENGTH - 1)
      unless (directory.bytesize % MARC::DIRECTORY_ENTRY_LENGTH).zero?
        raise Error, "directory is not a whole number of 12-byte entries"
      end

      @fields = []
      count = directory.bytesize / MARC::DIRECTORY_ENTRY_LENGTH
      count.times do |i|
        entry = directory.byteslice(i * 12, 12)
        tag = entry.byteslice(0, 3)
        length = entry.byteslice(3, 4).to_i
        offset = entry.byteslice(7, 5).to_i
        start = @base_address + offset
        raise Error, "field #{tag} overruns record" if start + length > @raw.bytesize
        raise Error, "field #{tag} missing END_OF_FIELD" unless @raw.getbyte(start + length - 1) == 0x1E

        @fields << Field.new(tag, i, start, length)
      end
    end

    def scan_value_end(start, hard_stop)
      pos = start
      pos += 1 while pos < hard_stop && @raw.getbyte(pos) != 0x1F && @raw.getbyte(pos) != 0x1E
      pos
    end

    def rebuilt_field_bytes(field, replacements)
      bytes = @raw.byteslice(field.start, field.length).dup
      field_replacements = replacements.keys.select { |loc| loc.field.equal?(field) }
      return bytes if field_replacements.empty?

      # Replace from the back so earlier offsets stay valid.
      field_replacements.sort_by { |loc| -loc.value_start }.each do |loc|
        encoded = replacements.fetch(loc).encode(Encoding::UTF_8).force_encoding(Encoding::BINARY)
        unless encoded.valid_encoding?
          raise SheetError, "replacement for #{field.tag}$#{loc.code} is not valid UTF-8"
        end

        bytes[(loc.value_start - field.start)...(loc.value_stop - field.start)] = encoded
      end
      raise Error, "field terminator lost in rebuild" unless bytes.getbyte(-1) == 0x1E

      bytes
    end

    def verify_anchors(new_record, new_lengths, pinned_starts, pinned_ends)
      @fields.each_with_index do |field, i|
        new_field = new_record.fields[i]
        new_abs_start = new_record.absolute_field_start(new_field)
        if pinned_starts.include?(absolute_field_start(field)) &&
            new_abs_start != absolute_field_start(field)
          raise InfeasibleLayout,
            "pinned start of #{field.tag} at #{absolute_field_start(field)} would move to #{new_abs_start}"
        end

        new_abs_end = new_abs_start + new_lengths[i] - 1
        if pinned_ends.include?(absolute_field_end(field)) &&
            new_abs_end != absolute_field_end(field)
          raise InfeasibleLayout,
            "pinned range end of #{field.tag} at #{absolute_field_end(field)} would move to #{new_abs_end}"
        end
      end

      return unless pinned_ends.include?(record_end) && new_record.size != size

      raise InfeasibleLayout, "pinned record end #{record_end} would move"
    end

    def format4(number)
      raise SlotOverflow, "#{number} does not fit a 4-digit slot" if number > 9999

      format("%04d", number)
    end

    def format5(number)
      raise SlotOverflow, "#{number} does not fit a 5-digit slot" if number > 99999

      format("%05d", number)
    end
  end
end
