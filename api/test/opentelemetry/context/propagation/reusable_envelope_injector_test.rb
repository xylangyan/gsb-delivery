# frozen_string_literal: true

# Copyright The OpenTelemetry Authors
#
# SPDX-License-Identifier: Apache-2.0

require 'test_helper'

describe OpenTelemetry::Context::Propagation::ReusableEnvelopeInjector do
  Injector = OpenTelemetry::Context::Propagation::ReusableEnvelopeInjector
  SpanContext = OpenTelemetry::Trace::SpanContext
  Tracestate = OpenTelemetry::Trace::Tracestate
  TraceFlags = OpenTelemetry::Trace::TraceFlags
  Trace = OpenTelemetry::Trace
  Baggage = OpenTelemetry::Baggage

  let(:trace_context_propagator) { OpenTelemetry::Trace::Propagation::TraceContext.text_map_propagator }
  let(:baggage_propagator) { OpenTelemetry::Baggage::Propagation.text_map_propagator }

  def context_with_trace(trace_id: "\xaa".b * 16, span_id: "\x11".b * 8, tracestate: nil, baggage: nil)
    span_context = SpanContext.new(
      trace_id: trace_id,
      span_id: span_id,
      trace_flags: TraceFlags::SAMPLED,
      tracestate: tracestate || Tracestate::DEFAULT
    )
    context = Trace.context_with_span(Trace.non_recording_span(span_context), parent_context: Context.empty)
    return context unless baggage

    Baggage.build(context: context) do |builder|
      baggage.each { |key, value| builder.set_value(key, value) }
    end
  end

  def extracted_span_context(propagator, carrier)
    Trace.current_span(propagator.extract(carrier, context: Context.empty)).context
  end

  def extracted_baggage(carrier)
    Baggage.values(context: baggage_propagator.extract(carrier, context: Context.empty))
  end

  # A plain Ruby double that writes the headers it is given.
  class StaticPropagator
    attr_reader :name

    def initialize(name, headers)
      @name = name
      @headers = headers
    end

    def fields
      @headers.keys
    end

    def inject(carrier, context:, setter:)
      @headers.each { |key, value| setter.set(carrier, key, value) }
    end
  end

  # Minimal stand-in for a B3 propagator so the API gem tests do not depend on
  # the separate opentelemetry-propagator-b3 gem.
  class B3Double
    include OpenTelemetry::Context::Propagation::ReusableInjection

    attr_reader :name

    def initialize
      @name = 'b3'
    end

    def fields
      ['b3']
    end

    def inject(carrier, context:, setter:)
      span_context = Trace.current_span(context).context
      return unless span_context.valid?

      sampled = span_context.trace_flags.sampled? ? '1' : '0'
      setter.set(carrier, 'b3', "#{span_context.hex_trace_id}-#{span_context.hex_span_id}-#{sampled}")
    end

    def extract(carrier, context: Context.current, getter: Context::Propagation.text_map_getter)
      value = getter.get(carrier, 'b3')
      return context unless value

      trace_id, span_id, sampled = value.split('-')
      return context unless trace_id&.match?(/\A[0-9a-f]{32}\z/) && span_id&.match?(/\A[0-9a-f]{16}\z/)

      span_context = SpanContext.new(
        trace_id: [trace_id].pack('H*'),
        span_id: [span_id].pack('H*'),
        trace_flags: sampled == '1' ? TraceFlags::SAMPLED : TraceFlags::DEFAULT,
        remote: true
      )
      Trace.context_with_span(Trace.non_recording_span(span_context), parent_context: context)
    end
  end

  class ExplodingPropagator
    attr_reader :name

    def initialize(name = 'exploding', partial_headers: {})
      @name = name
      @partial_headers = partial_headers
    end

    def fields
      @partial_headers.keys
    end

    def inject(carrier, context:, setter:)
      @partial_headers.each { |key, value| setter.set(carrier, key, value) }
      raise 'boom'
    end
  end

  describe 'switching a reused envelope between trace formats' do
    it 'removes the old Trace Context trace and baggage when injecting B3' do
      envelope = { 'X-Batch-Id' => 'batch-42', 'Content-Type' => 'application/json' }
      first = context_with_trace(
        tracestate: Tracestate.from_hash('vendor' => 'opaque'),
        baggage: { 'tenant' => 'acme' }
      )
      injector = Injector.new(
        propagators: [trace_context_propagator, baggage_propagator],
        fields: %w[traceparent tracestate baggage],
        protected_headers: %w[x-batch-id]
      )

      result = injector.inject(envelope, context: first)
      _(result).must_be :sendable?
      _(envelope['traceparent']).must_match(/\A00-/)
      _(envelope['tracestate']).must_equal('vendor=opaque')
      _(envelope['baggage']).must_equal('tenant=acme')

      b3 = B3Double.new
      second = context_with_trace(trace_id: "\xbb".b * 16, span_id: "\x22".b * 8)

      # Simulate headers left by the previous message, with different casing.
      envelope['TraceParent'] = envelope.delete('traceparent')
      envelope['TRACESTATE'] = envelope.delete('tracestate')

      switched = injector.inject(
        envelope,
        propagators: [b3],
        fields: %w[TraceParent traceState Baggage],
        protected_headers: %w[X-Batch-Id],
        context: second
      )

      _(switched).must_be :sendable?
      _(envelope.keys.map(&:downcase)).wont_include('traceparent')
      _(envelope.keys.map(&:downcase)).wont_include('tracestate')
      _(envelope.keys.map(&:downcase)).wont_include('baggage')
      _(envelope['b3']).must_equal("#{('bb' * 16)}-#{('22' * 8)}-1")

      _(extracted_span_context(trace_context_propagator, envelope)).wont_be :valid?
      b3_context = extracted_span_context(b3, envelope)
      _(b3_context).must_be :valid?
      _(b3_context.hex_trace_id).must_equal('bb' * 16)
      _(extracted_baggage(envelope)).must_be_empty
      _(envelope['X-Batch-Id']).must_equal('batch-42')
      _(envelope['Content-Type']).must_equal('application/json')
    end

    it 'does not borrow the other format or optional headers when returning to Trace Context' do
      b3 = B3Double.new
      envelope = {
        'X-Batch-Id' => 'batch-42',
        'b3' => "#{('bb' * 16)}-#{('22' * 8)}-1",
        'tracestate' => 'stale=value',
        'baggage' => 'tenant=acme'
      }
      context = context_with_trace(trace_id: "\xcc".b * 16, span_id: "\x33".b * 8)
      injector = Injector.new(
        propagators: [trace_context_propagator],
        fields: %w[b3 traceparent tracestate baggage],
        protected_headers: %w[x-batch-id]
      )

      result = injector.inject(envelope, context: context)

      _(result).must_be :sendable?
      _(envelope['traceparent']).must_equal("00-#{('cc' * 16)}-#{('33' * 8)}-01")
      _(envelope.keys.map(&:downcase)).wont_include('b3')
      _(envelope.keys.map(&:downcase)).wont_include('tracestate')
      _(envelope.keys.map(&:downcase)).wont_include('baggage')
      _(extracted_span_context(trace_context_propagator, envelope).hex_trace_id).must_equal('cc' * 16)
      _(extracted_span_context(b3, envelope)).wont_be :valid?
      _(extracted_baggage(envelope)).must_be_empty
    end

    it 'matches stale fields case-insensitively and keeps the batch number' do
      envelope = {
        'x-batch-id' => 'batch-42',
        'TrAcEpArEnT' => "00-#{('dd' * 16)}-#{('44' * 8)}-01",
        'traceSTATE' => 'old=value',
        'BaGgAgE' => 'tenant=acme'
      }
      context = context_with_trace(trace_id: "\xcc".b * 16, span_id: "\x33".b * 8)
      injector = Injector.new(
        propagators: [trace_context_propagator],
        fields: %w[TRACEPARENT TraceState baggage],
        protected_headers: %w[X-Batch-ID]
      )

      result = injector.inject(envelope, context: context)

      _(result).must_be :sendable?
      _(envelope.keys.map(&:downcase).tally.values).must_equal([1, 1])
      _(envelope['traceparent']).must_equal("00-#{('cc' * 16)}-#{('33' * 8)}-01")
      _(envelope['x-batch-id']).must_equal('batch-42')
      _(extracted_span_context(trace_context_propagator, envelope).hex_trace_id).must_equal('cc' * 16)
    end
  end

  describe 'transactional composition' do
    it 'stages writes and leaves the envelope untouched when a propagator raises' do
      envelope = { 'keep' => 'value', 'traceparent' => "00-#{('dd' * 16)}-#{('44' * 8)}-01" }
      before = envelope.dup
      propagator = ExplodingPropagator.new(partial_headers: { 'traceparent' => 'partial' })

      result = Injector.inject(
        envelope,
        propagators: [propagator],
        fields: %w[traceparent]
      )

      _(result).wont_be :sendable?
      _(result.error).must_be_instance_of(Injector::Error)
      _(envelope).must_equal(before)
      _(result.headers).must_be_nil
      _(result.credential).must_be_nil
    end

    it 'leaves the carrier usable for a later audit when a protected header is touched' do
      envelope = {
        'x-batch-id' => 'batch-42',
        'traceparent' => "00-#{('dd' * 16)}-#{('44' * 8)}-01"
      }
      before = envelope.dup
      context = context_with_trace

      result = Injector.inject(
        envelope,
        propagators: [trace_context_propagator],
        fields: %w[traceparent x-batch-id],
        protected_headers: %w[X-Batch-Id],
        context: context
      )

      _(result).wont_be :sendable?
      _(result.error).must_be_instance_of(Injector::ProtectedHeaderError)
      _(result.error.field).must_equal('x-batch-id')
      _(envelope).must_equal(before)
      _(extracted_span_context(trace_context_propagator, envelope).hex_trace_id).must_equal('dd' * 16)
    end

    it 'rejects writes to a protected business header even when the value is unchanged' do
      envelope = { 'x-batch-id' => 'batch-42' }
      propagator = StaticPropagator.new('business', { 'X-Batch-Id' => 'batch-42' })

      result = Injector.inject(
        envelope,
        propagators: [propagator],
        fields: [],
        protected_headers: %w[x-batch-id]
      )

      _(result).wont_be :sendable?
      _(envelope).must_equal('x-batch-id' => 'batch-42')
    end
  end

  describe 'normalized header conflicts' do
    it 'merges identical values written under different casing' do
      envelope = { 'keep' => 'value' }
      propagators = [
        StaticPropagator.new('one', { 'X-Vendor' => 'same' }),
        StaticPropagator.new('two', { 'x-vendor' => 'same' })
      ]

      result = Injector.inject(
        envelope,
        propagators: propagators,
        fields: []
      )

      _(result).must_be :sendable?
      _(envelope['X-Vendor']).must_equal('same')
      _(envelope.keys.map(&:downcase).tally['x-vendor']).must_equal(1)
    end

    it 'reports the field and both sources when values differ' do
      envelope = { 'keep' => 'value' }
      propagators = [
        StaticPropagator.new('one', { 'X-Vendor' => 'first' }),
        StaticPropagator.new('two', { 'x-vendor' => 'second' })
      ]

      result = Injector.inject(
        envelope,
        propagators: propagators,
        fields: []
      )

      _(result).wont_be :sendable?
      _(envelope).must_equal('keep' => 'value')
      _(result.conflicts.size).must_equal(1)
      conflict = result.conflicts.first
      _(conflict.field).must_equal('x-vendor')
      _(conflict.source_names).must_equal(%w[one two])
      _(conflict.values).must_equal(%w[first second])
      _(conflict.keys).must_equal(%w[X-Vendor x-vendor])
    end

    it 'raises a conflict error with field and source details from the strict entry point' do
      propagators = [
        StaticPropagator.new('one', { 'X-Vendor' => 'first' }),
        StaticPropagator.new('two', { 'x-vendor' => 'second' })
      ]

      error = _ do
        Injector.inject!({}, propagators: propagators, fields: [])
      end.must_raise(Injector::ConflictError)

      _(error.field).must_equal('x-vendor')
      _(error.source_names).must_equal(%w[one two])
      _(error.values).must_equal(%w[first second])
    end
  end

  describe 'reading composed envelopes with the native extractors' do
    it 'round-trips every successful Trace Context envelope' do
      envelope = { 'x-batch-id' => 'batch-1' }
      contexts = [
        context_with_trace(trace_id: "\x01".b * 16, span_id: "\x02".b * 8),
        context_with_trace(trace_id: "\x03".b * 16, span_id: "\x04".b * 8,
                           tracestate: Tracestate.from_hash('a' => 'b'))
      ]

      contexts.each do |context|
        result = Injector.inject(
          envelope,
          propagators: [trace_context_propagator, baggage_propagator],
          fields: %w[traceparent tracestate baggage],
          protected_headers: %w[x-batch-id],
          context: context
        )
        _(result).must_be :sendable?

        extracted = Trace.current_span(trace_context_propagator.extract(envelope, context: Context.empty)).context
        _(extracted.trace_id).must_equal(Trace.current_span(context).context.trace_id)
        _(extracted.span_id).must_equal(Trace.current_span(context).context.span_id)
        _(envelope['x-batch-id']).must_equal('batch-1')
      end
    end

    it 'leaves the immediate inject interface unchanged' do
      context = context_with_trace(tracestate: Tracestate.from_hash('a' => 'b'))
      carrier = {}
      trace_context_propagator.inject(carrier, context: context)

      _(carrier['traceparent']).must_equal("00-#{('aa' * 16)}-#{('11' * 8)}-01")
      _(carrier['tracestate']).must_equal('a=b')
    end
  end

  describe 'per-propagator opt-in' do
    it 'exposes reusable injection only through the explicit entry point' do
      context = context_with_trace(trace_id: "\xee".b * 16, span_id: "\x55".b * 8)
      envelope = { 'x-batch-id' => 'batch-42', 'traceparent' => "00-#{('dd' * 16)}-#{('44' * 8)}-01" }

      result = trace_context_propagator.inject_reusable(
        envelope,
        fields: %w[traceparent tracestate],
        protected_headers: %w[x-batch-id],
        context: context
      )

      _(result).must_be :sendable?
      _(envelope['traceparent']).must_equal("00-#{('ee' * 16)}-#{('55' * 8)}-01")
      _(envelope['x-batch-id']).must_equal('batch-42')
    end

    it 'is enabled through reuse options on the ordinary inject call' do
      context = context_with_trace(trace_id: "\x9a".b * 16, span_id: "\x5b".b * 8)
      envelope = {
        'TRACESTATE' => 'stale=value',
        'b3' => "#{('bb' * 16)}-#{('22' * 8)}-1",
        'x-batch-id' => 'batch-42'
      }

      result = trace_context_propagator.inject(
        envelope,
        context: context,
        fields: %w[TraceParent TraceState b3],
        protected_headers: %w[x-batch-id]
      )

      _(result).must_be :sendable?
      _(envelope['traceparent']).must_equal("00-#{('9a' * 16)}-#{('5b' * 8)}-01")
      _(envelope.keys.map(&:downcase)).must_equal(%w[x-batch-id traceparent])
    end

    it 'keeps ordinary inject additive and return-compatible' do
      context = context_with_trace
      envelope = { 'tracestate' => 'stale=value' }

      result = trace_context_propagator.inject(envelope, context: context)

      _(result).must_be_nil
      _(envelope['tracestate']).must_equal('stale=value')
      _(envelope['traceparent']).must_match(/\A00-/)
    end

    it 'cleans previously declared fields for a B3 propagator' do
      b3 = B3Double.new
      context = context_with_trace(trace_id: "\xab".b * 16, span_id: "\xcd".b * 8)
      envelope = { 'TraceParent' => "00-#{('dd' * 16)}-#{('44' * 8)}-01", 'Baggage' => 'k=v' }

      result = b3.inject_reusable(envelope, fields: %w[TraceParent Baggage traceparent], context: context)

      _(result).must_be :sendable?
      _(envelope.keys.map(&:downcase)).must_equal(%w[b3])
      _(extracted_span_context(b3, envelope).hex_trace_id).must_equal('ab' * 16)
    end
  end

  describe 'declarations' do
    it 'accepts an injector with declarations and per-call overrides' do
      first = context_with_trace(trace_id: "\xaa".b * 16, span_id: "\x11".b * 8)
      second = context_with_trace(trace_id: "\xbb".b * 16, span_id: "\x22".b * 8)
      envelope = {}
      injector = Injector.new(
        propagators: [trace_context_propagator],
        fields: %w[traceparent tracestate]
      )

      _(injector.inject(envelope, context: first)).must_be :sendable?
      _(envelope['traceparent']).must_match(/aaaaaaaa/)

      result = injector.inject(envelope, propagators: [trace_context_propagator], context: second)
      _(result).must_be :sendable?
      _(envelope['traceparent']).must_match(/bbbbbbbb/)
    end

    it 'leaves headers outside the declared scope alone' do
      envelope = { 'x-batch-id' => 'batch-42', 'x-other' => 'kept' }
      result = Injector.inject(
        envelope,
        propagators: [trace_context_propagator],
        fields: %w[traceparent],
        context: context_with_trace
      )

      _(result).must_be :sendable?
      _(envelope['x-other']).must_equal('kept')
      _(envelope['x-batch-id']).must_equal('batch-42')
    end
  end
end
