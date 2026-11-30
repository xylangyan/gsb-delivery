# encoding: UTF-8

require 'tmpdir'
require 'fileutils'
require 'prometheus/client'
require 'prometheus/client/histogram'
require 'prometheus/client/data_stores/direct_file_store'

describe Prometheus::Client::DataStores::Handover do
  let(:dir) { Dir.mktmpdir("handover_spec") }
  let(:handover) { described_class.new(dir: dir) }

  after { FileUtils.remove_entry(dir) }

  it "registers a source at generation 0 with its bucket layout" do
    note = handover.register(:sentinel, buckets: [5, 10])

    expect(note).to eql(
      "source" => "sentinel",
      "generation" => 0,
      "last_observation" => 0,
      "buckets" => [5.0, 10.0],
    )
    expect(handover.registered?(:sentinel)).to be(true)
  end

  it "does not allow registering the same source twice" do
    handover.register(:sentinel)

    expect { handover.register(:sentinel) }
      .to raise_error(described_class::HandoverError)
  end

  it "advances the confirmed boundary without bumping the generation" do
    handover.register(:sentinel, buckets: [5, 10])
    note = handover.confirm(:sentinel, last_observation: 2)

    expect(note["generation"]).to eql(0)
    expect(note["last_observation"]).to eql(2)
  end

  it "refuses to move the confirmed observation backwards" do
    handover.register(:sentinel)
    handover.confirm(:sentinel, last_observation: 3)

    expect { handover.confirm(:sentinel, last_observation: 2) }
      .to raise_error(described_class::HandoverError)
  end

  it "bumps the monotonic generation on a handshake while keeping the boundary" do
    handover.register(:sentinel, buckets: [5, 10])
    note = handover.handover(:sentinel, last_observation: 2)

    expect(note["generation"]).to eql(1)
    expect(note["last_observation"]).to eql(2)
    expect(note["buckets"]).to eql([5.0, 10.0])
  end

  it "rotates to a new layout without moving the confirmed boundary" do
    handover.register(:sentinel, buckets: [5, 10])
    handover.confirm(:sentinel, last_observation: 4)

    new_note = handover.rotate(:sentinel, buckets: [4, 8])

    expect(new_note["generation"]).to eql(1)
    expect(new_note["last_observation"]).to eql(4)
    expect(new_note["buckets"]).to eql([4.0, 8.0])

    previous = handover.previous_note_for(:sentinel)
    expect(previous["buckets"]).to eql([5.0, 10.0])
    expect(previous["generation"]).to eql(0)
  end

  it "persists notes across instances via an on-disk snapshot" do
    handover.register(:sentinel, buckets: [5, 10])
    handover.confirm(:sentinel, last_observation: 2)

    reopened = described_class.new(dir: dir)
    expect(reopened.note_for(:sentinel)["last_observation"]).to eql(2)
    expect(reopened.snapshot.keys).to eql(["sentinel"])
  end
end

describe Prometheus::Client::DataStores::DirectFileStore do
  let(:dir) { Dir.mktmpdir("dfs_handover_spec") }
  let(:handover) { Prometheus::Client::DataStores::Handover.new(dir: dir) }

  after { FileUtils.remove_entry(dir) }

  def build_store
    described_class.new(dir: dir, handover: handover)
  end

  def build_histogram(buckets: [5, 10], name: :latency)
    Prometheus::Client::Histogram.new(
      name,
      docstring: "collection duration",
      buckets: buckets,
      store_settings: { handover: true },
    )
  end

  describe "explicit enablement" do
    it "rejects handover: true when no Handover is configured" do
      store = described_class.new(dir: dir)

      expect do
        store.for_metric(:latency,
                         metric_type: :histogram,
                         metric_settings: { handover: true })
      end.to raise_error(described_class::InvalidStoreSettingsError)
    end

    it "raises when an observation uses an unregistered source" do
      store = build_store
      metric_store = store.for_metric(:latency,
                                      metric_type: :histogram,
                                      metric_settings: { handover: true })

      expect { metric_store.observation(:unknown) { nil } }
        .to raise_error(described_class::InvalidStoreSettingsError)
    end

    it "keeps ordinary metrics without handover: true on the legacy path" do
      store = build_store
      metric_store = store.for_metric(:plain, metric_type: :counter)

      expect(metric_store.handover_enabled?).to be(false)
      metric_store.increment(labels: {}, by: 1)
      expect(metric_store.all_values).to eql({} => 1.0)
    end

    it "refuses handover operations on a metric that did not opt in" do
      handover.register(:sentinel)
      store = build_store
      metric_store = store.for_metric(:plain, metric_type: :counter)

      expect { metric_store.observation(:sentinel) { nil } }
        .to raise_error(described_class::InvalidStoreSettingsError)
    end
  end

  describe "worker hand-over" do
    before do
      handover.register(:sentinel, buckets: [5, 10])
      handover.register(:other, buckets: [5, 10])
    end

    let(:old_pid) { 1111 }
    let(:new_pid) { 2222 }

    it "counts each observation once across the hand-over and keeps an independent source flowing" do
      Prometheus::Client.config.data_store = build_store

      # Outgoing worker confirms durations 3 and 7, landing either side of the
      # 5 and 10 bucket boundaries.
      allow(Process).to receive(:pid).and_return(old_pid)
      old_histogram = build_histogram
      old_histogram.observe_observation(:sentinel) { |_| old_histogram.observe(3) }
      old_histogram.observe_observation(:sentinel) { |_| old_histogram.observe(7) }
      old_histogram.confirm_observation(:sentinel, 2) # both 3 and 7 confirmed

      # The handshake bumps the handover generation; the incoming worker takes over.
      note = handover.handover(:sentinel, last_observation: 2)
      expect(note["generation"]).to eql(1)

      allow(Process).to receive(:pid).and_return(new_pid)
      new_histogram = build_histogram

      # The incoming worker re-persists the already-confirmed 7 under its original
      # observation id (the duplicate sitting in both process files), then records
      # a fresh observation of 2.
      new_histogram.observe_observation(:sentinel, 2) { new_histogram.observe(7) }
      new_histogram.observe_observation(:sentinel) { |_| new_histogram.observe(2) }
      new_histogram.confirm_observation(:sentinel, 3)

      # The replaced worker's file is still present, but an independent source
      # keeps being collected and does not wait on that worker.
      allow(Process).to receive(:pid).and_return(old_pid)
      old_histogram.observe_observation(:other) { |_| old_histogram.observe(4) }
      old_histogram.confirm_observation(:other, 1)

      allow(Process).to receive(:pid).and_return(new_pid)
      report = new_histogram.handover_report
      values = new_histogram.values

      # 7 is only counted once: four distinct observations 3, 7, 2, 4.
      expect(values).to eql(
        {} => { "5" => 3.0, "10" => 4.0, "+Inf" => 4.0, "sum" => 16.0 },
      )

      # Provenance for the handed-over source.
      sentinel = report[:sentinel]
      expect(sentinel[:generation]).to eql(1)
      expect(sentinel[:last_observation]).to eql(3)
      expect(sentinel[:buckets]).to eql([5.0, 10.0])
      expect(sentinel[:reusable_buckets]).to eql([5.0, 10.0])
      expect(sentinel[:confirmed_observations]).to eql([1, 2, 3])
      expect(sentinel[:pending_observations]).to eql([])

      # The independent source was confirmed without joining the hand-over.
      expect(report[:other][:generation]).to eql(0)
      expect(report[:other][:confirmed_observations]).to eql([1])
      expect(report[:other][:pending_observations]).to eql([])
    end

    it "exports continuously but can explicitly wait for an unfinished hand-over" do
      Prometheus::Client.config.data_store = build_store
      allow(Process).to receive(:pid).and_return(old_pid)
      histogram = build_histogram
      histogram.observe_observation(:sentinel) { |_| histogram.observe(7) }

      # Continuous reads work while the observation is still pending.
      expect(histogram.handover_report[:sentinel][:pending_observations]).to eql([1])
      expect(histogram.values[{}]["+Inf"]).to eql(1.0)

      # Another thread finishes the confirmation; the explicit wait returns once
      # the hand-over has no pending observations left.
      thread = Thread.new do
        sleep(0.05)
        histogram.confirm_observation(:sentinel, 1)
      end

      expect { histogram.values(wait_for_pending: true, timeout: 2) }.not_to raise_error
      thread.join
      expect(histogram.handover_report[:sentinel][:pending_observations]).to eql([])
    end

    it "raises when the explicit wait times out" do
      Prometheus::Client.config.data_store = build_store
      allow(Process).to receive(:pid).and_return(old_pid)
      histogram = build_histogram
      histogram.observe_observation(:sentinel) { |_| histogram.observe(7) }

      expect do
        histogram.values(wait_for_pending: true, timeout: 0.05)
      end.to raise_error(Prometheus::Client::DataStores::Handover::HandoverError)
    end
  end

  describe "same-PID restart with a new bucket layout" do
    before do
      handover.register(:sentinel, buckets: [5, 10])
    end

    it "does not back-fill unknown historical segments into the new boundaries" do
      Prometheus::Client.config.data_store = build_store
      pid = 3333
      allow(Process).to receive(:pid).and_return(pid)
      histogram = build_histogram

      # One confirmed observation (7), and one that never finishes handing over
      # under the old [5, 10] layout.
      histogram.observe_observation(:sentinel) { |_| histogram.observe(7) }
      unconfirmed = histogram.observe_observation(:sentinel) { |seq| histogram.observe(9); seq }
      histogram.confirm_observation(:sentinel, 1)

      # Restart under a new certificate with boundaries [4, 8]. The confirmed
      # boundary must not move, and the old unconfirmed segment is not re-bucketed.
      handover.rotate(:sentinel, buckets: [4, 8])

      restarted = build_histogram(buckets: [4, 8])
      report = restarted.handover_report[:sentinel]

      expect(report[:generation]).to eql(1)
      expect(report[:last_observation]).to eql(1)
      expect(report[:reusable_buckets]).to eql([5.0, 10.0])
      expect(report[:buckets]).to eql([4.0, 8.0])
      expect(report[:pending_observations]).to eql([unconfirmed])

      # Fresh observations follow the new layout; the old segment is never folded
      # into the new 4/8 buckets.
      restarted.observe_observation(:sentinel) { |_| restarted.observe(6) }
      raw = restarted.instance_variable_get(:@store).all_values

      expect(raw[{ le: "4" }]).to eql(0.0)
      # Only the new observation of 6 lands at le=8; the old 7 and 9 stay in
      # their original le=10 cabinet rather than being moved.
      expect(raw[{ le: "8" }]).to eql(1.0)
      expect(raw[{ le: "10" }]).to eql(2.0)

      # The sum is the three actual durations (7 + 9 + 6): no value is borrowed
      # across generations. The distinct observation ids remain 1, 2, 3, so the
      # denominator is three real observations rather than a re-bucketed history.
      expect(raw[{ le: "sum" }]).to eql(22.0)
      refreshed = restarted.handover_report[:sentinel]
      observed = refreshed[:confirmed_observations] + refreshed[:pending_observations]
      expect(observed).to eql([1, 2, 3])
    end
  end
end
