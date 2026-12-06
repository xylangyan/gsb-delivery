# frozen_string_literal: true

require 'json'

module GsbHandoff
  PERMISSIONS_FORMAT = 'gsb-permissions/1'

  # One authorized field write inside a permit.
  class PermitEntry
    attr_reader :record_no, :field, :value

    def initialize(record_no:, field:, value:)
      unless SUPPLEMENT_FIELDS.include?(field.to_s)
        raise ArgumentError, "permit entry may only authorize #{SUPPLEMENT_FIELDS.join(' or ')}"
      end
      @record_no = Integer(record_no)
      @field = field.to_s
      @value = value.to_s
    end

    def slot
      [record_no, field]
    end

    def to_h
      { 'record_no' => record_no, 'field' => field, 'value' => value }
    end

    def self.from_hash(h)
      new(record_no: h['record_no'], field: h['field'], value: h['value'])
    end
  end

  # A permission in the two-layer scheme.
  #
  # * +single+: authorizes exactly one original field write.
  # * +batch+: a group of field writes that must be adopted as a whole;
  #   selecting the permit commits every entry in the group.
  #
  # +seq+ is the 1-based registration order used for equal-cost
  # tie-breaking.
  class Permit
    attr_reader :seq, :id, :kind, :cost, :entries, :note

    def initialize(seq:, id:, kind:, cost:, entries:, note: nil)
      @seq = seq
      @id = id.to_s
      @kind = kind.to_s
      @cost = Integer(cost)
      @entries = entries
      @note = note
      validate!
    end

    def single?
      @kind == 'single'
    end

    def batch?
      @kind == 'batch'
    end

    def slots
      @entries.map(&:slot)
    end

    def covers?(record_no, field)
      @entries.any? { |e| e.record_no == Integer(record_no) && e.field == field.to_s }
    end

    def value_for(record_no, field)
      entry = @entries.find { |e| e.record_no == Integer(record_no) && e.field == field.to_s }
      entry&.value
    end

    def to_h
      {
        'seq' => seq,
        'id' => id,
        'kind' => kind,
        'cost' => cost,
        'entries' => entries.map(&:to_h),
        'note' => note,
      }.compact
    end

    private

    def validate!
      unless %w[single batch].include?(@kind)
        raise ArgumentError, "permit #{@id}: kind must be 'single' or 'batch', got #{@kind.inspect}"
      end
      if @cost.negative?
        raise ArgumentError, "permit #{@id}: cost must be non-negative"
      end
      if @entries.empty?
        raise ArgumentError, "permit #{@id}: entries must not be empty"
      end
      if single? && @entries.size != 1
        raise ArgumentError, "single permit #{@id} must authorize exactly one field, got #{@entries.size}"
      end
      slots = @entries.map(&:slot)
      raise ArgumentError, "permit #{@id}: duplicate slots in group" if slots.uniq.size != slots.size
    end
  end

  # The registered permission set.  Registration order is the array
  # order in the JSON document.
  class PermissionRegistry
    attr_reader :format, :permits

    def initialize(permits, format: PERMISSIONS_FORMAT)
      @permits = permits
      @format = format
      @by_id = permits.each_with_object({}) { |p, h| h[p.id] = p }
      raise ArgumentError, 'duplicate permit ids' if @by_id.size != permits.size
    end

    def self.from_json(text)
      data = JSON.parse(text)
      raise ArgumentError, "unsupported permissions format: #{data['format'].inspect}" unless data['format'] == PERMISSIONS_FORMAT

      permits = Array(data['permits']).each_with_index.map do |h, index|
        entries = Array(h['entries']).map { |e| PermitEntry.from_hash(e) }
        Permit.new(
          seq: h['seq'] || index + 1,
          id: h['id'],
          kind: h['kind'],
          cost: h['cost'],
          entries: entries,
          note: h['note']
        )
      end
      new(permits, format: data['format'])
    rescue JSON::ParserError => e
      raise ArgumentError, "invalid permissions JSON: #{e.message}"
    end

    def self.from_file(path)
      from_json(File.binread(path))
    end

    def [](id)
      @by_id[id]
    end

    def fetch(id)
      @by_id[id] || raise(KeyError, "unknown permit #{id.inspect}")
    end

    def size
      @permits.size
    end

    def each(&block)
      @permits.each(&block)
    end

    # All permits covering the given slot.
    def covering(record_no, field)
      @permits.select { |p| p.covers?(record_no, field) }
    end

    # Returns slot => array of [permit, value] for the selected
    # permits, plus any value-conflict problems caused by overlaps.
    def overlap_report(selected_permits)
      by_slot = Hash.new { |h, k| h[k] = [] }
      selected_permits.each do |permit|
        permit.entries.each { |entry| by_slot[entry.slot] << [permit, entry.value] }
      end
      conflicts = []
      by_slot.each do |slot, coverages|
        values = coverages.map { |_p, value| value }.uniq
        if values.size > 1
          conflicts << OverlapConflict.new(slot, coverages)
        end
      end
      [by_slot, conflicts]
    end

    def to_h
      { 'format' => @format, 'permits' => @permits.map(&:to_h) }
    end
  end

  # Two selected permits overlap the same slot but authorize different
  # known values.  Such a selection is illegal: an overlapped field may
  # only be written with one common original value.
  class OverlapConflict
    attr_reader :slot, :coverages

    def initialize(slot, coverages)
      @slot = slot
      @coverages = coverages
    end

    def message
      record_no, field = slot
      details = coverages.map { |p, v| "#{p.id}=#{v}" }.join(', ')
      "record ##{record_no} #{field}: overlapping permits authorize different values (#{details})"
    end

    def to_h
      {
        'record_no' => slot[0],
        'field' => slot[1],
        'conflicting_permits' => coverages.map { |p, v| { 'permit' => p.id, 'value' => v } },
      }
    end
  end
end
