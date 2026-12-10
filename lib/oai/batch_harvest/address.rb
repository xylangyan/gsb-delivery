require 'uri'
require 'cgi'

module OAI
  module BatchHarvest
    # Builds the exact OAI-PMH address handed to the transport. The address is
    # computed once when a dispatch record is created and then frozen on that
    # record; retries reuse the stored address instead of rebuilding from a
    # query object that later batches may have changed.
    module AddressBuilder
      module_function

      # @param base_url [String] archive OAI endpoint
      # @param verb [String] OAI verb, e.g. ListRecords
      # @param params [Hash<String,String>] already-externalized wire parameters
      def build(base_url, verb, params = {})
        uri = URI.parse(base_url.to_s)
        query = +"verb=#{CGI.escape(verb.to_s)}"
        Hash(params).each do |key, value|
          next if value.nil? || value.to_s.empty?
          query << '&' << CGI.escape(key.to_s) << '=' << CGI.escape(value.to_s)
        end
        uri.query = query
        uri.to_s
      end

      # Parse a frozen dispatch address back into string parameters. Useful for
      # probes and for the scripted transport's request log.
      def parse_query(address)
        query = URI.parse(address).query.to_s
        params = {}
        URI.decode_www_form(query).each do |key, value|
          params[key] = params.key?(key) ? Array(params[key]) << value : value
        end
        params
      rescue URI::InvalidURIError, ArgumentError
        {}
      end
    end
  end
end
