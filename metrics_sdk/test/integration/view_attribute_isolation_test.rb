# frozen_string_literal: true

# Copyright The OpenTelemetry Authors
#
# SPDX-License-Identifier: Apache-2.0

require 'test_helper'

describe 'view attribute isolation' do
  let(:quality_view) do
    OpenTelemetry::SDK::Metrics::View::RegisteredView.new(
      'bin_fill',
      aggregation: OpenTelemetry::SDK::Metrics::Aggregation::Sum.new,
      attribute_keys: { 'status' => 'quality', 'report' => 'quality' }
    )
  end

  let(:operations_view) do
    OpenTelemetry::SDK::Metrics::View::RegisteredView.new(
      'bin_fill',
      aggregation: OpenTelemetry::SDK::Metrics::Aggregation::Sum.new,
      attribute_keys: { 'report' => 'operations' }
    )
  end

  def build_provider(views)
    provider = OpenTelemetry::SDK::Metrics::MeterProvider.new
    exporter = OpenTelemetry::SDK::Metrics::Export::InMemoryMetricPullExporter.new
    provider.add_metric_reader(exporter)
    views.each { |view| provider.instance_variable_get(:@registered_views) << view }
    [provider, exporter]
  end

  def snapshot_for(snapshots, report)
    snapshots.find do |metric_data|
      metric_data.data_points.any? { |dp| dp.attributes['report'] == report }
    end
  end

  def point_for(metric_data, bin)
    metric_data.data_points.find { |dp| dp.attributes['bin'] == bin }
  end

  def synchronize_view_expectations(snapshots)
    quality = snapshot_for(snapshots, 'quality')
    operations = snapshot_for(snapshots, 'operations')

    _(quality).wont_be_nil
    _(operations).wont_be_nil
    _(quality.data_points.size).must_equal(2)
    _(operations.data_points.size).must_equal(2)

    quality_a = point_for(quality, 'A')
    quality_b = point_for(quality, 'B')
    operations_a = point_for(operations, 'A')
    operations_b = point_for(operations, 'B')

    _(quality_a).wont_be_nil
    _(quality_b).wont_be_nil
    _(operations_a).wont_be_nil
    _(operations_b).wont_be_nil

    # The first observation stays at bin A even though the source hash was
    # later changed to B, and each view aggregates its own values.
    _(quality_a.value).must_equal(10)
    _(quality_b.value).must_equal(20)
    _(operations_a.value).must_equal(10)
    _(operations_b.value).must_equal(20)

    [quality_a, quality_b].each do |dp|
      _(dp.attributes['status']).must_equal('quality')
      _(dp.attributes['report']).must_equal('quality')
      _(dp.attributes.values).wont_include('operations')
    end

    [operations_a, operations_b].each do |dp|
      _(dp.attributes['status']).must_equal('raw')
      _(dp.attributes['report']).must_equal('operations')
      _(dp.attributes.values).wont_include('quality')
    end
  end

  it 'keeps each view independent of the others and of the source attributes' do
    provider, exporter = build_provider([quality_view, operations_view])
    counter = provider.meter('warehouse').create_counter('bin_fill')

    attributes = { 'bin' => 'A', 'status' => 'raw' }
    counter.add(10, attributes: attributes)
    attributes['bin'] = 'B'
    counter.add(20, attributes: attributes)

    # The collector reuses this hash elsewhere, so the SDK must not have
    # written any view-specific keys into it.
    _(attributes).must_equal('bin' => 'B', 'status' => 'raw')

    exporter.pull
    synchronize_view_expectations(exporter.metric_snapshots)
  end

  it 'produces identical per-view results when views are registered in reverse' do
    provider, exporter = build_provider([operations_view, quality_view])
    counter = provider.meter('warehouse').create_counter('bin_fill')

    attributes = { 'bin' => 'A', 'status' => 'raw' }
    counter.add(10, attributes: attributes)
    attributes['bin'] = 'B'
    counter.add(20, attributes: attributes)

    _(attributes).must_equal('bin' => 'B', 'status' => 'raw')

    exporter.pull
    synchronize_view_expectations(exporter.metric_snapshots)
  end

  it 'isolates view attributes for observable instruments filled by a callback' do
    provider, exporter = build_provider([quality_view, operations_view])
    observed_bin = 'A'
    values = { 'A' => 10, 'B' => 20 }
    callback = proc { values[observed_bin] }
    gauge = provider.meter('warehouse').create_observable_gauge('bin_fill', callback: callback)

    attributes = { 'bin' => 'A', 'status' => 'raw' }
    gauge.observe(attributes: attributes)
    observed_bin = 'B'
    attributes['bin'] = 'B'
    gauge.observe(attributes: attributes)

    # The callback-driven path must not write view keys into the caller hash.
    _(attributes).must_equal('bin' => 'B', 'status' => 'raw')

    exporter.pull
    snapshots = exporter.metric_snapshots
    quality = snapshot_for(snapshots, 'quality')
    operations = snapshot_for(snapshots, 'operations')

    _(quality).wont_be_nil
    _(operations).wont_be_nil

    [[quality, 'quality'], [operations, 'raw']].each do |metric_data, expected_status|
      a_point = point_for(metric_data, 'A')
      b_point = point_for(metric_data, 'B')

      _(a_point).wont_be_nil
      _(b_point).wont_be_nil
      _(a_point.value).must_equal(10)
      _(b_point.value).must_equal(20)
      _(a_point.attributes['status']).must_equal(expected_status)
      _(b_point.attributes['status']).must_equal(expected_status)
    end

    _(point_for(quality, 'A').attributes['report']).must_equal('quality')
    _(point_for(operations, 'A').attributes['report']).must_equal('operations')
    _(point_for(operations, 'A').attributes.values).wont_include('quality')
  end

  it 'leaves an instrument without registered views on the default aggregation' do
    provider = OpenTelemetry::SDK::Metrics::MeterProvider.new
    exporter = OpenTelemetry::SDK::Metrics::Export::InMemoryMetricPullExporter.new
    provider.add_metric_reader(exporter)
    counter = provider.meter('warehouse').create_counter('plain_bin_fill', unit: 'bins')

    attributes = { 'bin' => 'A', 'status' => 'raw' }
    counter.add(10, attributes: attributes)
    attributes['bin'] = 'B'
    counter.add(20, attributes: attributes)

    _(attributes).must_equal('bin' => 'B', 'status' => 'raw')

    exporter.pull
    metric_data = exporter.metric_snapshots.first

    _(metric_data.unit).must_equal('bins')
    _(metric_data.data_points.map(&:value).sort).must_equal([10, 20])
    _(metric_data.data_points.map { |dp| dp.attributes['status'] }.uniq).must_equal(['raw'])
  end
end
