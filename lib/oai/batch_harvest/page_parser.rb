require 'rexml/document'
require 'oai/client'

module OAI
  module BatchHarvest
    # Parses one really received OAI-PMH ListRecords/ListIdentifiers page into
    # {PageRecord} + {EntryRecord} rows. Protocol-level <error> documents raise
    # the same OAI exceptions the client would raise, so a failed page becomes
    # an independent failed attempt instead of being mistaken for an empty page.
    module PageParser
      module_function

      def parse(xml, batch:, dispatch:, page_no:, clock: Clock.new, http_status: 200)
        raise PageParseError, 'empty response body' if xml.nil? || xml.to_s.strip.empty?

        doc = REXML::Document.new(xml)
        # Raises OAI::Exception for an OAI <error> response.
        response = OAI::ListRecordsResponse.new(doc)

        token_element =
          REXML::XPath.first(doc, './/ListRecords/resumptionToken') ||
          REXML::XPath.first(doc, './/resumptionToken')
        token_text = response.resumption_token.to_s.strip
        token_attributes = {}
        if token_element
          %w[cursor completeListSize expirationDate].each do |name|
            attribute = token_element.attribute(name)
            token_attributes[name] = attribute.value if attribute
          end
        end

        page_id = Clock.id('pag')
        record_elements = REXML::XPath.match(doc, './/ListRecords/record')
        entries = record_elements.each_with_index.map do |element, position|
          record = OAI::Record.new(element)
          header = record.header
          EntryRecord.new(
            id: Clock.id('ent'),
            batch_id: batch.id,
            page_id: page_id,
            position: position,
            identifier: header&.identifier,
            datestamp: header&.datestamp,
            header_status: header&.status&.value,
            deleted: record.deleted?,
            raw_xml: element.to_s
          )
        end

        PageRecord.new(
          id: page_id,
          batch_id: batch.id,
          dispatch_id: dispatch.id,
          page_no: page_no,
          received_at: clock.iso8601,
          token: token_text.empty? ? nil : token_text,
          token_attributes: token_attributes,
          raw_xml: xml.to_s,
          http_status: http_status,
          entries: entries
        )
      rescue REXML::ParseException => error
        raise PageParseError, "response is not well-formed XML: #{error.message}"
      end
    end
  end
end
