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
    # The identity assigned to this write by its TupleSpace.  It is nil for
    # entries created outside a TupleSpace.

    attr_accessor :write_id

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
      @never_valid = false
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
    # Explains how this entry became dead: 'canceled', 'expired', 'never_valid',
    # or nil when it is still alive.

    def death_reason
      return 'canceled' if canceled?
      return nil unless expired?
      expiry_reason
    end

    ##
    # Explains why the entry is expired.  A true-valued renewal (and a write
    # that starts expired) uses the start-of-epoch sentinel and is reported
    # as 'never_valid'; a clock-driven expiry is reported as 'expired'.

    def expiry_reason
      @never_valid ? 'never_valid' : 'expired'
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
      @never_valid = (sec == true)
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

    def initialize(place, ary, expires=nil)
      super(ary, expires)
      @place = place
      @cond = place.new_cond
      @found = nil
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
  # A DetailEntry is one record in a TupleSpace's detail journal.  It records
  # the lifecycle of a particular physical write, not just the tuple value,
  # so two writes with identical content remain distinguishable.
  #
  # DetailEntry is an Array-like record.  It can also be read as a Hash using
  # string or symbol keys (+event+, +tuple+, +write_id+, +reason+).
  #
  # +event+ is one of:
  #
  # 'write'::   the write was accepted into the bag
  # 'take'::    the write was taken or moved
  # 'expire'::  the write expired without being taken
  # 'alive'::   a status view of a write that is still valid at the time
  #             the status was taken

  class DetailEntry < Array

    ##
    # Creates a detail record.

    def initialize(hash)
      @fields = hash
      super([hash[:event], hash[:tuple], hash[:write_id]])
    end

    ##
    # Returns the record as an Array in the order [event, tuple, write_id].

    def to_a
      [@fields[:event], @fields[:tuple], @fields[:write_id]]
    end

    ##
    # Returns the record as a Hash.  Keys may be read as Symbols or Strings.

    def to_h
      DetailHash.new(@fields)
    end

    ##
    # Accesses a field by name.  Integer indexes retain Array behavior.

    def [](key)
      key.is_a?(Integer) ? super(key) : @fields[field_name(key)]
    end

    def event; @fields[:event]; end
    def tuple; @fields[:tuple]; end
    def write_id; @fields[:write_id]; end
    def reason; @fields[:reason]; end
    alias status reason
    alias id write_id
    alias value tuple

    ##
    # True when this is a status view of a write that is still valid.

    def alive?
      @fields[:event] == 'status' && @fields[:reason] == 'alive'
    end

    ##
    # Compares with another detail record, an Array, or a Hash.  An Array
    # may be [event, tuple] or [event, tuple, write_id] or
    # [event, tuple, write_id, reason].

    def ==(other)
      if other.is_a?(Hash)
        normalize_hash(other) == @fields
      elsif other.is_a?(DetailEntry)
        @fields == other.to_h
      elsif other.is_a?(Array)
        to_a == other ||
          [@fields[:event], @fields[:tuple], @fields[:reason]] == other ||
          [@fields[:event], @fields[:tuple]] == other
      else
        super
      end
    end

    private

    def field_name(key)
      key.is_a?(String) ? key.to_sym : key
    end

    def normalize_hash(hash)
      hash.each_with_object({}) do |(key, value), result|
        result[field_name(key)] = value
      end
    end

  end

  ##
  # A Hash view of a DetailEntry with indifferent String/Symbol key access.

  class DetailHash < Hash

    def initialize(fields={})
      @fields = fields
      super()
      fields.each { |key, value| store(key, value) }
    end

    def [](key)
      super(key) || (key.is_a?(String) ? super(key.to_sym) : nil)
    end

    def fetch(key, *args, &block)
      return super(key, *args, &block) if key?(key)
      alternate = key.is_a?(String) ? key.to_sym : key.to_s
      super(alternate, *args, &block)
    end

    def key?(key)
      key.is_a?(String) ? super(key) || super(key.to_sym) : super
    end

    def ==(other)
      if other.is_a?(Hash)
        normalized = other.each_with_object({}) do |(key, value), result|
          result[key.is_a?(String) ? key.to_sym : key] = value
        end
        @fields == normalized
      else
        super
      end
    end

  end

  ##
  # A DetailSubscription is returned by TupleSpace#subscribe_details.  It
  # replays the detail journal from a requested position and then continues
  # with live records.  Records are delivered in journal order, one per
  # physical write lifecycle change.
  #
  # == Example
  #
  #   ts = Rinda::TupleSpace.new
  #   details = ts.subscribe_details
  #
  #   ts.write [:req, 2]
  #   ts.take [:req, 2]
  #
  #   p details.pop  # => a DetailEntry for the write
  #   p details.pop  # => a DetailEntry for the take
  #
  # Calling #pop with no argument returns the next record.  Passing an
  # Integer returns that journal position instead of the next live one.

  class DetailSubscription

    include DRbUndumped

    ##
    # Creates a subscription over +place+.  +cursor+ is the next journal
    # position to deliver.  When omitted, the subscription starts at the
    # next record produced after the subscription is created.

    def initialize(place, cursor=nil)
      @place = place
      @queue = Thread::Queue.new
      @mutex = Mutex.new
      @cursor = cursor
      @closed = false
    end

    ##
    # Returns the next record.  With +position+, reads that specific journal
    # position without moving the subscription cursor.

    def pop(position=nil)
      if position
        return @place.detail_entry(position)
      end

      position, entry = @queue.pop
      raise RequestExpiredError if entry.nil?
      @mutex.synchronize { @cursor = position + 1 if @cursor.nil? || @cursor <= position }
      entry
    end

    ##
    # Yields records until the subscription is closed.  With +up_to+ it
    # yields at most that many records and returns.

    def each(up_to=nil)
      count = 0
      loop do
        break if up_to && count >= up_to
        yield(pop)
        count += 1
      end
    rescue RequestExpiredError
    end

    ##
    # Returns the number of journal records available at or after the cursor.

    def pending
      @place.detail_pending(self)
    end

    ##
    # Closes the subscription.  A pending #pop raises RequestExpiredError.

    def close
      @mutex.synchronize { @closed = true }
      @queue.close
      nil
    end

    ##
    # True when this subscription has been closed.

    def closed?
      @mutex.synchronize { @closed }
    end

    ##
    # Returns the journal position that will be delivered next.

    def cursor
      @mutex.synchronize { @cursor }
    end

    ##
    # Sets the next journal position to deliver and refills the queue from
    # that position.  This is useful when replaying a journal from a known
    # starting point.

    def cursor=(position)
      raise ArgumentError, "position must be an Integer" unless position.is_a?(Integer)
      @place.detail_refill(self, position)
    end

    # :stopdoc:

    def push(position, entry)
      @queue.push([position, entry])
    end

    ##
    # Replaces the queue and sets a new starting position.  Called under the
    # TupleSpace monitor.

    def reset(position)
      @queue.close
      @queue = Thread::Queue.new
      @closed = false
      @cursor = position
    end

    # :startdoc:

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
      @take_waiter = TupleBag.new
      @notify_waiter = TupleBag.new
      @period = period
      @keeper = nil
      @next_write_id = 0
      @detail_entries = []
      @detail_writes = {}
      @detail_states = {}
      @detail_subscribers = []
    end

    ##
    # Adds +tuple+

    def write(tuple, sec=nil)
      entry = create_entry(tuple, sec)
      synchronize do
        write_id = (@next_write_id += 1)
        entry.write_id = write_id
        if entry.expired?
          @detail_writes[write_id] = entry
          record_detail('expire', entry, entry.expiry_reason)
          @read_waiter.find_all_template(entry).each do |template|
            template.read(tuple)
          end
          notify_event('write', entry.value)
          notify_event('delete', entry.value)
        else
          @bag.push(entry)
          @detail_writes[write_id] = entry
          record_detail('write', entry, nil)
          start_keeper if entry.expires
          @read_waiter.find_all_template(entry).each do |template|
            template.read(tuple)
          end
          @take_waiter.find_all_template(entry).each do |template|
            template.signal
          end
          notify_event('write', entry.value)
        end
      end
      entry
    end

    ##
    # Removes +tuple+

    def take(tuple, sec=nil, &block)
      move(nil, tuple, sec, &block)
    end

    ##
    # Moves +tuple+ to +port+.

    def move(port, tuple, sec=nil)
      template = WaitTemplateEntry.new(self, tuple, sec)
      yield(template) if block_given?
      synchronize do
        expire_dead_writes
        entry = @bag.find(template)
        if entry
          port.push(entry.value) if port
          @bag.delete(entry)
          record_detail('take', entry, 'take')
          notify_event('take', entry.value)
          return port ? nil : entry.value
        end
        raise RequestExpiredError if template.expired?

        begin
          @take_waiter.push(template)
          start_keeper if template.expires
          while true
            raise RequestCanceledError if template.canceled?
            raise RequestExpiredError if template.expired?
            expire_dead_writes
            entry = @bag.find(template)
            if entry
              port.push(entry.value) if port
              @bag.delete(entry)
              record_detail('take', entry, 'take')
              notify_event('take', entry.value)
              return port ? nil : entry.value
            end
            template.wait
          end
        ensure
          @take_waiter.delete(template)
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

    ##
    # Subscribes to the detail journal.  This is the optional, per-write
    # companion to #notify: each record identifies the physical write and
    # why it left or is still present.
    #
    # An Integer +from+ starts at that journal position, so a caller can
    # re-read history from a known point.  A DetailSubscription, a
    # DetailEntry, or a Hash returned by #detail_marker is also accepted and
    # is translated to the same position.  Without +from+, the subscription
    # starts at the next record produced after it is created.
    #
    # The returned DetailSubscription yields DetailEntry records.  The
    # existing #notify events are unchanged.

    def subscribe_details(from=nil)
      subscription = nil
      synchronize do
        cursor = from.nil? ? @detail_entries.size : detail_position(from)
        unless cursor.is_a?(Integer)
          raise ArgumentError, "from must be a journal position or marker"
        end
        subscription = DetailSubscription.new(self, cursor)
        fill_subscription(subscription, cursor)
        @detail_subscribers.push(subscription)
      end
      subscription
    end

    ##
    # Returns the current detail status of every recorded write.  This is a
    # point-in-time view of the journal: records that are still valid are
    # reported as 'alive' rather than being mistaken for an earlier expiry.

    def detail_status
      synchronize do
        @detail_writes.keys.sort.map do |write_id|
          entry = @detail_writes[write_id]
          status = detail_state(entry)
          DetailEntry.new(event: 'status', tuple: entry.value,
                          write_id: write_id, reason: status)
        end
      end
    end
    alias detail_writes detail_status

    ##
    # Returns a snapshot of all journal records (writes, takes, and
    # expiries).  Records retain their original positions.

    def detail_records
      synchronize { @detail_entries.dup }
    end
    alias detail_entries detail_records

    ##
    # Returns a snapshot of the whole journal plus a status row for every
    # recorded write.

    def detail_report
      records = detail_records
      {records: records, status: detail_status}
    end

    ##
    # Returns journal position +position+ without changing any subscription.
    # Raises IndexError when the position is not available.

    def detail_entry(position)
      synchronize do
        raise IndexError, "detail position #{position} is out of range" unless (0...@detail_entries.size).cover?(position)
        @detail_entries[position]
      end
    end

    ##
    # Returns a replay marker for the current end of the journal.  A marker
    # can be passed to #subscribe_details to start exactly after the
    # records that existed when the marker was taken.

    def detail_marker
      synchronize { @detail_entries.size }
    end

    ##
    # Accepts an Integer position, a DetailSubscription, a DetailEntry, or
    # a Hash marker and returns the journal position.

    def detail_position(marker)
      case marker
      when Integer
        marker
      when DetailSubscription
        marker.cursor
      when DetailEntry
        detail_index(marker)
      when Hash
        if marker[:position].is_a?(Integer)
          detail_position(marker[:position])
        elsif marker[:write_id]
          detail_index(marker)
        end
      end
    end

    # :stopdoc:

    ##
    # Returns the number of unread journal records for +subscription+.

    def detail_pending(subscription)
      synchronize do
        cursor = subscription.cursor
        return 0 if cursor.nil?
        [@detail_entries.size - cursor, 0].max
      end
    end

    ##
    # Rebuilds the subscription queue from +position+.  Runs under the
    # TupleSpace monitor so records cannot be appended between the refill
    # and the next live delivery.

    def detail_refill(subscription, position)
      synchronize do
        subscription.reset(position)
        fill_subscription(subscription, position)
      end
      subscription
    end

    ##
    # Pushes journal records from +position+ into +subscription+.

    def fill_subscription(subscription, position)
      size = @detail_entries.size
      return if position >= size
      (position...size).each do |index|
        subscription.push(index, @detail_entries[index])
      end
    end

    # :startdoc:

    private

    def create_entry(tuple, sec)
      TupleEntry.new(tuple, sec)
    end

    ##
    # Records one lifecycle change in the detail journal.

    def record_detail(event, entry, reason)
      detail = DetailEntry.new(event: event, tuple: entry.value,
                               write_id: entry.write_id, reason: reason)
      @detail_states[entry.write_id] = reason if event == 'expire' || event == 'take'
      position = @detail_entries.size
      @detail_entries.push(detail)
      @detail_subscribers.each { |subscription| subscription.push(position, detail) }
      detail
    end

    ##
    # Returns the current status word for +entry+ without recording an event.

    def detail_state(entry)
      if (state = @detail_states[entry.write_id])
        state
      elsif entry.canceled?
        'canceled'
      elsif entry.expired?
        entry.expiry_reason
      else
        'alive'
      end
    end

    ##
    # Finds the journal index of a DetailEntry or a Hash carrying the same
    # identity fields.

    def detail_index(marker)
      @detail_entries.index do |entry|
        if marker.is_a?(DetailEntry)
          entry.equal?(marker) || entry.to_h == marker.to_h
        else
          entry[:write_id] == marker[:write_id] &&
            entry[:event] == marker[:event]
        end
      end or raise IndexError, "marker is not in this journal"
    end

    ##
    # Removes dead tuples.

    def keep_clean
      synchronize do
        expire_dead_writes
        @read_waiter.delete_unless_alive.each do |e|
          e.signal
        end
        @take_waiter.delete_unless_alive.each do |e|
          e.signal
        end
        @notify_waiter.delete_unless_alive.each do |e|
          e.notify(['close'])
        end
      end
    end

    ##
    # Removes and journals dead writes from the bag.  Caller must hold the
    # monitor.

    def expire_dead_writes
      @bag.delete_unless_alive.each do |e|
        next if @detail_states[e.write_id]
        record_detail('expire', e, e.death_reason)
        notify_event('delete', e.value)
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

