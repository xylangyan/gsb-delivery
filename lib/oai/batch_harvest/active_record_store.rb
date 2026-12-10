require 'active_record'
require 'json'

# Optional durable ledger backend for OAI::BatchHarvest. Load only when the
# offline receipt book must survive a process restart in a real database:
#
#   require 'oai/batch_harvest/active_record_store'
#   OAI::BatchHarvest::ArLedger.connect!(adapter: 'sqlite3', database: 'harvest.db')
#   OAI::BatchHarvest::ArLedger.create_schema!
#   OAI::BatchHarvest::ArLedger.persist!(ledger)
#   reopened = OAI::BatchHarvest::ArLedger.restore
module OAI
  module BatchHarvest
    module Ar
      class Base < ActiveRecord::Base
        self.abstract_class = true
      end

      class BatchRow < Base
        self.table_name = 'oai_bh_batches'
      end

      class DispatchRow < Base
        self.table_name = 'oai_bh_dispatches'
      end

      class FailureRow < Base
        self.table_name = 'oai_bh_failures'
      end

      class PageRow < Base
        self.table_name = 'oai_bh_pages'
      end

      class EntryRow < Base
        self.table_name = 'oai_bh_entries'
      end

      class ConfirmationRow < Base
        self.table_name = 'oai_bh_confirmations'
      end
    end

    # Normalized ActiveRecord persistence for the independent evidence records.
    # Key audit columns are materialized for SQL inspection; each row also keeps
    # the full JSON payload so restore is lossless.
    class ArLedger
      ROW_MODELS = [
        Ar::ConfirmationRow, Ar::EntryRow, Ar::PageRow,
        Ar::FailureRow, Ar::DispatchRow, Ar::BatchRow
      ].freeze

      def self.connect!(adapter: 'sqlite3', database: ':memory:', **options)
        ActiveRecord::Base.establish_connection(
          { adapter: adapter, database: database }.merge(options)
        )
        ActiveRecord::Migration.verbose = false
        ActiveRecord::Base.connection
      end

      def self.create_schema!
        connection = ActiveRecord::Base.connection
        define_schema(connection) unless connection.table_exists?('oai_bh_batches')
        true
      end

      def self.reset_schema!
        connection = ActiveRecord::Base.connection
        %w[oai_bh_confirmations oai_bh_entries oai_bh_pages oai_bh_failures
           oai_bh_dispatches oai_bh_batches].each do |table|
          connection.drop_table(table, if_exists: true)
        end
        define_schema(connection)
      end

      def self.persist!(ledger)
        ActiveRecord::Base.transaction do
          ROW_MODELS.each(&:delete_all)

          ledger.batches.each do |info|
            Ar::BatchRow.create!(
              id: info.id, archive_id: info.archive_id, archive_name: info.archive_name,
              base_url: info.base_url, label: info.label, state: info.state,
              granularity: info.window.granularity.to_s,
              from_wire: info.window.from_wire, until_wire: info.window.until_wire,
              window_json: JSON.generate(info.window.to_h),
              created_at: info.created_at, payload_json: JSON.generate(info.to_h)
            )
          end

          ledger.dispatches.each do |row|
            Ar::DispatchRow.create!(
              id: row.id, batch_id: row.batch_id, sequence: row.sequence,
              logical_key: row.logical_key, attempt: row.attempt, kind: row.kind,
              address: row.address, token: row.token, status: row.status,
              page_id: row.page_id, retry_of_id: row.retry_of_id,
              params_json: JSON.generate(row.params), dispatched_at: row.dispatched_at,
              payload_json: JSON.generate(row.to_h)
            )
          end

          ledger.failures.each do |row|
            Ar::FailureRow.create!(
              id: row.id, batch_id: row.batch_id, dispatch_id: row.dispatch_id,
              sequence: row.sequence, attempt: row.attempt, address: row.address,
              error_class: row.error_class, message: row.message, detail: row.detail,
              occurred_at: row.occurred_at, retryable: row.retryable,
              payload_json: JSON.generate(row.to_h)
            )
          end

          ledger.pages.each do |page|
            Ar::PageRow.create!(
              id: page.id, batch_id: page.batch_id, dispatch_id: page.dispatch_id,
              page_no: page.page_no, received_at: page.received_at,
              http_status: page.http_status, token: page.token,
              token_attrs_json: JSON.generate(page.token_attributes),
              raw_xml: page.raw_xml, entry_count: page.entry_count,
              payload_json: JSON.generate(page.to_h)
            )
          end

          ledger.entries.each do |entry|
            Ar::EntryRow.create!(
              id: entry.id, batch_id: entry.batch_id, page_id: entry.page_id,
              position: entry.position, identifier: entry.identifier,
              datestamp: entry.datestamp, header_status: entry.header_status,
              deleted: entry.deleted, payload_digest: entry.payload_digest,
              raw_xml: entry.raw_xml, payload_json: JSON.generate(entry.to_h)
            )
          end

          ledger.confirmations.each do |row|
            Ar::ConfirmationRow.create!(
              id: row.id, batch_id: row.batch_id, entry_id: row.entry_id,
              receipt_id: row.receipt_id, source: row.source, confirmed_at: row.confirmed_at,
              occurrence_json: JSON.generate(row.occurrence.to_h),
              receipt_json: JSON.generate(row.receipt),
              payload_json: JSON.generate(row.to_h)
            )
          end
        end
        true
      end

      def self.restore(clock: Clock.new)
        ledger = Ledger.new(clock: clock)
        Ar::BatchRow.order(:created_at).each do |row|
          ledger.add_batch(BatchInfo.from_h(JSON.parse(row.payload_json)))
        end
        Ar::DispatchRow.order(:sequence).each do |row|
          ledger.add_dispatch(DispatchRecord.from_h(JSON.parse(row.payload_json)))
        end
        Ar::FailureRow.order(:sequence).each do |row|
          ledger.add_failure(FailureRecord.from_h(JSON.parse(row.payload_json)))
        end
        Ar::PageRow.order(:page_no).each do |row|
          ledger.add_page(PageRecord.from_h(JSON.parse(row.payload_json)))
        end
        Ar::ConfirmationRow.order(:confirmed_at).each do |row|
          ledger.add_confirmation(ConfirmationRecord.from_h(JSON.parse(row.payload_json)))
        end
        ledger
      end

      def self.define_schema(connection)
        connection.create_table(:oai_bh_batches, id: false) do |table|
          table.string :id, primary_key: true
          table.string :archive_id
          table.string :archive_name
          table.text :base_url
          table.string :label
          table.string :state
          table.string :granularity
          table.string :from_wire
          table.string :until_wire
          table.text :window_json
          table.string :created_at
          table.text :payload_json
        end

        connection.create_table(:oai_bh_dispatches, id: false) do |table|
          table.string :id, primary_key: true
          table.string :batch_id, index: true
          table.integer :sequence
          table.string :logical_key
          table.integer :attempt
          table.string :kind
          table.text :address
          table.text :params_json
          table.text :token
          table.string :status
          table.string :page_id
          table.string :retry_of_id
          table.string :dispatched_at
          table.text :payload_json
        end

        connection.create_table(:oai_bh_failures, id: false) do |table|
          table.string :id, primary_key: true
          table.string :batch_id, index: true
          table.string :dispatch_id
          table.integer :sequence
          table.integer :attempt
          table.text :address
          table.string :error_class
          table.text :message
          table.text :detail
          table.string :occurred_at
          table.boolean :retryable
          table.text :payload_json
        end

        connection.create_table(:oai_bh_pages, id: false) do |table|
          table.string :id, primary_key: true
          table.string :batch_id, index: true
          table.string :dispatch_id
          table.integer :page_no
          table.string :received_at
          table.integer :http_status
          table.text :token
          table.text :token_attrs_json
          table.text :raw_xml
          table.integer :entry_count
          table.text :payload_json
        end

        connection.create_table(:oai_bh_entries, id: false) do |table|
          table.string :id, primary_key: true
          table.string :batch_id, index: true
          table.string :page_id, index: true
          table.integer :position
          table.string :identifier
          table.string :datestamp
          table.string :header_status
          table.boolean :deleted
          table.string :payload_digest
          table.text :raw_xml
          table.text :payload_json
        end

        connection.create_table(:oai_bh_confirmations, id: false) do |table|
          table.string :id, primary_key: true
          table.string :batch_id, index: true
          table.string :entry_id
          table.string :receipt_id
          table.string :source
          table.string :confirmed_at
          table.text :occurrence_json
          table.text :receipt_json
          table.text :payload_json
        end
      end
    end
  end
end
