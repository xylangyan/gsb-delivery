require 'singleton'

module OAI::Provider::Metadata
  # == Metadata Base Class
  #
  # MetadataFormat is the base class from which all other format classes 
  # should inherit.  Format classes provide mapping of record fields into XML.
  #
  # * prefix - contains the metadata_prefix used to select the format
  # * schema - location of the xml schema
  # * namespace - location of the namespace document
  # * element_namespace - the namespace portion of the XML elements
  # * fields - list of fields in this metadata format
  #
  # Records are classified per format through {#capability}: :supported when
  # the record can produce the format, :missing when the record predates the
  # format's fields, and :mapping_error when the record has data for the
  # format but a mapping cannot resolve it. Providers use the same
  # classification for ListMetadataFormats and for record delivery, so an
  # advertised format can always be fetched.
  #
  # See OAI::Metadata::DublinCore for an example
  #
  class Format
    include Singleton
    
    attr_accessor :prefix, :schema, :namespace, :element_namespace, :fields
    
    # Provided a model, and a record belonging to that model this method
    # will return an xml represention of the record.  This is the method
    # that should be extended if you need to create more complex xml
    # representations.
    def encode(model, record)
      if record.respond_to?("to_#{prefix}")
        value = invoke_encoder(model, record)
        return value unless value.nil? || value.to_s.strip.empty?
      end

      encode_from_fields(model, record, map_for(model, record),
        prefix != 'oai_dc')
    end

    # Returns true when this record can be disseminated in this format.
    def supports?(model, record)
      capability(model, record) == :supported
    end

    # Returns true when the record appears to contain data for the format,
    # but that data cannot be mapped because a mapping entry points at a
    # missing accessor or the encoder itself fails. This is intentionally
    # distinct from a record that simply lacks the format's fields.
    def mapping_failure?(model, record)
      capability(model, record) == :mapping_error
    end

    # Classify a record as :supported, :missing or :mapping_error for this
    # format. A record that predates the format has none of the accessors the
    # format or mapping needs, so it is :missing. A record that has some of
    # those accessors but cannot produce a field (for example a map pointing
    # at a stale attribute, or an encoder that raises) is :mapping_error.
    #
    # A model may also declare the formats for an individual record through
    # the documented Model#available_formats hook. A prefix omitted from that
    # list is treated as missing for that record.
    def capability(model, record)
      available = available_formats_for(model, record)
      return :missing if available && !available.include?(prefix)

      if record.respond_to?("to_#{prefix}")
        begin
          value = invoke_encoder(model, record)
        rescue OAI::Exception
          raise
        rescue StandardError
          return :mapping_error
        end
        return :supported unless value.nil? || value.to_s.strip.empty?
      end

      mapping = map_for(model, record)
      return capability_without_mapping(record, mapping) if mapping.empty?

      candidates = mapping.keys
      resolved = candidates.select { |field| mapping_accessor?(record, field, mapping) }

      # An old record predates the format: none of the mapped accessors exist.
      return :missing if resolved.empty?

      # The record has some mapped data, so a mapping entry whose accessor is
      # absent is a broken mapping, not a legacy record.
      return :mapping_error if resolved.length < candidates.length

      candidates.each do |field|
        begin
          values = value_for(field, record, mapping)
        rescue OAI::Exception
          raise
        rescue StandardError
          return :mapping_error
        end
        return :mapping_error if values.nil? || blank_value?(values)
      end

      :supported
    end

    private

    # Formats without a mapping read the format's field names directly.
    # Absent fields are skipped, as they always have been; a record with no
    # field data at all cannot supply the format.
    def capability_without_mapping(record, mapping)
      return :missing unless fields.any? { |field| mapping_accessor?(record, field, mapping) }

      :supported
    end

    def encode_from_fields(model, record, map, strict)
      xml = Builder::XmlMarkup.new
      xml.tag!("#{prefix}:#{element_namespace}", header_specification) do
        fields.each do |field|
          values = value_for(field, record, map)
          if values.nil?
            raise OAI::MetadataMappingException.new if strict && map.key?(field)
            next
          elsif values.respond_to?(:each)
            values.each do |value|
              xml.tag! "#{element_namespace}:#{field}", value
            end
          else
            xml.tag! "#{element_namespace}:#{field}", values
          end
        end
      end
      xml.target!
    end

    def blank_value?(value)
      if value.respond_to?(:empty?)
        value.empty?
      else
        value.to_s.strip.empty?
      end
    end

    def invoke_encoder(model, record)
      value = record.send("to_#{prefix}")
      value
    end

    def map_for(model, record = nil)
      return model.send("map_#{prefix}") if model.respond_to?("map_#{prefix}")
      return record.send("map_#{prefix}") if record && record.respond_to?("map_#{prefix}")

      {}
    end

    def record_has_field?(record, field)
      record.respond_to?(pluralize(field.to_s)) or record.respond_to?(field.to_s)
    end

    def available_formats_for(model, record)
      return nil unless model.respond_to?(:available_formats)

      Array(model.available_formats(record)).map(&:to_s)
    end

    # True when the record exposes the accessor the field resolves through,
    # either the mapped target or the field name itself for unmapped formats.
    def mapping_accessor?(record, field, mapping)
      method = mapping[field] ? mapping[field].to_s : field.to_s
      record.respond_to?(pluralize(method)) || record.respond_to?(method)
    end

    # We try a bunch of different methods to get the data from the model.
    #
    # 1.  If the format provides a mapping for the field, resolve it strictly
    #     through the mapped accessor so a stale target is detected instead
    #     of silently falling back to the original field name.
    # 2.  Otherwise try the pluralized name method on the record.
    # 3.  Otherwise try the singular name method on the record.
    #
    # Returns nil when none of the methods is available, so callers can
    # distinguish an unmappable field from a legitimately empty value.
    def value_for(field, record, map)
      mapped = map[field]
      method = mapped ? mapped.to_s : field.to_s

      if record.respond_to?(pluralize(method))
        record.send pluralize(method)
      elsif method != 'type' && record.respond_to?(method)
        # TODO: this calls type, which is deprecated, should be
        record.send method
      end
    end

    # Subclasses must override
    def header_specification
      raise NotImplementedError.new
    end
    
    # Shamelessly lifted form ActiveSupport.  Thanks Rails community!
    def pluralize(word)
      # Use ActiveSupports pluralization if it's available.
      return word.pluralize if word.respond_to?(:pluralize)
      
      # Otherwise use our own simple pluralization rules.
      result = word.to_s.dup
      
      # Uncountable words
      return result if %w(equipment information rice money species series fish sheep).include?(result)
      
      # Irregular words
      { 'person' => 'people', 'man' => 'men', 'child' => 'children', 'sex' => 'sexes', 
        'move' => 'moves', 'cow' => 'kine' }.each { |k,v| return v if word == k }
      
      rules.each { |(rule, replacement)| break if result.gsub!(rule, replacement) }
      result
    end
    
    def rules
      [
        [/$/, 's'],
        [/s$/i, 's'],
        [/(ax|test)is$/i, '\1es'],
        [/(octop|vir)us$/i, '\1i'],
        [/(alias|status)$/i, '\1es'],
        [/(bu)s$/i, '\1ses'],
        [/(buffal|tomat)o$/i, '\1oes'],
        [/([ti])um$/i, '\1a'],
        [/sis$/i, 'ses'],
        [/(?:([^f])fe|([lr])f)$/i, '\1\2ves'],
        [/(hive)$/i, '\1s'],
        [/([^aeiouy]|qu)y$/i, '\1ies'],
        [/(x|ch|ss|sh)$/i, '\1es'],
        [/(matr|vert|ind)(?:ix|ex)$/i, '\1ices'],
        [/([m|l])ouse$/i, '\1ice'],
        [/^(ox)$/i, '\1en'],
        [/(quiz)$/i, '\1zes']
      ]
    end

  end
  
end

Dir.glob(File.dirname(__FILE__) + '/metadata_format/*.rb').each {|lib| require lib}
