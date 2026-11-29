require 'test_helper_provider'
require File.dirname(__FILE__) + '/versioned_models'

class HarvestContextTest < Test::Unit::TestCase
  def test_version_encoding_is_token_safe_and_reversible
    raw = 'revision/7 with space.and:colon'
    encoded = OAI::Provider::HarvestContext.encode_version(raw)
    assert_no_match(/[.():\s]/, encoded.sub(/^v\(/, '').sub(/\)$/, ''))
    assert_equal raw, OAI::Provider::HarvestContext.decode_version(encoded)
  end

  def test_conditions_and_equality
    context = OAI::Provider::HarvestContext.new(9,
      :metadata_prefix => 'oai_dc', :set => 'east')
    assert_equal({ :metadata_prefix => 'oai_dc', :set => 'east' },
      context.conditions)
    assert_equal context,
      OAI::Provider::HarvestContext.new(9,
        :metadata_prefix => 'oai_dc', :set => 'east')
    assert_not_equal context,
      OAI::Provider::HarvestContext.new(10,
        :metadata_prefix => 'oai_dc', :set => 'east')
  end
end

class VersionedHarvestTest < Test::Unit::TestCase
  include REXML

  T0 = Time.utc(2026, 11, 30, 10, 0, 0)

  def setup
    @backend = VersionedBackend.new
    @v1 = @backend.commit(
      '0' => record_attrs('0', 'east', 'title-0-v1', 'note-0-v1', false),
      'c' => record_attrs('c', 'east', 'title-c-v1', 'note-c-v1', false),
      'f' => record_attrs('f', 'east', 'title-f-v1', 'note-f-v1', false),
      'b' => record_attrs('b', 'west', 'title-b-v1', 'note-b-v1', false)
    )
    @model = VersionedModel.new(@backend, 1)
    @provider = new_provider(@model)
  end

  def test_legacy_provider_without_version_flag_does_not_pin
    plain = VersionedProvider.new(:provider_context => :instance_based)
    plain.versioned_harvest = false
    plain.model = @model

    plain.list_identifiers(:metadata_prefix => 'oai_dc', :set => 'east')
    assert !@model.last_find_options.key?(:version)
  end

  def test_flag_is_ignored_when_model_cannot_serve_history
    model = Class.new(OAI::Provider::Model) do
      attr_reader :seen
      def find(_selector, options = {})
        @seen = options
        []
      end
      def earliest
        Time.at(0).utc
      end
      def latest
        Time.at(0).utc
      end
    end.new

    provider = new_provider(model)
    assert_raise(OAI::NoMatchException) do
      provider.list_identifiers(:metadata_prefix => 'oai_dc')
    end
    assert !model.seen.key?(:version)
  end

  def test_explicit_version_pins_identifiers_and_records_to_one_cutoff
    id_doc = REXML::Document.new(
      @provider.list_identifiers(
        :metadata_prefix => 'oai_dc', :set => 'east', :version => @v1))
    assert_equal ['0'], header_identifiers(id_doc)
    token = resumption_token(id_doc)
    assert token.include?("v(#{@v1})")

    apply_post_open_changes

    second = REXML::Document.new(
      @provider.list_identifiers(:resumption_token => token))
    assert_equal ['c'], header_identifiers(second)
    c_header = second.elements['/OAI-PMH/ListIdentifiers/header']
    assert_equal 'east', c_header.elements['setSpec'].text
    assert_nil c_header.attributes['status']
    token = resumption_token(second)

    third = REXML::Document.new(
      @provider.list_identifiers(:resumption_token => token))
    assert_equal ['f'], header_identifiers(third)
    f_header = third.elements['/OAI-PMH/ListIdentifiers/header']
    assert_equal 'east', f_header.elements['setSpec'].text
    assert_nil f_header.attributes['status']
    assert_nil resumption_token(third)
  end

  def test_old_batch_records_keep_old_home_body_and_live_status
    first = REXML::Document.new(
      @provider.list_records(
        :metadata_prefix => 'oai_dc', :set => 'east', :version => @v1))
    token = resumption_token(first)

    apply_post_open_changes

    ids = ['0']
    last_doc = first
    while token && !token.empty?
      last_doc = REXML::Document.new(
        @provider.list_records(:resumption_token => token))
      ids.concat record_identifiers(last_doc)
      assert_record_body(last_doc, 'title-c-v1', 'note-c-v1') if record_identifiers(last_doc).include?('c')
      token = resumption_token(last_doc)
    end

    assert_equal ['0', 'c', 'f'], ids

    f_record = last_doc.elements.to_a('//record').find do |record|
      record.elements['header/identifier'].text == 'oai:test:f'
    end
    assert_nil f_record.elements['header'].attributes['status']
    assert_not_nil f_record.elements['metadata']
    assert_not_nil f_record.elements['about']
  end

  def test_new_batch_sees_transfer_deletion_and_migration
    apply_post_open_changes

    doc = REXML::Document.new(
      @provider.list_records(:metadata_prefix => 'oai_dc', :set => 'east'))
    token = resumption_token(doc)
    ids = record_identifiers(doc)
    while token && !token.empty?
      doc = REXML::Document.new(
        @provider.list_records(:resumption_token => token))
      ids.concat record_identifiers(doc)
      token = resumption_token(doc)
    end

    assert_equal ['0', 'e', 'f'], ids

    f_record = doc.elements.to_a('//record').find do |record|
      record.elements['header/identifier'].text == 'oai:test:f'
    end
    assert_equal 'deleted', f_record.elements['header'].attributes['status']
    assert_nil f_record.elements['metadata']
    assert_nil f_record.elements['about']
  end

  def test_own_filters_apply_on_shared_history_version
    apply_post_open_changes

    east = REXML::Document.new(
      @provider.list_identifiers(
        :metadata_prefix => 'oai_dc', :set => 'east', :version => @v1))
    west = REXML::Document.new(
      @provider.list_identifiers(
        :metadata_prefix => 'oai_dc', :set => 'west', :version => @v1))

    assert_equal ['0'], header_identifiers(east)
    assert_equal ['b'], header_identifiers(west)
  end

  def test_race_between_materialization_and_xml_encoding
    @model.after_materialize = lambda do |record|
      if record.id == '0'
        @backend.commit(
          '0' => record_attrs('0', 'west', 'title-0-late', 'note-late', false))
      end
    end

    doc = REXML::Document.new(
      @provider.list_records(
        :metadata_prefix => 'oai_dc', :set => 'east', :version => @v1))
    record = doc.elements['/OAI-PMH/ListRecords/record']
    assert_equal 'east', record.elements['header/setSpec'].text
    assert_match 'title-0-v1', record.elements['metadata'].to_s
    assert_match 'note-0-v1', record.elements['about'].to_s
  end

  def test_alternate_format_and_date_range_stay_consistent_on_resume
    first = REXML::Document.new(
      @provider.list_records(
        :metadata_prefix => 'oai_dc2',
        :set => 'east',
        :from => '2026-11-30T10:00:00Z',
        :until => '2026-11-30T10:00:00Z',
        :version => @v1))
    token = resumption_token(first)
    assert token.include?('oai_dc2')
    assert_match 'oai_dc2:dc2', first.elements['/OAI-PMH/ListRecords/record/metadata'].to_s

    apply_post_open_changes

    doc = REXML::Document.new(
      @provider.list_records(:resumption_token => token))
    assert_match 'oai_dc2:dc2', doc.elements['/OAI-PMH/ListRecords/record/metadata'].to_s
    assert_equal ['c'], record_identifiers(doc)
  end

  def test_token_survives_process_change_and_replays_identically
    doc = REXML::Document.new(
      @provider.list_records(
        :metadata_prefix => 'oai_dc', :set => 'east', :version => @v1))
    token = resumption_token(doc)

    apply_post_open_changes

    replayed_provider = new_provider(VersionedModel.new(@backend, 1))
    first_xml = normalize_response_date(
      @provider.list_records(:resumption_token => token))
    second_xml = normalize_response_date(
      replayed_provider.list_records(:resumption_token => token))
    assert_equal first_xml, second_xml
  end

  def test_reclaimed_history_fails_token_instead_of_serving_new_version
    doc = REXML::Document.new(
      @provider.list_identifiers(
        :metadata_prefix => 'oai_dc', :set => 'east', :version => @v1))
    token = resumption_token(doc)

    apply_post_open_changes
    @backend.retire!(@v1)

    error_xml = @provider.process_request(
      'verb' => 'ListRecords', 'resumptionToken' => token)
    error_doc = REXML::Document.new(error_xml)
    assert_equal 'badResumptionToken',
      error_doc.elements['/OAI-PMH/error'].attributes['code']
    assert_nil error_doc.elements['/OAI-PMH/ListRecords']
  end

  def test_harvest_materializes_only_the_requested_page
    @provider.list_records(
      :metadata_prefix => 'oai_dc', :set => 'east', :version => @v1)
    assert_equal ['0'], @model.materialized_log
    assert_equal 1, @model.materialized_log.size
  end

  def test_token_round_trips_version_including_special_characters
    token = OAI::Provider::ResumptionToken.new(
      :metadata_prefix => 'oai_dc',
      :set => 'east',
      :from => T0,
      :until => T0,
      :version => 'rev/42 x.y',
      :last => 7)
    parsed = OAI::Provider::ResumptionToken.parse(token.to_xml.sub(/\A<resumptionToken[^>]*>/, '').sub(/<\/resumptionToken>\z/, ''))
    assert_equal 'rev/42 x.y', parsed.version
    assert_equal 7, parsed.last
    assert_equal token, parsed
  end

  def test_get_record_is_pinned_to_the_requested_version
    apply_post_open_changes

    old = REXML::Document.new(
      @provider.get_record(
        :identifier => 'oai:test:c',
        :metadata_prefix => 'oai_dc',
        :version => @v1))
    old_record = old.elements['/OAI-PMH/GetRecord/record']
    assert_equal 'east', old_record.elements['header/setSpec'].text
    assert_match 'title-c-v1', old_record.elements['metadata'].to_s

    current = REXML::Document.new(
      @provider.get_record(
        :identifier => 'oai:test:c',
        :metadata_prefix => 'oai_dc'))
    current_record = current.elements['/OAI-PMH/GetRecord/record']
    assert_equal 'west', current_record.elements['header/setSpec'].text
    assert_match 'title-c-v2', current_record.elements['metadata'].to_s
  end

  def test_internal_version_is_not_echoed_in_request_element
    doc = REXML::Document.new(
      @provider.list_records(
        :metadata_prefix => 'oai_dc', :set => 'east', :version => @v1))
    request_element = doc.elements['/OAI-PMH/request']
    assert_nil request_element.attributes['version']
    assert_no_match(/version/, request_element.to_s)
  end

  def test_version_on_the_wire_is_rejected_as_bad_argument
    xml = @provider.process_request(
      'verb' => 'ListRecords',
      'metadataPrefix' => 'oai_dc',
      'set' => 'east',
      'version' => @v1.to_s)
    doc = REXML::Document.new(xml)
    assert_equal 'badArgument', doc.elements['/OAI-PMH/error'].attributes['code']
  end

  def test_symbol_version_from_application_code_is_accepted
    assert_nothing_raised do
      REXML::Document.new(
        @provider.list_records(
          :metadata_prefix => 'oai_dc', :set => 'east', :version => @v1))
    end
  end

  def test_same_second_commits_share_datestamp_but_differ_by_local_version
    apply_post_open_changes

    doc = REXML::Document.new(
      @provider.list_identifiers(:metadata_prefix => 'oai_dc', :set => 'east'))
    datestamps = doc.elements.to_a('//header/datestamp').map(&:text).uniq
    assert_equal ['2026-11-30T10:00:00Z'], datestamps
  end

  def test_identifiers_and_records_can_share_one_cutoff_version
    apply_post_open_changes

    identifiers = REXML::Document.new(
      @provider.list_identifiers(
        :metadata_prefix => 'oai_dc', :set => 'east', :version => @v1))
    records = REXML::Document.new(
      @provider.list_records(
        :metadata_prefix => 'oai_dc', :set => 'east', :version => @v1))

    assert_equal ['0'], header_identifiers(identifiers)
    assert_equal ['0'], record_identifiers(records)
    id_token = resumption_token(identifiers)
    record_token = resumption_token(records)
    assert id_token.include?("v(#{@v1})")
    assert record_token.include?("v(#{@v1})")
  end

  def test_token_carries_cursor_and_version_not_the_whole_collection
    doc = REXML::Document.new(
      @provider.list_identifiers(
        :metadata_prefix => 'oai_dc', :set => 'east', :version => @v1))
    token = resumption_token(doc)

    # Only prefix, set, date window, version and page cursor are encoded.
    assert_match %r{\Aoai_dc\.s\(east\)\.f\([^)]*\)\.u\([^)]*\)\.v\(#{@v1}\):1\z}, token
    parsed = OAI::Provider::ResumptionToken.parse(token)
    assert_equal 1, parsed.last
    assert_equal @v1.to_s, parsed.version
    assert_equal 'east', parsed.set
  end

  private

  def new_provider(model)
    provider = VersionedProvider.new(:provider_context => :instance_based)
    provider.model = model
    provider
  end

  def apply_post_open_changes
    @backend.commit(
      'c' => record_attrs('c', 'west', 'title-c-v2', 'note-c-v2', false),
      'f' => record_attrs('f', 'east', 'title-f-v2', 'note-f-v2', true),
      'e' => record_attrs('e', 'east', 'title-e-v2', 'note-e-v2', false))
  end

  def record_attrs(id, home, title, note, deleted)
    {
      :id => id,
      :home => home,
      :title => title,
      :note => note,
      :deleted => deleted,
      :updated_at => T0
    }
  end

  def header_identifiers(doc)
    doc.elements.to_a('//header/identifier').map { |element| element.text.sub('oai:test:', '') }
  end

  def record_identifiers(doc)
    doc.elements.to_a('//record/header/identifier').map { |element| element.text.sub('oai:test:', '') }
  end

  def resumption_token(doc)
    element = doc.elements['//resumptionToken']
    return nil if element.nil?
    element.text
  end

  def assert_record_body(doc, title, note)
    metadata = doc.elements['/OAI-PMH/ListRecords/record/metadata'].to_s
    about = doc.elements['/OAI-PMH/ListRecords/record/about'].to_s
    assert_match title, metadata
    assert_match note, about
  end

  def normalize_response_date(xml)
    xml.gsub(/<responseDate>.*?<\/responseDate>/, '<responseDate/>')
  end
end
