# frozen_string_literal: true

class Logger
  # Outcome of a Logger#add_group call.
  #
  # The receipt always describes the whole group, never a single line:
  #
  # - +status+: <tt>:committed</tt>, <tt>:too_large</tt>, <tt>:format_error</tt>,
  #   <tt>:write_error</tt>, or <tt>:unsupported</tt>.
  # - +bytesize+: size of the formatted group payload in bytes.
  # - +limit+: the configured size limit of one log volume.
  # - +capacity+: the largest group that fits on a fresh volume
  #   (the limit minus any log header).
  # - +available+: free bytes on the actual volume just before the write.
  # - +path+ and +inode+: the actual volume the group was written to,
  #   or is intended for.
  # - +offset+: byte offset where the group starts on that volume.
  # - +payload+: the exact bytes committed for the group.
  # - +entry_count+, +selected_count+, +formatted_count+, and +written_count+:
  #   submitted, level-selected, formatted, and committed line counts.
  # - +error+: the exception responsible for a failed receipt, if any.
  class GroupReceipt
    attr_reader :status, :bytesize, :limit, :capacity, :available,
                :path, :inode, :offset, :entry_count,
                :selected_count, :formatted_count, :written_count, :error

    def initialize(status:, bytesize: 0, limit: nil, capacity: nil,
                   available: nil, path: nil, inode: nil, offset: nil,
                   payload: nil, entry_count: 0, selected_count: nil,
                   formatted_count: nil, written_count: 0, error: nil)
      @status = status
      @bytesize = bytesize
      @limit = limit
      @capacity = capacity
      @available = available
      @path = path
      @inode = inode
      @offset = offset
      @payload = payload
      @entry_count = entry_count
      @selected_count = selected_count.nil? ? entry_count : selected_count
      @formatted_count = formatted_count.nil? ? 0 : formatted_count
      @written_count = written_count
      @error = error
    end

    # The exact payload of a committed group. The payload may be kept as
    # the already-formatted line array to avoid copying it; this returns
    # the equivalent string.
    def payload
      @payload.is_a?(Array) ? @payload.join : @payload
    end

    # Returns +true+ when every selected line was committed to one volume.
    def committed?
      @status == :committed
    end
    alias ok? committed?
    alias success? committed?

    # Returns +true+ when the group is larger than a fresh volume can hold.
    def too_large?
      @status == :too_large
    end

    # Returns +true+ when formatting the group failed.
    def format_error?
      @status == :format_error
    end

    # Returns +true+ when writing to the log device failed.
    def write_error?
      @status == :write_error
    end

    # Returns +true+ when the log device does not support group commits.
    def unsupported?
      @status == :unsupported
    end

    # Allows the receipt to be read like a hash:
    #
    #   receipt[:bytesize] # => receipt.bytesize
    def [](key)
      public_send(key) if respond_to?(key)
    end

    def to_h
      instance_variables.each_with_object({}) do |name, hash|
        key = name.to_s.delete_prefix("@").to_sym
        hash[key] = key == :payload ? payload : instance_variable_get(name)
      end
    end

    def inspect
      "#<#{self.class.name} status=#{@status.inspect} " \
        "bytesize=#{@bytesize} limit=#{@limit.inspect} " \
        "capacity=#{@capacity.inspect} path=#{@path.inspect}>"
    end

    alias size bytesize
    alias bytes bytesize
    alias max_bytes limit
    alias free_bytes available
    alias written written_count
  end

  # Raised by Logger#add_group! when a group cannot be committed.
  class GroupError < RuntimeError
    attr_reader :receipt

    def initialize(receipt)
      @receipt = receipt
      super(receipt_message(receipt))
    end

  private

    def receipt_message(receipt)
      case receipt.status
      when :too_large
        "log group is too large: #{receipt.bytesize} bytes exceeds " \
          "the #{receipt.capacity}-byte capacity of one volume " \
          "(limit #{receipt.limit})"
      when :format_error
        "log group formatting failed: #{receipt.error}"
      when :write_error
        "log group writing failed: #{receipt.error}"
      when :unsupported
        "log device does not support group commits"
      else
        "log group was not committed (#{receipt.status})"
      end
    end
  end

  # Raised by Logger#add_group! for a group larger than one fresh volume.
  class GroupTooLargeError < GroupError; end

  # Raised by Logger#add_group! when formatting the group fails.
  class GroupFormatError < GroupError; end

  # Raised by Logger#add_group! when writing to the log device fails.
  class GroupWriteError < GroupError; end

  # Collects the entries of one group commit.
  #
  # A block passed to Logger#add_group is yielded this object:
  #
  #   logger.add_group do |group|
  #     group.info { expensive_message }
  #     group.error("work order failed")
  #   end
  #
  # Each entry carries an ordinary severity. Entries below the logger's
  # level are dropped before their message (or block) is evaluated.
  class GroupBuilder
    include Severity

    Entry = Struct.new(:severity, :message, :progname, :block)

    # The collected entries, in submission order.
    attr_reader :entries

    def initialize
      @entries = []
    end

    # Adds an entry. +message+ may be a Proc or a block, in which case it is
    # evaluated only if the entry passes the logger's level filter.
    def add(severity, message = nil, progname = nil, &block)
      @entries << Entry.new(severity, message, progname, block)
      self
    end
    alias append add
    alias log add

    # Adds an entry from an existing GroupBuilder::Entry, a
    # [severity, message, progname] triple, a +severity => message+ pair,
    # an array of such entries, or a bare message (logged at INFO).
    def add_entry(entry)
      case entry
      when Entry
        @entries << entry
      when Array
        if entry.first.is_a?(Array) || entry.first.is_a?(Hash)
          entry.each { |nested| add_entry(nested) }
        elsif entry.size == 1
          add(INFO, entry.first)
        else
          add(*entry)
        end
      when Hash
        if entry.key?(:severity) || entry.key?("severity")
          add(entry[:severity] || entry["severity"],
              entry.key?(:message) ? entry[:message] : entry["message"],
              entry.key?(:progname) ? entry[:progname] : entry["progname"])
        else
          entry.each { |severity, message| add(severity, message) }
        end
      else
        add(INFO, entry)
      end
      self
    end

    # Adds a Logger::DEBUG entry.
    def debug(progname = nil, &block)
      add(DEBUG, nil, progname, &block)
    end

    # Adds a Logger::INFO entry.
    def info(progname = nil, &block)
      add(INFO, nil, progname, &block)
    end

    # Adds a Logger::WARN entry.
    def warn(progname = nil, &block)
      add(WARN, nil, progname, &block)
    end

    # Adds a Logger::ERROR entry.
    def error(progname = nil, &block)
      add(ERROR, nil, progname, &block)
    end

    # Adds a Logger::FATAL entry.
    def fatal(progname = nil, &block)
      add(FATAL, nil, progname, &block)
    end

    # Adds a Logger::UNKNOWN entry.
    def unknown(progname = nil, &block)
      add(UNKNOWN, nil, progname, &block)
    end

    def size
      @entries.size
    end
    alias length size
  end
end
