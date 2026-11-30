# frozen_string_literal: true
# = PStore -- Transactional File Storage for Ruby Objects
#
# pstore.rb -
#   originally by matz
#   documentation by Kev Jackson and James Edward Gray II
#   improved by Hongli Lai
#
# See PStore for documentation.

require "digest"

# \PStore implements a file based persistence mechanism based on a Hash.
# User code can store hierarchies of Ruby objects (values)
# into the data store by name (keys).
# An object hierarchy may be just a single object.
# User code may later read values back from the data store
# or even update data, as needed.
#
# The transactional behavior ensures that any changes succeed or fail together.
# This can be used to ensure that the data store is not left in a transitory state,
# where some values were updated but others were not.
#
# Behind the scenes, Ruby objects are stored to the data store file with Marshal.
# That carries the usual limitations. Proc objects cannot be marshalled,
# for example.
#
# There are three important concepts here (details at the links):
#
# - {Store}[rdoc-ref:PStore@The+Store]: a store is an instance of \PStore.
# - {Entries}[rdoc-ref:PStore@Entries]: the store is hash-like;
#   each entry is the key for a stored object.
# - {Transactions}[rdoc-ref:PStore@Transactions]: each transaction is a collection
#   of prospective changes to the store;
#   a transaction is defined in the block given with a call
#   to PStore#transaction.
#
# == About the Examples
#
# Examples on this page need a store that has known properties.
# They can get a new (and populated) store by calling thus:
#
#   example_store do |store|
#     # Example code using store goes here.
#   end
#
# All we really need to know about +example_store+
# is that it yields a fresh store with a known population of entries;
# its implementation:
#
#   require 'pstore'
#   require 'tempfile'
#   # Yield a pristine store for use in examples.
#   def example_store
#     # Create the store in a temporary file.
#     Tempfile.create do |file|
#       store = PStore.new(file)
#       # Populate the store.
#       store.transaction do
#         store[:foo] = 0
#         store[:bar] = 1
#         store[:baz] = 2
#       end
#       yield store
#     end
#   end
#
# == The Store
#
# The contents of the store are maintained in a file whose path is specified
# when the store is created (see PStore.new).
# The objects are stored and retrieved using
# module Marshal, which means that certain objects cannot be added to the store;
# see {Marshal::dump}[https://docs.ruby-lang.org/en/master/Marshal.html#method-c-dump].
#
# == Entries
#
# A store may have any number of entries.
# Each entry has a key and a value, just as in a hash:
#
# - Key: as in a hash, the key can be (almost) any object;
#   see {Hash Keys}[https://docs.ruby-lang.org/en/master/Hash.html#class-Hash-label-Hash+Keys].
#   You may find it convenient to keep it simple by using only
#   symbols or strings as keys.
# - Value: the value may be any object that can be marshalled by \Marshal
#   (see {Marshal::dump}[https://docs.ruby-lang.org/en/master/Marshal.html#method-c-dump])
#   and in fact may be a collection
#   (e.g., an array, a hash, a set, a range, etc).
#   That collection may in turn contain nested objects,
#   including collections, to any depth;
#   those objects must also be \Marshal-able.
#   See {Hierarchical Values}[rdoc-ref:PStore@Hierarchical+Values].
#
# == Transactions
#
# === The Transaction Block
#
# The block given with a call to method #transaction#
# contains a _transaction_,
# which consists of calls to \PStore methods that
# read from or write to the store
# (that is, all \PStore methods except #transaction itself,
# #path, and Pstore.new):
#
#   example_store do |store|
#     store.transaction do
#       store.keys # => [:foo, :bar, :baz]
#       store[:bat] = 3
#       store.keys # => [:foo, :bar, :baz, :bat]
#     end
#   end
#
# Execution of the transaction is deferred until the block exits,
# and is executed _atomically_ (all-or-nothing):
# either all transaction calls are executed, or none are.
# This maintains the integrity of the store.
#
# Other code in the block (including even calls to #path and PStore.new)
# is executed immediately, not deferred.
#
# The transaction block:
#
# - May not contain a nested call to #transaction.
# - Is the only context where methods that read from or write to
#   the store are allowed.
#
# As seen above, changes in a transaction are made automatically
# when the block exits.
# The block may be exited early by calling method #commit or #abort.
#
# - Method #commit triggers the update to the store and exits the block:
#
#     example_store do |store|
#       store.transaction do
#         store.keys # => [:foo, :bar, :baz]
#         store[:bat] = 3
#         store.commit
#         fail 'Cannot get here'
#       end
#       store.transaction do
#         # Update was completed.
#         store.keys # => [:foo, :bar, :baz, :bat]
#       end
#     end
#
# - Method #abort discards the update to the store and exits the block:
#
#     example_store do |store|
#       store.transaction do
#         store.keys # => [:foo, :bar, :baz]
#         store[:bat] = 3
#         store.abort
#         fail 'Cannot get here'
#       end
#       store.transaction do
#         # Update was not completed.
#         store.keys # => [:foo, :bar, :baz]
#       end
#     end
#
# === Transaction Receipts
#
# A transaction may optionally report what it really changed by passing a
# receiver with the +receipt:+ keyword.  The receiver is called after the
# transaction has finished and released the store's lock:
#
#   store.transaction(receipt: ->(receipt) { p receipt.status }) do
#     store[:foo] = 1
#   end
#   # => :committed
#
# See PStore::Receipt for the reported statuses and changes.
#
# === Read-Only Transactions
#
# By default, a transaction allows both reading from and writing to
# the store:
#
#   store.transaction do
#     # Read-write transaction.
#     # Any code except a call to #transaction is allowed here.
#   end
#
# If argument +read_only+ is passed as +true+,
# only reading is allowed:
#
#   store.transaction(true) do
#     # Read-only transaction:
#     # Calls to #transaction, #[]=, and #delete are not allowed here.
#   end
#
# == Hierarchical Values
#
# The value for an entry may be a simple object (as seen above).
# It may also be a hierarchy of objects nested to any depth:
#
#   deep_store = PStore.new('deep.store')
#   deep_store.transaction do
#     array_of_hashes = [{}, {}, {}]
#     deep_store[:array_of_hashes] = array_of_hashes
#     deep_store[:array_of_hashes] # => [{}, {}, {}]
#     hash_of_arrays = {foo: [], bar: [], baz: []}
#     deep_store[:hash_of_arrays] = hash_of_arrays
#     deep_store[:hash_of_arrays]  # => {:foo=>[], :bar=>[], :baz=>[]}
#     deep_store[:hash_of_arrays][:foo].push(:bat)
#     deep_store[:hash_of_arrays]  # => {:foo=>[:bat], :bar=>[], :baz=>[]}
#   end
#
# And recall that you can use
# {dig methods}[https://docs.ruby-lang.org/en/master/dig_methods_rdoc.html]
# in a returned hierarchy of objects.
#
# == Working with the Store
#
# === Creating a Store
#
# Use method PStore.new to create a store.
# The new store creates or opens its containing file:
#
#   store = PStore.new('t.store')
#
# === Modifying the Store
#
# Use method #[]= to update or create an entry:
#
#   example_store do |store|
#     store.transaction do
#       store[:foo] = 1 # Update.
#       store[:bam] = 1 # Create.
#     end
#   end
#
# Use method #delete to remove an entry:
#
#   example_store do |store|
#     store.transaction do
#       store.delete(:foo)
#       store[:foo] # => nil
#     end
#   end
#
# === Retrieving Values
#
# Use method #fetch (allows default) or #[] (defaults to +nil+)
# to retrieve an entry:
#
#   example_store do |store|
#     store.transaction do
#       store[:foo]             # => 0
#       store[:nope]            # => nil
#       store.fetch(:baz)       # => 2
#       store.fetch(:nope, nil) # => nil
#       store.fetch(:nope)      # Raises exception.
#     end
#   end
#
# === Querying the Store
#
# Use method #key? to determine whether a given key exists:
#
#   example_store do |store|
#     store.transaction do
#       store.key?(:foo) # => true
#     end
#   end
#
# Use method #keys to retrieve keys:
#
#   example_store do |store|
#     store.transaction do
#       store.keys # => [:foo, :bar, :baz]
#     end
#   end
#
# Use method #path to retrieve the path to the store's underlying file;
# this method may be called from outside a transaction block:
#
#   store = PStore.new('t.store')
#   store.path # => "t.store"
#
# == Transaction Safety
#
# For transaction safety, see:
#
# - Optional argument +thread_safe+ at method PStore.new.
# - Attribute #ultra_safe.
#
# Needless to say, if you're storing valuable data with \PStore, then you should
# backup the \PStore file from time to time.
#
# == An Example Store
#
#  require "pstore"
#
#  # A mock wiki object.
#  class WikiPage
#
#    attr_reader :page_name
#
#    def initialize(page_name, author, contents)
#      @page_name = page_name
#      @revisions = Array.new
#      add_revision(author, contents)
#    end
#
#    def add_revision(author, contents)
#      @revisions << {created: Time.now,
#                     author: author,
#                     contents: contents}
#    end
#
#    def wiki_page_references
#      [@page_name] + @revisions.last[:contents].scan(/\b(?:[A-Z]+[a-z]+){2,}/)
#    end
#
#  end
#
#  # Create a new wiki page.
#  home_page = WikiPage.new("HomePage", "James Edward Gray II",
#                           "A page about the JoysOfDocumentation..." )
#
#  wiki = PStore.new("wiki_pages.pstore")
#  # Update page data and the index together, or not at all.
#  wiki.transaction do
#    # Store page.
#    wiki[home_page.page_name] = home_page
#    # Create page index.
#    wiki[:wiki_index] ||= Array.new
#    # Update wiki index.
#    wiki[:wiki_index].push(*home_page.wiki_page_references)
#  end
#
#  # Read wiki data, setting argument read_only to true.
#  wiki.transaction(true) do
#    wiki.keys.each do |key|
#      puts key
#      puts wiki[key]
#    end
#  end
#
class PStore
  # :stopdoc:
  VERSION = "0.3.0"

  RDWR_ACCESS = IO::RDWR | IO::CREAT | IO::BINARY
  RD_ACCESS = IO::RDONLY | IO::BINARY
  WR_ACCESS = IO::WRONLY | IO::CREAT | IO::TRUNC | IO::BINARY
  NOFOLLOW = IO.const_defined?(:NOFOLLOW) ? IO::NOFOLLOW : 0
  private_constant :RDWR_ACCESS, :RD_ACCESS, :WR_ACCESS, :NOFOLLOW
  # :startdoc:

  # The error type thrown by all PStore methods.
  class Error < StandardError
  end

  # The outcome reported to an optional transaction receipt.
  #
  # The values reported in a receipt are plain strings, integers, +nil+,
  # and arrays or hashes composed of such values.
  #
  # The possible statuses are:
  #
  # - <tt>:committed</tt>: the transaction changed the store on disk.
  # - <tt>:unchanged</tt>: the transaction finished normally,
  #   but the file on disk is unchanged (for example, a value was changed
  #   and changed back, or nothing was written).
  # - <tt>:aborted</tt>: the block called PStore#abort.
  # - <tt>:read_only</tt>: the transaction was opened read-only.
  # - <tt>:error</tt>: the transaction raised an exception.
  class Receipt
    # A single changed root key, with its value before and after the
    # transaction.  A value is +nil+ when the key did not exist on that side;
    # use Receipt#added_keys and Receipt#removed_keys to distinguish that
    # from a key whose value is really +nil+.
    class Change < Hash
      def initialize(before, after)
        super()
        self[:before] = before
        self[:after] = after
      end

      def before
        self[:before]
      end
      alias old_value before
      alias old before
      alias previous before

      def after
        self[:after]
      end
      alias new_value after
      alias new after
      alias current after

      def to_ary
        [before, after]
      end

      def deconstruct
        [before, after]
      end

      def inspect
        "#<#{self.class} before=#{before.inspect} after=#{after.inspect}>"
      end
    end

    # The status of the transaction:
    # +:committed+, +:unchanged+, +:aborted+, +:read_only+, or +:error+.
    attr_reader :status

    # The block result for a normally finished transaction, or +nil+.
    attr_reader :value

    # The exception raised by the transaction, or +nil+.
    attr_reader :error

    # The root keys whose values changed, whether by modification,
    # addition, or deletion, in the order in which they were first seen.
    attr_reader :changed_keys

    # The root keys that were added by this transaction.
    attr_reader :added_keys

    # The root keys whose existing values were replaced by a different value.
    attr_reader :modified_keys

    # The root keys that were deleted by this transaction.
    attr_reader :removed_keys

    # A hash mapping each changed root key to a Change.
    attr_reader :changes

    # The root-key table before the transaction, deep-copied.
    attr_reader :before_table

    # The root-key table written by the transaction, deep-copied.
    # For a transaction that did not write, this is +nil+.
    attr_reader :after_table

    alias deleted_keys removed_keys
    alias updated_keys modified_keys
    alias additions added_keys
    alias modifications modified_keys
    alias deletions removed_keys
    alias diff changes

    def initialize(status, added_keys: [], modified_keys: [], removed_keys: [],
                   changes: {}, value: nil, error: nil,
                   before_table: nil, after_table: nil)
      @status = status
      @value = value
      @error = error
      @added_keys = added_keys
      @modified_keys = modified_keys
      @removed_keys = removed_keys
      @changes = changes
      @changed_keys = (added_keys + modified_keys + removed_keys).uniq
      @before_table = before_table
      @after_table = after_table
    end

    # Whether the transaction changed the store on disk.
    def committed?
      status == :committed
    end
    alias written? committed?
    alias persisted? committed?

    # Whether the transaction finished normally without changing the store.
    def unchanged?
      status == :unchanged
    end
    alias no_change? unchanged?
    alias no_changes? unchanged?
    alias no_file_change? unchanged?
    alias not_committed? unchanged?

    # Whether the block called PStore#abort.
    def aborted?
      status == :aborted
    end
    alias explicit_abort? aborted?

    # Whether the transaction was opened read-only.
    def read_only?
      status == :read_only
    end
    alias readonly? read_only?

    # Whether the transaction raised an exception.
    def error?
      status == :error
    end
    alias failed? error?

    # Whether the transaction finished normally, whether or not it wrote.
    def ok?
      committed? || unchanged?
    end

    # The status, which is also available under the aliases +state+,
    # +outcome+, +result+, and +reason+.
    def reason
      status
    end
    alias state reason
    alias outcome reason
    alias result reason

    # The status as a string.
    def status_name
      status.to_s
    end

    # Whether +key+ existed before or after this transaction.
    # A key whose value is +nil+ is still an existing key.
    def existed?(key)
      (before_table && before_table.key?(key)) ||
        (after_table && after_table.key?(key)) ||
        changes.key?(key)
    end

    # Whether +key+ exists after this transaction.
    # A key whose value is +nil+ is still an existing key.
    def present?(key)
      after_table ? after_table.key?(key) : changes.key?(key)
    end

    # Returns the value of +key+ before the transaction, or +nil+.
    def before(key)
      entry = changes[key]
      entry && entry[:before]
    end

    # Returns the value of +key+ after the transaction, or +nil+.
    def after(key)
      entry = changes[key]
      entry && entry[:after]
    end

    # Returns, for each changed key, its value before the transaction.
    def before_values
      changes.each_with_object({}) { |(key, change), hash| hash[key] = change[:before] }
    end

    # Returns, for each changed key, its value after the transaction.
    def after_values
      changes.each_with_object({}) { |(key, change), hash| hash[key] = change[:after] }
    end

    # Reads receipt fields by name, and changed root keys by key.
    #
    #   receipt[:status]  # => :committed
    #   receipt[:changes] # => {key => Change}
    #   receipt[key]      # => Change or nil
    def [](key)
      case key
      when :status, "status", :reason, "reason", :state, "state",
           :outcome, "outcome", :result, "result"
        status
      when :value, "value", :return_value, "return_value"
        value
      when :error, "error", :exception, "exception"
        error
      when :changed_keys, "changed_keys", :changed, "changed", :keys, "keys"
        changed_keys
      when :added_keys, "added_keys", :added, "added", :additions, "additions"
        added_keys
      when :modified_keys, "modified_keys", :modified, "modified",
           :updated_keys, "updated_keys", :updated, "updated"
        modified_keys
      when :removed_keys, "removed_keys", :removed, "removed",
           :deleted_keys, "deleted_keys", :deleted, "deleted"
        removed_keys
      when :changes, "changes", :diff, "diff"
        changes
      when :before, "before"
        before_values
      when :after, "after"
        after_values
      when :before_table, "before_table"
        before_table
      when :after_table, "after_table"
        after_table
      when :committed, "committed", :written, "written", :persisted, "persisted"
        committed?
      when :unchanged, "unchanged", :no_change, "no_change", :no_changes, "no_changes"
        unchanged?
      when :aborted, "aborted", :abort, "abort"
        aborted?
      when :read_only, "read_only", :readonly, "readonly"
        read_only?
      else
        changes[key]
      end
    end

    def key?(key)
      case key
      when :status, "status", :reason, "reason", :state, "state",
           :outcome, "outcome", :result, "result",
           :value, "value", :error, "error", :exception, "exception",
           :changed_keys, "changed_keys", :added_keys, "added_keys",
           :modified_keys, "modified_keys", :removed_keys, "removed_keys",
           :changes, "changes", :before, "before", :after, "after",
           :before_table, "before_table", :after_table, "after_table"
        true
      else
        changes.key?(key)
      end
    end

    def ==(other)
      case other
      when Receipt
        status == other.status && changes == other.changes
      when Hash
        to_h == other
      else
        false
      end
    end

    def to_h
      {
        status: status,
        changed_keys: changed_keys,
        added_keys: added_keys,
        modified_keys: modified_keys,
        removed_keys: removed_keys,
        changes: changes,
        value: value,
        error: error,
        before_table: before_table,
        after_table: after_table,
      }
    end

    def inspect
      "#<#{self.class} status=#{status.inspect} changed_keys=#{changed_keys.inspect}>"
    end
  end

  # Whether \PStore should do its best to prevent file corruptions,
  # even when an unlikely error (such as memory-error or filesystem error) occurs:
  #
  # - +true+: changes are posted by creating a temporary file,
  #   writing the updated data to it, then renaming the file to the given #path.
  #   File integrity is maintained.
  #   Note: has effect only if the filesystem has atomic file rename
  #   (as do POSIX platforms Linux, MacOS, FreeBSD and others).
  #
  # - +false+ (the default): changes are posted by rewinding the open file
  #   and writing the updated data.
  #   File integrity is maintained if the filesystem raises
  #   no unexpected I/O error;
  #   if such an error occurs during a write to the store,
  #   the file may become corrupted.
  #
  attr_accessor :ultra_safe

  # The last PStore::Receipt produced by a transaction that was given a
  # receipt receiver, or +nil+ if none has finished.
  attr_reader :last_receipt

  # Returns a new \PStore object.
  #
  # Argument +file+ is the path to the file in which objects are to be stored;
  # if the file exists, it should be one that was written by \PStore.
  #
  #   path = 't.store'
  #   store = PStore.new(path)
  #
  # A \PStore object is
  # {reentrant}[https://en.wikipedia.org/wiki/Reentrancy_(computing)].
  # If argument or keyword argument +thread_safe+ is given as +true+,
  # the object is also thread-safe (at the cost of a small performance penalty):
  #
  #   store = PStore.new(path, true)
  #   store = PStore.new(path, thread_safe: true)
  #
  # If keyword argument +ultra_safe+ is given as +true+, the object is
  # set to +ultra_safe+ mode.
  #
  #   store = PStore.new(path, ultra_safe: true)
  #
  # If keyword argument +follow_symlink+ is given as +false+, the store file
  # itself must not be a symbolic link.  This option has no effect on platforms
  # that do not support IO::NOFOLLOW.  Symbolic links in parent directories are
  # not affected.
  #
  #   store = PStore.new(path, follow_symlink: false)
  #
  def initialize(file, _thread_safe = false, thread_safe: _thread_safe,
                 ultra_safe: false, follow_symlink: true)
    dir = File::dirname(file)
    unless File::directory? dir
      raise PStore::Error, format("directory %s does not exist", dir)
    end
    if File::exist? file and not File::readable? file
      raise PStore::Error, format("file %s not readable", file)
    end
    @filename = File.path(file)
    @abort = false
    @ultra_safe = ultra_safe
    @thread_safe = thread_safe
    @nofollow = follow_symlink ? 0 : NOFOLLOW
    @lock = Thread::Mutex.new
    @last_receipt = nil
  end

  # Raises PStore::Error if the calling code is not in a PStore#transaction.
  def in_transaction
    raise PStore::Error, "not in transaction" unless @lock.owned?
  end
  #
  # Raises PStore::Error if the calling code is not in a PStore#transaction or
  # if the code is in a read-only PStore#transaction.
  #
  def in_transaction_wr
    in_transaction
    raise PStore::Error, "in read-only transaction" if @rdonly
  end
  private :in_transaction, :in_transaction_wr

  # Returns the value for the given +key+ if the key exists.
  # +nil+ otherwise;
  # if not +nil+, the returned value is an object or a hierarchy of objects:
  #
  #   example_store do |store|
  #     store.transaction do
  #       store[:foo]  # => 0
  #       store[:nope] # => nil
  #     end
  #   end
  #
  # Returns +nil+ if there is no such key.
  #
  # See also {Hierarchical Values}[rdoc-ref:PStore@Hierarchical+Values].
  #
  # Raises an exception if called outside a transaction block.
  def [](key)
    in_transaction
    @table[key]
  end

  # Like #[], except that it accepts a default value for the store.
  # If the +key+ does not exist:
  #
  # - Raises an exception if +default+ is +PStore::Error+.
  # - Returns the value of +default+ otherwise:
  #
  #     example_store do |store|
  #       store.transaction do
  #         store.fetch(:nope, nil) # => nil
  #         store.fetch(:nope)      # Raises an exception.
  #       end
  #     end
  #
  # Raises an exception if called outside a transaction block.
  def fetch(key, default=PStore::Error)
    in_transaction
    unless @table.key? key
      if PStore::Error.equal?(default)
        raise PStore::Error, format("undefined key '%s'", key)
      else
        return default
      end
    end
    @table[key]
  end

  # Creates or replaces the value for the given +key+:
  #
  #   example_store do |store|
  #     temp.transaction do
  #       temp[:bat] = 3
  #     end
  #   end
  #
  # See also {Hierarchical Values}[rdoc-ref:PStore@Hierarchical+Values].
  #
  # Raises an exception if called outside a transaction block.
  def []=(key, value)
    in_transaction_wr
    @table[key] = value
  end

  # Removes and returns the value at +key+ if it exists:
  #
  #   example_store do |store|
  #     store.transaction do
  #       store[:bat] = 3
  #       store.delete(:bat)
  #     end
  #   end
  #
  # Returns +nil+ if there is no such key.
  #
  # Raises an exception if called outside a transaction block.
  def delete(key)
    in_transaction_wr
    @table.delete key
  end

  # Returns an array of the existing keys:
  #
  #   example_store do |store|
  #     store.transaction do
  #       store.keys # => [:foo, :bar, :baz]
  #     end
  #   end
  #
  # Raises an exception if called outside a transaction block.
  def keys
    in_transaction
    @table.keys
  end
  alias roots keys

  # Returns +true+ if +key+ exists, +false+ otherwise:
  #
  #   example_store do |store|
  #     store.transaction do
  #       store.key?(:foo) # => true
  #     end
  #   end
  #
  # Raises an exception if called outside a transaction block.
  def key?(key)
    in_transaction
    @table.key? key
  end
  alias root? key?

  # Returns the string file path used to create the store:
  #
  #   store.path # => "flat.store"
  #
  def path
    @filename
  end

  # Exits the current transaction block, committing any changes
  # specified in the
  # {transaction block}[rdoc-ref:PStore@The+Transaction+Block].
  #
  # Raises an exception if called outside a transaction block.
  def commit
    in_transaction
    @abort = false
    throw self
  end

  # Exits the current transaction block, discarding any changes
  # specified in the
  # {transaction block}[rdoc-ref:PStore@The+Transaction+Block].
  #
  # Raises an exception if called outside a transaction block.
  def abort
    in_transaction
    @abort = true
    throw self
  end

  # Opens a transaction block for the store.
  # See {Transactions}[rdoc-ref:PStore@Transactions].
  #
  # With argument +read_only+ as +false+, the block may both read from
  # and write to the store.
  #
  # With argument +read_only+ as +true+, the block may not include calls
  # to #transaction, #[]=, or #delete.
  #
  # If keyword argument +receipt+ is given, it is a receipt receiver that
  # responds to +call+ (or an Array, Symbol, or String naming a method).
  # It is called after the transaction has fully finished, including
  # releasing the store's lock, with a PStore::Receipt describing what
  # really happened.  The block, #commit, and #abort still behave as
  # before; the receipt reports the outcome rather than changing it:
  #
  #   store.transaction(receipt: ->(receipt) { p receipt.status }) do
  #     store[:foo] = 1
  #   end
  #
  # The most recent receipt is also kept in #last_receipt.
  #
  # Raises an exception if called within a transaction block.
  def transaction(read_only = false, receiver = nil, receipt: nil,
                  on_receipt: nil, callback: nil, &block)
    if receipt_receiver?(read_only) && receiver.nil? && receipt.nil?
      # A receipt receiver may be passed as the first argument.
      receiver = read_only
      read_only = false
    end
    receipt = on_receipt if receipt.nil?
    receipt = callback if receipt.nil?
    requested = receipt.nil? ? receiver : receipt
    capture_only = requested == true
    receipt_callback = (capture_only || requested.nil?) ? nil : normalize_receipt(requested)
    tracking = capture_only || !receipt_callback.nil?
    value = nil
    snapshot = nil
    finished_table = nil
    state = nil
    failure = nil
    if !@thread_safe
      raise PStore::Error, "nested transaction" unless @lock.try_lock
    else
      begin
        @lock.lock
      rescue ThreadError
        raise PStore::Error, "nested transaction"
      end
    end
    begin
      @rdonly = read_only
      @abort = false
      file = open_and_lock_file(@filename, read_only)
      if file
        begin
          @table, checksum, original_data_size = load_data(file, read_only)
          snapshot = deep_copy(@table) if tracking

          catch(self) do
            value = call_block(block)
          end

          if !@abort && !read_only
            written = save_data(checksum, original_data_size, file)
            state = written ? :committed : :unchanged
            if written
              finished_table = deep_copy(@table) if tracking
            else
              finished_table = snapshot if tracking
            end
          elsif @abort
            state = :aborted
          else
            state = :read_only
            finished_table = snapshot if tracking
          end
        ensure
          file.close
        end
      else
        # This can only occur if read_only == true.
        @table = {}
        snapshot = deep_copy(@table) if tracking
        catch(self) do
          value = call_block(block)
        end
        state = @abort ? :aborted : :read_only
        finished_table = snapshot if tracking && state == :read_only
      end
    rescue Exception => error
      failure = error
      # If the write completed before the failure, keep the finished table so
      # the receipt still reports what really landed on disk.
      finished_table = nil unless state == :committed
      state = :error
      raise
    ensure
      @lock.unlock
      if tracking
        result = build_receipt(state || :error, snapshot, finished_table, value, failure)
        @last_receipt = result
        if receipt_callback
          begin
            receipt_callback.call(result)
          rescue Exception
            raise if failure.nil?
          end
        end
      end
    end
    value
  end

  # Opens a transaction and makes the outcome available.
  #
  # With +receiver+ given, behaves like PStore#transaction with the
  # +receipt+ keyword and returns the PStore::Receipt.
  # With +receiver+ omitted, returns the PStore::Receipt for the
  # transaction that just finished.
  #
  #   receipt = store.transaction_with_receipt { store[:foo] = 1 }
  #   receipt.status # => :committed
  def transaction_with_receipt(receiver = nil, read_only = false, &block)
    if receiver == true || receiver == false
      read_only = receiver
      receiver = nil
    end
    transaction(read_only, receipt: receiver.nil? ? true : receiver, &block)
    @last_receipt
  end
  alias transaction_receipt transaction_with_receipt
  alias transaction_report transaction_with_receipt

  private
  # :stopdoc:

  # Normalize a receipt receiver into a callable object, or +nil+.
  #
  # The receiver may be anything that responds to +call+ (a Proc, a Method,
  # an object with a +call+ method, or a PStore), an Array of the form
  # +[receiver, method_name]+, or a Symbol or String naming a method on
  # this store.
  def receipt_receiver?(object)
    return false if object.nil? || object == true || object == false
    return true if object.respond_to?(:call)
    return true if object.is_a?(Symbol)
    return true if object.is_a?(String)
    return true if object.is_a?(Array) && object.size == 2
    false
  end

  def normalize_receipt(receiver)
    return nil if receiver.nil? || receiver == true
    if receiver.is_a?(Array)
      target, method = receiver
      target = self if target.nil?
      return lambda { |receipt| target.public_send(method, receipt) }
    end
    return receiver if receiver.respond_to?(:call)
    if receiver.is_a?(Symbol) || receiver.is_a?(String)
      return lambda { |receipt| public_send(receiver, receipt) }
    end
    raise ArgumentError, "receipt receiver must respond to call"
  end

  # Call the transaction block.
  def call_block(block)
    return nil unless block
    block.call(self)
  end

  # Build a Receipt comparing the pre-transaction snapshot to the table
  # that really ended up in the file.
  def build_receipt(status, before_table, after_table, value, error)
    added = []
    modified = []
    removed = []
    changes = {}

    if before_table && after_table
      before_table.each_key do |key|
        if !after_table.key?(key)
          removed << key
          changes[key] = Receipt::Change.new(before_table[key], nil)
        end
      end
      after_table.each_key do |key|
        if !before_table.key?(key)
          added << key
          changes[key] = Receipt::Change.new(nil, after_table[key])
        elsif before_table[key] != after_table[key]
          modified << key
          changes[key] = Receipt::Change.new(before_table[key], after_table[key])
        end
      end
    elsif after_table
      after_table.each_key do |key|
        added << key
        changes[key] = Receipt::Change.new(nil, after_table[key])
      end
    end

    Receipt.new(
      status,
      added_keys: added,
      modified_keys: modified,
      removed_keys: removed,
      changes: changes,
      value: value,
      error: error,
      before_table: before_table,
      after_table: after_table,
    )
  end

  # Copy a table of plain values so the receipt is not affected by later
  # mutation of the live table.  The values accepted in receipts are plain
  # strings, integers, +nil+, and arrays or hashes of such values.
  def deep_copy(object)
    case object
    when Hash
      object.each_with_object({}) { |(key, value), copy| copy[deep_copy(key)] = deep_copy(value) }
    when Array
      object.map { |value| deep_copy(value) }
    when String
      object.dup
    else
      object
    end
  end

  # Constant for relieving Ruby's garbage collector.
  CHECKSUM_ALGO = %w[SHA512 SHA384 SHA256 SHA1 RMD160 MD5].each do |algo|
    begin
      break Digest(algo)
    rescue LoadError
    end
  end
  EMPTY_STRING = ""
  EMPTY_MARSHAL_DATA = Marshal.dump({})
  EMPTY_MARSHAL_CHECKSUM = CHECKSUM_ALGO.digest(EMPTY_MARSHAL_DATA)

  EMPTY_MARSHAL_DATA.freeze
  EMPTY_MARSHAL_CHECKSUM.freeze
  private_constant :CHECKSUM_ALGO, :EMPTY_STRING, :EMPTY_MARSHAL_DATA, :EMPTY_MARSHAL_CHECKSUM

  #
  # Open the specified filename (either in read-only mode or in
  # read-write mode) and lock it for reading or writing.
  #
  # The opened File object will be returned. If _read_only_ is true,
  # and the file does not exist, then nil will be returned.
  #
  # All exceptions are propagated.
  #
  def open_and_lock_file(filename, read_only)
    filename = File.path(filename)
    loop do
      if read_only
        begin
          file = File.new(filename, mode: RD_ACCESS | @nofollow, encoding: Encoding::ASCII_8BIT)
        rescue Errno::ENOENT
          return nil
        end
      else
        file = File.new(filename, mode: RDWR_ACCESS | @nofollow, encoding: Encoding::ASCII_8BIT)
      end
      current = false
      begin
        file.flock(read_only ? File::LOCK_SH : File::LOCK_EX)
        # An atomic save may have replaced the file while this lock was pending.
        current = File.identical?(file, filename)
        return file if current
      ensure
        file.close unless current
      end
    end
  end

  # Load the given PStore file.
  # If +read_only+ is true, the unmarshalled Hash will be returned.
  # If +read_only+ is false, a 3-tuple will be returned: the unmarshalled
  # Hash, a checksum of the data, and the size of the data.
  def load_data(file, read_only)
    if read_only
      begin
        table = load(file)
        raise Error, "PStore file seems to be corrupted." unless table.is_a?(Hash)
      rescue EOFError
        raise unless file.size == 0
        # This seems to be a newly-created file.
        table = {}
      end
      table
    else
      data = file.read
      if data.empty?
        # This seems to be a newly-created file.
        table = {}
        checksum = empty_marshal_checksum
        size = empty_marshal_data.bytesize
      else
        table = load(data)
        checksum = CHECKSUM_ALGO.digest(data)
        size = data.bytesize
        raise Error, "PStore file seems to be corrupted." unless table.is_a?(Hash)
      end
      data.replace(EMPTY_STRING)
      [table, checksum, size]
    end
  end

  ON_WINDOWS = true & (/mswin|mingw|bccwin|wince/ =~ RUBY_PLATFORM) # :nodoc:
  private_constant :ON_WINDOWS

  def save_data(original_checksum, original_file_size, file)
    new_data = dump(@table)
    written = false

    if new_data.bytesize != original_file_size || CHECKSUM_ALGO.digest(new_data) != original_checksum
      if @ultra_safe && !ON_WINDOWS
        # Once a file is locked, Windows does not guarantee that the
        # lock will be released until the file is closed.
        save_data_with_atomic_file_rename_strategy(new_data, file)
      else
        save_data_with_fast_strategy(new_data, file)
      end
      written = true
    end

    new_data.replace(EMPTY_STRING)
    written
  end

  def save_data_with_atomic_file_rename_strategy(data, file)
    temp_filename = "#{@filename}.tmp.#{Process.pid}.#{rand 1000000}"
    temp_file = File.new(temp_filename, mode: WR_ACCESS | @nofollow, encoding: Encoding::ASCII_8BIT, perm: 0o000)
    begin
      temp_file.flock(File::LOCK_EX)
      temp_file.write(data)
      temp_file.flush
      temp_file.chmod(file.stat.mode)
      File.rename(temp_filename, @filename)
    rescue Exception
      File.unlink(temp_file) rescue nil
      raise
    ensure
      temp_file.close
    end
  end

  def save_data_with_fast_strategy(data, file)
    file.rewind
    file.write(data)
    file.truncate(data.bytesize)
  end


  # This method is just a wrapped around Marshal.dump
  # to allow subclass overriding used in YAML::Store.
  def dump(table)  # :nodoc:
    Marshal::dump(table)
  end

  # This method is just a wrapped around Marshal.load.
  # to allow subclass overriding used in YAML::Store.
  def load(content)  # :nodoc:
    Marshal::load(content)
  end

  def empty_marshal_data
    EMPTY_MARSHAL_DATA
  end
  def empty_marshal_checksum
    EMPTY_MARSHAL_CHECKSUM
  end
end
