# frozen_string_literal: true

require "monitor"

module HTTP
  module Features
    class Caching < Feature
      # Coalesces concurrent refreshes of the same cached representation.
      #
      # The first reader to need a refresh creates a {SharedRefresh}; a
      # dedicated worker thread performs the single upstream exchange while
      # every reader (the first one included) blocks on the result with its
      # own deadline. Because the worker is independent of any individual
      # reader, a reader that gives up early never aborts a refresh that other
      # readers are still waiting on.
      #
      # Waiting, resolution and failure are tracked per reader, so deadlines
      # and stale-cache permissions never leak between independent reads.
      class SharedRefresh
        # Result published to every reader of a shared refresh.
        #
        # Exactly one of {#response} or {#error} is set.
        class Outcome
          # @return [HTTP::Response, nil] the eagerly read shared response
          attr_reader :response

          # @return [Exception, nil] the error raised by the shared exchange
          attr_reader :error

          def initialize(response: nil, error: nil)
            @response = response
            @error = error
          end

          # @return [Boolean] whether the exchange raised or the reader timed out
          def failed?
            !@error.nil?
          end
        end

        # Identity of the representation being refreshed
        # @return [Object]
        attr_reader :key

        # The conditional request actually sent upstream by the worker
        # @return [HTTP::Request]
        attr_reader :request

        # Monotonic ordering token of this refresh
        # @return [Integer]
        attr_reader :sequence

        # Create and immediately start a shared refresh
        #
        # @param key [Object] identity of the representation
        # @param request [HTTP::Request] the request to send upstream
        # @param sequence [Integer] ordering token
        # @param exchange [#call] performs the request and returns a response
        # @param on_response [#call, nil] hook invoked with the frozen response
        # @param on_complete [#call, nil] hook run after publication
        def initialize(key:, request:, sequence:, exchange:, on_response: nil, on_complete: nil)
          @key = key
          @request = request
          @sequence = sequence
          @exchange = exchange
          @on_response = on_response
          @on_complete = on_complete
          @monitor = Monitor.new
          @cond = @monitor.new_cond
          @done = false
          @outcome = nil
          Thread.new { perform }
        end

        # Block until the exchange finishes or this reader's deadline passes
        #
        # Safe to call even if the worker already published: the finished
        # outcome is returned immediately.
        #
        # @param timeout_seconds [Numeric, nil] maximum wait, nil for no limit
        # @return [Outcome] the shared outcome, or a per-reader timeout outcome
        def wait(timeout_seconds)
          deadline = timeout_seconds &&
                     Process.clock_gettime(Process::CLOCK_MONOTONIC) + timeout_seconds

          @monitor.synchronize do
            loop do
              return @outcome if @done

              if deadline
                remaining = deadline - Process.clock_gettime(Process::CLOCK_MONOTONIC)
                return timeout_outcome if remaining <= 0

                @cond.wait(remaining)
              else
                @cond.wait
              end
            end
          end
        end

        private

        # Run the single upstream exchange on the worker thread
        # @return [void]
        def perform
          response = @exchange.call(@request)
          frozen = materialize(response)
          @on_response&.call(frozen)
          publish(Outcome.new(response: frozen))
        rescue Exception => error # rubocop:disable Lint/RescueException
          publish(Outcome.new(error: error))
        ensure
          @on_complete&.call
        end

        # Eagerly read the body so every reader can independently consume all bytes
        # @return [HTTP::Response]
        def materialize(response)
          body = String(response)
          Response.new(
            status:        response.code,
            version:       response.version,
            headers:       response.headers.dup,
            proxy_headers: response.proxy_headers,
            body:          body,
            request:       response.request
          )
        end

        # Build the per-reader outcome used when a deadline elapses first
        # @return [Outcome]
        def timeout_outcome
          Outcome.new(error: TimeoutError.new("shared refresh deadline exceeded"))
        end

        # Publish an outcome and wake every reader
        # @return [Outcome]
        def publish(outcome)
          @monitor.synchronize do
            @outcome = outcome
            @done = true
            @cond.broadcast
          end
          outcome
        end
      end
    end
  end
end
