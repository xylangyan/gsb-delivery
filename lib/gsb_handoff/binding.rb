# frozen_string_literal: true

require 'digest'

module GsbHandoff
  # Raised when a supplement binding does not match the actual bytes of
  # the standard cookies.txt file.  Bindings are always verified before
  # any supplement value is applied.
  class BindingVerificationError < StandardError
    attr_reader :problems

    def initialize(problems)
      @problems = problems
      super("cookie.txt binding verification failed: #{problems.map(&:message).join('; ')}")
    end
  end

  # A single physical cookie record in the standard file, with its
  # 1-based cookie-record occurrence number and exact byte coordinates.
  class RecordBinding
    attr_reader :record_no, :line_no, :byte_start, :byte_end,
                :sha256, :line_bytes, :raw_line, :fields

    def initialize(record_no:, line_no:, byte_start:, byte_end:, line_bytes:, raw_line:, fields:)
      @record_no = record_no
      @line_no = line_no
      @byte_start = byte_start
      @byte_end = byte_end
      @line_bytes = line_bytes
      @raw_line = raw_line
      @fields = fields
      @sha256 = Digest::SHA256.hexdigest(line_bytes)
    end

    def sha256
      @sha256
    end

    def to_h
      {
        'record_no' => record_no,
        'line_no' => line_no,
        'byte_start' => byte_start,
        'byte_end' => byte_end,
        'byte_length' => line_bytes.bytesize,
        'sha256' => sha256,
        'identity' => fields[:identity],
      }
    end

    # Coordinates as embedded in a supplement entry.
    def coordinate
      {
        'record_no' => record_no,
        'line_no' => line_no,
        'byte_start' => byte_start,
        'byte_end' => byte_end,
        'sha256' => sha256,
      }
    end
  end

  # Scans the raw bytes of a cookies.txt file.  Record detection follows
  # HTTP::CookieJar::CookiestxtSaver: lines starting with
  # "#HttpOnly_" are records (HttpOnly), other lines starting with '#'
  # are comments, and blank lines are ignored.
  class BindingScanner
    HTTPONLY_PREFIX = '#HttpOnly_'
    RE_HTTPONLY_PREFIX = /\A#{Regexp.escape(HTTPONLY_PREFIX)}/

    def self.scan(bytes)
      new(bytes).scan
    end

    def initialize(bytes)
      @bytes = bytes.b
    end

    def scan
      records = []
      record_no = 0
      offset = 0
      line_no = 0

      # each_line preserves the line terminator; split on \n while
      # keeping exact byte spans.
      @bytes.each_line("\n") do |line|
        line_no += 1
        start = offset
        offset += line.bytesize
        next if line.empty? || line == "\n"

        content = line.end_with?("\n") ? line[0...-1] : line.dup
        content = content[0...-1] if content.end_with?("\r")

        httponly = false
        record_text = content
        if record_text.start_with?(HTTPONLY_PREFIX)
          httponly = true
          record_text = record_text[HTTPONLY_PREFIX.length..]
        elsif record_text.start_with?('#')
          next
        end

        fields = parse_fields(record_text, httponly)
        next if fields.nil?

        record_no += 1
        records << RecordBinding.new(
          record_no: record_no,
          line_no: line_no,
          byte_start: start,
          byte_end: offset,
          line_bytes: line.b,
          raw_line: content,
          fields: fields
        )
      end

      ScanResult.new(records: records, file_sha256: Digest::SHA256.hexdigest(@bytes),
                    file_bytes: @bytes.bytesize)
    end

    private

    def parse_fields(text, httponly)
      parts = text.split("\t", 7)
      return nil if parts.size < 6 || parts[5].nil?

      domain_field, s_for_domain, path, s_secure, s_expires, name, value = parts
      value = value.to_s.chomp
      {
        httponly: httponly,
        domain_field: domain_field,
        domain: domain_field.delete_prefix('.').to_s,
        for_domain: s_for_domain == 'TRUE',
        path: path,
        secure: s_secure == 'TRUE',
        expires_integer: s_expires.to_i,
        expires_raw: s_expires,
        name: name,
        value: value,
        identity: {
          'name' => name,
          'domain_field' => domain_field,
          'domain' => domain_field.delete_prefix('.'),
          'for_domain' => s_for_domain == 'TRUE',
          'path' => path,
          'secure' => s_secure == 'TRUE',
          'httponly' => httponly,
        },
      }
    end
  end

  # Result of scanning a standard file.
  class ScanResult
    attr_reader :records, :file_sha256, :file_bytes

    def initialize(records:, file_sha256:, file_bytes:)
      @records = records
      @file_sha256 = file_sha256
      @file_bytes = file_bytes
      @by_no = records.each_with_object({}) { |r, h| h[r.record_no] = r }
    end

    def [](record_no)
      @by_no[Integer(record_no)]
    end

    def each(&block)
      @records.each(&block)
    end

    def size
      @records.size
    end
  end
end
