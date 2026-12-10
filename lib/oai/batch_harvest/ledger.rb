require 'json'
require 'set'

module OAI
  module BatchHarvest
    # The offline record book for every batch handed to the local client.
    #
    # It keeps four independent kinds of evidence:
    #   * {BatchInfo}   - the original constraints of each business batch;
    #   * {DispatchRecord} - every query handed to the transport (initial,
    #     continuation and each retry as its own immutable row/record);
    #   * {PageRecord}  - every page really obtained, with its entries and the
    #     token exactly as returned;
    #   * {FailureRecord} - every failed attempt;
    #   * {ConfirmationRecord} - downstream receipts binding a physical entry
    #     occurrence to one business batch.
    #
    # The ledger is append-only for evidence and fully JSON-serializable, so a
    # batch can be reopened in a new process from real offline receipts. All
    # query helpers derive position from the recorded rows; nothing is judged
    # from page literals alone.
    class Ledger
      def initialize(clock: Clock.new)
        @clock = clock
        @mutex = Mutex.new
        @batches = {}
        @dispatches = []
        @failures = []
        @pages = []
        @confirmations = []
        @entry_index = {}
      end

      attr_reader :clock

      # -- batches ---------------------------------------------------------

      def add_batch(info)
        synchronize do
          raise Error, "batch already registered: #{info.id}" if @batches.key?(info.id)
          @batches[info.id] = info
        end
        info
      end

      def register_batch(attrs)
        info = attrs.is_a?(BatchInfo) ? attrs : BatchInfo.new(attrs)
        add_batch(info)
      end

      def batch(batch_id)
        @batches[batch_id.to_s] or raise UnknownBatchError, "unknown batch: #{batch_id.inspect}"
      end

      def find_batch(batch_id)
        @batches[batch_id.to_s]
      end

      def batches
        @batches.values
      end

      def batch_ids
        @batches.keys
      end

      # -- dispatches ------------------------------------------------------

      def add_dispatch(attrs)
        record = attrs.is_a?(DispatchRecord) ? attrs : DispatchRecord.new(
          id: Clock.id('dsp'),
          dispatched_at: @clock.iso8601,
          **attrs
        )
        synchronize { @dispatches << record }
        record
      end

      def dispatches(batch_id = nil)
        rows = batch_id.nil? ? @dispatches : @dispatches.select { |row| row.batch_id == batch_id.to_s }
        rows.sort_by { |row| [row.sequence, row.id] }
      end

      def dispatch(dispatch_id)
        @dispatches.find { |row| row.id == dispatch_id } or
          raise Error, "unknown dispatch: #{dispatch_id.inspect}"
      end

      def latest_dispatch(batch_id)
        dispatches(batch_id).last
      end

      def mark_dispatch_succeeded(dispatch_id, page_id)
        dispatch(dispatch_id).succeeded!(page_id)
      end

      def mark_dispatch_failed(dispatch_id)
        dispatch(dispatch_id).failed!
      end

      # -- failures / retries ----------------------------------------------

      def add_failure(attrs)
        record = attrs.is_a?(FailureRecord) ? attrs : FailureRecord.new(
          id: Clock.id('flr'),
          occurred_at: @clock.iso8601,
          **attrs
        )
        synchronize { @failures << record }
        record
      end

      def failures(batch_id = nil)
        rows = batch_id.nil? ? @failures : @failures.select { |row| row.batch_id == batch_id.to_s }
        rows.sort_by { |row| [row.sequence, row.occurred_at.to_s, row.id] }
      end

      def failure_count(batch_id)
        failures(batch_id).length
      end

      # -- pages and entries -----------------------------------------------

      def add_page(page)
        synchronize do
          @pages << page
          page.entries.each { |entry| @entry_index[entry.id] = entry }
        end
        page
      end

      def pages(batch_id = nil)
        rows = batch_id.nil? ? @pages : @pages.select { |page| page.batch_id == batch_id.to_s }
        rows.sort_by(&:page_no)
      end

      def page(page_id)
        @pages.find { |row| row.id == page_id } or raise Error, "unknown page: #{page_id.inspect}"
      end

      def latest_page(batch_id)
        pages(batch_id).last
      end

      def entries(batch_id = nil)
        rows = batch_id.nil? ? @entry_index.values : @entry_index.values.select { |entry| entry.batch_id == batch_id.to_s }
        rows.sort_by { |entry| [page_no_of(entry.page_id), entry.position, entry.id] }
      end

      def entry(entry_id)
        @entry_index[entry_id] or raise Error, "unknown entry: #{entry_id.inspect}"
      end

      def find_entry(entry_id)
        @entry_index[entry_id.to_s]
      end

      def entry_by_occurrence(batch_id, occurrence_key)
        entries(batch_id).find { |entry| entry.occurrence(batch(batch_id).archive_id).key == occurrence_key }
      end

      # -- confirmations ----------------------------------------------------

      def add_confirmation(confirmation)
        synchronize do
          existing = @confirmations.find do |row|
            row.batch_id == confirmation.batch_id && row.entry_id == confirmation.entry_id
          end
          return existing if existing
          @confirmations << confirmation
        end
        confirmation
      end

      # Record a downstream receipt for a received original entry. The receipt
      # is bound to both the entry's physical occurrence and the business batch.
      def confirm_entry(batch_id, entry_id, receipt: nil, receipt_id: nil, source: 'downstream', at: nil)
        entry = entry(entry_id)
        raise Error, "entry #{entry_id} does not belong to batch #{batch_id}" unless entry.batch_id == batch_id.to_s
        info = batch(batch_id)
        confirmation = ConfirmationRecord.new(
          id: Clock.id('cnf'),
          batch_id: batch_id,
          entry_id: entry.id,
          occurrence: entry.occurrence(info.archive_id),
          receipt: receipt,
          receipt_id: receipt_id,
          source: source,
          confirmed_at: at || @clock.iso8601
        )
        add_confirmation(confirmation)
      end

      def confirmations(batch_id = nil)
        rows = batch_id.nil? ? @confirmations : @confirmations.select { |row| row.batch_id == batch_id.to_s }
        rows.sort_by { |row| [row.confirmed_at.to_s, row.id] }
      end

      def confirmation_for(batch_id, entry_id)
        @confirmations.find { |row| row.batch_id == batch_id.to_s && row.entry_id == entry_id }
      end

      def confirmed_entry_ids(batch_id)
        @confirmations.select { |row| row.batch_id == batch_id.to_s }.map(&:entry_id).to_set
      end

      # Entries of a batch that have not yet received a real downstream receipt,
      # in physical page/position order. This is the exact set a reopened batch
      # may deliver to make up the remainder of a partially confirmed page.
      def unconfirmed_entries(batch_id)
        confirmed = confirmed_entry_ids(batch_id)
        entries(batch_id).reject { |entry| confirmed.include?(entry.id) }
      end

      def confirmed_entries(batch_id)
        confirmed = confirmed_entry_ids(batch_id)
        entries(batch_id).select { |entry| confirmed.include?(entry.id) }
      end

      # -- position projection ----------------------------------------------

      def cursor_for(batch_id)
        info = batch(batch_id)
        batch_pages = pages(batch_id)
        last_page = batch_pages.last
        last_dispatch = latest_dispatch(batch_id)
        failed_dispatch = dispatches(batch_id).reverse.find { |row| row.status == 'failed' }

        pending_retry = !failed_dispatch.nil? &&
                        (last_dispatch.nil? || last_dispatch.id == failed_dispatch.id) &&
                        failed_dispatch.attempt < info.max_attempts

        completed = info.completed? || (last_page && last_page.last_page? && last_dispatch&.status == 'succeeded')

        Cursor.new(
          batch_id: batch_id,
          page_count: batch_pages.length,
          last_page_no: last_page&.page_no,
          last_token: last_page&.token,
          last_token_attributes: last_page&.token_attributes || {},
          completed: completed,
          failed_dispatch_id: failed_dispatch&.id,
          pending_retry: pending_retry
        )
      end

      alias position_for cursor_for

      # Human/audit-ready view of everything recoverable offline for one
      # archive batch: original constraints, addresses sent, confirmed entries
      # and the position still to fetch.
      def summary(batch_id)
        info = batch(batch_id)
        batch_dispatches = dispatches(batch_id)
        batch_pages = pages(batch_id)
        batch_confirmations = confirmations(batch_id)
        cursor = cursor_for(batch_id)
        {
          batch_id: info.id,
          archive_id: info.archive_id,
          archive_name: info.archive_name,
          label: info.label,
          state: info.state,
          constraints: {
            base_url: info.base_url,
            verb: info.verb,
            metadata_prefix: info.metadata_prefix,
            set: info.set_spec,
            granularity: info.window.granularity.to_s,
            from: info.window.from_wire,
            until: info.window.until_wire,
            fingerprint: info.window.fingerprint,
            token_scope: info.token_scope
          },
          dispatches: batch_dispatches.map { |row| { sequence: row.sequence, kind: row.kind, attempt: row.attempt, address: row.address, status: row.status, logical_key: row.logical_key } },
          failures: failures(batch_id).map { |row| { attempt: row.attempt, address: row.address, error_class: row.error_class, message: row.message, occurred_at: row.occurred_at } },
          pages: batch_pages.map { |page| { page_no: page.page_no, entries: page.entry_count, token: page.token, token_attributes: page.token_attributes, received_at: page.received_at, last_page: page.last_page?, empty_with_continuation: page.empty_with_continuation? } },
          confirmed: batch_confirmations.map { |row| { entry_id: row.entry_id, identifier: row.occurrence.identifier, datestamp: row.occurrence.datestamp, batch_id: row.batch_id, receipt_id: row.receipt_id, source: row.source, confirmed_at: row.confirmed_at } },
          confirmed_entry_count: batch_confirmations.length,
          unconfirmed_entry_count: unconfirmed_entries(batch_id).length,
          position: cursor.to_h.transform_keys(&:to_sym)
        }
      end

      # -- serialization / reopening ---------------------------------------

      def to_h
        {
          'format' => 'oai-batch-harvest-ledger',
          'version' => 1,
          'exported_at' => @clock.iso8601,
          'batches' => @batches.values.map(&:to_h),
          'dispatches' => @dispatches.map(&:to_h),
          'failures' => @failures.map(&:to_h),
          'pages' => @pages.map(&:to_h),
          'confirmations' => @confirmations.map(&:to_h)
        }
      end

      def to_json(*args)
        JSON.generate(to_h, *args)
      end

      def save_json(path)
        File.write(path, JSON.pretty_generate(to_h))
        path
      end

      def self.from_h(h, clock: Clock.new)
        h = Hash(h)
        ledger = new(clock: clock)
        h.fetch('batches', []).each { |row| ledger.add_batch(BatchInfo.from_h(row)) }
        h.fetch('dispatches', []).each { |row| ledger.add_dispatch(DispatchRecord.from_h(row)) }
        h.fetch('failures', []).each { |row| ledger.add_failure(FailureRecord.from_h(row)) }
        h.fetch('pages', []).each { |row| ledger.add_page(PageRecord.from_h(row)) }
        h.fetch('confirmations', []).each { |row| ledger.add_confirmation(ConfirmationRecord.from_h(row)) }
        ledger
      end

      def self.load_json(path, clock: Clock.new)
        from_h(JSON.parse(File.read(path)), clock: clock)
      end

      private

      def synchronize(&block)
        @mutex.synchronize(&block)
      end

      def page_no_of(page_id)
        page = @pages.find { |row| row.id == page_id }
        page ? page.page_no : 0
      end
    end
  end
end
