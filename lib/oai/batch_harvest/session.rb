module OAI
  module BatchHarvest
    # The shared startup surface for several archives harvested by one local
    # client. Day-granularity and second-granularity batches are both launched
    # through the same session; each batch keeps its own frozen constraints,
    # dispatch chain, token scope and confirmations, so an error in one archive
    # never perturbs another archive's confirmed entries or page position.
    #
    #   session = OAI::BatchHarvest::Session.new(transport: transport)
    #   day   = session.start('archive-day', base_url: 'http://day/oai',
    #                         granularity: :day, from: '2026-12-10', until: '2026-12-10')
    #   second = session.start('archive-sec', base_url: 'http://sec/oai',
    #                          granularity: :second,
    #                          from: '2026-12-10T23:59:00+08:00',
    #                          until: '2026-12-11T00:01:00+08:00')
    #   session.run_all(sink: sink)
    class Session
      attr_reader :ledger, :transport, :clock, :runner, :archives, :batches

      def initialize(ledger: nil, transport: nil, clock: Clock.new, max_attempts: 3,
                     retry_delay: 0, sleeper: nil)
        @clock = clock
        @ledger = ledger || Ledger.new(clock: clock)
        @transport = Transport.wrap(transport)
        @runner = Runner.new(
          ledger: @ledger, transport: @transport, clock: clock,
          max_attempts: max_attempts, retry_delay: retry_delay, sleeper: sleeper
        )
        @archives = {}
        @batches = {}
        @batch_facades = {}
      end

      # Register an archive endpoint without starting a batch.
      def archive(id, base_url:, **options)
        config = ArchiveConfig.new(id: id, base_url: base_url, **options)
        @archives[config.id] = config
        config
      end

      # Register (or fetch) an archive and create one business batch for its
      # original query. This is the single shared launch entry point used by
      # both granularity kinds. Query keys mirror OAI-PMH / OAI::Client:
      # +:granularity+ (:day/:second), +:from+, +:until+, +:metadata_prefix+,
      # +:set+, +:verb+ and +:max_attempts+.
      def start(archive_id, base_url: nil, batch_id: nil, label: nil, name: nil, **query)
        granularity = query[:granularity]
        from_value = query[:from]
        until_value = query[:until]
        metadata_prefix = query[:metadata_prefix] || 'oai_dc'
        set_spec = query[:set]
        verb = query[:verb] || 'ListRecords'
        max_attempts = query[:max_attempts]

        config = @archives[archive_id]
        if config.nil?
          raise ArgumentError, 'base_url is required for a new archive' unless base_url
          config = archive(
            archive_id, base_url: base_url, name: name, granularity: granularity,
            from: from_value, until: until_value, metadata_prefix: metadata_prefix,
            set: set_spec, verb: verb
          )
        end

        bid = batch_id || "#{archive_id}-batch-#{Clock.id('')}"
        if @ledger.find_batch(bid)
          return batch(bid)
        end

        window = config.window(granularity: granularity, from: from_value, until: until_value)
        info = BatchInfo.new(
          id: bid,
          archive_id: config.id,
          archive_name: config.name,
          base_url: config.base_url,
          verb: config.verb,
          metadata_prefix: config.metadata_prefix,
          set_spec: config.set_spec,
          label: label || archive_id,
          window: window,
          max_attempts: max_attempts || @runner.max_attempts,
          created_at: @clock.iso8601
        )
        @ledger.add_batch(info)
        facade = Batch.new(@ledger, info, runner: @runner)
        @batches[bid] = info
        @batch_facades[bid] = facade
        facade
      end
      alias launch start
      alias start_batch start

      # Fetch an existing batch facade by id (including batches restored from a
      # JSON/SQLite ledger after reopening the client).
      def batch(batch_id)
        @batch_facades[batch_id] ||= begin
          info = @ledger.batch(batch_id)
          Batch.new(@ledger, info, runner: @runner)
        end
      end
      alias fetch_batch batch
      alias reopen batch

      def batch_ids
        @ledger.batch_ids
      end

      def each_batch(&block)
        return enum_for(:each_batch) unless block_given?
        @ledger.batches.each { |info| yield batch(info.id) }
      end

      # Run every registered batch sequentially. Each batch is isolated by its
      # own records and token scope.
      def run_all(sink: nil, only: nil)
        targets = resolve_targets(only)
        targets.each { |batch| batch.run(sink: sink) }
        targets
      end

      # Resume every interrupted/incomplete batch: replay unconfirmed entries
      # from stored pages first, then continue the cursor without refetching
      # successful pages.
      def resume_all(sink: nil, only: nil)
        targets = resolve_targets(only)
        targets.each { |batch| batch.resume(sink: sink) }
        targets
      end

      # Run batches concurrently in threads. Evidence writes are mutex
      # protected in the ledger; each batch owns an independent dispatch chain.
      # The transport must be thread-safe (ScriptedTransport logs under a mutex;
      # HTTP transports use independent connections per call).
      def run_all_concurrent(sink: nil, only: nil)
        targets = resolve_targets(only)
        threads = targets.map do |batch|
          Thread.new { batch.run(sink: sink) }
        end
        threads.each(&:join)
        targets
      end

      # Persist all evidence for offline reopening.
      def save_json(path)
        @ledger.save_json(path)
      end

      # Rebuild a session from a ledger snapshot (e.g. written by #save_json)
      # with a fresh transport for the next collection segment.
      def self.load_json(path, transport: nil, clock: Clock.new, **options)
        ledger = Ledger.load_json(path, clock: clock)
        new(ledger: ledger, transport: transport, clock: clock, **options)
      end

      # Build a session backed by an existing ledger object.
      def self.with_ledger(ledger, transport: nil, **options)
        new(ledger: ledger, transport: transport, **options)
      end

      private

      def resolve_targets(only)
        return @ledger.batches.map { |info| batch(info.id) } if only.nil?
        Array(only).map { |reference| reference.is_a?(Batch) ? reference : batch(reference.to_s) }
      end
    end
  end
end
