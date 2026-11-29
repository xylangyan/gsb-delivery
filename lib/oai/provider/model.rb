module OAI::Provider
  # = OAI::Provider::Model
  #
  # Model implementers should subclass OAI::Provider::Model and override
  # Model#earliest, Model#latest, and Model#find.  Optionally Model#sets and
  # Model#deleted? can be used to support sets and record deletions.  It
  # is also the responsibility of the model implementer to account for
  # resumption tokens if support is required.  Models that don't support
  # resumption tokens should raise an exception if a limit is requested
  # during initialization.
  #
  # earliest - should return the earliest update time in the repository.
  # latest - should return the most recent update time in the repository.
  # sets - should return an array of sets supported by the repository.
  # deleted? - individual records returned should respond true or false
  # when sent the deleted? message.
  # available_formats - if overridden, individual records should return an
  # array of prefixes for all formats in which that record is available,
  # if other than ["oai_dc"]
  # about - if overridden, should return a String or Array of XML Strings to
  # insert into the OAI Record <about> chunks.
  #
  # == Resumption Tokens
  #
  # For examples of using resumption tokens see the
  # ActiveRecordWrapper, and ActiveRecordCachingWrapper classes.
  #
  # There are several helper models for dealing with resumption tokens please
  # see the ResumptionToken class for more details.
  #
  class Model
    attr_reader :timestamp_field, :identifier_field, :limit

    def initialize(limit = nil, timestamp_field = 'updated_at', identifier_field = 'id')
      @limit = limit
      @identifier_field = identifier_field
      @timestamp_field = timestamp_field
    end

    # should return the earliest timestamp available from this model.
    def earliest
      raise NotImplementedError.new
    end

    # should return the latest timestamp available from this model.
    def latest
      raise NotImplementedError.new
    end

    def sets
      nil
    end

    # find is the core method of a model, it returns records from the model
    # bases on the parameters passed in.
    #
    # <tt>selector</tt> can be a singular id, or the symbol :all
    # <tt>options</tt> is a hash of options to be used to constrain the query.
    #
    # Valid options:
    # * :from => earliest timestamp to be included in the results
    # * :until => latest timestamp to be included in the results
    # * :set => the set from which to retrieve the results
    # * :metadata_prefix => type of metadata requested (this may be useful if
    #                       not all records are available in all formats)
    def find(selector, options={})
      raise NotImplementedError.new
    end

    # Version aware models override this to return true.  When a provider
    # has versioned harvesting enabled a harvest is pinned to the value
    # returned by #current_version and every page is materialized from
    # that history revision.  Models that do not implement versioning
    # leave this as false and keep their original behavior.
    def supports_versions?
      false
    end

    # Returns the local version of the backend history that new harvests
    # should be pinned to.  Only invoked when #supports_versions? is true.
    def current_version
      nil
    end

    def deleted?
      false
    end

    # can return a String or Array of XML Strings add as OAI Record <about> chunks.
    def about record
      nil
    end
  end

end
