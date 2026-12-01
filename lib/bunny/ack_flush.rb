# frozen_string_literal: true

module Bunny
  # Coalesces manual acknowledgements for one flush round on a {Channel}.
  #
  # The planner is pure: it takes the channel's current delivery tags together
  # with each delivery's processing status and returns the smallest set of
  # `basic.ack` frames that credits every successful delivery. A `multiple`
  # frame is planned only for the mergeable prefix that does not cross a
  # delivery which is still unprocessed or waiting for retry. A tag already
  # settled with the ordinary `basic.nack`/`basic.reject` call is no longer
  # outstanding at the broker and stays transparent to the merge.
  module AckFlush
    # Delivery outcome categories used by the planner.
    STATE_ACK     = :ack
    STATE_BLOCK   = :block
    STATE_SETTLED = :settled

    SUCCESS_TOKENS = %w[
      success successful succeeded ok okay done completed complete finished
      fulfilled good ready ack acks acknowledge acknowledged acked confirm confirmed
    ].freeze

    BLOCKING_TOKENS = %w[
      pending unprocessed incomplete unfinished processing in_progress working
      waiting todo ongoing active open not_ready
      retry retrying retry_pending pending_retry awaiting_retry retry_wait backoff
    ].freeze

    SETTLED_TOKENS = %w[
      nack nacked reject rejected reject? requeue requeued returned return
      settled dropped discarded dead_lettered dead failed failure error exception
    ].freeze

    TAG_KEYS    = %i[tag delivery_tag deliveryTag delivery_tag_id id].freeze
    STATUS_KEYS = %i[status state result outcome condition].freeze

    # One planned `basic.ack` frame.
    class AckFrame
      attr_reader :delivery_tag, :multiple, :tags

      def initialize(delivery_tag, multiple, tags)
        @delivery_tag = delivery_tag.to_i
        @multiple     = !!multiple
        @tags         = Array(tags).map { |tag| tag.to_i }.sort.uniq.freeze
        freeze
      end

      def multiple?
        @multiple
      end

      def to_h
        { delivery_tag: @delivery_tag, multiple: @multiple, tags: @tags }
      end

      def ==(other)
        other.is_a?(AckFrame) &&
          delivery_tag == other.delivery_tag &&
          multiple == other.multiple &&
          tags == other.tags
      end
      alias eql? ==

      def hash
        [delivery_tag, multiple, tags].hash
      end

      def inspect
        "#<Bunny::AckFlush::AckFrame tag=#{delivery_tag} multiple=#{multiple} tags=#{tags.inspect}>"
      end
    end

    # A normalized delivery record.
    Item = Struct.new(:tag, :state, keyword_init: true) do
      def ack?
        state == AckFlush::STATE_ACK
      end

      def blocking?
        state == AckFlush::STATE_BLOCK
      end

      def settled?
        state == AckFlush::STATE_SETTLED
      end
    end

    # The planned frame sequence for a flush round.
    class Plan
      attr_reader :items, :frames

      def initialize(items, frames)
        @items  = items.freeze
        @frames = frames.freeze
        freeze
      end

      def each_frame(&block)
        @frames.each(&block)
      end

      def to_a
        @frames
      end
    end

    # Outcome of executing a flush round.
    class Result
      attr_reader :channel_id, :plan, :error

      def initialize(channel_id, plan)
        @channel_id     = channel_id
        @plan           = plan
        @sent_count     = 0
        @error          = nil
        @failure_frame = nil
      end

      def record_sent!
        @sent_count += 1
      end

      def record_failure!(frame, error)
        @failure_frame = frame
        @error         = error
      end

      def successful?
        @error.nil?
      end
      alias success? successful?

      def failed?
        !successful?
      end

      # Frames that were actually handed to the channel before any failure.
      def sent_frames
        @plan.frames.first(@sent_count)
      end

      # Planned frames that did not get credentials, starting with the failed one.
      def uncredited_frames
        @plan.frames.drop(@sent_count)
      end

      # The real ACK positions written to the channel, e.g.
      # `[{ delivery_tag: 2, multiple: true }, ...]`.
      def ack_positions
        sent_frames.map { |frame| { delivery_tag: frame.delivery_tag, multiple: frame.multiple } }
      end

      def acked_tags
        sent_frames.flat_map(&:tags).uniq.sort
      end

      # Tags covered by frames that were not sent because the channel failed.
      def uncredited_tags
        uncredited_frames.flat_map(&:tags).uniq.sort
      end

      # Uncredited tags compressed into ranges, e.g. `[1..2, 4..5]`.
      def failed_ranges
        compress_ranges(uncredited_tags)
      end

      def failure_frame
        @failure_frame
      end

      def raise_if_failed!
        raise @error if failed? && @error
        self
      end

      def to_h
        {
          channel_id:        @channel_id,
          successful:        successful?,
          ack_positions:     ack_positions,
          acked_tags:        acked_tags,
          uncredited_tags:   uncredited_tags,
          failed_ranges:     failed_ranges.map(&:to_s),
          error:             @error&.class&.name,
          error_message:     @error&.message
        }
      end

      def inspect
        "#<Bunny::AckFlush::Result channel=#{@channel_id} successful=#{successful?} " \
          "sent=#{sent_frames.count} uncredited_ranges=#{failed_ranges.inspect}>"
      end

      private

      def compress_ranges(tags)
        return [] if tags.empty?

        ranges = []
        start  = previous = tags.first
        tags.drop(1).each do |tag|
          if tag == previous + 1
            previous = tag
          else
            ranges << (start..previous)
            start = previous = tag
          end
        end
        ranges << (start..previous)
        ranges
      end
    end

    # Plans the minimum frame sequence for `items`.
    #
    # `items` accepts an array of hashes (`tag`/`delivery_tag` plus
    # `status`/`state`/`result`), a tag-to-status hash, an array of
    # `[tag, status]` pairs, an array of tag-like values (all treated as
    # successful), or `Bunny::DeliveryInfo` objects. `statuses` may be supplied
    # as a tag-to-status hash, an aligned array, or a callable.
    #
    # @return [Bunny::AckFlush::Plan]
    def self.plan(items = nil, statuses = nil)
      entries = normalize_entries(items, statuses)
      items = entries
        .map { |tag, state| Item.new(tag: tag, state: state) }
        .sort_by(&:tag)

      Plan.new(items, build_frames(items))
    end

    # Plans and sends the ACK frames for one flush round on `channel`.
    #
    # Frames are sent through the channel's ordinary `basic_ack` path, so the
    # usual open-channel and stale-delivery-tag guards apply. A send failure
    # stops the round and is captured on the returned {Result}; the remaining
    # tags are reported as uncredited ranges. Pass `raise_on_error: true` to
    # re-raise the underlying channel/connection error instead.
    #
    # @return [Bunny::AckFlush::Result]
    def self.flush(channel, *arguments, **options)
      items, statuses = split_arguments(arguments, options)
      raise_on_error  = options.delete(:raise_on_error) || false

      plan   = self.plan(items, statuses)
      result = Result.new(channel.respond_to?(:id) ? channel.id : nil, plan)

      dispatch(channel, plan, result)

      raise result.error if raise_on_error && result.failed? && result.error

      result
    end

    # Accepts the documented positional forms plus keyword forms
    # (`tags:`/`items:` with `statuses:`). A brace-less tag-to-status hash
    # literal is captured by Ruby's keyword rest and recovered here as the
    # items payload.
    def self.split_arguments(arguments, options)
      positional_items, positional_statuses = arguments

      inline_payload = options.each_with_object({}) do |(key, value), hash|
        hash[key] = value unless key.is_a?(Symbol)
      end
      options.delete_if { |key, _| !key.is_a?(Symbol) }

      items    = positional_items
      statuses = positional_statuses

      items = inline_payload unless items || inline_payload.empty?

      if items.nil?
        items = pick_option(options, %i[items entries records tags deliveries delivery_infos])
      end
      if statuses.nil?
        statuses = pick_option(options, %i[statuses status outcomes results states])
      end

      [items, statuses]
    end

    def self.pick_option(options, keys)
      keys.each do |key|
        return options[key] if options.key?(key) && !options[key].nil?
      end
      nil
    end

    def self.dispatch(channel, plan, result)
      plan.frames.each do |frame|
        begin
          channel.basic_ack(frame.delivery_tag, frame.multiple)
        rescue StandardError => error
          result.record_failure!(frame, error)
          break
        end
        result.record_sent!
      end
    end

    # Builds the optimal frame sequence: one multiple frame for all successful
    # tags before the first blocking item, then a single frame per successful
    # tag at or after that blocker.
    def self.build_frames(items)
      acks         = items.select(&:ack?)
      first_block  = items.find(&:blocking?)
      cutoff       = first_block&.tag

      prefix = acks.select { |item| cutoff.nil? || item.tag < cutoff }
      suffix = acks.reject { |item| prefix.any? { |prefix_item| prefix_item.tag == item.tag } }

      frames = []

      if prefix.any?
        prefix_tags = prefix.map(&:tag).sort
        if prefix_tags.size >= 2
          frames << AckFrame.new(prefix_tags.max, true, prefix_tags)
        else
          frames << AckFrame.new(prefix_tags.max, false, prefix_tags)
        end
      end

      suffix.sort_by(&:tag).each do |item|
        frames << AckFrame.new(item.tag, false, [item.tag])
      end

      frames
    end

    def self.normalize_entries(items, statuses)
      return [] if items.nil? && statuses.nil?

      if items.nil?
        return hash_entries(statuses) if statuses.is_a?(Hash)
        return pair_entries(statuses) if statuses.is_a?(Array)
        return [[coerce_tag(statuses), STATE_ACK]]
      end

      case items
      when Hash
        hash_entries(items)
      when Array
        array_entries(items, statuses)
      else
        tag = coerce_tag(items)
        [[tag, classify_status(find_status(statuses, tag) || :success)]]
      end
    end

    def self.hash_entries(hash)
      hash.map { |key, value| [coerce_tag(key), classify_status(value)] }
    end

    def self.pair_entries(array)
      array.map do |element|
        case element
        when Array then [coerce_tag(element.first), classify_status(element.last)]
        when Hash  then [tag_from_hash(element), classify_status(status_from_hash(element))]
        when Item  then [element.tag, element.state]
        else [coerce_tag(element), STATE_ACK]
        end
      end
    end

    def self.array_entries(array, statuses)
      aligned = statuses.is_a?(Array) ? statuses : nil

      array.each_with_index.map do |element, index|
        case element
        when Item
          [element.tag, element.state]
        when Hash
          [tag_from_hash(element), classify_status(status_from_hash(element))]
        when Array
          [coerce_tag(element.first), classify_status(element.last)]
        else
          tag        = tag_from_object(element)
          raw_status = find_status(statuses, tag) || aligned&.at(index)
          [tag, classify_status(raw_status.nil? ? :success : raw_status)]
        end
      end
    end

    def self.find_status(statuses, tag)
      return nil if statuses.nil?

      if statuses.respond_to?(:call)
        return statuses.call(tag)
      end

      if statuses.is_a?(Hash)
        return statuses[tag] if statuses.key?(tag)
        return statuses[tag.to_s] if statuses.key?(tag.to_s)
        return statuses[tag.to_i] if statuses.key?(tag.to_i)
      end

      nil
    end

    def self.tag_from_hash(hash)
      TAG_KEYS.each do |key|
        return coerce_tag(hash[key]) if hash.key?(key) && !hash[key].nil?
      end
      raise ArgumentError, "flush item hash must include a delivery tag (e.g. :tag or :delivery_tag): #{hash.inspect}"
    end

    def self.status_from_hash(hash)
      STATUS_KEYS.each do |key|
        return hash[key] if hash.key?(key) && !hash[key].nil?
      end
      nil
    end

    def self.tag_from_object(object)
      return object.delivery_tag if object.respond_to?(:delivery_tag)

      coerce_tag(object)
    end

    def self.coerce_tag(value)
      return value.to_i if value.respond_to?(:to_i)

      value
    end

    def self.classify_status(raw)
      return STATE_BLOCK if raw.nil?

      case raw
      when true  then STATE_ACK
      when false then STATE_BLOCK
      when Item  then raw.state
      when Symbol, String
        token = normalize_token(raw)
        return STATE_ACK     if SUCCESS_TOKENS.include?(token)
        return STATE_SETTLED if SETTLED_TOKENS.include?(token)
        return STATE_BLOCK   if BLOCKING_TOKENS.include?(token)
        STATE_BLOCK
      else
        STATE_BLOCK
      end
    end

    def self.normalize_token(value)
      value.to_s.strip.downcase.gsub(/[^a-z0-9]+/, "_").gsub(/\A_|_\z/, "")
    end
  end

  # Stateful accumulator for callers that collect outcomes across processing
  # callbacks and flush them later. The round itself is planned by {AckFlush}.
  class AckBatcher
    attr_reader :channel, :flush_options

    def initialize(channel_or_items = nil, seed_items = nil, **flush_options)
      if channel_or_items.respond_to?(:basic_ack)
        @channel = channel_or_items
        seed     = seed_items
      else
        @channel = nil
        seed     = channel_or_items
      end

      @items         = []
      @mutex         = Mutex.new
      @flush_options = flush_options
      add_all(seed) if seed
    end

    # Records one delivery outcome. `status` defaults to successful.
    def add(tag_or_entry, status = :success)
      entry =
        if tag_or_entry.is_a?(Hash) || tag_or_entry.is_a?(Array) || tag_or_entry.is_a?(AckFlush::Item)
          tag_or_entry
        else
          [tag_or_entry, status]
        end

      @mutex.synchronize { @items << entry }
      self
    end
    alias << add
    alias record add

    def add_all(entries)
      Array(entries).each { |entry| add(entry) }
      self
    end

    def clear
      @mutex.synchronize { @items.clear }
    end

    def size
      @mutex.synchronize { @items.size }
    end
    alias length size

    def items
      @mutex.synchronize { @items.dup }
    end

    # Plans the current accumulated round without sending anything.
    def plan
      AckFlush.plan(items)
    end

    # Plans and sends the accumulated round. Accepts a channel and/or an
    # explicit items payload, e.g. `flush(channel)`, `flush(items)` or
    # `flush(channel, items)`.
    def flush(channel_or_items = nil, extra_items = nil, **overrides)
      if channel_or_items.respond_to?(:basic_ack)
        target  = channel_or_items
        payload = extra_items
      else
        target  = @channel
        payload = channel_or_items
      end

      raise ArgumentError, "AckBatcher#flush requires a Bunny::Channel" unless target.respond_to?(:basic_ack)

      options = @flush_options.merge(overrides)
      AckFlush.flush(target, payload || items, nil, **options)
    end
  end
end
