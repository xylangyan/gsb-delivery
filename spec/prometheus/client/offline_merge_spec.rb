# encoding: UTF-8

require 'prometheus/client'
require 'prometheus/client/registry'
require 'prometheus/client/formats/text'
require 'prometheus/client/offline_merge'

describe Prometheus::Client::OfflineMerge do
  OM = described_class

  before do
    Prometheus::Client.config.data_store =
      Prometheus::Client::DataStores::Synchronized.new
  end

  # The worked example from the brief:
  #   slice 1 ships histogram :delay (obs 4) and gauge :delay_sum (9),
  #   slice 2 additionally ships a gauge fixed to :edge_total.
  let(:histogram) do
    OM::Family.new(
      original_name: :delay, type: :histogram, docstring: 'latency',
      labels: [:site], buckets: [2, 4, 8],
      choices: [[:delay, 0], [:next_delay, 3]],
      observations: {
        s1: [[{ site: 'a' }, 4]],
        s2: [[{ site: 'a' }, 6]],
      }
    )
  end

  let(:gauge) do
    OM::Family.new(
      original_name: :delay_sum, type: :gauge, docstring: 'gauge doc',
      labels: [:site],
      choices: [[:delay_sum, 0], [:edge_total, 1]],
      observations: {
        s1: [[{ site: 'a' }, 9]],
        s2: [[{ site: 'a' }, 9]],
      }
    )
  end

  let(:fixed_gauge) do
    OM::Family.new(
      original_name: :edge, type: :gauge, docstring: 'fixed doc',
      labels: [:site], choices: [[:edge_total, 0]],
      observations: { s2: [[{ site: 'a' }, 1]] }
    )
  end

  let(:slice_one) { OM::Slice.new(id: :s1, families: [:delay, :delay_sum]) }
  let(:slice_two) do
    OM::Slice.new(id: :s2, families: [:delay, :delay_sum, :edge])
  end

  describe '.plan' do
    context 'with the fixed edge_total source on slice two' do
      let(:plan) { OM.plan([histogram, gauge, fixed_gauge], [slice_one, slice_two]) }

      it 'keeps the gauge base name and moves the histogram' do
        expect(plan.assignment).to eq(
          delay: :next_delay, delay_sum: :delay_sum, edge: :edge_total
        )
      end

      it 'pays only the histogram rename cost' do
        expect(plan.cost).to eq(3)
      end

      it 'renders slice one through the native text format' do
        expect(plan.render(:s1)).to eql <<~'TEXT'
          # TYPE next_delay histogram
          # HELP next_delay latency
          next_delay_bucket{site="a",le="2"} 0.0
          next_delay_bucket{site="a",le="4"} 1.0
          next_delay_bucket{site="a",le="8"} 1.0
          next_delay_bucket{site="a",le="+Inf"} 1.0
          next_delay_sum{site="a"} 4.0
          next_delay_count{site="a"} 1.0
          # TYPE delay_sum gauge
          # HELP delay_sum gauge doc
          delay_sum{site="a"} 9.0
        TEXT
      end

      it 'renders slice two with all three families' do
        expect(plan.render(:s2)).to eql <<~'TEXT'
          # TYPE next_delay histogram
          # HELP next_delay latency
          next_delay_bucket{site="a",le="2"} 0.0
          next_delay_bucket{site="a",le="4"} 0.0
          next_delay_bucket{site="a",le="8"} 1.0
          next_delay_bucket{site="a",le="+Inf"} 1.0
          next_delay_sum{site="a"} 6.0
          next_delay_count{site="a"} 1.0
          # TYPE delay_sum gauge
          # HELP delay_sum gauge doc
          delay_sum{site="a"} 9.0
          # TYPE edge_total gauge
          # HELP edge_total fixed doc
          edge_total{site="a"} 1.0
        TEXT
      end

      it 'reopens each slice as a plain Registry and matches Text.marshal' do
        [slice_one, slice_two].each do |slice|
          registry = plan.registry_for(slice.id)
          expect(registry).to be_a(Prometheus::Client::Registry)
          expect(Prometheus::Client::Formats::Text.marshal(registry))
            .to eq(plan.render(slice.id))
        end
      end

      it 'keeps the histogram family on one name across both slices' do
        names = plan.samples_for(:delay).values.flatten.map(&:name).uniq
        expect(names).to contain_exactly(
          'next_delay_bucket', 'next_delay_sum', 'next_delay_count'
        )
      end
    end

    context 'without the fixed source, the cheap gauge rename wins' do
      let(:plan) { OM.plan([histogram, gauge], [slice_one]) }

      it 'renames the gauge and leaves the histogram base name' do
        expect(plan.assignment).to eq(delay: :delay, delay_sum: :edge_total)
        expect(plan.cost).to eq(1)
      end

      it 'emits the two delay_sum values under distinct sample names' do
        text = plan.render(:s1)
        expect(text).to include('delay_sum{site="a"} 4.0')
        expect(text).to include('edge_total{site="a"} 9.0')
        expect(text).not_to include('delay_sum{site="a"} 9.0')
      end
    end

    context 'cost minimization and tie breaking' do
      it 'prefers the cheaper total even when more families move' do
        # Both families were already emitting base name :a on one slice, so one
        # of them must move. Moving :a -> :z costs 1; moving :b -> :b costs 7.
        cheap = OM::Family.new(
          original_name: :a, type: :gauge, docstring: 'a',
          choices: [[:a, 0], [:z, 1]], observations: { s: [[{}, 1]] }
        )
        expensive = OM::Family.new(
          original_name: :b, type: :gauge, docstring: 'b',
          choices: [[:a, 0], [:b, 7]], observations: { s: [[{}, 2]] }
        )
        plan = OM.plan([cheap, expensive],
                       [OM::Slice.new(id: :s, families: [:a, :b])])
        expect(plan.assignment).to eq(a: :z, b: :a)
        expect(plan.cost).to eq(1)
      end

      it 'breaks equal-cost ties by the families and choices approval order' do
        # Both families have the same zero-cost base name on one slice, so
        # exactly one of them must pay to move; the two solutions cost the same.
        first = OM::Family.new(
          original_name: :a, type: :gauge, docstring: 'a',
          choices: [[:shared, 0], [:a, 1]],
          observations: { s: [[{}, 1]] }
        )
        second = OM::Family.new(
          original_name: :b, type: :gauge, docstring: 'b',
          choices: [[:shared, 0], [:b, 1]],
          observations: { s: [[{}, 2]] }
        )
        plan = OM.plan([first, second],
                       [OM::Slice.new(id: :s, families: [:a, :b])])
        expect(plan.assignment).to eq(a: :shared, b: :b)
        expect(plan.cost).to eq(1)
      end
    end
  end

  describe 'sample identity' do
    let(:histogram_family) do
      OM::Family.new(
        original_name: :latency, type: :histogram, docstring: 'hist',
        labels: [:x, :y], buckets: [1, 2],
        choices: [[:latency, 0], [:moved, 1]],
        observations: { s: [[{ x: '1', y: '2' }, 1]] }
      )
    end

    let(:identical_gauge) do
      OM::Family.new(
        original_name: :latency_sum, type: :gauge, docstring: 'gauge',
        labels: [:x, :y],
        observations: { s: [[{ x: '1', y: '2' }, 9]] }
      )
    end

    let(:plan) do
      OM.plan([histogram_family, identical_gauge],
              [OM::Slice.new(id: :s,
                             families: [:latency, :latency_sum])])
    end

    it 'treats label dictionaries as equal regardless of key insertion order' do
      swapped = OM::Family.new(
        original_name: :latency_sum, type: :gauge, docstring: 'gauge',
        labels: [:x, :y],
        observations: { s: [[{ y: '2', x: '1' }, 9]] }
      )
      result = OM.plan(
        [histogram_family, swapped],
        [OM::Slice.new(id: :s, families: [:latency, :latency_sum])]
      )
      expect(result.assignment[:latency]).to eq(:moved)
    end

    it 'allows an equal sample name when the label dictionaries differ' do
      different = OM::Family.new(
        original_name: :latency_sum, type: :gauge, docstring: 'gauge',
        labels: [:x, :y],
        observations: { s: [[{ x: '1', y: 'other' }, 9]] }
      )
      result = OM.plan(
        [histogram_family, different],
        [OM::Slice.new(id: :s, families: [:latency, :latency_sum])]
      )
      expect(result.assignment[:latency]).to eq(:latency)
      text = result.render(:s)
      expect(text).to include('latency_sum{x="1",y="2"} 1.0')
      expect(text).to include('latency_sum{x="1",y="other"} 9.0')
    end

    it 'moves the family whose identical label set would collide' do
      expect(plan.assignment[:latency]).to eq(:moved)
      text = plan.render(:s)
      expect(text).to include('moved_sum{x="1",y="2"} 1.0')
      expect(text).to include('latency_sum{x="1",y="2"} 9.0')
      expect(text).not_to include('latency_sum{x="1",y="2"} 1.0')
    end

    it 'escapes quotes, backslashes and newlines in label values' do
      family = OM::Family.new(
        original_name: :log, type: :counter, docstring: 'log lines',
        labels: [:msg],
        observations: { s: [[{ msg: %Q(line one\n"quoted" \\path) }, 3]] }
      )
      plan = OM.plan([family], [OM::Slice.new(id: :s, families: [:log])])
      expect(plan.render(:s)).to include(
        'log{msg="line one\n\"quoted\" \\\\path"} 3.0'
      )
    end

    it 'escapes newlines and backslashes in the HELP docstring' do
      family = OM::Family.new(
        original_name: :doc, type: :gauge,
        docstring: "first line\nsecond \\ value",
        observations: { s: [[{}, 7]] }
      )
      plan = OM.plan([family], [OM::Slice.new(id: :s, families: [:doc])])
      expect(plan.render(:s)).to include(
        '# HELP doc first line\nsecond \\\\ value'
      )
    end  end

  describe 'slice membership' do
    it 'reuses a name across slices the families never share' do
      only_first = OM::Family.new(
        original_name: :a, type: :gauge, docstring: 'a',
        choices: [[:shared, 0]],
        observations: { s1: [[{}, 1]] }
      )
      only_second = OM::Family.new(
        original_name: :b, type: :gauge, docstring: 'b',
        choices: [[:shared, 0]],
        observations: { s2: [[{}, 2]] }
      )
      plan = OM.plan(
        [only_first, only_second],
        [OM::Slice.new(id: :s1, families: [:a]),
         OM::Slice.new(id: :s2, families: [:b])]
      )
      expect(plan.assignment.values).to all(eq(:shared))
      expect(plan.render(:s1)).to include('shared 1.0')
      expect(plan.render(:s2)).to include('shared 2.0')
    end

    it 'keeps a family name even on a slice where it ships nothing' do
      sparse = OM::Family.new(
        original_name: :sparse, type: :gauge, docstring: 'sparse',
        labels: [:region],
        choices: [[:sparse, 0], [:renamed, 4]],
        observations: { s2: [[{ region: 'eu' }, 5]] }
      )
      plan = OM.plan(
        [sparse],
        [OM::Slice.new(id: :s1, families: [:sparse]),
         OM::Slice.new(id: :s2, families: [:sparse])]
      )
      expect(plan.assignment[:sparse]).to eq(:sparse)
      # A slice that ships no samples still carries the native TYPE/HELP lines.
      expect(plan.render(:s1)).to eq(
        "# TYPE sparse gauge\n# HELP sparse sparse\n"
      )
      expect(plan.render(:s2)).to include('sparse{region="eu"} 5.0')
    end
  end

  describe 'signed sample names' do
    it 'blocks renaming a family that owns a signed sample name' do
      expect do
        OM.plan([histogram, gauge, fixed_gauge],
                [slice_one, slice_two],
                signed_names: ['delay_bucket'])
      end.to raise_error(described_class::InfeasibleMergeError) do |error|
        expect(error.conflicts.flat_map(&:families))
          .to contain_exactly(:delay_sum, :edge)
        expect(error.conflicts.map(&:slice_id)).to include(:s2)
        expect(error.conflicts.flat_map(&:sample_names))
          .to include('edge_total')
      end
    end

    it 'allows a rename that does not touch any signed name' do
      plan = OM.plan([histogram, gauge, fixed_gauge],
                     [slice_one, slice_two],
                     signed_names: ['edge_total'])
      expect(plan.assignment[:delay]).to eq(:next_delay)
    end

    it 'rejects a candidate rendering a signed name owned by another family' do
      owner = OM::Family.new(
        original_name: :owner, type: :gauge, docstring: 'owner',
        observations: { s: [[{}, 1]] }
      )
      thief = OM::Family.new(
        original_name: :thief, type: :gauge, docstring: 'thief',
        choices: [[:owner, 2]],
        observations: { s: [[{}, 2]] }
      )
      expect do
        OM.plan([owner, thief],
                [OM::Slice.new(id: :s, families: [:owner, :thief])],
                signed_names: ['owner'])
      end.to raise_error(described_class::InfeasibleMergeError) do |error|
        expect(error.conflicts.flat_map(&:families)).to include(:thief)
        expect(error.conflicts.flat_map(&:sample_names)).to include('owner')
      end
    end
  end

  describe 'histogram and summary parity' do
    it 'matches a real Histogram including overflow buckets' do
      family = OM::Family.new(
        original_name: :latency, type: :histogram, docstring: 'lat',
        labels: [:route], buckets: [1, 2, 5],
        observations: {
          s: [[{ route: '/a' }, [0.5, 1.5, 9]],
             [{ route: '/b' }, 2]]
        }
      )
      plan = OM.plan([family],
                     [OM::Slice.new(id: :s, families: [:latency])])

      registry = Prometheus::Client::Registry.new
      histogram = registry.histogram(:latency, docstring: 'lat',
                                     labels: [:route], buckets: [1, 2, 5])
      histogram.observe(0.5, labels: { route: '/a' })
      histogram.observe(1.5, labels: { route: '/a' })
      histogram.observe(9, labels: { route: '/a' })
      histogram.observe(2, labels: { route: '/b' })

      expect(plan.render(:s))
        .to eq(Prometheus::Client::Formats::Text.marshal(registry))
    end

    it 'matches a real Summary sum and count' do
      family = OM::Family.new(
        original_name: :rpc, type: :summary, docstring: 'rpc',
        labels: [:call],
        observations: { s: [[{ call: 'x' }, [1, 2, 3.5]]] }
      )
      plan = OM.plan([family],
                     [OM::Slice.new(id: :s, families: [:rpc])])

      registry = Prometheus::Client::Registry.new
      summary = registry.summary(:rpc, docstring: 'rpc', labels: [:call])
      [1, 2, 3.5].each { |value| summary.observe(value, labels: { call: 'x' }) }

      expect(plan.render(:s))
        .to eq(Prometheus::Client::Formats::Text.marshal(registry))
    end
  end

  describe 'Plan#samples_for and caching' do
    let(:plan) { OM.plan([histogram, gauge, fixed_gauge], [slice_one, slice_two]) }

    it 'exposes family, type, labels and real values per slice' do
      samples = plan.samples_for(:delay, :s1)
      bucket_four = samples.find do |sample|
        sample.name == 'next_delay_bucket' && sample.labels[:le] == '4'
      end
      expect(bucket_four.value).to eq(1.0)
      expect(bucket_four.family).to eq(:delay)
      expect(bucket_four.type).to eq(:histogram)

      sum = samples.find { |sample| sample.name == 'next_delay_sum' }
      expect(sum.labels).to eq(site: 'a')
      expect(sum.value).to eq(4.0)
    end

    it 'does not re-expand observations when candidates are evaluated' do
      family = OM::Family.new(
        original_name: :counted, type: :gauge, docstring: 'c',
        choices: [[:counted, 0], [:other, 1], [:third, 2]],
        observations: { s: [[{}, 1]] }
      )
      allow(family).to receive(:observations).and_call_original
      OM.plan([family], [OM::Slice.new(id: :s, families: [:counted])])
      expect(family).to have_received(:observations).at_most(3).times
    end
  end
end
