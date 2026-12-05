# frozen_string_literal: true

require "http"

module GSBArchive
  # One observed redirect exchange, preserving exactly the facts the work order
  # asks for: the capture number, status and raw Location, the actual method and
  # current request URI, the URI used as the base for resolution, the method
  # and URI of the next hop the library constructed, and whether a next hop was
  # followed (with the reason when it was not).
  class HopTrace
    attr_accessor :seq,
                  :capture_id,
                  :receiver,
                  :status,
                  :location_raw,
                  :request_verb,
                  :request_uri,
                  :base_uri,
                  :decision,
                  :next_verb,
                  :next_uri,
                  :resolution_path,
                  :stop_reason,
                  :error_class,
                  :error_message,
                  :body_sha256,
                  :body_bytes,
                  :capture_kind

    def initialize(seq:)
      @seq = seq
      @decision = :pending
      @resolution_path = "HTTP::Request#redirect -> HTTP::URI#join (RFC 3986 via URI.join)"
    end

    def followed!
      @decision = :followed
    end

    def stopped!(reason)
      @decision = :stopped
      @stop_reason = reason
    end

    def to_h
      {
        seq: seq,
        capture_id: capture_id,
        receiver: receiver,
        capture_kind: capture_kind,
        status: status,
        location_raw: location_raw,
        request_method: request_verb,
        current_request_uri: request_uri,
        base_uri_for_location: base_uri,
        decision: decision,
        next_method: next_verb,
        next_uri: next_uri,
        resolution_path: resolution_path,
        stop_reason: stop_reason,
        error_class: error_class,
        error_message: error_message,
        terminal_body_sha256: body_sha256,
        terminal_body_bytes: body_bytes
      }
    end

    # Human-readable before/after action pair for this hop.
    def action_line
      head = "#{seq}. #{request_verb.to_s.upcase} #{request_uri}"
      response = "捕获 #{capture_id} → #{status}"
      response += " Location: #{location_raw.inspect}" if location_raw
      if decision == :followed
        tail = "以基址 #{base_uri} 转向 → 下一跳 #{next_verb.to_s.upcase} #{next_uri}"
      else
        tail = "未发生下一跳：#{stop_reason}"
      end
      "#{head}\n   #{response}\n   #{tail}"
    end
  end

  # Runs one initiation (or one counterfactual experiment) through the library's
  # own Redirector, with the OfflineTransport as the only I/O boundary.
  class ChainReplay
    REDIRECT_CODE_LIST = HTTP::Redirector::REDIRECT_CODES.to_a.sort.join(", ")
    STRICT_SENSITIVE_LIST = HTTP::Redirector::STRICT_SENSITIVE_CODES.to_a.sort.join(", ")
    UNSAFE_VERB_LIST = HTTP::Redirector::UNSAFE_VERBS.map { |v| v.to_s.upcase }.join("/")

    attr_reader :archive, :spec, :strict, :max_hops, :transport, :hops,
                :final_response, :error, :completed, :terminal_capture_id,
                :terminal_request_uri, :terminal_body_sha256

    def initialize(archive, spec, registry:, strict: nil, max_hops: nil)
      @archive = archive
      @spec = spec
      @strict =
        if strict.nil?
          spec.respond_to?(:strict) && !spec.strict.nil? ? spec.strict : HTTP::Redirector.new.strict
        else
          strict
        end
      @max_hops =
        if max_hops.nil?
          spec.respond_to?(:max_hops) && spec.max_hops ? spec.max_hops : HTTP::Redirector.new.max_hops
        else
          max_hops
        end
      @transport = OfflineTransport.new(
        archive, spec.routes, registry: registry,
        actor_id: spec.id, real_run: spec.respond_to?(:real) ? spec.real : true
      )
      @hops = []
      @completed = false
    end

    def run
      initial_request = HTTP::Request.new(verb: @spec.verb, uri: @spec.uri)
      first_response = @transport.exchange(initial_request)
      record_exchange(initial_request, first_response)

      redirector = HTTP::Redirector.new(
        strict: @strict,
        max_hops: @max_hops,
        on_redirect: method(:on_redirect)
      )

      begin
        @final_response = redirector.perform(initial_request, first_response) do |next_request|
          response = @transport.exchange(next_request)
          record_exchange(next_request, response)
          response
        end
        @completed = true
        close_terminal_hop(@hops.last)
      rescue HTTP::StateError,
             HTTP::Redirector::TooManyRedirectsError,
             HTTP::Redirector::EndlessRedirectError => error
        @completed = false
        @error = error
        close_failed_hop(@hops.last, error)
      end

      self
    end

    def final_url
      @terminal_request_uri || @spec.uri
    end

    def request_calls
      @transport.calls
    end

    def to_h
      {
        scenario: @spec.to_h,
        effective_strict: @strict,
        effective_max_hops: @max_hops,
        completed: @completed,
        terminal_capture_id: @terminal_capture_id,
        final_url: final_url,
        terminal_body_sha256: @terminal_body_sha256,
        request_calls: @transport.calls,
        error_class: @error&.class&.name,
        error_message: @error&.message,
        hops: @hops.map(&:to_h)
      }
    end

    private

    def record_exchange(request, response)
      capture = @archive.capture(capture_id_for(response, request))
      hop = HopTrace.new(seq: @hops.size + 1)
      hop.capture_id = capture.id
      hop.receiver = capture.receiver
      hop.capture_kind = capture.kind
      hop.status = response.code
      location_values = response.headers.get(HTTP::Headers::LOCATION)
      hop.location_raw = location_values.empty? ? nil : location_values.join
      hop.request_verb = request.verb
      hop.request_uri = request.uri.to_s
      # The library resolves each Location with `@request.uri.join(uri)`, so the
      # current request URI is exactly the base URI used at the turn.
      hop.base_uri = request.uri.to_s
      hop.body_sha256 = capture.body_sha256
      hop.body_bytes = capture.body&.bytesize
      @hops << hop
    end

    # The Response is built by the double with the capture's id recoverable from
    # the transport call log; key the last call by the request identity.
    def capture_id_for(response, request)
      call = @transport.calls.reverse.find { |c| c[:uri] == request.uri.to_s && c[:verb] == request.verb.to_s.upcase }
      call&.fetch(:capture_id) || raise("no capture call recorded for #{request.inspect}")
    end

    # Fires inside Redirector#follow_redirects after `redirect_to` has built the
    # new request (verb/URI already decided by the library policy).
    def on_redirect(response, next_request)
      hop = @hops.last
      hop.followed!
      hop.next_verb = next_request.verb
      hop.next_uri = next_request.uri.to_s
    end

    def close_terminal_hop(hop)
      @terminal_capture_id = hop.capture_id
      @terminal_request_uri = hop.request_uri
      @terminal_body_sha256 = hop.body_sha256
      return if hop.status && HTTP::Redirector::REDIRECT_CODES.include?(hop.status)

      hop.stopped!(
        "响应状态 #{hop.status} 不在 Redirector::REDIRECT_CODES=[#{REDIRECT_CODE_LIST}] 中，" \
        "重定向链在本跳自然结束，返回最终正文"
      )
    end

    def close_failed_hop(hop, error)
      hop.stopped!(failure_reason(error, hop))
      hop.error_class = error.class.name
      hop.error_message = error.message
    end

    def failure_reason(error, hop)
      case error
      when HTTP::StateError
        if @strict && hop.request_verb && HTTP::Redirector::UNSAFE_VERBS.include?(hop.request_verb) &&
           HTTP::Redirector::STRICT_SENSITIVE_CODES.include?(hop.status)
          "strict=true 策略拦截：当前方法 #{hop.request_verb.to_s.upcase} 属于 UNSAFE_VERBS=[#{UNSAFE_VERB_LIST}]，" \
          "状态 #{hop.status} 属于 STRICT_SENSITIVE_CODES=[#{STRICT_SENSITIVE_LIST}]；" \
          "Redirector#redirect_to 抛出 #{error.class.name}（#{error.message}），" \
          "下一跳请求未构造、跟随块未调用——替身调用记录中只有初始请求 #{hop.request_verb.to_s.upcase} #{hop.request_uri}，" \
          "因此题述的那个 GET 本次没有发出"
        else
          "Redirector 抛出 #{error.class.name}：#{error.message}；下一跳未发生"
        end
      when HTTP::Redirector::TooManyRedirectsError
        "达到 max_hops=#{@max_hops} 上限（visited 长度 > max_hops），Redirector 抛出 #{error.class.name}；下一跳未发生"
      else
        "Redirector 终止链：#{error.class.name}（#{error.message}）；下一跳未发生"
      end
    end
  end
end
