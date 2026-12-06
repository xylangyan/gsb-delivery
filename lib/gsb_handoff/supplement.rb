# frozen_string_literal: true

require 'json'

module GsbHandoff
  SUPPLEMENT_FORMAT = 'gsb-cookie-supplement/1'
  SUPPLEMENT_FIELDS = %w[created_at expires_at].freeze

  # One permitted precise-time write bound to a physical record.
  class SupplementEntry
    attr_reader :record_no, :field, :value, :binding, :source_permit

    def initialize(record_no:, field:, value:, binding: nil, source_permit: nil)
      unless SUPPLEMENT_FIELDS.include?(field)
        raise ArgumentError, "supplement may only write #{SUPPLEMENT_FIELDS.join(' or ')}; got #{field.inspect}"
      end
      @record_no = Integer(record_no)
      @field = field
      @value = value.to_s
      @binding = binding
      @source_permit = source_permit
    end

    def key
      [record_no, field]
    end

    def to_h
      h = {
        'record_no' => record_no,
        'field' => field,
        'value' => value,
      }
      h['binding'] = binding if binding
      h['source_permit'] = source_permit if source_permit
      h
    end

    def self.from_hash(h)
      new(
        record_no: h['record_no'],
        field: h['field'],
        value: h['value'],
        binding: h['binding'],
        source_permit: h['source_permit']
      )
    end
  end

  # The optional sidecar that carries sub-second creation/expiry
  # instants which the integer-second cookies.txt cannot represent.
  class Supplement
    attr_reader :format, :standard_file, :clock_anchor_unix, :entries

    def initialize(entries:, standard_file: nil, clock_anchor_unix: nil, format: SUPPLEMENT_FORMAT)
      @format = format
      @standard_file = standard_file
      @clock_anchor_unix = clock_anchor_unix
      @entries = entries
    end

    def self.from_json(text)
      data = JSON.parse(text)
      raise ArgumentError, "unsupported supplement format: #{data['format'].inspect}" unless data['format'] == SUPPLEMENT_FORMAT

      entries = Array(data['entries']).map { |h| SupplementEntry.from_hash(h) }
      new(
        entries: entries,
        standard_file: data['standard_file'],
        clock_anchor_unix: data['clock_anchor_unix']
      )
    rescue JSON::ParserError => e
      raise ArgumentError, "invalid supplement JSON: #{e.message}"
    end

    def to_json(*args)
      JSON.pretty_generate(to_h, *args) + "\n"
    end

    def to_h
      {
        'format' => @format,
        'standard_file' => @standard_file,
        'clock_anchor_unix' => @clock_anchor_unix,
        'entries' => @entries.map(&:to_h),
      }
    end

    # Maps [record_no, field] => decimal offset value.  When several
    # entries target the same slot they must agree (the permission
    # layer enforces this for selected permits).
    def override_map
      @entries.each_with_object({}) do |entry, map|
        key = entry.key
        if map.key?(key) && map[key] != entry.value
          raise ArgumentError, "conflicting supplement values for record #{entry.record_no} #{entry.field}"
        end
        map[key] = entry.value
      end
    end

    def records_touched
      @entries.map(&:record_no).uniq.sort
    end

    # Verifies every embedded binding against the scanned standard
    # file.  This runs before any value is restored.
    def verify_bindings!(scan)
      problems = []
      @entries.each do |entry|
        actual = scan[entry.record_no]
        if actual.nil?
          problems << BindingProblem.new(entry.record_no, 'record occurrence missing in standard file', nil, nil)
          next
        end

        embedded = entry.binding
        if embedded.nil?
          problems << BindingProblem.new(entry.record_no, 'entry carries no byte binding', nil, actual.coordinate)
          next
        end

        if embedded['record_no'] && Integer(embedded['record_no']) != actual.record_no
          problems << BindingProblem.new(entry.record_no, 'bound record_no mismatch', embedded['record_no'], actual.record_no)
        end
        if embedded['byte_start'] && Integer(embedded['byte_start']) != actual.byte_start
          problems << BindingProblem.new(entry.record_no, 'byte_start mismatch', embedded['byte_start'], actual.byte_start)
        end
        if embedded['byte_end'] && Integer(embedded['byte_end']) != actual.byte_end
          problems << BindingProblem.new(entry.record_no, 'byte_end mismatch', embedded['byte_end'], actual.byte_end)
        end
        if embedded['line_no'] && Integer(embedded['line_no']) != actual.line_no
          problems << BindingProblem.new(entry.record_no, 'line_no mismatch', embedded['line_no'], actual.line_no)
        end
        if embedded['sha256'].nil?
          problems << BindingProblem.new(entry.record_no, 'binding lacks sha256', nil, actual.sha256)
        elsif embedded['sha256'] != actual.sha256
          problems << BindingProblem.new(entry.record_no, 'record bytes sha256 mismatch', embedded['sha256'], actual.sha256)
        end
      end
      raise BindingVerificationError.new(problems) if problems.any?

      true
    end
  end

  # One binding discrepancy.
  class BindingProblem
    attr_reader :record_no, :reason, :expected, :actual

    def initialize(record_no, reason, expected, actual)
      @record_no = record_no
      @reason = reason
      @expected = expected
      @actual = actual
    end

    def message
      "record ##{record_no}: #{reason} (expected=#{expected.inspect}, actual=#{actual.inspect})"
    end

    def to_h
      {
        'record_no' => record_no,
        'reason' => reason,
        'expected' => expected,
        'actual' => actual,
      }
    end
  end
end
