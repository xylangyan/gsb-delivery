# frozen_string_literal: true

require "time"

module HTTP
  module Features
    class Caching < Feature
      # A cached response entry with freshness logic
      class Entry
        # The HTTP status code
        #
        # @example
        #   entry.status # => 200
        #
        # @return [Integer] the HTTP status code
        # @api public
        attr_reader :status

        # The HTTP version
        #
        # @example
        #   entry.version # => "1.1"
        #
        # @return [String] the HTTP version
        # @api public
        attr_reader :version

        # The response headers
        #
        # @example
        #   entry.headers
        #
        # @return [HTTP::Headers] the response headers
        # @api public
        attr_reader :headers

        # The proxy headers from the original response
        #
        # @example
        #   entry.proxy_headers
        #
        # @return [HTTP::Headers] the proxy headers
        # @api public
        attr_reader :proxy_headers

        # The response body as a string
        #
        # @example
        #   entry.body # => "<html>...</html>"
        #
        # @return [String] the response body
        # @api public
        attr_reader :body

        # The URI of the original request
        #
        # @example
        #   entry.request_uri
        #
        # @return [HTTP::URI] the request URI
        # @api public
        attr_reader :request_uri

        # When the response was stored
        #
        # @example
        #   entry.stored_at
        #
        # @return [Time] when the response was stored
        # @api public
        attr_reader :stored_at

        # The request headers that selected this representation
        #
        # @example
        #   entry.request_headers["Accept-Language"]
        #
        # @return [HTTP::Headers]
        # @api public
        attr_reader :request_headers

        # Ordering token of the refresh that confirmed this entry.
        #
        # A higher value means a more recently initiated refresh, so a late
        # response from an older refresh can never replace a newer confirmed
        # representation.
        #
        # @example
        #   entry.sequence # => 2
        #
        # @return [Integer]
        # @api public
        attr_accessor :sequence

        # The Vary wildcard: a response that varies on every request
        WILDCARD = "*"

        # Create a new cache entry
        #
        # @example
        #   Entry.new(status: 200, version: "1.1", headers: headers,
        #             proxy_headers: proxy_headers, body: "hello",
        #             request_uri: uri, stored_at: Time.now)
        #
        # @param status [Integer]
        # @param version [String]
        # @param headers [HTTP::Headers]
        # @param proxy_headers [HTTP::Headers]
        # @param body [String]
        # @param request_uri [HTTP::URI]
        # @param stored_at [Time]
        # @param request_headers [HTTP::Headers, nil] headers that selected this entry
        # @param sequence [Integer] refresh ordering token
        # @return [Entry]
        # @api public
        def initialize(status:, version:, headers:, proxy_headers:, body:, request_uri:, stored_at:,
                       request_headers: nil, sequence: 0)
          @status          = status
          @version         = version
          @headers         = headers
          @proxy_headers   = proxy_headers
          @body            = body
          @request_uri     = request_uri
          @stored_at       = stored_at
          @request_headers = request_headers || Headers.new
          @sequence        = sequence
        end

        # Whether the cached response is still fresh
        #
        # @example
        #   entry.fresh? # => true
        #
        # @return [Boolean]
        # @api public
        def fresh?
          return false if no_cache?

          ttl = max_age
          return age < ttl if ttl

          expires = expires_at
          return Time.now < expires if expires

          false
        end

        # Reset the stored_at time to now (after successful revalidation)
        #
        # @example
        #   entry.revalidate!
        #
        # @return [Time]
        # @api public
        def revalidate!
          @stored_at = Time.now
        end

        # Merge response headers from a 304 revalidation into the stored entry
        #
        # @example
        #   entry.update_headers!(response.headers)
        #
        # @param response_headers [HTTP::Headers]
        # @return [void]
        # @api public
        def update_headers!(response_headers)
          response_headers.each { |name, value| @headers[name] = value }
        end

        # The request header names this representation varies on
        #
        # @example
        #   entry.vary_headers # => ["Accept-Language", "Accept-Encoding"]
        #
        # @return [Array<String>] canonical header names
        # @api public
        def vary_headers
          values = headers.get(Headers::VARY).flat_map { |value| value.split(",") }
          values.map(&:strip).reject(&:empty?).map { |name| Headers.normalizer.call(name) }
        end

        # Whether the given request selects this same representation
        #
        # A wildcard Vary never matches; otherwise every header listed by Vary
        # must have the same value as the one that originally selected this
        # entry.
        #
        # @example
        #   entry.matches_request?(request)
        #
        # @param request [HTTP::Request]
        # @return [Boolean]
        # @api public
        def matches_request?(request)
          names = vary_headers
          return false if names.include?(WILDCARD)

          names.all? { |name| request.headers[name] == @request_headers[name] }
        end

        # Fingerprint of the request headers this entry was selected with, over
        # the supplied (possibly newly learned) Vary header names
        #
        # @param names [Array<String>] canonical header names
        # @return [Hash{String => String, nil}]
        # @api public
        def selection_fingerprint(names)
          names.each_with_object({}) { |name, key| key[name] = @request_headers[name] }
        end

        private

        # Age of the entry in seconds
        # @return [Float]
        # @api private
        def age
          Float(Integer(headers[Headers::AGE], exception: false) || 0) + (Time.now - stored_at)
        end

        # max-age value from Cache-Control, if present
        # @return [Integer, nil]
        # @api private
        def max_age
          match = String(headers[Headers::CACHE_CONTROL]).match(/max-age=(\d+)/)
          return unless match

          Integer(match[1])
        end

        # Expiration time from Expires header
        # @return [Time, nil]
        # @api private
        def expires_at
          Time.httpdate(String(headers[Headers::EXPIRES]))
        rescue ArgumentError
          nil
        end

        # Whether the Cache-Control includes no-cache
        # @return [Boolean]
        # @api private
        def no_cache?
          String(headers[Headers::CACHE_CONTROL]).downcase.include?("no-cache")
        end
      end
    end
  end
end
