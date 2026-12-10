require 'spec_helper'

if defined?(ActiveRecord)
  Dir[File.dirname(__FILE__) + '/../../models/active_record/*.rb'].sort.each do |f|
    require File.expand_path(f)
  end

  load_schema

  describe 'AASM receipt manifest' do
    before do
      ActiveRecord::Base.connection.create_table(:aasm_receipt_manifests, force: true) do |t|
        t.string :transaction_id, null: false
        t.string :item_key, null: false
        t.string :record_type
        t.string :record_id
        t.string :from_state
        t.string :to_state
        t.text :receipts
        t.string :batch
        t.integer :sequence
        t.timestamps
      end
    end

    after do
      ActiveRecord::Base.connection.drop_table(:aasm_receipt_manifests) if
        ActiveRecord::Base.connection.table_exists?(:aasm_receipt_manifests)
    end

    it 'registers the start state, settled state and ordered receipts for one item' do
      item = ReceiptManifestItem.create!(aasm_state: 'waiting', original_number: 'A-1')

      ActiveRecord::Base.transaction do
        item.stage!(vendor_receipt: 's1')
        reloaded = ReceiptManifestItem.find(item.id)
        reloaded.index!(vendor_receipt: 'i2')
      end

      entry = AASM::ReceiptManifest.for_item('A-1').first
      expect(entry.from_state).to eq 'waiting'
      expect(entry.to_state).to eq 'indexed'
      expect(entry.receipts).to eq %w[s1 i2]
    end

    it 'does not register an item whose net state did not change' do
      item = ReceiptManifestItem.create!(aasm_state: 'waiting', original_number: 'B-1')

      ActiveRecord::Base.transaction do
        item.stage!(vendor_receipt: 's1')
        item.unstage!
      end

      expect(AASM::ReceiptManifest.for_item('B-1')).to be_empty
    end

    it 'writes the manifest in the same transaction as the state change' do
      item = ReceiptManifestItem.create!(aasm_state: 'waiting', original_number: 'C-1')

      expect do
        ActiveRecord::Base.transaction do
          item.stage!(vendor_receipt: 's1')
          raise ActiveRecord::Rollback
        end
      end.not_to change { AASM::ReceiptManifest.entries.size }

      expect(item.reload.aasm_state).to eq 'waiting'
    end

    it 'keeps independent transactions separate even for the same batch' do
      first = ReceiptManifestItem.create!(aasm_state: 'waiting', original_number: 'D-1')
      second = ReceiptManifestItem.create!(aasm_state: 'waiting', original_number: 'D-2')

      ActiveRecord::Base.transaction { first.stage!(vendor_receipt: 'd1', batch: 'LOT-1') }
      ActiveRecord::Base.transaction { second.stage!(vendor_receipt: 'd2', batch: 'LOT-1') }

      expect(AASM::ReceiptManifest.sheets(batch: 'LOT-1').size).to eq 2
    end

    it 'rolls the manifest back when receipt registration fails' do
      item = ReceiptManifestItem.create!(aasm_state: 'waiting', original_number: 'E-1')
      allow(AASM::ReceiptManifest).to receive(:record_transition!)
        .and_raise(AASM::ReceiptManifestError, 'registration failed')

      expect do
        item.stage!(vendor_receipt: 'e1')
      end.to raise_error(AASM::ReceiptManifestError)

      expect(item.reload.aasm_state).to eq 'waiting'
    end
  end
end
