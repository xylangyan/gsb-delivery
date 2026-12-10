require 'json'
require 'digest'

module OAI
  module BatchHarvest
    # Normalizes arbitrary receipt payloads into JSON-safe data so records can
    # be persisted to JSON or SQLite without losing their meaning.
    module JsonValue
      module_function

      def normalize(value)
        case value
        when nil, true, false, Integer, Float, String
          value
        when Symbol
          value.to_s
        when Time
          value.getutc.strftime('%Y-%m-%dT%H:%M:%SZ')
        when Hash
          value.each_with_object({}) { |(key, val), memo| memo[key.to_s] = normalize(val) }
        when Array
          value.map { |item| normalize(item) }
        else
          value.respond_to?(:to_h) ? normalize(value.to_h) : value.to_s
        end
      end

      def dump(value)
        JSON.generate(normalize(value))
      end

      def load(value)
        return nil if value.nil? || value.to_s.empty?
        JSON.parse(value)
      rescue JSON::ParserError
        value
      end
    end

    # The immutable physical identity of one original OAI entry occurrence as
    # received from an archive. The same logical record can occur in different
    # business batches; the occurrence identity is what a downstream receipt is
    # attached to, while +batch_id+ records the business batch in which it was
    # delivered and confirmed.
    class Occurrence
      attr_reader :archive_id, :identifier, :datestamp, :payload_digest

      def initialize(archive_id:, identifier:, datestamp:, payload_digest: nil)
        @archive_id = archive_id.to_s
        @identifier = identifier.to_s
        @datestamp = datestamp.nil? ? nil : datestamp.to_s
        @payload_digest = payload_digest
      end

      # Stable scope key. Identifier + datestamp identify an OAI record version
      # inside one repository; the digest disambiguates byte-identical-position
      # content changes in adversarial probes.
      def key
        [@archive_id, @identifier, @datestamp.to_s, @payload_digest.to_s].join('|')
      end

      def to_h
        {
          'archive_id' => @archive_id,
          'identifier' => @identifier,
          'datestamp' => @datestamp,
          'payload_digest' => @payload_digest,
          'key' => key
        }
      end

      def self.from_h(h)
        h = Hash(h)
        new(
          archive_id: h['archive_id'] || h[:archive_id],
          identifier: h['identifier'] || h[:identifier],
          datestamp: h['datestamp'] || h[:datestamp],
          payload_digest: h['payload_digest'] || h[:payload_digest]
        )
      end

      def ==(other)
        other.is_a?(Occurrence) && key == other.key
      end

      alias eql? ==
      def hash; key.hash; end
    end

    # The business batch: one archive's original constraint set plus the state
    # of its segmented harvest. The constraint window is frozen at creation.
    class BatchInfo
      STATUSES = %w[created running interrupted completed failed].freeze

      attr_accessor :state, :started_at, :finished_at, :last_error
      attr_reader :id, :archive_id, :archive_name, :base_url, :verb,
                  :metadata_prefix, :set_spec, :label, :window,
                  :max_attempts, :created_at

      def initialize(id:, archive_id:, base_url:, window:, archive_name: nil,
                     verb: 'ListRecords', metadata_prefix: 'oai_dc', set_spec: nil,
                     label: nil, max_attempts: 3, state: 'created',
                     created_at: nil, started_at: nil, finished_at: nil, last_error: nil)
        @id = id.to_s
        @archive_id = archive_id.to_s
        @archive_name = archive_name || @archive_id
        @base_url = base_url
        @verb = verb.to_s
        @metadata_prefix = metadata_prefix
        @set_spec = set_spec
        @label = label
        @window = window
        @max_attempts = max_attempts.to_i
        @state = state.to_s
        @created_at = created_at
        @started_at = started_at
        @finished_at = finished_at
        @last_error = last_error
      end

      # Namespace for this batch's resumption credentials. Tokens are only ever
      # interpreted inside the batch/archive scope that produced them, so two
      # archives returning the same token literal can never cross pages.
      def token_scope
        Digest::SHA256.hexdigest(
          [@archive_id, @base_url, @verb, @window.fingerprint, @metadata_prefix, @set_spec].join("\u0000")
        )[0, 16]
      end

      def created?; @state == 'created'; end
      def running?; @state == 'running'; end
      def interrupted?; @state == 'interrupted'; end
      def completed?; @state == 'completed'; end
      def failed?; @state == 'failed'; end

      def mark_running!(at)
        @state = 'running'
        @started_at ||= at
      end

      def mark_interrupted!(at)
        @state = 'interrupted'
        @finished_at = at
      end

      def mark_completed!(at)
        @state = 'completed'
        @finished_at = at
        @last_error = nil
      end

      def mark_failed!(at, error)
        @state = 'failed'
        @finished_at = at
        @last_error = error.to_s
      end

      def to_h
        {
          'id' => @id,
          'archive_id' => @archive_id,
          'archive_name' => @archive_name,
          'base_url' => @base_url,
          'verb' => @verb,
          'metadata_prefix' => @metadata_prefix,
          'set_spec' => @set_spec,
          'label' => @label,
          'max_attempts' => @max_attempts,
          'state' => @state,
          'window' => @window.to_h,
          'created_at' => @created_at,
          'started_at' => @started_at,
          'finished_at' => @finished_at,
          'last_error' => @last_error,
          'token_scope' => token_scope
        }
      end

      def self.from_h(h)
        h = Hash(h)
        new(
          id: h['id'],
          archive_id: h['archive_id'],
          archive_name: h['archive_name'],
          base_url: h['base_url'],
          verb: h['verb'] || 'ListRecords',
          metadata_prefix: h['metadata_prefix'] || 'oai_dc',
          set_spec: h['set_spec'],
          label: h['label'],
          max_attempts: h['max_attempts'] || 3,
          state: h['state'] || 'created',
          created_at: h['created_at'],
          started_at: h['started_at'],
          finished_at: h['finished_at'],
          last_error: h['last_error'],
          window: DateWindow.from_h(h['window'])
        )
      end
    end

    # One query actually handed to the transport layer. Every handoff — initial
    # query, continuation page, and each retry — gets its own immutable record
    # with the exact address and parameter snapshot used. Retries share a
    # logical key with the request they retry but never overwrite the original
    # dispatch.
    class DispatchRecord
      STATUSES = %w[dispatched succeeded failed].freeze
      KINDS = %w[initial continuation retry].freeze

      attr_reader :id, :batch_id, :sequence, :logical_key, :attempt, :kind,
                  :address, :params, :token, :dispatched_at, :status,
                  :page_id, :retry_of_id

      def initialize(id:, batch_id:, sequence:, logical_key:, attempt:, kind:,
                     address:, params: {}, token: nil, dispatched_at:,
                     status: 'dispatched', page_id: nil, retry_of_id: nil)
        @id = id
        @batch_id = batch_id
        @sequence = sequence.to_i
        @logical_key = logical_key
        @attempt = attempt.to_i
        @kind = kind.to_s
        @address = address
        @params = Hash(params).transform_keys(&:to_s).freeze
        @token = token
        @dispatched_at = dispatched_at
        @status = status.to_s
        @page_id = page_id
        @retry_of_id = retry_of_id
      end

      def succeeded!(page_id)
        @status = 'succeeded'
        @page_id = page_id
      end

      def failed!
        @status = 'failed'
      end

      def retry?; @kind == 'retry' || @attempt > 1; end
      def initial?; @kind == 'initial'; end
      def continuation?; @kind == 'continuation'; end

      # OAI vocabulary alias for the continuation credential carried on this
      # dispatch (nil for the initial query).
      alias resumption_token token

      def query_params
        params
      end

      def to_h
        {
          'id' => @id, 'batch_id' => @batch_id, 'sequence' => @sequence,
          'logical_key' => @logical_key, 'attempt' => @attempt, 'kind' => @kind,
          'address' => @address, 'params' => @params, 'token' => @token,
          'dispatched_at' => @dispatched_at, 'status' => @status,
          'page_id' => @page_id, 'retry_of_id' => @retry_of_id
        }
      end

      def self.from_h(h)
        h = Hash(h)
        new(
          id: h['id'], batch_id: h['batch_id'], sequence: h['sequence'],
          logical_key: h['logical_key'], attempt: h['attempt'], kind: h['kind'],
          address: h['address'], params: h['params'] || {}, token: h['token'],
          dispatched_at: h['dispatched_at'], status: h['status'] || 'dispatched',
          page_id: h['page_id'], retry_of_id: h['retry_of_id']
        )
      end
    end

    # An independent record of one failed attempt (including every retry that
    # errored). It keeps the exact address that failed and the error identity so
    # recovery can prove it retried the same old address rather than a mutated
    # period or another archive's token.
    class FailureRecord
      attr_reader :id, :batch_id, :dispatch_id, :sequence, :attempt, :address,
                  :error_class, :message, :detail, :occurred_at, :retryable

      def initialize(id:, batch_id:, dispatch_id:, sequence:, attempt:, address:,
                     error_class:, message:, detail: nil, occurred_at:, retryable: true)
        @id = id
        @batch_id = batch_id
        @dispatch_id = dispatch_id
        @sequence = sequence.to_i
        @attempt = attempt.to_i
        @address = address
        @error_class = error_class
        @message = message
        @detail = detail
        @occurred_at = occurred_at
        @retryable = retryable
      end

      def to_h
        {
          'id' => @id, 'batch_id' => @batch_id, 'dispatch_id' => @dispatch_id,
          'sequence' => @sequence, 'attempt' => @attempt, 'address' => @address,
          'error_class' => @error_class, 'message' => @message, 'detail' => @detail,
          'occurred_at' => @occurred_at, 'retryable' => @retryable
        }
      end

      def self.from_h(h)
        h = Hash(h)
        new(
          id: h['id'], batch_id: h['batch_id'], dispatch_id: h['dispatch_id'],
          sequence: h['sequence'], attempt: h['attempt'], address: h['address'],
          error_class: h['error_class'], message: h['message'], detail: h['detail'],
          occurred_at: h['occurred_at'], retryable: h['retryable']
        )
      end
    end

    # One original entry inside a received page, preserved with its physical
    # occurrence identity and the original XML bytes.
    class EntryRecord
      attr_reader :id, :batch_id, :page_id, :position, :identifier, :datestamp,
                  :header_status, :deleted, :raw_xml, :payload_digest

      def initialize(id:, batch_id:, page_id:, position:, identifier:, datestamp:,
                     header_status: nil, deleted: false, raw_xml: nil, payload_digest: nil)
        @id = id
        @batch_id = batch_id
        @page_id = page_id
        @position = position.to_i
        @identifier = identifier
        @datestamp = datestamp
        @header_status = header_status
        @deleted = deleted
        @raw_xml = raw_xml
        @payload_digest = payload_digest || (raw_xml ? Digest::SHA256.hexdigest(raw_xml) : nil)
      end

      def occurrence(archive_id)
        Occurrence.new(
          archive_id: archive_id,
          identifier: @identifier,
          datestamp: @datestamp,
          payload_digest: @payload_digest
        )
      end

      def to_h
        {
          'id' => @id, 'batch_id' => @batch_id, 'page_id' => @page_id,
          'position' => @position, 'identifier' => @identifier,
          'datestamp' => @datestamp, 'header_status' => @header_status,
          'deleted' => @deleted, 'raw_xml' => @raw_xml,
          'payload_digest' => @payload_digest
        }
      end

      def self.from_h(h)
        h = Hash(h)
        new(
          id: h['id'], batch_id: h['batch_id'], page_id: h['page_id'],
          position: h['position'], identifier: h['identifier'], datestamp: h['datestamp'],
          header_status: h['header_status'], deleted: h['deleted'],
          raw_xml: h['raw_xml'], payload_digest: h['payload_digest']
        )
      end
    end

    # The real page obtained from the transport. This is a receipt of what was
    # actually received, distinct from the dispatch that requested it and from
    # any retry records. The token is stored exactly as returned; paging
    # decisions use its presence, never the number of entries.
    class PageRecord
      attr_reader :id, :batch_id, :dispatch_id, :page_no, :received_at,
                  :http_status, :raw_xml, :token, :token_attributes, :entries

      def initialize(id:, batch_id:, dispatch_id:, page_no:, received_at:,
                      token: nil, token_attributes: {}, raw_xml: nil,
                      http_status: 200, entries: [])
        @id = id
        @batch_id = batch_id
        @dispatch_id = dispatch_id
        @page_no = page_no.to_i
        @received_at = received_at
        @token = token.nil? ? nil : token.to_s
        @token_attributes = Hash(token_attributes).transform_keys(&:to_s)
        @raw_xml = raw_xml
        @http_status = http_status
        @entries = entries.freeze
      end

      # A non-empty continuation credential actually came back.
      def token?
        !@token.nil? && !@token.empty?
      end

      # OAI vocabulary alias.
      alias resumption_token token

      def entry_count
        @entries.length
      end

      def empty?
        @entries.empty?
      end

      # Spec-correct end condition: no usable resumption token, regardless of
      # whether the page carried new entries.
      def last_page?
        !token?
      end

      # The tricky case called out in the requirements: an actually empty page
      # that still carries a continuation credential must keep paging.
      def empty_with_continuation?
        empty? && token?
      end

      # The opposite tricky case: new entries on the final page.
      def entries_on_last_page?
        !empty? && last_page?
      end

      def token_cursor
        @token_attributes['cursor']
      end

      def complete_list_size
        value = @token_attributes['completeListSize']
        value.nil? ? nil : value.to_i
      end

      def to_h
        {
          'id' => @id, 'batch_id' => @batch_id, 'dispatch_id' => @dispatch_id,
          'page_no' => @page_no, 'received_at' => @received_at,
          'http_status' => @http_status, 'token' => @token,
          'token_attributes' => @token_attributes, 'raw_xml' => @raw_xml,
          'entries' => @entries.map(&:to_h)
        }
      end

      def self.from_h(h)
        h = Hash(h)
        entries = Array(h['entries']).map { |entry_h| EntryRecord.from_h(entry_h) }
        new(
          id: h['id'], batch_id: h['batch_id'], dispatch_id: h['dispatch_id'],
          page_no: h['page_no'], received_at: h['received_at'], token: h['token'],
          token_attributes: h['token_attributes'] || {}, raw_xml: h['raw_xml'],
          http_status: h['http_status'] || 200, entries: entries
        )
      end
    end

    # A downstream acknowledgement for one original entry in one business
    # batch. It keeps both the physical occurrence (archive/identifier/
    # datestamp/content digest) and the business batch; confirming an occurrence
    # in batch A never confirms the same physical record seen in batch B.
    class ConfirmationRecord
      attr_reader :id, :batch_id, :entry_id, :occurrence, :receipt_id,
                  :receipt, :source, :confirmed_at

      def initialize(id:, batch_id:, entry_id:, occurrence:, receipt: nil,
                     receipt_id: nil, source: 'downstream', confirmed_at:)
        @id = id
        @batch_id = batch_id.to_s
        @entry_id = entry_id
        @occurrence = occurrence.is_a?(Occurrence) ? occurrence : Occurrence.from_h(occurrence)
        @receipt = JsonValue.normalize(receipt)
        @receipt_id = receipt_id || extract_receipt_id(@receipt)
        @source = source.to_s
        @confirmed_at = confirmed_at
      end

      def to_h
        {
          'id' => @id, 'batch_id' => @batch_id, 'entry_id' => @entry_id,
          'occurrence' => @occurrence.to_h, 'receipt_id' => @receipt_id,
          'receipt' => @receipt, 'source' => @source, 'confirmed_at' => @confirmed_at
        }
      end

      def self.from_h(h)
        h = Hash(h)
        new(
          id: h['id'], batch_id: h['batch_id'], entry_id: h['entry_id'],
          occurrence: h['occurrence'], receipt: h['receipt'], receipt_id: h['receipt_id'],
          source: h['source'] || 'downstream', confirmed_at: h['confirmed_at']
        )
      end

      private

      def extract_receipt_id(receipt)
        return receipt.to_s if receipt.is_a?(String) && !receipt.empty?
        return receipt['id'].to_s if receipt.is_a?(Hash) && receipt.key?('id')
        return receipt['receipt_id'].to_s if receipt.is_a?(Hash) && receipt.key?('receipt_id')
        nil
      end
    end

    # Projection of where a batch still stands after segmented receipt and error
    # recovery. Derived from the ledger rather than stored as mutable paging
    # state, so reopening always reports the truth of recorded receipts.
    class Cursor
      attr_reader :batch_id, :page_count, :last_page_no, :last_token,
                  :last_token_attributes, :completed, :failed_dispatch_id,
                  :pending_retry, :next_page_no

      def initialize(batch_id:, page_count:, last_page_no:, last_token:,
                     last_token_attributes:, completed:, failed_dispatch_id: nil,
                     pending_retry: false)
        @batch_id = batch_id
        @page_count = page_count
        @last_page_no = last_page_no
        @last_token = last_token
        @last_token_attributes = last_token_attributes || {}
        @completed = completed
        @failed_dispatch_id = failed_dispatch_id
        @pending_retry = pending_retry
        @next_page_no = page_count + 1
      end

      # The credential the next continuation dispatch must carry, scoped to this
      # batch. Nil when the chain is finished or the next step is the initial
      # query (page 1).
      def continuation_token
        @last_token
      end

      def to_h
        {
          'batch_id' => @batch_id, 'page_count' => @page_count,
          'last_page_no' => @last_page_no, 'last_token' => @last_token,
          'last_token_attributes' => @last_token_attributes, 'completed' => @completed,
          'failed_dispatch_id' => @failed_dispatch_id, 'pending_retry' => @pending_retry,
          'next_page_no' => @next_page_no, 'continuation_token' => continuation_token
        }
      end
    end
  end
end
