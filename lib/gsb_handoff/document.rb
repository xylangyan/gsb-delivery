# frozen_string_literal: true

require 'http/cookie'

module GsbHandoff
  # Loads and binds a standard cookies.txt handoff.
  #
  # The standard file is always the untouched output of
  # HTTP::CookieJar::CookiestxtSaver (integer-second expiry columns,
  # no creation-time column).  This document layer:
  #
  #   1. scans the physical bytes and assigns record occurrence numbers
  #      with byte spans and SHA-256 hashes;
  #   2. verifies supplement bindings before restoring anything;
  #   3. reconstructs native HTTP::Cookie objects and lets the native
  #      CookieJar own replacement and sorting semantics.
  class HandoffDocument
    GC_THRESHOLD = 10**9

    attr_reader :path, :bytes, :scan, :clock

    def initialize(path, clock: Clock.new(1_893_456_000))
      @path = File.expand_path(path)
      @bytes = File.binread(@path)
      @clock = clock
      @scan = BindingScanner.scan(@bytes)
      @base_jar = nil
      @cookie_by_record = {}
    end

    def record_count
      @scan.size
    end

    def file_sha256
      @scan.file_sha256
    end

    # Parses every standard record into a native cookie using only the
    # integer-second data in the file.  Creation time has no column in
    # cookies.txt, so the deterministic clock zero is used as the
    # baseline until a permitted created_at write restores it.
    def build_base_jar
      return @base_jar if @base_jar

      jar = new_jar
      @cookie_by_record = {}
      @scan.records.each do |binding|
        fields = binding.fields
        cookie = HTTP::Cookie.new(
          fields[:name],
          fields[:value],
          domain: fields[:domain_field],
          for_domain: fields[:for_domain],
          path: fields[:path],
          secure: fields[:secure],
          httponly: fields[:httponly],
          expires: Time.at(fields[:expires_integer])
        )
        cookie.created_at = @clock.at(0)
        tag_record(cookie, binding.record_no)
        jar.add(cookie)
        @cookie_by_record[binding.record_no] = cookie
      end
      @base_jar = jar
      jar
    end

    # Builds a fresh native jar whose store structure is cloned from
    # the base jar and whose bound records receive the given field
    # overrides.  Overrides is a Hash keyed by [record_no, field] with
    # decimal offset values.  All fields targeting one record are
    # applied to a single cloned cookie so they coalesce instead of
    # replacing each other.  Only the two permitted time fields may
    # appear.
    def jar_with_overrides(overrides = {})
      base_jar = build_base_jar
      source = base_jar.store.instance_variable_get(:@jar)

      cloned = source.transform_values do |paths|
        paths.transform_values { |name_hash| name_hash.dup }
      end

      fields_by_record = overrides.each_with_object({}) do |((record_no, field), value), acc|
        record_no = Integer(record_no)
        field = field.to_s
        unless SUPPLEMENT_FIELDS.include?(field)
          raise ArgumentError, "illegal supplement field #{field.inspect}"
        end
        (acc[record_no] ||= {})[field] = value
      end

      fields_by_record.each do |record_no, fields|
        base_cookie = @cookie_by_record.fetch(record_no)
        replacement = base_cookie.dup
        tag_record(replacement, record_no)
        fields.each { |field, value| apply_time_field(replacement, field, value) }
        domain_hash = cloned.fetch(base_cookie.domain)
        path_hash = domain_hash.fetch(base_cookie.path)
        path_hash[base_cookie.name] = replacement
      end

      jar = new_jar
      jar.store.instance_variable_set(:@jar, cloned)
      jar
    end

    # Verifies a supplement's bindings against this file and returns a
    # jar with all permitted precise fields restored.  This is the
    # canonical "verify bindings first, then restore" load path.
    def load_supplement(supplement)
      supplement.verify_bindings!(@scan)
      jar_with_overrides(supplement.override_map)
    end

    # Returns a lightweight ref map for a record number.
    def binding_for(record_no)
      @scan[record_no]
    end

    def self.load(path, supplement: nil, clock: nil)
      document = new(path, clock: clock || Clock.new(1_893_456_000))
      if supplement
        jar = document.load_supplement(supplement)
        LoadedHandoff.new(document, supplement, jar)
      else
        LoadedHandoff.new(document, nil, document.build_base_jar)
      end
    end

    private

    def new_jar
      HTTP::CookieJar.new(store: :hash, gc_threshold: GC_THRESHOLD)
    end

    def tag_record(cookie, record_no)
      cookie.instance_variable_set(:@gsb_record_no, record_no)
    end

    def apply_time_field(cookie, field, value)
      time = @clock.at(value)
      case field.to_s
      when 'created_at'
        cookie.created_at = time
      when 'expires_at'
        cookie.expires = time
      else
        raise ArgumentError, "illegal supplement field #{field.inspect}"
      end
    end
  end

  # Result of loading a handoff, bundling the document, supplement and
  # the native jar used for replay.
  class LoadedHandoff
    attr_reader :document, :supplement, :jar

    def initialize(document, supplement, jar)
      @document = document
      @supplement = supplement
      @jar = jar
    end
  end
end
