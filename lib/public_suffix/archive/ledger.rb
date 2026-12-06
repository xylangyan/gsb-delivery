# frozen_string_literal: true

# = Public Suffix
#
# Domain name parser based on the Public Suffix List.
#
# Copyright (c) 2009-2026 Simone Carletti <weppos@weppos.net>

module PublicSuffix
  module Archive

    # Resolves one consistent assignment of observations to rule versions and
    # occurrence dates, and reports the possible platform/tenant counts.
    class Ledger

      DEFAULT_LIMIT = 200_000

      attr_reader :versions, :observations, :receipts, :date_proofs, :limit

      def initialize(versions: nil, catalog: nil, observations: nil, batches: nil, receipts: [], date_proofs: {}, limit: DEFAULT_LIMIT)
        @raw_versions    = versions
        @raw_catalog     = catalog
        @raw_observations = observations
        @raw_receipts    = receipts

        observations = expand_batches(observations, batches)

        @versions     = build_versions(versions, catalog)
        @observations = build_observations(observations)
        @receipts     = build_receipts(receipts)
        @date_proofs  = normalize_proofs(date_proofs)
        @limit        = limit || DEFAULT_LIMIT

        validate_references
      end

      def report
        Report.build(self)
      end

      # @api internal
      def version_by_id
        @version_by_id ||= @versions.each_with_object({}) { |version, hash| hash[version.id] = version }
      end

      # @api internal
      def observation_by_id
        @observation_by_id ||= @observations.each_with_object({}) { |obs, hash| hash[obs.id] = obs }
      end

      # @api internal
      def receipt_by_id
        @receipt_by_id ||= @receipts.each_with_object({}) { |receipt, hash| hash[receipt.id] = receipt }
      end

      # Expands a receipt operand into the observations it denotes.
      #
      # An operand may name an observation, a batch or another receipt.
      #
      # @api internal
      def resolve_operand(operand, receipt)
        if operand.is_a?(Array)
          return operand.flat_map { |entry| resolve_operand(entry, receipt) }.uniq
        end

        id = operand.to_s
        if observation_by_id.key?(id)
          [observation_by_id[id]]
        elsif batch_ids.key?(id)
          @observations.select { |obs| obs.batch == id }
        elsif receipt_by_id.key?(id)
          expand_receipt(receipt_by_id[id])
        else
          raise Error, "receipt `#{receipt.id}` refers to unknown operand `#{id}`"
        end
      end

      # Returns a new ledger with additional original date proofs.
      def with_date_proofs(proofs)
        self.class.new(
          versions: @raw_versions, catalog: @raw_catalog, observations: @raw_observations,
          receipts: @raw_receipts, date_proofs: @date_proofs.merge(normalize_proofs(proofs)),
          limit: @limit
        )
      end

      # The immutable input document, suitable for reopening a report.
      def snapshot
        {
          "versions"     => serialize_versions,
          "observations" => @observations.map(&:to_h),
          "receipts"     => @receipts.map(&:to_h),
          "date_proofs"  => @date_proofs.transform_values { |value| Archive.format_date(Archive.parse_date(value)) },
          "limit"        => @limit,
        }
      end

      private

      # Expands a batch-level input document.
      #
      #   batches: {
      #     "B-1" => { from: "2025-06-01", to: "2025-06-30",
      #                observations: [{ id: "A-1", host: "...", count: 2 }] }
      #   }
      #
      # Every member inherits the batch id and the batch window unless it
      # provides its own.
      def expand_batches(observations, batches)
        entries = Array(observations).map { |obs| obs }

        (batches || {}).each do |batch_id, spec|
          hash = symbolize(spec)
          batch_from = hash[:from] || hash[:window_from]
          batch_to   = hash[:to] || hash[:window_to]
          batch_date = hash[:date]

          Array(hash[:observations]).each do |member|
            entry = symbolize(member)
            entry[:batch] ||= batch_id.to_s
            entry[:from]  ||= batch_from
            entry[:to]    ||= batch_to
            entry[:date]  ||= batch_date
            entries << entry
          end
        end

        entries
      end

      def batch_ids
        @batch_ids ||= @observations.each_with_object({}) do |obs, hash|
          hash[obs.batch] = true if obs.batch
        end
      end

      def build_versions(versions, catalog)
        entries = []

        if catalog
          catalog.each do |id, spec|
            hash = symbolize(spec).dup
            hash[:id] = id
            entries << version_from_hash(hash)
          end
        end

        Array(versions).each do |spec|
          if spec.is_a?(Version)
            entries << spec
          elsif spec.respond_to?(:to_h)
            hash = symbolize(spec)
            entries << version_from_hash(hash) unless catalog && hash[:id] && hash.keys.size == 1
          else
            entries << Version.new(id: spec)
          end
        end

        if entries.empty?
          raise Error, "at least one approved rule version is required"
        end

        seen = {}
        entries.each_with_index do |version, index|
          raise Error, "duplicate rule version `#{version.id}`" if seen.key?(version.id)

          seen[version.id] = true
          version.index = index
        end
        entries
      end

      def version_from_hash(hash)
        Version.new(
          id: hash[:id], public_rules: hash[:public_rules] || hash[:public],
          private_rules: hash[:private_rules] || hash[:private],
          effective_from: hash[:effective_from] || hash[:from],
          effective_to: hash[:effective_to] || hash[:to]
        )
      end

      def build_observations(observations)
        entries = Array(observations).each_with_index.map do |spec, index|
          hash = symbolize(spec)
          hash[:index] = index
          hash[:from] ||= hash[:window_from]
          hash[:to]   ||= hash[:window_to]
          Observation.new(**hash.slice(
            :id, :host, :count, :from, :to, :batch, :date, :index, :version
          ))
        end

        seen = {}
        entries.each do |obs|
          raise Error, "duplicate observation `#{obs.id}`" if seen.key?(obs.id)

          seen[obs.id] = true
        end
        entries
      end

      def build_receipts(receipts)
        Array(receipts).each_with_index.map do |spec, index|
          hash = symbolize(spec)
          hash[:index] = index
          Receipt.new(**hash.slice(:id, :kind, :members, :earlier, :later, :date, :index))
        end
      end

      def normalize_proofs(proofs)
        case proofs
        when nil then {}
        when Hash
          proofs.each_with_object({}) { |(key, value), hash| hash[key.to_s] = value }
        when Array
          proofs.each_with_object({}) do |entry, hash|
            spec = symbolize(entry)
            target = spec[:id] || spec[:observation] || spec[:receipt] || spec[:batch]
            raise Error, "date proof without a target" if target.nil?

            hash[target.to_s] = spec[:date] || spec[:on]
          end
        else
          raise Error, "unsupported date proofs `#{proofs.inspect}`"
        end
      end

      def validate_references
        @receipts.each do |receipt|
          if receipt.same?
            receipt.members.each { |member| resolve_operand(member, receipt) }
          else
            resolve_operand(receipt.earlier, receipt)
            resolve_operand(receipt.later, receipt)
          end
        end
      end

      def expand_receipt(receipt)
        if receipt.same?
          receipt.members.flat_map { |member| resolve_operand(member, receipt) }.uniq
        else
          resolve_operand(receipt.earlier, receipt) + resolve_operand(receipt.later, receipt)
        end
      end

      def serialize_versions
        @versions.map(&:to_h)
      end

      def symbolize(spec)
        return spec unless spec.respond_to?(:to_h)

        spec.to_h.each_with_object({}) do |(key, value), hash|
          hash[key.to_sym] = value
        end
      end

    end

  end
end
