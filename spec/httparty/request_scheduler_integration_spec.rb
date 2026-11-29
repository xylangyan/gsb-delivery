# frozen_string_literal: true

require 'spec_helper'

RSpec.describe 'HTTParty::Request shared scheduling' do
  let(:scheduler) { HTTParty::RequestScheduler.new }
  let(:base_options) do
    { scheduler: scheduler, site_concurrency: 1, queue_timeout: 5 }
  end

  def request_for(url, options = {})
    HTTParty::Request.new(Net::HTTP::Get, url, **base_options.merge(options))
  end

  describe 'validation' do
    it 'requires a positive integer site_concurrency' do
      request = HTTParty::Request.new(
        Net::HTTP::Get, 'http://example.com',
        scheduler: scheduler, queue_timeout: 5
      )
      expect { request.perform }.to raise_error(ArgumentError, /site_concurrency/)
    end

    it 'requires a positive queue_timeout' do
      request = HTTParty::Request.new(
        Net::HTTP::Get, 'http://example.com',
        scheduler: scheduler, site_concurrency: 1, queue_timeout: 0
      )
      expect { request.perform }.to raise_error(ArgumentError, /queue_timeout/)
    end

    it 'accepts the scheduler through the class-level helper' do
      klass = Class.new { include HTTParty }
      klass.request_scheduler(scheduler, concurrency: 2, queue_timeout: 7)

      expect(klass.default_options[:scheduler]).to equal(scheduler)
      expect(klass.default_options[:site_concurrency]).to eq(2)
      expect(klass.default_options[:queue_timeout]).to eq(7)
    end

    it 'rejects objects that are not a RequestScheduler' do
      klass = Class.new { include HTTParty }
      expect { klass.request_scheduler(Object.new) }.to raise_error(ArgumentError)
    end

    it 'turns scheduling off when passed nil' do
      klass = Class.new { include HTTParty }
      klass.request_scheduler(scheduler)
      klass.request_scheduler(nil)

      expect(klass.default_options).not_to have_key(:scheduler)
    end
  end

  describe 'ordinary scheduled requests' do
    it 'performs the GET and releases the site slot afterwards' do
      stub_request(:get, 'http://example.com/data').to_return(status: 200, body: 'hello')

      response = request_for('http://example.com/data').perform

      expect(response.code).to eq(200)
      expect(response.body).to eq('hello')
      state = scheduler.instance_variable_get(:@sites)[HTTParty::RequestScheduler.site_key(URI('http://example.com/data'))]
      expect(state.active).to eq(0)
    end

    it 'still supports chunk callbacks' do
      stub_request(:get, 'http://example.com/stream').to_return(
        status: 200, body: 'chunk-one|chunk-two'
      )
      chunks = []

      request_for('http://example.com/stream').perform { |fragment| chunks << fragment.to_s }

      expect(chunks.join).to eq('chunk-one|chunk-two')
    end
  end

  describe 'redirects' do
    it 'releases the origin slot and queues the next hop on the destination site' do
      stub_request(:get, 'http://a.test/home').to_return(
        status: 301, headers: { location: 'http://b.test/detail' }
      )
      stub_request(:get, 'http://b.test/detail').to_return(status: 200, body: 'detail')

      response = request_for('http://a.test/home').perform
      expect(response.code).to eq(200)

      sites = scheduler.instance_variable_get(:@sites)
      expect(sites[HTTParty::RequestScheduler.site_key(URI('http://a.test'))].active).to eq(0)
      expect(sites[HTTParty::RequestScheduler.site_key(URI('http://b.test'))].active).to eq(0)
      expect(WebMock).to have_requested(:get, 'http://a.test/home').once
      expect(WebMock).to have_requested(:get, 'http://b.test/detail').once
    end

    it 'shares one queue deadline across hops, timing out while queued on the second site' do
      stub_request(:get, 'http://b.test/home').to_return(
        status: 301, headers: { location: 'http://a.test/detail' }
      )
      # No stub for a.test: reaching it would raise WebMock::NetConnectNotAllowedError

      gate = Queue.new
      started = Queue.new
      holder_adapter = proc do |uri, _options|
        fake = double
        allow(fake).to receive(:request) do
          started << :ok
          gate.pop
          Net::HTTPOK.new('1.1', '200', 'OK').tap { |res| def res.body; 'holding'; end }
        end
        fake
      end

      holder = Thread.new do
        request_for('http://a.test/hold', connection_adapter: holder_adapter, queue_timeout: 5).perform
      end
      started.pop

      redirecting = request_for('http://b.test/home', queue_timeout: 0.1)
      expect { redirecting.perform }.to raise_error(HTTParty::QueueTimeout)

      gate << :release
      holder.join
      expect(WebMock).to have_requested(:get, 'http://b.test/home').once
    end
  end

  describe 'header-less disconnect retry' do
    it 're-queues the current hop once and then succeeds' do
      stub_request(:get, 'http://example.com/flaky')
        .to_raise(EOFError.new('gone before headers'))
        .then.to_return(status: 200, body: 'recovered')

      response = request_for('http://example.com/flaky').perform

      expect(response.body).to eq('recovered')
      expect(WebMock).to have_requested(:get, 'http://example.com/flaky').twice
    end

    it 'does not retry more than once for the whole GET' do
      stub_request(:get, 'http://example.com/flaky').to_raise(EOFError.new).then.to_raise(EOFError.new)

      expect { request_for('http://example.com/flaky').perform }.to raise_error(EOFError)
      expect(WebMock).to have_requested(:get, 'http://example.com/flaky').twice
    end

    it 'does not retry once response headers have arrived' do
      response = Net::HTTPOK.new('1.1', '200', 'OK')
      def response.read_body
        raise EOFError, 'body cut off'
      end

      fake_http = double
      call_count = 0
      allow(fake_http).to receive(:request) do |&block|
        call_count += 1
        block.call(response)
      end

      request = request_for(
        'http://example.com/stream',
        connection_adapter: proc { |_uri, _options| fake_http }
      )
      expect { request.perform { |_| } }.to raise_error(EOFError)
      expect(call_count).to eq(1)
    end

    it 'does not retry requests without a scheduler' do
      stub_request(:get, 'http://example.com/plain').to_raise(EOFError.new)

      request = HTTParty::Request.new(Net::HTTP::Get, 'http://example.com/plain')
      expect { request.perform }.to raise_error(EOFError)
      expect(WebMock).to have_requested(:get, 'http://example.com/plain').once
    end
  end

  describe '429 Retry-After cooldown' do
    let(:rate_limited_url) { 'http://limited.test/inventory' }

    it 'returns the 429 response and cools the site down from response completion' do
      stub_request(:get, rate_limited_url).to_return(
        status: [429, 'Too Many Requests'],
        headers: { 'Retry-After' => '1' },
        body: ''
      )

      response = request_for(rate_limited_url).perform

      expect(response.code).to eq(429)
      expect(response.body).to eq('')
      expect(scheduler.cooling_down?(URI(rate_limited_url))).to be(true)
    end

    it 'refuses new requests to the cooled site while other sites keep running' do
      stub_request(:get, rate_limited_url).to_return(
        status: 429, headers: { 'Retry-After' => '1' }, body: ''
      )
      stub_request(:get, 'http://other.test/feed').to_return(status: 200, body: 'fine')

      request_for(rate_limited_url).perform

      queued = request_for('http://limited.test/later', queue_timeout: 0.1)
      expect { queued.perform }.to raise_error(HTTParty::QueueTimeout)

      other = request_for('http://other.test/feed')
      expect(other.perform.code).to eq(200)
    end

    it 'sends a request again once the cooldown elapses' do
      stub_request(:get, rate_limited_url)
        .to_return(status: 429, headers: { 'Retry-After' => '0.2' }, body: '')
        .then.to_return(status: 200, body: 'after cooldown')

      request_for(rate_limited_url).perform
      response = request_for(rate_limited_url, queue_timeout: 5).perform

      expect(response.code).to eq(200)
      expect(scheduler.cooling_down?(URI(rate_limited_url))).to be(false)
    end
  end

  describe 'two-site cross-redirect scenario' do
    def response(klass, code, message, body: '', headers: {})
      klass.new('1.1', code, message).tap do |res|
        res.initialize_http_header(headers.transform_keys(&:to_s))
        res.instance_variable_set(:@read, true)
        def res.body
          @scenario_body
        end
        res.instance_variable_set(:@scenario_body, body)
      end
    end

    it 'isolates the throttled site and retries the header-less hop after cooldown' do
      calls = Hash.new(0)
      counters = Mutex.new
      detail_holding = Queue.new
      disconnect_gate = Queue.new

      fake_connection = proc do |uri, _options|
        fake = double
        allow(fake).to receive(:request) do |_raw, &block|
          host = uri.host
          path = uri.path
          counters.synchronize { calls["#{host}#{path}"] += 1 }

          res =
            case [host, path]
            when ['a.test', '/home']
              response(Net::HTTPMovedPermanently, '301', 'Moved', headers: { 'location' => 'http://b.test/detail' })
            when ['b.test', '/home']
              response(Net::HTTPMovedPermanently, '301', 'Moved', headers: { 'location' => 'http://a.test/detail' })
            when ['a.test', '/detail']
              response(Net::HTTPOK, '200', 'OK', body: 'a-detail')
            when ['b.test', '/detail']
              if counters.synchronize { calls['b.test/detail'] } == 1
                # Hold B's only slot so the inventory request queues behind us,
                # then disconnect before any response headers arrive.
                detail_holding << :ok
                disconnect_gate.pop
                raise EOFError, 'connection gone before headers'
              end
              response(Net::HTTPOK, '200', 'OK', body: 'b-detail-recovered')
            when ['b.test', '/inventory']
              response(Net::HTTPTooManyRequests, '429', 'Too Many', body: '', headers: { 'retry-after' => '0.4' })
            when ['b.test', '/queued']
              response(Net::HTTPOK, '200', 'OK', body: 'should-never-happen')
            when ['a.test', '/other']
              response(Net::HTTPOK, '200', 'OK', body: 'a-other')
            else
              raise "unexpected request to #{host}#{path}"
            end

          block.call(res) if block
          res
        end
        fake
      end

      options = base_options.merge(connection_adapter: fake_connection)

      home_a = Thread.new do
        Thread.current[:result] = HTTParty::Request.new(Net::HTTP::Get, 'http://a.test/home', **options).perform
      rescue StandardError => e
        Thread.current[:error] = e
      end
      home_b = Thread.new do
        Thread.current[:result] = HTTParty::Request.new(Net::HTTP::Get, 'http://b.test/home', **options).perform
      rescue StandardError => e
        Thread.current[:error] = e
      end

      # Wait until home_a's detail attempt holds B's only slot.
      detail_holding.pop

      # The inventory request is now guaranteed to queue behind the held slot.
      inventory = Thread.new do
        Thread.current[:result] = HTTParty::Request.new(Net::HTTP::Get, 'http://b.test/inventory', **options).perform
      rescue StandardError => e
        Thread.current[:error] = e
      end
      sleep 0.1

      # Another B request starts queuing before the 429 is received; its
      # deadline falls inside the cooldown that the 429 will open.
      queued = Thread.new do
        HTTParty::Request.new(
          Net::HTTP::Get, 'http://b.test/queued', **options.merge(queue_timeout: 0.1)
        ).perform
      rescue HTTParty::QueueTimeout => e
        Thread.current[:error] = e
      end
      sleep 0.05

      # Now let the detail attempt fail header-less; inventory goes first (FIFO).
      disconnect_gate << :now

      queued.join
      expect(queued[:error]).to be_a(HTTParty::QueueTimeout)

      # B is cooling down, but A's freed slot keeps serving other collectors.
      other = HTTParty::Request.new(Net::HTTP::Get, 'http://a.test/other', **options).perform
      expect(other.body).to eq('a-other')

      home_a.join
      home_b.join
      inventory.join

      expect(home_a[:error]).to be_nil
      expect(home_a[:result].body).to eq('b-detail-recovered')
      expect(home_b[:error]).to be_nil
      expect(home_b[:result].body).to eq('a-detail')
      expect(inventory[:error]).to be_nil
      expect(inventory[:result].code).to eq(429)
      expect(inventory[:result].body).to eq('')

      counters.synchronize do
        expect(calls['a.test/home']).to eq(1)
        expect(calls['b.test/home']).to eq(1)
        expect(calls['a.test/detail']).to eq(1)
        expect(calls['b.test/detail']).to eq(2)
        expect(calls['b.test/inventory']).to eq(1)
        expect(calls['b.test/queued']).to eq(0)
        expect(calls['a.test/other']).to eq(1)
      end
    end
  end
end
