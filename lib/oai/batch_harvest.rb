# frozen_string_literal: true

require 'oai/client'

require_relative 'batch_harvest/errors'
require_relative 'batch_harvest/clock'
require_relative 'batch_harvest/date_window'
require_relative 'batch_harvest/records'
require_relative 'batch_harvest/address'
require_relative 'batch_harvest/ledger'
require_relative 'batch_harvest/transport'
require_relative 'batch_harvest/page_parser'
require_relative 'batch_harvest/sink'
require_relative 'batch_harvest/runner'
require_relative 'batch_harvest/batch'
require_relative 'batch_harvest/session'

module OAI
  # Batch harvesting ledger for running several archive OAI-PMH collections
  # from one local client.
  #
  # The subsystem keeps independent, append-only records of:
  #   * the immutable original constraints of each business batch (day or
  #     second granularity, original from/until dates or instants);
  #   * every query handed to the transport, with the exact frozen address
  #     (initial queries, continuation pages and each retry as separate rows);
  #   * every page really obtained, including entries and the resumption token
  #     exactly as returned;
  #   * every failed attempt;
  #   * downstream receipts binding each confirmed original entry's physical
  #     occurrence to its business batch.
  #
  # Resumption tokens are scoped per batch/archive, so equal token literals from
  # two archives can never cross pages. Day-granularity batches keep their
  # original calendar dates; second-granularity batches keep the same absolute
  # instant across local-midnight windows, retries and reopenings.
  #
  # @example two archives, one day and one second granularity
  #   session = OAI::BatchHarvest::Session.new(transport: OAI::BatchHarvest::ScriptedTransport.new)
  #   day = session.start('day-archive', base_url: 'http://day.example/oai',
  #                       granularity: :day, from: '2026-12-10', until: '2026-12-10')
  #   sec = session.start('sec-archive', base_url: 'http://sec.example/oai',
  #                       granularity: :second,
  #                       from: '2026-12-10T23:59:00+08:00',
  #                       until: '2026-12-11T00:01:00+08:00')
  #   session.run_all
  module BatchHarvest
    VERSION = '1.0.0'

    # Domain-vocabulary aliases used across the harvesting workflow and by
    # offline acceptance probes.
    HarvestWindow = DateWindow
    QueryWindow = DateWindow
    PhysicalOccurrence = Occurrence
    DispatchedQuery = DispatchRecord
    DispatchReceipt = DispatchRecord
    RetryRecord = FailureRecord
    AttemptRecord = FailureRecord
    PageReceipt = PageRecord
    ReceivedPage = PageRecord
    ReceiptRecord = ConfirmationRecord
    Acknowledgement = ConfirmationRecord
    BatchRun = Batch
    HarvestBatch = Batch
    BatchLedger = Ledger
    ReceiptLedger = Ledger
    StubTransport = ScriptedTransport
    FakeTransport = ScriptedTransport
    Launcher = Session
    HarvestSession = Session

    # Convenience factory for the shared startup session.
    def self.session(**options)
      Session.new(**options)
    end

    # Build a scripted transport with a fluent per-archive script.
    def self.scripted_transport(**options)
      ScriptedTransport.new(**options)
    end

    # One-shot helper for a single batch: creates a session, starts the batch
    # and runs it with the supplied sink. Returns the {Batch} handle.
    def self.harvest(archive_id, base_url:, transport: nil, sink: nil, **query)
      session = Session.new(transport: transport)
      batch = session.start(archive_id, base_url: base_url, **query)
      batch.run(sink: sink)
      batch
    end
  end
end
