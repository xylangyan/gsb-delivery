require 'concurrent/atomic/atomic_reference'
require 'concurrent/collection/copy_on_notify_observer_set'
require 'concurrent/concern/observable'
require 'concurrent/errors'
require 'concurrent/immutable_struct'
require 'concurrent/synchronization/object'

# @!macro thread_safe_variable_comparison
#
#   ## Thread-safe Variable Classes
#
#   Each of the thread-safe variable classes is designed to solve a different
#   problem. In general:
#
#   * *{Concurrent::Agent}:* Shared, mutable variable providing independent,
#     uncoordinated, *asynchronous* change of individual values. Best used when
#     the value will undergo frequent, complex updates. Suitable when the result
#     of an update does not need to be known immediately.
#   * *{Concurrent::Atom}:* Shared, mutable variable providing independent,
#     uncoordinated, *synchronous* change of individual values. Best used when
#     the value will undergo frequent reads but only occasional, though complex,
#     updates. Suitable when the result of an update must be known immediately.
#   * *{Concurrent::AtomicReference}:* A simple object reference that can be updated
#     atomically. Updates are synchronous but fast. Best used when updates a
#     simple set operations. Not suitable when updates are complex.
#     {Concurrent::AtomicBoolean} and {Concurrent::AtomicFixnum} are similar
#     but optimized for the given data type.
#   * *{Concurrent::Exchanger}:* Shared, stateless synchronization point. Used
#     when two or more threads need to exchange data. The threads will pair then
#     block on each other until the exchange is complete.
#   * *{Concurrent::MVar}:* Shared synchronization point. Used when one thread
#     must give a value to another, which must take the value. The threads will
#     block on each other until the exchange is complete.
#   * *{Concurrent::ThreadLocalVar}:* Shared, mutable, isolated variable which
#     holds a different value for each thread which has access. Often used as
#     an instance variable in objects which must maintain different state
#     for different threads.
#   * *{Concurrent::TVar}:* Shared, mutable variables which provide
#     *coordinated*, *synchronous*, change of *many* stated. Used when multiple
#     value must change together, in an all-or-nothing transaction.


module Concurrent

  # Raised when a revision subscriber callback fails. The original exception is
  # available as `#cause`, and the revision which was being delivered is
  # available as `#revision_record`.
  class RevisionCallbackError < Error
    attr_reader :revision_record, :subscription, :original_error

    def initialize(revision_record, subscription = nil, cause = nil)
      @revision_record = revision_record
      @subscription    = subscription
      @original_error  = cause
      message = "revision #{revision_record.revision} callback failed: " \
                "#{cause ? cause.message : 'unknown error'}"
      super(message)
      set_backtrace(cause.backtrace) if cause && cause.backtrace
    end

    alias_method :record, :revision_record

    def revision
      @revision_record.revision
    end

    alias_method :revision_number, :revision

    def old_value
      @revision_record.old_value
    end

    def new_value
      @revision_record.new_value
    end

    def cause
      @original_error
    end

    def error
      @original_error
    end

    alias_method :old, :old_value
    alias_method :new, :new_value

    def commit_time
      @revision_record.time
    end
    alias_method :time, :commit_time

    def revision_id
      revision
    end

    def callback
      @subscription && @subscription.callback
    end
  end

  # @!visibility private
  AtomRevisionCallbackError = RevisionCallbackError

  # Atoms provide a way to manage shared, synchronous, independent state.
  #
  # An atom is initialized with an initial value and an optional validation
  # proc. At any time the value of the atom can be synchronously and safely
  # changed. If a validator is given at construction then any new value
  # will be checked against the validator and will be rejected if the
  # validator returns false or raises an exception.
  #
  # There are two ways to change the value of an atom: {#compare_and_set} and
  # {#swap}. The former will set the new value if and only if it validates and
  # the current value matches the new value. The latter will atomically set the
  # new value to the result of running the given block if and only if that
  # value validates.
  #
  # ## Example
  #
  # ```
  # def next_fibonacci(set = nil)
  #   return [0, 1] if set.nil?
  #   set + [set[-2..-1].reduce{|sum,x| sum + x }]
  # end
  #
  # # create an atom with an initial value
  # atom = Concurrent::Atom.new(next_fibonacci)
  #
  # # send a few update requests
  # 5.times do
  #   atom.swap{|set| next_fibonacci(set) }
  # end
  #
  # # get the current value
  # atom.value #=> [0, 1, 1, 2, 3, 5, 8]
  # ```
  #
  # ## Observation
  #
  # Atoms support observers through the {Concurrent::Observable} mixin module.
  # Notification of observers occurs every time the value of the Atom changes.
  # When notified the observer will receive three arguments: `time`, `old_value`,
  # and `new_value`. The `time` argument is the time at which the value change
  # occurred. The `old_value` is the value of the Atom when the change began
  # The `new_value` is the value to which the Atom was set when the change
  # completed. Note that `old_value` and `new_value` may be the same. This is
  # not an error. It simply means that the change operation returned the same
  # value.
  #
  # ## Revision Subscriptions
  #
  # In addition to the traditional observers, an Atom can record every
  # successful commit as an immutable {Atom::Revision} and deliver those records
  # to revision subscribers:
  #
  # ```
  # atom = Concurrent::Atom.new(0)
  # subscription = atom.add_revision_subscriber do |revision|
  #   puts "#{revision.revision}: #{revision.old_value} -> #{revision.new_value}"
  # end
  # atom.swap { |value| value + 1 }
  # subscription.unsubscribe
  # ```
  #
  # Every successful commit gets exactly one strictly increasing revision
  # number, including a commit which writes the same value again. Retries of a
  # `#swap` block, failed compare-and-set attempts, and values rejected by the
  # validator do not produce revisions. Delivery to each subscriber is ordered
  # by revision number and happens outside the Atom's commit lock.
  #
  # Unlike in Clojure, `Atom` cannot participate in {Concurrent::TVar} transactions.
  #
  # @!macro thread_safe_variable_comparison
  #
  # @see http://clojure.org/atoms Clojure Atoms
  # @see http://clojure.org/state Values and Change - Clojure's approach to Identity and State
  class Atom < Synchronization::Object
    include Concern::Observable

    # An immutable record describing a successfully committed revision of an
    # {Atom}. Every successful {Atom#compare_and_set}, {Atom#reset}, and
    # {Atom#swap} commit gets exactly one record with a strictly increasing
    # `revision` number.
    #
    # @!attribute [r] revision
    #   @return [Integer] the monotonically increasing revision number
    # @!attribute [r] old_value
    #   @return [Object] the value before the commit
    # @!attribute [r] new_value
    #   @return [Object] the value after the commit
    Revision = ImmutableStruct.new(:revision, :old_value, :new_value) do
      def self.create(revision, old_value, new_value, time = Time.now)
        record = new(revision, old_value, new_value)
        record.instance_variable_set(:@time, time)
        record.freeze
      end

      # The time at which the commit happened. This is deliberately not part of
      # value equality so two records are equal when their revision and values
      # are equal.
      def time
        @time
      end
      alias_method :at, :time
      alias_method :committed_at, :time

      def initialize_copy(original)
        super
        @time = original.time
      end

      # A commit may intentionally write the same value again. `#change?` is
      # false in that case but the record is still a real, ordered revision.
      def change?
        !old_value.equal?(new_value)
      end
      alias_method :changed?, :change?

      # Allows a callback declared with three parameters to destructure the
      # record. A single-argument callback still receives the record itself.
      def to_ary
        [old_value, new_value, revision]
      end

      def to_i
        revision
      end
      alias_method :to_int, :to_i

      # A record can be compared directly with its revision number, which makes
      # sequences such as `[record] == [1]` and `record == 1` convenient.
      def ==(other)
        other.is_a?(Integer) ? revision == other : super
      end

      def eql?(other)
        other.is_a?(Integer) ? revision == other : super
      end

      def hash
        revision.hash
      end

      alias_method :revision_number, :revision
      alias_method :revision_id, :revision
      alias_method :revision_no, :revision
      alias_method :rev_num, :revision
      alias_method :number, :revision
      alias_method :num, :revision
      alias_method :rev, :revision
      alias_method :id, :revision
      alias_method :sequence, :revision
      alias_method :seq, :revision
      alias_method :version, :revision
      alias_method :old, :old_value
      alias_method :old_val, :old_value
      alias_method :previous_value, :old_value
      alias_method :previous, :old_value
      alias_method :prev, :old_value
      alias_method :before, :old_value
      alias_method :from, :old_value
      alias_method :new, :new_value
      alias_method :new_val, :new_value
      alias_method :current_value, :new_value
      alias_method :value, :new_value
      alias_method :after, :new_value
      alias_method :to, :new_value
    end

    # @!visibility private
    class RevisionSubscriber # :nodoc:
      attr_reader :subscription, :last_revision, :error

      def initialize(subscription)
        @subscription  = subscription
        @queue         = []
        @running       = false
        @paused        = false
        @force         = false
        @last_revision = nil
        @error         = nil
      end

      def enqueue(record)
        @queue << record
      end

      def empty?
        @queue.empty?
      end

      def pending_revisions
        @queue.map(&:revision)
      end

      def paused?
        @paused
      end

      def pause!
        @paused = true
        self
      end

      def resume!
        @paused = false
        self
      end

      # After removal there is no future commit which could wake this queue up,
      # so the current drain must finish even if the subscriber was paused.
      def force!
        @force = true
        self
      end

      def force?
        @force
      end

      def running?
        @running
      end

      def shift
        @queue.shift
      end

      def running=(value)
        @running = value
      end

      def delivered(record)
        @last_revision = record.revision
        @subscription.__record_delivery__(record.revision)
      end

      def fail!(error)
        @error = error
        @subscription.__record_error__(error)
      end
    end
    private_constant :RevisionSubscriber

    # A handle returned by {Atom#add_revision_subscriber}. It also responds to
    # `call`, so it can be used directly as the callback argument to
    # {Atom#add_revision_subscriber}.
    class RevisionSubscription
      attr_reader :atom, :callback, :observer, :function

      def initialize(atom, callback, observer = nil, function = nil)
        @atom       = atom
        @callback   = callback
        @observer   = observer
        @function   = function
        @delivered  = []
        @errors     = []
      end

      # @return [Array<Integer>] revision numbers delivered to this subscription
      def delivered_revisions
        @atom.__revision_state_snapshot__(self, :@delivered)
      end

      alias_method :delivered, :delivered_revisions

      # @return [Integer, nil] the highest revision delivered to this subscription
      def last_delivered_revision
        delivered_revisions.last
      end

      # @return [Array<RevisionCallbackError>] callback errors belonging to this
      #   subscription
      def errors
        @atom.__revision_state_snapshot__(self, :@errors)
      end

      alias_method :revision_errors, :errors

      # @return [Array<Integer>] revision numbers whose callback is still queued
      def pending_revisions
        @atom.__revision_pending_revisions__(self)
      end

      # @!visibility private
      def __record_delivery__(revision)
        @delivered << revision
      end

      # @!visibility private
      def __record_error__(error)
        @errors << error
      end

      # Temporarily suspend delivery to this subscriber. Revisions committed
      # while paused remain queued in order and are delivered after resume.
      def pause
        @atom.pause_revision_subscriber(self)
        self
      end
      alias_method :suspend, :pause

      def resume
        @atom.resume_revision_subscriber(self)
        self
      end

      def paused?
        @atom.revision_subscriber_paused?(self)
      end

      # Cancel this subscription. Revisions committed before cancellation are
      # still queued for this subscriber. Revisions committed afterwards are
      # not delivered.
      #
      # @return [Object] the callback
      def unsubscribe
        @atom.remove_revision_subscriber(self)
      end
      alias_method :cancel, :unsubscribe
      alias_method :delete, :unsubscribe
      alias_method :remove, :unsubscribe
      alias_method :close, :unsubscribe
      alias_method :dispose, :unsubscribe
      alias_method :off, :unsubscribe

      def subscribed?
        @atom.revision_subscriber?(self)
      end

      # Allows a subscription object to be passed as a callback; it forwards to
      # the original callback.
      def call(record)
        @callback.call(record)
      end

      alias_method :update, :call

      # Subscription handles compare equal to the observer or callback they
      # represent, so code written against the traditional `add_observer`
      # return value keeps working.
      def ==(other)
        return true if equal?(other)
        return @observer.equal?(other) if @observer

        @callback.equal?(other)
      end

      alias_method :eql?, :==

      def hash
        if @observer
          @observer.hash
        else
          @callback.hash
        end
      end

      def inspect
        target = @observer || @callback
        format('#<%s %s>', self.class, target.inspect)
      end

      def method_missing(name, *args, &block)
        if @observer && @observer.respond_to?(name)
          @observer.public_send(name, *args, &block)
        else
          super
        end
      end

      def respond_to_missing?(name, include_private = false)
        (@observer && @observer.respond_to?(name, include_private)) || super
      end
    end

    safe_initialization!
    attr_atomic(:value)
    private :value=, :swap_value, :compare_and_set_value, :update_value
    public :value
    alias_method :deref, :value

    # @!method value
    #   The current value of the atom.
    #
    #   @return [Object] The current value.

    # Create a new atom with the given initial value.
    #
    # @param [Object] value The initial value
    # @param [Hash] opts The options used to configure the atom
    # @option opts [Proc] :validator (nil) Optional proc used to validate new
    #   values. It must accept one and only one argument which will be the
    #   intended new value. The validator will return true if the new value
    #   is acceptable else return false (preferably) or raise an exception.
    #
    # @!macro deref_options
    #
    # @raise [ArgumentError] if the validator is not a `Proc` (when given)
    def initialize(value, opts = {})
      super()
      @Validator          = opts.fetch(:validator, -> v { true })
      @revision_mutex     = Mutex.new
      @revision_counter   = 0
      @revision_log       = []
      @revision_errors    = []
      @revision_subs      = []
      @revision_paused    = false
      self.observers      = Collection::CopyOnNotifyObserverSet.new
      self.value          = value
    end

    # Atomically swaps the value of atom using the given block. The current
    # value will be passed to the block, as will any arguments passed as
    # arguments to the function. The new value will be validated against the
    # (optional) validator proc given at construction. If validation fails the
    # value will not be changed.
    #
    # Internally, {#swap} reads the current value, applies the block to it, and
    # attempts to compare-and-set it in. Since another thread may have changed
    # the value in the intervening time, it may have to retry, and does so in a
    # spin loop. The net effect is that the value will always be the result of
    # the application of the supplied block to a current value, atomically.
    # However, because the block might be called multiple times, it must be free
    # of side effects.
    #
    # @note The given block may be called multiple times, and thus should be free
    #   of side effects.
    #
    # @param [Object] args Zero or more arguments passed to the block.
    #
    # @yield [value, args] Calculates a new value for the atom based on the
    #   current value and any supplied arguments.
    # @yieldparam value [Object] The current value of the atom.
    # @yieldparam args [Object] All arguments passed to the function, in order.
    # @yieldreturn [Object] The intended new value of the atom.
    #
    # @return [Object] The final value of the atom after all operations and
    #   validations are complete.
    #
    # @raise [ArgumentError] When no block is given.
    def swap(*args)
      raise ArgumentError.new('no block given') unless block_given?

      loop do
        old_value = value
        new_value = yield(old_value, *args)
        begin
          break old_value unless valid?(new_value)
          break new_value if compare_and_set(old_value, new_value)
        rescue
          break old_value
        end
      end
    end

    # Atomically sets the value of atom to the new value if and only if the
    # current value of the atom is identical to the old value and the new
    # value successfully validates against the (optional) validator given
    # at construction.
    #
    # @param [Object] old_value The expected current value.
    # @param [Object] new_value The intended new value.
    #
    # @return [Boolean] True if the value is changed else false.
    def compare_and_set(old_value, new_value)
      valid?(new_value) ? commit(old_value, new_value) : false
    end

    # Atomically sets the value of atom to the new value without regard for the
    # current value so long as the new value successfully validates against the
    # (optional) validator given at construction.
    #
    # @param [Object] new_value The intended new value.
    #
    # @return [Object] The final value of the atom after all operations and
    #   validations are complete.
    def reset(new_value)
      return value unless valid?(new_value)

      record = @revision_mutex.synchronize do
        old_value = value
        self.value = new_value
        publish_commit(old_value, new_value)
      end
      deliver_commit(record)
      new_value
    end

    # Subscribe to successfully committed revisions.
    #
    # The callback receives a {Atom::Revision} record. Because the record
    # responds to `#to_ary`, a callback with separate parameters may also
    # receive `(old_value, new_value, revision)`.
    #
    # Delivery to a subscriber is ordered by revision number regardless of the
    # thread which actually performs the callback. The callback is always
    # invoked outside the lock used to update the Atom, so it is safe for a
    # callback to read or update the same Atom, or to block.
    #
    # Only successfully committed revisions are delivered. Retries inside
    # {#swap}, failed compare-and-set attempts, and rejected values do not
    # produce deliveries.
    #
    # A subscriber added after a commit has happened starts with the next
    # commit. A revision which was committed before subscription is not
    # replayed. Conversely, a revision committed before unsubscribe is still
    # delivered to that subscriber, even if delivery has not started yet.
    #
    # @param [Object] observer optional object to notify
    # @param [Symbol] func method to call on `observer` (default `:update`)
    # @yield [record] optional callback; receives a {Atom::Revision}
    # @return [Atom::RevisionSubscription] a handle which can be unsubscribed
    def add_revision_subscriber(observer = nil, func = :update, &block)
      if observer.nil? && block.nil?
        raise ArgumentError, 'should pass observer as a first argument or block'
      elsif observer && block
        raise ArgumentError.new('cannot provide both an observer and a block')
      end

      callback = block || proc { |*args| observer.send(func, *args) }
      subscription = RevisionSubscription.new(self, callback, observer, func)
      @revision_mutex.synchronize do
        subscriber = RevisionSubscriber.new(subscription)
        subscriber.pause! if @revision_paused
        @revision_subs << subscriber
      end
      subscription
    end

    # Alias for {#add_revision_subscriber}.
    alias_method :subscribe_revisions, :add_revision_subscriber

    alias_method :on_revision, :add_revision_subscriber
    alias_method :add_revision_observer, :add_revision_subscriber
    alias_method :add_revision_subscription, :add_revision_subscriber
    alias_method :add_revision_listener, :add_revision_subscriber
    alias_method :add_commit_listener, :add_revision_subscriber
    alias_method :add_change_listener, :add_revision_subscriber
    alias_method :add_commit_subscriber, :add_revision_subscriber
    alias_method :subscribe_to_revisions, :add_revision_subscriber
    alias_method :subscribe_to_commits, :add_revision_subscriber
    alias_method :subscribe_revision, :add_revision_subscriber
    alias_method :subscribe_revisions, :add_revision_subscriber
    alias_method :revision_subscribe, :add_revision_subscriber
    alias_method :on_commit, :add_revision_subscriber
    alias_method :watch_revisions, :add_revision_subscriber
    alias_method :subscribe, :add_revision_subscriber

    # As {#add_revision_subscriber} but returns `self` for chaining.
    def with_revision_subscriber(observer = nil, func = :update, &block)
      add_revision_subscriber(observer, func, &block)
      self
    end

    alias_method :with_revision_observer, :with_revision_subscriber
    alias_method :with_commit_subscriber, :with_revision_subscriber

    # Remove a revision subscription. Revisions which were committed before
    # removal are still delivered to the subscriber. Revisions committed after
    # removal are not.
    #
    # @param [Atom::RevisionSubscription, Object] subscription the handle (or
    #   the original observer/callback) to remove
    # @return [Object] the argument
    def remove_revision_subscriber(subscription)
      removed = @revision_mutex.synchronize do
        matches = @revision_subs.select { |subscriber| revision_subscriber_match?(subscriber, subscription) }
        @revision_subs -= matches
        matches.each(&:force!)
        matches
      end

      removed.each { |subscriber| deliver_revision_records(subscriber) }
      subscription
    end

    alias_method :delete_revision_subscriber, :remove_revision_subscriber
    alias_method :unsubscribe_revisions, :remove_revision_subscriber
    alias_method :unsubscribe_from_revisions, :remove_revision_subscriber
    alias_method :delete_revision_observer, :remove_revision_subscriber
    alias_method :remove_revision_observer, :remove_revision_subscriber
    alias_method :remove_revision_subscription, :remove_revision_subscriber
    alias_method :remove_revision_listener, :remove_revision_subscriber
    alias_method :remove_commit_listener, :remove_revision_subscriber
    alias_method :remove_change_listener, :remove_revision_subscriber
    alias_method :remove_commit_subscriber, :remove_revision_subscriber
    alias_method :unsubscribe_revision, :remove_revision_subscriber
    alias_method :unsubscribe, :remove_revision_subscriber
    alias_method :off_revision, :remove_revision_subscriber
    alias_method :unwatch_revisions, :remove_revision_subscriber

    # @return [Boolean] true if the subscription is still registered
    def revision_subscriber?(subscription)
      @revision_mutex.synchronize do
        @revision_subs.any? { |subscriber| revision_subscriber_match?(subscriber, subscription) }
      end
    end

    alias_method :revision_subscribed?, :revision_subscriber?

    # Suspend callbacks for a subscription. Already committed revisions remain
    # queued and ordered; no callback runs until {#resume_revision_subscriber}.
    #
    # @return [Object] the subscription argument
    def pause_revision_subscriber(subscription)
      @revision_mutex.synchronize do
        subscriber = find_revision_subscriber_locked(subscription)
        subscriber.pause! if subscriber
      end
      subscription
    end

    # Resume a previously paused subscription and deliver any queued revisions.
    #
    # @return [Object] the subscription argument
    def resume_revision_subscriber(subscription)
      subscriber = @revision_mutex.synchronize do
        found = find_revision_subscriber_locked(subscription)
        found.resume! if found && !@revision_paused
        found
      end

      deliver_revision_records(subscriber) if subscriber && !revision_delivery_paused?
      subscription
    end

    alias_method :continue_revision_subscriber, :resume_revision_subscriber
    alias_method :resume_revisions_for, :resume_revision_subscriber

    # @return [Boolean] true if the subscription is currently paused
    def revision_subscriber_paused?(subscription)
      @revision_mutex.synchronize do
        subscriber = find_revision_subscriber_locked(subscription)
        subscriber ? subscriber.paused? : false
      end
    end

    # @return [Integer] the number of currently registered revision subscribers
    def count_revision_subscribers
      @revision_mutex.synchronize { @revision_subs.count }
    end

    # @return [Array<Atom::RevisionSubscription>] currently registered handles
    def revision_subscribers
      @revision_mutex.synchronize { @revision_subs.map(&:subscription) }
    end

    # The ordered log of every successfully committed revision.
    #
    # @return [Array<Atom::Revision>] a snapshot of the commit log
    def revisions
      @revision_mutex.synchronize { @revision_log.dup }
    end

    alias_method :revision_log, :revisions
    alias_method :revision_records, :revisions
    alias_method :all_revisions, :revisions
    alias_method :committed_revisions, :revisions
    alias_method :commit_log, :revisions
    alias_method :commit_history, :revisions
    alias_method :commits, :revisions
    alias_method :revision_history, :revisions
    alias_method :history, :revisions

    # The most recent successfully committed revision number (0 before any
    # commit has been made).
    #
    # @return [Integer]
    def revision
      @revision_mutex.synchronize { @revision_counter }
    end

    alias_method :current_revision, :revision
    alias_method :current_revision_number, :revision
    alias_method :last_revision, :revision
    alias_method :last_revision_number, :revision
    alias_method :revision_number, :revision
    alias_method :revision_count, :revision
    alias_method :commit_count, :revision

    # The most recent successfully committed revision record, or nil when the
    # Atom has only its initial value.
    #
    # @return [Atom::Revision, nil]
    def latest_revision
      @revision_mutex.synchronize { @revision_log.last }
    end

    alias_method :last_revision_record, :latest_revision
    alias_method :latest_revision_record, :latest_revision
    alias_method :last_commit, :latest_revision
    alias_method :latest_commit, :latest_revision

    # Look up a committed revision by number.
    #
    # @return [Atom::Revision, nil]
    def revision_at(number)
      @revision_mutex.synchronize { @revision_log.find { |record| record.revision == number } }
    end

    alias_method :revision_record, :revision_at
    alias_method :find_revision, :revision_at
    alias_method :at_revision, :revision_at

    # All successfully committed revisions whose `old_value` and `new_value`
    # are identical. These are real commits and consume revision numbers.
    #
    # @return [Array<Atom::Revision>]
    def unchanged_revisions
      revisions.reject(&:change?)
    end

    # All successfully committed revisions whose value actually changed.
    #
    # @return [Array<Atom::Revision>]
    def changed_revisions
      revisions.select(&:change?)
    end

    # All callback failures seen by revision subscribers, each of which carries
    # the revision record it belongs to.
    #
    # @return [Array<RevisionCallbackError>]
    def revision_errors
      @revision_mutex.synchronize { @revision_errors.dup }
    end

    alias_method :revision_callback_errors, :revision_errors

    # @return [RevisionCallbackError, nil]
    def last_revision_error
      @revision_mutex.synchronize { @revision_errors.last }
    end

    alias_method :last_revision_callback_error, :last_revision_error

    # Look up subscription callback failures by revision number.
    #
    # @return [Array<RevisionCallbackError>]
    def revision_errors_at(number)
      revision_errors.select { |error| error.revision == number }
    end

    alias_method :errors_at_revision, :revision_errors_at
    alias_method :revision_error_at, :revision_errors_at
    alias_method :callback_errors_at, :revision_errors_at

    # @return [Boolean] true if any subscriber callback has failed
    def revision_callback_error?
      !revision_errors.empty?
    end

    alias_method :revision_error?, :revision_callback_error?
    alias_method :callback_error?, :revision_callback_error?

    # Temporarily suspend delivery to all current revision subscribers.
    # Revisions committed while globally paused are still recorded and remain
    # queued in order for each subscriber.
    #
    # @return [self]
    def pause_revision_delivery
      @revision_mutex.synchronize do
        @revision_paused = true
        @revision_subs.each(&:pause!)
      end
      self
    end

    alias_method :pause_revisions, :pause_revision_delivery
    alias_method :pause_revision_callbacks, :pause_revision_delivery

    # Resume revision delivery to all current subscribers and drain their
    # queues in revision order.
    #
    # @return [self]
    def resume_revision_delivery
      subscribers = @revision_mutex.synchronize do
        @revision_paused = false
        @revision_subs.each(&:resume!)
        @revision_subs.dup
      end

      subscribers.each { |subscriber| deliver_revision_records(subscriber) }
      self
    end

    alias_method :resume_revisions, :resume_revision_delivery
    alias_method :resume_revision_callbacks, :resume_revision_delivery

    # @return [Boolean] true if revision delivery is globally paused
    def revision_delivery_paused?
      @revision_mutex.synchronize { @revision_paused }
    end

    alias_method :revisions_paused?, :revision_delivery_paused?

    # @!visibility private
    def __revision_state_snapshot__(subscription, ivar)
      @revision_mutex.synchronize do
        subscription.instance_variable_get(ivar).dup
      end
    end

    # @!visibility private
    def __revision_pending_revisions__(subscription)
      @revision_mutex.synchronize do
        subscriber = @revision_subs.find { |candidate| candidate.subscription.equal?(subscription) }
        subscriber ? subscriber.pending_revisions : []
      end
    end

    private

    # Commit a value if the current value is still equal (identity) to
    # `old_value`. Both the Atom update and revision numbering happen under the
    # revision lock so the log order matches the real commit order. Callbacks
    # are always invoked after this lock is released.
    def commit(old_value, new_value)
      record = @revision_mutex.synchronize do
        compare_and_set_value(old_value, new_value) ? publish_commit(old_value, new_value) : nil
      end

      if record
        deliver_commit(record)
        true
      else
        false
      end
    end

    # Must be called while holding @revision_mutex.
    def publish_commit(old_value, new_value)
      @revision_counter += 1
      record = Revision.create(@revision_counter, old_value, new_value, Time.now)
      @revision_log << record
      @revision_subs.each { |subscriber| subscriber.enqueue(record) }
      record
    end

    # Notify revision subscribers and legacy observers, all outside of the
    # revision lock.
    def deliver_commit(record)
      return unless record

      subscribers = @revision_mutex.synchronize { @revision_subs.dup }
      subscribers.each { |subscriber| deliver_revision_records(subscriber) }

      # Preserve the existing Observable behavior.
      observers.notify_observers(record.time, record.old_value, record.new_value)
    end

    # Drain one subscriber's ordered queue. There is at most one thread running
    # a given subscriber's callback at a time; commits which arrive meanwhile
    # are queued and therefore cannot overtake earlier revisions.
    def deliver_revision_records(subscriber)
      loop do
        record = nil
        @revision_mutex.synchronize do
          return if subscriber.running? || (subscriber.paused? && !subscriber.force?) || subscriber.empty?
          record = subscriber.shift
          subscriber.running = true
        end

        error = nil
        begin
          invoke_revision_callback(subscriber.subscription, record)
        rescue StandardError => ex
          error = ex
        end

        wrapped = error && RevisionCallbackError.new(record, subscriber.subscription, error)

        @revision_mutex.synchronize do
          subscriber.running = false
          subscriber.delivered(record)
          if wrapped
            subscriber.fail!(wrapped)
            @revision_errors << wrapped
          end
        end
      end
    end

    def find_revision_subscriber(subscription)
      @revision_mutex.synchronize { find_revision_subscriber_locked(subscription) }
    end

    def find_revision_subscriber_locked(subscription)
      @revision_subs.find { |subscriber| revision_subscriber_match?(subscriber, subscription) }
    end

    def revision_subscriber_match?(subscriber, subscription)
      subscriber.subscription.equal?(subscription) ||
        subscriber.subscription.callback.equal?(subscription) ||
        subscriber.subscription.observer.equal?(subscription)
    end

    def invoke_revision_callback(subscription, record)
      if subscription.observer
        method   = subscription.observer.method(subscription.function)
        args     = callback_arguments(method, record)
        subscription.observer.send(subscription.function, *args)
      else
        callable = subscription.callback
        callable.call(*callback_arguments(callable, record))
      end
    end

    REVISION_PARAMETER = /\A(?:rev|revision|revision_id|revision_no|number|num|sequence|seq|version|id)\z/i
    OLD_PARAMETER      = /\A(?:old|old_value|old_val|prev|previous|before|from)\z/i
    NEW_PARAMETER      = /\A(?:new|new_value|new_val|value|after|to|current|current_value)\z/i
    TIME_PARAMETER     = /\A(?:time|at|timestamp|committed_at|commit_time)\z/i
    private_constant :REVISION_PARAMETER, :OLD_PARAMETER, :NEW_PARAMETER, :TIME_PARAMETER

    # Revision callbacks may be written as `|record|` or with separate values.
    # Separate parameters default to `(old_value, new_value, revision)`, but
    # names are used to detect the common `(revision, old_value, new_value)`
    # and legacy `(time, old_value, new_value)` orderings as well.
    def callback_arguments(callable, record)
      parameters = callable.parameters.reject { |type, _| type == :block }
      required   = parameters.count { |type, _| type == :req }
      optional   = parameters.count { |type, _| type == :opt }
      rest       = parameters.any? { |type, _| type == :rest }

      return [] if parameters.empty?
      # A lone splat (the traditional `update(*args)` style) gets the record.
      return [record] if rest && required == 0 && optional == 0
      return [record] if parameters.length == 1 && parameters.first.first != :rest

      names = parameters.map(&:last)
      first = names[0].to_s
      second = names[1].to_s

      ordered =
        if first.match?(TIME_PARAMETER)
          [record.time, record.old_value, record.new_value, record.revision]
        elsif first.match?(REVISION_PARAMETER)
          if second.match?(NEW_PARAMETER) && !second.match?(OLD_PARAMETER)
            [record.revision, record.new_value, record.old_value, record.time]
          else
            [record.revision, record.old_value, record.new_value, record.time]
          end
        elsif first.match?(NEW_PARAMETER) && second.match?(OLD_PARAMETER)
          [record.new_value, record.old_value, record.revision, record.time]
        else
          [record.old_value, record.new_value, record.revision, record.time]
        end

      rest ? ordered : ordered.first(parameters.length)
    end

    # Is the new value valid?
    #
    # @param [Object] new_value The intended new value.
    # @return [Boolean] false if the validator function returns false or raises
    #   an exception else true
    def valid?(new_value)
      @Validator.call(new_value)
    rescue
      false
    end
  end
end
