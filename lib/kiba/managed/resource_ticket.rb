module Kiba
  module Managed
    # A ResourceTicket records one physical resource that was actually
    # acquired during a run, together with the callable able to release it.
    #
    # Several components can reference the same physical resource: those
    # references are deduplicated on the ticket key, so a resource is only
    # released once.
    #
    # A ticket may depend on other tickets. A ticket must stay held while a
    # still-held ticket depends on it (releasing a parent that a child still
    # relies on would be unsafe).
    class ResourceTicket
      attr_reader :key, :revoker, :state, :release_results, :release_attempts
      attr_accessor :dependencies, :dependents

      def initialize(key:, revoker:, origin: nil)
        @key = key
        @revoker = revoker
        @origins = origin.nil? ? [] : [origin]
        @dependencies = []
        @dependents = []
        @state = :held
        @release_attempts = 0
        @release_results = []
      end

      def origins
        @origins.dup
      end

      def add_origin(origin)
        @origins << origin unless origin.nil? || @origins.include?(origin)
      end

      def held?
        @state == :held
      end

      def revoked?
        @state == :revoked
      end

      # Invoke the revoker at most once per attempt. A failing revoker leaves
      # the ticket held so it can be retried by a later cleanup pass.
      # Returns :revoked or :held.
      def attempt_release!
        return @state unless held?

        @release_attempts += 1
        begin
          @revoker.call
          @state = :revoked
        rescue => error
          @release_results << error
          @state = :held
        end
        @state
      end

      def status
        revoked? ? :revoked : :held
      end

      def last_error
        @release_results.last
      end
    end
  end
end
