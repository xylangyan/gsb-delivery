# frozen_string_literal: true

require "test_helper"

# A thread-safe fake origin that blocks every exchange until a gate is opened,
# counts upstream requests, and returns scripted responses in call order.
class GatedOrigin
  def initialize(responses, error: nil)
    @mutex = Mutex.new
    @cond = ConditionVariable.new
    @active = 0
    @count = 0
    @responses = responses
    @error = error
    @open = false
    @requests = []
  end

  attr_reader :count, :requests

  def call(request)
    @mutex.synchronize do
      @active += 1
      @requests << request
      @cond.broadcast
      @cond.wait(@mutex) until @open
      @active -= 1
      index = @count
      @count += 1
      raise @error if @error

      build(request, @responses.fetch(index) { @responses.last })
    end
  end

  def wait_for_active(number, timeout: 2)
    deadline = Time.now + timeout
    @mutex.synchronize do
      @cond.wait(@mutex, 0.01) until @active >= number || Time.now >= deadline
    end
  end

  def open!
    @mutex.synchronize do
      @open = true
      @cond.broadcast
    end
  end

  private

  def build(request, spec)
    HTTP::Response.new(
      status:        spec[:status],
      version:       "1.1",
      headers:       spec.fetch(:headers, {}),
      proxy_headers: {},
      body:          spec.fetch(:body, ""),
      request:       request
    )
  end
end

class HTTPFeaturesCachingCoalesceTest < Minitest::Test
  cover "HTTP::Features::Caching*"

  DIRECTORY = "https://example.test/directory"
  FRENCH_BODY = "annuaire-français\n"

  def store
    @store ||= HTTP::Features::Caching::InMemoryStore.new
  end

  def feature(wait: 5)
    @feature ||= HTTP::Features::Caching.new(store: store, coalesce: true, wait: wait)
  end

  def request_for(headers = {})
    HTTP::Request.new(verb: :get, uri: DIRECTORY, headers: headers)
  end

  def response_for(request, status:, headers:, body:)
    HTTP::Response.new(
      status: status, version: "1.1", headers: headers,
      proxy_headers: {}, body: body, request: request
    )
  end

  # Seed a stale French entry selected by Accept-Language: fr
  def seed_stale_french!
    request = request_for("Accept-Language" => "fr")
    response = response_for(
      request,
      status:  200,
      headers: { "ETag" => '"fr-v1"', "Cache-Control" => "max-age=0" },
      body:    FRENCH_BODY
    )
    feature.wrap_response(response)
    request
  end

  # Run several readers concurrently against one origin and collect outcomes
  def run_concurrently(origin, readers)
    threads = readers.map do |name, headers|
      Thread.new do
        response = feature.around_request(request_for(headers)) { |req| origin.call(req) }
        [name, :ok, response.code, response.body.to_s]
      rescue => error
        [name, :raised, error.class]
      end
    end
    # Coalescing funnels every reader through one worker, hence one origin call
    origin.wait_for_active(1)
    origin.open!
    threads.each(&:join).map(&:value)
  end

  # -- feature configuration --

  def test_coalesce_is_disabled_by_default
    refute_predicate HTTP::Features::Caching.new, :coalesce?
  end

  def test_coalesce_can_be_enabled_and_exposes_wait
    caching = HTTP::Features::Caching.new(coalesce: true, wait: 7)

    assert_predicate caching, :coalesce?
    assert_equal 7, caching.wait
  end

  def test_without_coalescing_each_read_makes_its_own_upstream_request
    non_coalesced = HTTP::Features::Caching.new(store: store, coalesce: false)
    request = request_for("Accept-Language" => "fr")
    response = response_for(
      request,
      status:  200,
      headers: { "ETag" => '"fr-v1"', "Cache-Control" => "max-age=0" },
      body:    FRENCH_BODY
    )
    non_coalesced.wrap_response(response)

    origin = GatedOrigin.new([
      { status: 304, headers: { "ETag" => '"fr-v1"', "Cache-Control" => "max-age=0" } },
      { status: 304, headers: { "ETag" => '"fr-v1"', "Cache-Control" => "max-age=0" } }
    ])

    threads = Array.new(2) do
      Thread.new do
        request = request_for("Accept-Language" => "fr")
        non_coalesced.around_request(request) { |req| origin.call(req) }
      end
    end
    origin.wait_for_active(2)
    origin.open!
    results = threads.each(&:join).map { |thread| thread.value.body.to_s }

    assert_equal 2, origin.count
    assert_equal [FRENCH_BODY, FRENCH_BODY], results
  end

  # -- shared 304 revalidation --

  def test_concurrent_reads_share_a_single_conditional_request_on_304
    seed_stale_french!
    origin = GatedOrigin.new([
      { status: 304, headers: { "ETag" => '"fr-v1"', "Cache-Control" => "max-age=0" } }
    ])

    outcomes = run_concurrently(
      origin,
      a: { "Accept-Language" => "fr", "Accept-Encoding" => "gzip" },
      b: { "Accept-Language" => "fr", "Accept-Encoding" => "identity" }
    )

    assert_equal 1, origin.count
    assert_equal [:a, :ok, 200, FRENCH_BODY], outcomes.find { |name,| name == :a }
    assert_equal [:b, :ok, 200, FRENCH_BODY], outcomes.find { |name,| name == :b }
  end

  def test_an_early_waiter_leaving_does_not_cancel_the_shared_request
    seed_stale_french!
    origin = GatedOrigin.new([
      { status: 304, headers: { "ETag" => '"fr-v1"', "Cache-Control" => "max-age=0" } }
    ])

    early = Thread.new do
      request = request_for(
        "Accept-Language" => "fr",
        "X-Cache-Wait-Seconds" => "0.02"
      )
      feature.around_request(request) { |req| origin.call(req) }
      :unexpected_success
    rescue HTTP::TimeoutError
      :timed_out
    end

    late = Thread.new do
      request = request_for("Accept-Language" => "fr")
      response = feature.around_request(request) { |req| origin.call(req) }
      response.body.to_s
    end

    origin.wait_for_active(1)
    early.join
    origin.wait_for_active(1)
    origin.open!

    assert_equal :timed_out, early.value
    assert_equal FRENCH_BODY, late.value
    assert_equal 1, origin.count
  end

  def test_each_reader_keeps_its_own_deadline
    seed_stale_french!
    origin = GatedOrigin.new([
      { status: 304, headers: { "ETag" => '"fr-v1"', "Cache-Control" => "max-age=0" } }
    ])

    outcomes = {}
    impatient = Thread.new do
      request = request_for(
        "Accept-Language" => "fr",
        "X-Cache-Wait-Seconds" => "0.02"
      )
      feature.around_request(request) { |req| origin.call(req) }
      outcomes[:impatient] = :unexpected_success
    rescue HTTP::TimeoutError
      outcomes[:impatient] = :timed_out
    end
    patient = Thread.new do
      request = request_for(
        "Accept-Language" => "fr",
        "X-Cache-Wait-Seconds" => "5"
      )
      response = feature.around_request(request) { |req| origin.call(req) }
      outcomes[:patient] = response.body.to_s
    end

    origin.wait_for_active(1)
    sleep 0.1 # let the impatient reader's 20ms deadline elapse
    origin.open!
    impatient.join
    patient.join

    assert_equal :timed_out, outcomes[:impatient]
    assert_equal FRENCH_BODY, outcomes[:patient]
    assert_equal 1, origin.count
  end

  def test_the_per_read_wait_header_is_never_sent_upstream
    seed_stale_french!
    origin = GatedOrigin.new([
      { status: 304, headers: { "ETag" => '"fr-v1"', "Cache-Control" => "max-age=0" } }
    ])

    thread = Thread.new do
      request = request_for(
        "Accept-Language" => "fr",
        "X-Cache-Wait-Seconds" => "5"
      )
      feature.around_request(request) { |req| origin.call(req) }
    end
    origin.wait_for_active(1)
    origin.open!
    thread.join

    assert_equal 1, origin.requests.size
    refute_includes origin.requests.first.headers.to_h.keys, "X-Cache-Wait-Seconds"
  end

  # -- Vary changes which request headers distinguish representations --

  def test_reader_missing_its_representation_fetches_its_own_request
    seed_stale_french!
    origin = GatedOrigin.new([
      {
        status:  200,
        headers: { "ETag" => '"fr-v2"', "Cache-Control" => "max-age=0",
                   "Vary" => "Accept-Language, Accept-Encoding" },
        body:    "gzip-annuaire\n"
      },
      {
        status:  200,
        headers: { "ETag" => '"fr-v2-id"', "Cache-Control" => "max-age=0",
                   "Vary" => "Accept-Language, Accept-Encoding" },
        body:    "identity-annuaire\n"
      }
    ])

    outcomes = run_concurrently(
      origin,
      a: { "Accept-Language" => "fr", "Accept-Encoding" => "gzip" },
      b: { "Accept-Language" => "fr", "Accept-Encoding" => "identity" }
    )

    assert_equal 2, origin.count
    assert_equal "gzip-annuaire\n", outcomes.find { |name,| name == :a }.last
    assert_equal "identity-annuaire\n", outcomes.find { |name,| name == :b }.last
  end

  def test_same_encoding_readers_share_one_body_and_each_read_all_bytes
    request = request_for(
      "Accept-Language" => "fr",
      "Accept-Encoding" => "identity"
    )
    response = response_for(
      request,
      status:  200,
      headers: {
        "ETag" => '"old"', "Cache-Control" => "max-age=0",
        "Vary" => "Accept-Language, Accept-Encoding"
      },
      body: "old\n"
    )
    feature.wrap_response(response)

    origin = GatedOrigin.new([
      {
        status:  200,
        headers: { "ETag" => '"new"', "Cache-Control" => "max-age=0",
                   "Vary" => "Accept-Language, Accept-Encoding" },
        body:    "line1\nline2\nline3\n"
      }
    ])

    bodies = {}
    threads = Array.new(2) do |index|
      Thread.new do
        request = request_for(
          "Accept-Language" => "fr",
          "Accept-Encoding" => "identity"
        )
        response = feature.around_request(request) { |req| origin.call(req) }
        bodies[index] = [response.body.to_s, response.body.to_s]
      end
    end
    origin.wait_for_active(1)
    origin.open!
    threads.each(&:join)

    assert_equal 1, origin.count
    bodies.each_value do |first, second|
      assert_equal "line1\nline2\nline3\n", first
      assert_equal first, second
    end
  end

  # -- network failures and per-reader stale permission --

  def test_stale_permission_does_not_leak_between_readers
    seed_stale_french!
    origin = GatedOrigin.new([], error: HTTP::ConnectionError.new("boom"))

    outcomes = run_concurrently(
      origin,
      allowed: { "Accept-Language" => "fr", "Cache-Control" => "max-stale=10" },
      denied:  { "Accept-Language" => "fr" }
    )

    allowed = outcomes.find { |name,| name == :allowed }
    denied = outcomes.find { |name,| name == :denied }

    assert_equal [:allowed, :ok, 200, FRENCH_BODY], allowed
    assert_equal [:denied, :raised, HTTP::ConnectionError], denied
  end

  # -- representation selection and ordering --

  def test_store_keeps_distinct_representations_and_selects_by_request_headers
    build = lambda do |language, body, sequence|
      selected = request_for("Accept-Language" => language)
      HTTP::Features::Caching::Entry.new(
        status: 200, version: "1.1",
        headers: HTTP::Headers.coerce(
          "Vary" => "Accept-Language", "ETag" => %("#{language}"),
          "Cache-Control" => "max-age=0"
        ),
        proxy_headers: HTTP::Headers.coerce({}),
        body: body, request_uri: selected.uri, stored_at: Time.now,
        request_headers: selected.headers.dup, sequence: sequence
      )
    end

    store.store(request_for("Accept-Language" => "fr"), build.call("fr", "français", 1))
    store.store(request_for("Accept-Language" => "en"), build.call("en", "english", 1))

    assert_equal "français", store.lookup(request_for("Accept-Language" => "fr")).body
    assert_equal "english", store.lookup(request_for("Accept-Language" => "en")).body
    assert_nil store.lookup(request_for("Accept-Language" => "de"))
  end

  def test_a_late_older_refresh_cannot_replace_a_newer_representation
    request = request_for("Accept-Language" => "fr")
    build = lambda do |sequence, body|
      HTTP::Features::Caching::Entry.new(
        status: 200, version: "1.1",
        headers: HTTP::Headers.coerce("ETag" => %("#{sequence}"), "Cache-Control" => "max-age=0"),
        proxy_headers: HTTP::Headers.coerce({}),
        body: body, request_uri: request.uri, stored_at: Time.now, sequence: sequence
      )
    end

    store.store(request, build.call(2, "newer"))
    store.store(request, build.call(1, "older-late"))

    assert_equal "newer", store.lookup(request).body

    store.store(request, build.call(3, "newest"))

    assert_equal "newest", store.lookup(request).body
  end

  def test_wrap_response_does_not_restore_cache_sourced_responses
    seed_stale_french!
    origin = GatedOrigin.new([
      { status: 304, headers: { "ETag" => '"fr-v1"', "Cache-Control" => "max-age=0" } }
    ])

    response = nil
    thread = Thread.new do
      request = request_for("Accept-Language" => "fr")
      response = feature.around_request(request) { |req| origin.call(req) }
    end
    origin.wait_for_active(1)
    origin.open!
    thread.join

    assert_kind_of HTTP::Response, response
    assert response.is_a?(HTTP::Features::Caching::CacheSourced)
    assert_same response, feature.wrap_response(response)
  end
end

class HTTPFeaturesCachingEntryVaryTest < Minitest::Test
  cover "HTTP::Features::Caching::Entry*"

  def entry(headers:, request_headers: {})
    HTTP::Features::Caching::Entry.new(
      status: 200, version: "1.1",
      headers: HTTP::Headers.coerce(headers),
      proxy_headers: HTTP::Headers.coerce({}),
      body: "body", request_uri: HTTP::URI.parse("https://example.test/"),
      stored_at: Time.now, request_headers: HTTP::Headers.coerce(request_headers)
    )
  end

  def request_with(headers)
    HTTP::Request.new(verb: :get, uri: "https://example.test/", headers: headers)
  end

  def test_vary_headers_returns_canonical_names
    subject = entry(headers: { "Vary" => "accept-language, accept-encoding" })

    assert_equal ["Accept-Language", "Accept-Encoding"], subject.vary_headers
  end

  def test_matches_request_when_all_vary_headers_agree
    subject = entry(
      headers: { "Vary" => "Accept-Language" },
      request_headers: { "Accept-Language" => "fr" }
    )

    assert subject.matches_request?(request_with("Accept-Language" => "fr"))
    refute subject.matches_request?(request_with("Accept-Language" => "en"))
  end

  def test_wildcard_vary_never_matches
    subject = entry(
      headers: { "Vary" => "*" },
      request_headers: { "Accept-Language" => "fr" }
    )

    refute subject.matches_request?(request_with("Accept-Language" => "fr"))
  end

  def test_selection_fingerprint_covers_given_names
    subject = entry(headers: {}, request_headers: { "Accept-Language" => "fr", "Accept-Encoding" => "gzip" })

    fingerprint = subject.selection_fingerprint(["Accept-Language", "Accept-Encoding"])

    assert_equal(
      { "Accept-Language" => "fr", "Accept-Encoding" => "gzip" },
      fingerprint
    )
  end
end
