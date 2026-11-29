module OAI::Provider::Response
  class RecordResponse < Base
    attr_reader :harvest_context

    def self.inherited(klass)
      klass.valid_parameters    :metadata_prefix, :from, :until, :set
      klass.default_parameters  :metadata_prefix => "oai_dc",
           :from => method(:default_from).to_proc,
           :until => method(:default_until).to_proc
    end

    # Build the options handed to the model for a list request.
    #
    # A resumption request is answered entirely from the token: its
    # encoded query conditions and its cutoff version are reused, so a
    # later page lands on the same filtered history as the first one.
    #
    # A fresh request applies its own query conditions.  A caller may pin
    # the harvest explicitly by passing :version (for example to share one
    # cutoff between a ListIdentifiers and a ListRecords harvest);
    # otherwise, when the provider has versioned harvesting enabled and
    # the model supports history, the current backend version is captured
    # once and pinned for the whole harvest.
    def find_options
      if resumption?
        token_string = options[:resumption_token]
        token = OAI::Provider::ResumptionToken.parse(token_string)
        @harvest_context = token.context
        return token.to_conditions_hash.merge(:resumption_token => token_string)
      end

      query = {}
      [ :metadata_prefix, :set, :from, :until ].each do |key|
        query[key] = options[key] if options.key?(key)
      end
      version =
        if options.key?(:version)
          options[:version]
        elsif provider.versioned_harvest?
          provider.model.current_version
        end
      if version
        query[:version] = version
        @harvest_context = OAI::Provider::HarvestContext.new(version, query)
      end
      query
    end

    # Options for a single-record lookup (GetRecord, or a record-specific
    # ListMetadataFormats).  A versioned provider pins even these one-off
    # lookups so the header, metadata body and about chunks are all read
    # from the same history revision.  An explicit :version from the
    # caller always wins.
    def record_find_options(query)
      return query if query.key?(:version)
      return query unless provider.versioned_harvest?
      query.dup.merge(:version => provider.model.current_version)
    end

    def self.default_from(response)
      value = Time.parse(response.provider.model.earliest.to_s).utc
      if response.options[:until]
        u = parse_date(response.options[:until])
        value = value.to_date if u.is_a? Date
      end
      value
    end

    def self.default_until(response)
      value = Time.parse(response.provider.model.latest.to_s).utc
      if response.options[:from]
        f = parse_date(response.options[:from])
        value = value.to_date if f.is_a? Date
      end
      value
    end

    # emit record header
    def header_for(record)
      param = Hash.new
      param[:status] = 'deleted' if deleted?(record)
      @builder.header param do
        @builder.identifier identifier_for(record)
        @builder.datestamp timestamp_for(record)
        sets_for(record).each do |set|
          @builder.setSpec set.spec
        end
      end
    end
    # metadata - core routine for delivering metadata records
    #
    def data_for(record)
      @builder.metadata do
        @builder.target! << provider.format(requested_format).encode(provider.model, record)
      end
    end

    # about - core routine for delivering about records
    #
    def about_for(record)
      return unless provider.model.respond_to? :about

      about = provider.model.about(record)
      return if about.nil?

      unless about.is_a? Array
        about = [about]
      end

      about.each do |a|
        @builder.about do
          @builder.target! << a
        end
      end
    end

    private

    # Namespace syntax suggested in http://www.openarchives.org/OAI/2.0/guidelines-oai-identifier.htm
    def identifier_for(record)
      "#{provider.prefix}:#{record.send( provider.model.identifier_field )}"
    end

    def timestamp_for(record)
      record.send(provider.model.timestamp_field).utc.xmlschema
    end

    def sets_for(record)
      return [] unless record.respond_to?(:sets) and record.sets
      record.sets.respond_to?(:each) ? record.sets : [record.sets]
    end

    def requested_format
      format =
      if options[:metadata_prefix]
        options[:metadata_prefix]
      elsif options[:resumption_token]
        OAI::Provider::ResumptionToken.extract_format(options[:resumption_token])
      end
      raise OAI::FormatException.new unless provider.format_supported?(format)

      format
    end

    def deleted?(record)
      return record.deleted? if record.respond_to?(:deleted?)
      return record.deleted if record.respond_to?(:deleted)
      return record.deleted_at if record.respond_to?(:deleted_at)
      false
    end

  end
end
