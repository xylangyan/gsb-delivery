require 'monitor'

require 'concurrent/errors'
require 'concurrent/promises'

module Concurrent
  module Promises

    # Reconciles the manifests of batches which are still being collected.
    #
    # A batch is registered once and its result future is retained for the
    # whole life of the batch. Correcting a manifest never replaces the
    # future returned by {#register}; it only swaps the manifest which the
    # batch is following.
    #
    # A manifest describes four files:
    #
    # - +:a+ - the primary (official) index
    # - +:b+ - the backup index
    # - +:c+ - the backup checksum file
    # - +:d+ - the release signature
    #
    # The primary route is A+D and is always preferred. The backup route
    # B+C+D is used only after A has been rejected. A rejection of D makes
    # both routes impossible and settles the batch immediately.
    #
    # Reads are deduplicated by key. When +mirror+, +path+ and +revision+ are
    # supplied they form the key, otherwise any object can be used as the key.
    # A read is started at most once and is shared by every batch referring
    # to it.
    #
    # @example
    #   reconciler = Concurrent::Promises.batch_reconciler
    #
    #   c7 = reconciler.register_read(:c7)
    #   d  = reconciler.register_read(:d1)
    #
    #   result = reconciler.register(:batch, version: 1,
    #                               a: :a1, b: :b1, c: c7, d: d)
    #
    #   d.fulfill
    #   reconciler.reconcile(:batch => [1, {version: 2, a: :a2, b: :b2,
    #                                       c: :c8, d: :d2}])
    class BatchReconciler

      # Identity of a read. Two reads with the same mirror, path and revision
      # are interchangeable and therefore shared.
      class ReadKey
        attr_reader :mirror, :path, :revision

        def initialize(mirror, path, revision)
          @mirror   = mirror
          @path     = path
          @revision = revision
        end

        alias_method :version, :revision
        alias_method :file_version, :revision

        def to_a
          [@mirror, @path, @revision]
        end

        def to_h
          {mirror: @mirror, path: @path, revision: @revision}
        end

        def ==(other)
          case other
          when ReadKey
            to_a == other.to_a
          when ::Array
            to_a == other
          else
            false
          end
        end

        alias_method :eql?, :==

        def hash
          to_a.hash
        end

        def inspect
          "#<#{self.class.name} #{to_a.inspect}>"
        end

        alias_method :to_s, :inspect
      end

      # A schedulable read. A read may be withdrawn only while it has not
      # started. Once started it is allowed to finish naturally.
      class Read
        attr_reader :key, :mirror, :path, :revision

        def initialize(key, mirror: nil, path: nil, revision: nil,
                       provider: nil, future: nil, executor: :io,
                       exclusive: false)
          @key        = key
          @mirror     = mirror
          @path       = path
          @revision   = revision
          @provider   = provider
          @executor   = executor
          @exclusive  = exclusive ? true : false
          @monitor    = Monitor.new
          @resolvable = Promises.resolvable_future
          @scheduled  = false
          @started    = false
          @resolved   = false
          @withdrawn  = false
          @success    = nil
          @listeners  = []
          @resolvable.on_resolution! do |fulfilled, _value, _reason|
            track_resolution(fulfilled)
          end
          attach_future(future) if future
        end

        alias_method :version, :revision
        alias_method :file_version, :revision

        # A future following this read. Its result is the read's result.
        def future
          @resolvable.with_hidden_resolvable
        end

        alias_method :to_future, :future

        # The underlying future. The collector can resolve it directly.
        def resolvable
          @resolvable
        end

        def scheduled?
          @monitor.synchronize { @scheduled }
        end

        def started?
          @monitor.synchronize { @started }
        end

        alias_method :dispatched?, :started?
        alias_method :running?, :started?

        def exclusive?
          @exclusive
        end

        def resolved?
          @monitor.synchronize { @resolved && !@withdrawn }
        end

        def withdrawn?
          @monitor.synchronize { @withdrawn }
        end

        def pending?
          @monitor.synchronize { !@resolved && !@withdrawn }
        end

        def fulfilled?
          @monitor.synchronize { @resolved && !@withdrawn && @success }
        end

        def rejected?
          @monitor.synchronize { @resolved && !@withdrawn && !@success }
        end

        # Marks the read as scheduled. Scheduling itself does not start the
        # read, which keeps it possible to withdraw a read which is still
        # waiting to execute.
        def schedule
          @monitor.synchronize do
            return false if @started || @resolved || @withdrawn
            @scheduled = true
          end
          true
        end

        # Starts the read. If a provider was supplied it is evaluated. A read
        # resolved by the collector through its future may be marked started
        # without a provider.
        def start
          provider = nil
          @monitor.synchronize do
            return false if @started || @resolved || @withdrawn
            @scheduled = true
            @started   = true
            provider   = @provider
          end

          run_provider(provider) if provider
          true
        end

        alias_method :dispatch, :start
        alias_method :run, :start

        # Withdraws a read which has not started. A withdrawn read can never
        # start.
        def withdraw(reason = :withdrawn, notify: true)
          @monitor.synchronize do
            return false if @started || @resolved || @withdrawn
            @withdrawn = true
            @resolved  = true
            @success   = false
          end

          @resolvable.reject(Concurrent::CancelledOperationError.new(reason.to_s), false)
          notify_resolved if notify
          true
        end

        alias_method :cancel, :withdraw

        def fulfill(value = true)
          resolve(true, value, nil)
        end

        alias_method :pass, :fulfill
        alias_method :accept, :fulfill

        def reject(reason = :rejected)
          resolve(false, nil, reason)
        end

        alias_method :fail, :reject

        def resolve(fulfilled = true, value = nil, reason = nil)
          @monitor.synchronize do
            return false if @resolved || @withdrawn
            @resolved = true
            @started  = true
            @success  = fulfilled
          end

          @resolvable.resolve(fulfilled, value, reason, false)
          notify_resolved
          true
        end

        def add_listener(listener)
          @monitor.synchronize { @listeners << listener }
          self
        end

        def remove_listener(listener)
          @monitor.synchronize { @listeners.delete(listener) }
          self
        end

        def value(*args)
          @resolvable.value(*args)
        end

        def reason(*args)
          @resolvable.reason(*args)
        end

        def result(*args)
          @resolvable.result(*args)
        end

        def state
          @monitor.synchronize do
            if @withdrawn
              :withdrawn
            elsif @resolved
              @success ? :fulfilled : :rejected
            elsif @started
              :started
            elsif @scheduled
              :scheduled
            else
              :pending
            end
          end
        end

        def inspect
          "#<#{self.class.name} #{@key.inspect} #{state}>"
        end

        alias_method :to_s, :inspect

        private

        def track_resolution(fulfilled)
          changed = @monitor.synchronize do
            if @resolved
              false
            else
              @resolved = true
              @started  = true
              @success  = fulfilled
              true
            end
          end
          notify_resolved if changed
        end

        def attach_future(future)
          future.on_resolution! do |fulfilled, value, reason|
            resolve(fulfilled, value, reason)
          end
        end

        def run_provider(provider)
          value = if provider.respond_to?(:arity) && provider.arity == 0
                    provider.call
                  else
                    provider.call(self)
                  end

          case value
          when Read
            value.future.on_resolution! do |fulfilled, result_value, reason|
              resolve(fulfilled, result_value, reason)
            end
          when Promises::AbstractEventFuture
            value.on_resolution! do |fulfilled, result_value, reason|
              resolve(fulfilled, result_value, reason)
            end
          when ::Hash
            if value.key?(:fulfilled)
              resolve(value[:fulfilled], value[:value], value[:reason])
            else
              resolve(true, value, nil)
            end
          when false
            resolve(false, nil, :rejected)
          else
            resolve(true, value, nil)
          end
        rescue Exception => error
          resolve(false, nil, error)
        end

        def notify_resolved
          listeners = @monitor.synchronize { @listeners.dup }
          listeners.each { |listener| listener.read_resolved(self) }
        end
      end

      # A manifest version together with the reads for the four files.
      class Manifest
        SLOT_ALIASES = {
          a: :a, A: :a, official: :a, official_index: :a,
          primary: :a, primary_index: :a, formal: :a, formal_index: :a,
          index: :a,
          b: :b, B: :b, backup: :b, backup_index: :b,
          c: :c, C: :c, checksum: :c, backup_checksum: :c,
          backup_checksum_file: :c, checksum_file: :c,
          d: :d, D: :d, signature: :d, release_signature: :d,
          release_sign: :d, sign: :d
        }.freeze

        attr_reader :version, :slots

        def initialize(version = nil, a = nil, b = nil, c = nil, d = nil, **options)
          options = symbolize_options(options)

          if version.is_a?(::Hash) && a.nil? && b.nil? && c.nil? && d.nil?
            options = symbolize_options(version).merge(options)
            version = nil
          elsif version.is_a?(::Array) && a.nil? && b.nil? && c.nil? && d.nil?
            values  = version
            if values.size >= 5
              version = values[0]
              a, b, c, d = values[1], values[2], values[3], values[4]
            elsif values.size == 4
              version = options.delete(:version) ||
                  options.delete(:manifest_version) ||
                  options.delete(:expected_version)
              a, b, c, d = values[0], values[1], values[2], values[3]
            elsif values.size == 2 && (values[1].is_a?(::Hash) || values[1].is_a?(Manifest))
              version = values[0]
              a       = values[1]
            else
              raise ArgumentError, "cannot understand manifest #{version.inspect}"
            end
          end

          if a.is_a?(Manifest) && b.nil? && c.nil? && d.nil?
            embedded = a
            version  ||= embedded.version
            options  = embedded.slots.merge(options)
            a        = nil
          elsif a.is_a?(::Hash) && b.nil? && c.nil? && d.nil?
            options = symbolize_options(a).merge(options)
            a       = nil
          end

          nested = options.delete(:files) || options.delete(:entries) ||
              options.delete(:slots) || options.delete(:reads)
          options = symbolize_options(nested).merge(options) if nested.is_a?(::Hash)

          if version.nil?
            version = options.delete(:version) ||
                options.delete(:manifest_version) ||
                options.delete(:expected_version)
          end

          options.each do |key, value|
            slot = SLOT_ALIASES[key]
            next unless slot
            case slot
            when :a then a ||= value
            when :b then b ||= value
            when :c then c ||= value
            when :d then d ||= value
            end
          end

          @version = version
          @slots   = {a: a, b: b, c: c, d: d}.freeze
          freeze
        end

        alias_method :manifest_version, :version

        def [](slot)
          key = slot.is_a?(::String) ? slot.to_sym : slot
          @slots[SLOT_ALIASES.fetch(key, key)]
        end

        def a
          @slots[:a]
        end

        def b
          @slots[:b]
        end

        def c
          @slots[:c]
        end

        def d
          @slots[:d]
        end

        def files
          @slots
        end

        def roles
          @slots.keys
        end

        def each
          return enum_for(:each) unless block_given?
          @slots.each { |role, read| yield role, read }
          self
        end

        def to_h
          @slots.merge(version: @version)
        end

        def inspect
          "#<#{self.class.name} version=#{@version.inspect} #{@slots.inspect}>"
        end

        alias_method :to_s, :inspect

        private

        def symbolize_options(options)
          options.each_with_object({}) do |(key, value), result|
            result[key.respond_to?(:to_sym) ? key.to_sym : key] = value
          end
        end
      end

      # The file roles actually used by a settled batch. It behaves like an
      # array of symbols and also compares equal to strings in any case.
      class FileList < ::Array
        def initialize(*roles)
          super(roles.flatten.map { |role| role.to_s.downcase.to_sym })
        end

        def ==(other)
          if other.is_a?(::Array)
            other.map { |role| role.to_s.downcase.to_sym } == to_a
          else
            super
          end
        end

        alias_method :eql?, :==

        def to_a
          ::Array.new(self)
        end

        def inspect
          to_a.inspect
        end

        alias_method :to_s, :inspect
      end

      # The value of a settled batch.
      class Result
        attr_reader :batch_id, :manifest_version, :files, :reason

        def initialize(batch_id, manifest_version, files, success, reason = nil)
          @batch_id         = batch_id
          @manifest_version = manifest_version
          @files            = files.is_a?(FileList) ? files : FileList.new(files)
          @success          = success
          @reason           = reason
          freeze
        end

        alias_method :version, :manifest_version

        def success?
          @success
        end

        alias_method :fulfilled?, :success?
        alias_method :accepted?, :success?

        def rejected?
          !@success
        end

        alias_method :failed?, :rejected?

        def used_files
          @files
        end

        alias_method :actual_files, :used_files
        alias_method :adopted_files, :used_files

        def to_h
          {batch_id: @batch_id, manifest_version: @manifest_version,
           version: @manifest_version, files: @files, reason: @reason}
        end

        def [](key)
          return to_h[key] unless key.is_a?(::String)
          to_h[key.to_sym]
        end

        def fetch(key, *default, &block)
          to_h.fetch(key, *default, &block)
        end

        def each(&block)
          to_h.each(&block)
        end

        def to_hash
          to_h
        end

        def dig(key, *rest)
          value = self[key]
          rest.empty? ? value : value && value.dig(*rest)
        end

        def keys
          to_h.keys
        end

        def to_a
          to_h.to_a
        end

        def ==(other)
          case other
          when Result
            @batch_id == other.batch_id &&
                @manifest_version == other.manifest_version &&
                @files == other.files &&
                @success == other.success?
          when ::Hash
            normalized = other.each_with_object({}) do |(key, value), result|
              result[key.to_sym] = value
            end
            version = normalized[:manifest_version] || normalized[:version]
            files   = normalized[:files] || normalized[:used_files]
            batch   = normalized[:batch_id]
            (batch.nil? || batch == @batch_id) &&
                (version.nil? || version == @manifest_version) &&
                (files.nil? || @files == files)
          when ::Array
            @files == other
          else
            super
          end
        end

        def inspect
          "#<#{self.class.name} batch=#{@batch_id.inspect} version=#{@manifest_version.inspect} " \
              "files=#{@files.inspect} success=#{@success}>"
        end

        alias_method :to_s, :inspect
      end

      # Reason attached to a rejected result. It compares equal to the
      # equivalent symbols and strings.
      class Failure < Concurrent::Error
        ALIASES = {
          d_rejected: [:d_rejected, :signature_rejected, :release_signature_rejected,
                       :signature, :release_signature, :d],
          both_paths_failed: [:both_paths_failed, :no_viable_path, :all_paths_rejected,
                              :no_path, :paths_exhausted]
        }.freeze

        attr_reader :code, :files, :detail, :batch_id, :manifest_version

        def initialize(code, files: [], cause: nil, batch_id: nil, manifest_version: nil)
          @code             = code
          @files            = files.is_a?(FileList) ? files : FileList.new(files)
          @detail           = cause
          @batch_id         = batch_id
          @manifest_version = manifest_version
          super(message_text)
        end

        def message_text
          @detail ? "#{@code}: #{@detail}" : @code.to_s
        end

        def message
          message_text
        end

        alias_method :to_s, :message
        alias_method :to_sym, :code
        alias_method :reason, :code
        alias_method :cause, :detail
        alias_method :detail_message, :detail

        def ==(other)
          case other
          when Failure
            @code == other.code
          when ::Symbol
            @code == other || ALIASES.fetch(@code, []).include?(other)
          when ::String
            self == other.to_sym
          else
            super
          end
        end

        alias_method :eql?, :==

        def hash
          @code.hash
        end

        def inspect
          "#<#{self.class.name} #{@code} files=#{@files.inspect}>"
        end
      end

      # Internal batch state, protected by the reconciler monitor.
      class Batch
        attr_reader :id, :resolvable, :result_future
        attr_accessor :manifest, :slots, :settled

        def initialize(id, manifest, slots)
          @id            = id
          @manifest      = manifest
          @slots         = slots
          @resolvable    = Promises.resolvable_future
          @result_future = @resolvable.with_hidden_resolvable
          @settled       = false
        end

        def settled?
          @settled
        end

        private

        def initialize_copy(_other)
          raise TypeError, 'a batch cannot be copied'
        end
      end

      attr_reader :executor, :autostart

      # @param [Executor, :io, :fast] executor default executor for reads
      #   which supply their own provider.
      # @param [#call, nil] scheduler optional callable invoked with a Read
      #   when the reconciler decides to start it. The scheduler is
      #   responsible for calling +read.start+.
      # @param [Symbol] autostart
      #   - +:primary+ starts A and D immediately, B and C only when needed
      #   - +:all+ starts every read referenced by a manifest
      #   - +:none+ leaves starting to the collector
      def initialize(executor: :io, scheduler: nil, autostart: :primary,
                     reads: nil, batches: nil)
        @monitor    = Monitor.new
        @executor   = executor
        @scheduler  = scheduler
        @autostart  = normalize_autostart(autostart)
        @reads      = {}
        @aliases    = {}
        @references = {}
        @batches    = {}
        register_reads(reads) if reads
        register_all(batches) if batches
      end

      # Registers a schedulable read. Reads with the same mirror, path and
      # revision, or the same explicit key, are shared.
      #
      # @return [Read]
      def register_read(key = nil, mirror: nil, path: nil, revision: nil,
                        version: nil, future: nil, provider: nil, executor: nil,
                        exclusive: false, **options, &block)
        if key.is_a?(::Hash)
          descriptor = key.merge(options)
          key        = descriptor.delete(:key) || descriptor.delete(:read_key)
          mirror     = descriptor.delete(:mirror)
          path       = descriptor.delete(:path)
          revision   = descriptor.delete(:revision) || descriptor.delete(:version)
          future     = descriptor.delete(:future)
          provider   = descriptor.delete(:provider) || descriptor.delete(:task)
          exclusive  = descriptor.delete(:exclusive) if descriptor.key?(:exclusive)
          block    ||= descriptor.delete(:block)
        end

        revision ||= version
        provider ||= block
        key      ||= options.delete(:key) || options.delete(:read_key)
        mirror   ||= options.delete(:mirror)
        path     ||= options.delete(:path)
        revision ||= options.delete(:revision) || options.delete(:version)

        @monitor.synchronize do
          canonical = canonical_key(key, mirror, path, revision)
          existing  = @reads[canonical]
          existing  = @aliases[key] if existing.nil? && key
          return existing if existing

          read = Read.new(canonical, mirror: mirror, path: path, revision: revision,
                          provider: provider, future: future,
                          executor: executor || @executor,
                          exclusive: exclusive)
          @reads[canonical]     = read
          @aliases[canonical]   = read
          @aliases[key]         = read if key
          read.add_listener(self)
          read
        end
      end

      alias_method :register_fetch, :register_read
      alias_method :add_read, :register_read

      # Looks up a read by key.
      def read(key)
        @monitor.synchronize do
          @aliases[key] || @aliases[canonical_lookup_key(key)]
        end
      end
      alias_method :fetch, :read
      alias_method :read_key, :read

      # Registers a batch and returns its result future.
      #
      # @return [Promises::Future]
      def register(*args, **options)
        batch_id, manifest, version, reads = parse_registration(args, options)
        manifest = coerce_manifest(manifest, version: version)

        @monitor.synchronize do
          raise Concurrent::Error, "batch #{batch_id.inspect} is already registered" if @batches.key?(batch_id)

          register_reads(reads) if reads
          prepared = prepare_slots(manifest, reads)
          batch    = Batch.new(batch_id, manifest, prepared)
          @batches[batch_id] = batch
          @references        = referenced_reads
          activate(batch)
          evaluate(batch)
          batch.result_future
        end
      end

      alias_method :register_batch, :register
      alias_method :add_batch, :register

      # Registers a group of batches. +batches+ may be a Hash of
      # +batch_id => manifest+ or an array of registration descriptors.
      # @return [Hash{batch_id => Future}]
      def register_all(batches)
        case batches
        when ::Hash
          batches.each_with_object({}) do |(batch_id, descriptor), futures|
            futures[batch_id] = if descriptor.is_a?(::Hash)
                                  register(batch_id, descriptor)
                                else
                                  register(batch_id, descriptor)
                                end
          end
        when ::Array
          batches.each_with_object({}) do |descriptor, futures|
            future = if descriptor.is_a?(::Hash)
                       register(descriptor)
                     elsif descriptor.is_a?(::Array)
                       register(*descriptor)
                     else
                       register(descriptor)
                     end
            batch_id = if descriptor.is_a?(::Hash)
                         descriptor[:batch_id] || descriptor[:id] ||
                             descriptor[:batch]
                       elsif descriptor.is_a?(::Array)
                         descriptor[0]
                       end
            futures[batch_id] = future if batch_id
          end
        else
          raise ArgumentError, "cannot understand batches #{batches.inspect}"
        end
      end

      alias_method :register_batches, :register_all

      # Atomically corrects a group of unclosed batch manifests.
      #
      # Updates may be one of:
      #
      #   {batch_id => [expected_version, replacement_manifest]}
      #   {batch_id => {expected_version: v, manifest: m}}
      #   {batch_id => {expected_manifest_version: v, replacement_manifest: m}}
      #
      # The correction is all-or-nothing. If any batch is unknown, has a
      # different version, or is already settled, the method returns false
      # and no batch is changed.
      #
      # @return [true, false]
      def reconcile(updates = nil, **kwargs)
        if updates.nil?
          updates = kwargs
        elsif kwargs.any?
          updates = updates.merge(kwargs) if updates.is_a?(::Hash)
        end
        parsed = parse_updates(updates)
        return false unless parsed.map { |entry| entry[:batch_id] }.uniq.size == parsed.size

        @monitor.synchronize do
          return false unless parsed.all? { |entry| valid_update?(entry) }

          prepared = parsed.map { |entry| entry.merge(slots: prepare_slots(entry[:manifest])) }
          apply_updates(prepared)
          true
        end
      end

      alias_method :reconcile_batches, :reconcile
      alias_method :correct, :reconcile
      alias_method :correct_batches, :reconcile
      alias_method :update_batches, :reconcile
      alias_method :reconcile_manifests, :reconcile

      # Same as {#reconcile} but raises when the correction cannot be applied.
      def reconcile!(updates)
        return true if reconcile(updates)
        raise Concurrent::Error, 'batch reconciliation could not be applied'
      end

      alias_method :correct!, :reconcile!
      alias_method :reconcile_batches!, :reconcile!

      # Returns the result future of a registered batch.
      def future(batch_id)
        @monitor.synchronize do
          batch = @batches[batch_id]
          batch && batch.result_future
        end
      end

      alias_method :result_future, :future
      alias_method :future_for, :future

      def manifest(batch_id)
        @monitor.synchronize do
          batch = @batches[batch_id]
          batch && batch.manifest
        end
      end

      def manifest_version(batch_id)
        current = manifest(batch_id)
        current && current.version
      end

      def settled?(batch_id)
        @monitor.synchronize do
          batch = @batches[batch_id]
          batch ? batch.settled? : false
        end
      end

      alias_method :closed?, :settled?

      def result(batch_id)
        pending = future(batch_id)
        return nil unless pending
        pending.resolved? ? pending.result : nil
      end

      def batch_ids
        @monitor.synchronize { @batches.keys }
      end

      def batches
        @monitor.synchronize { @batches.dup }
      end

      def reads
        @monitor.synchronize { @reads.dup }
      end

      def read_states
        @monitor.synchronize do
          @reads.values.each_with_object({}) do |read, states|
            states[read.key] = read.state
          end
        end
      end

      # Starts a read which is currently waiting. Returns true when this call
      # started it.
      def start_read(key)
        target = key.is_a?(Read) ? key : read(key)
        return false unless target

        if @scheduler
          @scheduler.call(target)
          true
        else
          target.start
        end
      end

      alias_method :dispatch_read, :start_read
      alias_method :schedule_read, :start_read

      def resolve_read(key, fulfilled = true, value = nil, reason = nil)
        target = key.is_a?(Read) ? key : read(key)
        target && target.resolve(fulfilled, value, reason)
      end

      def fulfill_read(key, value = true)
        target = key.is_a?(Read) ? key : read(key)
        target && target.fulfill(value)
      end

      def reject_read(key, reason = :rejected)
        target = key.is_a?(Read) ? key : read(key)
        target && target.reject(reason)
      end

      def pass_read(key, value = true)
        fulfill_read(key, value)
      end

      def fail_read(key, reason = :rejected)
        reject_read(key, reason)
      end

      def resolve_reads(resolutions)
        resolutions.each do |key, resolution|
          case resolution
          when ::Array
            resolve_read(key, *resolution)
          when ::Hash
            resolve_read(key,
                         resolution.fetch(:fulfilled, true),
                         resolution[:value],
                         resolution[:reason])
          when false
            reject_read(key)
          else
            fulfill_read(key, resolution)
          end
        end
        self
      end

      def start_reads(keys)
        keys.each { |key| start_read(key) }
        self
      end

      # @!visibility private
      def read_resolved(_read)
        @monitor.synchronize do
          batches = @batches.values.reject(&:settled?)
          batches.each { |batch| activate(batch) }
          batches.each { |batch| evaluate(batch) }
        end
      end

      private

      def parse_registration(args, options)
        options = symbolize_options(options)
        reads   = options.delete(:reads) || options.delete(:fetches)
        version = options.delete(:version) || options.delete(:manifest_version)

        if args.size == 1 && args[0].is_a?(::Hash)
          descriptor = symbolize_options(args[0]).merge(options)
          batch_id   = descriptor.delete(:batch_id) || descriptor.delete(:id) ||
              descriptor.delete(:batch)
          manifest   = descriptor.delete(:manifest) ||
              descriptor.delete(:replacement_manifest)
          version  ||= descriptor.delete(:version) ||
              descriptor.delete(:manifest_version)
          reads    ||= descriptor.delete(:reads) || descriptor.delete(:fetches)
          options    = descriptor
          manifest ||= options unless options.empty?
        else
          batch_id = args[0]
          manifest = args[1]
          if args.size > 2
            if manifest.nil?
              manifest = args[2]
            elsif manifest.is_a?(::Hash) || manifest.is_a?(Manifest)
              version ||= args[2]
            else
              options = {version: manifest}.merge(options)
              manifest = args[2]
            end
          end
          if manifest.nil? || manifest.is_a?(::Hash) || manifest.is_a?(Manifest)
            manifest ||= options unless options.empty?
          else
            options = {version: manifest}.merge(options)
            manifest = options unless options.empty?
          end
        end

        version ||= options[:version] if options.is_a?(::Hash)
        raise ArgumentError, 'a batch registration needs an id' if batch_id.nil?
        [batch_id, manifest, version, reads]
      end

      def normalize_autostart(value)
        case value
        when :primary, :all, :none
          value
        when true
          :all
        when false, nil
          :none
        else
          raise ArgumentError, "unknown autostart #{value.inspect}"
        end
      end

      def canonical_key(key, mirror, path, revision)
        if !mirror.nil? && !path.nil? && !revision.nil?
          ReadKey.new(mirror, path, revision)
        elsif key
          canonical_lookup_key(key)
        else
          raise ArgumentError, 'a read needs a key or mirror, path and revision'
        end
      end

      def canonical_lookup_key(key)
        if key.is_a?(::Array) && key.size == 3
          ReadKey.new(key[0], key[1], key[2])
        elsif key.is_a?(::Hash) &&
            key.key?(:mirror) && key.key?(:path) &&
            (key.key?(:revision) || key.key?(:version))
          ReadKey.new(key[:mirror], key[:path], key[:revision] || key[:version])
        else
          key
        end
      end

      def register_reads(reads)
        if reads.is_a?(::Array)
          reads.each do |descriptor|
            case descriptor
            when Read
              alias_read(descriptor.key, descriptor)
            when ::Hash
              descriptor = symbolize_options(descriptor)
              key        = descriptor[:key] || descriptor[:read_key] ||
                  [descriptor[:mirror], descriptor[:path],
                   descriptor[:revision] || descriptor[:version]]
              register_read(descriptor.merge(key: key))
            else
              register_read(descriptor)
            end
          end
          return
        end

        reads.each do |key, descriptor|
          case descriptor
          when Read
            alias_read(key, descriptor)
          when ::Hash
            register_read(descriptor.merge(key: descriptor[:key] || key))
          when ::Proc
            register_read(key, provider: descriptor)
          when Promises::AbstractEventFuture
            register_read(key, future: descriptor)
          else
            register_read(key, provider: descriptor) if descriptor.respond_to?(:call)
          end
        end
      end

      def alias_read(key, target)
        @monitor.synchronize do
          @aliases[key]        = target
          @aliases[target.key] = target
        end
      end

      def coerce_manifest(manifest, version: nil, **options)
        case manifest
        when Manifest
          manifest
        when ::Hash
          manifest = symbolize_options(manifest)
          Manifest.new(manifest.merge(version: manifest[:version] ||
              manifest[:manifest_version] || version))
        when ::Array
          Manifest.new(manifest)
        when nil
          Manifest.new(version, options[:a], options[:b], options[:c], options[:d])
        else
          if manifest.respond_to?(:to_h)
            hash = symbolize_options(manifest.to_h)
            Manifest.new(hash.merge(version: version ||
                hash[:version] || hash[:manifest_version]))
          else
            raise ArgumentError, "cannot convert #{manifest.inspect} to a manifest"
          end
        end
      end

      def symbolize_options(options)
        options.each_with_object({}) do |(key, value), result|
          result[key.respond_to?(:to_sym) ? key.to_sym : key] = value
        end
      end

      def prepare_slots(manifest, reads = nil)
        slots = {a: prepare_read(manifest.a, :a, reads),
                 b: prepare_read(manifest.b, :b, reads),
                 c: prepare_read(manifest.c, :c, reads),
                 d: prepare_read(manifest.d, :d, reads)}
        slots.freeze
      end

      def prepare_read(descriptor, slot, reads = nil)
        case descriptor
        when Read
          alias_read(descriptor.key, descriptor)
          descriptor
        when ::Hash
          key      = descriptor[:key] || descriptor[:read_key] || descriptor[:id]
          key    ||= [descriptor[:mirror], descriptor[:path],
                      descriptor[:revision] || descriptor[:version]]
          existing = read(key)
          return existing if existing
          register_read(descriptor.merge(key: key))
        when Promises::AbstractEventFuture
          register_read(descriptor.object_id, future: descriptor)
        when ::Proc
          register_read(descriptor.object_id, provider: descriptor)
        when nil
          raise ArgumentError, "manifest is missing file #{slot.to_s.upcase}"
        else
          existing = read(descriptor)
          return existing if existing

          if reads && reads.key?(descriptor)
            register_reads(descriptor => reads[descriptor])
          end
          register_read(descriptor)
        end
      end

      def parse_updates(updates)
        case updates
        when ::Hash
          updates.map do |batch_id, update|
            if batch_id.is_a?(::Hash) && update.nil?
              hash = symbolize_options(batch_id)
              parse_update(hash[:batch_id] || hash[:id], hash)
            else
              parse_update(batch_id, update)
            end
          end
        when ::Array
          updates.map do |update|
            if update.is_a?(::Array)
              parse_update(update[0], update[1..-1])
            elsif update.respond_to?(:to_h)
              hash = symbolize_options(update.to_h)
              parse_update(hash[:batch_id] || hash[:id], hash)
            else
              raise ArgumentError, "cannot understand update #{update.inspect}"
            end
          end
        else
          raise ArgumentError, "cannot understand updates #{updates.inspect}"
        end
      end

      def parse_update(batch_id, update)
        case update
        when ::Array
          expected = update[0]
          manifest = coerce_manifest(update[1])
        when ::Hash
          update   = symbolize_options(update)
          expected = update[:expected_version] ||
              update[:expected_manifest_version] ||
              update[:expected] ||
              update[:version]
          replacement = update[:manifest] || update[:replacement] ||
              update[:replacement_manifest] || update[:new_manifest]
          manifest = coerce_manifest(replacement) if replacement
        when Manifest
          expected = update.version
          manifest = update
        else
          raise ArgumentError, "cannot understand update #{update.inspect}"
        end

        if manifest.nil? && update.is_a?(::Hash)
          manifest = coerce_manifest(update)
          expected ||= manifest.version
        end
        raise ArgumentError, 'an update needs an expected version' if expected.nil?
        raise ArgumentError, 'an update needs a replacement manifest' if manifest.nil?

        batch = @monitor.synchronize { @batches[batch_id] }
        {batch_id: batch_id, expected: expected, manifest: manifest, batch: batch}
      end

      def valid_update?(entry)
        batch = entry[:batch]
        batch && !batch.settled? && batch.manifest.version == entry[:expected]
      end

      # Swaps the slots of all batches while keeping the read reference counts
      # consistent. Reads used by both the old and the new manifests are
      # reused; reads which become unused are withdrawn if they have not
      # started yet.
      def apply_updates(entries)
        before = referenced_reads

        entries.each do |entry|
          batch = entry[:batch]
          batch.manifest = entry[:manifest]
          batch.slots    = entry[:slots]
        end

        @references = referenced_reads
        before.each_key do |target|
          withdraw_if_unused(target) unless @references.key?(target)
        end

        entries.each do |entry|
          activate(entry[:batch])
          evaluate(entry[:batch])
        end
      end

      def referenced_reads
        references = {}
        @batches.each_value do |batch|
          next if batch.settled?
          batch.slots.each_value do |target|
            references[target] = (references[target] || 0) + 1
          end
        end
        references
      end

      def withdraw_if_unused(target)        return if target.started? || target.resolved? || target.withdrawn?
        target.withdraw(:withdrawn, notify: false)
      end

      def activate(batch)
        return if batch.settled?

        case @autostart
        when :all
          batch.slots.each_value { |target| ensure_started(target) }
        when :primary
          ensure_started(batch.slots[:a])
          ensure_started(batch.slots[:d])
          activate_backup(batch) if slot_state(batch, :a) == :rejected
        end
      end

      def activate_backup(batch)
        ensure_started(batch.slots[:b])
        ensure_started(batch.slots[:c])
      end

      def ensure_started(target)
        return unless target
        return if target.started? || target.resolved? || target.withdrawn?

        target.schedule
        if @scheduler
          @scheduler.call(target)
        else
          target.start
        end
      end

      def slot_state(batch, slot)
        read_state(batch.slots[slot])
      end

      def read_state(target)
        return :withdrawn unless target
        target.state
      end

      def evaluate(batch)
        return if batch.settled?

        a = slot_state(batch, :a)
        b = slot_state(batch, :b)
        c = slot_state(batch, :c)
        d = slot_state(batch, :d)

        if d == :rejected || d == :withdrawn
          fail_batch(batch, :d_rejected, [:d])
          return
        end

        if a == :fulfilled
          settle(batch, [:a, :d]) if d == :fulfilled
          return
        end

        if a == :rejected || a == :withdrawn
          # A can no longer pass. Only B+C+D remains.
          if b == :rejected || c == :rejected ||
              b == :withdrawn || c == :withdrawn
            fail_batch(batch, :both_paths_failed, [:a, :b, :c])
            return
          end

          settle(batch, [:b, :c, :d]) if b == :fulfilled && c == :fulfilled && d == :fulfilled
          return
        end

        # The primary route is still possible. Even when B, C and D have
        # already passed, wait for A.
        nil
      end

      def settle(batch, files)
        result      = Result.new(batch.id, batch.manifest.version, FileList.new(files), true)
        batch.settled = true
        release_batch(batch)
        batch.resolvable.fulfill(result, false)
        result
      end

      def fail_batch(batch, code, files)
        failure = Failure.new(code, files: FileList.new(files),
                              batch_id: batch.id,
                              manifest_version: batch.manifest.version)
        result  = Result.new(batch.id, batch.manifest.version,
                             FileList.new(files), false, failure)
        batch.settled = true
        release_batch(batch)
        batch.resolvable.resolve_with(
            InternalStates::PartiallyRejected.new(result, failure), false)
        result
      end

      def release_batch(_batch)
        before      = @references.keys
        @references = referenced_reads
        before.each do |target|
          withdraw_if_unused(target) unless @references.key?(target)
        end
      end
    end

    module FactoryMethods
      def batch_reconciler(**options)
        BatchReconciler.new(**options)
      end

      alias_method :reconciler, :batch_reconciler
      alias_method :batch_collector, :batch_reconciler
    end

    extend FactoryMethods

    Reconciler     = BatchReconciler
    BatchCollector = BatchReconciler
  end

  BatchReconciler = Promises::BatchReconciler
  Reconciler      = Promises::BatchReconciler
  BatchCollector  = Promises::BatchReconciler
end
