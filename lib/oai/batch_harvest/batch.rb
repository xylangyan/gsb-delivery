module OAI
  module BatchHarvest
    # An archive endpoint configuration. The same configuration surface launches
    # both day-granularity and second-granularity batches; granularity is part of
    # the immutable original constraint set.
    class ArchiveConfig
      attr_reader :id, :name, :base_url, :granularity, :from, :until_value,
                  :metadata_prefix, :set_spec, :verb

      def initialize(**options)
        @id = options.fetch(:id).to_s
        @base_url = options.fetch(:base_url)
        @name = options[:name] || @id
        @granularity = options[:granularity]
        @from = options[:from]
        @until_value = options[:until]
        @metadata_prefix = options[:metadata_prefix] || 'oai_dc'
        @set_spec = options[:set]
        @verb = options[:verb] || 'ListRecords'
      end

      # The original upper date constraint in its original form.
      def until
        @until_value
      end

      def window(**options)
        DateWindow.new(
          from: options[:from] || @from,
          until: options[:until] || @until_value,
          granularity: options[:granularity] || @granularity
        )
      end
    end

    # The business-batch handle exposed to the local client. It binds one
    # {BatchInfo} aggregate to the shared {Ledger} and {Runner}, and presents
    # the audit/recovery operations named by the harvesting workflow:
    # original constraints, addresses dispatched, pages received, confirmed
    # entries, remaining position, explicit confirmation receipts and reopen.
    class Batch
      attr_reader :ledger, :info, :runner

      def initialize(ledger, info, runner: nil, transport: nil, clock: Clock.new, **runner_options)
        @ledger = ledger
        @info = info
        @runner = runner || Runner.new(ledger: ledger, transport: transport, clock: clock, **runner_options)
      end

      # -- identity / original constraints ---------------------------------

      def id; @info.id; end
      def batch_id; @info.id; end
      def archive_id; @info.archive_id; end
      def archive_name; @info.archive_name; end
      def label; @info.label; end
      def state; @info.state; end
      def status; @info.state; end
      def base_url; @info.base_url; end
      def window; @info.window; end
      def constraints; @info.window; end
      def scope_key; @info.token_scope; end

      def completed?; @info.completed?; end
      def failed?; @info.failed?; end
      def interrupted?; @info.interrupted?; end
      def running?; @info.running?; end

      # -- recorded evidence ------------------------------------------------

      def dispatches; @ledger.dispatches(@info.id); end
      def dispatch_records; dispatches; end
      def addresses; dispatches.map(&:address); end
      def original_address; dispatches.first&.address; end
      def latest_address; dispatches.last&.address; end

      def failures; @ledger.failures(@info.id); end
      def retry_records; failures; end

      def pages; @ledger.pages(@info.id); end
      def page_receipts; pages; end
      def entries; @ledger.entries(@info.id); end

      def confirmations; @ledger.confirmations(@info.id); end
      def receipts; confirmations; end
      # Entries of a batch that have not yet received a real downstream receipt,
      # in physical page/position order. This is the exact set a reopened batch
      # may deliver to make up the remainder of a partially confirmed page.
      def unconfirmed_entries; @ledger.unconfirmed_entries(@info.id); end
      alias remaining_entries unconfirmed_entries
      alias remaining unconfirmed_entries

      def confirmed_entries; @ledger.confirmed_entries(@info.id); end
      def confirmed_entry_ids; @ledger.confirmed_entry_ids(@info.id); end

      def position; @ledger.cursor_for(@info.id); end
      def cursor; position; end
      def summary; @ledger.summary(@info.id); end

      # The address originally used to obtain a given page (or the first page).
      def address_for_page(page_no_or_page)
        page = page_no_or_page.is_a?(PageRecord) ? page_no_or_page : pages.find { |candidate| candidate.page_no == page_no_or_page.to_i }
        return nil unless page
        dispatch = @ledger.dispatch(page.dispatch_id) rescue nil
        dispatch&.address
      end

      # -- operations -------------------------------------------------------

      # Harvest the whole chain, delivering original entries to +sink+ as pages
      # arrive and recording every receipt the sink returns. Re-running after an
      # abort replays only unconfirmed entries from stored pages.
      def run(sink: nil)
        @runner.run(@info, sink: sink)
        self
      end

      # Reopen this same business batch and make up the remaining entries. This
      # is the explicit resume entry point; it never re-requests a page that was
      # already successfully received.
      def resume(sink: nil)
        @runner.run(@info, sink: sink)
        self
      end

      # Fetch exactly the next page (with its own retry records) without
      # delivering to a sink. Useful for stepwise clients and probes.
      def fetch_next_page(sink: nil)
        @runner.fetch_next_page(@info, sink: sink)
      end

      # Offline redelivery of the entries still lacking a receipt.
      def replay_remaining(sink)
        @runner.replay_unconfirmed(@info, sink)
        self
      end

      # Error recovery: retry the last failed address (same frozen URL/token).
      def retry_failed(sink: nil)
        @runner.retry_failed(@info, sink: sink)
        self
      end

      # Mark the client-side stop. The already recorded page and confirmations
      # remain intact; reopening resumes the remainder.
      def abort!(reason = 'client aborted')
        @info.mark_interrupted!(@ledger.clock.now)
        self
      end

      # Attach a real downstream receipt to a received original entry.
      # +entry+ may be an {EntryRecord}, an entry id, or an {Occurrence}/key.
      def confirm(entry, receipt: nil, receipt_id: nil, source: 'downstream', at: nil)
        entry_record = resolve_entry(entry)
        @ledger.confirm_entry(
          @info.id, entry_record.id,
          receipt: receipt, receipt_id: receipt_id, source: source, at: at
        )
      end

      # Convenience confirmation by OAI identifier (optionally datestamp) within
      # this batch's recorded occurrences.
      def confirm_identifier(identifier, datestamp: nil, receipt: nil, source: 'downstream')
        entry = entries.find do |candidate|
          candidate.identifier == identifier &&
            (datestamp.nil? || candidate.datestamp.to_s == datestamp.to_s)
        end
        raise UnconfirmedEntryError, "no recorded entry for #{identifier.inspect}" unless entry
        confirm(entry, receipt: receipt, source: source)
      end

      # Persist the whole ledger snapshot to JSON (offline reopen artifact).
      def save_json(path)
        @ledger.save_json(path)
      end

      def confirmation_for(entry)
        entry_record = entry.is_a?(EntryRecord) ? entry : resolve_entry(entry)
        @ledger.confirmation_for(@info.id, entry_record.id)
      end

      private

      def resolve_entry(entry)
        return entry if entry.is_a?(EntryRecord)
        if entry.is_a?(Occurrence)
          found = @ledger.entry_by_occurrence(@info.id, entry.key)
          found ||= entries.find do |candidate|
            candidate.identifier == entry.identifier &&
              candidate.datestamp.to_s == entry.datestamp.to_s
          end
          return found if found
        end
        key = entry.to_s
        return @ledger.entry(key) if @ledger.find_entry(key)
        found = entries.find { |candidate| candidate.id == key }
        found ||= @ledger.entry_by_occurrence(@info.id, key)
        found or raise UnconfirmedEntryError, "entry not found in batch #{@info.id}: #{key.inspect}"
      end
    end
  end
end
