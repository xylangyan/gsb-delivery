require "spec_helper"

RSpec.describe BatchLoader::Review do
  class ReviewTestBackend
    attr_reader :calls

    def initialize(data = {}, failure: nil, delay: 0)
      @data = data
      @failure = failure
      @delay = delay
      @calls = []
      @mutex = Mutex.new
    end

    def fetch(ids)
      @mutex.synchronize { @calls << ids.dup }
      sleep(@delay) if @delay > 0
      raise @failure if @failure

      ids.each_with_object([]) do |id, memo|
        memo << [id, @data[id]] if @data.key?(id)
      end
    end

    def call_count
      @mutex.synchronize { @calls.size }
    end

    def fetched_items
      @mutex.synchronize { @calls.flatten.dup }
    end
  end

  let(:device_backend) { ReviewTestBackend.new({"d1" => "DEV1", "d2" => "DEV2", "d3" => nil}) }
  let(:unit_backend) { ReviewTestBackend.new({"u1" => "UNIT1"}) }

  def lazy_term(id, backend, group: nil, depends_on: nil)
    BatchLoader.for(id).batch(key: backend.object_id, review_group: group, depends_on: depends_on) do |ids, loader|
      backend.fetch(ids).each { |item_id, value| loader.call(item_id, value) }
    end
  end

  after do
    BatchLoader::Review.clear_registry!
  end

  describe "a successful review" do
    it "commits only after every group settles and fetches each source exactly once" do
      review = BatchLoader::Review.open(:ok, groups: [:device, :unit]) do |rev|
        device = lazy_term("d1", device_backend, group: :device,
                           depends_on: [{group: :unit, item: "u1"}])
        unit = lazy_term("u1", unit_backend, group: :unit)

        expect(device.__send__(:__sync)).to eq("DEV1")
        expect(unit.__send__(:__sync)).to eq("UNIT1")
        expect(rev.commit!).to eq(true)
        rev
      end

      expect(review).to be_committed
      expect(review.group_effective?(:device)).to eq(true)
      expect(review.group_effective?(:unit)).to eq(true)
      expect(device_backend.call_count).to eq(1)
      expect(unit_backend.call_count).to eq(1)
      expect(review.fetch_count).to eq(2)
      expect(review.fetches_for_attempt(1).size).to eq(2)
    end

    it "does not refetch a source when the same review is synced repeatedly" do
      BatchLoader::Review.open(:cached, groups: [:device]) do |rev|
        device = lazy_term("d1", device_backend, group: :device)
        3.times { device.__send__(:__sync) }
        rev.commit!
      end

      expect(device_backend.call_count).to eq(1)
    end

    it "treats groups as not effective until the review is committed" do
      BatchLoader::Review.open(:timing, groups: [:device, :unit]) do |rev|
        device = lazy_term("d1", device_backend, group: :device)
        unit = lazy_term("u1", unit_backend, group: :unit)
        device.__send__(:__sync)
        unit.__send__(:__sync)

        expect(rev.group_settled?(:device)).to eq(true)
        expect(rev.group_effective?(:device)).to eq(false)
        expect(rev.all_effective?).to eq(false)
        device_key = device.__send__(:__review_proxy).batch_key
        expect(rev.has_committed_value?(device_key, "d1")).to eq(false)

        rev.commit!

        expect(rev.group_effective?(:device)).to eq(true)
        expect(rev.group_effective?(:unit)).to eq(true)
        expect(rev.all_effective?).to eq(true)
        expect(rev.has_committed_value?(device_key, "d1")).to eq(true)
      end
    end
  end

  describe "a group failure" do
    it "keeps the successful group's loaded values readable but not effective" do
      failing_unit = ReviewTestBackend.new({"u1" => "UNIT1"}, failure: RuntimeError.new("unit backend down"))
      review = BatchLoader::Review.open(:fail, groups: [:device, :unit]) do |rev|
        device = lazy_term("d1", device_backend, group: :device,
                           depends_on: [{group: :unit, item: "u1"}])
        unit = lazy_term("u1", failing_unit, group: :unit)

        expect { unit.__send__(:__sync) }.to raise_error("unit backend down")
        expect(device.__send__(:__sync)).to eq("DEV1")
        expect(rev.commit!).to eq(false)
        rev
      end

      expect(review).to be_failed
      expect(review).not_to be_committed
      expect(review.group_effective?(:unit)).to eq(false)
      expect(device_backend.call_count).to eq(1)
    end

    it "exposes the concrete dependency chain of a term waiting on the failed group" do
      failing_unit = ReviewTestBackend.new({}, failure: RuntimeError.new("boom"))
      review = BatchLoader::Review.open(:chain, groups: [:device, :unit]) do |rev|
        device = lazy_term("d1", device_backend, group: :device,
                           depends_on: [{group: :unit, item: "u1"}])
        unit = lazy_term("u1", failing_unit, group: :unit)

        expect { unit.__send__(:__sync) }.to raise_error("boom")
        device.__send__(:__sync) rescue nil
        rev.commit!
        rev
      end

      device_term = review.terms_for_group(:device).find { |term| term.item == "d1" }
      chain = review.dependency_chain_for(device_term.batch_key, "d1")
      expect(chain.map(&:last)).to include("u1")

      unit_term = review.terms_for_group(:unit).first
      expect(unit_term.status).to eq(:failed)
      expect(unit_term.error.message).to eq("boom")
    end
  end

  describe "term states" do
    it "distinguishes an explicitly approved nil from a term that was never submitted" do
      review = BatchLoader::Review.open(:states, groups: [:device]) do |rev|
        approved_nil = lazy_term("d3", device_backend, group: :device)
        missing = lazy_term("d9", device_backend, group: :device)

        approved_nil.__send__(:__sync)
        missing.__send__(:__sync)
        rev.commit!
        rev
      end

      nil_term = review.terms_for_group(:device).find { |term| term.item == "d3" }
      missing_term = review.terms_for_group(:device).find { |term| term.item == "d9" }

      expect(nil_term.status).to eq(:delivered)
      expect(nil_term.value).to be_nil
      expect(missing_term.status).to eq(:missing)
      expect(missing_term.value).to be_nil

      expect(review.term_result(nil_term.batch_key, "d3")).to have_attributes(
        status: :delivered, value: nil
      )
      expect(review.term_result(missing_term.batch_key, "d9")).to have_attributes(
        status: :missing, value: nil
      )
    end

    it "reports a failed term separately from delivered and missing terms" do
      failing = ReviewTestBackend.new({}, failure: RuntimeError.new("nope"))
      review = BatchLoader::Review.open(:three_states, groups: [:device, :unit]) do |rev|
        delivered = lazy_term("d1", device_backend, group: :device)
        failed = lazy_term("u1", failing, group: :unit)

        delivered.__send__(:__sync)
        expect { failed.__send__(:__sync) }.to raise_error("nope")
        rev.commit!
        rev
      end

      statuses = review.results.values.map(&:status)
      expect(statuses).to match_array(%i[delivered failed])
      expect(review.results.values.select(&:failed?).first.error.message).to eq("nope")
    end
  end

  describe "retry after failure" do
    it "reopens only failed terms and never refetches the succeeded source" do
      repaired_unit = ReviewTestBackend.new({}, failure: RuntimeError.new("down"))
      review = BatchLoader::Review.open(:retry, groups: [:device, :unit]) do |rev|
        device = lazy_term("d1", device_backend, group: :device,
                           depends_on: [{group: :unit, item: "u1"}])
        unit = lazy_term("u1", repaired_unit, group: :unit)

        expect { unit.__send__(:__sync) }.to raise_error("down")
        device.__send__(:__sync)
        rev.commit!
        rev
      end

      expect(review.failed?).to eq(true)
      expect(device_backend.call_count).to eq(1)

      repaired_unit.instance_variable_set(:@failure, nil)
      repaired_unit.instance_variable_set(:@data, {"u1" => "UNIT1-NEW"})

      review.activate do |rev|
        reopened = rev.reopen!
        expect(reopened.map(&:item)).to eq(["u1"])
        expect(rev.attempt).to eq(2)

        retried = lazy_term("u1", repaired_unit, group: :unit)
        expect(retried.__send__(:__sync)).to eq("UNIT1-NEW")
        expect(rev.commit!).to eq(true)
      end

      expect(review).to be_committed
      expect(device_backend.call_count).to eq(1)
      expect(repaired_unit.call_count).to eq(2)
      expect(review.fetches_for_attempt(1).size).to eq(2)
      expect(review.fetches_for_attempt(2).size).to eq(1)
      expect(review.fetch_count).to eq(3)
    end
  end

  describe "timeouts" do
    it "raises Review::Timeout naming the groups that never settled" do
      slow_unit = ReviewTestBackend.new({"u1" => "LATE"}, delay: 1)
      review = BatchLoader::Review.open(:slow, groups: [:device, :unit]) do |rev|
        device = lazy_term("d1", device_backend, group: :device)
        device.__send__(:__sync)
        slow = lazy_term("u1", slow_unit, group: :unit)
        worker = Thread.new { slow.__send__(:__sync) }

        expect { rev.commit!(timeout: 0.1) }.to raise_error(
          BatchLoader::Review::Timeout
        ) { |error| expect(error.pending_groups).to include(:unit) }

        worker.join
        rev
      end

      expect(review.attempt).to eq(1)
    end

    it "lets a later commit finish once the slow group resolves" do
      slow_unit = ReviewTestBackend.new({"u1" => "LATE"}, delay: 0.3)
      review = BatchLoader::Review.open(:recover, groups: [:device, :unit]) do |rev|
        device = lazy_term("d1", device_backend, group: :device)
        device.__send__(:__sync)
        slow = lazy_term("u1", slow_unit, group: :unit)
        worker = Thread.new { slow.__send__(:__sync) }

        expect { rev.commit!(timeout: 0.05) }.to raise_error(BatchLoader::Review::Timeout)
        worker.join

        expect(rev.commit!).to eq(true)
        rev
      end

      expect(review).to be_committed
      expect(review.group_effective?(:unit)).to eq(true)
      expect(slow_unit.call_count).to eq(1)
    end
  end

  describe "standing groups without a review" do
    it "resolves through the global executor and is isolated from a failing review" do
      standing_backend = ReviewTestBackend.new({"s1" => "STANDING"})
      failing_unit = ReviewTestBackend.new({}, failure: RuntimeError.new("down"))
      standing_value = nil

      BatchLoader::Review.open(:isolated, groups: [:device, :unit]) do |rev|
        standing = BatchLoader.for("s1").batch do |ids, loader|
          standing_backend.fetch(ids).each { |id, value| loader.call(id, value) }
        end
        unit = lazy_term("u1", failing_unit, group: :unit)

        standing_value = standing.__send__(:__sync)
        expect { unit.__send__(:__sync) }.to raise_error("down")
        rev.commit!
      end

      expect(standing_value).to eq("STANDING")
      expect(standing_backend.call_count).to eq(1)
    end
  end

  describe "the BatchLoader#term_result view" do
    it "exposes delivered, missing and failed states on the lazy object itself" do
      failing_unit = ReviewTestBackend.new({}, failure: RuntimeError.new("boom"))
      results = {}
      BatchLoader::Review.open(:view, groups: [:device, :unit]) do |rev|
        delivered = lazy_term("d1", device_backend, group: :device)
        approved_nil = lazy_term("d3", device_backend, group: :device)
        missing = lazy_term("d9", device_backend, group: :device)
        failed = lazy_term("u1", failing_unit, group: :unit)

        delivered.__send__(:__sync)
        approved_nil.__send__(:__sync)
        missing.__send__(:__sync)
        expect { failed.__send__(:__sync) }.to raise_error("boom")
        rev.commit!

        results[:delivered] = delivered.term_result
        results[:approved_nil] = approved_nil.term_result
        results[:missing] = missing.term_result
        results[:failed] = failed.term_result
      end

      expect(results[:delivered]).to have_attributes(status: :delivered, value: "DEV1")
      expect(results[:approved_nil]).to have_attributes(status: :delivered, value: nil)
      expect(results[:missing]).to have_attributes(status: :missing, value: nil)
      expect(results[:failed]).to have_attributes(status: :failed)
      expect(results[:failed].error.message).to eq("boom")
    end
  end

  describe "concurrent clients" do
    it "keeps each client's review, executor and fetched values isolated" do
      outcomes = []
      threads = 2.times.map do |client|
        Thread.new do
          local_device = ReviewTestBackend.new({"d1" => "DEV-#{client}"})
          local_unit = ReviewTestBackend.new({"u1" => "UNIT-#{client}"})
          BatchLoader::Review.open([:client, client], groups: [:device, :unit]) do |rev|
            device = lazy_term("d1", local_device, group: :device)
            unit = lazy_term("u1", local_unit, group: :unit)
            device.__send__(:__sync)
            unit.__send__(:__sync)
            outcomes << {
              client: client,
              committed: rev.commit!,
              device_calls: local_device.call_count,
              unit_calls: local_unit.call_count
            }
          end
        end
      end
      threads.each(&:join)

      expect(outcomes.size).to eq(2)
      expect(outcomes).to all(include(committed: true, device_calls: 1, unit_calls: 1))
      expect(BatchLoader::Review.registry_size).to eq(2)
    end
  end
end
