require 'test_helper_provider'

# A minimal format whose fields come from a per-record mapping. The mapping
# deliberately points at field accessors that only newer record versions
# expose, mirroring legacy objects which predate the MARC fields.
module OAI::Provider::Metadata
  class TestMarc < Format
    def initialize
      @prefix = 'marc'
      @schema = 'http://example.org/marc.xsd'
      @namespace = 'http://example.org/marc'
      @element_namespace = 'marc'
      @fields = [:title, :creator]
    end

    def header_specification
      {
        'xmlns:marc' => 'http://example.org/marc',
        'xmlns:xsi' => 'http://www.w3.org/2001/XMLSchema-instance',
        'xsi:schemaLocation' => 'http://example.org/marc http://example.org/marc.xsd'
      }
    end
  end
end

class FormatAvailabilityRecord
  attr_accessor :id, :updated_at, :deleted, :title, :creator

  def initialize(id, marc_available = false, broken_mapping = false)
    @id = id
    @updated_at = Time.parse('2010-01-01')
    @deleted = false
    @title = "dc-title-#{id}"
    @creator = "dc-creator-#{id}"
    @marc_available = marc_available
    @broken_mapping = broken_mapping
    if marc_available || broken_mapping
      @marc_titles = ["marc-title-#{id}"]
      @marc_creators = "marc-creator-#{id}"
    end
  end

  def to_oai_dc
    "<oai_dc:dc xmlns:oai_dc='http://www.openarchives.org/OAI/2.0/oai_dc/' " \
      "xmlns:dc='http://purl.org/dc/elements/1.1/'>" \
      "<dc:title>#{title}</dc:title><dc:creator>#{creator}</dc:creator></oai_dc:dc>"
  end

  # The shared class exposes the optional MARC encoder, but legacy objects
  # return nil because they have no MARC data.
  def to_marc
    return nil unless @marc_available
    "<marc:record xmlns:marc='http://example.org/marc'>" \
      "<marc:title>#{@marc_titles.first}</marc:title>" \
      "<marc:creator>#{@marc_creators}</marc:creator></marc:record>"
  end

  def respond_to_missing?(name, include_private = false)
    case name.to_s
    when 'marc_titles', 'marc_creators'
      @marc_available || @broken_mapping
    when 'broken_titles'
      @broken_mapping
    else
      super
    end
  end

  def method_missing(name, *args, &block)
    return super unless respond_to_missing?(name)

    case name.to_s
    when 'marc_titles' then @marc_titles
    when 'marc_creators' then @marc_creators
    when 'broken_titles' then raise NoMethodError, 'stale MARC mapping target'
    end
  end

  def map_marc
    if @broken_mapping
      { title: :broken_titles, creator: :marc_creators }
    else
      { title: :marc_titles, creator: :marc_creators }
    end
  end
end

class FormatAvailabilityModel < OAI::Provider::Model
  attr_reader :records

  def initialize
    super(nil)
    @records = []
  end

  def earliest
    @records.map(&:updated_at).min
  end

  def latest
    @records.map(&:updated_at).max
  end

  def sets
    []
  end

  def find(selector, options = {})
    case selector
    when :all
      @records
    else
      @records.detect { |record| record.id.to_s == selector.to_s }
    end
  end
end

class FormatAvailabilityProvider < Provider::Base
  repository_name 'Format Availability Provider'
  record_prefix 'oai:test'
  source_model FormatAvailabilityModel.new
  register_format OAI::Provider::Metadata::TestMarc.instance
end

class RecordFormatAvailabilityTest < Test::Unit::TestCase

  def setup
    @model = FormatAvailabilityModel.new
    @model.records << FormatAvailabilityRecord.new(1)
    @model.records << FormatAvailabilityRecord.new(2, true)
    @model.records << FormatAvailabilityRecord.new(3, false, true)
    FormatAvailabilityProvider.source_model @model
    @provider = FormatAvailabilityProvider.new
  end

  def formats_for(identifier = nil)
    options = identifier ? { :identifier => identifier } : {}
    doc = REXML::Document.new(@provider.list_metadata_formats(options))
    doc.elements.to_a(
      '/OAI-PMH/ListMetadataFormats/metadataFormat/metadataPrefix'
    ).map(&:text)
  end

  def record_for(identifier, prefix)
    @provider.get_record(:identifier => identifier, :metadata_prefix => prefix)
  end

  def test_listing_whole_service_returns_all_repository_formats
    assert_equal %w(oai_dc marc), formats_for
  end

  def test_legacy_record_only_lists_formats_it_can_supply
    assert_equal %w(oai_dc), formats_for('oai:test:1')
  end

  def test_updated_record_lists_marc
    assert_equal %w(oai_dc marc), formats_for('oai:test:2')
  end

  def test_legacy_record_cannot_get_marc
    assert_raise(OAI::FormatException) do
      record_for('oai:test:1', 'marc')
    end
  end

  def test_updated_record_can_get_marc
    doc = REXML::Document.new(record_for('oai:test:2', 'marc'))
    assert_equal 'marc-title-2',
      doc.elements['OAI-PMH/GetRecord/record/metadata/marc:record/marc:title'].text
  end

  def test_existing_dc_clients_keep_working
    assert_equal 'dc-title-1',
      REXML::Document.new(record_for('oai:test:1', 'oai_dc')).
        elements['OAI-PMH/GetRecord/record/metadata/oai_dc:dc/dc:title'].text
  end

  def test_broken_mapping_is_reported_during_listing
    assert_raise(OAI::MetadataMappingException) do
      formats_for('oai:test:3')
    end
  end

  def test_broken_mapping_is_reported_when_getting_record
    assert_raise(OAI::MetadataMappingException) do
      record_for('oai:test:3', 'marc')
    end
  end

  def test_broken_mapping_does_not_disturb_neighbouring_records
    assert_equal %w(oai_dc), formats_for('oai:test:1')
    assert_equal 'marc-title-2',
      REXML::Document.new(record_for('oai:test:2', 'marc')).
        elements['OAI-PMH/GetRecord/record/metadata/marc:record/marc:title'].text
  end

  def test_mapping_failure_code_is_cannot_disseminate_format
    error = assert_raise(OAI::MetadataMappingException) do
      record_for('oai:test:3', 'marc')
    end
    assert_equal 'cannotDisseminateFormat', error.code
  end

  def test_model_available_formats_limits_record_formats
    model = FormatAvailabilityModel.new
    model.records << FormatAvailabilityRecord.new(1)
    model.records << FormatAvailabilityRecord.new(2, true)
    def model.available_formats(record)
      record.id == 1 ? %w(oai_dc) : %w(oai_dc marc)
    end
    FormatAvailabilityProvider.source_model model
    provider = FormatAvailabilityProvider.new

    doc = REXML::Document.new(provider.list_metadata_formats(:identifier => 'oai:test:1'))
    assert_equal %w(oai_dc),
      doc.elements.to_a('/OAI-PMH/ListMetadataFormats/metadataFormat/metadataPrefix').map(&:text)

    assert_raise(OAI::FormatException) do
      provider.get_record(:identifier => 'oai:test:1', :metadata_prefix => 'marc')
    end
  end
end
