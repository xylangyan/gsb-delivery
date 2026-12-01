# frozen_string_literal: true

require "monitor"

class BatchLoader
  # Optional "bulk receiving" mode for BatchLoader.
  #
  # Data is fetched for a whole group (library + version) at once.  The local
  # source answers one page at a time and finally sends a seal containing the
  # complete set of page numbers for that read.  No ticket is delivered until
  # the seal has arrived and every page named by it has been received.
  class Paged
    class Error < StandardError; end

    # Raised while a round is still open, incomplete, or waiting for retry.
    class NotReady < Error; end

    # Raised by proxies that witnessed a failed read.  A subsequent #value or
    # #resolve on the same proxy starts a new read with a fresh read number.
    class Failed < NotReady
      attr_reader :reason

      def initialize(message = nil, reason: nil)
        @reason = reason
        super(message || (reason.respond_to?(:message) ? reason.message : "the paged read failed"))
      end
    end

    # Raised when two different payloads claim the same page number in one
    # read.  Such a round is never sealed or delivered.
    class Conflicted < NotReady
      attr_reader :page_number

      def initialize(page_number = nil)
        @page_number = page_number
        super("page #{page_number.inspect} was received with different content")
      end
    end

    class Page
      attr_reader :library, :version, :read_number, :page_number, :rows

      def initialize(library:, version:, read_number:, page_number:, rows: [])
        @library = Paged.deep_copy(library)
        @version = Paged.deep_copy(version)
        @read_number = Paged.deep_copy(read_number)
        @page_number = page_number
        @rows = Paged.deep_copy(Array(rows))
        freeze
      end

      def self.from(value)
        return value if value.is_a?(Page)

        data = Paged.event_hash(value)
        new(
          library: Paged.fetch(data, :library, :stack, :source, :warehouse, nil),
          version: Paged.fetch(data, :version, :revision, :edition, nil),
          read_number: Paged.fetch(data, :read_number, :read_id, :request_id, :round, nil),
          page_number: Paged.fetch(data, :page_number, :page, :number, :index),
          rows: Paged.fetch(data, :rows, :items, :details, :entries, :records, [])
        )
      end

      def to_h
        {library: library, version: version, read_number: read_number, page_number: page_number, rows: rows}
      end

      def ==(other)
        other.is_a?(Page) &&
          library == other.library &&
          version == other.version &&
          read_number == other.read_number &&
          page_number == other.page_number &&
          rows == other.rows
      end
      alias eql? ==

      def hash
        [library, version, read_number, page_number, rows].hash
      end
    end

    class Seal
      attr_reader :library, :version, :read_number, :page_numbers

      def initialize(library:, version:, read_number:, page_numbers:)
        @library = Paged.deep_copy(library)
        @version = Paged.deep_copy(version)
        @read_number = Paged.deep_copy(read_number)
        @page_numbers = Paged.deep_copy(Array(page_numbers)).uniq
        freeze
      end

      def self.from(value)
        return value if value.is_a?(Seal)

        data = Paged.event_hash(value)
        new(
          library: Paged.fetch(data, :library, :stack, :source, :warehouse, nil),
          version: Paged.fetch(data, :version, :revision, :edition, nil),
          read_number: Paged.fetch(data, :read_number, :read_id, :request_id, :round, nil),
          page_numbers: Paged.fetch(data, :page_numbers, :pages, :page_set, :sealed_pages)
        )
      end

      def to_h
        {library: library, version: version, read_number: read_number, page_numbers: page_numbers}
      end
    end

    class Failure
      attr_reader :library, :version, :read_number, :reason

      def initialize(library:, version:, read_number:, reason: nil)
        @library = Paged.deep_copy(library)
        @version = Paged.deep_copy(version)
        @read_number = Paged.deep_copy(read_number)
        @reason = reason
        freeze
      end

      def self.from(value)
        return value if value.is_a?(Failure)

        data = Paged.event_hash(value)
        new(
          library: Paged.fetch(data, :library, :stack, :source, :warehouse, nil),
          version: Paged.fetch(data, :version, :revision, :edition, nil),
          read_number: Paged.fetch(data, :read_number, :read_id, :request_id, :round, nil),
          reason: Paged.fetch(data, :reason, :error, :exception, nil)
        )
      end

      def to_h
        {library: library, version: version, read_number: read_number, reason: reason}
      end
    end

    # Handed to a source for one read.  It identifies the group and the tickets
    # being requested and offers helpers for sending notifications back.
    class Request
      attr_reader :manager, :round, :library, :version, :read_number, :tickets

      def initialize(manager:, round:)
        @manager = manager
        @round = round
        @library = round.library
        @version = round.version
        @read_number = round.read_number
        @tickets = round.tickets.dup.freeze
      end

      alias items tickets
      alias keys tickets

      def page(page_number = nil, rows = nil, **options)
        manager.receive_page(
          options.merge(
            page_number: page_number.nil? ? Paged.fetch(options, :page_number, :page, :number, :index, nil) : page_number,
            rows: rows.nil? ? Paged.fetch(options, :rows, :items, :details, :entries, :records, []) : rows,
            library: Paged.fetch(options, :library, :stack, :source, :warehouse, library),
            version: Paged.fetch(options, :version, :revision, :edition, version),
            read_number: Paged.fetch(options, :read_number, :read_id, :request_id, :round, read_number)
          )
        )
      end
      alias push_page page
      alias deliver_page page
      alias send_page page

      def seal(page_numbers = nil, **options)
        manager.receive_seal(
          {
            library: Paged.fetch(options, :library, :stack, :source, :warehouse, library),
            version: Paged.fetch(options, :version, :revision, :edition, version),
            read_number: Paged.fetch(options, :read_number, :read_id, :request_id, :round, read_number),
            page_numbers: page_numbers.nil? ? Paged.fetch(options, :page_numbers, :pages, :page_set, :sealed_pages) : page_numbers
          }
        )
      end
      alias push_seal seal
      alias deliver_seal seal
      alias send_seal seal

      def fail(reason = nil, **options)
        manager.receive_failure(
          library: Paged.fetch(options, :library, :stack, :source, :warehouse, library),
          version: Paged.fetch(options, :version, :revision, :edition, version),
          read_number: Paged.fetch(options, :read_number, :read_id, :request_id, :round, read_number),
          reason: options.key?(:reason) ? options[:reason] : reason
        )
      end
      alias failure fail
      alias push_failure fail
      alias send_failure fail
    end

    # Manual, in-process source.  Every expansion is recorded but not answered
    # automatically, which lets a caller interleave the east and west stores,
    # delay old pages, and inspect exactly which tickets were sent together.
    class ManualSource
      attr_reader :requests

      def initialize(read_numbers: nil)
        @requests = []
        @latest = {}
        @counts = Hash.new(0)
        @queue = []
        @read_numbers = read_numbers
        @manager = nil
      end

      def attach(manager)
        @manager = manager
        self
      end

      def next_read_number(library:, version:)
        key = [library, version]
        @counts[key] += 1

        case @read_numbers
        when Proc
          @read_numbers.call(library: library, version: version, attempt: @counts[key])
        when Hash
          @read_numbers[key] || @counts[key]
        else
          @counts[key]
        end
      end

      def read(request, &emit)
        @requests << request
        @latest[[request.library, request.version]] = request
        nil
      end

      def batches
        @requests.map(&:tickets)
      end
      alias sent_batches batches
      alias sends batches

      def last_request(library: nil, version: nil)
        return @requests.last if library.nil? && version.nil?

        @requests.reverse.find do |request|
          (library.nil? || request.library == library) &&
            (version.nil? || request.version == version)
        end
      end

      def page(page = nil, rows = nil, **options)
        event =
          if page.is_a?(Hash)
            page.merge(options)
          elsif page.is_a?(Array) && rows.nil?
            options.merge(rows: page)
          else
            options.dup.tap do |candidate|
              candidate[:page_number] = page unless page.nil?
              candidate[:rows] = rows unless rows.nil?
            end
          end
        dispatch(:receive_page, event)
      end
      alias push_page page
      alias deliver_page page
      alias send_page page

      def seal(page_numbers = nil, **options)
        event =
          if page_numbers.is_a?(Hash)
            page_numbers.merge(options)
          else
            options.dup.tap do |candidate|
              candidate[:page_numbers] = page_numbers unless page_numbers.nil?
            end
          end
        dispatch(:receive_seal, event)
      end
      alias push_seal seal
      alias deliver_seal seal
      alias send_seal seal

      def failure(reason = nil, **options)
        event =
          if reason.is_a?(Hash)
            reason.merge(options)
          else
            options.dup.tap { |candidate| candidate[:reason] = reason unless reason.nil? }
          end
        dispatch(:receive_failure, event)
      end
      alias fail failure
      alias push_failure failure
      alias deliver_failure failure
      alias send_failure failure

      def enqueue(event)
        @queue << event
        self
      end
      alias enqueue_event enqueue

      def enqueue_page(page = nil, rows = nil, **options)
        event =
          if page.is_a?(Hash)
            page.merge(options)
          elsif page.is_a?(Array) && rows.nil?
            options.merge(rows: page)
          else
            options.dup.tap do |candidate|
              candidate[:page_number] = page unless page.nil?
              candidate[:rows] = rows unless rows.nil?
            end
          end
        enqueue(kind: :receive_page, payload: event)
      end

      def enqueue_seal(page_numbers = nil, **options)
        event =
          if page_numbers.is_a?(Hash)
            page_numbers.merge(options)
          else
            options.dup.tap do |candidate|
              candidate[:page_numbers] = page_numbers unless page_numbers.nil?
            end
          end
        enqueue(kind: :receive_seal, payload: event)
      end

      def enqueue_failure(reason = nil, **options)
        event =
          if reason.is_a?(Hash)
            reason.merge(options)
          else
            options.dup.tap { |candidate| candidate[:reason] = reason unless reason.nil? }
          end
        enqueue(kind: :receive_failure, payload: event)
      end

      def queued
        @queue.dup
      end

      def advance(count = nil)
        count = @queue.size if count.nil?
        count.times do
          event = @queue.shift
          break unless event

          if event.is_a?(Hash) && event.key?(:kind) && event.key?(:payload)
            dispatch(event[:kind], event[:payload])
          else
            dispatch(:receive, event)
          end
        end
        self
      end

      def reset
        @requests.clear
        @latest.clear
        @counts.clear
        @queue.clear
        self
      end

      private

      def dispatch(method_name, event)
        raise ArgumentError, "Please attach this source to a BatchLoader::Paged first" unless @manager

        scope_event(event)
        if method_name == :receive
          @manager.receive(event)
        else
          @manager.public_send(method_name, event)
        end
      end

      def scope_event(event)
        request = request_for(event)
        return event unless request

        event[:library] = request.library if Paged.fetch(event, :library, :stack, :source, :warehouse, nil).nil?
        event[:version] = request.version if Paged.fetch(event, :version, :revision, :edition, nil).nil?
        if Paged.fetch(event, :read_number, :read_id, :request_id, :round, nil).nil?
          event[:read_number] = request.read_number
        end
        event
      end

      def request_for(event)
        library = Paged.fetch(event, :library, :stack, :source, :warehouse, nil)
        version = Paged.fetch(event, :version, :revision, :edition, nil)
        return @latest[[library, version]] if library || version

        @latest.values.last || @requests.last
      end
    end

    class Round
      attr_reader :group, :library, :version, :read_number, :tickets,
                  :pages, :expected_page_numbers, :conflict_page, :failure_reason

      def initialize(group:, read_number:, tickets:)
        @group = group
        @library = group.library
        @version = group.version
        @read_number = read_number
        @tickets = tickets.freeze
        @pages = {}
        @expected_page_numbers = nil
        @conflict_page = nil
        @failure_reason = nil
        @sealed = false
        @committed = false
        @abandoned = false
      end

      def include_ticket?(ticket)
        tickets.include?(ticket)
      end

      def sealed?
        @sealed
      end

      def committed?
        @committed
      end

      def abandoned?
        @abandoned
      end

      def failed?
        !failure_reason.nil?
      end

      def conflicted?
        !conflict_page.nil?
      end

      def usable?
        !abandoned? && !committed? && !failed? && !conflicted?
      end

      def receive_page(page)
        return false unless usable?
        return false unless page.library == library && page.version == version
        return false if sealed? && !expected_page_numbers.include?(page.page_number)

        existing = pages[page.page_number]
        if existing
          return false if existing.rows == page.rows

          @conflict_page = page.page_number
          return false
        end

        pages[page.page_number] = page
        true
      end

      def receive_seal(page_numbers)
        return false unless usable?

        normalized = Array(page_numbers).uniq
        if expected_page_numbers && expected_page_numbers != normalized
          @conflict_page = :seal
          return false
        end

        @expected_page_numbers = normalized
        @sealed = true
        pages.delete_if { |number, _page| !normalized.include?(number) }
        true
      end

      def fail(reason)
        return false if committed? || abandoned?

        @failure_reason = reason
        true
      end

      def abandon
        @abandoned = true
      end

      def commit
        @committed = true
      end

      def complete?
        return false unless sealed? && usable?
        return false unless page_numbers.size == expected_page_numbers.size

        page_numbers.all? { |number| expected_page_numbers.include?(number) }
      end

      def page_numbers
        pages.keys
      end

      def ordered_page_numbers
        page_numbers.sort_by { |number| number.is_a?(Numeric) ? [0, number] : [1, number.to_s] }
      end
    end

    class Group
      attr_reader :library, :version, :results, :proxies, :used_read_numbers
      attr_accessor :active_round, :next_read_number, :last_failure, :last_conflict

      def initialize(library, version)
        @library = library
        @version = version
        @results = {}
        @proxies = []
        @active_round = nil
        @next_read_number = 0
        @used_read_numbers = {}
        @last_failure = nil
        @last_conflict = nil
      end

      def committed?(ticket)
        results.key?(ticket)
      end

      def pending_tickets
        proxies.map(&:ticket).uniq.reject { |ticket| committed?(ticket) }
      end
    end

    # Lazy value returned by Paged#for.  #value (and #sync/#resolve/#__sync)
    # are the public value actions.  Any other method is delegated to the
    # delivered array once it is available.
    class Proxy
      attr_reader :manager, :ticket, :library, :version
      attr_accessor :observed_read

      def initialize(manager:, ticket:, library:, version:)
        @manager = manager
        @ticket = ticket
        @library = library
        @version = version
        @observed_read = nil
      end

      def value
        manager.resolve(self)
      end

      alias sync value
      alias resolve value
      alias __sync value
      alias to_a value
      alias to_ary value
      alias details value
      alias result value

      def ready?
        manager.ready?(self)
      end

      def pending?
        !ready?
      end

      def inspect
        value
      rescue NotReady => error
        "#<BatchLoader::Paged::Proxy ticket=#{ticket.inspect} library=#{library.inspect} version=#{version.inspect} state=#{error.class.name.split('::').last.downcase}>"
      end

      def ==(other)
        other.is_a?(Proxy) ? value == other.value : value == other
      end

      def eql?(other)
        self == other
      end

      def hash
        ticket.hash
      end

      def method_missing(method_name, *args, **kwargs, &block)
        value.public_send(method_name, *args, **kwargs, &block)
      end

      def respond_to_missing?(method_name, include_private = false)
        value.respond_to?(method_name, include_private)
      rescue NotReady
        false
      end
    end

    class << self
      def for_source(source, library: nil, version: nil, ticket: nil, detail: nil, empty_value: [].freeze, options: {})
        key = [source.object_id, library, version, ticket, detail, empty_value, options]
        mutex.synchronize do
          managers[key] ||= new(
            source: source,
            library: library,
            version: version,
            ticket: ticket,
            detail: detail,
            empty_value: empty_value
          )
        end
      end

      def clear!
        mutex.synchronize { managers.clear }
      end
      alias reset! clear!

      def page(**options)
        Page.new(**options)
      end

      def seal(**options)
        Seal.new(**options)
      end

      def failure(**options)
        Failure.new(**options)
      end

      def event_hash(value)
        return value if value.is_a?(Hash)
        return value.to_h if value.respond_to?(:to_h)

        raise ArgumentError, "Expected a Hash-like paged event, got #{value.class}"
      end

      # Fetch the first present key, or the last argument as the default.
      def fetch(hash, *keys)
        default = keys.last
        keys[0...-1].each do |key|
          return hash[key] if hash.key?(key)
          return hash[key.to_s] if hash.key?(key.to_s)
        end
        default
      end

      def deep_copy(value)
        case value
        when Hash
          value.each_with_object({}) do |(key, item), copy|
            copy[deep_copy(key)] = deep_copy(item)
          end.freeze
        when Array
          value.map { |item| deep_copy(item) }.freeze
        when String
          value.dup.freeze
        else
          value
        end
      end

      private

      def managers
        @managers ||= {}
      end

      def mutex
        @mutex ||= Mutex.new
      end
    end

    attr_reader :source, :groups

    def initialize(source: nil, library: nil, version: nil, ticket: nil, detail: nil, empty_value: [].freeze, &source_block)
      if source.nil?
        raise ArgumentError, "Please provide a paged source or a source block" unless source_block

        source = source_block
      end

      @source = source
      @ticket_reader = ticket
      @detail_reader = detail
      @default_library = library
      @default_version = version
      @empty_value = empty_value
      @groups = {}
      @rounds = {}
      @monitor = Monitor.new
      @source.attach(self) if @source.respond_to?(:attach)
    end

    def for(ticket, library: @default_library, version: @default_version)
      @monitor.synchronize do
        group = group_for(library, version)
        proxy = Proxy.new(manager: self, ticket: ticket, library: library, version: version)
        group.proxies << proxy
        proxy
      end
    end
    alias register for
    alias load for
    alias add for
    alias proxy for

    def requests
      @source.respond_to?(:requests) ? @source.requests : []
    end

    def receive_page(event)
      page = Page.from(event)
      @monitor.synchronize do
        round = active_round_for(page.library, page.version, page.read_number)
        next false unless round

        changed = round.receive_page(page)
        mark_conflict(round) if round.conflicted?
        finish(round) if round.complete?
        changed
      end
    end
    alias page receive_page
    alias push_page receive_page
    alias deliver_page receive_page

    def receive_seal(event)
      seal = Seal.from(event)
      @monitor.synchronize do
        round = active_round_for(seal.library, seal.version, seal.read_number)
        next false unless round

        changed = round.receive_seal(seal.page_numbers)
        mark_conflict(round) if round.conflicted?
        finish(round) if round.complete?
        changed
      end
    end
    alias seal receive_seal
    alias push_seal receive_seal
    alias deliver_seal receive_seal

    def receive_failure(event)
      failure = Failure.from(event)
      @monitor.synchronize do
        round = active_round_for(failure.library, failure.version, failure.read_number)
        next false unless round

        round.fail(failure.reason)
        abandon_round(round)
        true
      end
    end
    alias failure receive_failure
    alias fail receive_failure
    alias push_failure receive_failure
    alias deliver_failure receive_failure

    def receive(event)
      if page_event?(event)
        receive_page(event)
      elsif seal_event?(event)
        receive_seal(event)
      elsif failure_event?(event)
        receive_failure(event)
      else
        raise ArgumentError, "Unknown paged event: #{event.inspect}"
      end
    end

    def ready?(proxy)
      @monitor.synchronize do
        group_for(proxy.library, proxy.version).committed?(proxy.ticket)
      end
    end
    alias __ready? ready?

    def resolve(proxy)
      @monitor.synchronize do
        group = group_for(proxy.library, proxy.version)

        return group.results[proxy.ticket] if group.committed?(proxy.ticket)

        round = group.active_round
        if round
          return resolve_open_round(proxy, group, round)
        end

        if (failure = group.last_failure)
          raise_failure!(proxy, group, failure) if proxy.observed_read != failure.read_number
        end

        if (conflict = group.last_conflict)
          raise_conflict!(proxy, group, conflict) if proxy.observed_read != conflict.read_number
        end

        round = start_round(group)

        return group.results[proxy.ticket] if group.committed?(proxy.ticket)

        if (failure = group.last_failure)
          raise_failure!(proxy, group, failure) if proxy.observed_read != failure.read_number
        end

        if (conflict = group.last_conflict)
          raise_conflict!(proxy, group, conflict) if proxy.observed_read != conflict.read_number
        end

        return resolve_open_round(proxy, group, round) if round

        raise NotReady, "the paged read has not been sealed and completed yet"
      end
    end
    alias __resolve resolve

    def retry(library: @default_library, version: @default_version)
      @monitor.synchronize do
        group = group_for(library, version)
        group.last_failure = nil
        group.last_conflict = nil
        group.proxies.each { |proxy| proxy.observed_read = nil }
        true
      end
    end
    alias retry! retry

    private

    def group_for(library, version)
      @groups[[library, version]] ||= Group.new(library, version)
    end

    def resolve_open_round(proxy, group, round)
      if round.complete?
        finish(round)
        return group.results[proxy.ticket]
      end

      if round.failed?
        raise_failure!(proxy, group, round)
      elsif round.conflicted?
        raise_conflict!(proxy, group, round)
      elsif round.include_ticket?(proxy.ticket)
        raise NotReady, "the paged read is not sealed and complete yet"
      else
        raise NotReady, "another paged read is still open for this library and version"
      end
    end

    def start_round(group)
      tickets = group.pending_tickets
      return nil if tickets.empty?

      read_number = allocate_read_number(group)
      round = Round.new(group: group, read_number: read_number, tickets: tickets)
      group.active_round = round
      @rounds[[group.library, group.version, read_number]] = round

      request = Request.new(manager: self, round: round)
      dispatch(request)
      round
    end

    def allocate_read_number(group)
      candidate =
        if @source.respond_to?(:next_read_number)
          begin
            @source.next_read_number(library: group.library, version: group.version)
          rescue ArgumentError
            @source.next_read_number(group.library, group.version)
          end
        end

      group.next_read_number += 1
      candidate = group.next_read_number if candidate.nil?

      while group.used_read_numbers[candidate]
        group.next_read_number += 1
        candidate = group.next_read_number
      end

      group.used_read_numbers[candidate] = true
      candidate
    end

    def dispatch(request)
      events =
        if @source.respond_to?(:read)
          read_source(request)
        elsif @source.respond_to?(:call)
          @source.call(request) { |event| receive(event) }
        elsif @source.respond_to?(:fetch)
          @source.fetch(
            library: request.library,
            version: request.version,
            read_number: request.read_number,
            tickets: request.tickets
          ) { |event| receive(event) }
        else
          raise ArgumentError, "The paged source must respond to #read, #call or #fetch"
        end

      consume(events)
    rescue StandardError => error
      round = request.round
      round.fail(error)
      abandon_round(round)
    end

    def read_source(request)
      begin
        @source.read(request) { |event| receive(event) }
      rescue ArgumentError => error
        raise unless error.message.include?("wrong number of arguments")

        @source.read(request)
      end
    end

    def consume(events)
      return if events.nil?

      if events.is_a?(Hash) || events.is_a?(Page) || events.is_a?(Seal) || events.is_a?(Failure)
        receive(events)
      elsif events.respond_to?(:each)
        events.each { |event| receive(event) }
      end
    end

    def finish(round)
      group = round.group
      details = Hash.new { |hash, key| hash[key] = [] }

      round.ordered_page_numbers.each do |page_number|
        round.pages[page_number].rows.each do |row|
          ticket = ticket_from(row)
          next unless round.tickets.include?(ticket)

          details[ticket] << detail_from(row)
        end
      end

      round.tickets.each do |ticket|
        rows = details.key?(ticket) ? details[ticket] : Paged.deep_copy(@empty_value)
        group.results[ticket] = Paged.deep_copy(rows).freeze
      end

      round.commit
      group.active_round = nil
      group.last_failure = nil
      group.last_conflict = nil
      true
    end

    def abandon_round(round)
      round.abandon
      group = round.group
      group.active_round = nil
      group.last_failure = round if round.failed?
      group.last_conflict = round if round.conflicted?
    end

    def mark_conflict(round)
      round.abandon
      group = round.group
      group.active_round = nil
      group.last_conflict = round
    end

    def raise_failure!(proxy, group, round)
      group.last_failure = round
      proxy.observed_read = round.read_number if proxy
      reason = round.failure_reason
      message = reason.respond_to?(:message) ? reason.message : reason
      raise Failed.new(message, reason: reason)
    end

    def raise_conflict!(proxy, group, round)
      group.last_conflict = round
      proxy.observed_read = round.read_number if proxy
      raise Conflicted.new(round.conflict_page)
    end

    def active_round_for(library, version, read_number)
      round = @rounds[[library, version, read_number]]
      return nil unless round
      return nil unless group_for(library, version).active_round.equal?(round)

      round
    end

    def ticket_from(row)
      if @ticket_reader
        @ticket_reader.call(row)
      elsif row.is_a?(Array) && row.length >= 2
        row[0]
      elsif row.is_a?(Hash)
        Paged.fetch(row, :ticket, :item, :key, :ticket_id, :order, :id, nil)
      elsif row.respond_to?(:ticket)
        row.ticket
      elsif row.respond_to?(:item)
        row.item
      elsif row.respond_to?(:key)
        row.key
      else
        row
      end
    end

    def detail_from(row)
      if @detail_reader
        @detail_reader.call(row)
      elsif row.is_a?(Array) && row.length >= 2
        row[1]
      elsif row.is_a?(Hash)
        Paged.fetch(row, :value, :detail, :payload, :data, :record, :row, row)
      else
        row
      end
    end

    def page_event?(event)
      return true if event.is_a?(Page)
      return false unless hash_like?(event)

      data = Paged.event_hash(event)
      !Paged.fetch(data, :page_number, :page, :number, :index, nil).nil?
    end

    def seal_event?(event)
      return true if event.is_a?(Seal)
      return false unless hash_like?(event)

      data = Paged.event_hash(event)
      Paged.fetch(data, :page_number, :page, :number, :index, nil).nil? &&
        !Paged.fetch(data, :page_numbers, :pages, :page_set, :sealed_pages, nil).nil?
    end

    def failure_event?(event)
      return true if event.is_a?(Failure)
      return false unless hash_like?(event)

      data = Paged.event_hash(event)
      !Paged.fetch(data, :reason, :error, :exception, nil).nil?
    end

    def hash_like?(event)
      event.is_a?(Hash) || event.respond_to?(:to_h)
    end
  end

  PagedLoader = Paged
  PageLoader = Paged
end
