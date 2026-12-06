# frozen_string_literal: true

# = Public Suffix
#
# Domain name parser based on the Public Suffix List.
#
# Copyright (c) 2009-2026 Simone Carletti <weppos@weppos.net>

module PublicSuffix
  module Archive

    # The result of auditing a batch.
    #
    # Counts are reported as possible ranges. A range with one value is
    # certain. When a host sits exactly on an approved private suffix, its
    # tenant cannot be recognized under that rule set; the count is kept apart
    # as unresolved, but still belongs to its platform.
    class Report

      attr_reader :ledger, :conflict

      def self.build(ledger)
        solutions = Solver.new(ledger).solve
        new(ledger, solutions)
      rescue Unsatisfiable => error
        new(ledger, [], conflict: error.conflict)
      end

      def self.from_snapshot(snapshot)
        build(Ledger.new(**deserialize(snapshot)))
      end

      def self.deserialize(snapshot)
        {
          versions:     snapshot["versions"],
          observations: snapshot["observations"],
          receipts:     snapshot["receipts"],
          date_proofs:  snapshot["date_proofs"],
          limit:        snapshot["limit"],
        }
      end

      def initialize(ledger, solutions, conflict: nil)
        @ledger    = ledger
        @solutions = solutions
        @conflict  = conflict
        @profiles  = solutions.map { |witness| profile(witness) }
      end

      def feasible?
        conflict.nil?
      end

      def conflict_details
        conflict && conflict.to_h
      end

      def witnesses
        @solutions
      end

      def platform_counts
        keys = @profiles.flat_map { |entry| entry[:platforms].keys }.uniq
        keys.sort.each_with_object({}) do |platform, hash|
          values = @profiles.map { |entry| entry[:platforms].fetch(platform, 0) }
          hash[platform] = build_range(values)
        end
      end

      # The original record attribution.
      #
      # Every observation is reported once with the platform, tenant, status
      # and actual rule names it inherited in each feasible witness. The
      # +possible+ list is empty only when the batch is infeasible.
      def attributions
        ledger.observations.each_with_object({}) do |obs, hash|
          entries = @solutions.map do |witness|
            entry = witness.to_h.fetch(obs.id)
            entry
          end
          hash[obs.id] = {
            host:       obs.host,
            count:      obs.count,
            batch:      obs.batch,
            window:     [Archive.format_date(obs.window_from), Archive.format_date(obs.window_to)],
            possible:   entries.uniq,
            platform:   entries.map { |entry| entry["platform"] }.compact.uniq,
            tenant:     entries.map { |entry| entry["tenant"] }.compact.uniq,
            status:     entries.map { |entry| entry["status"] }.uniq,
          }
        end
      end

      def platforms
        platform_counts
      end

      def path_counts
        keys = @profiles.flat_map { |entry| entry[:paths].keys }.uniq
        keys.each_with_object({}) do |key, hash|
          values = @profiles.map { |entry| entry[:paths].fetch(key, 0) }
          platform, tenant, status, suffix = key.split("\u0000", -1)
          hash[key] = {
            platform: platform,
            tenant:   tenant.empty? ? nil : tenant,
            status:   status.to_sym,
            suffix:   suffix.empty? ? nil : suffix,
            range:    values.min..values.max,
            counts:   values.uniq.sort,
            certain:  certain?(values),
          }
        end
      end

      def tenants
        path_counts.each_with_object({}) do |(_key, entry), hash|
          next unless entry[:status] == :tenant && entry[:tenant]

          hash[entry[:tenant]] = {
            platform: entry[:platform],
            range:    entry[:range],
            counts:   entry[:counts],
            certain:  entry[:certain],
          }
        end
      end

      def unresolved
        path_counts.each_with_object({}) do |(_key, entry), hash|
          next unless entry[:status] == :unresolved_tenant

          label = entry[:suffix] || entry[:tenant]
          hash[label] = {
            platform: entry[:platform],
            range:    entry[:range],
            counts:   entry[:counts],
            certain:  entry[:certain],
          }
        end
      end

      def public_only
        path_counts.each_with_object({}) do |(_key, entry), hash|
          next unless entry[:status] == :public_only

          hash[entry[:platform]] = {
            range:   entry[:range],
            counts:  entry[:counts],
            certain: entry[:certain],
          }
        end
      end

      def unrecognized
        path_counts.each_with_object({}) do |(_key, entry), hash|
          next unless entry[:status] == :unrecognized

          hash[entry[:tenant] || "unrecognized"] = {
            range:   entry[:range],
            counts:  entry[:counts],
            certain: entry[:certain],
          }
        end
      end

      # The extreme witness for every platform and tenant path.
      #
      # A certain count has a single witness. Otherwise the minimum and the
      # maximum are realized by (possibly different) full-batch witnesses.
      def endpoints
        entries = platform_counts.map do |platform, entry|
          endpoint_for(platform, nil, :platform, entry, ->(profile) { profile[:platforms][platform] })
        end

        path_counts.each do |key, entry|
          entries << endpoint_for(
            entry[:tenant] || entry[:suffix] || entry[:platform] || "unrecognized",
            entry[:platform],
            entry[:status],
            entry,
            ->(profile) { profile[:paths][key] }
          )
        end

        entries
      end

      def to_h
        {
          "feasible"     => feasible?,
          "conflict"     => conflict_details,
          "platforms"    => platform_counts.transform_values { |entry| serialize(entry) },
          "tenants"      => tenants.transform_values { |entry| serialize(entry) },
          "unresolved"   => unresolved.transform_values { |entry| serialize(entry) },
          "public_only"  => public_only.transform_values { |entry| serialize(entry) },
          "unrecognized" => unrecognized.transform_values { |entry| serialize(entry) },
          "attributions" => attributions.transform_values do |entry|
            {
              "host"     => entry[:host],
              "count"    => entry[:count],
              "batch"    => entry[:batch],
              "window"   => entry[:window],
              "platform" => entry[:platform],
              "tenant"   => entry[:tenant],
              "status"   => entry[:status],
              "possible" => entry[:possible],
            }
          end,
          "endpoints"    => endpoints.map { |entry| serialize_endpoint(entry) },
          "witnesses"    => witnesses.map(&:to_h),
          "snapshot"     => snapshot,
        }
      end

      def snapshot
        ledger.snapshot
      end

      # Recomputes the batch from its frozen rule tables and original proofs.
      def reopen
        self.class.build(Ledger.new(**self.class.deserialize(snapshot)))
      end

      private

      def profile(witness)
        platforms = Hash.new(0)
        paths     = Hash.new(0)

        witness.assignments.each_value do |entry|
          classification = entry[:classification]
          observation = entry[:observation]
          platforms[classification.platform] += observation.count unless classification.platform.nil?

          key = [
            classification.platform,
            classification.tenant,
            classification.status.to_s,
            classification.private_rule,
          ].map(&:to_s).join("\u0000")
          paths[key] += observation.count
        end

        { platforms: platforms, paths: paths }
      end

      def certain?(values)
        values.uniq.size == 1
      end

      def build_range(values)
        {
          range:   values.min..values.max,
          counts:  values.uniq.sort,
          certain: certain?(values),
        }
      end

      def endpoint_for(label, platform, status, entry, extractor)
        low_index  = @profiles.each_index.find { |index| extractor.call(@profiles[index]) == entry[:range].first }
        high_index = @profiles.each_index.find { |index| extractor.call(@profiles[index]) == entry[:range].last }

        {
          label:       label,
          platform:    platform,
          status:      status,
          range:       entry[:range],
          witness:     low_index && witnesses[low_index],
          witness_max: high_index && high_index != low_index ? witnesses[high_index] : nil,
        }
      end

      def serialize(entry)
        {
          "min"     => entry[:range].first,
          "max"     => entry[:range].last,
          "certain" => entry[:certain],
          "values"  => entry[:counts],
        }
      end

      def serialize_endpoint(entry)
        {
          "label"       => entry[:label],
          "platform"    => entry[:platform],
          "status"      => entry[:status].to_s,
          "min"         => entry[:range].first,
          "max"         => entry[:range].last,
          "witness"     => entry[:witness]&.to_h,
          "witness_max" => entry[:witness_max]&.to_h,
        }
      end

    end

  end
end
