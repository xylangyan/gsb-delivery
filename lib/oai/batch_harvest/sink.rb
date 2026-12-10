module OAI
  module BatchHarvest
    # Downstream receiving surface. The harvester hands each *original* entry
    # (the exact occurrence received on a page) to a sink; a sink returns a
    # real receipt (String, Hash or any JSON-safe value) when the downstream
    # cataloging pipeline has actually accepted the entry. Returning nil means
    # no receipt yet, so the entry stays unconfirmed and will be re-delivered
    # when the batch is reopened.
    class Sink
      # @param entry [EntryRecord]
      # @param page [PageRecord] the page the entry came from
      # @return [Object,nil] a receipt, or nil when no acceptance receipt exists
      def receive(_entry, _page)
        raise NotImplementedError, 'subclass must implement #receive'
      end
    end

    # A simple collecting sink used by tests and by small clients. With a block
    # it behaves like a scripted downstream: the block may return receipts and
    # may raise {AbortHarvest} to simulate the local client being stopped after
    # part of a page was acknowledged.
    class CollectingSink < Sink
      attr_reader :delivered, :receipts, :aborted

      def initialize(&block)
        @block = block
        @delivered = []
        @receipts = {}
        @aborted = false
      end

      def receive(entry, page)
        @delivered << entry
        if @block
          receipt = @block.call(entry, page)
          @receipts[entry.id] = JsonValue.normalize(receipt) unless receipt.nil?
          receipt
        else
          nil
        end
      end

      # Entries for which the sink produced a receipt.
      def confirmed_ids
        @receipts.keys
      end

      def abort!(reason = 'sink requested abort')
        @aborted = true
        raise AbortHarvest, reason
      end
    end

    # Sink that confirms every delivered entry with a generated receipt.
    class AcknowledgingSink < Sink
      attr_reader :delivered, :receipts

      def initialize(source: 'downstream', receipt_prefix: 'rcpt', clock: Clock.new)
        @source = source
        @receipt_prefix = receipt_prefix
        @clock = clock
        @delivered = []
        @receipts = {}
        @counter = 0
      end

      def receive(entry, _page)
        @delivered << entry
        @counter += 1
        receipt = {
          'receipt_id' => "#{@receipt_prefix}-#{@counter}",
          'identifier' => entry.identifier,
          'datestamp' => entry.datestamp,
          'accepted_at' => @clock.iso8601
        }
        @receipts[entry.id] = receipt
        receipt
      end
    end
  end
end
