# frozen_string_literal: true

require 'json'

module RSolr
  module Intake
    # A signed tier for one condition key.  `cap` is the maximum number of
    # occurrences of the key that may ride in the address for one ticket;
    # `fee` is the batch-wide charge for signing this tier (charged in full
    # even when no ticket uses the whole allowance).
    Tier = Struct.new(:id, :key, :cap, :fee, keyword_init: true) do
      def to_h
        { id: id, key: key, cap: cap, fee: fee }
      end
    end

    # The on-site tier catalogue: one ordered list of tiers per condition key.
    class TierCatalog
      attr_reader :tiers_by_key

      def initialize(tiers_by_key)
        @tiers_by_key = tiers_by_key.transform_keys(&:to_s).tap do |map|
          map.each_value do |tiers|
            tiers.each { |tier| tier.key = tier.key.to_s if tier.is_a?(Tier) }
          end
        end
      end

      def self.from_hash(hash)
        tiers_by_key = hash.fetch('keys').to_h do |key_entry|
          key = key_entry.fetch('key').to_s
          tiers = key_entry.fetch('tiers').map do |tier_hash|
            Tier.new(
              id: tier_hash.fetch('id').to_s,
              key: key,
              cap: Integer(tier_hash.fetch('cap')),
              fee: Integer(tier_hash.fetch('fee'))
            )
          end
          [key, tiers]
        end
        new(tiers_by_key)
      end

      def keys
        @tiers_by_key.keys
      end

      def tiers_for(key)
        @tiers_by_key.fetch(key.to_s)
      end

      def tier(key, tier_id)
        tiers_for(key).find { |tier| tier.id == tier_id } ||
          raise(ArgumentError, "unknown tier #{tier_id.inspect} for key #{key.inspect}")
      end

      # Every possible batch signing: one tier per catalogue key.
      def combinations
        keys.reduce([{}]) do |assignments, key|
          tiers_for(key).flat_map do |tier|
            assignments.map { |assignment| assignment.merge(key => tier) }
          end
        end
      end

      def base_assignment
        keys.to_h { |key| [key, tiers_for(key).min_by(&:cap)] }
      end

      def cost(assignment)
        assignment.values.sum(&:fee)
      end
    end

    # Byte quota profile of the receiving machine for one capacity stage.
    QuotaProfile = Struct.new(:id, :label, :address_bytes, :body_bytes, keyword_init: true) do
      def to_h
        { id: id, label: label, address_bytes: address_bytes, body_bytes: body_bytes }
      end
    end

    # One classification ticket: an ordered stream of same-name conditions.
    # `pairs` is an array of `[key, value]` so interleaved duplicates and
    # exact ordering are represented faithfully.
    class Ticket
      attr_reader :id, :pairs, :note

      def initialize(id, pairs, note: nil)
        @id = id.to_s
        @pairs = pairs.map { |key, value| [key.to_s, value.to_s] }
        @note = note
      end

      def self.from_hash(hash)
        pairs =
          if hash.key?('pairs')
            hash.fetch('pairs').map { |key, value| [key, value] }
          else
            hash.fetch('conditions').flat_map do |key, values|
              Array(values).map { |value| [key, value] }
            end
          end
        new(hash.fetch('id'), pairs, note: hash['note'])
      end

      def size
        @pairs.size
      end

      def key_counts
        Codec.key_counts(@pairs)
      end

      def to_h
        { id: id, note: note, pairs: @pairs }.compact
      end
    end

    # The concrete transmission route chosen for one ticket: the first
    # `boundary` occurrences form the address query, the remainder the body.
    class Route
      attr_reader :ticket, :boundary, :address_pairs, :body_pairs,
                  :address_query, :body_string, :address_bytes, :body_bytes,
                  :address_counts

      def initialize(ticket, boundary)
        @ticket = ticket
        @boundary = boundary.to_i
        @address_pairs = ticket.pairs[0...@boundary]
        @body_pairs = ticket.pairs[@boundary..] || []
        @address_query = Codec.encode(@address_pairs)
        @body_string = Codec.encode(@body_pairs)
        @address_bytes = Codec.wire_bytes(@address_query)
        @body_bytes = Codec.wire_bytes(@body_string)
        @address_counts = Codec.key_counts(@address_pairs)
      end

      def total_wire_bytes
        @address_bytes + @body_bytes
      end

      # Structured limit violations for the signed tier caps and channel quotas.
      def violations(caps, profile)
        violations = []
        @address_counts.each do |key, count|
          limit = caps[key]
          next if limit.nil? || count <= limit
          violations << {
            type: 'address_occurrence_cap',
            key: key,
            actual: count,
            limit: limit,
            excess: count - limit
          }
        end
        if @address_bytes > profile.address_bytes
          violations << {
            type: 'address_bytes',
            actual: @address_bytes,
            limit: profile.address_bytes,
            excess: @address_bytes - profile.address_bytes
          }
        end
        if @body_bytes > profile.body_bytes
          violations << {
            type: 'body_bytes',
            actual: @body_bytes,
            limit: profile.body_bytes,
            excess: @body_bytes - profile.body_bytes
          }
        end
        violations
      end

      def feasible?(caps, profile)
        violations(caps, profile).empty?
      end

      # Severity used to pick a best-effort route when no route is legal:
      # a forbidden occurrence counts far more than one overflow byte.
      def violation_score(caps, profile)
        violations(caps, profile).sum do |violation|
          case violation[:type]
          when 'address_occurrence_cap' then violation[:excess] * 10_000
          else violation[:excess]
          end
        end
      end

      def to_h
        {
          boundary: boundary,
          address_query: address_query,
          body_string: body_string,
          address_bytes: address_bytes,
          body_bytes: body_bytes,
          address_counts: address_counts,
          address_pairs: address_pairs,
          body_pairs: body_pairs
        }
      end
    end

    # A batch specification: catalogue, quota profiles, budget and tickets.
    class BatchSpec
      attr_reader :raw, :batch_id, :budget, :catalog, :profiles, :tickets

      def initialize(raw)
        @raw = raw
        @batch_id = raw.fetch('batch_id').to_s
        @budget = Integer(raw.fetch('budget'))
        @catalog = TierCatalog.from_hash(raw)
        @profiles = raw.fetch('profiles').to_h do |profile_id, profile_hash|
          profile = QuotaProfile.new(
            id: profile_id.to_s,
            label: profile_hash['label'] || profile_id.to_s,
            address_bytes: Integer(profile_hash.fetch('address_bytes')),
            body_bytes: Integer(profile_hash.fetch('body_bytes'))
          )
          [profile_id.to_s, profile]
        end
        @tickets = raw.fetch('tickets').map { |ticket_hash| Ticket.from_hash(ticket_hash) }
      end

      def self.load(path)
        new(::JSON.parse(File.read(path)))
      end

      def profile(id)
        @profiles.fetch(id.to_s)
      end

      def ticket(id)
        @tickets.find { |ticket| ticket.id == id.to_s } ||
          raise(ArgumentError, "unknown ticket #{id.inspect}")
      end
    end
  end
end
