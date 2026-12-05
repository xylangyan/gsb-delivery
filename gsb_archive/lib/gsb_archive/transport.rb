# frozen_string_literal: true

require "http"

module GSBArchive
  # Raised when the offline double is asked to serve a request that has no
  # scripted capture. The double never opens a socket, so this guard is the
  # hard guarantee that the reconstruction contacts no host.
  class UnexpectedOfflineRequest < StandardError; end

  # Raised when one capture number is claimed by a second real initiation.
  class CaptureReuseError < StandardError; end

  # Process-wide ledger enforcing "同一捕获号只能由一次真实发起使用".
  #
  # Real initiations own their captures: a capture checked out by REQ-A cannot
  # later be checked out as part of REQ-B. Experiment replays (counterfactual
  # runs) may re-read recorded captures in replay mode; those usages are logged
  # separately and never transfer ownership.
  class UseRegistry
    Usage = Struct.new(:capture_id, :actor_id, :kind, :seq, keyword_init: true)

    def initialize
      @real_claims = {}
      @usages = []
      @seq = 0
      @mutex = Mutex.new
    end

    def checkout(capture_id, actor_id, real:)
      @mutex.synchronize do
        if real
          owner = @real_claims[capture_id]
          if owner && owner != actor_id
            raise CaptureReuseError,
                  "捕获号 #{capture_id} 已由真实发起 #{owner} 使用；" \
                  "同一捕获号只能由一次真实发起使用，不能再归属于 #{actor_id}"
          end
          @real_claims[capture_id] = actor_id
        end

        @seq += 1
        @usages << Usage.new(
          capture_id: capture_id,
          actor_id: actor_id,
          kind: real ? :real_initiation : :experiment_replay,
          seq: @seq
        )
      end
    end

    def owner_of(capture_id)
      @real_claims[capture_id]
    end

    def usages_for(capture_id)
      @usages.select { |usage| usage.capture_id == capture_id }
    end

    def all_usages
      @usages.dup
    end

    # Deliberately attempt an illegal second real claim; used by the audit's
    # self-check and by the test suite.
    def reject_second_real_claim(capture_id, first_actor, second_actor)
      checkout(capture_id, first_actor, real: true)
      begin
        checkout(capture_id, second_actor, real: true)
      rescue CaptureReuseError => error
        return error
      end
      raise "expected CaptureReuseError for #{capture_id} reuse by #{second_actor}"
    end
  end

  # In-process stand-in for an HTTP transport. It answers exclusively from
  # scripted synthetic captures and builds real +HTTP::Response+ objects tied
  # to the actual +HTTP::Request+ the library produced.
  class OfflineTransport
    attr_reader :calls, :registry, :actor_id, :real_run

    def initialize(archive, routes, registry:, actor_id:, real_run:)
      @archive = archive
      @routes = routes
      @registry = registry
      @actor_id = actor_id
      @real_run = real_run
      @calls = []
    end

    # @param request [HTTP::Request] the actual request about to be "sent"
    # @return [HTTP::Response] the recorded synthetic response
    def exchange(request)
      route = @routes.find { |binding| binding.matches?(request.verb, request.uri.to_s) }
      unless route
        raise UnexpectedOfflineRequest,
              "离线替身收到未脚本化请求 #{request.inspect}（#{request.verb} #{request.uri}）；" \
              "本次重建只使用本机合成回包，不请求任何主机"
      end

      capture = @archive.capture(route.capture_id)
      @registry.checkout(capture.id, @actor_id, real: @real_run)

      @calls << {
        seq: @calls.size + 1,
        verb: request.verb.to_s.upcase,
        uri: request.uri.to_s,
        capture_id: capture.id,
        status: capture.status,
        location: capture.location
      }

      headers = capture.location ? { HTTP::Headers::LOCATION => capture.location } : {}
      HTTP::Response.new(
        status: capture.status,
        version: "1.1",
        headers: headers,
        body: capture.body || "",
        request: request
      )
    end
  end
end
