# frozen_string_literal: true

require "monitor"

module HTTP
  module Features
    class Caching < Feature
      # Coordinates single-flight refreshes when coalescing is enabled.
      #
      # Holds the registry of in-flight refreshes and their monotonic ordering
      # tokens. Concurrent reads of the same representation share one upstream
      # exchange (driven by {SharedRefresh}), each with an independent deadline
      # and stale-cache permission.
      class Coalescer
        # @param store [#lookup, #store] the shared cache store
        # @param wait [Numeric, nil] default per-read deadline in seconds
        # @param conditional_builder [#call] builds a conditional revalidation
        #   request from (request, entry)
        # @param sanitizer [#call] strips cache-private headers from a request
        def initialize(store:, wait:, conditional_builder:, sanitizer:)
          @store = store
          @wait = wait
          @conditional_builder = conditional_builder
          @sanitizer = sanitizer
          @in_flight = {}
          @sequence = 0
          @guard = Monitor.new
        end

        # Revalidate a stale entry, sharing the exchange with compatible reads
        #
        # @param entry [Entry] the stale cached representation
        # @param request [HTTP::Request] the current read
        # @param exchange [#call] performs a request upstream and returns a response
        # @return [HTTP::Response]
        def revalidate(entry, request, exchange)
          key = revalidation_key(entry)
          refresh = acquire(key, exchange) { @conditional_builder.call(request, entry) }
          outcome = refresh.wait(wait_for(request))
          return handle_failure(entry, request, outcome.error) if outcome.failed?

          response = outcome.response

          return serve_revalidated(entry, response, request, refresh.sequence) if response.status.not_modified?

          serve_or_fetch(response, refresh, request, exchange)
        end

        private

        # Join an in-flight refresh for the key or start a shared one
        # @return [SharedRefresh]
        def acquire(key, exchange, &request_builder)
          @guard.synchronize do
            @in_flight[key] ||= begin
              sequence = next_sequence
              SharedRefresh.new(
                key:         key,
                request:     request_builder.call,
                sequence:    sequence,
                exchange:    exchange,
                on_response: ->(response) { cache_shared(response, sequence) },
                on_complete: -> { unregister(key) }
              )
            end
          end
        end

        # Reuse a shared 304 to serve the cached representation to every reader
        # @return [HTTP::Response]
        def serve_revalidated(entry, response, request, sequence)
          @guard.synchronize do
            entry.update_headers!(response.headers)
            entry.revalidate!
            entry.sequence = sequence
            @store.store(request, entry)
          end

          cached_response(entry, request)
        end

        # Share a 200 body when the request selects the same representation,
        # otherwise coalesce a fetch of the representation this read is missing
        # @return [HTTP::Response]
        def serve_or_fetch(response, refresh, request, exchange)
          names = vary_header_names(response)

          return shared_response(response, request) if same_headers?(refresh.request, request, names)

          fetch_missing(request, names, exchange)
        end

        # Coalesce a fetch of a specific representation once Vary is known
        # @return [HTTP::Response]
        def fetch_missing(request, names, exchange)
          key = representation_key(request, names)
          refresh = acquire(key, exchange) { @sanitizer.call(request) }
          outcome = refresh.wait(wait_for(request))

          return handle_failure(@store.lookup(request), request, outcome.error) if outcome.failed?

          shared_response(outcome.response, request)
        end

        # Cache a fully read shared response under its refresh sequence
        # @return [void]
        def cache_shared(response, sequence)
          return if response.status.not_modified?
          return unless cacheable_response?(response)

          @guard.synchronize do
            entry = build_entry(response, response.body.to_s)
            entry.sequence = sequence
            @store.store(response.request, entry)
          end
        end

        # Serve a stale entry when this read permits it, otherwise re-raise
        # @return [HTTP::Response]
        def handle_failure(entry, request, error)
          return cached_response(entry, request) if entry && allows_stale?(request)

          raise error
        end

        # Whether the given request headers match over the supplied names
        # @return [Boolean]
        def same_headers?(leader_request, request, names)
          names.all? { |name| leader_request.headers[name] == request.headers[name] }
        end

        # Parse a response's Vary header into canonical request header names
        # @return [Array<String>]
        def vary_header_names(response)
          response.headers.get(Headers::VARY).flat_map { |value| value.split(",") }
                       .map(&:strip).reject(&:empty?)
                       .map { |name| Headers.normalizer.call(name) }
        end

        # Whether this specific read accepts a stale response after a failure
        # @return [Boolean]
        def allows_stale?(request)
          String(request.headers[Headers::CACHE_CONTROL])
          .downcase.split(/[\s,]+/)
          .any? { |directive| directive.start_with?("max-stale") }
        end

        # The per-read deadline, overriding the default via a request header
        # @return [Numeric, nil]
        def wait_for(request)
          override = request.headers[Caching::WAIT_HEADER]
          return Float(override) if override

          @wait
        end

        # Allocate the next monotonic refresh ordering token
        # @return [Integer]
        def next_sequence
          @sequence += 1
        end

        # Remove a finished refresh from the in-flight registry
        # @return [void]
        def unregister(key)
          @guard.synchronize { @in_flight.delete(key) }
        end

        # Key used to coalesce revalidations of one cached entry
        # @return [String]
        def revalidation_key(entry)
          "revalidate:#{entry.object_id}"
        end

        # Key used to coalesce fetches of one selected representation
        # @return [String]
        def representation_key(request, names)
          fingerprint = names.map { |name| "#{name}=#{request.headers[name].inspect}" }.join("&")
          "fetch:#{request.verb} #{request.uri}:#{fingerprint}"
        end

        # Build a cache entry from a fully read shared response
        # @return [Entry]
        def build_entry(response, body_string)
          Entry.new(
            status:          response.code,
            version:         response.version,
            headers:         response.headers.dup,
            proxy_headers:   response.proxy_headers,
            body:            body_string,
            request_uri:     response.uri,
            stored_at:       Time.now,
            request_headers: response.request.headers.dup
          )
        end

        # Whether a shared response is eligible for caching
        # @return [Boolean]
        def cacheable_response?(response)
          return false if response.status < 200
          return false if response.status >= 400

          directives = String(response.headers[Headers::CACHE_CONTROL]).downcase.split(",").map(&:strip)
          return false if directives.include?("no-store")

          directives.any? { |d| d.start_with?("max-age=") } ||
            response.headers.include?(Headers::EXPIRES) ||
            response.headers.include?(Headers::ETAG) ||
            response.headers.include?(Headers::LAST_MODIFIED)
        end

        # Build a response backed by a cached entry
        # @return [HTTP::Response]
        def cached_response(entry, request)
          Response.new(
            status:        entry.status,
            version:       entry.version,
            headers:       entry.headers,
            proxy_headers: entry.proxy_headers,
            body:          entry.body,
            request:       request
          ).extend(Caching::CacheSourced)
        end

        # Build an independently consumable response from a shared body
        # @return [HTTP::Response]
        def shared_response(shared, request)
          Response.new(
            status:        shared.code,
            version:       shared.version,
            headers:       shared.headers.dup,
            proxy_headers: shared.proxy_headers,
            body:          shared.body.to_s,
            request:       request
          ).extend(Caching::CacheSourced)
        end
      end
    end
  end
end
