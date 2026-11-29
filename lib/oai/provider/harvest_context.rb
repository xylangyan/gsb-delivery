module OAI::Provider
  # = OAI::Provider::HarvestContext
  #
  # A HarvestContext pins a single harvest (and every page of it) to one
  # immutable cutoff version in the backend history.  All filtering (set,
  # from/until, metadata prefix) and all record materialization for that
  # harvest must be evaluated against that version, even when newer
  # revisions are committed while the harvest is in progress.
  #
  # The context is serialized into the resumption token (see
  # ResumptionToken) so that a later page, potentially served by a
  # different process, can be resumed against the same history.
  class HarvestContext
    attr_reader :version, :metadata_prefix, :set, :from, :until

    def initialize(version, conditions = {})
      @version = version
      @metadata_prefix = conditions[:metadata_prefix]
      @set = conditions[:set]
      @from = conditions[:from]
      @until = conditions[:until]
    end

    # The query conditions that opened the harvest, without the version.
    # These are re-applied on every page so each request is answered from
    # its own filtered slice of the pinned history.
    def conditions
      conditions = { :metadata_prefix => @metadata_prefix }
      conditions[:set] = @set if @set
      conditions[:from] = @from if @from
      conditions[:until] = @until if @until
      conditions
    end

    def ==(other)
      other.is_a?(HarvestContext) &&
        version == other.version &&
        conditions == other.conditions
    end

    # Opaque, token-safe encoding of a version value.  Resumption tokens
    # split their parts on '.' and wrap parts in parentheses, so every
    # character that is not unreserved is percent escaped.
    def self.encode_version(version)
      escaped = version.to_s.gsub(/[^A-Za-z0-9_\-]/) do |character|
        "%%%02X" % character.ord
      end
      "v(#{escaped})"
    end

    def self.decode_version(part)
      wrapped = part.sub(/^v\(/, '').sub(/\)$/, '')
      wrapped.gsub(/%([0-9A-Fa-f]{2})/) do
        [$1].pack('H2')
      end
    end
  end
end
