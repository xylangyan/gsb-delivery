require "json"

class Rollup
  module Ledger
    module ActiveRecordStore
      class ReceiptRecord < ActiveRecord::Base
        self.table_name = "rollup_ledger_receipts"
      end

      class TicketRecord < ActiveRecord::Base
        self.table_name = "rollup_ledger_tickets"
      end

      class RevocationRecord < ActiveRecord::Base
        self.table_name = "rollup_ledger_revocations"
      end

      class PublicationRecord < ActiveRecord::Base
        self.table_name = "rollup_ledger_publications"
      end

      class BucketRecord < ActiveRecord::Base
        self.table_name = "rollup_ledger_day_buckets"
      end

      class Schema
        class << self
          def create!
            connection = ActiveRecord::Base.connection
            create_receipts(connection)
            create_tickets(connection)
            create_revocations(connection)
            create_publications(connection)
            create_buckets(connection)
          end

          def drop!
            connection = ActiveRecord::Base.connection
            %w[rollup_ledger_day_buckets rollup_ledger_publications
               rollup_ledger_revocations rollup_ledger_tickets
               rollup_ledger_receipts].each do |table|
              connection.drop_table(table, if_exists: true)
            end
          end

          private

          def create_receipts(connection)
            connection.create_table :rollup_ledger_receipts, if_not_exists: true do |t|
              t.string :zone, null: false
              t.string :receipt_id, null: false
              t.string :kind
              t.string :signer
              t.string :signature
              t.string :fingerprint
              t.datetime :issued_at
              t.string :dates
              t.text :payload
              t.timestamps
            end
            add_index connection, :rollup_ledger_receipts, [:zone, :receipt_id],
                      unique: true, name: "index_rlr_on_zone_receipt"
            add_index connection, :rollup_ledger_receipts, :signature,
                      name: "index_rlr_on_signature"
          end

          def create_tickets(connection)
            connection.create_table :rollup_ledger_tickets, if_not_exists: true do |t|
              t.string :zone, null: false
              t.string :ticket_id, null: false
              t.string :date, null: false
              t.datetime :occurred_at
              t.string :amount
              t.boolean :revoked, default: false, null: false
              t.string :revocation_id
              t.text :payload
              t.timestamps
            end
            add_index connection, :rollup_ledger_tickets, [:zone, :ticket_id],
                      unique: true, name: "index_rlt_on_zone_ticket"
            add_index connection, :rollup_ledger_tickets, [:zone, :date],
                      name: "index_rlt_on_zone_date"
          end

          def create_revocations(connection)
            connection.create_table :rollup_ledger_revocations, if_not_exists: true do |t|
              t.string :revocation_id, null: false
              t.string :zone
              t.text :ticket_ids
              t.text :receipt_ids
              t.string :reason
              t.datetime :issued_at
              t.text :payload
              t.timestamps
            end
            add_index connection, :rollup_ledger_revocations, :revocation_id,
                      unique: true, name: "index_rlrev_on_id"
          end

          def create_publications(connection)
            connection.create_table :rollup_ledger_publications, if_not_exists: true do |t|
              t.string :zone, null: false
              t.string :date, null: false
              t.integer :version, null: false
              t.string :state, null: false
              t.string :value
              t.integer :count
              t.string :range_min
              t.string :range_max
              t.string :fingerprint
              t.text :payload
              t.timestamps
            end
            add_index connection, :rollup_ledger_publications, [:zone, :date, :version],
                      unique: true, name: "index_rlp_on_zone_date_version"
            add_index connection, :rollup_ledger_publications, [:zone, :date],
                      name: "index_rlp_on_zone_date"
          end

          def create_buckets(connection)
            connection.create_table :rollup_ledger_day_buckets, if_not_exists: true do |t|
              t.string :zone, null: false
              t.string :date, null: false
              t.integer :latest_version
              t.string :state
              t.string :value
              t.string :range_min
              t.string :range_max
              t.string :fingerprint
              t.text :payload
              t.timestamps
            end
            add_index connection, :rollup_ledger_day_buckets, [:zone, :date],
                      unique: true, name: "index_rlb_on_zone_date"
          end

          def add_index(connection, table, columns, options)
            return if connection.index_exists?(table, columns, name: options[:name])
            connection.add_index(table, columns, **options)
          rescue StandardError
            nil
          end
        end
      end

      class Store
        def initialize
          @bucket_writes = []
        end

        def transaction
          ActiveRecord::Base.transaction { yield }
        end

        def find_receipt(id)
          record = ReceiptRecord.find_by(receipt_id: id.to_s)
          record ? Receipt.from_hash(JSON.parse(record.payload)) : nil
        end

        def receipt_by_signature(signature)
          return nil if signature.nil?
          record = ReceiptRecord.find_by(signature: signature)
          record ? Receipt.from_hash(JSON.parse(record.payload)) : nil
        end

        def upsert_receipt(receipt)
          payload = Support.canonical_json(receipt.to_h)
          record = ReceiptRecord.find_or_initialize_by(zone: receipt.zone, receipt_id: receipt.id)
          record.attributes = {
            kind: receipt.kind.to_s, signer: receipt.signer, signature: receipt.signature,
            fingerprint: receipt.fingerprint, issued_at: receipt.issued_at,
            dates: JSON.generate(receipt.dates.map(&:iso8601)), payload: payload
          }
          record.save!
          receipt
        end

        def all_receipts(zone = nil)
          relation = ReceiptRecord.all
          relation = relation.where(zone: zone.to_s) if zone
          relation.order(:id).map { |r| Receipt.from_hash(JSON.parse(r.payload)) }
        end

        def find_ticket(id)
          record = TicketRecord.find_by(ticket_id: id.to_s)
          record ? Ticket.from_hash(JSON.parse(record.payload)) : nil
        end

        def upsert_ticket(ticket)
          payload = Support.canonical_json(ticket.to_h)
          record = TicketRecord.find_or_initialize_by(zone: ticket.zone, ticket_id: ticket.id)
          record.attributes = {
            date: ticket.date.iso8601, occurred_at: ticket.occurred_at,
            amount: Support.amount_to_s(ticket.amount), revoked: ticket.revoked,
            revocation_id: ticket.revocation_id, payload: payload
          }
          record.save!
          ticket
        end

        def all_tickets(zone = nil)
          relation = TicketRecord.all
          relation = relation.where(zone: zone.to_s) if zone
          relation.order(:id).map { |r| Ticket.from_hash(JSON.parse(r.payload)) }
        end

        def tickets_for_date(zone, date)
          d = Support.coerce_date(date).iso8601
          TicketRecord.where(zone: zone.to_s, date: d).order(:id).map do |r|
            Ticket.from_hash(JSON.parse(r.payload))
          end
        end

        def add_revocation(revocation)
          RevocationRecord.create!(
            revocation_id: revocation.id, zone: revocation.zone,
            ticket_ids: JSON.generate(revocation.ticket_ids),
            receipt_ids: JSON.generate(revocation.receipt_ids),
            reason: revocation.reason, issued_at: revocation.issued_at,
            payload: Support.canonical_json(revocation.to_h)
          )
          revocation
        end

        def all_revocations(zone = nil)
          relation = RevocationRecord.all
          relation = relation.where(zone: zone.to_s) if zone
          relation.order(:id).map { |r| Revocation.from_hash(JSON.parse(r.payload)) }
        end

        def append_publication(publication)
          PublicationRecord.create!(
            zone: publication.zone, date: publication.date.iso8601, version: publication.version,
            state: publication.state.to_s, value: Support.amount_to_s(publication.value),
            count: publication.count, range_min: publication.range_min&.to_s,
            range_max: publication.range_max&.to_s, fingerprint: publication.fingerprint,
            created_at: publication.created_at,
            payload: Support.canonical_json(publication.to_h)
          )
          publication
        end

        def publications_for(zone, date)
          d = Support.coerce_date(date).iso8601
          PublicationRecord.where(zone: zone.to_s, date: d).order(:version).map do |r|
            Publication.from_h(JSON.parse(r.payload))
          end
        end

        def latest_publication(zone, date)
          publications_for(zone, date).last
        end

        def save_bucket(bucket)
          record = BucketRecord.find_or_initialize_by(zone: bucket.zone, date: bucket.date.iso8601)
          record.attributes = {
            latest_version: bucket.latest_version, state: bucket.state.to_s,
            value: Support.amount_to_s(bucket.value), range_min: bucket.range_min&.to_s,
            range_max: bucket.range_max&.to_s, fingerprint: bucket.fingerprint,
            payload: Support.canonical_json(bucket.to_h)
          }
          record.save!
          @bucket_writes << {zone: bucket.zone, date: bucket.date.iso8601,
                            fingerprint: bucket.fingerprint}
          bucket
        end

        def bucket(zone, date)
          record = BucketRecord.find_by(zone: zone.to_s, date: Support.coerce_date(date).iso8601)
          return nil unless record
          h = JSON.parse(record.payload).transform_keys(&:to_sym)
          DayBucket.new(zone: h[:zone], date: h[:date], latest_version: h[:latest_version],
                        state: h[:state], fingerprint: h[:fingerprint], value: h[:value],
                        range_min: h[:range_min], range_max: h[:range_max])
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
            receipts: ReceiptRecord.count, tickets: TicketRecord.count,
            revocations: RevocationRecord.count, publications: PublicationRecord.count,
            buckets: BucketRecord.count
          }
        end
      end

      class RollupMirror
        def write(name, date, value, state: nil)
          d = Support.coerce_date(date)
          time = Time.utc(d.year, d.month, d.day)
          Rollup.unscoped.upsert_all(
            [{name: name, interval: "day", time: time, value: value}],
            unique_by: [:name, :interval, :time]
          )
        end

        def read(name, date)
          d = Support.coerce_date(date)
          time = Time.utc(d.year, d.month, d.day)
          Rollup.unscoped.where(name: name, interval: "day", time: time).first
        end

        def value(name, date)
          read(name, date)&.value
        end
      end
    end
  end
end
