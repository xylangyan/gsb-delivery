class Rollup
  module Ledger
    class NullMirror
      def write(*_args, **_opts); end

      def read(*_args); nil; end

      def value(*_args); nil; end

      def transaction
        yield
      end
    end

    PublishOutcome = Struct.new(:report, :publication, :published, :skipped, keyword_init: true) do
      def published?
        published
      end

      def skipped?
        skipped
      end
    end

    PublishBatch = Struct.new(:dates, :outcomes, :receipt, keyword_init: true) do
      def published_outcomes
        outcomes.select(&:published)
      end

      def skipped_outcomes
        outcomes.select(&:skipped)
      end

      def publications
        outcomes.map(&:publication).compact
      end

      def all_published?
        outcomes.all? { |o| o.published || o.skipped }
      end
    end

    class DailyLedger
      attr_reader :zone, :series_name, :store, :mirror, :assume_non_negative,
                  :signing_secret, :clock

      def initialize(zone: "inventory", series_name: "inventory_daily", store: nil,
                     mirror: nil, assume_non_negative: true, signing_secret: nil, clock: nil)
        @zone = zone.to_s
        @series_name = series_name.to_s
        @store = store || MemoryStore.new
        @mirror = mirror || NullMirror.new
        @assume_non_negative = assume_non_negative
        @signing_secret = signing_secret
        @clock = clock || (-> { Time.now.utc })
      end

      class << self
        def setup!(store: nil)
          if store.is_a?(ActiveRecordStore::Store) || (defined?(ActiveRecord::Base) && store.nil?)
            ActiveRecordStore::Schema.create!
          end
          true
        rescue NameError
          false
        end
      end

      # ---- evidence ingestion -------------------------------------------------

      def submit_receipt(receipt)
        receipt = Receipt.build(receipt) unless receipt.is_a?(Receipt)
        receipt.verify!(@signing_secret) if receipt.signature
        if receipt.signature
          existing_by_signature = @store.receipt_by_signature(receipt.signature)
          return existing_by_signature if existing_by_signature
        end
        existing_by_id = @store.find_receipt(receipt.id)
        if existing_by_id
          if receipt.signature.nil? || existing_by_id.signature.nil? ||
             existing_by_id.signature == receipt.signature
            return existing_by_id
          end
          raise DuplicateReceipt, "Receipt id #{receipt.id} was already submitted with a different signature"
        end
        @store.upsert_receipt(receipt)
        receipt
      end
      alias ingest_receipt submit_receipt
      alias add_receipt submit_receipt
      alias submit_signed_receipt submit_receipt

      def submit_ticket(ticket)
        ticket = Ticket.from_hash(ticket) unless ticket.is_a?(Ticket)
        existing = @store.find_ticket(ticket.id)
        return existing if existing && existing.amount == ticket.amount &&
                            existing.occurred_at == ticket.occurred_at
        @store.upsert_ticket(ticket)
        ticket
      end
      alias add_ticket submit_ticket
      alias register_ticket submit_ticket
      alias submit_real_ticket submit_ticket

      def revoke(ticket_ids, reason: "revoked by signed notice", id: nil, receipt_ids: [])
        ids = Array(ticket_ids).map(&:to_s)
        receipt_id_list = Array(receipt_ids).map(&:to_s)
        tickets = ids.map do |ticket_id|
          ticket = @store.find_ticket(ticket_id)
          raise TicketNotFound, ticket_id unless ticket
          ticket
        end
        revocation = Revocation.new(
          id: id || "REV-#{Support.fingerprint([ids, receipt_id_list, @clock.call.to_i]).slice(0, 12)}",
          ticket_ids: ids, receipt_ids: receipt_id_list, reason: reason, zone: @zone,
          issued_at: @clock.call
        )
        @store.add_revocation(revocation)
        tickets.each do |ticket|
          ticket.revoke!(revocation.id)
          @store.upsert_ticket(ticket)
        end
        receipt_id_list.each do |receipt_id|
          receipt = @store.find_receipt(receipt_id)
          receipt&.revoke!(revocation.id)
          @store.upsert_receipt(receipt) if receipt
        end
        revocation
      end
      alias revoke_tickets revoke
      alias cancel_tickets revoke
      alias revoke_named_tickets revoke

      # Withdraw a time-slice receipt and cancel exactly the real tickets it names.
      def revoke_receipt(receipt_id, reason: "time-slice receipt revoked", cancel_named_tickets: true)
        receipt = @store.find_receipt(receipt_id)
        raise ReceiptNotFound, receipt_id unless receipt
        ticket_ids = cancel_named_tickets ? receipt.ticket_ids.select { |tid| @store.find_ticket(tid) } : []
        revoke(ticket_ids, reason: reason, receipt_ids: [receipt_id])
      end
      alias withdraw_receipt revoke_receipt
      alias revoke_slice revoke_receipt

      # ---- reconciliation -----------------------------------------------------

      def reconcile(date)
        solve = Solver.solve(date, receipts: @store.all_receipts(@zone),
                            tickets: @store.all_tickets(@zone),
                            assume_non_negative: @assume_non_negative)
        build_report(solve)
      end
      alias assess reconcile
      alias current_report reconcile

      def report(date)
        reconcile(date)
      end
      alias day_report report
      alias daily_report report

      def reconcile_range(start_date, end_date)
        dates = (Support.coerce_date(start_date)..Support.coerce_date(end_date)).to_a
        solves = Solver.solve_days(dates, receipts: @store.all_receipts(@zone),
                                   tickets: @store.all_tickets(@zone),
                                   assume_non_negative: @assume_non_negative)
        dates.map { |d| build_report(solves[d]) }
      end

      # ---- publication --------------------------------------------------------

      def recalculate(date)
        batch = publish_dates!([date])
        batch.outcomes.first.report
      end
      alias recompute recalculate
      alias recalc_day recalculate
      alias roll_day recalculate

      def publish(date)
        publish_dates!([date]).outcomes.first.publication
      end
      alias publish_day publish

      # Ingest a cross-day correction (or any receipt) and atomically publish every
      # UTC day segment its coverages actually prove. Unrelated dates are untouched.
      def correct(correction)
        receipt = submit_receipt(correction)
        dates = receipt.dates
        batch = publish_dates!(dates, receipt: receipt)
        batch
      end
      alias apply_correction correct
      alias submit_correction correct
      alias post_correction correct

      def publish_dates!(dates, receipt: nil)
        day_dates = Array(dates).map { |d| Support.coerce_date(d) }.uniq.sort
        solves = Solver.solve_days(
          day_dates,
          receipts: @store.all_receipts(@zone),
          tickets: @store.all_tickets(@zone),
          assume_non_negative: @assume_non_negative
        )
        reports = day_dates.map { |d| build_report(solves[d]) }
        outcomes = nil
        in_transaction do
          outcomes = reports.map { |report| commit_report!(report) }
        end
        PublishBatch.new(dates: day_dates, outcomes: outcomes, receipt: receipt)
      end
      alias publish_range! publish_dates!
      alias commit_days! publish_dates!

      def publications(date)
        @store.publications_for(@zone, date)
      end

      def latest_publication(date)
        @store.latest_publication(@zone, date)
      end

      # Reopen an already published day account and rebuild it from the original
      # signed receipts still held in storage (never from the cached amount).
      def reopen(date)
        DayAccount.new(self, date)
      end
      alias open_day reopen
      alias reopen_day reopen

      def audit(date = nil)
        Auditor.new(self).run(date)
      end

      def reports_for_range(start_date, end_date)
        reconcile_range(start_date, end_date)
      end

      def values_for_range(start_date, end_date)
        reports_for_range(start_date, end_date).each_with_object({}) do |report, hash|
          hash[report.date] = report.state == States::CONFIRMED || report.state == States::ZERO ? report.value : nil
        end
      end

      # ---- internals ----------------------------------------------------------

      def build_report(solve)
        state, value = classify(solve)
        fingerprint = report_fingerprint(solve, state, value)
        DayReport.new(
          zone: @zone, date: solve.date, state: state, value: value,
          count: solve.count_unique? ? solve.count : nil,
          range_min: solve.amount_min, range_max: solve.amount_max,
          covered_windows: solve.covered_windows,
          uncovered_windows: solve.uncovered_windows,
          sources: solve.source_entries,
          source_ids: solve.source_entries.map { |s| s[:id] },
          ticket_ids: solve.active_tickets.map(&:id),
          revoked_ticket_ids: solve.all_tickets.reject(&:active?).map(&:id),
          conflicts: solve.conflicts,
          fingerprint: fingerprint,
          generated_at: @clock.call,
          latest_publication: @store.latest_publication(@zone, solve.date),
          evidence_count: solve.source_entries.size + solve.all_tickets.size,
          receipt_count: solve.receipts.size
        )
      end

      def classify(solve)
        if solve.conflicts.any?
          return [States::CONFLICT, nil]
        end
        if solve.full_day_null
          return [States::EXPLICIT_NULL, nil]
        end
        evidence_present = solve.receipts.any? || solve.all_tickets.any?
        unless evidence_present
          return [States::EMPTY, nil]
        end
        unless solve.coverage_complete
          return [States::PENDING, solve.amount_unique? ? solve.value : nil]
        end
        if solve.amount_unique?
          return [solve.value == 0 ? States::ZERO : States::CONFIRMED, solve.value]
        end
        [States::PENDING, nil]
      end

      def report_fingerprint(solve, state, value)
        Support.fingerprint({
          zone: @zone,
          date: solve.date.iso8601,
          state: state.to_s,
          value: value,
          count: solve.count_unique? ? solve.count : nil,
          range_min: solve.amount_min,
          range_max: solve.amount_max,
          sources: solve.source_entries.map { |s| [s[:id], s[:signature], s[:fingerprint]] }.sort,
          tickets: solve.all_tickets.map { |t| [t.id, amount_key(t.amount), t.revoked] }.sort,
          covered: solve.covered_windows.map(&:to_h).map { |w| [w[:start], w[:end]] }.sort,
          uncovered: solve.uncovered_windows.map(&:to_h).map { |w| [w[:start], w[:end]] }.sort,
          conflicts: solve.conflicts.map(&:to_h)
        })
      end

      def commit_report!(report)
        latest = @store.latest_publication(@zone, report.date)
        if latest && latest.fingerprint == report.fingerprint
          return PublishOutcome.new(report: report, publication: latest,
                                   published: false, skipped: true)
        end
        version = latest ? latest.version + 1 : 1
        publication = Publication.from_report(report, version: version, created_at: @clock.call)
        @store.append_publication(publication)
        bucket = DayBucket.from_report(report, version)
        @store.save_bucket(bucket)
        write_mirror!(report)
        PublishOutcome.new(report: report, publication: publication,
                           published: true, skipped: false)
      end

      def write_mirror!(report)
        case report.state
        when States::CONFIRMED, States::ZERO
          @mirror.write(@series_name, report.date, report.value, state: report.state.to_s)
        when States::EMPTY, States::EXPLICIT_NULL
          @mirror.write(@series_name, report.date, nil, state: report.state.to_s)
        else
          # pending/conflict never overwrite the last definitive physical bucket
          nil
        end
      end

      def in_transaction(&block)
        if @mirror.respond_to?(:transaction) && !@mirror.is_a?(NullMirror)
          @store.transaction { @mirror.transaction(&block) }
        else
          @store.transaction(&block)
        end
      end

      def amount_key(value)
        normalized = Support.normalize_amount(value)
        normalized.is_a?(BigDecimal) ? normalized.to_s("F") : normalized.to_s
      end
    end
  end
end
