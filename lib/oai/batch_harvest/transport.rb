require 'faraday'

module OAI
  module BatchHarvest
    # Normalized result of one transport handoff. The ledger only needs the
    # real body plus status; the raw address is already on the dispatch record.
    class TransportResponse
      attr_reader :body, :status, :headers, :address

      def initialize(body, status: 200, headers: {}, address: nil)
        @body = body.to_s
        @status = status
        @headers = headers
        @address = address
      end

      def ok?
        status.to_i >= 200 && status.to_i < 300
      end
    end

    # One entry in the transport's own request log. This is corroborating
    # evidence of what the transport actually received; the authoritative
    # dispatch record lives in the {Ledger}.
    class RequestLogEntry
      attr_reader :address, :query, :scope, :batch_id, :attempt, :dispatched_at

      def initialize(address:, scope:, batch_id:, attempt:, dispatched_at:)
        @address = address
        @query = AddressBuilder.parse_query(address)
        @scope = scope
        @batch_id = batch_id
        @attempt = attempt
        @dispatched_at = dispatched_at
      end

      def param(name)
        value = @query[name.to_s]
        value.is_a?(Array) ? value.first : value
      end

      def verb
        param('verb')
      end

      def resumption_token
        param('resumptionToken')
      end

      def to_h
        {
          'address' => @address, 'query' => @query, 'scope' => @scope,
          'batch_id' => @batch_id, 'attempt' => @attempt, 'dispatched_at' => @dispatched_at
        }
      end
    end

    # Transport seam. A transport receives the frozen {DispatchRecord} and the
    # {BatchInfo} (for scope identity) and returns a {TransportResponse}; it may
    # raise to simulate a failed attempt.
    class Transport
      def request(_dispatch, _batch = nil)
        raise NotImplementedError, 'subclass must implement #request'
      end

      # Normalize any supported transport shape into a callable.
      def self.wrap(transport)
        return nil if transport.nil?
        return transport if transport.respond_to?(:request)
        return transport if transport.respond_to?(:call)
        raise ArgumentError, 'transport must respond to #request(dispatch, batch) or #call(dispatch, batch)'
      end
    end

    # Fluent script for one archive scope inside {ScriptedTransport}.
    class ScriptChain
      def initialize(transport, scope)
        @transport = transport
        @scope = scope
      end

      # Queue a successful XML/body page.
      def page(body, status: 200, headers: {})
        @transport.enqueue(@scope, TransportResponse.new(body, status: status, headers: headers))
        self
      end
      alias respond_with page

      # Queue a failed attempt. +error+ may be an Exception instance, an
      # exception class (raised with +message+), or a message string.
      def fail(error = ::RuntimeError, message = 'scripted transport failure')
        spec =
          if error.is_a?(::Exception)
            error
          elsif error.is_a?(::Class) && error.ancestors.include?(::Exception)
            error.new(message)
          else
            ::RuntimeError.new(error.to_s)
          end
        @transport.enqueue(@scope, spec)
        self
      end
      alias error fail

      # Queue a dynamic responder invoked as +call(dispatch, batch)+.
      def then_call(&block)
        @transport.enqueue(@scope, block)
        self
      end
      alias dynamic then_call

      # Queue an OAI-PMH error document (which the page parser turns into an
      # OAI::Exception, i.e. a real protocol-level failed page).
      def oai_error(code:, message: nil)
        message ||= code.to_s
        xml = <<~XML
          <?xml version="1.0" encoding="UTF-8"?>
          <OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">
            <responseDate>2026-12-11T00:00:00Z</responseDate>
            <request verb="ListRecords">http://archive.example/oai</request>
            <error code="#{code}">#{message}</error>
          </OAI-PMH>
        XML
        @transport.enqueue(@scope, TransportResponse.new(xml, status: 200))
        self
      end
    end

    # In-process scripted transport for deterministic segmented-harvest and
    # recovery tests. Scripts are keyed by archive id (falling back to batch id)
    # so two archives sharing a token literal still have independent scripts and
    # request logs.
    class ScriptedTransport < Transport
      attr_reader :requests, :scripts, :handler

      def initialize(scripts: {}, handler: nil, clock: Clock.new)
        @scripts = Hash.new { |hash, key| hash[key] = [] }
        scripts.each { |scope, specs| Array(specs).each { |spec| enqueue(scope, spec) } }
        @handler = handler
        @clock = clock
        @requests = []
        @mutex = Mutex.new
      end

      # Begin a fluent script for an archive/batch scope.
      def for(scope)
        ScriptChain.new(self, scope)
      end
      alias scope for

      def enqueue(scope, spec)
        @scripts[scope.to_s] << spec
      end

      # All requests observed for a scope, in physical order.
      def requests_for(scope)
        @requests.select { |entry| entry.scope == scope.to_s }
      end

      def addresses_for(scope)
        requests_for(scope).map(&:address)
      end

      def request(dispatch, batch = nil)
        archive_scope = scope_for(dispatch, batch)
        candidate_scopes = [archive_scope, dispatch.batch_id.to_s].uniq
        scope = candidate_scopes.find { |candidate| @scripts[candidate]&.any? } || archive_scope
        entry = RequestLogEntry.new(
          address: dispatch.address, scope: scope, batch_id: dispatch.batch_id,
          attempt: dispatch.attempt, dispatched_at: @clock.iso8601
        )
        @mutex.synchronize { @requests << entry }

        spec = next_spec(scope, dispatch, batch)
        case spec
        when ::Exception then raise spec
        when Proc then result = spec.call(dispatch, batch)
        else result = spec
        end

        return result if result.is_a?(TransportResponse)
        TransportResponse.new(result, address: dispatch.address)
      end

      # Number of scripted responses still queued for a scope.
      def pending?(scope)
        @scripts[scope_for_raw(scope)].any?
      end

      private

      def scope_for(dispatch, batch)
        return batch.archive_id.to_s if batch && batch.respond_to?(:archive_id) && batch.archive_id
        return dispatch.archive_id.to_s if dispatch.respond_to?(:archive_id) && dispatch.archive_id
        dispatch.batch_id.to_s
      end

      def scope_for_raw(scope)
        scope.to_s
      end

      def next_spec(scope, dispatch, batch)
        queue = @scripts[scope]
        return queue.shift unless queue.empty?
        return @handler.call(dispatch, batch) if @handler
        raise Error, "ScriptedTransport has no scripted response for scope #{scope.inspect} at #{dispatch.address}"
      end
    end

    # Real HTTP transport backed by Faraday (the same HTTP stack OAI::Client
    # uses). The dispatch address is used verbatim; this layer never rewrites
    # dates or tokens.
    class HttpTransport < Transport
      attr_reader :http, :headers

      def initialize(http: nil, headers: {})
        @headers = headers
        @http = http || Faraday.new { |builder| builder.adapter :net_http }
      end

      def request(dispatch, _batch = nil)
        response = @http.get(dispatch.address) do |req|
          req.headers.merge!(@headers) unless @headers.empty?
        end
        TransportResponse.new(
          response.body,
          status: response.status,
          headers: response.headers.to_h,
          address: dispatch.address
        )
      end
    end

    # Adapter that drives an existing {OAI::Client} while still recording the
    # exact frozen dispatch address. It reuses the client's configured Faraday
    # stack (including test adapters injected via +http:+).
    class OaiClientTransport < Transport
      attr_reader :client

      def initialize(client)
        @client = client
      end

      def self.wrap(client)
        client.is_a?(OAI::Client) ? new(client) : client
      end

      def request(dispatch, _batch = nil)
        body = @client.send(:get, URI.parse(dispatch.address))
        TransportResponse.new(body, address: dispatch.address)
      end
    end
  end
end
