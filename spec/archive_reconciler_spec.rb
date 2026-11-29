# frozen_string_literal: true

describe Kafka::Archive::Reconciler do
  def reconcile(manifest, snapshot, previous_announcement: nil)
    described_class.reconcile(
      manifest: manifest,
      snapshot: snapshot,
      previous_announcement: previous_announcement
    )
  end

  def partition(announcement, topic, partition)
    announcement[topic, partition]
  end

  describe "a transaction spanning two partitions" do
    let(:manifest) do
      {
        "transactions" => [
          {
            "id" => "jia",
            "status" => "committed",
            "partitions" => { "P0" => [10], "P1" => [21] }
          },
          {
            "id" => "yi",
            "status" => "committed",
            "partitions" => { "P1" => [20], "P2" => [30] }
          }
        ]
      }
    end

    it "publishes only the common safe prefix and records the blocker" do
      announcement = reconcile(
        manifest,
        {
          "partitions" => {
            "P0" => {
              "records" => [9, 10, 11],
              "last_stable_offset" => 12
            },
            "P1" => {
              "records" => [20, 21],
              "last_stable_offset" => 22
            }
          }
        }
      )

      p0 = partition(announcement, nil, 0)
      p1 = partition(announcement, nil, 1)

      # P0's ordinary record 9 is deliverable, but 10 is half of "jia" and the
      # other half (P1 21) is beyond the blocker at P1 20.
      expect(p0.next_offset).to eq(10)
      expect(p0.delivered_offsets).to eq([9])
      expect(p0.blocked_by).to eq("jia")
      expect(p0.blocking_offset).to eq(10)

      # P1 cannot pass 20, which is the first half of an incomplete "yi"
      # transaction whose P2 record has not been fetched yet.
      expect(p1.next_offset).to eq(20)
      expect(p1.delivered_offsets).to eq([])
      expect(p1.blocked_by).to eq("yi")
      expect(p1.blocking_offset).to eq(20)
    end

    it "advances both transactions once the missing half is fetched" do
      first_round = reconcile(
        manifest,
        {
          "partitions" => {
            "P0" => { "records" => [9, 10, 11], "last_stable_offset" => 12 },
            "P1" => { "records" => [20, 21], "last_stable_offset" => 22 }
          }
        }
      )

      reloaded = Kafka::Archive::Announcement.parse(first_round.to_json)
      expect(reloaded.next_offset_for(nil, 0)).to eq(10)

      second_round = reconcile(
        manifest,
        {
          "partitions" => {
            "P0" => { "records" => [10, 11, 12], "last_stable_offset" => 13 },
            "P1" => { "records" => [20, 21, 22], "last_stable_offset" => 23 },
            "P2" => { "records" => [30], "last_stable_offset" => 31 }
          }
        },
        previous_announcement: reloaded
      )

      expect(partition(second_round, nil, 0).next_offset).to eq(13)
      expect(partition(second_round, nil, 1).next_offset).to eq(23)
      expect(partition(second_round, nil, 2).next_offset).to eq(31)
      expect(second_round.blockers).to eq({})
    end

    it "lets independent partitions advance as far as they can" do
      announcement = reconcile(
        {
          "transactions" => [
            {
              "id" => "only-p0",
              "status" => "committed",
              "partitions" => { "P0" => [1] }
            }
          ]
        },
        {
          "partitions" => {
            "P0" => { "records" => [1, 2], "last_stable_offset" => 3 },
            "P1" => { "records" => [100, 101, 102], "last_stable_offset" => 103 }
          }
        }
      )

      expect(partition(announcement, nil, 0).next_offset).to eq(3)
      expect(partition(announcement, nil, 1).next_offset).to eq(103)
    end
  end

  describe "aborted transactions and cleanup holes" do
    it "skips aborted positions and confirmed holes" do
      announcement = reconcile(
        {
          "transactions" => [
            {
              "id" => "aborted",
              "status" => "aborted",
              "partitions" => { "t" => { 0 => [2, 3] } }
            },
            {
              "id" => "committed",
              "status" => "committed",
              "partitions" => { "t" => { 0 => [4] } }
            }
          ],
          "cleanup_holes" => { "t" => { 0 => [[1, 1]] } }
        },
        {
          "partitions" => {
            "t" => {
              "records" => [
                { "offset" => 0, "value" => "ordinary" },
                { "offset" => 2, "value" => "aborted", "aborted" => true },
                { "offset" => 3, "value" => "aborted", "aborted" => true },
                { "offset" => 4, "value" => "committed" },
                { "offset" => 5, "value" => "ordinary" }
              ],
              "last_stable_offset" => 6
            }
          }
        }
      )

      entry = partition(announcement, "t", 0)
      expect(entry.next_offset).to eq(6)
      expect(entry.delivered_offsets).to eq([0, 4, 5])
      expect(entry.skipped_offsets).to eq([1, 2, 3])
      expect(entry.skipped_transaction_ids).to eq(["aborted"])
      expect(entry.status).to eq(:complete)
    end

    it "never puts aborted records in the product" do
      announcement = reconcile(
        {
          "transactions" => [
            {
              "id" => "aborted",
              "status" => "aborted",
              "partitions" => { "t" => { 0 => [7] } }
            }
          ]
        },
        {
          "partitions" => {
            "t" => {
              "records" => [
                { "offset" => 7, "value" => "should not be archived", "aborted" => true }
              ],
              "last_stable_offset" => 8
            }
          }
        }
      )

      entry = partition(announcement, "t", 0)
      expect(entry.delivered_offsets).to eq([])
      expect(entry.delivered_records).to eq([])
      expect(entry.skipped_offsets).to eq([7])
    end
  end

  describe "unreadable positions" do
    it "marks a prefix as needing verification when an expected record is missing from a read range" do
      announcement = reconcile(
        {
          "transactions" => [],
          "expected_records" => { "t" => { 0 => [9, 10, 11] } }
        },
        {
          "partitions" => {
            "t" => {
              "records" => [9, 11],
              "read_ranges" => [[9, 11]],
              "last_stable_offset" => 12
            }
          }
        }
      )

      entry = partition(announcement, "t", 0)
      expect(entry.next_offset).to eq(10)
      expect(entry.status).to eq(:needs_verification)
      expect(entry.reason).to eq(:unreadable_gap)
      expect(entry.blocking_offset).to eq(10)
    end

    it "marks a leader change as needing verification instead of a hole" do
      announcement = reconcile(
        { "transactions" => [] },
        {
          "partitions" => {
            "t" => {
              "records" => [7, 8],
              "last_stable_offset" => 9,
              "leader_epoch" => 2
            }
          }
        },
        previous_announcement: {
          "partitions" => {
            "t/0" => { "next_offset" => 5, "leader_epoch" => 1 }
          }
        }
      )

      entry = partition(announcement, "t", 0)
      expect(entry.next_offset).to eq(5)
      expect(entry.status).to eq(:needs_verification)
      expect(entry.reason).to eq(:leader_changed)
    end

    it "stops at the last stable offset when a manifest position is not yet stable" do
      announcement = reconcile(
        {
          "transactions" => [
            {
              "id" => "later",
              "status" => "committed",
              "partitions" => { "t" => { 0 => [25] } }
            }
          ]
        },
        {
          "partitions" => {
            "t" => {
              "records" => [10, 11],
              "last_stable_offset" => 12
            }
          }
        }
      )

      entry = partition(announcement, "t", 0)
      expect(entry.next_offset).to eq(12)
      expect(entry.delivered_offsets).to eq([10, 11])
      expect(entry.reason).to eq(:end_of_round)
    end
  end

  describe "producer generations" do
    it "flags a record whose producer epoch does not match the manifest" do
      announcement = reconcile(
        {
          "transactions" => [
            {
              "id" => "txn",
              "status" => "committed",
              "partitions" => { "t" => { 0 => [4] } }
            }
          ],
          "producer_epochs" => { "t" => { 0 => 2 } }
        },
        {
          "partitions" => {
            "t" => {
              "records" => [
                { "offset" => 4, "value" => "x", "producer_id" => 9, "producer_epoch" => 3, "transactional" => true }
              ],
              "last_stable_offset" => 5
            }
          }
        }
      )

      entry = partition(announcement, "t", 0)
      expect(entry.status).to eq(:needs_verification)
      expect(entry.reason).to eq(:producer_epoch_mismatch)
      expect(entry.delivered_offsets).to eq([])
    end
  end
end
