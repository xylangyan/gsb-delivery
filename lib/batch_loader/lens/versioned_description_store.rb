# frozen_string_literal: true

class BatchLoader
  module Lens
    class VersionedDescriptionStore
      Version = Struct.new(:number, :dedicated, :defaults, :published_at, keyword_init: true)
      Change = Struct.new(:key, :from, :to, :kind, keyword_init: true)
      ChangeSet = Struct.new(:dedicated, :defaults, keyword_init: true)
      Ticket = Struct.new(:id, :batch_id, :source, :version, :key, :status, :value, keyword_init: true)
      Fetch = Struct.new(:found, :value, :ticket_id, keyword_init: true) do
        def found?
          found
        end
      end
      Inflight = Struct.new(:mutex, :condition, :ticket, keyword_init: true)

      class UnknownVersionError < StandardError; end

      ABSENT = Object.new.freeze

      def initialize
        @data_mutex = Mutex.new
        @gate_mutex = Mutex.new
        @gate_cv = ConditionVariable.new
        @paused = false
        @versions = []
        @changes = {}
        @tickets = []
        @inflight = {}
        @next_ticket_id = 0
        @next_batch_id = 0
      end

      def publish_version(dedicated:, defaults:)
        @data_mutex.synchronize do
          number = @versions.size + 1
          dedicated_hash = deep_freeze_hash(dedicated)
          defaults_hash = deep_freeze_hash(defaults)
          previous = @versions.last

          @changes[number] = ChangeSet.new(
            dedicated: diff(previous&.dedicated, dedicated_hash),
            defaults: diff(previous&.defaults, defaults_hash)
          ).freeze
          @versions << Version.new(
            number: number,
            dedicated: dedicated_hash,
            defaults: defaults_hash,
            published_at: Time.now
          ).freeze
          number
        end
      end

      def current_version_number
        @data_mutex.synchronize { @versions.last&.number }
      end

      def version(number)
        @data_mutex.synchronize do
          snapshot = @versions.find { |candidate| candidate.number == number }
          raise UnknownVersionError, "unknown version #{number.inspect}" unless snapshot
          snapshot
        end
      end

      def current_version
        version(current_version_number)
      end

      def changes_for(number)
        @data_mutex.synchronize do
          raise UnknownVersionError, "unknown version #{number.inspect}" unless @changes.key?(number)
          @changes[number]
        end
      end

      def changes_between(from_number, to_number)
        @data_mutex.synchronize do
          dedicated = []
          defaults = []
          ((from_number + 1)..to_number).each do |number|
            change_set = @changes.fetch(number)
            dedicated.concat(change_set.dedicated)
            defaults.concat(change_set.defaults)
          end
          ChangeSet.new(dedicated: dedicated.freeze, defaults: defaults.freeze).freeze
        end
      end

      def fetch_dedicated(version:, station:, lens:, batch_id: nil)
        fetch_one(:dedicated, version, [station, lens], batch_id) do |snapshot|
          key = [station, lens]
          snapshot.dedicated.key?(key) ? snapshot.dedicated.fetch(key) : ABSENT
        end
      end

      def fetch_default(version:, station:, batch_id: nil)
        fetch_one(:default, version, station, batch_id) do |snapshot|
          snapshot.defaults.key?(station) ? snapshot.defaults.fetch(station) : ABSENT
        end
      end

      def pause!
        @gate_mutex.synchronize { @paused = true }
      end

      def resume!
        @gate_mutex.synchronize do
          @paused = false
          @gate_cv.broadcast
        end
      end

      def paused?
        @gate_mutex.synchronize { @paused }
      end

      def tickets
        @data_mutex.synchronize { @tickets.dup.freeze }
      end

      def ticket(id)
        @data_mutex.synchronize { @tickets.find { |candidate| candidate.id == id } }
      end

      def next_batch_id
        @data_mutex.synchronize { @next_batch_id += 1 }
      end

      private

      def fetch_one(source, version_number, key, batch_id, &resolver)
        snapshot = version(version_number)
        inflight_key = [source, version_number, key]

        owner = false
        entry = @data_mutex.synchronize do
          existing = @inflight[inflight_key]
          if existing
            existing
          else
            owner = true
            ticket = Ticket.new(
              id: @next_ticket_id += 1,
              batch_id: batch_id,
              source: source,
              version: version_number,
              key: key,
              status: :pending,
              value: nil
            )
            @tickets << ticket
            created = Inflight.new(mutex: Mutex.new, condition: ConditionVariable.new, ticket: ticket)
            @inflight[inflight_key] = created
            created
          end
        end

        if owner
          fulfill_owner(entry, inflight_key, snapshot, &resolver)
        else
          join_inflight(entry)
        end
      end

      def fulfill_owner(entry, inflight_key, snapshot, &resolver)
        wait_while_paused
        raw = resolver.call(snapshot)
        found = raw != ABSENT

        @data_mutex.synchronize do
          entry.ticket.status = found ? :fulfilled : :missed
          entry.ticket.value = found ? raw : nil
          entry.ticket.freeze
          @inflight.delete(inflight_key)
        end
        entry.mutex.synchronize { entry.condition.broadcast }

        Fetch.new(found: found, value: found ? raw : nil, ticket_id: entry.ticket.id)
      end

      def join_inflight(entry)
        wait_while_paused
        entry.mutex.synchronize do
          entry.condition.wait(entry.mutex) while entry.ticket.status == :pending
        end
        ticket = entry.ticket
        Fetch.new(found: ticket.status == :fulfilled, value: ticket.value, ticket_id: ticket.id)
      end

      def wait_while_paused
        @gate_mutex.synchronize do
          @gate_cv.wait(@gate_mutex) while @paused
        end
      end

      def deep_freeze_hash(hash)
        hash.each_with_object({}) do |(key, value), memo|
          memo[deep_freeze(key)] = deep_freeze(value)
        end.freeze
      end

      def deep_freeze(value)
        case value
        when String
          value.dup.freeze
        when Array
          value.map { |item| deep_freeze(item) }.freeze
        when Hash
          deep_freeze_hash(value)
        else
          value
        end
      end

      def diff(previous, current)
        previous ||= {}
        (previous.keys | current.keys).sort_by(&:inspect).filter_map do |key|
          next if previous.key?(key) && current.key?(key) && previous.fetch(key).eql?(current.fetch(key))

          kind = if !previous.key?(key)
                   :added
                 elsif !current.key?(key)
                   :removed
                 else
                   :updated
                 end
          Change.new(
            key: key,
            from: previous[key],
            to: current[key],
            kind: kind
          ).freeze
        end.freeze
      end
    end
  end
end
