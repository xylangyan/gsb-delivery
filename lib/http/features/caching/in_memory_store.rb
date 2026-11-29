# frozen_string_literal: true

require "monitor"

module HTTP
  module Features
    class Caching < Feature
      # Thread-safe in-memory cache store.
      #
      # A resource (method + URI) may hold several representations selected by
      # request headers, following the stored entry's `Vary`. A newer
      # representation is never overwritten by the late result of an older
      # refresh.
      #
      # @example
      #   store = InMemoryStore.new
      #   store.store(request, entry)
      #   store.lookup(request) # => entry
      #
      class InMemoryStore
        # Create a new empty in-memory store
        #
        # @example
        #   store = InMemoryStore.new
        #
        # @return [InMemoryStore]
        # @api public
        def initialize
          @cache = {}
          @monitor = Monitor.new
        end

        # Look up a cached entry for a request
        #
        # Returns the representation selected by the request's headers. When
        # several match, the most recently confirmed one wins.
        #
        # @example
        #   store.lookup(request) # => entry or nil
        #
        # @param request [HTTP::Request]
        # @return [Entry, nil]
        # @api public
        def lookup(request)
          @monitor.synchronize do
            entries = @cache[resource_key(request)]
            return unless entries

            matching = entries.select { |entry| entry.matches_request?(request) }
            return if matching.empty?

            matching.max_by.with_index { |entry, index| [entry.sequence, index] }
          end
        end

        # Store a cache entry for a request
        #
        # Replaces the entry for the same representation, or adds a new one.
        # An entry confirmed by an older refresh is discarded when a newer
        # representation of the same selection is already cached.
        #
        # @example
        #   store.store(request, entry)
        #
        # @param request [HTTP::Request]
        # @param entry [Entry]
        # @return [Entry]
        # @api public
        def store(request, entry)
          @monitor.synchronize do
            entries = (@cache[resource_key(request)] ||= [])
            index = entries.index { |existing| same_selection?(existing, entry) }

            if index
              return entries[index] if entries[index].sequence > entry.sequence

              entries[index] = entry
            else
              entries << entry
            end

            entry
          end
        end

        private

        # Compute the resource key shared by every representation of a request
        # @return [String]
        # @api private
        def resource_key(request)
          format("%s %s", request.verb, request.uri)
        end

        # Whether two entries describe the same selected representation
        # @return [Boolean]
        # @api private
        def same_selection?(first, second)
          names = first.vary_headers
          return false unless names == second.vary_headers

          first.selection_fingerprint(names) == second.selection_fingerprint(names)
        end
      end
    end
  end
end
