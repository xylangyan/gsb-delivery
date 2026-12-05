# frozen_string_literal: true

# Released under the MIT License.
# Copyright, 2025, by Shopify Inc.
# Copyright, 2025, by Samuel Williams.

require "io/event/priority_heap"
require "thread"

require_relative "queue"

module Async
	# A queue which allows items to be processed in priority order of consumers.
	#
	# Unlike a traditional priority queue where items have priorities, this queue
	# assigns priorities to consumers (fibers waiting to dequeue). Higher priority
	# consumers are served first when items become available.
	#
	# In addition to the classic "handed to the fiber means done" behaviour
	# ({#dequeue}/{#pop}/{#close}), the queue offers an optional acknowledgement
	# (签收) workflow via {#claim}. Each dispatch then issues an independent
	# {Claim} credential: the receiving fiber can acknowledge the item after it
	# has been written elsewhere, or actively return it for redispatch. Claims
	# which are cancelled before settlement are returned exactly once, stale
	# credentials can never affect a later claim, and {#close} only releases
	# waiting consumers once no pending items and no outstanding credentials
	# remain.
	#
	# @public Since *Async v2*.
	class PriorityQueue
		ClosedError = Queue::ClosedError

		# A waiter represents a fiber waiting to dequeue with a given priority.
		Waiter = Struct.new(:fiber, :priority, :sequence, :condition, :value) do
			include Comparable

			def <=>(other)
				# Higher priority comes first, then FIFO for equal priorities:
				if priority == other.priority
					# Use sequence for FIFO behavior (lower sequence = earlier):
					sequence <=> other.sequence
				else
					other.priority <=> priority  # Reverse for max-heap behavior
				end
			end

			def signal(value)
				self.value = value
				condition.signal
			end

			def wait_for_value(mutex, timeout = nil)
				condition.wait(mutex, timeout)
				return self.value
			end

			# Invalidate this waiter, making it unusable and detectable as abandoned.
			def invalidate!
				self.fiber = nil
			end

			# Check if this waiter has been invalidated.
			def valid?
				self.fiber&.alive?
			end
		end

		private_constant :Waiter

		# A claim credential (领单凭据) issued by {PriorityQueue#claim} in
		# acknowledgement (签收) mode.
		#
		# Every dispatch creates an independent credential. The credential is the
		# only handle used to settle the claim: {#acknowledge} confirms that this
		# queue has settled this copy of the item (for example after an external
		# write), while {#return_item} hands the item back to the pending area for
		# redispatch.
		#
		# A credential is bound to a single issuance. Once its item has been
		# claimed again, operations on an older credential are ignored and can
		# never affect the new claim.
		class Claim
			# @attribute [PriorityQueue] The queue which issued this credential.
			attr_reader :queue

			# @attribute [Integer] The unique identity of this issuance.
			attr_reader :id

			# @attribute [Object] The item which was claimed.
			attr_reader :item

			# @attribute [Fiber] The fiber which owned this claim.
			attr_reader :owner_fiber

			# @attribute [Symbol] The settlement state (`:open`, `:acknowledged` or `:returned`).
			attr_reader :state

			# Aliases for the claimed payload.
			alias value item
			alias payload item

			# @private The pending entry backing this claim.
			attr_reader :entry

			# @private
			def initialize(queue, id, entry, owner_fiber)
				@queue = queue
				@id = id
				@entry = entry
				@item = entry.item
				@owner_fiber = owner_fiber
				@state = :open
			end

			# @returns [Boolean] Whether this credential is open and is the current
			#   credential for its item.
			def open?
				@state == :open && @queue.current_claim?(self)
			end

			# @returns [Boolean] Whether this credential was successfully acknowledged.
			def acknowledged?
				@state == :acknowledged
			end

			# @returns [Boolean] Whether this credential was returned to the queue.
			def returned?
				@state == :returned
			end

			# @returns [Boolean] Whether this credential has already been settled.
			def settled?
				@state != :open
			end

			# @returns [Boolean] Whether this is the current credential for the item.
			def current?
				@queue.current_claim?(self)
			end

			# Confirm receipt of the claimed item (签收).
			#
			# The queue only records that this copy of the item was acknowledged;
			# it does not roll back any external system write performed by the
			# caller.
			#
			# @returns [Boolean] `true` if this call settled the claim, `false` if
			#   the credential was stale, unknown or already settled.
			def acknowledge
				@queue.acknowledge_claim(self)
			end
			alias ack acknowledge
			alias acknowledge! acknowledge
			alias confirm acknowledge
			alias sign acknowledge
			alias complete acknowledge

			# Actively return the claimed item to the pending area (退回). The item
			# keeps its original enqueue order and is redelivered on the next
			# dispatch using the existing priority and equal-priority registration
			# rules.
			#
			# @returns [Boolean] `true` if this call returned the item exactly once,
			#   `false` if the credential was stale, unknown or already settled.
			def return_item
				@queue.return_claim(self)
			end
			alias return! return_item
			alias return return_item
			alias return_claim return_item
			alias reject return_item
			alias release return_item
			alias redeliver return_item
			alias requeue return_item
			alias give_back return_item
			alias nack return_item

			# @private
			def mark_acknowledged!
				@state = :acknowledged
			end

			# @private
			def mark_returned!
				@state = :returned
			end

			def inspect
				"#<#{self.class} id=#{@id} item=#{@item.inspect} state=#{@state}>"
			end
		end

		# Compatibility aliases for the claim credential.
		Ticket = Claim
		Receipt = Claim
		Credential = Claim
		Voucher = Claim
		Lease = Claim

		# An item waiting to be dispatched in acknowledgement mode. Its sequence
		# preserves the original enqueue order even after the item is returned.
		Entry = Struct.new(:sequence, :item, :current_claim_id) do
			# @private
			def assign_claim!(claim)
				self.current_claim_id = claim.id
			end

			# @private
			def release_claim!(claim)
				self.current_claim_id = nil if self.current_claim_id == claim.id
			end
		end
		private_constant :Entry

		# Create a new priority queue.
		#
		# @parameter parent [Interface(:async) | Nil] The parent task to use for async operations.
		# @parameter acknowledge [Boolean] Enable acknowledgement (签收) mode. When
		#   enabled, {#dequeue} and {#pop} return {Claim} credentials, {#close}
		#   only releases waiting consumers once no pending items or outstanding
		#   claims remain, and {#enqueue}/{#push} track pending entries for claims.
		#   The same claim workflow is available on any queue via {#claim} without
		#   this option.
		def initialize(parent: nil, **options)
			@items = []
			@closed = false
			@parent = parent
			@waiting = IO::Event::PriorityHeap.new
			@sequence = 0

			@mutex = Mutex.new

			@ack_mode = extract_ack_mode(options)
			@ack_active = false

			# Acknowledgement mode state:
			@pending = []
			@outstanding = {}
			@claim_sequence = 0
			@entry_sequence = 0
		end

		# Close the queue.
		#
		# In the classic queue usage, all waiting tasks are signalled with `nil`
		# immediately and subsequent {#enqueue} calls raise {ClosedError}.
		#
		# In acknowledgement usage, pending items are first dispatched to current
		# waiters. Waiting fibers only receive the end-of-queue (`nil`) once there
		# are no pending items and no outstanding claim credentials; queued and
		# already claimed items are still settled by their holders.
		def close
			@mutex.synchronize do
				@closed = true

				if acknowledgement_mode?
					reap_dead_claims_locked
					dispatch_claims_locked
					complete_close_locked
				else
					# Signal all waiting fibers with nil, skipping dead/invalid ones:
					while waiter = @waiting.pop
						waiter.signal(nil)
					end
				end
			end
		end

		# @returns [Boolean] Whether the queue is closed.
		def closed?
			@closed
		end

		# @attribute [Array] The items in the classic queue.
		attr :items

		# @returns [Integer] The number of items currently waiting to be handed out
		#   (classic items plus acknowledgement pending entries).
		def size
			@mutex.synchronize do
				@items.size + @pending.size
			end
		end

		# @returns [Boolean] Whether the queue is empty.
		def empty?
			@mutex.synchronize do
				@items.empty? && @pending.empty?
			end
		end

		# @returns [Integer] The number of fibers waiting to dequeue.
		def waiting_count
			@mutex.synchronize do
				@waiting.size
			end
		end

		# @deprecated Use {#waiting_count} instead.
		alias waiting waiting_count

		# @returns [Integer] The number of acknowledgement entries waiting to be claimed.
		def pending_count
			@mutex.synchronize do
				@pending.size
			end
		end
		alias pending_size pending_count

		# @returns [Array] The pending acknowledgement items in their original
		#   enqueue order (a snapshot).
		def pending_items
			@mutex.synchronize do
				@pending.map(&:item).dup
			end
		end

		# @returns [Integer] The number of claim credentials issued but not yet settled.
		def outstanding_count
			@mutex.synchronize do
				@outstanding.size
			end
		end
		alias claims_count outstanding_count
		alias unsettled_count outstanding_count
		alias unacknowledged_count outstanding_count

		# @returns [Array<Claim>] The currently outstanding claim credentials.
		def outstanding_claims
			@mutex.synchronize do
				@outstanding.values.dup
			end
		end
		alias claims outstanding_claims

		# Add an item to the queue.
		#
		# @parameter item [Object] The item to add to the queue.
		def push(item)
			@mutex.synchronize do
				if @closed
					raise ClosedError, "Cannot push items to a closed queue."
				end

				if acknowledgement_mode?
					@pending << Entry.new(next_entry_sequence, item)
					dispatch_claims_locked
					return
				end

				@items << item

				# Wake up the highest priority waiter if any, skipping dead/invalid waiters:
				while waiter = @waiting.pop
					if waiter.valid?
						value = @items.shift
						waiter.signal(value)
						break
					end
					# Dead/invalid waiter discarded, try next one.
				end
			end
		end

		# Compatibility with {::Queue#push}.
		def <<(item)
			self.push(item)
		end

		# Add multiple items to the queue.
		#
		# @parameter items [Array] The items to add to the queue.
		def enqueue(*items)
			@mutex.synchronize do
				if @closed
					raise ClosedError, "Cannot enqueue items to a closed queue."
				end

				if acknowledgement_mode?
					items.each do |item|
						@pending << Entry.new(next_entry_sequence, item)
					end

					# Wake up waiting claimers in priority order, skipping dead/invalid waiters:
					dispatch_claims_locked
					return
				end

				@items.concat(items)

				# Wake up waiting fibers in priority order, skipping dead/invalid waiters:
				while !@items.empty? && (waiter = @waiting.pop)
					if waiter.valid?
						value = @items.shift
						waiter.signal(value)
					end
					# Dead/invalid waiter discarded, continue to next one.
				end
			end
		end

		# Remove and return the next item from the queue.
		#
		# If the queue is empty, this method will block until an item is available or timeout expires.
		# Fibers are served in priority order, with higher priority fibers receiving
		# items first.
		#
		# In acknowledgement mode (either via the `acknowledge:` option or the
		# `ack:`/`acknowledge:`/`receipt:` keyword), this returns a {Claim}
		# credential instead of the raw item.
		#
		# @parameter priority [Numeric] The priority of this consumer (higher = served first).
		# @parameter timeout [Numeric, nil] Maximum time to wait for an item. If nil, waits indefinitely. If 0, returns immediately.
		# @parameter ack [Boolean] Return a {Claim} credential instead of the raw item.
		# @returns [Object, Claim, nil] The next item, a claim credential, or nil if timeout expires / queue settled closed.
		def dequeue(priority: 0, timeout: nil, ack: false, acknowledge: false, receipt: false)
			if @ack_mode || ack || acknowledge || receipt
				return self.claim(priority: priority, timeout: timeout)
			end

			@mutex.synchronize do
				# If queue is closed and empty, return nil immediately:
				if @closed && @items.empty?
					return nil
				end

				# Fast path: if items available and either no waiters or we have higher priority:
				unless @items.empty?
					head = @waiting.peek
					if head.nil? or priority > head.priority
						return @items.shift
					end
				end

				# Handle immediate timeout (non-blocking)
				return nil if timeout == 0

				# Need to wait - create our own condition variable and add to waiting queue:
				sequence = @sequence
				@sequence += 1

				condition = ConditionVariable.new

				begin
					waiter = Waiter.new(Fiber.current, priority, sequence, condition, nil)
					@waiting.push(waiter)

					# Wait for our specific condition variable to be signaled:
					return waiter.wait_for_value(@mutex, timeout)
				ensure
					waiter&.invalidate!
				end
			end
		end

		# Compatibility with {::Queue#pop}.
		#
		# @parameter priority [Numeric] The priority of this consumer.
		# @parameter timeout [Numeric, nil] Maximum time to wait for an item. If nil, waits indefinitely. If 0, returns immediately.
		# @returns [Object, nil] The dequeued item, or nil if timeout expires.
		def pop(priority: 0, timeout: nil, ack: false, acknowledge: false, receipt: false)
			self.dequeue(priority: priority, timeout: timeout, ack: ack, acknowledge: acknowledge, receipt: receipt)
		end

		# Claim the next item and receive an independent acknowledgement
		# credential (领单凭据).
		#
		# Issuing the credential and removing the item from the pending area
		# happen atomically under the queue mutex. The caller settles the claim
		# with {Claim#acknowledge} (after the actual write, for example) or
		# {Claim#return_item} (active return).
		#
		# If the waiting fiber times out or is cancelled before a credential is
		# delivered, only its own wait is withdrawn. If a credential has already
		# been issued but cancellation unwinds this call before the credential is
		# returned to the caller, that item is returned to the pending area
		# exactly once and redispatch is attempted immediately.
		#
		# @parameter priority [Numeric] The priority of this consumer (higher = served first).
		# @parameter timeout [Numeric, nil] Maximum time to wait for a credential.
		# @returns [Claim, nil] The claim credential, or nil on timeout or after
		#   the closed queue has fully settled.
		def claim(priority: 0, timeout: nil)
			@mutex.synchronize do
				@ack_active = true

				reap_dead_claims_locked

				# Closed and fully settled: waiting consumers receive the end.
				if @closed && @pending.empty? && @outstanding.empty?
					return nil
				end

				# Fast path: a pending entry is available and this consumer has
				# priority over the current head waiter (same rule as {#dequeue}).
				unless @pending.empty?
					head = @waiting.peek
					if head.nil? || priority > head.priority
						entry = @pending.shift
						return issue_claim_locked(entry, nil)
					end
				end

				# Handle immediate timeout (non-blocking).
				return nil if timeout == 0

				sequence = @sequence
				@sequence += 1

				condition = ConditionVariable.new
				waiter = Waiter.new(Fiber.current, priority, sequence, condition, nil)
				@waiting.push(waiter)

				delivered = false
				begin
					credential = waiter.wait_for_value(@mutex, timeout)

					if credential.is_a?(Claim)
						# Ownership of the credential transfers to the caller.
						delivered = true
						return credential
					end

					# `nil` is either a close-completion signal or a timeout with
					# no delivery; in both cases this wait simply ends.
					return nil
				ensure
					issued = waiter.value

					if delivered
						# The credential was handed to the caller; settlement is
						# managed via Claim#acknowledge / Claim#return_item. The
						# dead-owner reaper only acts as a safety net.
						waiter.invalidate!
					elsif issued.is_a?(Claim)
						# Dispatch already issued a credential and removed the
						# item from pending, but this call is unwinding (e.g.
						# cancellation delivered after the dispatcher woke the
						# fiber and before it received the credential). Return
						# this item to pending exactly once.
						return_claim_locked(issued)
						waiter.invalidate!
					else
						# No credential was issued: a cancellation or timeout only
						# withdraws this waiter and must not return anyone's item.
						@waiting.delete(waiter)
						waiter.invalidate!
					end
				end
			end
		end

		# Aliases for the claim entry point.
		alias receive claim
		alias fetch claim
		alias acquire claim
		alias dequeue_claim claim
		alias ack_dequeue claim

		# Acknowledge (签收) a claim previously returned by {#claim}.
		#
		# This only records settlement of this copy of the item in this queue; it
		# does not promise to roll back any external system write.
		#
		# @parameter claim [Claim] The credential to acknowledge.
		# @returns [Boolean] `true` if this call settled the claim, `false` for a
		#   stale, unknown or already settled credential.
		def acknowledge_claim(claim)
			@mutex.synchronize do
				return false unless current_open_claim_locked?(claim)

				claim.mark_acknowledged!
				@outstanding.delete(claim.id)
				claim.entry.release_claim!(claim)

				complete_close_locked
				true
			end
		end
		alias acknowledge acknowledge_claim
		alias ack acknowledge_claim
		alias ack_claim acknowledge_claim
		alias confirm_claim acknowledge_claim
		alias sign_claim acknowledge_claim

		# Return (退回) a claimed item to the pending area. The item preserves its
		# original enqueue order; the next dispatch re-selects the current
		# waiters using the existing priority and equal-priority registration
		# rules.
		#
		# @parameter claim [Claim] The credential to return.
		# @returns [Boolean] `true` if the item was returned exactly once, `false`
		#   for a stale, unknown or already settled credential (including a
		#   duplicate return or an old credential after the item was re-claimed).
		def return_claim(claim)
			@mutex.synchronize do
				return_claim_locked(claim)
			end
		end
		alias reject_claim return_claim
		alias release_claim return_claim
		alias redeliver_claim return_claim
		alias requeue_claim return_claim
		alias give_back_claim return_claim
		alias return return_claim

		# @private Used by {Claim#current?} and {Claim#open?}.
		def current_claim?(claim)
			@mutex.synchronize do
				current_open_claim_locked?(claim)
			end
		end

		# Process each item in the queue.
		#
		# @asynchronous Executes the given block concurrently for each item.
		#
		# @parameter priority [Numeric] The priority for processing items.
		# @parameter parent [Interface(:async) | Nil] The parent task to use for async operations.
		# @parameter options [Hash] The options to pass to the task.
		# @yields {|task| ...} When the system is idle, the block will be executed in a new task.
		def async(priority: 0, parent: (@parent or Task.current), **options, &block)
			while item = self.dequeue(priority: priority)
				parent.async(item, **options, &block)
			end
		end

		# Enumerate each item in the queue.
		#
		# @parameter priority [Numeric] The priority for dequeuing items.
		def each(priority: 0)
			while item = self.dequeue(priority: priority)
				yield item
			end
		end

		# Signal the queue with a value, the same as {#enqueue}.
		def signal(value = nil)
			self.enqueue(value)
		end

		# Wait for an item to be available, the same as {#dequeue}.
		#
		# @parameter priority [Numeric] The priority of this consumer.
		def wait(priority: 0)
			self.dequeue(priority: priority)
		end

		private

		def extract_ack_mode(options)
			options.delete(:acknowledge) ||
				options.delete(:acknowledgement) ||
				options.delete(:ack) ||
				options.delete(:receipts) ||
				options.delete(:receipt) ||
				options.delete(:claims) ||
				options.delete(:claim) ||
				false
		end

		def acknowledgement_mode?
			@ack_mode || @ack_active
		end

		def next_entry_sequence
			@entry_sequence += 1
		end

		def current_open_claim_locked?(claim)
			claim.is_a?(Claim) &&
				claim.state == :open &&
				@outstanding[claim.id].equal?(claim) &&
				claim.entry.current_claim_id == claim.id
		end

		def issue_claim_locked(entry, waiter)
			@claim_sequence += 1
			owner = waiter&.fiber || Fiber.current
			claim = Claim.new(self, @claim_sequence, entry, owner)
			@outstanding[claim.id] = claim
			entry.assign_claim!(claim)
			claim
		end

		# Move pending entries to the current valid waiters in priority/FIFO
		# order. Credential issuance and removal from `@pending` happen within
		# the same critical section.
		def dispatch_claims_locked
			while !@pending.empty? && (waiter = @waiting.pop)
				if waiter.valid?
					entry = @pending.shift
					claim = issue_claim_locked(entry, waiter)
					waiter.signal(claim)
				end
				# Dead/invalid waiters are discarded; their own unwind cleanup
				# withdraws them from the heap.
			end
		end

		# Settle a claim as returned and requeue its entry in original order,
		# then redispatch and check close completion. This is the single
		# once-only return path used by explicit returns, cancellation unwind
		# and the dead-owner reaper.
		def return_claim_locked(claim)
			return false unless current_open_claim_locked?(claim)

			claim.mark_returned!
			@outstanding.delete(claim.id)
			claim.entry.release_claim!(claim)

			# Reinsert preserving the original enqueue sequence order.
			@pending << claim.entry
			@pending.sort_by!(&:sequence)

			dispatch_claims_locked
			complete_close_locked
			true
		end

		# After close, waiting consumers may receive the end only once there are
		# no pending entries and no outstanding credentials.
		def complete_close_locked
			return unless @closed
			return unless @pending.empty? && @outstanding.empty?

			while waiter = @waiting.pop
				waiter.signal(nil)
			end
		end

		# Safety net for claims whose owning fiber terminated (e.g. a task was
		# cancelled after the credential was delivered but before it was
		# acknowledged). Such items are returned exactly once.
		def reap_dead_claims_locked
			@outstanding.values.dup.each do |claim|
				owner = claim.owner_fiber
				if owner.nil? || !owner.alive?
					return_claim_locked(claim)
				end
			end
		end
	end

	# A priority queue configured for acknowledgement (签收) usage by default:
	# {PriorityQueue#dequeue}/{PriorityQueue#pop} return {PriorityQueue::Claim}
	# credentials and {PriorityQueue#close} settles pending and outstanding work
	# before releasing waiters.
	class AcknowledgedPriorityQueue < PriorityQueue
		def initialize(parent: nil, **options)
			super(parent: parent, acknowledge: true, **options)
		end
	end

	# A nested alias for {AcknowledgedPriorityQueue}.
	class PriorityQueue::Acknowledged < AcknowledgedPriorityQueue
	end

	# Convenience aliases for the acknowledgement-style priority queue.
	class AcknowledgedQueue < AcknowledgedPriorityQueue
	end

	class AcknowledgementQueue < AcknowledgedPriorityQueue
	end

	class ReceiptQueue < AcknowledgedPriorityQueue
	end

	class AckQueue < AcknowledgedPriorityQueue
	end

	class ClaimQueue < AcknowledgedPriorityQueue
	end

	# Nested aliases under {PriorityQueue}.
	class PriorityQueue::AcknowledgementQueue < AcknowledgedPriorityQueue
	end

	class PriorityQueue::ReceiptQueue < ReceiptQueue
	end

	class PriorityQueue::AckQueue < AckQueue
	end

	class PriorityQueue::ClaimQueue < ClaimQueue
	end
end
