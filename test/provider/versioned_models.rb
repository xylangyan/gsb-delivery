require 'builder'
require 'oai/set'

# A replaceable local version source.  It owns the immutable history of
# the repository: every commit produces a new snapshot while all earlier
# snapshots remain addressable until they are explicitly retired.
class VersionedBackend
  attr_reader :snapshots, :current

  def initialize
    # snapshots is a Hash keyed by local version.  Each snapshot maps an
    # identifier to its immutable record attributes at that version.
    @snapshots = {}
    @current = nil
    @next_version = 0
    commit({})
  end

  # Applies +changes+ (id => attributes, or id => nil to delete) on top of
  # the current snapshot and returns the new local version.
  def commit(changes)
    version = @next_version
    @next_version += 1
    snapshot = (@snapshots[@current] || {}).dup
    changes.each do |id, attributes|
      if attributes.nil?
        snapshot.delete(id)
      else
        snapshot[id] = attributes.merge(:version => version)
      end
    end
    @snapshots[version] = snapshot
    @current = version
    version
  end

  def retained?(version)
    @snapshots.key?(normalize(version))
  end

  def snapshot(version)
    @snapshots.fetch(normalize(version)) do
      raise OAI::ResumptionTokenException.new,
        "history version #{version.inspect} is no longer available"
    end
  end

  # Simulates the backend reclaiming old history.  Snapshots at or below
  # +version+ become unreadable.
  def retire!(version)
    @snapshots.keys.select { |v| v <= version }.each { |v| @snapshots.delete(v) }
  end

  private

  # Resumption tokens carry versions as strings; map numeric strings back
  # to the integer keys used by this in-memory backend.
  def normalize(version)
    if version.is_a?(String) && version =~ /\A\d+\z/
      version.to_i
    else
      version
    end
  end
end

# An immutable, version-specific materialization of one record.  Once the
# model has handed one to the response layer, later commits cannot change
# its header, metadata or about content.
class VersionedRecord
  attr_reader :id, :home, :title, :note, :updated_at, :version

  def initialize(attributes)
    @id = attributes[:id]
    @home = attributes[:home]
    @title = attributes[:title]
    @note = attributes[:note]
    @updated_at = attributes[:updated_at]
    @version = attributes[:version]
    @deleted = !!attributes[:deleted]
  end

  def deleted?
    @deleted
  end

  def sets
    set = OAI::Set.new
    set.spec = home
    [set]
  end

  def to_oai_dc
    xml = Builder::XmlMarkup.new
    xml.tag!('oai_dc:dc',
      'xmlns:oai_dc' => 'http://www.openarchives.org/OAI/2.0/oai_dc/',
      'xmlns:dc' => 'http://purl.org/dc/elements/1.1/') do
      xml.tag!('dc:title', title)
    end
    xml.target!
  end

  def to_oai_dc2
    xml = Builder::XmlMarkup.new
    xml.tag!('oai_dc2:dc2',
      'xmlns:oai_dc2' => 'http://example.org/oai_dc2/',
      'xmlns:dc2' => 'http://example.org/dc2/') do
      xml.tag!('dc2:title', title)
    end
    xml.target!
  end
end

class AlternateDublinCore < OAI::Provider::Metadata::Format
  def initialize
    @prefix = 'oai_dc2'
    @schema = 'http://example.org/oai_dc2.xsd'
    @namespace = 'http://example.org/oai_dc2/'
    @element_namespace = 'dc2'
    @fields = [:title]
  end

  def header_specification
    {
      'xmlns:oai_dc2' => 'http://example.org/oai_dc2/',
      'xmlns:dc2' => 'http://example.org/dc2/'
    }
  end
end

# OAI model that serves every request from one pinned history version.
# It never serializes the whole collection: each find materializes only
# the records belonging to the requested page.
class VersionedModel < OAI::Provider::Model
  attr_reader :backend, :materialized_log, :last_find_options
  attr_accessor :after_materialize

  def initialize(backend, limit = 1)
    super(limit)
    @backend = backend
    @materialized_log = []
  end

  def supports_versions?
    true
  end

  def current_version
    @backend.current
  end

  def earliest
    Time.utc(2026, 11, 30, 0, 0, 0)
  end

  def latest
    Time.utc(2030, 1, 1, 0, 0, 0)
  end

  def about(record)
    xml = Builder::XmlMarkup.new
    xml.tag!('about') do
      xml.tag!('note', record.note)
    end
    xml.target!
  end

  def find(selector, options = {})
    @last_find_options = options.dup
    @materialized_log = []
    version = options[:version] || @backend.current
    snapshot = @backend.snapshot(version)

    if :all == selector
      ids = filtered_ids(snapshot, options)
      if options[:resumption_token]
        token = OAI::Provider::ResumptionToken.parse(options[:resumption_token])
        unless token.version.nil? || token.version.to_s == version.to_s
          raise OAI::ResumptionTokenException.new
        end
        offset = token.last
      else
        offset = 0
      end

      page_ids = ids[offset, @limit] || []
      records = page_ids.map { |id| materialize(snapshot, id) }

      if options[:resumption_token].nil? && ids.size <= @limit
        records
      else
        next_offset = offset + page_ids.size
        next_offset = nil if next_offset >= ids.size
        OAI::Provider::PartialResult.new(records,
          OAI::Provider::ResumptionToken.new(options.merge(:last => next_offset)))
      end
    else
      attributes = snapshot[selector.to_s]
      raise OAI::IdException.new if attributes.nil?
      materialize(snapshot, selector.to_s)
    end
  end

  private

  def filtered_ids(snapshot, options)
    snapshot.keys.select do |id|
      attributes = snapshot[id]
      matches_set?(attributes, options) &&
        matches_range?(attributes, options)
    end.sort
  end

  def matches_set?(attributes, options)
    options[:set].nil? || attributes[:home] == options[:set]
  end

  def matches_range?(attributes, options)
    timestamp = attributes[:updated_at]
    (options[:from].nil? || timestamp >= options[:from]) &&
      (options[:until].nil? || timestamp <= options[:until])
  end

  def materialize(snapshot, id)
    attributes = snapshot.fetch(id)
    record = VersionedRecord.new(attributes)
    @materialized_log << id
    after_materialize.call(record) if after_materialize
    record
  end
end

class VersionedProvider < OAI::Provider::Base
  repository_name 'Versioned Provider'
  repository_url 'http://localhost/oai'
  record_prefix 'oai:test'
  versioned_harvest true
  register_format AlternateDublinCore.instance
end
