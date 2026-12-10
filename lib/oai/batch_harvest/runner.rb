module OAI
  module BatchHarvest
    # Drives segmented harvesting for one {BatchInfo} against a transport.
    #
    # Responsibilities enforced here:
    # * build each dispatch address once from frozen constraints or from the
    #   token of THIS batch's latest page;
    # * record every handoff as an independent {DispatchRecord} and every failed
    #   attempt as an independent {FailureRecord};
    # * retry a failed request by reusing the exact stored address (same dates
    #   and same scoped token) as a new dispatch record;
    # * store every really obtained page with all its entries before delivering
    #   anything downstream;
    # * on reopen, first redeliver only entries without a real receipt from
    #   stored pages (no re-fetch of successful pages), then continue the cursor;
    # * never let one batch's failure touch another batch's records.
    class Runner
      TERMINAL = :terminal_failure
      COMPLETE = :complete

      attr_reader :ledger, :transport, :clock, :max_attempts, :retry_delay, :sleeper

      def initialize(ledger:, transport:, clock: Clock.new, max_attempts: 3,
                     retry_delay: 0, sleeper: nil)
        @ledger = ledger
        @transport = Transport.wrap(transport)
        @clock = clock
        @max_attempts = max_attempts
        @retry_delay = retry_delay
        @sleeper = sleeper || ->(seconds) { sleep(seconds) if seconds.to_f > 0 }
      end

      # Run (or resume) a batch to completion, terminal failure, or an abort
      # raised by the sink. Safe to call again after interruption: confirmed
      # entries are skipped and successful pages are never fetched again.
      def run(batch, sink: nil, force_retry: false)
        info = resolve(batch)
        info.mark_running!(@clock.now) unless info.completed?

        if sink
          replay_unconfirmed(info, sink)
        end

        loop do
          page = fetch_next_page(info, sink: sink, force_retry: force_retry)
          break if page.nil?
          break if page.last_page?
        end

        unless info.failed? || info.interrupted?
          info.mark_completed!(@clock.now)
        end
        info
      rescue AbortHarvest
        info.mark_interrupted!(@clock.now)
        info
      end

      # Fetch exactly one logical page (including any automatic retry attempts of
      # that page). Returns the stored {PageRecord}, or nil when the chain is
      # already complete / terminally failed.
      def fetch_next_page(batch, sink: nil, force_retry: false)
        info = resolve(batch)
        loop do
          plan = plan_next(info, force_retry: force_retry)
          return nil if plan.nil? || plan == COMPLETE
          if plan == TERMINAL
            failure = ledger.failures(info.id).last
            info.mark_failed!(@clock.now, failure&.message || 'max attempts exhausted')
            return nil
          end

          dispatch = ledger.add_dispatch(plan)
          outcome = attempt_once(info, dispatch)

          if outcome[:page]
            deliver_page(info, outcome[:page], sink) if sink
            return outcome[:page]
          end

          if outcome[:terminal]
            info.mark_failed!(@clock.now, outcome[:error]&.message || 'max attempts exhausted')
            return nil
          end

          # Retryable failure: pause (tests inject a no-op sleeper) and let the
          # next loop iteration plan the independent retry dispatch.
          @sleeper.call(@retry_delay)
        end
      rescue AbortHarvest
        info.mark_interrupted!(@clock.now)
        nil
      end

      # Offline make-up delivery: hand every not-yet-confirmed entry of already
      # received pages to +sink+ in physical order. Performs no transport calls.
      def replay_unconfirmed(batch, sink)
        info = resolve(batch)
        ledger.unconfirmed_entries(info.id).each do |entry|
          page = ledger.page(entry.page_id)
          receipt = sink.receive(entry, page)
          record_receipt(info, entry, receipt, sink)
        end
        true
      end

      # Explicit error recovery after the operator fixed the transport: retry
      # the last failed address even if the automatic attempt budget is spent.
      def retry_failed(batch, sink: nil)
        run(batch, sink: sink, force_retry: true)
      end

      # -- planning ---------------------------------------------------------

      # Returns a dispatch attribute hash, COMPLETE, or TERMINAL.
      def plan_next(info, force_retry: false)
        dispatches = ledger.dispatches(info.id)
        last = dispatches.last

        if last.nil?
          return initial_plan(info)
        end

        if last.status == 'failed'
          if force_retry || last.attempt < info.max_attempts
            return retry_plan(info, last, last.attempt + 1)
          end
          return TERMINAL
        end

        page = ledger.pages(info.id).find { |candidate| candidate.dispatch_id == last.id }
        page ||= ledger.latest_page(info.id)
        return COMPLETE if page.nil?
        return COMPLETE if page.last_page?

        continuation_plan(info, page, page.page_no + 1)
      end

      def initial_plan(info)
        params = initial_params(info)
        {
          batch_id: info.id,
          sequence: ledger.dispatches(info.id).length + 1,
          logical_key: 'page:1',
          attempt: 1,
          kind: 'initial',
          address: AddressBuilder.build(info.base_url, info.verb, params),
          params: params,
          token: nil,
          dispatched_at: @clock.iso8601
        }
      end

      # The original query parameters for the first request: the frozen date
      # window plus the metadata prefix/set that are part of the batch's
      # original constraints. Continuation requests deliberately carry only the
      # resumption token, per OAI-PMH.
      def initial_params(info)
        params = info.window.params.dup
        params['set'] = info.set_spec if info.set_spec && !info.set_spec.empty?
        params['metadataPrefix'] = info.metadata_prefix if info.metadata_prefix && !info.metadata_prefix.empty?
        params
      end

      def continuation_plan(info, page, next_page_no)
        params = { 'resumptionToken' => page.token }
        {
          batch_id: info.id,
          sequence: ledger.dispatches(info.id).length + 1,
          logical_key: "page:#{next_page_no}",
          attempt: 1,
          kind: 'continuation',
          address: AddressBuilder.build(info.base_url, info.verb, params),
          params: params,
          token: page.token,
          dispatched_at: @clock.iso8601
        }
      end

      def retry_plan(info, failed_dispatch, next_attempt)
        {
          batch_id: info.id,
          sequence: ledger.dispatches(info.id).length + 1,
          logical_key: failed_dispatch.logical_key,
          attempt: next_attempt,
          kind: 'retry',
          address: failed_dispatch.address,
          params: failed_dispatch.params,
          token: failed_dispatch.token,
          dispatched_at: @clock.iso8601,
          retry_of_id: failed_dispatch.id
        }
      end

      # -- execution --------------------------------------------------------

      def attempt_once(info, dispatch)
        response =
          begin
            invoke_transport(dispatch, info)
          rescue StandardError => error
            record_failure(info, dispatch, error)
            ledger.mark_dispatch_failed(dispatch.id)
            terminal = dispatch.attempt >= info.max_attempts
            return { retry: !terminal, terminal: terminal, error: error }
          end

        body = response.respond_to?(:body) ? response.body : response
        status = response.respond_to?(:status) ? response.status : 200

        page_no = page_number_from_key(dispatch.logical_key)
        page =
          begin
            PageParser.parse(body, batch: info, dispatch: dispatch,
                              page_no: page_no, clock: @clock, http_status: status)
          rescue StandardError => error
            record_failure(info, dispatch, error)
            ledger.mark_dispatch_failed(dispatch.id)
            terminal = dispatch.attempt >= info.max_attempts
            return { retry: !terminal, terminal: terminal, error: error }
          end

        ledger.add_page(page)
        ledger.mark_dispatch_succeeded(dispatch.id, page.id)
        { page: page }
      end

      def record_failure(info, dispatch, error)
        ledger.add_failure(
          batch_id: info.id,
          dispatch_id: dispatch.id,
          sequence: dispatch.sequence,
          attempt: dispatch.attempt,
          address: dispatch.address,
          error_class: error.class.name,
          message: error.message.to_s,
          detail: Array(error.backtrace).first(3).join("\n"),
          occurred_at: @clock.iso8601,
          retryable: dispatch.attempt < info.max_attempts
        )
      end

      def deliver_page(info, page, sink)
        page.entries.sort_by(&:position).each do |entry|
          receipt = sink.receive(entry, page)
          record_receipt(info, entry, receipt, sink)
        end
      end

      def record_receipt(info, entry, receipt, sink)
        return if receipt.nil?
        source = sink.respond_to?(:source) ? sink.source : sink.class.name
        ledger.confirm_entry(info.id, entry.id, receipt: receipt, source: source)
      end

      def resolve(batch)
        return batch if batch.is_a?(BatchInfo)
        return batch.info if batch.is_a?(Batch)
        ledger.batch(batch.to_s)
      end

      # Invoke any supported transport shape: a Transport/#request object or a
      # callable receiving (dispatch, batch_info).
      def invoke_transport(dispatch, info)
        if @transport.respond_to?(:request)
          @transport.request(dispatch, info)
        elsif @transport.respond_to?(:call)
          @transport.call(dispatch, info)
        else
          raise ArgumentError, 'transport must respond to #request(dispatch, batch) or #call(dispatch, batch)'
        end
      end

      def page_number_from_key(logical_key)
        match = logical_key.to_s.match(/page:(\d+)\z/)
        match ? match[1].to_i : 1
      end
    end
  end
end
