# frozen_string_literal: true

# Released under the MIT License.

require 'multipart/post'
require 'support/upload_support'

RSpec.describe Multipart::Post::UploadSession do
  def file_entry(name, chunks, length:)
    Multipart::Post::Preflight::Entry.new(
      name,
      Multipart::Post::ChunkSource.new(chunks),
      length: length
    )
  end

  def batch(max_bytes: 200, batch: "B1")
    preflight = Multipart::Post::Preflight.new(
      [
        file_entry("a", ["hello"], length: 5),
        Multipart::Post::Preflight::Entry.new("note", "text")
      ],
      boundaries: %w[c7],
      max_bytes: max_bytes,
      batch: batch
    )
    preflight.plan!
    preflight
  end

  describe "receipts" do
    it "marks a volume signed only when a matching whole-volume receipt arrives" do
      receiver = Multipart::Post::MemoryReceiver.new(batch: "B1")
      session = described_class.new(batch, transport: receiver)

      session.upload(keep: 2)

      expect(session.signed_volume_numbers).to eq([0, 1])
      expect(session.receipts.keys).to eq([0, 1])
      expect(receiver.committed.size).to eq(2)
    end

    it "rejects a receipt for another volume in the same batch" do
      wrong = Object.new
      def wrong.post(_volume, batch_id)
        { 'x-batch-id' => batch_id, 'x-volume-number' => '7' }
      end

      session = described_class.new(batch, transport: wrong)

      expect do
        session.upload
      end.to raise_error(Multipart::Post::UploadSession::ReceiptMismatch)

      expect(session.signed_volume_numbers).to eq([])
    end

    it "rejects a receipt for another batch" do
      wrong = Object.new
      def wrong.post(_volume, _batch_id)
        { 'x-batch-id' => 'other', 'x-volume-number' => '1' }
      end

      session = described_class.new(batch, transport: wrong)

      expect do
        session.upload
      end.to raise_error(Multipart::Post::UploadSession::ReceiptMismatch)
    end
  end

  describe "dropped connection" do
    it "does not commit a volume when the body was sent but the final receipt was lost" do
      receiver = Multipart::Post::MemoryReceiver.new(batch: "B1", drop_after_body: [0])
      session = described_class.new(batch, transport: receiver)

      expect do
        session.upload(keep: 2)
      end.to raise_error(IOError)

      expect(session.signed_volume_numbers).to eq([])
      expect(session.retained).to eq([0])
    end

    it "rechecks retained early volumes against the device's whole-volume numbers" do
      receiver = Multipart::Post::MemoryReceiver.new(batch: "B1", commit_without_receipt: [0])
      session = described_class.new(batch, transport: receiver)

      expect { session.upload(keep: 2) }.to raise_error(IOError)
      expect(session.retained).to eq([0])
      expect(receiver.committed.size).to eq(1)

      session.reconnect([2])
      expect(session.signed_volume_numbers).to eq([])

      session.reconnect([1])
      expect(session.signed_volume_numbers).to eq([0])
    end

    it "does not accept a receipt for another volume of the same batch during reconnect" do
      transport = Object.new

      def transport.post(volume, batch_id)
        if volume.number == 0
          { 'x-batch-id' => batch_id, 'x-volume-number' => '2' }
        else
          { 'x-batch-id' => batch_id, 'x-volume-number' => (volume.number + 1).to_s }
        end
      end

      session = described_class.new(batch, transport: transport)

      expect { session.upload(keep: 2) }.to raise_error(
        Multipart::Post::UploadSession::ReceiptMismatch
      )
    end

    it "resends only unconfirmed volumes and does not store a duplicate copy" do
      receiver = Multipart::Post::MemoryReceiver.new(batch: "B1", drop_after_body: [0])
      session = described_class.new(batch, transport: receiver)

      expect { session.upload(keep: 2) }.to raise_error(IOError)

      # The receiver got the body but no final receipt, so nothing is stored
      # yet.  On resume it receives the same volume once and stores it once.
      receiver2 = Multipart::Post::MemoryReceiver.new(batch: "B1")
      session2 = described_class.new(batch, transport: receiver2)

      session2.resume!([1], keep: 2)
      expect(session2.signed_volume_numbers).to eq([0, 1])
      expect(receiver2.bodies.size).to eq(2)
      expect(receiver2.bodies.uniq.size).to eq(2)
    end

    it "treats a repeated identical volume as idempotent at the receiver" do
      receiver = Multipart::Post::MemoryReceiver.new(batch: "B1")
      session = described_class.new(batch, transport: receiver)

      session.upload
      sent_again = receiver.post(batch.volumes[0], "B1")

      expect(sent_again['x-status']).to be_nil
      expect(receiver.committed.size).to eq(2)
    end
  end

  describe "resume numbering" do
    it "honours an explicit device receipt-number offset" do
      transport = Object.new
      def transport.post(volume, batch_id)
        { 'x-batch-id' => batch_id, 'x-volume-number' => (volume.number + 10).to_s }
      end

      session = described_class.new(batch, transport: transport)
      session.upload(resume_from: 10)

      expect(session.signed_volume_numbers).to eq([0, 1])
      expect(session.receipts[0].volume).to eq(10)
      expect(session.receipts[1].volume).to eq(11)
    end
  end
end
