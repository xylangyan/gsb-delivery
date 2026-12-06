require "digest"
require "json"

# Versioned classification and correction publishing on top of the Ruby
# Rollup warehouse.
#
# The raw +rollups+ table remains the immutable ingestion store.  The two
# signed read ports keep working against it exactly as before:
#   * exact dimension-group fetch via `Rollup.where(dimensions: {...})`
#   * text / NULL grouping via `Rollup.where_dimensions(...)`
#
# This module adds a separate publication layer for approved new
# classifications and replayable, idempotent correction manifests.  New
# reports only read the projected `rollup_report_*` tables; raw details and
# versioned subtotals are never queried together.
class Rollup
  module Report
    class Error < StandardError; end

    module Canonical
      def self.stringify(hash)
        return {} unless hash.is_a?(Hash)

        hash.each_with_object({}) do |(key, value), out|
          out[key.to_s] = value
        end
      end

      def self.encode(value)
        ActiveSupport::JSON.encode(value)
      end

      def self.parse(value)
        return value unless value.is_a?(String)
        return nil if value.empty?

        JSON.parse(value)
      end

      # Exact identity of an old dimension shape.  Value types are preserved:
      # {"档号":1} and {"档号":"1"} are different fingerprints, while a missing
      # key ({}) and an explicit JSON null ({"档号":null}) are also distinct.
      def self.fingerprint(dimensions)
        JSON.generate(stringify(dimensions))
      end
    end

    module Rules
      # True when the key was never submitted or was submitted as JSON null.
      # Both shapes make `dimensions ->> key IS NULL` true.
      def self.nullish?(dimensions, key)
        dimensions = Canonical.stringify(dimensions)
        name = key.to_s
        !dimensions.key?(name) || dimensions[name].nil?
      end

      # Text form of a dimension value, matching the `->>` text comparison
      # semantics shared by PostgreSQL and the SQLite adapter normalization.
      def self.text_value(dimensions, key)
        value = Canonical.stringify(dimensions)[key.to_s]
        return nil if value.nil?
        return Canonical.encode(value) if value.is_a?(Hash) || value.is_a?(Array)

        value.to_s
      end

      def self.text_equals?(dimensions, key, text)
        text_value(dimensions, key) == text.to_s
      end

      def self.rule_matcher(rule, dimension, value)
        case rule.to_s
        when "nullish"
          ->(dimensions) { nullish?(dimensions, dimension) }
        when "text_eq"
          ->(dimensions) { text_equals?(dimensions, dimension, value) }
        else
          raise Error, "Unknown classification rule: #{rule.inspect}"
        end
      end
    end

    def self.same_time?(left, right)
      normalize_time(left).to_i == normalize_time(right).to_i
    end

    def self.normalize_time(value)
      return value.utc if value.respond_to?(:utc)
      Time.parse(value.to_s).utc
    rescue ArgumentError
      raise Error, "Unparseable bucket time: #{value.inspect}"
    end

    # One approved category in a new-report classification.  A category is
    # data-only snapshot (so a version can be replayed from the ledger) plus a
    # matcher used while projecting buckets.
    class Category
      attr_reader :key, :label, :rule, :dimension, :value, :matcher

      def initialize(key:, label:, rule:, dimension:, value: nil, matcher: nil)
        @key = key.to_s
        @label = label
        @rule = rule.to_s
        @dimension = dimension.to_s
        @value = value
        @matcher = matcher || Rules.rule_matcher(@rule, @dimension, @value)
      end

      def matches?(dimensions)
        @matcher.call(Canonical.stringify(dimensions)) == true
      end

      def to_h
        {
          "key" => key,
          "label" => label,
          "rule" => rule,
          "dimension" => dimension,
          "value" => value
        }
      end

      def self.from_h(data)
        data = Canonical.stringify(data)
        new(
          key: data["key"],
          label: data["label"],
          rule: data["rule"],
          dimension: data["dimension"],
          value: data["value"]
        )
      end
    end

    class Classification
      attr_reader :categories

      def initialize(categories)
        @categories = categories
      end

      def self.define(&block)
        builder = Builder.new
        builder.instance_eval(&block)
        new(builder.categories)
      end

      def self.from_snapshot(snapshot)
        data = snapshot.is_a?(String) ? Canonical.parse(snapshot) : snapshot
        new(Array(data).map { |category| Category.from_h(category) })
      end

      def snapshot
        categories.map(&:to_h)
      end

      def find(key_or_label)
        needle = key_or_label.to_s
        categories.find { |category| category.key == needle || category.label == needle }
      end

      class Builder
        attr_reader :categories

        def initialize
          @categories = []
        end

        # rule: :nullish merges a missing key with explicit JSON null;
        # rule: :text_eq merges values whose text extraction equals `value`
        # (e.g. integer 1 and string "1" both compare as "1").
        def category(key, label:, rule:, dimension:, value: nil)
          @categories << Category.new(
            key: key,
            label: label,
            rule: rule,
            dimension: dimension,
            value: value
          )
        end
      end
    end

    class Manifest < ActiveRecord::Base
      self.table_name = "rollup_report_manifests"

      def operations
        Canonical.parse(payload) || []
      end
    end

    class Version < ActiveRecord::Base
      self.table_name = "rollup_report_versions"

      has_many :buckets, class_name: "Rollup::Report::Bucket", foreign_key: :version_id, dependent: :delete_all
      has_many :category_totals, class_name: "Rollup::Report::CategoryTotal", foreign_key: :version_id, dependent: :delete_all

      def classification_snapshot
        Canonical.parse(classification) || []
      end

      def category(key_or_label)
        needle = key_or_label.to_s
        category_totals.find { |total| total.category_key == needle || total.label == needle }
      end

      def category_value(key_or_label)
        category(key_or_label)&.value
      end

      def live_buckets
        buckets.where(state: "live").order(:id).to_a
      end

      def all_buckets
        buckets.order(:id).to_a
      end

      # Precise read against this version's published bucket set.  The exact
      # dimension shape must match; withdrawn buckets are invisible.
      def precise_bucket(time:, dimensions:)
        fingerprint = Canonical.fingerprint(dimensions)
        buckets
          .where(fingerprint: fingerprint, state: "live")
          .to_a
          .find { |bucket| Rollup::Report.same_time?(bucket.time, time) }
      end
    end

    class Bucket < ActiveRecord::Base
      self.table_name = "rollup_report_buckets"

      def dimension_hash
        Canonical.stringify(dimensions)
      end
    end

    class CategoryTotal < ActiveRecord::Base
      self.table_name = "rollup_report_category_totals"

      def member_fingerprints
        Canonical.parse(fingerprints) || []
      end
    end

    BucketData = Struct.new(:time, :dimensions, :value, :state, :origin, :fingerprint, keyword_init: true) do
      def initialize(**attributes)
        super
        self.dimensions = Rollup::Report::Canonical.stringify(dimensions)
        self.fingerprint ||= Rollup::Report::Canonical.fingerprint(dimensions)
        self.state ||= "live"
        self.origin ||= "baseline"
      end
    end

    Result = Struct.new(:version, :changes, :applied, :manifest, keyword_init: true) do
      def applied?
        applied
      end

      def already_applied?
        !applied
      end
    end

    # Creates the projection/ledger tables.  Safe to call repeatedly.
    def self.install!
      return if ActiveRecord::Base.connection.table_exists?("rollup_report_versions")

      ActiveRecord::Schema.define do
        create_table :rollup_report_manifests do |table|
          table.string :manifest_id, null: false
          table.string :name, null: false
          table.string :interval, null: false
          table.string :title
          table.text :payload, null: false
          table.string :digest
          table.datetime :accepted_at, null: false
          table.timestamps
        end
        add_index :rollup_report_manifests, [:manifest_id], unique: true, name: "uidx_rollup_report_manifests_id"
        add_index :rollup_report_manifests, [:name, :interval, :id], name: "idx_rollup_report_manifests_scope"

        create_table :rollup_report_versions do |table|
          table.integer :version_number, null: false
          table.string :name, null: false
          table.string :interval, null: false
          table.string :label
          table.string :manifest_id
          table.text :classification, null: false
          table.integer :parent_version
          table.timestamps
        end
        add_index :rollup_report_versions, [:name, :interval, :version_number], unique: true, name: "uidx_rollup_report_versions_scope"

        create_table :rollup_report_buckets do |table|
          table.integer :version_id, null: false
          table.string :name, null: false
          table.string :interval, null: false
          table.datetime :time, null: false
          table.json :dimensions, null: false
          table.float :value
          table.string :state, null: false, default: "live"
          table.string :origin, null: false, default: "baseline"
          table.string :fingerprint, null: false
          table.timestamps
        end
        add_index :rollup_report_buckets, [:version_id], name: "idx_rollup_report_buckets_version"
        add_index :rollup_report_buckets, [:version_id, :fingerprint], unique: true, name: "uidx_rollup_report_buckets_group"

        create_table :rollup_report_category_totals do |table|
          table.integer :version_id, null: false
          table.string :category_key, null: false
          table.string :label, null: false
          table.float :value
          table.integer :member_count, null: false, default: 0
          table.text :fingerprints
          table.timestamps
        end
        add_index :rollup_report_category_totals, [:version_id, :category_key], unique: true, name: "uidx_rollup_report_totals_category"
      end

      true
    end

    # Applies accepted correction manifests to a report series and projects
    # immutable per-version buckets plus approved category subtotals.
    class Publisher
      attr_reader :name, :interval, :classification

      def initialize(name:, interval: "hour", classification:)
        @name = name.to_s
        @interval = interval.to_s
        @classification = classification
        Report.install!
      end

      # Accepts one intake list.  A manifest_id is an idempotency key: the
      # same list accepted again returns the existing version and applies
      # nothing, so a batch counts once in the new report.
      def accept_manifest!(manifest_id, operations: [], title: nil)
        manifest_id = manifest_id.to_s
        existing = Manifest.find_by(manifest_id: manifest_id)
        if existing
          version = Version.find_by(name: name, interval: interval, manifest_id: manifest_id)
          return Result.new(version: version, changes: [], applied: false, manifest: existing)
        end

        normalized = Array(operations).map { |operation| normalize_operation(operation) }

        ActiveRecord::Base.transaction do
          manifest = Manifest.create!(
            manifest_id: manifest_id,
            name: name,
            interval: interval,
            title: title,
            payload: Canonical.encode(normalized),
            digest: Digest::SHA256.hexdigest(Canonical.encode(normalized)),
            accepted_at: Time.current
          )
          project_manifest!(manifest, normalized)
        end
      end

      # Re-projects one ledger manifest onto the next version.  Used by
      # accept_manifest! and by rebuild!.
      def project_manifest!(manifest, operations)
        parent = Version.where(name: name, interval: interval).order(version_number: :desc).first
        next_number = parent ? parent.version_number + 1 : 1

        working =
          if parent
            parent.buckets.order(:id).map { |bucket| data_from_record(bucket) }
          else
            source_bucket_data
          end

        changes = []
        Array(operations).each { |operation| apply_operation!(working, operation, changes) }

        version = Version.create!(
          version_number: next_number,
          name: name,
          interval: interval,
          label: manifest&.title,
          manifest_id: manifest&.manifest_id,
          classification: Canonical.encode(classification.snapshot),
          parent_version: parent&.version_number
        )

        working.each do |bucket|
          Bucket.create!(
            version_id: version.id,
            name: name,
            interval: interval,
            time: bucket.time,
            dimensions: bucket.dimensions,
            value: bucket.value,
            state: bucket.state,
            origin: bucket.origin,
            fingerprint: bucket.fingerprint
          )
        end

        publish_totals!(version, working)

        Result.new(version: version, changes: changes, applied: true, manifest: manifest)
      end

      # Recovery: discard the derived projections and replay every accepted
      # manifest from the append-only ledger against the immutable raw
      # rollups warehouse.  Returns the rebuilt current version.
      def rebuild!
        ActiveRecord::Base.transaction do
          version_ids = Version.where(name: name, interval: interval).pluck(:id)
          if version_ids.any?
            CategoryTotal.where(version_id: version_ids).delete_all
            Bucket.where(version_id: version_ids).delete_all
            Version.where(id: version_ids).delete_all
          end

          Manifest
            .where(name: name, interval: interval)
            .order(:id)
            .each { |manifest| project_manifest!(manifest, manifest.operations) }
        end

        current_version
      end

      def version(number)
        Version.find_by!(name: name, interval: interval, version_number: number)
      end

      def current_version
        Version.where(name: name, interval: interval).order(version_number: :desc).first
      end

      def manifest_count
        Manifest.where(name: name, interval: interval).count
      end

      # Stepwise replay of every published version with its real buckets and
      # approved classification totals (JSON-friendly).
      def export_replay
        Version.where(name: name, interval: interval).order(:version_number).map do |version|
          {
            version: version.version_number,
            label: version.label,
            manifest_id: version.manifest_id,
            parent_version: version.parent_version,
            classification: version.classification_snapshot,
            buckets: version.buckets.order(:id).map do |bucket|
              {
                time: Report.normalize_time(bucket.time).utc.iso8601,
                dimensions: bucket.dimension_hash,
                value: bucket.value,
                state: bucket.state,
                origin: bucket.origin,
                fingerprint: bucket.fingerprint
              }
            end,
            totals: version.category_totals.order(:id).map do |total|
              {
                key: total.category_key,
                label: total.label,
                value: total.value,
                member_count: total.member_count,
                member_fingerprints: total.member_fingerprints
              }
            end
          }
        end
      end

      private

      def normalize_operation(operation)
        operation = Canonical.stringify(operation)
        {
          "op" => operation["op"].to_s,
          "time" => operation["time"],
          "dimensions" => Canonical.stringify(operation["dimensions"] || {}),
          "value" => operation.key?("value") ? operation["value"] : nil,
          "note" => operation["note"]
        }
      end

      def source_bucket_data
        Rollup
          .where(name: name, interval: interval)
          .order(:time, :id)
          .map do |rollup|
            BucketData.new(
              time: rollup.time,
              dimensions: rollup.dimensions || {},
              value: rollup.value,
              state: "live",
              origin: "baseline"
            )
          end
      end

      def data_from_record(record)
        BucketData.new(
          time: record.time,
          dimensions: record.dimensions || {},
          value: record.value,
          state: record.state,
          origin: record.origin,
          fingerprint: record.fingerprint
        )
      end

      def apply_operation!(working, operation, changes)
        fingerprint = Canonical.fingerprint(operation["dimensions"])
        operation_time = operation["time"]

        matches = working.select do |bucket|
          bucket.fingerprint == fingerprint &&
            Report.same_time?(bucket.time, operation_time) &&
            bucket.state == "live"
        end

        if matches.empty?
          raise Error,
                "No live published bucket matches #{operation["op"]} #{fingerprint} at #{operation_time.inspect}"
        end
        if matches.size > 1
          raise Error, "Ambiguous bucket match for #{fingerprint} at #{operation_time.inspect}"
        end

        bucket = matches.first

        case operation["op"]
        when "withdraw_bucket"
          before = { state: bucket.state, value: bucket.value }
          bucket.state = "withdrawn"
          changes << {
            op: :withdraw_bucket,
            time: bucket.time,
            fingerprint: fingerprint,
            dimensions: operation["dimensions"],
            before: before,
            after: { state: bucket.state, value: bucket.value },
            note: operation["note"]
          }
        when "set_bucket_value"
          before = { state: bucket.state, value: bucket.value }
          bucket.value = operation["value"]
          bucket.origin = "correction"
          changes << {
            op: :set_bucket_value,
            time: bucket.time,
            fingerprint: fingerprint,
            dimensions: operation["dimensions"],
            before: before,
            after: { state: bucket.state, value: bucket.value },
            note: operation["note"]
          }
        else
          raise Error, "Unknown correction operation: #{operation["op"].inspect}"
        end
      end

      def publish_totals!(version, buckets)
        live_buckets = buckets.select { |bucket| bucket.state == "live" }

        classification.categories.each do |category|
          members = live_buckets.select { |bucket| category.matches?(bucket.dimensions) }
          # A category with no surviving buckets disappears from the new report.
          next if members.empty?

          numeric_values = members.map(&:value).compact
          # Present buckets with no numeric value publish a nil subtotal
          # (distinct from zero, which would mean a measured count of 0).
          total = numeric_values.empty? ? nil : numeric_values.sum

          CategoryTotal.create!(
            version_id: version.id,
            category_key: category.key,
            label: category.label,
            value: total,
            member_count: members.size,
            fingerprints: Canonical.encode(members.map(&:fingerprint))
          )
        end
      end
    end
  end
end
