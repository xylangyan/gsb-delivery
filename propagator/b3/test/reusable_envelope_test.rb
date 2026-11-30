# frozen_string_literal: true

# Copyright The OpenTelemetry Authors
#
# SPDX-License-Identifier: Apache-2.0

require 'test_helper'

describe 'reusable envelope injection with B3' do
  Context = OpenTelemetry::Context
  Trace = OpenTelemetry::Trace
  SpanContext = OpenTelemetry::Trace::SpanContext
  TraceFlags = OpenTelemetry::Trace::TraceFlags
  Tracestate = OpenTelemetry::Trace::Tracestate
  ReusableEnvelopeInjector = OpenTelemetry::Context::Propagation::ReusableEnvelopeInjector

  let(:trace_context) { OpenTelemetry::Trace::Propagation::TraceContext.text_map_propagator }
  let(:baggage) { OpenTelemetry::Baggage::Propagation.text_map_propagator }
  let(:b3) { OpenTelemetry::Propagator::B3::Single.text_map_propagator }

  def context_with(trace_hex:, span_hex:, tracestate: nil, baggage_entries: nil)
    span_context = SpanContext.new(
      trace_id: [trace_hex].pack('H*'),
      span_id: [span_hex].pack('H*'),
      trace_flags: TraceFlags::SAMPLED,
      tracestate: tracestate ? Tracestate.from_hash(tracestate) : Tracestate::DEFAULT
    )
    context = Trace.context_with_span(
      Trace.non_recording_span(span_context),
      parent_context: Context.empty
    )
    return context unless baggage_entries

    OpenTelemetry::Baggage.build(context: context) do |builder|
      baggage_entries.each { |key, value| builder.set_value(key, value) }
    end
  end

  def read_trace(propagator, carrier)
    Trace.current_span(propagator.extract(carrier, context: Context.empty)).context
  end

  it 'round-trips Trace Context, B3, then Trace Context on the same envelope' do
    envelope = { 'X-Batch-Id' => 'batch-42' }
    first = context_with(
      trace_hex: 'aa' * 16,
      span_hex: '11' * 8,
      tracestate: { 'vendor' => 'opaque' },
      baggage_entries: { 'tenant' => 'acme' }
    )

    injected = ReusableEnvelopeInjector.inject(
      envelope,
      propagators: [trace_context, baggage],
      fields: %w[traceparent tracestate baggage],
      protected_headers: %w[x-batch-id],
      context: first
    )

    _(injected).must_be :sendable?
    _(envelope['traceparent']).must_match(/\A00-/)
    _(envelope['tracestate']).must_equal('vendor=opaque')
    _(envelope['baggage']).must_equal('tenant=acme')

    # Simulate the previous message's leftover fields with different casing.
    envelope['TraceParent'] = envelope.delete('traceparent')
    envelope['TRACESTATE'] = envelope.delete('tracestate')

    second = context_with(trace_hex: 'bb' * 16, span_hex: '22' * 8)
    switched = b3.inject_reusable(
      envelope,
      fields: %w[TraceParent traceState Baggage],
      protected_headers: %w[X-Batch-Id],
      context: second
    )

    _(switched).must_be :sendable?
    _(envelope.keys.map(&:downcase)).must_equal(%w[x-batch-id b3])
    _(envelope['b3']).must_equal("#{('bb' * 16)}-#{('22' * 8)}-1")

    _(read_trace(trace_context, envelope)).wont_be :valid?
    b3_trace = read_trace(b3, envelope)
    _(b3_trace).must_be :valid?
    _(b3_trace.hex_trace_id).must_equal('bb' * 16)
    _(OpenTelemetry::Baggage.values(context: baggage.extract(envelope, context: Context.empty))).must_be_empty
    _(envelope['X-Batch-Id']).must_equal('batch-42')

    third = context_with(trace_hex: 'cc' * 16, span_hex: '33' * 8)
    returned = trace_context.inject_reusable(
      envelope,
      fields: %w[b3 traceparent tracestate baggage],
      protected_headers: %w[x-batch-id],
      context: third
    )

    _(returned).must_be :sendable?
    _(envelope.keys.map(&:downcase)).must_equal(%w[x-batch-id traceparent])
    _(envelope['traceparent']).must_equal("00-#{('cc' * 16)}-#{('33' * 8)}-01")
    _(read_trace(trace_context, envelope).hex_trace_id).must_equal('cc' * 16)
    _(read_trace(b3, envelope)).wont_be :valid?
    _(envelope['X-Batch-Id']).must_equal('batch-42')
  end

  it 'does not borrow the other format or optional headers when tracestate is empty' do
    envelope = {
      'X-Batch-Id' => 'batch-42',
      'b3' => "#{('bb' * 16)}-#{('22' * 8)}-1",
      'tracestate' => 'stale=value',
      'baggage' => 'tenant=acme'
    }
    context = context_with(trace_hex: 'dd' * 16, span_hex: '44' * 8)

    result = trace_context.inject_reusable(
      envelope,
      fields: %w[b3 traceparent tracestate baggage],
      protected_headers: %w[x-batch-id],
      context: context
    )

    _(result).must_be :sendable?
    _(envelope.keys.map(&:downcase)).must_equal(%w[x-batch-id traceparent])
    _(read_trace(trace_context, envelope).hex_trace_id).must_equal('dd' * 16)
    _(read_trace(b3, envelope)).wont_be :valid?
    _(envelope['X-Batch-Id']).must_equal('batch-42')
  end

  it 'reports conflicts between B3 and B3 multi on the same normalized header' do
    multi = OpenTelemetry::Propagator::B3::Multi.text_map_propagator
    context = context_with(trace_hex: 'ee' * 16, span_hex: '55' * 8)
    # B3 single writes "b3"; B3 multi writes X-B3-* headers, so compose two
    # doubles that share the single header to exercise the conflict path.
    first = Class.new do
      def name = 'b3-single'

      def fields = ['b3']

      def inject(carrier, context:, setter:)
        setter.set(carrier, 'b3', 'first')
      end
    end.new
    second = Class.new do
      def name = 'b3-other'

      def fields = ['B3']

      def inject(carrier, context:, setter:)
        setter.set(carrier, 'B3', 'second')
      end
    end.new

    result = ReusableEnvelopeInjector.inject(
      {},
      propagators: [first, second],
      fields: multi.fields,
      context: context
    )

    _(result).wont_be :sendable?
    _(result.conflict.field).must_equal('b3')
    _(result.conflict.source_names).must_equal(%w[b3-single b3-other])
  end
end
