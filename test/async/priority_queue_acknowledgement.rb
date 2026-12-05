# frozen_string_literal: true

# Released under the MIT License.
# Copyright, 2026, by Shopify Inc.
# Copyright, 2026, by Samuel Williams.

require "async/priority_queue"
require "async/notification"
require "sus/fixtures/async"

describe Async::PriorityQueue do
	include Sus::Fixtures::Async::ReactorContext

	let(:queue) {Async::PriorityQueue.new}

	# Poll a condition while yielding to the reactor. The waits are
	# condition-driven scheduling checkpoints, not fixed timing assumptions.
	def wait_until(timeout: 5.0)
		deadline = Process.clock_gettime(Process::CLOCK_MONOTONIC) + timeout
		until yield
			if Process.clock_gettime(Process::CLOCK_MONOTONIC) > deadline
				raise "Timed out waiting for condition."
			end
			sleep(0.001)
		end
	end

	with "#claim" do
		it "issues an independent credential atomically with removing the pending item" do
			claims = []

			low = reactor.async do
				claim = queue.claim(priority: 1)
				claims << [:low, claim]
			end

			high = reactor.async do
				claim = queue.claim(priority: 10)
				claims << [:high, claim]
			end

			wait_until {queue.waiting_count == 2}

			queue.enqueue(:r1, :r2, :r3)

			wait_until {claims.size == 2}
			high.wait
			low.wait

			expect(claims.map{|_, claim| claim.item}).to be == [:r1, :r2]
			expect(claims.first.last.id).not.to be == claims.last.last.id
			expect(queue.pending_items).to be == [:r3]
			expect(queue.outstanding_count).to be == 2

			claims.each{|_, claim| claim.acknowledge}
			expect(queue.outstanding_count).to be == 0
			expect(queue.pending_items).to be == [:r3]
		end

		it "allows the holder to acknowledge after the write" do
			claim = nil
			task = reactor.async do
				claim = queue.claim(priority: 1)
			end

			wait_until {queue.waiting_count == 1}
			queue.push(:order)
			task.wait

			expect(claim.item).to be == :order
			expect(claim).to be(:open?)
			expect(claim.acknowledge).to be == true
			expect(claim).to be(:acknowledged?)
			expect(claim.acknowledge).to be == false
			expect(queue.outstanding_count).to be == 0
		end

		it "allows an active return and preserves original enqueue order" do
			h_claim = nil
			l_claim = nil
			h_hold = Async::Notification.new
			l_hold = Async::Notification.new

			high = reactor.async do
				h_claim = queue.claim(priority: 10)
				h_hold.wait
				h_claim.acknowledge
			end

			low = reactor.async do
				l_claim = queue.claim(priority: 1)
				l_hold.wait
				l_claim.acknowledge
			end

			wait_until {queue.waiting_count == 2}
			queue.enqueue(:r1, :r2, :r3)
			wait_until do
				h_claim && h_claim.item == :r1 && l_claim && l_claim.item == :r2 &&
					h_hold.waiting? && l_hold.waiting?
			end

			# Return r1 actively; r3 is still pending, so order must be r1, r3.
			expect(h_claim.return).to be == true
			expect(h_claim.return_item).to be == false
			expect(h_claim.acknowledge).to be == false
			expect(queue.pending_items).to be == [:r1, :r3]
			expect(h_claim.returned?).to be == true

			# A fresh waiter is selected by priority on the next dispatch.
			p_claim = nil
			p_hold = Async::Notification.new
			p = reactor.async do
				p_claim = queue.claim(priority: 50)
				p_hold.wait
				p_claim.acknowledge
			end
			wait_until {p_claim && p_claim.item == :r1}
			expect(p_claim.id).not.to be == h_claim.id
			expect(queue.pending_items).to be == [:r3]

			wait_until {p_hold.waiting?}
			p_hold.signal
			p.wait
			expect(p_claim.acknowledged?).to be == true

			wait_until {l_hold.waiting?}
			l_hold.signal
			low.wait
			expect(l_claim.acknowledged?).to be == true

			wait_until {h_hold.waiting?}
			h_hold.signal
			high.wait
		end

		it "returns a claim exactly once when the waiting fiber is cancelled before delivery" do
			events = []
			l_state = :start

			low = reactor.async do
				claim = queue.claim(priority: 1)
				events << [:l, claim.item]
				claim.acknowledge
				events << [:l_ack, claim.item]
				l_state = :acked
			end

			wait_until {queue.waiting_count == 1}

			high = reactor.async do
				claim = queue.claim(priority: 10)
				events << [:h, claim.item]
				Async::Notification.new.wait
			end

			wait_until {queue.waiting_count == 2}
			queue.enqueue(:r1, :r2, :r3)

			# The credential for r1 has been issued atomically with its removal
			# from pending, but H has not yet received the return value.
			old_h = queue.outstanding_claims.find{|claim| claim.item == :r1}
			old_l = queue.outstanding_claims.find{|claim| claim.item == :r2}
			expect(old_h).not.to be_nil
			expect(old_l).not.to be_nil

			# Cancel H in that window. Its unwind must return r1 once; the
			# selector may also pump L, which signs r2 on its own.
			high.cancel
			expect(high).to be(:cancelled?)
			expect(old_h.returned?).to be == true
			expect(queue.pending_items).to be == [:r1, :r3]
			expect(old_l.returned?).to be == false
			expect(queue.outstanding_claims.all?{|claim| claim.item == :r2}).to be == true if queue.outstanding_count == 1

			high.wait
			wait_until {l_state == :acked}
			low.wait
			expect(events).to be == [[:l, :r2], [:l_ack, :r2]]
			expect(old_l.acknowledged?).to be == true

			queue.close
			expect(queue.closed?).to be == true
			expect(queue.pending_items).to be == [:r1, :r3]

			# Next dispatch hands r1 to a new claim; the stale H credential
			# (even if it is the delayed r1 ticket) cannot settle the new claim.
			w_claim = nil
			w_hold = Async::Notification.new
			w_acked = Async::Notification.new
			w = reactor.async do
				w_claim = queue.claim(priority: 5)
				w_hold.wait
				w_claim.acknowledge
				w_acked.signal
			end
			wait_until {w_claim && w_claim.item == :r1}
			expect(w_claim.id).not.to be == old_h.id
			expect(w_claim.current?).to be == true

			expect(old_h.acknowledge).to be == false
			expect(old_h.ack).to be == false
			expect(old_h.return).to be == false
			expect(old_h.nack).to be == false
			expect(w_claim.open?).to be == true
			expect(queue.pending_items).to be == [:r3]

			wait_until {w_hold.waiting?}
			w_hold.signal
			w_acked.wait
			w.wait
			expect(w_claim.acknowledged?).to be == true

			# r3 is dispatched next and signed; a timeout-less waiter only
			# receives the end after everything settles.
			w2_claim = nil
			w2_hold = Async::Notification.new
			w2_acked = Async::Notification.new
			w2 = reactor.async do
				w2_claim = queue.claim(priority: 1)
				w2_hold.wait
				w2_claim.acknowledge
				w2_acked.signal
			end
			wait_until {w2_claim && w2_claim.item == :r3}

			x_result = :waiting
			x = reactor.async {x_result = queue.claim(priority: 0)}
			wait_until {queue.waiting_count == 1}
			sleep(0.01)
			expect(x_result).to be == :waiting
			expect(x).to be(:running?)

			wait_until {w2_hold.waiting?}
			w2_hold.signal
			w2_acked.wait
			w2.wait
			x.wait
			expect(w2_claim.acknowledged?).to be == true
			expect(x_result).to be_nil
			expect(queue.waiting_count).to be == 0
		end

		it "does not release waiting consumers at close while claims are outstanding" do
			h_claim = nil
			h_hold = Async::Notification.new

			low = reactor.async do
				claim = queue.claim(priority: 1)
				expect(claim.item).to be == :r2
				claim.acknowledge
			end

			high = reactor.async do
				h_claim = queue.claim(priority: 10)
				h_hold.wait
				h_claim.acknowledge
			end

			wait_until {queue.waiting_count == 2}
			queue.enqueue(:r1, :r2, :r3)
			wait_until {h_claim && h_claim.item == :r1}
			low.wait

			queue.close
			expect(queue.outstanding_count).to be == 1

			w_claim = nil
			w = reactor.async do
				w_claim = queue.claim(priority: 1)
				w_claim.acknowledge
			end
			wait_until {w_claim && w_claim.item == :r3}
			w.wait

			x_result = :waiting
			x = reactor.async {x_result = queue.claim(priority: 0)}
			wait_until {queue.waiting_count == 1}
			sleep(0.01)
			expect(x_result).to be == :waiting

			h_hold.signal
			high.wait
			x.wait

			expect(h_claim.acknowledged?).to be == true
			expect(x_result).to be_nil
		end

		it "preserves equal-priority registration order through a plain timeout replay" do
			order = []
			a_claim = nil
			b_claim = nil

			a = reactor.async do
				claim = queue.claim(priority: 5)
				a_claim = claim
				order << [:a, claim.item]
				claim.acknowledge
			end

			b = reactor.async do
				claim = queue.claim(priority: 5)
				b_claim = claim
				order << [:b, claim.item]
				claim.acknowledge
			end

			wait_until {queue.waiting_count == 2}

			timed_out = :pending
			t = reactor.async {timed_out = queue.claim(priority: 5, timeout: 0.05)}
			wait_until {queue.waiting_count == 3}
			t.wait
			expect(timed_out).to be_nil
			wait_until {queue.waiting_count == 2}
			expect(queue.outstanding_count).to be == 0

			queue.enqueue(:r1, :r2)
			a.wait
			b.wait

			expect(order).to be == [[:a, :r1], [:b, :r2]]
			expect(a_claim.acknowledged?).to be == true
			expect(b_claim.acknowledged?).to be == true
			expect(queue.pending_items).to be == []
		end

		it "withdraws only its own wait when a credential-less waiter is cancelled" do
			other_claim = nil
			cancelled = reactor.async {queue.claim(priority: 10)}
			survivor = reactor.async do
				other_claim = queue.claim(priority: 1)
			end

			wait_until {queue.waiting_count == 2}
			cancelled.cancel
			cancelled.wait
			expect(cancelled).to be(:cancelled?)
			wait_until {queue.waiting_count == 1}

			queue.push(:kept)
			survivor.wait
			expect(other_claim.item).to be == :kept
			other_claim.acknowledge
		end
	end

	with "acknowledgement mode options" do
		it "enables claim behaviour via the acknowledge option and aliases" do
			ack_queue = Async::PriorityQueue.new(acknowledge: true)
			ack_queue.enqueue(:item)
			claim = ack_queue.dequeue(priority: 1)
			expect(claim).to be_a(Async::PriorityQueue::Claim)
			expect(claim.item).to be == :item
			claim.acknowledge
			ack_queue.close

			alias_queue = Async::PriorityQueue.new(ack: true)
			alias_queue.enqueue(:other)
			expect(alias_queue.pop(ack: true).item).to be == :other
			alias_queue.close

			expect(Async::AcknowledgedPriorityQueue.new).to be_a(Async::PriorityQueue)
			expect(Async::PriorityQueue::Acknowledged.new).to be_a(Async::AcknowledgedPriorityQueue)
			expect(Async::ReceiptQueue.new).to be_a(Async::PriorityQueue)
			expect(Async::AckQueue.new).to be_a(Async::PriorityQueue)
			expect(Async::ClaimQueue.new).to be_a(Async::PriorityQueue)
		end

		it "keeps classic dequeue and close behaviour on a default queue" do
			classic = Async::PriorityQueue.new
			task = reactor.async {classic.dequeue(priority: 5)}
			wait_until {classic.waiting_count == 1}
			classic.close
			expect(task.wait).to be_nil
			expect(classic.closed?).to be == true

			expect do
				classic.push(:item)
			end.to raise_exception(Async::PriorityQueue::ClosedError)
		end
	end
end
