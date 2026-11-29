# frozen_string_literal: true

require 'spec_helper'

RSpec.describe HTTParty::RequestScheduler do
  let(:uri) { URI('http://example.com/path') }
  let(:other_uri) { URI('http://other.example.net/path') }

  def deadline_in(seconds)
    Time.now + seconds
  end

  # Runs the block in a thread, capturing its result or the error it raised.
  def spawn_thread
    Thread.new do
      begin
        Thread.current[:result] = yield
      rescue StandardError => e
        Thread.current[:error] = e
      end
    end
  end

  def join_thread(thread)
    thread.join
    [thread[:result], thread[:error]]
  end

  def wait_until(timeout = 2)
    deadline = Time.now + timeout
    loop do
      return if yield
      raise 'wait timed out' if Time.now >= deadline

      sleep 0.01
    end
  end

  def site_state(scheduler, uri)
    scheduler.instance_variable_get(:@sites)[described_class.site_key(uri)]
  end

  describe '.site_key' do
    it 'distinguishes sites by scheme, host and port' do
      uris = [
        URI('http://example.com/'),
        URI('https://example.com/'),
        URI('http://example.com:8080/'),
        URI('http://other.com/')
      ]

      expect(uris.map { |u| described_class.site_key(u) }.uniq.count).to eq(4)
    end

    it 'fills in default ports and lower-cases scheme and host' do
      expect(described_class.site_key(URI('HTTP://EXAMPLE.com'))).to eq(['http', 'example.com', 80])
      expect(described_class.site_key(URI('https://EXAMPLE.com'))).to eq(['https', 'example.com', 443])
    end
  end

  describe '#schedule' do
    it 'runs the block while holding a slot and returns its result' do
      scheduler = described_class.new
      result = scheduler.schedule(uri, 1, deadline_in(1)) { :done }
      expect(result).to eq(:done)
    end

    it 'rejects non-positive concurrency limits' do
      scheduler = described_class.new
      expect { scheduler.schedule(uri, 0, deadline_in(1)) {} }.to raise_error(ArgumentError)
      expect { scheduler.schedule(uri, 1.5, deadline_in(1)) {} }.to raise_error(ArgumentError)
    end

    it 'keeps concurrent calls at the site limit' do
      scheduler = described_class.new
      max_seen = 0
      mutex = Mutex.new
      gate = Queue.new

      threads = 4.times.map do
        spawn_thread do
          scheduler.schedule(uri, 2, deadline_in(5)) do
            mutex.synchronize { max_seen = [max_seen, site_state(scheduler, uri).active].max }
            gate.pop
          end
        end
      end

      wait_until { mutex.synchronize { max_seen } == 2 }
      expect(site_state(scheduler, uri).active).to eq(2)

      4.times { gate << :continue }
      threads.each do |thread|
        result, error = join_thread(thread)
        expect(error).to be_nil
        expect(result).to eq(:continue)
      end
      expect(max_seen).to eq(2)
      expect(site_state(scheduler, uri).active).to eq(0)
    end

    it 'serves the same site FIFO in enqueue order' do
      scheduler = described_class.new
      order = []
      first_gate = Queue.new
      holder_started = Queue.new

      holder = spawn_thread do
        scheduler.schedule(uri, 1, deadline_in(5)) do
          order << :holder
          holder_started << :ok
          first_gate.pop
        end
      end
      holder_started.pop

      waiters = [:first, :second].map do |name|
        spawn_thread do
          scheduler.schedule(uri, 1, deadline_in(5)) { order << name }
        end
      end
      sleep 0.1

      first_gate << :release
      waiters.each { |thread| expect(join_thread(thread)[1]).to be_nil }
      expect(join_thread(holder)[1]).to be_nil

      expect(order).to eq([:holder, :first, :second])
    end

    it 'does not let a blocked site stall another site' do
      scheduler = described_class.new
      blocked_gate = Queue.new
      blocker_started = Queue.new

      blocker = spawn_thread do
        scheduler.schedule(uri, 1, deadline_in(5)) do
          blocker_started << :ok
          blocked_gate.pop
        end
      end
      blocker_started.pop

      other = spawn_thread do
        scheduler.schedule(other_uri, 1, deadline_in(5)) { :other_site }
      end
      result, error = join_thread(other)
      expect(error).to be_nil
      expect(result).to eq(:other_site)

      blocked_gate << :release
      expect(join_thread(blocker)[1]).to be_nil
    end

    it 'releases the slot when the block raises' do
      scheduler = described_class.new
      expect do
        scheduler.schedule(uri, 1, deadline_in(1)) { raise EOFError }
      end.to raise_error(EOFError)

      finished = false
      scheduler.schedule(uri, 1, deadline_in(1)) { finished = true }
      expect(finished).to be(true)
    end

    it 'raises QueueTimeout when the deadline passes while waiting' do
      scheduler = described_class.new
      gate = Queue.new
      holder_started = Queue.new

      holder = spawn_thread do
        scheduler.schedule(uri, 1, deadline_in(5)) do
          holder_started << :ok
          gate.pop
        end
      end
      holder_started.pop

      waiter = spawn_thread do
        scheduler.schedule(uri, 1, deadline_in(0.1)) { flunk('block must not run on timeout') }
      end
      _result, error = join_thread(waiter)
      expect(error).to be_a(HTTParty::QueueTimeout)

      gate << :release
      expect(join_thread(holder)[1]).to be_nil
    end

    it 'removes a timed-out waiter so the next waiter takes the slot' do
      scheduler = described_class.new
      gate = Queue.new
      holder_started = Queue.new

      holder = spawn_thread do
        scheduler.schedule(uri, 1, deadline_in(5)) do
          holder_started << :ok
          gate.pop
        end
      end
      holder_started.pop

      timed_out = spawn_thread { scheduler.schedule(uri, 1, deadline_in(0.05)) {} }
      expect(join_thread(timed_out)[1]).to be_a(HTTParty::QueueTimeout)

      next_one = spawn_thread do
        scheduler.schedule(uri, 1, deadline_in(5)) { :next }
      end
      sleep 0.1
      expect(next_one).to be_alive
      expect(next_one[:error]).to be_nil

      gate << :release
      expect(join_thread(next_one)).to eq([:next, nil])
      expect(join_thread(holder)[1]).to be_nil
    end

    it 'times out even while other requests are still queued ahead' do
      scheduler = described_class.new
      gate = Queue.new
      holder_started = Queue.new

      holder = spawn_thread do
        scheduler.schedule(uri, 1, deadline_in(5)) do
          holder_started << :ok
          gate.pop
        end
      end
      holder_started.pop

      ahead = spawn_thread { scheduler.schedule(uri, 1, deadline_in(5)) { :ahead } }
      short = spawn_thread { scheduler.schedule(uri, 1, deadline_in(0.1)) {} }
      expect(join_thread(short)[1]).to be_a(HTTParty::QueueTimeout)

      gate << :release
      expect(join_thread(ahead)).to eq([:ahead, nil])
      expect(join_thread(holder)[1]).to be_nil
    end
  end

  describe '#cooldown!' do
    it 'blocks new requests until the cooldown elapses' do
      scheduler = described_class.new
      scheduler.cooldown!(uri, 0.25)
      expect(scheduler.cooling_down?(uri)).to be(true)

      started_at = nil
      thread = spawn_thread do
        scheduler.schedule(uri, 1, deadline_in(2)) { started_at = Time.now }
      end
      sleep 0.05
      expect(thread).to be_alive

      expect(join_thread(thread)[1]).to be_nil
      expect(scheduler.cooling_down?(uri)).to be(false)
      expect(started_at).to be >= Time.now - 0.05
    end

    it 'does not cool down other sites' do
      scheduler = described_class.new
      scheduler.cooldown!(uri, 1)
      ran = false
      scheduler.schedule(other_uri, 1, deadline_in(1)) { ran = true }
      expect(ran).to be(true)
      expect(scheduler.cooling_down?(other_uri)).to be(false)
    end

    it 'extends an existing cooldown when the new window ends later' do
      scheduler = described_class.new
      scheduler.cooldown!(uri, 0.1)
      scheduler.cooldown!(uri, 0.6)

      expect(site_state(scheduler, uri).cooldown_until).to be > Time.now + 0.4
    end

    it 'keeps the existing cooldown when the new window ends sooner' do
      scheduler = described_class.new
      scheduler.cooldown!(uri, 0.8)
      longer = site_state(scheduler, uri).cooldown_until
      scheduler.cooldown!(uri, 0.05)

      expect(site_state(scheduler, uri).cooldown_until).to eq(longer)
    end

    it 'times out a waiter whose deadline is inside the cooldown' do
      scheduler = described_class.new
      scheduler.cooldown!(uri, 1)

      thread = spawn_thread do
        scheduler.schedule(uri, 1, deadline_in(0.1)) { flunk('block must not run') }
      end
      expect(join_thread(thread)[1]).to be_a(HTTParty::QueueTimeout)
      expect(scheduler.cooling_down?(uri)).to be(true)
    end

    it 'ignores values it cannot parse as seconds' do
      scheduler = described_class.new
      scheduler.schedule(uri, 1, deadline_in(1)) {}
      scheduler.cooldown!(uri, 'Wed, 21 Oct 2099 07:28:00 GMT')
      expect(scheduler.cooling_down?(uri)).to be(false)
    end
  end
end
