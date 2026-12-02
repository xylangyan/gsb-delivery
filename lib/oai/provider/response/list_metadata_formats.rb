module OAI::Provider::Response
  class ListMetadataFormats < RecordResponse
    valid_parameters :identifier
    
    def to_xml
      # Get a list of all the formats the provider understands.
      formats = provider.formats.values
      
      # if it's a doc-specific request
      if options.include?(:identifier)
        id = extract_identifier(options[:identifier])
        unless record = provider.model.find(id, options)
          raise OAI::IdException.new
        end
      
        # Remove any format that this particular record can't be provided in.
        # A mapping failure is surfaced immediately so it is distinguishable
        # from a record that simply predates the format's fields.
        formats.reject! do |f|
          status = record_format_status(record, f.prefix)
          raise OAI::MetadataMappingException.new if status == :mapping_error
          status != :supported
        end
      end
      response do |r|
        r.ListMetadataFormats do
          formats.each do |format|
            r.metadataFormat do 
              r.metadataPrefix format.prefix
              r.schema format.schema
              r.metadataNamespace format.namespace
            end
          end
        end
      end
    end
    
    def record_supports(record, prefix)
      record_supports?(record, prefix)
    end
    
  end  
end
