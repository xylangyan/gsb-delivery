require "spec_helper"

RSpec.describe BatchLoader::Trace do
  Calibration = Struct.new(:id)

  let(:station_a) { "station-a" }
  let(:station_b) { "station-b" }
  let(:version) { "2026-12-02" }

  def rows
    @rows ||= {
      [station_a, version] => {
        "A" => {next: "C"},
        "C" => {next: "D"},
        "D" => {calibration: Calibration.new("D-cal")},
        "X" => {next: "Y"},
        "Y" => {next: "X"}
      },
      [station_b, version] => {
        "C" => {calibration: Calibration.new("B-C-cal")}
      }
    }
  end

  let(:reads) { [] }

  let(:reader) do
    lambda do |batch|
      reads << [batch.site, batch.version, batch.devices]

      batch.devices.filter_map do |device|
        row = rows.dig([batch.site, batch.version], device)
        next unless row

        {device: device, calibration: row[:calibration], next_device: row[:next]}
      end
    end
  end

  def trace(device, max_hops, site: station_a, trace_version: version)
    BatchLoader.trace(
      site: site,
      version: trace_version,
      device: device,
      max_hops: max_hops,
      &reader
    )
  end

  def resolve(*loaders)
    loaders.map(&:resolve)
  end

  it "follows a chain and accepts zero as a final calibration value" do
    zeroed = Calibration.new(0)
    rows[[station_a, version]] = rows[[station_a, version]].merge("D" => {calibration: zeroed})

    result = trace("A", 2).resolve

    expect(result).to be_found
    expect(result.value).to equal(zeroed)
    expect(result.path).to eq(%w[A C D])
    expect(result.steps.map { |step| [step.device, step.site, step.version] }).to eq(
      [["A", station_a, version], ["C", station_a, version], ["D", station_a, version]]
    )
    expect(result.hops).to eq(2)
  end

  it "does not consume a hop for a direct hit" do
    result = trace("D", 0).resolve

    expect(result).to be_found
    expect(result.hops).to eq(0)
    expect(result.path).to eq(["D"])
    expect(reads).to eq([[station_a, version, ["D"]]])
  end

  it "reports a cycle instead of looping forever" do
    result = trace("X", 10).resolve

    expect(result).to be_cycle
    expect(result.path).to eq(%w[X Y])
    expect(result.value).to be_nil
  end

  it "reports a missing device" do
    result = trace("M", 3).resolve

    expect(result).to be_not_found
    expect(result.path).to eq(["M"])
    expect(result.value).to be_nil
  end

  it "reports when a route exhausts its hop budget" do
    result = trace("A", 1).resolve

    expect(result).to be_limit_reached
    expect(result.path).to eq(%w[A C])
    expect(result.steps.map(&:device)).to eq(%w[A C])
    expect(result.value).to be_nil
  end

  it "batches registered queries and gives each its own hop budget" do
    short_a = trace("A", 1)
    long_a = trace("A", 2)
    c = trace("C", 1)
    [short_a, long_a, c].each(&:register)

    c_result, long_result, short_result = BatchLoader.traces(c, long_a, short_a, &reader)

    expect(c_result).to be_found
    expect(c_result.value.id).to eq("D-cal")
    expect(short_result).to be_limit_reached
    expect(short_result.path).to eq(%w[A C])
    expect(long_result).to be_found
    expect(long_result.path).to eq(%w[A C D])

    # "A" and "C" are read together once; the next round contains only the
    # genuinely fresh "D" record, shared by the long A route.
    expect(reads).to eq([
      [station_a, version, %w[A C]],
      [station_a, version, %w[D]]
    ])
  end

  it "does not let station A's chain affect same-named station B devices" do
    a = trace("C", 1, site: station_a)
    b = trace("C", 1, site: station_b)

    b_result, a_result = resolve(b, a)

    expect(a_result).to be_found
    expect(a_result.value.id).to eq("D-cal")
    expect(b_result).to be_found
    expect(b_result.value.id).to eq("B-C-cal")
    expect(b_result.path).to eq(["C"])
    expect(b_result.site).to eq(station_b)
  end

  it "keeps registration order irrelevant for the outcome" do
    first = trace("A", 1)
    second = trace("A", 2)

    expect(first.resolve).to be_limit_reached
    expect(second.resolve).to be_found

    BatchLoader::Executor.clear_current

    second = trace("A", 2)
    first = trace("A", 1)

    expect(second.resolve).to be_found
    expect(first.resolve).to be_limit_reached
  end

  describe "supported reader response shapes" do
    it "accepts a hash keyed by device and struct-like calibration records" do
      record = Struct.new(:calibration, :next_device)
      reader = lambda do |batch|
        batch.devices.each_with_object({}) do |device, memo|
          memo[device] =
            case device
            when "A" then record.new(nil, "C")
            when "C" then record.new(Calibration.new("C-cal"), nil)
            end
        end
      end

      result = BatchLoader.trace(
        site: station_a,
        version: version,
        device: "A",
        max_hops: 2,
        &reader
      ).resolve

      expect(result).to be_found
      expect(result.value.id).to eq("C-cal")
      expect(result.path).to eq(%w[A C])
    end
  end

  describe ".traces" do
    it "resolves a mixed list of traces and request hashes" do
      loader = trace("A", 2)
      results = BatchLoader.traces(
        loader,
        {site: station_a, version: version, device: "M", max_hops: 1},
        &reader
      )

      expect(results.map(&:status)).to eq([:found, :not_found])
    end

    it "uses validation and lookup objects that carry site and version" do
      lookup = nil
      lookup_reader = lambda do |batch|
        lookup = batch.devices.first
        [{device: "A", next_device: "C"}, {device: "C", calibration: Calibration.new("C-cal")}]
      end

      result = BatchLoader.trace(
        site: station_a,
        version: version,
        device: "A",
        max_hops: 2,
        &lookup_reader
      ).resolve

      expect(lookup).to eq("A")
      expect(lookup.to_s).to eq("A")
      expect(lookup.site).to eq(station_a)
      expect(lookup.version).to eq(version)
      expect(result).to be_found
      expect(result.path).to eq(%w[A C])
    end

    it "does not re-read an original record shared by two queries on the same page" do
      short = trace("C", 1)
      long = trace("A", 2)

      short_result, long_result = BatchLoader.traces(short, long, &reader)

      expect(short_result).to be_found
      expect(long_result).to be_found
      expect(reads.length).to eq(2)
      expect(reads[0][0..1]).to eq([station_a, version])
      expect(reads[0][2].map(&:to_s)).to contain_exactly("A", "C")
      expect(reads[1][0..1]).to eq([station_a, version])
      expect(reads[1][2].map(&:to_s)).to eq(["D"])
    end
  end

  describe ".batch" do
    it "immediately returns one result per requested device" do
      results = BatchLoader::Trace.batch(
        site: station_a,
        version: version,
        devices: %w[A D M],
        max_hops: 2,
        &reader
      )

      expect(results.map(&:status)).to eq([:found, :found, :not_found])
      expect(results.map(&:path)).to eq([%w[A C D], ["D"], ["M"]])
    end
  end

  describe "validation" do
    it "requires a reader" do
      expect {
        BatchLoader.trace(site: station_a, version: version, device: "A", max_hops: 1)
      }.to raise_error(ArgumentError, /reader/)
    end

    it "requires non-negative integer hops" do
      expect {
        trace("A", -1)
      }.to raise_error(ArgumentError, /max_hops/)
    end
  end
end
