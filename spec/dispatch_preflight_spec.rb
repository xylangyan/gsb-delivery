# frozen_string_literal: true

# Self-contained spec: the offline planner must run without a Kafka broker and
# only relies on rspec plus the library itself, so it does not use the full
# spec_helper (which needs a broker-oriented bundle).
$LOAD_PATH.unshift File.expand_path("../lib", __dir__)
require "zlib"
require "kafka"
require "kafka/dispatch_preflight"

DP = Kafka::DispatchPreflight

def crc32_partition(key, partition_count)
  Zlib.crc32(key) % partition_count
end

def record(key, category = :x, value = "body-#{key}")
  DP::Record.new(key: key, category: category, value: value)
end

# CRC32 signatures given by the routing review:
#   d -> (0,0), i -> (1,1), a -> (1,0), g -> (0,1) across the 2/3 layouts.
describe Kafka::DispatchPreflight do
  describe "Registry" do
    it "keeps the approval sequence and accepts the empty string" do
      registry = DP::Registry.new
      expect(registry.register("d")).to eq 0
      expect(registry.register("")).to eq 1
      expect(registry.register("d")).to eq 0
      expect(registry.entries).to eq ["d", ""]
      expect(registry.include?("")).to eq true
    end

    it "rejects nil and non-string keys" do
      expect { DP::Registry.new.register(nil) }.to raise_error(DP::InvalidInput)
      expect { DP::Registry.new.register(:symbol) }.to raise_error(DP::InvalidInput)
    end
  end

  describe "Layout" do
    it "rejects over-occupied quotas and partitions outside the range" do
      expect do
        DP::Layout.new(name: :bad, partition_count: 2, totals: { 0 => { capacity: 1, occupied: 2 } })
      end.to raise_error(DP::InvalidInput)

      expect do
        DP::Layout.new(name: :bad, partition_count: 2, totals: { 3 => { capacity: 1 } })
      end.to raise_error(DP::InvalidInput)
    end

    it "treats a zero-capacity partition as closed" do
      layout = DP::Layout.new(
        name: :three, partition_count: 3,
        totals: { 0 => { capacity: 1 }, 1 => { capacity: 1 }, 2 => { capacity: 0 } }
      )
      expect(layout.total_headroom(2)).to eq 0
      expect(layout.total_headroom(9)).to eq 0
    end
  end

  describe "SendPoint" do
    it "locks a signed point to its single filed option" do
      option = DP::KeyOption.original(id: :locked, fee: 0, approval_index: 0)
      expect(DP::SendPoint.new(id: :s, records: [record("d")], options: [option], signed: true)).to be_signed

      expect do
        DP::SendPoint.new(id: :s, records: [record("d")], options: [option, option], signed: true)
      end.to raise_error(DP::InvalidInput)
    end

    it "pins every record under a fixed option but keeps the original key otherwise" do
      fixed = DP::KeyOption.fixed(id: :f, key: "i", fee: 1, approval_index: 0)
      original = DP::KeyOption.original(id: :o, fee: 1, approval_index: 1)
      expect(fixed.effective_key("a")).to eq "i"
      expect(original.effective_key("a")).to eq "a"
    end
  end

  describe "input validation" do
    let(:layout) do
      DP::Layout.new(name: :l, partition_count: 2, totals: { 0 => { capacity: 5 }, 1 => { capacity: 5 } })
    end

    it "rejects fixed options whose key is not in the approved registry" do
      registry = DP::Registry.new(["d"])
      point = DP::SendPoint.new(
        id: :p, records: [record("d")],
        options: [DP::KeyOption.fixed(id: :f, key: "nope", fee: 1, approval_index: 0)]
      )
      expect do
        DP::Planner.new(layouts: [layout], points: [point], registry: registry)
      end.to raise_error(DP::InvalidInput, /unregistered key/)
    end

    it "rejects packages referencing unknown options" do
      point = DP::SendPoint.new(
        id: :p, records: [record("d")],
        options: [DP::KeyOption.original(id: :o, fee: 1, approval_index: 0)]
      )
      expect do
        DP::Planner.new(layouts: [layout], points: [point],
                        packages: [DP::KeyPackage.new(id: :k, members: { p: :ghost })])
      end.to raise_error(DP::InvalidInput)
    end
  end

  context "compatibility check: two points, two layouts" do
    let(:registry) { DP::Registry.new(%w[d i a g]) }

    let(:two_layout) do
      DP::Layout.new(
        name: :two, partition_count: 2,
        totals: { 0 => { capacity: 1 }, 1 => { capacity: 5 } },
        categories: { [0, :x] => { capacity: 1 }, [1, :x] => { capacity: 5 } }
      )
    end

    let(:three_layout) do
      DP::Layout.new(
        name: :three, partition_count: 3,
        totals: { 0 => { capacity: 1 }, 1 => { capacity: 5 }, 2 => { capacity: 0 } },
        categories: {
          [0, :x] => { capacity: 1 },
          [1, :x] => { capacity: 5 },
          [2, :x] => { capacity: 0 }
        }
      )
    end

    let(:signed_a) do
      option = DP::KeyOption.original(id: :oA, fee: 0, approval_index: 0)
      DP::SendPoint.new(id: :A, signed: true,
                        records: [record("d"), record("i")], options: [option])
    end

    let(:point_b) do
      options = [
        DP::KeyOption.original(id: :oB, fee: 1, approval_index: 1),
        DP::KeyOption.fixed(id: :fBi, key: "i", fee: 9, approval_index: 2)
      ]
      DP::SendPoint.new(id: :B, records: [record("a"), record("g")], options: options)
    end

    it "routes with the library default CRC32 partitioner" do
      { "d" => [0, 0], "i" => [1, 1], "a" => [1, 0], "g" => [0, 1], "" => [0, 0] }.each do |key, (p2, p3)|
        expect(crc32_partition(key, 2)).to eq p2
        expect(crc32_partition(key, 3)).to eq p3
      end

      partitioner = Kafka::Partitioner.new
      message = Struct.new(:key, :partition_key).new("", nil)
      expect(partitioner.call(2, message)).to eq 0
    end

    it "picks the cheapest common plan and reports occupancy and headroom per layout" do
      planner = DP::Planner.new(
        layouts: [two_layout, three_layout], points: [signed_a, point_b], registry: registry
      )
      result = planner.call

      expect(result).to be_feasible
      expect(result.total_fee).to eq 9
      expect(result.selections.fetch(:B).fetch(:option_id)).to eq :fBi

      by_name = result.layout_reports.each_with_object({}) { |report, map| map[report.fetch(:name)] = report }

      expect(by_name[:two][:partitions]).to contain_exactly(
        a_hash_including(partition: 0, total: { used: 1, capacity: 1, occupied: 0, headroom: 0 }),
        a_hash_including(partition: 1, total: { used: 3, capacity: 5, occupied: 0, headroom: 2 })
      )
      expect(by_name[:three][:partitions]).to include(
        a_hash_including(partition: 2, total: { used: 0, capacity: 0, occupied: 0, headroom: 0 })
      )

      result.layout_reports.each do |report|
        report[:partitions].each do |partition_report|
          total = partition_report.fetch(:total)
          expect(total.fetch(:capacity) - total.fetch(:occupied) - total.fetch(:used)).to eq total.fetch(:headroom)
        end
      end
    end

    it "lets both B records share one fixed-key scheme while retaining per-record reconciliation" do
      result = DP::Planner.new(
        layouts: [two_layout, three_layout], points: [signed_a, point_b], registry: registry
      ).call

      b_routes = result.record_routes.select { |route| route.fetch(:point_id) == :B }
      expect(b_routes.map { |route| route.fetch(:effective_key) }).to eq ["i", "i"]
      expect(b_routes.map { |route| route.fetch(:partitions) }).to all(eq(two: 1, three: 1))

      # Original message keys and bodies stay available for line-by-line audit.
      expect(b_routes.map { |route| [route.fetch(:original_key), route.fetch(:value)] }).to eq [
        ["a", "body-a"], ["g", "body-g"]
      ]

      b_routes.each do |route|
        route.fetch(:partitions).each do |layout_name, partition|
          count = layout_name == :two ? 2 : 3
          expect(crc32_partition(route.fetch(:effective_key), count)).to eq partition
        end
      end
    end

    it "explains why the cheaper original-key option is infeasible via auditable blockers when forced" do
      only_original = DP::SendPoint.new(
        id: :B, records: [record("a"), record("g")],
        options: [DP::KeyOption.original(id: :oB, fee: 1, approval_index: 1)]
      )
      result = DP::Planner.new(
        layouts: [two_layout, three_layout], points: [signed_a, only_original], registry: registry
      ).call

      expect(result).not_to be_feasible
      expect(result.blockers).to include(
        a_hash_including(
          reason: :total_capacity_exceeded, layout: :three, partition: 0,
          headroom: 1, signed_occupied: 1, required: 2, point_id: :B, option_id: :oB
        )
      )
    end

    it "breaks equal-fee ties by approval sequence" do
      records = [record("d")]
      cheaper_approval = DP::SendPoint.new(
        id: :p, records: records,
        options: [
          DP::KeyOption.fixed(id: :late, key: "d", fee: 5, approval_index: 9),
          DP::KeyOption.original(id: :early, fee: 5, approval_index: 2)
        ]
      )
      result = DP::Planner.new(layouts: [two_layout], points: [cheaper_approval], registry: registry).call
      expect(result.selections.fetch(:p).fetch(:option_id)).to eq :early

      reversed = DP::SendPoint.new(
        id: :p, records: records,
        options: [
          DP::KeyOption.fixed(id: :late, key: "d", fee: 5, approval_index: 2),
          DP::KeyOption.original(id: :early, fee: 5, approval_index: 9)
        ]
      )
      result = DP::Planner.new(layouts: [two_layout], points: [reversed], registry: registry).call
      expect(result.selections.fetch(:p).fetch(:option_id)).to eq :late
    end
  end

  context "third layout with a full category partition and a key package" do
    let(:registry) { DP::Registry.new(%w[d i a g e b]) }

    let(:two_layout) do
      DP::Layout.new(
        name: :two, partition_count: 2,
        totals: { 0 => { capacity: 1 }, 1 => { capacity: 5 } },
        categories: { [0, :x] => { capacity: 1 }, [1, :x] => { capacity: 5 } }
      )
    end

    let(:three_layout) do
      DP::Layout.new(
        name: :three, partition_count: 3,
        totals: { 0 => { capacity: 1 }, 1 => { capacity: 5 }, 2 => { capacity: 0 } },
        categories: {
          [0, :x] => { capacity: 1 },
          [1, :x] => { capacity: 5 },
          [2, :x] => { capacity: 0 }
        }
      )
    end

    # Partition 2's category quota is already full (1/1) and partition 1 has
    # only one category slot left after filed receipts.
    let(:four_layout) do
      DP::Layout.new(
        name: :four, partition_count: 4,
        totals: { 0 => { capacity: 5 }, 1 => { capacity: 9 }, 2 => { capacity: 5 }, 3 => { capacity: 5 } },
        categories: {
          [0, :x] => { capacity: 5 },
          [1, :x] => { capacity: 3, occupied: 2 },
          [2, :x] => { capacity: 1, occupied: 1 },
          [3, :x] => { capacity: 5 }
        }
      )
    end

    let(:signed_a) do
      option = DP::KeyOption.original(id: :oA, fee: 0, approval_index: 0)
      DP::SendPoint.new(id: :A, signed: true,
                        records: [record("d"), record("i")], options: [option])
    end

    let(:point_b) do
      DP::SendPoint.new(
        id: :B, records: [record("a"), record("g")],
        options: [
          DP::KeyOption.original(id: :oB, fee: 1, approval_index: 1),
          DP::KeyOption.fixed(id: :fBi, key: "i", fee: 9, approval_index: 2)
        ]
      )
    end

    let(:point_c) do
      DP::SendPoint.new(
        id: :C, records: [record("e"), record("b")],
        options: [
          DP::KeyOption.original(id: :oC, fee: 1, approval_index: 3),
          DP::KeyOption.fixed(id: :fCi, key: "i", fee: 8, approval_index: 4)
        ]
      )
    end

    let(:package) { DP::KeyPackage.new(id: :P1, members: { B: :fBi, C: :fCi }) }

    it "makes the cheapest two-layout plan unavailable and returns reviewable blockers" do
      # Baseline: without the third layout the fixed-i plan is the cheapest.
      baseline = DP::Planner.new(
        layouts: [two_layout, three_layout], points: [signed_a, point_b], registry: registry
      ).call
      expect(baseline.selections.fetch(:B).fetch(:option_id)).to eq :fBi

      result = DP::Planner.new(
        layouts: [two_layout, three_layout, four_layout],
        points: [signed_a, point_b, point_c],
        packages: [package], registry: registry
      ).call

      expect(result).not_to be_feasible
      expect(result.blockers).to include(
        a_hash_including(
          reason: :package_category_quota_exceeded, layout: :four, partition: 1,
          category: :x, headroom: 1, signed_occupied: 1, required: 5, package_id: :P1
        )
      )
      expect(result.blockers).to include(
        a_hash_including(reason: :package_all_or_nothing, package_id: :P1,
                         members: { B: :fBi, C: :fCi })
      )
      expect(result.blockers).to include(
        a_hash_including(
          reason: :category_quota_exceeded, layout: :four, partition: 2,
          category: :x, headroom: 0, required: 1, point_id: :B, option_id: :oB
        )
      )

      # Every blocker number must be recomputable from CRC32 routing alone.
      package_blocker = result.blockers.find { |blocker| blocker[:reason] == :package_category_quota_exceeded }
      i_partition = crc32_partition("i", 4)
      expect(i_partition).to eq 1
      expect(package_blocker.fetch(:required)).to eq(
        package_blocker.fetch(:signed_occupied) + 4
      )
      expect(four_layout.category_headroom(i_partition, :x)).to eq 1
    end

    it "adopts packages only as a whole and drops them as a whole" do
      # Relax the third layout: the package can now be adopted, but only jointly.
      relaxed = DP::Layout.new(
        name: :four, partition_count: 4,
        totals: { 0 => { capacity: 5 }, 1 => { capacity: 9 }, 2 => { capacity: 5 }, 3 => { capacity: 5 } },
        categories: {
          [0, :x] => { capacity: 5 }, [1, :x] => { capacity: 9 },
          [2, :x] => { capacity: 5 }, [3, :x] => { capacity: 5 }
        }
      )
      result = DP::Planner.new(
        layouts: [two_layout, three_layout, relaxed],
        points: [signed_a, point_b, point_c],
        packages: [package], registry: registry
      ).call

      expect(result).to be_feasible
      chosen = result.selections
      package_adopted = chosen[:B][:option_id] == :fBi
      expect(chosen[:C][:option_id] == :fCi).to eq package_adopted

      # Isolated package scenario: with cheap originals the package is dropped
      # as a whole; with expensive originals the same package is adopted whole.
      generous = DP::Layout.new(
        name: :one, partition_count: 3,
        totals: { 0 => { capacity: 9 }, 1 => { capacity: 9 }, 2 => { capacity: 9 } },
        categories: (0..2).map { |p| [[p, :x], { capacity: 9 }] }.to_h
      )

      build_points = lambda do |original_fee, fixed_fee|
        [
          DP::SendPoint.new(
            id: :X, records: [record("g")],
            options: [
              DP::KeyOption.original(id: :oX, fee: original_fee, approval_index: 0),
              DP::KeyOption.fixed(id: :fX, key: "i", fee: fixed_fee, approval_index: 1)
            ]
          ),
          DP::SendPoint.new(
            id: :Y, records: [record("i")],
            options: [
              DP::KeyOption.original(id: :oY, fee: original_fee, approval_index: 2),
              DP::KeyOption.fixed(id: :fY, key: "i", fee: fixed_fee, approval_index: 3)
            ]
          )
        ]
      end

      dropped = DP::Planner.new(
        layouts: [generous], points: build_points.call(1, 5),
        packages: [DP::KeyPackage.new(id: :K, members: { X: :fX, Y: :fY })],
        registry: registry
      ).call
      expect([:X, :Y].map { |id| dropped.selections[id][:option_id] }).to eq [:oX, :oY]

      adopted = DP::Planner.new(
        layouts: [generous], points: build_points.call(9, 2),
        packages: [DP::KeyPackage.new(id: :K, members: { X: :fX, Y: :fY })],
        registry: registry
      ).call
      expect([:X, :Y].map { |id| adopted.selections[id][:option_id] }).to eq [:fX, :fY]
    end

    it "flags a category with no declared quota cell as a zero-quota blocker" do
      closed = DP::Layout.new(
        name: :four, partition_count: 4,
        totals: { 0 => { capacity: 5 }, 1 => { capacity: 9 }, 2 => { capacity: 5 }, 3 => { capacity: 5 } },
        categories: {
          [0, :x] => { capacity: 5 }, [1, :x] => { capacity: 9 }, [3, :x] => { capacity: 5 }
        }
      )
      original_only = DP::SendPoint.new(
        id: :B, records: [record("a"), record("g")],
        options: [DP::KeyOption.original(id: :oB, fee: 1, approval_index: 1)]
      )
      result = DP::Planner.new(
        layouts: [closed], points: [original_only], packages: [], registry: registry
      ).call

      expect(result).not_to be_feasible
      expect(crc32_partition("g", 4)).to eq 2
      expect(result.blockers).to include(
        a_hash_including(reason: :missing_category_quota, layout: :four,
                         partition: 2, category: :x, headroom: 0, point_id: :B)
      )
    end
  end

  describe "scale and search safety" do
    let(:layouts) do
      [
        DP::Layout.new(
          name: :L2, partition_count: 2,
          totals: { 0 => { capacity: 200 }, 1 => { capacity: 200 } },
          categories: { [0, :c] => { capacity: 200 }, [1, :c] => { capacity: 200 } }
        ),
        DP::Layout.new(
          name: :L3, partition_count: 3,
          totals: (0..2).map { |p| [p, { capacity: 200 }] }.to_h,
          categories: (0..2).map { |p| [[p, :c], { capacity: 200 }] }.to_h
        ),
        DP::Layout.new(
          name: :L4, partition_count: 4,
          totals: (0..3).map { |p| [p, { capacity: 200 }] }.to_h,
          categories: (0..3).map { |p| [[p, :c], { capacity: 200 }] }.to_h
        )
      ]
    end

    let(:registry) { DP::Registry.new(["", "d", "i", "a", "g"]) }

    let(:points) do
      Array.new(100) do |n|
        key = ["d", "i", "a", "g", ""].sample(random: Random.new(n))
        DP::SendPoint.new(
          id: "P#{n}", records: [record(key, :c)],
          options: [
            DP::KeyOption.original(id: "o#{n}", fee: 1, approval_index: 2 * n),
            DP::KeyOption.fixed(id: "f#{n}", key: "d", fee: 2, approval_index: 2 * n + 1)
          ]
        )
      end
    end

    it "handles a near-hundred-point batch without enumerating byte combinations" do
      planner = DP::Planner.new(layouts: layouts, points: points, registry: registry)
      result = planner.call

      expect(result).to be_feasible
      expect(result.total_fee).to eq 100
      expect(result.record_routes.size).to eq 100
      expect(planner.instance_variable_get(:@signatures).size).to eq 5
      expect(result.search_nodes).to be < 5000
    end

    it "returns bounded blockers when quotas tighten late in the layouts" do
      tight = DP::Layout.new(
        name: :L4, partition_count: 4,
        totals: { 0 => { capacity: 1 }, 1 => { capacity: 200 }, 2 => { capacity: 200 }, 3 => { capacity: 200 } },
        categories: { [0, :c] => { capacity: 1 } }
      )
      result = DP::Planner.new(layouts: [layouts[0], layouts[1], tight], points: points, registry: registry).call

      expect(result).not_to be_feasible
      expect(result.search_nodes).to be < 100
      expect(result.blockers).to all(include(:reason, :layout, :required, :headroom))
    end

    it "raises a search limit error instead of running away" do
      planner = DP::Planner.new(layouts: layouts, points: points, registry: registry, node_budget: 1)
      expect { planner.call }.to raise_error(DP::SearchLimitExceeded)
    end
  end
end
