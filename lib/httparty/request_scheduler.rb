# frozen_string_literal: true

module HTTParty
  # Shared, per-site request scheduling for requests that opt in through the
  # +:scheduler+ option.
  #
  # Sites are identified by scheme, host and port. Each site has its own
  # concurrency limit and FIFO wait queue, so a site that is throttled or slow
  # never blocks requests bound for other sites. Every hop of a redirect is
  # scheduled against the site that hop actually talks to: the previous site's
  # slot is released as soon as the redirect response is fully read.
  class RequestScheduler
    # Per-site bookkeeping. One instance per scheme/host/port key, shared by
    # every thread using the scheduler. All mutations happen while the
    # scheduler's monitor is held.
    class SiteState
      attr_accessor :active, :cooldown_until, :limit
      attr_reader :queue

      def initialize(limit)
        @limit = limit
        @active = 0
        @queue = []
        @cooldown_until = nil
      end
    end

    def initialize
      @sites = {}
      @lock = Mutex.new
      @cond = ConditionVariable.new
    end

    # Key used to distinguish sites: scheme, host and normalized port.
    def self.site_key(uri)
      scheme = (uri.scheme || 'http').to_s.downcase
      port = uri.port || (scheme == 'https' ? 443 : 80)
      [scheme, uri.host.to_s.downcase, port]
    end

    # Wait for a slot on the uri's site and run the given block (the actual
    # network call) while holding it.
    #
    # +deadline+ is a Time marking the end of the whole GET's queue budget:
    # every hop and any retry reuses it. Returns the block's return value.
    # Raises HTTParty::QueueTimeout if the slot cannot be acquired before the
    # deadline.
    def schedule(uri, limit, deadline)
      raise ArgumentError, 'concurrency limit must be a positive integer' unless limit.is_a?(Integer) && limit.positive?

      key = self.class.site_key(uri)
      ticket = Object.new

      @lock.synchronize do
        site = site_for(key, limit)
        site.queue << ticket

        begin
          loop do
            if site.queue.first != ticket || site.active >= site.limit || cooling_down_locked?(site)
              wait_for_turn(site, deadline)
            else
              site.queue.shift
              site.active += 1
              break
            end
          end
        rescue QueueTimeout
          # Drop out of the FIFO queue so the next waiter can take the slot.
          site.queue.delete(ticket)
          @cond.broadcast
          raise
        end
      end

      begin
        yield
      ensure
        release(key)
      end
    end

    # Begin a cooldown on the uri's site, starting now. A later 429 extends an
    # existing cooldown when its retry-after window ends later than the one
    # already in effect.
    def cooldown!(uri, seconds)
      delay = parse_delay(seconds)
      return unless delay

      @lock.synchronize do
        site = @sites[self.class.site_key(uri)] ||= SiteState.new(1)

        new_until = Time.now + delay
        site.cooldown_until = new_until if site.cooldown_until.nil? || new_until > site.cooldown_until
        @cond.broadcast
      end
    end

    # Test/inspection helper: whether the site is currently refusing new
    # requests because of a Retry-After cooldown. With no uri, reports whether
    # any known site is cooling down.
    def cooling_down?(uri = nil)
      @lock.synchronize do
        if uri
          site = @sites[self.class.site_key(uri)]
          site ? cooling_down_locked?(site) : false
        else
          @sites.values.any? { |state| cooling_down_locked?(state) }
        end
      end
    end

    private

    def site_for(key, limit)
      site = @sites[key] ||= SiteState.new(limit)
      site.limit = limit
      site
    end

    def cooling_down_locked?(site)
      !!(site.cooldown_until && site.cooldown_until > Time.now)
    end

    # Wait until the site's queue moves, a slot frees, or the cooldown ends.
    # A cooldown is waited out precisely so requests whose deadline is later
    # wake up exactly when the site opens again; an earlier deadline times out
    # first instead of waiting for the cooldown.
    def wait_for_turn(site, deadline)
      remaining = deadline - Time.now
      raise QueueTimeout, 'request timed out while waiting for a site slot' if remaining <= 0

      wait_time =
        if cooling_down_locked?(site)
          [remaining, site.cooldown_until - Time.now].min
        else
          remaining
        end

      @cond.wait(@lock, wait_time)

      raise QueueTimeout, 'request timed out while waiting for a site slot' if Time.now >= deadline
    end

    def release(key)
      @lock.synchronize do
        site = @sites[key]
        if site
          site.active -= 1
          @cond.broadcast
        end
      end
    end

    def parse_delay(seconds)
      Float(seconds)
    rescue ArgumentError, TypeError
      # Non-numeric values (e.g. an HTTP-date) don't start a cooldown.
      nil
    end
  end
end
