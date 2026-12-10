# frozen_string_literal: false
require 'monitor'
require 'drb/drb'
require_relative 'rinda'
require 'forwardable'

module Rinda

  ##
  # A TupleEntry is a Tuple (i.e. a possible entry in some Tuplespace)
  # together with expiry and cancellation data.

  class TupleEntry

    include DRbUndumped

    attr_accessor :expires

    ##
    # The acceptance/source number assigned when this original was shelved.
    # Plain TupleEntry objects (used directly by callers) report nil.

    def source
      defined?(@source) ? @source : nil
    end

    ##
    # The fixed identity of this original.  Every real shelving gets its own
    # source number, so equal-valued originals still have distinct identities
    # and must be checked separately.

    def identity
      defined?(@identity) ? @identity : nil
    end

    ##
    # Creates a TupleEntry based on +ary+ with an optional renewer or expiry
    # time +sec+.
    #
    # A renewer must implement the +renew+ method which returns a Numeric,
    # nil, or true to indicate when the tuple has expired.

    def initialize(ary, sec=nil)
      @cancel = false
      @expires = nil
      @tuple = make_tuple(ary)
      @renewer = nil
      renew(sec)
    end

    ##
    # Marks this TupleEntry as canceled.

    def cancel
      @cancel = true
    end

    ##
    # A TupleEntry is dead when it is canceled or expired.

    def alive?
      !canceled? && !expired?
    end

    ##
    # Return the object which makes up the tuple itself: the Array
    # or Hash.

    def value; @tuple.value; end

    ##
    # Returns the canceled status.

    def canceled?; @cancel; end

    ##
    # Has this tuple expired? (true/false).
    #
    # A tuple has expired when its expiry timer based on the +sec+ argument to
    # #initialize runs out.

    def expired?
      return true unless @expires
      return false if @expires > Time.now
      return true if @renewer.nil?
      renew(@renewer)
      return true unless @expires
      return @expires < Time.now
    end

    ##
    # Reset the expiry time according to +sec_or_renewer+.
    #
    # +nil+::    it is set to expire in the far future.
    # +true+::   it has expired.
    # Numeric::  it will expire in that many seconds.
    #
    # Otherwise the argument refers to some kind of renewer object
    # which will reset its expiry time.

    def renew(sec_or_renewer)
      sec, @renewer = get_renewer(sec_or_renewer)
      @expires = make_expires(sec)
    end

    ##
    # Returns an expiry Time based on +sec+ which can be one of:
    # Numeric:: +sec+ seconds into the future
    # +true+::  the expiry time is the start of 1970 (i.e. expired)
    # +nil+::   it is  Tue Jan 19 03:14:07 GMT Standard Time 2038 (i.e. when
    #           UNIX clocks will die)

    def make_expires(sec=nil)
      case sec
      when Numeric
        Time.now + sec
      when true
        Time.at(1)
      when nil
        Time.at(2**31-1)
      end
    end

    ##
    # Retrieves +key+ from the tuple.

    def [](key)
      @tuple[key]
    end

    ##
    # Fetches +key+ from the tuple.

    def fetch(key)
      @tuple.fetch(key)
    end

    ##
    # The size of the tuple.

    def size
      @tuple.size
    end

    ##
    # Creates a Rinda::Tuple for +ary+.

    def make_tuple(ary)
      Rinda::Tuple.new(ary)
    end

    private

    ##
    # Returns a valid argument to make_expires and the renewer or nil.
    #
    # Given +true+, +nil+, or Numeric, returns that value and +nil+ (no actual
    # renewer).  Otherwise it returns an expiry value from calling +it.renew+
    # and the renewer.

    def get_renewer(it)
      case it
      when Numeric, true, nil
        return it, nil
      else
        begin
          return it.renew, it
        rescue Exception
          return it, nil
        end
      end
    end

  end

  ##
  # A TemplateEntry is a Template together with expiry and cancellation data.

  class TemplateEntry < TupleEntry
    ##
    # Matches this TemplateEntry against +tuple+.  See Template#match for
    # details on how a Template matches a Tuple.

    def match(tuple)
      @tuple.match(tuple)
    end

    alias === match

    def make_tuple(ary) # :nodoc:
      Rinda::Template.new(ary)
    end

  end

  ##
  # <i>Documentation?</i>

  class WaitTemplateEntry < TemplateEntry

    attr_reader :found

    ##
    # Optional Port a moved tuple is delivered to.  nil for an ordinary take.

    attr_accessor :port

    ##
    # Acceptance sequence number assigned by the TupleSpace when the request
    # starts waiting.  Lower numbers are served first.

    attr_accessor :sequence

    def initialize(place, ary, expires=nil)
      super(ary, expires)
      @place = place
      @cond = place.new_cond
      @found = nil
      @delivered = false
      @port = nil
      @sequence = nil
    end

    ##
    # A single-position take waiter.  Multi-position tickets override this.

    def ticket?
      false
    end

    ##
    # True once the scheduler has handed a result to this waiter.  Delivery is
    # what makes a fulfillment atomic: the waiting thread never re-searches the
    # bag, so it cannot observe or create an intermediate in/out record.

    def delivered?
      @delivered
    end

    ##
    # Hands +value+ to this waiter and wakes its thread.

    def deliver(value)
      @found = value
      @delivered = true
      signal
    end

    def cancel
      super
      signal
    end

    def wait
      @cond.wait
    end

    def read(tuple)
      @found = tuple
      signal
    end

    def signal
      @place.synchronize do
        @cond.signal
      end
    end

  end

  ##
  # A PositionSpec describes one position of a multi-position ticket.
  #
  # +template+ matches candidate originals by value (Rinda::Template rules).
  # +pinned+ is a fixed original identity: a position that has already fixed
  # the identity of its original may only be satisfied by that exact original,
  # never by a substitute.  +approved+ is a matcher (#===) or callable
  # (#call) that recognizes substitutes an approval also accepts; it is only
  # consulted for positions that have not pinned an identity.

  class PositionSpec

    attr_reader :template, :pinned, :approval

    ##
    # Coerces a plain template or an options Hash into a PositionSpec.

    def self.coerce(arg)
      if arg.is_a?(Hash) && arg.key?(:template)
        new(arg[:template], arg[:pinned], arg[:approved])
      else
        new(arg, nil, nil)
      end
    end

    def initialize(template, pinned=nil, approval=nil)
      @template = Rinda::Template.new(template)
      @pinned = pinned
      @approval = approval
    end

    ##
    # True if the live +entry+ can fill this position.  Every check is against
    # an entry that is really alive at this instant, and equal-valued
    # originals are distinct because their identities differ.

    def match_entry?(entry)
      return false unless entry.alive?
      return false unless @template.match(entry)
      if @pinned
        # Identity is fixed: no substitute is allowed, even an approved one.
        return entry.identity == @pinned
      end
      return true if @approval.nil?
      approved?(entry)
    end

    ##
    # True if +entry+ is a substitute recognized by the approval.

    def approved?(entry)
      ap = @approval
      return true if ap.nil?
      return ap === entry if ap.respond_to?(:===) && !ap.is_a?(Proc)
      return ap.call(entry) if ap.respond_to?(:call)
      false
    end

  end

  ##
  # A TicketWaitEntry is a whole requisition waiting on the shelf.  It has
  # several positions and can only be settled as a unit: it is fulfilled only
  # when every position can be paired at the same instant, and each original is
  # assigned to at most one position.

  class TicketWaitEntry < WaitTemplateEntry

    attr_reader :positions

    def initialize(place, positions, sequence, expires=nil, port=nil)
      @positions = positions
      super(place, Array.new(positions.size), expires)
      @sequence = sequence
      @port = port
    end

    def ticket?
      true
    end

    def size
      @positions.size
    end

    ##
    # Returns one complete, aligned assignment of distinct entries from
    # +available+, or nil if no assignment can pair every position.  This uses
    # full backtracking, so it is sound: a nil result really means infeasible
    # even when several positions accept overlapping originals.

    def plan(available)
      chosen = []
      chosen if fill(@positions, available, {}, chosen)
    end

    ##
    # Enumerates every complete assignment for this ticket against
    # +available+.  Each plan is an aligned array of distinct entries; an entry
    # never appears twice in one plan.  The scheduler uses this when an early
    # ticket has several valid plans, so it can prefer a plan that still lets
    # the earliest-accepted later ticket finish too.

    def all_plans(available)
      results = []
      assemble(@positions, available, {}, [], results)
      results
    end

    private def fill(positions, available, used, chosen)
      return true if positions.empty?
      position = positions.first
      rest = positions.drop(1)
      available.each do |entry|
        next if used.key?(entry.identity)
        next unless position.match_entry?(entry)
        used[entry.identity] = true
        chosen.push(entry)
        return true if fill(rest, available, used, chosen)
        chosen.pop
        used.delete(entry.identity)
      end
      false
    end

    private def assemble(positions, available, used, chosen, results)
      if positions.empty?
        results << chosen.dup
        return
      end
      position = positions.first
      rest = positions.drop(1)
      available.each do |entry|
        next if used.key?(entry.identity)
        next unless position.match_entry?(entry)
        used[entry.identity] = true
        chosen.push(entry)
        assemble(rest, available, used, chosen, results)
        chosen.pop
        used.delete(entry.identity)
      end
    end

  end

  ##
  # A NotifyTemplateEntry is returned by TupleSpace#notify and is notified of
  # TupleSpace changes.  You may receive either your subscribed event or the
  # 'close' event when iterating over notifications.
  #
  # See TupleSpace#notify_event for valid notification types.
  #
  # == Example
  #
  #   ts = Rinda::TupleSpace.new
  #   observer = ts.notify 'write', [nil]
  #
  #   Thread.start do
  #     observer.each { |t| p t }
  #   end
  #
  #   3.times { |i| ts.write [i] }
  #
  # Outputs:
  #
  #   ['write', [0]]
  #   ['write', [1]]
  #   ['write', [2]]

  class NotifyTemplateEntry < TemplateEntry

    ##
    # Creates a new NotifyTemplateEntry that watches +place+ for +event+s that
    # match +tuple+.

    def initialize(place, event, tuple, expires=nil)
      ary = [event, Rinda::Template.new(tuple)]
      super(ary, expires)
      @queue = Thread::Queue.new
      @done = false
    end

    ##
    # Called by TupleSpace to notify this NotifyTemplateEntry of a new event.

    def notify(ev)
      @queue.push(ev)
    end

    ##
    # Retrieves a notification.  Raises RequestExpiredError when this
    # NotifyTemplateEntry expires.

    def pop
      raise RequestExpiredError if @done
      it = @queue.pop
      @done = true if it[0] == 'close'
      return it
    end

    ##
    # Yields event/tuple pairs until this NotifyTemplateEntry expires.

    def each # :yields: event, tuple
      while !@done
        it = pop
        yield(it)
      end
    rescue
    ensure
      cancel
    end

  end

  ##
  # A ShelfEntry is a real shelved original.  Each shelving receives its own
  # source number, and the identity is fixed to that number: two originals with
  # equal tuple values are still different objects and are checked separately.

  class ShelfEntry < TupleEntry

    attr_reader :source, :identity, :written_at

    def initialize(ary, source, sec=nil)
      super(ary, sec)
      @source = source
      @identity = source
      @written_at = Time.now
    end

  end

  ##
  # A WaitQueue keeps take/ticket waiters in strict acceptance order.  Order is
  # what makes scheduling fair and replay-safe: an earlier request is always
  # considered before a later one.

  class WaitQueue

    def initialize
      @list = []
    end

    def push(entry)
      @list.push(entry)
    end

    def delete(entry)
      @list.delete(entry)
    end

    def to_a
      @list.dup
    end

    def has_expires?
      @list.any? { |entry| entry.expires }
    end

    def delete_unless_alive
      dead = @list.reject { |entry| entry.alive? }
      @list -= dead
      dead
    end

  end

  ##
  # TupleBag is an unordered collection of tuples. It is the basis
  # of Tuplespace.

  class TupleBag
    class TupleBin
      extend Forwardable
      def_delegators '@bin', :find_all, :delete_if, :each, :empty?

      def initialize
        @bin = []
      end

      def add(tuple)
        @bin.push(tuple)
      end

      def delete(tuple)
        idx = @bin.rindex(tuple)
        @bin.delete_at(idx) if idx
      end

      def find
        @bin.reverse_each do |x|
          return x if yield(x)
        end
        nil
      end
    end

    def initialize # :nodoc:
      @hash = {}
      @enum = enum_for(:each_entry)
    end

    ##
    # +true+ if the TupleBag to see if it has any expired entries.

    def has_expires?
      @enum.find do |tuple|
        tuple.expires
      end
    end

    ##
    # Add +tuple+ to the TupleBag.

    def push(tuple)
      key = bin_key(tuple)
      @hash[key] ||= TupleBin.new
      @hash[key].add(tuple)
    end

    ##
    # Removes +tuple+ from the TupleBag.

    def delete(tuple)
      key = bin_key(tuple)
      bin = @hash[key]
      return nil unless bin
      bin.delete(tuple)
      @hash.delete(key) if bin.empty?
      tuple
    end

    ##
    # Finds all live tuples that match +template+.
    def find_all(template)
      bin_for_find(template).find_all do |tuple|
        tuple.alive? && template.match(tuple)
      end
    end

    ##
    # Returns every tuple that is currently alive, without removing it.

    def live_entries
      @enum.select { |tuple| tuple.alive? }
    end

    ##
    # Finds a live tuple that matches +template+.

    def find(template)
      bin_for_find(template).find do |tuple|
        tuple.alive? && template.match(tuple)
      end
    end

    ##
    # Finds all tuples in the TupleBag which when treated as templates, match
    # +tuple+ and are alive.

    def find_all_template(tuple)
      @enum.find_all do |template|
        template.alive? && template.match(tuple)
      end
    end

    ##
    # Delete tuples which dead tuples from the TupleBag, returning the deleted
    # tuples.

    def delete_unless_alive
      deleted = []
      @hash.each do |key, bin|
        bin.delete_if do |tuple|
          if tuple.alive?
            false
          else
            deleted.push(tuple)
            true
          end
        end
      end
      deleted
    end

    private
    def each_entry(&blk)
      @hash.each do |k, v|
        v.each(&blk)
      end
    end

    def bin_key(tuple)
      head = tuple[0]
      if head.class == Symbol
        return head
      else
        false
      end
    end

    def bin_for_find(template)
      key = bin_key(template)
      key ? @hash.fetch(key, []) : @enum
    end
  end

  ##
  # The Tuplespace manages access to the tuples it contains,
  # ensuring mutual exclusion requirements are met.
  #
  # The +sec+ option for the write, take, move, read and notify methods may
  # either be a number of seconds or a Renewer object.

  class TupleSpace

    include DRbUndumped
    include MonitorMixin

    ##
    # Creates a new TupleSpace.  +period+ is used to control how often to look
    # for dead tuples after modifications to the TupleSpace.
    #
    # If no dead tuples are found +period+ seconds after the last
    # modification, the TupleSpace will stop looking for dead tuples.

    def initialize(period=60)
      super()
      @bag = TupleBag.new
      @read_waiter = TupleBag.new
      @take_waiter = WaitQueue.new
      @notify_waiter = TupleBag.new
      @period = period
      @keeper = nil
      @source_counter = 0
      @sequence_counter = 0
      @ledger = []
    end

    ##
    # Total number of real shelvings so far.  Each shelving gets its own source
    # number, even when the tuple values are identical.

    attr_reader :source_counter

    ##
    # Total number of waiting requests (tickets and ordinary takes) accepted so
    # far.  Acceptance order drives checkout priority.

    attr_reader :sequence_counter

    ##
    # Adds +tuple+

    def write(tuple, sec=nil)
      synchronize do
        probe = TupleEntry.new(tuple, sec)
        if probe.expired?
          # An already-expired write must not fabricate a shelving.  It may
          # answer a pending read once, but it never enters the bag, never gets
          # a source number, and produces no extra in/out records.
          @read_waiter.find_all_template(probe).each do |template|
            template.read(tuple)
          end
          notify_event('write', tuple)
          notify_event('delete', tuple)
          return probe
        end

        entry = create_entry(tuple, sec)
        @bag.push(entry)
        start_keeper if entry.expires
        @read_waiter.find_all_template(entry).each do |template|
          template.read(tuple)
        end
        notify_event('write', entry.value)
        record_event('write', entry)
        schedule_waiters
        entry
      end
    end

    ##
    # Removes +tuple+

    def take(tuple, sec=nil, &block)
      move(nil, tuple, sec, &block)
    end

    ##
    # Moves +tuple+ to +port+.  An ordinary take is a one-position waiting
    # request: it joins the same acceptance-ordered queue as the multi-position
    # tickets, so fairness applies to it too.

    def move(port, tuple, sec=nil)
      template = WaitTemplateEntry.new(self, tuple, sec)
      template.port = port
      yield(template) if block_given?
      synchronize do
        template.sequence = next_sequence
        entry = @bag.find(template)
        if entry
          dispatch(template, [entry])
          return port ? nil : entry.value
        end
        raise RequestExpiredError if template.expired?

        enqueue_wait(template)
        begin
          loop do
            raise RequestCanceledError if template.canceled?
            raise RequestExpiredError if template.expired?
            return template.port ? nil : template.found if template.delivered?
            template.wait
            raise RequestCanceledError if template.canceled?
            raise RequestExpiredError if template.expired?
            return template.port ? nil : template.found if template.delivered?
          end
        ensure
          @take_waiter.delete(template)
        end
      end
    end

    ##
    # Atomically checks out one original for every position in +positions+.
    # The whole ticket settles only when every position can be paired at the
    # same instant; otherwise it waits.  Each original is assigned to at most
    # one position.
    #
    # Each position is a template or a Hash with keys:
    # +:template+:: value template (required inside the Hash)
    # +:pinned+::   fixed original identity; that position rejects substitutes
    # +:approved+:: #=== matcher or #call recognizing accepted substitutes
    #
    # Returns an Array of values aligned with +positions+.

    def take_all(positions, sec=nil, &block)
      move_all(nil, positions, sec, &block)
    end

    ##
    # Atomic multi-position checkout that moves the aligned values to +port+.

    def move_all(port, positions, sec=nil)
      specs = positions.map { |arg| PositionSpec.coerce(arg) }
      ticket = TicketWaitEntry.new(self, specs, nil, sec, port)
      yield(ticket) if block_given?
      synchronize do
        ticket.sequence = next_sequence
        plan = ticket.plan(@bag.live_entries)
        if plan
          dispatch(ticket, plan)
          return port ? nil : plan.map(&:value)
        end
        raise RequestExpiredError if ticket.expired?

        enqueue_wait(ticket)
        begin
          loop do
            raise RequestCanceledError if ticket.canceled?
            raise RequestExpiredError if ticket.expired?
            return ticket.port ? nil : ticket.found if ticket.delivered?
            ticket.wait
            raise RequestCanceledError if ticket.canceled?
            raise RequestExpiredError if ticket.expired?
            return ticket.port ? nil : ticket.found if ticket.delivered?
          end
        ensure
          @take_waiter.delete(ticket)
        end
      end
    end

    ##
    # Suggests candidate live originals for every position without removing
    # anything.  This is a pre-check only: a position returns its currently
    # alive candidates, but the formal checkout still re-validates real
    # liveness under the lock.

    def preview(positions)
      specs = positions.map { |arg| PositionSpec.coerce(arg) }
      synchronize do
        specs.map do |position|
          @bag.live_entries.select { |entry| position.match_entry?(entry) }
                           .map { |entry| entry_summary(entry) }
        end
      end
    end

    ##
    # Renews the expiry of the single live original identified by +identity+.
    # A gone (taken/expired) identity cannot be renewed: writing the same value
    # again always mints a new identity and never resurrects or rewrites this
    # one, which keeps replay from fabricating a checkout or changing a past
    # expiry.

    def renew(identity, sec_or_renewer)
      synchronize do
        entry = @bag.live_entries.find { |e| e.identity == identity }
        raise RequestExpiredError, "original #{identity.inspect} is not on the shelf" unless entry
        entry.renew(sec_or_renewer)
        start_keeper if entry.expires
        entry
      end
    end

    ##
    # The shelf state visible at this instant: every live original with its
    # identity, source number, value and expiry deadline.

    def shelf_state
      synchronize do
        @bag.live_entries.map { |entry| entry_summary(entry) }
      end
    end

    ##
    # Append-only provenance records (real writes/takes/expiries).  Filter by
    # +identity+ to follow one original.  Waiting, canceled, failed and empty
    # waits never add a record because they move no original.

    def history(identity=nil)
      synchronize do
        records = identity ? @ledger.select { |r| r[:identity] == identity } : @ledger
        records.map(&:dup)
      end
    end

    ##
    # Resolves the current attribution of one original: it is still on the
    # shelf (with its deadline), was taken (with the accepting sequence that
    # checked it out), expired, or was never known here.

    def destination(identity)
      synchronize do
        live = @bag.live_entries.find { |e| e.identity == identity }
        return { identity: identity, state: :on_shelf,
                 value: live.value, expires: live.expires } if live
        record = @ledger.reverse.find { |r| r[:identity] == identity }
        return { identity: identity, state: :unknown } unless record
        case record[:event]
        when 'take'
          { identity: identity, state: :taken, value: record[:value],
            at: record[:at], sequence: record[:sequence] }
        when 'delete'
          { identity: identity, state: :expired, value: record[:value],
            at: record[:at] }
        else
          { identity: identity, state: record[:event].to_sym, at: record[:at] }
        end
      end
    end

    ##
    # Reads +tuple+, but does not remove it.

    def read(tuple, sec=nil)
      template = WaitTemplateEntry.new(self, tuple, sec)
      yield(template) if block_given?
      synchronize do
        entry = @bag.find(template)
        return entry.value if entry
        raise RequestExpiredError if template.expired?

        begin
          @read_waiter.push(template)
          start_keeper if template.expires
          template.wait
          raise RequestCanceledError if template.canceled?
          raise RequestExpiredError if template.expired?
          return template.found
        ensure
          @read_waiter.delete(template)
        end
      end
    end

    ##
    # Returns all tuples matching +tuple+.  Does not remove the found tuples.

    def read_all(tuple)
      template = WaitTemplateEntry.new(self, tuple, nil)
      synchronize do
        entry = @bag.find_all(template)
        entry.collect do |e|
          e.value
        end
      end
    end

    ##
    # Registers for notifications of +event+.  Returns a NotifyTemplateEntry.
    # See NotifyTemplateEntry for examples of how to listen for notifications.
    #
    # +event+ can be:
    # 'write'::  A tuple was added
    # 'take'::   A tuple was taken or moved
    # 'delete':: A tuple was lost after being overwritten or expiring
    #
    # The TupleSpace will also notify you of the 'close' event when the
    # NotifyTemplateEntry has expired.

    def notify(event, tuple, sec=nil)
      template = NotifyTemplateEntry.new(self, event, tuple, sec)
      synchronize do
        @notify_waiter.push(template)
      end
      template
    end

    private

    ##
    # Mints a real shelving with its own source number.  Equal-valued writes
    # still produce distinct entries and identities.

    def create_entry(tuple, sec)
      @source_counter += 1
      ShelfEntry.new(tuple, @source_counter, sec)
    end

    ##
    # Allocates the next acceptance sequence number.

    def next_sequence
      @sequence_counter += 1
    end

    def enqueue_wait(waiter)
      @take_waiter.push(waiter)
      start_keeper if waiter.expires
    end

    ##
    # Fair scheduler.  Waiters are kept in acceptance order.  On every shelf
    # change we repeatedly serve the earliest waiter that is fully pairable
    # right now: an earlier complete request keeps priority, while an earlier
    # request that is still missing pieces is skipped so a later complete
    # request can finish this round.  Everything runs under the single lock, so
    # each decision observes one consistent, real shelf state.

    def schedule_waiters
      loop do
        waiters = @take_waiter.to_a.select(&:alive?)
        target = waiters.find { |candidate| completable?(candidate, @bag.live_entries) }
        break unless target
        later = waiters.drop(waiters.index(target) + 1)
        entries = best_assignment(target, later)
        dispatch(target, entries)
        @take_waiter.delete(target)
      end
    end

    ##
    # Chooses the assignment for +target+.  A ticket enumerates all of its
    # complete plans and picks the plan with the lexicographically best outcome
    # for the later waiters; an ordinary take keeps the historical (newest live
    # match) selection.

    def best_assignment(target, later)
      if target.ticket?
        live = @bag.live_entries
        plans = target.all_plans(live)
        return nil if plans.empty?
        plans.max_by { |plan| accommodation(plan, later, live) }
      else
        entry = @bag.find(target)
        entry ? [entry] : nil
      end
    end

    ##
    # Returns a 1/0 flag per later waiter saying whether it would still be
    # completely pairable after +plan+ removes its originals.  Earlier later
    # waiters dominate because the arrays compare lexicographically.

    def accommodation(plan, later, live)
      used = plan.each_with_object({}) { |entry, seen| seen[entry.identity] = true }
      remaining = live.reject { |entry| used.key?(entry.identity) }
      later.map { |waiter| completable?(waiter, remaining) ? 1 : 0 }
    end

    def completable?(waiter, remaining)
      return false unless waiter.alive?
      if waiter.ticket?
        !waiter.plan(remaining).nil?
      else
        remaining.any? { |entry| waiter.match(entry) }
      end
    end

    ##
    # Atomically hands +entries+ to +waiter+.  The Port (if any) is handed the
    # values before any original leaves the bag, so a delivery failure cannot
    # lose an original; only after delivery does each original leave exactly
    # once, with one real take record and one subscriber notification.  No
    # intermediate state is visible, so no extra in/out records can appear.

    def dispatch(waiter, entries)
      values = entries.map(&:value)
      payload = waiter.ticket? ? values : values.first
      waiter.port.push(payload) if waiter.port

      entries.each do |entry|
        @bag.delete(entry)
        record_event('take', entry, waiter.sequence)
        notify_event('take', entry.value)
      end
      waiter.deliver(payload)
    end

    def record_event(event, entry, sequence=nil)
      @ledger << { identity: entry.identity, source: entry.source,
                   event: event, value: entry.value, at: Time.now,
                   expires: entry.expires, sequence: sequence }
    end

    def entry_summary(entry)
      { identity: entry.identity, source: entry.source, value: entry.value,
        expires: entry.expires, written_at: entry.written_at }
    end

    ##
    # Removes dead tuples.

    def keep_clean
      synchronize do
        @read_waiter.delete_unless_alive.each do |e|
          e.signal
        end
        @take_waiter.delete_unless_alive.each do |e|
          e.signal
        end
        @notify_waiter.delete_unless_alive.each do |e|
          e.notify(['close'])
        end
        @bag.delete_unless_alive.each do |e|
          record_event('delete', e)
          notify_event('delete', e.value)
        end
      end
    end

    ##
    # Notifies all registered listeners for +event+ of a status change of
    # +tuple+.

    def notify_event(event, tuple)
      ev = [event, tuple]
      @notify_waiter.find_all_template(ev).each do |template|
        template.notify(ev)
      end
    end

    ##
    # Creates a thread that scans the tuplespace for expired tuples.

    def start_keeper
      return if @keeper && @keeper.alive?
      @keeper = Thread.new do
        while true
          sleep(@period)
          synchronize do
            break unless need_keeper?
            keep_clean
          end
        end
      end
    end

    ##
    # Checks the tuplespace to see if it needs cleaning.

    def need_keeper?
      return true if @bag.has_expires?
      return true if @read_waiter.has_expires?
      return true if @take_waiter.has_expires?
      return true if @notify_waiter.has_expires?
    end

  end

end

