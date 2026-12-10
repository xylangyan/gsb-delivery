require "set"

class Rollup
  module Ledger
    class AuditReport
      attr_reader :date, :checks, :discrepancies, :storage_summary, :generated_at

      def initialize(date: nil, checks: [], discrepancies: [], storage_summary: {}, generated_at: nil)
        @date = date ? Support.coerce_date(date) : nil
        @checks = checks
        @discrepancies = discrepancies
        @storage_summary = storage_summary
        @generated_at = generated_at || Time.now.utc
      end

      def ok?
        @discrepancies.empty?
      end

      def to_h
        {
          date: @date&.iso8601, ok: ok?, checks: @checks,
          discrepancies: @discrepancies, storage_summary: @storage_summary,
          generated_at: @generated_at.utc.iso8601
        }
      end

      def as_json(*)
        Support.canonical_hash(to_h)
      end
    end

    class Auditor
      def initialize(ledger)
        @ledger = ledger
        @zone = ledger.zone
        @store = ledger.store
        @mirror = ledger.mirror
      end

      def run(date = nil)
        checks = []
        discrepancies = []
        dates = audit_dates(date)

        check_signatures(checks, discrepancies, dates)
        dates.each { |d| audit_day(d, checks, discrepancies) }

        summary =
          if @store.respond_to?(:storage_summary)
            @store.storage_summary
          else
            {}
          end

        AuditReport.new(date: date, checks: checks, discrepancies: discrepancies,
                        storage_summary: summary)
      end

      private

      def audit_dates(date)
        return [Support.coerce_date(date)] if date
        dates = Set.new
        @store.publications.each { |p| dates << p.date if p.zone == @zone } if @store.respond_to?(:publications)
        if @store.respond_to?(:buckets)
          @store.buckets.each_value { |b| dates << b.date if b.zone == @zone }
        end
        dates.to_a.sort
      end

      def check_signatures(checks, discrepancies, dates)
        receipts = @store.all_receipts(@zone)
        scoped = dates ? receipts.select { |r| dates.any? { |d| r.intersects_day?(d) } } : receipts
        bad = scoped.reject { |r| r.signature.nil? || r.valid_signature? }
        checks << {name: "signed_receipts", ok: bad.empty?,
                   detail: "verified #{scoped.size - bad.size}/#{scoped.size} receipts"}
        bad.each do |r|
          discrepancies << {kind: :invalid_signature, receipt_id: r.id,
                            message: "Receipt #{r.id} failed signature verification"}
        end
      end

      def audit_day(date, checks, discrepancies)
        report = @ledger.report(date)
        latest = @store.latest_publication(@zone, date)
        bucket = @store.bucket(@zone, date)

        if latest
          bucket_ok = bucket && bucket.fingerprint == latest.fingerprint &&
                      bucket.latest_version == latest.version
          checks << {name: "day_bucket_matches_publication", date: date.iso8601, ok: !!bucket_ok,
                     detail: {publication_version: latest.version,
                              bucket_version: bucket&.latest_version}}
          unless bucket_ok
            discrepancies << {
              kind: :storage_mismatch, date: date.iso8601,
              message: "Day bucket for #{date.iso8601} does not match latest published version #{latest.version}"
            }
          end

          mirror_ok, mirror_detail = check_mirror(date, latest)
          checks << {name: "physical_day_bucket", date: date.iso8601, ok: mirror_ok, detail: mirror_detail}
          unless mirror_ok
            discrepancies << {kind: :storage_mismatch, date: date.iso8601,
                              message: "Physical rollup bucket for #{date.iso8601} disagrees with published ledger"}
          end
        end

        report.conflicts.each do |conflict|
          discrepancies << {
            kind: conflict.kind, date: date.iso8601, message: conflict.message,
            details: conflict.details
          }
        end
        checks << {name: "reconciliation_explainable", date: date.iso8601,
                   ok: !report.conflict?, state: report.state,
                   detail: report.to_h.slice(:state, :value, :feasible_range, :source_ids)}
      end

      def check_mirror(date, publication)
        return [true, "no rollup mirror configured"] unless @mirror
        current = @mirror.value(@ledger.series_name, date)
        case publication.state
        when States::CONFIRMED, States::ZERO
          expected = publication.value
          ok = current == expected
          [ok, {expected: expected, actual: current}]
        when States::EMPTY, States::EXPLICIT_NULL
          ok = current.nil?
          [ok, {expected: nil, actual: current, note: "stale amount must be cleared"}]
        when States::PENDING, States::CONFLICT
          [true, {state: publication.state, note: "last definitive physical value preserved", actual: current}]
        else
          [true, {}]
        end
      end
    end
  end
end
