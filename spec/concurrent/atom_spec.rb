require_relative 'concern/observable_shared'
require 'concurrent/atom'
require 'concurrent/atomic/count_down_latch'
require 'concurrent/atomic/atomic_fixnum'

module Concurrent

  RSpec.describe Atom do

    context 'construction' do

      it 'sets the initial value to the given value' do
        atom = Atom.new(42)
        expect(atom.value).to eq 42
      end
    end

    context '#compare_and_set' do

      it 'sets the new value if the current value matches' do
        atom = Atom.new(42)
        atom.compare_and_set(42, :foo)
        expect(atom.value).to eq :foo
      end

      it 'returns true if the current value matches' do
        atom = Atom.new(42)
        expect(atom.compare_and_set(42, :foo)).to be true
      end

      it 'rejects the new value if the current value does not match' do
        atom = Atom.new(42)
        atom.compare_and_set(:foo, 'bar')
        expect(atom.value).to eq 42
      end

      it 'returns false if the current value does not match' do
        atom = Atom.new(42)
        expect(atom.compare_and_set(:foo, 'bar')).to be false
      end

      it 'rejects the new value if the validator returns false' do
        validator = ->(value){ false }
        atom = Atom.new(42, validator: validator)
        atom.compare_and_set(42, :foo)
        expect(atom.value).to eq 42
      end

      it 'rejects the new value if the validator raises an exception' do
        validator = ->(value){ raise StandardError }
        atom = Atom.new(42, validator: validator)
        atom.compare_and_set(42, :foo)
        expect(atom.value).to eq 42
      end

      it 'returns false if the validator returns false' do
        validator = ->(value){ false }
        atom = Atom.new(42, validator: validator)
        expect(atom.compare_and_set(42, :foo)).to be false
      end

      it 'returns false if the validator raises an exception' do
        validator = ->(value){ raise StandardError }
        atom = Atom.new(42, validator: validator)
        expect(atom.compare_and_set(42, :foo)).to be false
      end
    end

    context '#swap' do

      it 'raises an exception when no block is given' do
        atom = Atom.new(42)
        expect {
          atom.swap
        }.to raise_error(ArgumentError)
      end

      it 'passes the current value to the block' do
        actual = nil
        expected = 42
        atom = Atom.new(expected)
        atom.swap do |value|
          actual = value
        end
        expect(actual).to eq expected
      end

      it 'passes all arguments to the block' do
        actual = nil
        expected = [1, 2, 3]
        atom = Atom.new(42)
        atom.swap(*expected) do |value, *args|
          actual = args
        end
        expect(actual).to eq expected
      end

      it 'sets the new value to the result of the block' do
        atom = Atom.new(42)
        atom.swap{ :foo }
        expect(atom.value).to eq :foo
      end

      it 'rejects the new value if the validator returns false' do
        validator = ->(value){ false }
        atom = Atom.new(42, validator: validator)
        atom.swap{ 100 }
        expect(atom.value).to eq 42
      end

      it 'rejects the new value if the validator raises an exception' do
        validator = ->(value){ raise StandardError }
        atom = Atom.new(42, validator: validator)
        atom.swap{ 100 }
        expect(atom.value).to eq 42
      end

      it 'returns the new value on success' do
        atom = Atom.new(42)
        expect(atom.swap{ :foo }).to eq :foo
      end

      it 'returns the old value if the validator returns false' do
        validator = ->(value){ false }
        atom = Atom.new(42, validator: validator)
        expect(atom.swap{ 100 }).to eq 42
      end

      it 'returns the old value if the validator raises an exception' do
        validator = ->(value){ raise StandardError }
        atom = Atom.new(42, validator: validator)
        expect(atom.swap{ 100 }).to eq 42
      end

      it 'calls the block more than once if the value changes underneath' do
        latch1 = Concurrent::CountDownLatch.new
        latch2 = Concurrent::CountDownLatch.new
        counter = Concurrent::AtomicFixnum.new(0)
        atom = Atom.new(0)

        t = in_thread do
          atom.swap do |value|
            latch1.count_down
            latch2.wait(1)
            counter.increment
            42
          end
        end

        latch1.wait(1)
        atom.swap{ 100 }
        latch2.count_down
        t.join(1)

        expect(counter.value).to be > 1
      end

      it 'reraises the exception from block' do
        atom = Atom.new(0)
        expect do
          atom.swap do |value|
            fail 'something went wrong'
          end
        end.to raise_error 'something went wrong'
      end
    end

    context '#reset' do

      it 'sets the new value' do
        atom = Atom.new(42)
        atom.reset(:foo)
        expect(atom.value).to eq :foo
      end

      it 'returns the new value on success' do
        atom = Atom.new(42)
        expect(atom.reset(:foo)).to eq :foo
      end

      it 'returns the new value on success' do
        atom = Atom.new(42)
        expect(atom.reset(:foo)).to eq :foo
      end

      it 'returns the old value if the validator returns false' do
        validator = ->(value){ false }
        atom = Atom.new(42, validator: validator)
        expect(atom.reset(:foo)).to eq 42
      end

      it 'returns the old value if the validator raises an exception' do
        validator = ->(value){ raise StandardError }
        atom = Atom.new(42, validator: validator)
        expect(atom.reset(:foo)).to eq 42
      end
    end

    context :observable do

      subject { Atom.new(0) }

      def trigger_observable(observable)
        observable.reset(42)
      end

      it_behaves_like :observable
    end

    context 'revision subscriptions' do

      it 'delivers an immutable record with revision, old value, and new value' do
        atom = Atom.new(0)
        records = []
        atom.add_revision_subscriber { |record| records << record }

        atom.swap { |value| value + 1 }

        expect(records.size).to eq 1
        record = records.first
        expect(record).to be_frozen
        expect(record.revision).to eq 1
        expect(record.old_value).to eq 0
        expect(record.new_value).to eq 1
        expect(record.change?).to be true
      end

      it 'supports separate callback parameters in old, new, revision order' do
        atom = Atom.new(0)
        seen = []
        atom.add_revision_subscriber { |old, new, revision| seen << [old, new, revision] }

        atom.swap { |value| value + 1 }

        expect(seen).to eq [[0, 1, 1]]
      end

      it 'determines one revision per successful commit' do
        atom = Atom.new(0)
        atom.add_revision_subscriber { |record| }

        expect(atom.compare_and_set(0, 1)).to be true
        expect(atom.compare_and_set(:wrong, 2)).to be false
        atom.reset(2)
        atom.swap { |value| value + 1 }

        expect(atom.revisions.map(&:revision)).to eq [1, 2, 3]
        expect(atom.revisions.map(&:old_value)).to eq [0, 1, 2]
        expect(atom.revisions.map(&:new_value)).to eq [1, 2, 3]
        expect(atom.revision).to eq 3
      end

      it 'records a commit which writes the same value again as a new revision' do
        atom = Atom.new(:same)
        seen = []
        atom.add_revision_subscriber { |record| seen << record }

        expect(atom.compare_and_set(:same, :same)).to be true
        expect(atom.compare_and_set(:same, :same)).to be true

        expect(atom.revisions.map(&:revision)).to eq [1, 2]
        expect(seen.map(&:revision)).to eq [1, 2]
        expect(seen.map(&:change?)).to eq [false, false]
      end

      it 'does not notify for rejected values, failed CAS, or swap retries' do
        atom = Atom.new(0, validator: ->value { value != :rejected })
        seen = []
        atom.add_revision_subscriber { |record| seen << record }

        atom.compare_and_set(0, :rejected)
        atom.compare_and_set(:wrong, 1)
        atom.swap { :rejected }

        expect(seen).to be_empty
        expect(atom.revisions).to be_empty
        expect(atom.revision).to eq 0
      end

      it 'runs the callback outside the Atom commit lock' do
        atom = Atom.new(0)
        entered = Concurrent::CountDownLatch.new(1)
        release = Concurrent::CountDownLatch.new(1)

        atom.add_revision_subscriber do |record|
          if record.revision == 1
            entered.count_down
            release.wait(2)
          end
        end

        first = in_thread { atom.swap { |value| value + 1 } }
        expect(entered.wait(2)).to be true
        expect(atom.value).to eq 1

        second = in_thread { atom.swap { |value| value + 1 } }
        joined = second.join(1)
        release.count_down
        join_with([first, second])

        expect(joined).not_to be_nil
        expect(atom.value).to eq 2
      end

      it 'allows a callback to read and commit to the same Atom' do
        atom = Atom.new(0)
        seen = []
        observed = nil

        atom.add_revision_subscriber do |record|
          seen << record.revision
          if record.revision == 1
            atom.swap { |value| value + 1 }
            observed = atom.value
          end
        end

        atom.swap { |value| value + 1 }

        expect(seen).to eq [1, 2]
        expect(observed).to eq 2
      end

      it 'delivers strictly increasing revisions to every subscriber' do
        atom = Atom.new(0)
        first_seen = []
        second_seen = []
        entered = Concurrent::CountDownLatch.new(1)
        release = Concurrent::CountDownLatch.new(1)

        atom.add_revision_subscriber do |record|
          first_seen << record.revision
          if record.revision == 1
            entered.count_down
            release.wait(2)
          end
        end
        atom.add_revision_subscriber { |record| second_seen << record.revision }

        first = in_thread { atom.swap { |value| value + 1 } }
        expect(entered.wait(2)).to be true
        second = in_thread { atom.swap { |value| value + 1 } }
        joined = second.join(2)
        release.count_down
        join_with([first, second])

        expect(joined).not_to be_nil
        expect(first_seen).to eq [1, 2]
        expect(second_seen).to eq [1, 2]
      end

      it 'delivers a reentrant commit after an intervening commit without reordering' do
        atom = Atom.new(0)
        first_seen = []
        second_seen = []
        entered = Concurrent::CountDownLatch.new(1)
        release = Concurrent::CountDownLatch.new(1)

        atom.add_revision_subscriber do |record|
          first_seen << record.revision
          if record.revision == 1
            entered.count_down
            release.wait(2)
            atom.swap { |value| value + 1 }
          end
        end
        atom.add_revision_subscriber { |record| second_seen << record.revision }

        first = in_thread { atom.swap { |value| value + 1 } }
        expect(entered.wait(2)).to be true
        second = in_thread { atom.swap { |value| value + 1 } }
        expect(second.join(2)).not_to be_nil
        release.count_down
        join_with(first)

        # Revision 3 is committed from inside revision 1's callback, after
        # revision 2 committed on another thread. Neither subscriber may see
        # 3 before 1 or 2.
        expect(first_seen).to eq [1, 2, 3]
        expect(second_seen).to eq [1, 2, 3]
        expect(atom.revisions.map(&:revision)).to eq [1, 2, 3]
        expect(atom.value).to eq 3
      end

      it 'attributes a callback error to its revision without reverting state or skipping other subscribers' do
        atom = Atom.new(0)
        broken_seen = []
        other_seen = []

        broken = atom.add_revision_subscriber do |record|
          broken_seen << record.revision
          raise 'callback failed' if record.revision == 1
        end
        atom.add_revision_subscriber { |record| other_seen << record.revision }

        atom.swap { |value| value + 1 }

        expect(atom.value).to eq 1
        expect(broken_seen).to eq [1]
        expect(other_seen).to eq [1]

        error = atom.last_revision_error
        expect(error).to be_a Concurrent::RevisionCallbackError
        expect(error.revision).to eq 1
        expect(error.old_value).to eq 0
        expect(error.new_value).to eq 1
        expect(error.cause.message).to eq 'callback failed'
        expect(broken.errors.map(&:revision)).to eq [1]
        expect(atom.revision_errors_at(1)).to eq [error]
      end

      it 'can pause callbacks and deliver queued revisions in order after resume' do
        atom = Atom.new(0)
        seen = []
        subscription = atom.add_revision_subscriber { |record| seen << record.revision }

        subscription.pause
        atom.swap { |value| value + 1 }
        atom.swap { |value| value + 1 }

        expect(seen).to be_empty
        expect(subscription.pending_revisions).to eq [1, 2]

        subscription.resume

        expect(seen).to eq [1, 2]
        expect(subscription.delivered_revisions).to eq [1, 2]
      end

      it 'only applies a new subscription to revisions committed after registration' do
        atom = Atom.new(0)
        existing_seen = []
        late_seen = []
        entered = Concurrent::CountDownLatch.new(1)
        release = Concurrent::CountDownLatch.new(1)

        atom.add_revision_subscriber do |record|
          existing_seen << record.revision
          entered.count_down
          release.wait(2)
        end

        first = in_thread { atom.swap { |value| value + 1 } }
        expect(entered.wait(2)).to be true

        atom.add_revision_subscriber { |record| late_seen << record.revision }
        release.count_down
        join_with(first)

        atom.swap { |value| value + 1 }

        expect(existing_seen).to eq [1, 2]
        expect(late_seen).to eq [2]
      end

      it 'still delivers revisions committed before unsubscribe and stops after it' do
        atom = Atom.new(0)
        seen = []
        subscription = atom.add_revision_subscriber { |record| seen << record.revision }

        subscription.pause
        atom.swap { |value| value + 1 }
        subscription.unsubscribe
        atom.swap { |value| value + 1 }

        expect(seen).to eq [1]
        expect(subscription).not_to be_subscribed
      end

      it 'does not prevent other subscribers from being notified after unsubscribe' do
        atom = Atom.new(0)
        first_seen = []
        second_seen = []
        first = atom.add_revision_subscriber { |record| first_seen << record.revision }
        atom.add_revision_subscriber { |record| second_seen << record.revision }

        atom.swap { |value| value + 1 }
        first.unsubscribe
        atom.swap { |value| value + 1 }

        expect(first_seen).to eq [1]
        expect(second_seen).to eq [1, 2]
      end

      it 'keeps an ordered commit log matching the actual commit order' do
        atom = Atom.new(0)
        threads = 3.times.map do
          in_thread { 10.times { atom.swap { |value| value + 1 } } }
        end
        join_with(threads, 10)

        revisions = atom.revisions
        expect(revisions.size).to eq 30
        expect(revisions.map(&:revision)).to eq((1..30).to_a)
        revisions.each_cons(2) do |previous, following|
          expect(following.revision).to eq(previous.revision + 1)
          expect(following.old_value).to eq(previous.new_value)
        end
        expect(atom.value).to eq 30
      end

      it 'leaves the traditional observer API intact' do
        atom = Atom.new(0)
        legacy = []
        atom.add_observer { |time, old_value, new_value| legacy << [time, old_value, new_value] }

        atom.swap { |value| value + 1 }

        expect(legacy.size).to eq 1
        expect(legacy.first[0]).to be_a Time
        expect(legacy.first[1..2]).to eq [0, 1]
        expect(atom.count_observers).to eq 1
      end
    end
  end
end
