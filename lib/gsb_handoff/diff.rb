# frozen_string_literal: true

module GsbHandoff
  # Compares a frozen expected outbound order/membership against the
  # native replay result and pinpoints the first discrepancy: the
  # shift step, time, address, and the first differing field or bound
  # original record.
  class DiffEngine
    OUTBOUND_FIELDS = %w[name value domain for_domain path secure httponly].freeze
    TIME_FIELDS = %w[created_at expires_at].freeze

    def initialize(clock)
      @clock = clock
    end

    # +step+ is a StepDefinition; +actual_refs+ are RefBuilder hashes;
    # +jar+ is the replay jar for root-cause inspection; +document+ is
    # the HandoffDocument backing the artifact.
    #
    # * +strict_times: true+ compares the precise creation/expiry
    #   fields too (full-member reconstruction fidelity).
    # * +strict_times: false+ compares only what the outbound request
    #   carries and the native order/membership (the 出站核对 gate).
    def compare(step, actual_refs, jar:, document:, strict_times: true)
      expected = step.expected_order
      actual = actual_refs

      if orders_match?(expected, actual, strict_times)
        return StepComparison.passed(step, actual)
      end

      StepComparison.failed(step, actual, build_first_diff(step, expected, actual, jar, document, strict_times))
    end

    private

    def comparable_fields(strict_times)
      strict_times ? OUTBOUND_FIELDS + TIME_FIELDS : OUTBOUND_FIELDS
    end

    def orders_match?(expected, actual, strict_times)
      return false unless expected.size == actual.size

      expected.each_with_index do |exp, index|
        act = actual[index]
        return false if exp['ref'] != act['ref']
        return false unless fields_match?(exp, act, strict_times)
      end
      true
    end

    def fields_match?(exp, act, strict_times)
      comparable_fields(strict_times).each do |field|
        return false if exp[field] != act[field]
      end
      true
    end

    def build_first_diff(step, expected, actual, jar, document, strict_times)
      exp_by_ref = expected.each_with_object({}) { |r, h| h[r['ref']] = r }
      act_by_ref = actual.each_with_object({}) { |r, h| h[r['ref']] = r }

      missing = expected.reject { |r| act_by_ref.key?(r['ref']) }
      extra = actual.reject { |r| exp_by_ref.key?(r['ref']) }

      if missing.any?
        return missing_member_diff(step, missing.first, jar, document)
      end

      if extra.any?
        return {
          'kind' => 'extra_member',
          'index' => actual.index { |r| r['ref'] == extra.first['ref'] },
          'expected' => nil,
          'actual' => extra.first,
          'field' => nil,
          'record_no' => extra.first['record_no'],
          'reason' => "unexpected cookie #{extra.first['ref']} sent at #{step.at} to #{step.url}",
        }
      end

      first_index = expected.index.with_index do |exp, index|
        act = actual[index]
        exp['ref'] != act['ref'] || !fields_match?(exp, act, strict_times)
      end || 0

      exp = expected[first_index]
      act = actual[first_index]
      field = first_field_difference(exp, act, strict_times)

      {
        'kind' => 'order_mismatch',
        'index' => first_index,
        'expected' => exp,
        'actual' => act,
        'field' => field,
        'record_no' => exp&.[]('record_no'),
        'binding' => binding_coordinate(document, exp&.[]('record_no')),
        'reason' => order_reason(first_index, exp, act),
      }
    end

    def missing_member_diff(step, expected_ref, jar, document)
      record_no = expected_ref['record_no']
      diff = {
        'kind' => 'missing_member',
        'index' => nil,
        'expected' => expected_ref,
        'actual' => nil,
        'field' => nil,
        'record_no' => record_no,
        'binding' => binding_coordinate(document, record_no),
        'reason' => "expected cookie #{expected_ref['ref']} is absent from the outbound list at #{step.at} to #{step.url}",
      }

      return diff unless record_no

      cookie = find_tagged_cookie(jar, record_no)
      if cookie.nil?
        diff['reason'] = "record ##{record_no} (#{expected_ref['name']}@#{expected_ref['domain']}#{expected_ref['path']}) is not present in the replay jar"
        return diff
      end

      at_time = @clock.at(step.at)
      if cookie.expired?(at_time)
        actual_expires = @clock.decimal_of(cookie.expires) if cookie.expires
        expected_expires = expected_ref['expires_at']
        diff['field'] = 'expires_at'
        diff['expected_value'] = expected_expires
        diff['actual_value'] = actual_expires
        if expected_expires && actual_expires && @clock.rational_offset(expected_expires) > @clock.rational_offset(actual_expires)
          diff['reason'] = "record ##{record_no} expires at #{actual_expires}s after integer-second rounding but the verified instant is #{expected_expires}s; at #{step.at}s the rounded reconstruction is already expired"
        else
          diff['reason'] = "record ##{record_no} is expired at #{step.at}s (effective expiry #{actual_expires})"
        end
        return diff
      end

      uri = URI.parse(step.url)
      unless cookie.valid_for_uri?(uri)
        diff['field'] = 'scope'
        diff['reason'] = "record ##{record_no} does not match #{step.url} (domain=#{cookie.domain} for_domain=#{cookie.for_domain?} path=#{cookie.path})"
        return diff
      end

      diff['field'] = 'ordering'
      diff['reason'] = "record ##{record_no} is valid and in scope but was not selected; native sort/selection discrepancy"
      diff
    end

    def first_field_difference(exp, act, strict_times)
      return nil unless exp && act

      comparable_fields(strict_times).each do |field|
        return field if exp[field] != act[field]
      end
      nil
    end

    def order_reason(index, exp, act)
      exp_ref = exp&.[]('ref')
      act_ref = act&.[]('ref')
      if exp && act && exp['created_at'] != act['created_at']
        "order position #{index}: expected #{exp_ref} (created_at=#{exp['created_at']}) but got #{act_ref} (created_at=#{act['created_at']})"
      elsif exp && act && exp['value'] != act['value']
        "order position #{index}: same precedence keys but value differs: expected #{exp['value'].inspect}, got #{act['value'].inspect}"
      else
        "order position #{index}: expected #{exp_ref} first, actual #{act_ref} first; native path/creation/value precedence differs"
      end
    end

    def find_tagged_cookie(jar, record_no)
      StoreSnapshot.all_cookies(jar).find do |cookie|
        cookie.instance_variable_get(:@gsb_record_no) == record_no
      end
    end

    def binding_coordinate(document, record_no)
      return nil unless document && record_no
      binding = document.binding_for(record_no) rescue nil
      binding&.coordinate
    end
  end

  # Result of comparing one step.
  class StepComparison
    attr_reader :step, :expected_order, :actual_refs, :first_diff, :passed

    def initialize(step, actual_refs, first_diff, passed)
      @step = step
      @expected_order = step.expected_order
      @actual_refs = actual_refs
      @first_diff = first_diff
      @passed = passed
    end

    def at
      @step.at
    end

    def url
      @step.url
    end

    def self.passed(step, actual_refs)
      new(step, actual_refs, nil, true)
    end

    def self.failed(step, actual_refs, first_diff)
      new(step, actual_refs, first_diff, false)
    end

    def to_h
      {
        'index' => @step.index,
        'at' => @step.at,
        'url' => @step.url,
        'passed' => @passed,
        'expected_order' => @expected_order,
        'actual_order' => @actual_refs,
        'first_diff' => @first_diff,
      }
    end
  end
end
