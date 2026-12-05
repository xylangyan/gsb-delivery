# frozen_string_literal: true

require "batch_loader"

RSpec.describe BatchLoader::Lens do
  STATION = :station_jia

  after do
    BatchLoader::Executor.clear_current
  end

  def build_store
    BatchLoader::Lens::VersionedDescriptionStore.new
  end

  def build_loader(store)
    BatchLoader::Lens::DescriptionLoader.new(store)
  end

  def publish(store, dedicated:, defaults:)
    store.publish_version(
      dedicated: dedicated.transform_keys { |lens| [STATION, lens] },
      defaults: { STATION => defaults }
    )
  end

  describe "versioned hand-over" do
    let(:store) { build_store }
    let(:loader) { build_loader(store) }
    let(:batch_id) { loader.new_batch_id }

    it "keeps snapshot and active handles consistent across corrections" do
      publish(store, dedicated: { B: "10" }, defaults: 10)

      handles = loader.hand_over(
        station: STATION, lenses: %i[A B], batch_id: batch_id, snapshot_version: 1
      )
      expect(store.tickets).to be_empty

      active_a = handles[:A][:active]
      active_b = handles[:B][:active]
      snapshot_a = handles[:A][:snapshot]

      expect(active_a.active?).to eq(true)
      expect(snapshot_a.snapshot?).to eq(true)
      expect(snapshot_a.pinned_version).to eq(1)

      first_a = active_a.sync
      first_b = active_b.sync

      expect(first_a.value).to eq(10)
      expect(first_a.source).to eq(:default)
      expect(first_a.version).to eq(1)
      expect(first_b.value).to eq("10")
      expect(first_b.source).to eq(:dedicated)
      expect(first_b.version).to eq(1)

      expect(active_a.sync).to equal(first_a)
      expect(active_b.sync).to equal(first_b)

      tickets_after_first_round = store.tickets.dup
      expect(tickets_after_first_round.size).to eq(3)

      publish(store, dedicated: { A: "10", B: "10" }, defaults: 11)

      changes = store.changes_for(2)
      dedicated_change = changes.dedicated.find { |change| change.key == [STATION, :A] }
      default_change = changes.defaults.find { |change| change.key == STATION }
      expect(dedicated_change.kind).to eq(:added)
      expect(dedicated_change.to).to eq("10")
      expect(default_change.kind).to eq(:updated)
      expect(default_change.from).to eq(10)
      expect(default_change.to).to eq(11)
      expect(changes.dedicated.any? { |change| change.key == [STATION, :B] }).to eq(false)

      second_a = active_a.sync
      second_b = active_b.sync

      expect(second_a.value).to eq("10")
      expect(second_a.source).to eq(:dedicated)
      expect(second_a.version).to eq(2)

      expect(second_b.value).to eq("10")
      expect(second_b.source).to eq(:dedicated)
      expect(second_b.ticket_ids).to eq(first_b.ticket_ids)

      b_dedicated_tickets = store.tickets.select do |ticket|
        ticket.source == :dedicated && ticket.key == [STATION, :B]
      end
      expect(b_dedicated_tickets.size).to eq(1)

      a_v2_ticket = store.tickets.find do |ticket|
        ticket.source == :dedicated && ticket.version == 2 && ticket.key == [STATION, :A]
      end
      expect(a_v2_ticket.status).to eq(:fulfilled)
      expect(second_a.ticket_ids).to eq([a_v2_ticket.id])

      expect(first_a.value).to eq(10)
      expect(first_a.source).to eq(:default)
      expect(first_a.version).to eq(1)
      expect(first_b.value).to eq("10")
      expect { first_a.value }.not_to raise_error

      snapshot_resolution = snapshot_a.sync
      expect(snapshot_resolution.value).to eq(10)
      expect(snapshot_resolution.source).to eq(:default)
      expect(snapshot_resolution.version).to eq(1)
      expect(snapshot_resolution.ticket_ids).to eq(first_a.ticket_ids)

      publish(store, dedicated: { B: "10" }, defaults: 11)

      third_a = active_a.sync
      expect(third_a.value).to eq(11)
      expect(third_a.source).to eq(:default)
      expect(third_a.version).to eq(3)
      third_a.ticket_ids.each do |ticket_id|
        expect(store.ticket(ticket_id).version).to eq(3)
      end

      publish(store, dedicated: { A: "", B: "10" }, defaults: 12)

      fourth_a = active_a.sync
      expect(fourth_a.value).to eq("")
      expect(fourth_a.source).to eq(:dedicated)
      expect(fourth_a.version).to eq(4)
      expect(fourth_a.value).not_to eq(12)
    end

    it "treats an empty string as an explicit dedicated value" do
      publish(store, dedicated: { A: "" }, defaults: 12)
      handle = loader.active_handle(station: STATION, lens: :A, batch_id: batch_id)

      resolution = handle.sync
      expect(resolution.value).to eq("")
      expect(resolution.source).to eq(:dedicated)
      expect(store.tickets.map(&:source)).to eq([:dedicated])
    end
  end

  describe "batching" do
    it "flushes the two active handles together instead of querying separately" do
      store = build_store
      loader = build_loader(store)
      publish(store, dedicated: { B: "10" }, defaults: 10)
      batch_id = loader.new_batch_id

      handles = [
        loader.active_handle(station: STATION, lens: :A, batch_id: batch_id),
        loader.active_handle(station: STATION, lens: :B, batch_id: batch_id)
      ]
      resolutions = loader.sync_all(handles)

      expect(resolutions.map(&:value)).to eq([10, "10"])
      expect(loader.flush_count(station: STATION, batch_id: batch_id)).to eq(2)

      dedicated_flushes = loader.read_log.select { |entry| entry[:source] == :dedicated }
      expect(dedicated_flushes.map { |entry| entry[:key] }).to eq([[STATION, :A], [STATION, :B]])
    end

    it "falls back to separate flushes when handles are expanded one by one" do
      store = build_store
      loader = build_loader(store)
      publish(store, dedicated: { B: "10" }, defaults: 10)
      batch_id = loader.new_batch_id

      loader.active_handle(station: STATION, lens: :A, batch_id: batch_id).sync
      loader.active_handle(station: STATION, lens: :B, batch_id: batch_id).sync

      expect(loader.flush_count(station: STATION, batch_id: batch_id)).to eq(3)
    end

    it "fetches each source/version/key from the store at most once on a proxy" do
      store = build_store
      loader = build_loader(store)
      publish(store, dedicated: { B: "10" }, defaults: 10)
      batch_id = loader.new_batch_id

      handle_a = loader.active_handle(station: STATION, lens: :A, batch_id: batch_id)
      handle_b = loader.active_handle(station: STATION, lens: :B, batch_id: batch_id)
      3.times { handle_a.sync }
      3.times { handle_b.sync }

      keys = loader.read_log.map { |entry| [entry[:source], entry[:version], entry[:key]] }
      expect(keys).to eq(keys.uniq)
      expect(store.tickets.size).to eq(3)
    end
  end

  describe "cross-version reuse on the same proxy" do
    it "reuses unchanged found rows without issuing new tickets, but re-queries old misses" do
      store = build_store
      loader = build_loader(store)
      publish(store, dedicated: { B: "10" }, defaults: 10)
      batch_id = loader.new_batch_id

      b_v1 = loader.active_handle(station: STATION, lens: :B, batch_id: batch_id).sync
      c_v1 = loader.active_handle(station: STATION, lens: :C, batch_id: batch_id).sync
      expect(b_v1.source).to eq(:dedicated)
      expect(c_v1.source).to eq(:default)

      publish(store, dedicated: { B: "10", D: "20" }, defaults: 10)

      b_v2 = loader.active_handle(station: STATION, lens: :B, batch_id: batch_id).sync
      c_v2 = loader.active_handle(station: STATION, lens: :C, batch_id: batch_id).sync
      d_v2 = loader.active_handle(station: STATION, lens: :D, batch_id: batch_id).sync

      expect(b_v2.version).to eq(2)
      expect(b_v2.ticket_ids).to eq(b_v1.ticket_ids)
      expect(b_v2.value).to eq("10")

      expect(c_v2.version).to eq(2)
      expect(c_v2.source).to eq(:default)
      c_dedicated_ticket = store.ticket(c_v2.ticket_ids.first)
      expect(c_dedicated_ticket.version).to eq(2)
      expect(c_dedicated_ticket.status).to eq(:missed)
      expect(c_v2.ticket_ids.last).to eq(c_v1.ticket_ids.last)

      expect(d_v2.source).to eq(:dedicated)
      expect(d_v2.value).to eq("20")

      v2_reads = loader.read_log.select { |entry| entry[:version] == 2 }
      expect(v2_reads.map { |entry| [entry[:source], entry[:key]] }).to eq(
        [[:dedicated, [STATION, :C]], [:dedicated, [STATION, :D]]]
      )
    end

    it "re-reads rows whose key appears in a change manifest" do
      store = build_store
      loader = build_loader(store)
      publish(store, dedicated: {}, defaults: 10)
      batch_id = loader.new_batch_id

      first = loader.active_handle(station: STATION, lens: :A, batch_id: batch_id).sync
      expect(first.value).to eq(10)

      publish(store, dedicated: {}, defaults: 11)
      second = loader.active_handle(station: STATION, lens: :A, batch_id: batch_id).sync

      expect(second.value).to eq(11)
      expect(second.ticket_ids).not_to eq(first.ticket_ids)
      expect(loader.read_log.select { |entry| entry[:source] == :default }.map { |entry| entry[:version] }).to eq([1, 2])
    end
  end

  describe "pausable correction while a fetch is in flight" do
    it "lets the started snapshot finish on the old version and re-queries the active handle" do
      store = build_store
      loader = build_loader(store)
      publish(store, dedicated: { B: "10" }, defaults: 10)
      batch_id = loader.new_batch_id

      store.pause!
      snapshot = loader.snapshot_handle(
        station: STATION, lens: :A, version: 1, batch_id: batch_id
      )
      thread = Thread.new { snapshot.sync }

      wait_for do
        store.tickets.any? { |ticket| ticket.status == :pending }
      end

      publish(store, dedicated: { A: "10", B: "10" }, defaults: 11)
      store.resume!
      snapshot_resolution = thread.value

      expect(snapshot_resolution.version).to eq(1)
      expect(snapshot_resolution.value).to eq(10)
      expect(snapshot_resolution.source).to eq(:default)
      snapshot_resolution.ticket_ids.each do |ticket_id|
        expect(store.ticket(ticket_id).version).to eq(1)
      end

      active = loader.active_handle(station: STATION, lens: :A, batch_id: batch_id)
      active_resolution = active.sync
      expect(active_resolution.version).to eq(2)
      expect(active_resolution.value).to eq("10")
      expect(active_resolution.source).to eq(:dedicated)

      loader.read_log.each do |entry|
        next unless entry[:source] == :default

        ticket = store.ticket(entry[:ticket_id])
        expect(ticket.version).to eq(entry[:version])
      end
    end

    it "coalesces concurrent calls for the same source, version and key onto one ticket" do
      store = build_store
      publish(store, dedicated: {}, defaults: 10)
      store.pause!

      threads = 2.times.map do
        Thread.new do
          store.fetch_dedicated(version: 1, station: STATION, lens: :A)
        end
      end

      wait_for do
        store.tickets.count { |ticket| ticket.source == :dedicated && ticket.key == [STATION, :A] } == 1 &&
          store.tickets.any? { |ticket| ticket.status == :pending }
      end

      store.resume!
      fetches = threads.map(&:value)

      expect(fetches.map(&:ticket_id).uniq.size).to eq(1)
      expect(fetches.first.found?).to eq(false)
      expect(
        store.tickets.count { |ticket| ticket.source == :dedicated && ticket.key == [STATION, :A] }
      ).to eq(1)
    end

    it "refuses to stitch a stale dedicated miss onto a newer default" do
      store = build_store
      loader = build_loader(store)
      publish(store, dedicated: {}, defaults: 10)
      batch_id = loader.new_batch_id

      miss_row = loader.send(:read_row, loader.send(:proxy_for, STATION, batch_id), :dedicated, 1, [STATION, :A])
      expect(miss_row.found?).to eq(false)

      expect do
        loader.send(:guard_against_stitch!, 2, miss_row.ticket_id)
      end.to raise_error(BatchLoader::Lens::VersionStitchError)
    end

    it "backs a newer default fallback with a fresh same-version miss, never a stitched old ticket" do
      store = build_store
      loader = build_loader(store)
      publish(store, dedicated: {}, defaults: 10)
      batch_id = loader.new_batch_id
      handle = loader.active_handle(station: STATION, lens: :A, batch_id: batch_id)

      first = handle.sync
      expect(first.value).to eq(10)
      first.ticket_ids.each { |id| expect(store.ticket(id).version).to eq(1) }
      expect(store.ticket(first.ticket_ids.first).status).to eq(:missed)

      publish(store, dedicated: {}, defaults: 11)
      second = handle.sync

      expect(second.value).to eq(11)
      expect(second.source).to eq(:default)
      expect(second.version).to eq(2)
      second.ticket_ids.each { |id| expect(store.ticket(id).version).to eq(2) }
      expect(second.ticket_ids).not_to include(*first.ticket_ids)
      expect(store.ticket(second.ticket_ids.first).status).to eq(:missed)
    end
  end

  describe "immutability and change manifests" do
    it "exposes frozen versions and per-version change lists" do
      store = build_store
      publish(store, dedicated: { A: "10" }, defaults: 10)
      publish(store, dedicated: { A: "11" }, defaults: 11)

      expect(store.version(1)).to be_frozen
      expect(store.version(1).dedicated).to be_frozen
      expect(store.version(2).defaults).to be_frozen
      expect(store.changes_for(2)).to be_frozen

      dedicated_change = store.changes_for(2).dedicated.first
      expect(dedicated_change.kind).to eq(:updated)
      expect(dedicated_change.from).to eq("10")
      expect(dedicated_change.to).to eq("11")

      expect { store.version(1).dedicated[:new] = 1 }.to raise_error(FrozenError)
    end

    it "freezes resolved values, tickets and read log entries" do
      store = build_store
      loader = build_loader(store)
      publish(store, dedicated: { B: "10" }, defaults: 10)
      batch_id = loader.new_batch_id

      resolution = loader.active_handle(station: STATION, lens: :B, batch_id: batch_id).sync
      expect(resolution).to be_frozen
      expect { resolution.value << "x" }.to raise_error(FrozenError)

      ticket = store.tickets.first
      expect(ticket).to be_frozen
      expect { ticket.status = :missed }.to raise_error(FrozenError)
      expect(loader.read_log.first).to be_frozen
    end

    it "raises on unknown versions" do
      store = build_store
      expect { store.version(99) }.to raise_error(BatchLoader::Lens::VersionedDescriptionStore::UnknownVersionError)
      expect { store.changes_for(99) }.to raise_error(BatchLoader::Lens::VersionedDescriptionStore::UnknownVersionError)
    end
  end

  def wait_for(timeout: 2)
    deadline = Time.now + timeout
    loop do
      result = yield
      return result if result
      raise "wait_for timed out" if Time.now >= deadline

      sleep 0.01
    end
  end
end
