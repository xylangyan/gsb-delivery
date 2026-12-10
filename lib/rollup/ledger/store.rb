class Rollup
  module Ledger
    class MemoryStore
      attr_reader :receipts, :tickets, :revocations, :publications, :buckets, :bucket_writes

      def initialize
        @receipts = {}
        @receipt_signatures = {}
        @tickets = {}
        @revocations = {}
        @publications = []
        @buckets = {}
        @bucket_writes = []
        @tx_depth = 0
        @snapshot = nil
      end

      def transaction
        if @tx_depth.zero?
          @snapshot = Marshal.dump({
            receipts: @receipts, receipt_signatures: @receipt_signatures,
            tickets: @tickets, revocations: @revocations,
            publications: @publications, buckets: @buckets,
            bucket_writes: @bucket_writes
          })
        end
        @tx_depth += 1
        begin
          yield
        rescue StandardError
          restore_snapshot if @tx_depth == 1
          raise
        ensure
          @tx_depth -= 1
        end
      end

      def find_receipt(id)
        @receipts[id.to_s]
      end

      def receipt_by_signature(signature)
        return nil if signature.nil?
        @receipt_signatures[signature] && @receipts[@receipt_signatures[signature]]
      end

      def upsert_receipt(receipt)
        @receipts[receipt.id] = receipt
        @receipt_signatures[receipt.signature] = receipt.id if receipt.signature
        receipt
      end

      def all_receipts(zone = nil)
        values = @receipts.values
        zone ? values.select { |r| r.zone == zone.to_s } : values
      end

      def find_ticket(id)
        @tickets[id.to_s]
      end

      def upsert_ticket(ticket)
        @tickets[ticket.id] = ticket
        ticket
      end

      def all_tickets(zone = nil)
        values = @tickets.values
        zone ? values.select { |t| t.zone == zone.to_s } : values
      end

      def tickets_for_date(zone, date)
        d = Support.coerce_date(date)
        all_tickets(zone).select { |t| t.date == d }
      end

      def add_revocation(revocation)
        @revocations[revocation.id] = revocation
        revocation
      end

      def all_revocations(zone = nil)
        values = @revocations.values
        zone ? values.select { |r| r.zone == zone.to_s } : values
      end

      def append_publication(publication)
        @publications << publication
        publication
      end

      def publications_for(zone, date)
        d = Support.coerce_date(date)
        @publications.select { |p| p.zone == zone.to_s && p.date == d }
                     .sort_by(&:version)
      end

      def latest_publication(zone, date)
        publications_for(zone, date).last
      end

      def save_bucket(bucket)
        key = bucket_key(bucket.zone, bucket.date)
        @buckets[key] = bucket
        @bucket_writes << {zone: bucket.zone, date: bucket.date.iso8601,
                           fingerprint: bucket.fingerprint, at: Time.now.utc.iso8601}
        bucket
      end

      def bucket(zone, date)
        @buckets[bucket_key(zone, date)]
      end

      def written_dates(zone = nil)
        writes = @bucket_writes
        writes = writes.select { |w| w[:zone] == zone.to_s } if zone
        writes.map { |w| Support.coerce_date(w[:date]) }.uniq
      end

      def write_count_for(date, zone = nil)
        d = Support.coerce_date(date).iso8601
        @bucket_writes.count { |w| w[:date] == d && (zone.nil? || w[:zone] == zone.to_s) }
      end

      def storage_summary
        {
          receipts: @receipts.size, tickets: @tickets.size,
          revocations: @revocations.size, publications: @publications.size,
          buckets: @buckets.size
        }
      end

      private

      def bucket_key(zone, date)
        "#{zone}:#{Support.coerce_date(date).iso8601}"
      end

      def restore_snapshot
        data = Marshal.load(@snapshot)
        @receipts = data[:receipts]
        @receipt_signatures = data[:receipt_signatures]
        @tickets = data[:tickets]
        @revocations = data[:revocations]
        @publications = data[:publications]
        @buckets = data[:buckets]
        @bucket_writes = data[:bucket_writes]
        @snapshot = nil
      end
    end

    class MemoryRollupMirror
      def initialize
        @rows = {}
        @writes = []
        @snapshot = nil
        @depth = 0
      end

      def transaction
        if @depth.zero?
          @snapshot = Marshal.dump({rows: @rows, writes: @writes})
        end
        @depth += 1
        begin
          yield
        rescue StandardError
          restore if @depth == 1
          raise
        ensure
          @depth -= 1
        end
      end

      def write(name, date, value, state: nil)
        d = Support.coerce_date(date)
        @rows[[name, d.iso8601]] = {value: value, state: state}
        @writes << {name: name, date: d.iso8601, value: value, state: state}
      end

      def read(name, date)
        @rows[[name, Support.coerce_date(date).iso8601]]
      end

      def value(name, date)
        read(name, date)&.fetch(:value, nil)
      end

      def rows(name = nil)
        if name
          @rows.select { |(n, _), _| n == name }
        else
          @rows
        end
      end

      def writes_for(date, name = nil)
        d = Support.coerce_date(date).iso8601
        @writes.select { |w| w[:date] == d && (name.nil? || w[:name] == name) }
      end

      private

      def restore
        data = Marshal.load(@snapshot)
        @rows = data[:rows]
        @writes = data[:writes]
        @snapshot = nil
      end
    end

    class DayBucket
      attr_reader :zone, :date, :latest_version, :state, :value, :range_min, :range_max,
                  :fingerprint, :updated_at

      def initialize(zone:, date:, latest_version:, state:, fingerprint:,
                     value: nil, range_min: nil, range_max: nil, updated_at: nil)
        @zone = zone.to_s
        @date = Support.coerce_date(date)
        @latest_version = latest_version
        @state = States.normalize(state)
        @value = Support.normalize_amount(value)
        @range_min = range_min
        @range_max = range_max
        @fingerprint = fingerprint
        @updated_at = updated_at || Time.now.utc
      end

      def self.from_report(report, latest_version)
        new(
          zone: report.zone, date: report.date, latest_version: latest_version,
          state: report.state, fingerprint: report.fingerprint, value: report.value,
          range_min: report.range_min, range_max: report.range_max
        )
      end

      def to_h
        {
          zone: @zone, date: @date.iso8601, latest_version: @latest_version, state: @state,
          value: @value, range_min: @range_min, range_max: @range_max,
          fingerprint: @fingerprint, updated_at: @updated_at.utc.iso8601
        }
      end
    end
  end
end
