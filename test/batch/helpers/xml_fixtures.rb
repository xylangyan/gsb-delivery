require 'test/unit'
require 'oai/batch_harvest'

module BatchHarvestTestHelpers
  module_function

  def record_xml(identifier, datestamp, title = nil, status: nil)
    status_attr = status ? %Q{ status="#{status}"} : ''
    title ||= identifier
    <<~XML
      <record>
        <header#{status_attr}>
          <identifier>#{identifier}</identifier>
          <datestamp>#{datestamp}</datestamp>
        </header>
        <metadata>
          <oai_dc:dc xmlns:oai_dc="http://www.openarchives.org/OAI/2.0/oai_dc/"
                     xmlns:dc="http://purl.org/dc/elements/1.1/">
            <dc:title>#{title}</dc:title>
          </oai_dc:dc>
        </metadata>
      </record>
    XML
  end

  def page_xml(records: [], token: nil, token_attributes: {}, code: nil, message: nil)
    if code
      return <<~XML
        <?xml version="1.0" encoding="UTF-8"?>
        <OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">
          <responseDate>2026-12-11T00:00:00Z</responseDate>
          <request verb="ListRecords">http://archive.example/oai</request>
          <error code="#{code}">#{message || code}</error>
        </OAI-PMH>
      XML
    end

    token_xml =
      if token.nil?
        ''
      else
        attrs = token_attributes.map { |key, value| %Q{ #{key}="#{value}"} }.join
        %Q{<resumptionToken#{attrs}>#{token}</resumptionToken>}
      end

    <<~XML
      <?xml version="1.0" encoding="UTF-8"?>
      <OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">
        <responseDate>2026-12-11T00:00:00Z</responseDate>
        <request verb="ListRecords">http://archive.example/oai</request>
        <ListRecords>
          #{records.join("\n")}
          #{token_xml}
        </ListRecords>
      </OAI-PMH>
    XML
  end

  def fixed_clock
    OAI::BatchHarvest::Clock.new(Time.utc(2026, 12, 11, 1, 0, 0))
  end

  # A sink that confirms the first +confirm_front+ entries of each page with
  # receipts and then aborts while delivering the next entry.
  def partial_confirm_then_abort_sink(confirm_identifiers)
    OAI::BatchHarvest::CollectingSink.new do |entry, _page|
      if confirm_identifiers.include?(entry.identifier)
        { 'receipt_id' => "rcpt-#{entry.identifier}", 'accepted' => true }
      else
        raise OAI::BatchHarvest::AbortHarvest, 'client stopped after partial receipts'
      end
    end
  end
end
