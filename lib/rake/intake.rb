# frozen_string_literal: true
require "digest"

module Rake

  ##
  # Rake::Intake supports a long-running intake process that receives raw
  # files for many stations, builds products from them through one shared
  # Rake rule table, and records what was actually used in a shift log
  # (Manifest).
  #
  # When a correction slip for the incoming files of one station arrives,
  # the coordinator prechecks the slip inside the same process: it
  # re-plans only the affected products against the shared rules (in
  # Rake's original trial order) and produces a report, without executing
  # rule actions and without leaving tried tasks behind for the next
  # slip.  Products that were already signed for and are still valid are
  # never reissued.  Once approved, the coordinator commits the slip and
  # reissues exactly the products whose sources changed.
  module Intake

    ##
    # Raised when a correction slip no longer matches the incoming files
    # it refers to: one of those files was corrected again after the slip
    # was issued.  The operator should re-check the files and issue a new
    # slip.
    class StaleSlipError < StandardError
      attr_reader :slip

      def initialize(slip)
        @slip = slip
        super("correction slip for station #{slip.station} is stale: " \
              "the incoming files changed after the slip was issued, " \
              "please re-check them")
      end
    end

    ##
    # The shift log.  Records which files are incoming (received
    # vouchers) and which are generated products, and for every generated
    # file exactly which source versions were used when it was built.
    class Manifest
      # Shift log entry.  +kind+ is +:incoming+ or +:generated+;
      # +sources+ maps each source path actually used to its version.
      Entry = Struct.new(:path, :kind, :version, :sources, :signed) do
        def incoming?
          kind == :incoming
        end

        def generated?
          kind == :generated
        end
      end

      def initialize
        @entries = {}
        @dependents = Hash.new { |hash, key| hash[key] = [] }
      end

      # Record an incoming file (a received voucher) with its +version+.
      def record_incoming(path, version)
        @entries[path] = Entry.new(path, :incoming, version, {}, true)
        version
      end

      # Record a generated file.  +sources+ maps each source path that was
      # actually used to the version it was used at.
      def record_generated(path, version:, sources:, signed: true)
        unlink(path)
        @entries[path] = Entry.new(path, :generated, version, sources.dup,
                                   signed)
        sources.each_key { |source| @dependents[source] << path }
        version
      end

      # Retract an incoming file.  Returns the retracted entry, or nil if
      # the path was not recorded as incoming.
      def retract_incoming(path)
        entry = @entries[path]
        return nil unless entry && entry.incoming?

        @entries.delete(path)
        entry
      end

      def entry(path)
        @entries[path]
      end

      def version(path)
        entry = @entries[path]
        entry && entry.version
      end

      def incoming?(path)
        entry = @entries[path]
        entry && entry.incoming?
      end

      def generated?(path)
        entry = @entries[path]
        entry && entry.generated?
      end

      # Paths of generated files whose recorded sources include +path+.
      def dependents(path)
        @dependents[path].dup
      end

      def paths
        @entries.keys
      end

      private

      def unlink(path)
        old = @entries[path]
        return unless old && old.generated?

        old.sources.each_key { |source| @dependents[source].delete(path) }
      end
    end

    ##
    # A correction slip for the incoming files of one station.  The slip
    # carries the versions of the incoming files it was issued for, so a
    # later correction of those same files can be detected before the
    # slip is approved.
    class CorrectionSlip
      # Station the slip applies to.
      attr_reader :station

      # Products of the station that are re-planned under the slip.
      attr_reader :targets

      # Incoming files the slip adds: path => expected version.
      attr_reader :additions

      # Incoming files the slip retracts: path => expected version.
      attr_reader :retractions

      def initialize(station:, targets:, additions: {}, retractions: {})
        @station = station
        @targets = targets
        @additions = additions
        @retractions = retractions
      end

      # Paths of incoming files this slip refers to.
      def paths
        additions.keys | retractions.keys
      end

      # True when the incoming files recorded in +manifest+ no longer
      # match the versions the slip was issued for.
      def stale?(manifest)
        retractions.any? { |path, version| manifest.version(path) != version } ||
          additions.any? { |path, version|
            current = manifest.version(path)
            current && current != version
          }
      end
    end

    ##
    # The slip produced by a precheck: one entry per examined product.
    # Entries with decision +:reissue+ are the products that must be
    # reissued; +:keep+ entries are still valid; +:stalled+ entries can
    # no longer be built because a source was retracted.
    class PrecheckReport
      Entry = Struct.new(:target, :decision, :sources, :previous_sources,
                         :action, :reasons)

      attr_reader :entries

      # True when the slip was already stale at precheck time.
      attr_accessor :stale

      def initialize
        @entries = []
        @stale = false
      end

      def add(entry)
        @entries << entry
        entry
      end

      def [](target)
        @entries.find { |entry| entry.target == target }
      end

      def reissue?(target)
        entry = self[target]
        entry && entry.decision == :reissue
      end

      # Reissue entries in dependency order: a product is always listed
      # after the products it is built from.
      def reissues
        by_name = {}
        @entries.each do |entry|
          by_name[entry.target] = entry if entry.decision == :reissue
        end
        ordered = []
        visited = {}
        visit = lambda do |name|
          next if visited[name]
          visited[name] = true
          entry = by_name[name]
          next unless entry
          entry.sources.each { |source| visit.call(source) }
          ordered << entry
        end
        by_name.each_key { |name| visit.call(name) }
        ordered
      end

      def to_s
        @entries.map { |entry| format_entry(entry) }.join("\n")
      end

      private

      def format_entry(entry)
        case entry.decision
        when :reissue
          "REISSUE #{entry.target} <= [#{entry.sources.join(', ')}] " \
            "(was [#{entry.previous_sources.join(', ')}])#{format_reasons(entry)}"
        when :stalled
          "STALLED #{entry.target} " \
            "(was [#{entry.previous_sources.join(', ')}])#{format_reasons(entry)}"
        else
          "KEEP    #{entry.target} <= [#{entry.sources.join(', ')}]"
        end
      end

      def format_reasons(entry)
        return "" if entry.reasons.empty?

        "; " + entry.reasons.map { |reason| format_reason(reason) }.join("; ")
      end

      def format_reason(reason)
        case reason[:code]
        when :source_retracted
          "source #{reason[:path]} (version #{reason[:version]}) retracted"
        when :source_added
          "source #{reason[:path]} added"
        when :source_unavailable
          "source #{reason[:path]} (version #{reason[:version]}) unavailable"
        when :input_changed
          "input #{reason[:path]} changed"
        when :input_reissued
          "input #{reason[:path]} reissued"
        when :plan_changed
          "plan changed from [#{reason[:from].join(', ')}] " \
            "to [#{reason[:to].join(', ')}]"
        else
          reason.inspect
        end
      end
    end

    ##
    # Resolves products against the shared rule table using the manifest
    # (amended by a correction slip) instead of the mere presence of
    # files on disk.  A generated file that still sits on disk is never
    # mistaken for an approved incoming file: it is only reused when the
    # source versions recorded for it in the shift log are all still
    # approved and unchanged.
    #
    # The resolver is purely functional: it reads the application's rule
    # table and the manifest, and never defines, enhances, or invokes
    # tasks, so a dry run leaves nothing behind for the next slip.
    class PlanResolver
      # Statuses whose version will not change during this run.
      STABLE_STATUSES = [:incoming, :task, :reuse].freeze

      Node = Struct.new(:name, :status, :version, :sources, :action,
                        :reasons)

      def initialize(application, manifest, slip = nil)
        @application = application
        @manifest = manifest
        @slip = slip
        @nodes = {}
        @resolving = []
      end

      # Names resolved so far (only the plans touched by this run).
      def resolved_names
        @nodes.keys
      end

      # Resolve +name+ as a source: an approved incoming file, a declared
      # plain task, a still-valid generated file, or a fresh derivation
      # through the rules.  Returns nil when unavailable.
      def resolve(name)
        return @nodes[name] if @nodes.key?(name)
        return nil if @resolving.include?(name)

        @resolving.push(name)
        begin
          @nodes[name] = compute(name)
        ensure
          @resolving.pop
        end
      end

      # Resolve +name+ as a slip target: the recorded plan is reused only
      # when no earlier rule becomes available under the slip.
      def resolve_target(name)
        entry = @manifest.entry(name)
        @nodes[name] =
          if entry && entry.generated? && reusable?(entry)
            forced = derive(name, nil)
            if forced && forced.sources != entry.sources.keys
              forced
            else
              reuse_node(name, entry)
            end
          else
            resolve(name)
          end
      end

      # Explain why the recorded plan of +entry+ is no longer valid,
      # pointing at the recorded source versions that were retracted or
      # changed.
      def invalid_reasons(entry)
        reasons = []
        entry.sources.each do |source, version|
          node = resolve(source)
          if node.nil?
            reasons << {
              code: retracted?(source) ? :source_retracted : :source_unavailable,
              path: source, version: version,
            }
          elsif STABLE_STATUSES.include?(node.status) &&
                !version.nil? && !node.version.nil? && node.version != version
            reasons << { code: :input_changed, path: source }
          end
        end
        reasons
      end

      private

      def compute(name)
        return nil if retracted?(name)

        if @slip && @slip.additions.key?(name)
          return Node.new(name, :incoming, @slip.additions[name], [], nil,
                          [])
        end

        entry = @manifest.entry(name)
        if entry && entry.incoming?
          return Node.new(name, :incoming, entry.version, [], nil, [])
        end

        task = @application.lookup(name)
        if task && !task.is_a?(Rake::FileTask)
          return Node.new(name, :task, nil, [], nil, [])
        end

        if entry
          return reuse_node(name, entry) if reusable?(entry)

          return derive(name, entry)
        end

        if task && !task.actions.empty?
          return derive_declared(name, task)
        end

        derive(name, nil)
      end

      # Try the rules in Rake's original declaration order and derive
      # +name+ from the first rule whose sources all resolve.
      def derive(name, explain)
        @application.rules.each do |pattern, _args, extensions, _order_only, block|
          next unless pattern.match(name)

          sources = @application.rule_sources(name, pattern, extensions)
          nodes = sources.map { |source| resolve(source) }
          next if nodes.any?(&:nil?)

          reasons = explain ? invalid_reasons(explain) : []
          nodes.each do |node|
            next if STABLE_STATUSES.include?(node.status)

            reasons << { code: :input_reissued, path: node.name }
            reasons.concat(node.reasons)
          end
          status = @manifest.generated?(name) ? :rebuild : :new
          return Node.new(name, status, nil, sources, block, reasons.uniq)
        end
        nil
      end

      # Derive from an explicitly declared file task with fixed sources.
      def derive_declared(name, task)
        sources = task.prerequisites
        nodes = sources.map { |source| resolve(source) }
        return nil if nodes.any?(&:nil?)

        Node.new(name, :new, nil, sources, nil, [])
      end

      def reuse_node(name, entry)
        Node.new(name, :reuse, entry.version, entry.sources.keys, nil, [])
      end

      def retracted?(name)
        @slip && @slip.retractions.key?(name)
      end

      def reusable?(entry)
        entry.sources.all? do |source, version|
          node = resolve(source)
          node && STABLE_STATUSES.include?(node.status) &&
            (version.nil? || node.version.nil? || node.version == version)
        end
      end
    end

    ##
    # Coordinates intake for one shared Rake application: receives
    # incoming files, delivers products while recording their actual
    # sources in the shift log, prechecks correction slips, and commits
    # approved slips by reissuing the affected products.
    class Coordinator
      attr_reader :application, :manifest

      def initialize(application = Rake.application, manifest: Manifest.new)
        @application = application
        @manifest = manifest
      end

      # Content based version stamp for a local file, nil when missing.
      def fingerprint(path)
        Digest::SHA256.file(path).hexdigest
      rescue Errno::ENOENT
        nil
      end

      # Register an arrived incoming file in the shift log.
      def receive(path, version: nil)
        version ||= fingerprint(path)
        @manifest.record_incoming(path, version)
      end

      # Build +target+ through the normal Rake machinery and record the
      # source versions actually used for every generated file involved.
      def deliver(target)
        task = @application[target]
        task.invoke
        record_tree(task)
        task
      end

      # Dry-run +slip+ and return a PrecheckReport.  Executes no rule
      # actions and leaves neither task state nor the shift log behind.
      def precheck(slip)
        resolver = PlanResolver.new(@application, @manifest, slip)
        report = PrecheckReport.new
        report.stale = slip.stale?(@manifest)

        slip.targets.each do |target|
          node = resolver.resolve_target(target)
          report.add(build_entry(target, node, slip, resolver))
        end

        affected_by_retractions(slip).each do |name|
          next if report[name]

          node = resolver.resolve(name)
          report.add(build_entry(name, node, slip, resolver))
        end

        report
      end

      # Approve and commit +slip+: applies the corrections to the shift
      # log and reissues the products the precheck scheduled.  Raises
      # StaleSlipError when the incoming files changed after the slip was
      # issued.
      def commit(slip)
        ensure_fresh(slip)
        report = precheck(slip)
        slip.retractions.each_key { |path| @manifest.retract_incoming(path) }
        slip.additions.each do |path, version|
          @manifest.record_incoming(path, version)
        end
        force_build { report.reissues.each { |entry| reissue(entry) } }
        report
      end

      private

      # Reissued products are rebuilt because their recorded sources
      # changed, not because of file timestamps: late incoming files may
      # be older than the products they replace.
      def force_build
        old_build_all = @application.options.build_all
        @application.options.build_all = true
        yield
      ensure
        @application.options.build_all = old_build_all
      end

      def ensure_fresh(slip)
        raise StaleSlipError, slip if slip.stale?(@manifest)

        slip.additions.each do |path, version|
          next if @manifest.incoming?(path)
          raise StaleSlipError, slip unless fingerprint(path) == version
        end
      end

      def build_entry(target, node, slip, resolver)
        record = @manifest.entry(target)
        previous = record && record.generated? ? record.sources.keys : []
        if node.nil?
          reasons = []
          if record && record.generated?
            reasons = resolver.invalid_reasons(record)
          end
          PrecheckReport::Entry.new(target, :stalled, [], previous, nil,
                                    reasons)
        elsif PlanResolver::STABLE_STATUSES.include?(node.status)
          PrecheckReport::Entry.new(target, :keep, node.sources, previous,
                                    nil, [])
        else
          reasons = node.reasons.dup
          if node.sources != previous
            reasons.unshift(code: :plan_changed, from: previous,
                            to: node.sources)
          end
          (node.sources - previous).each do |source|
            if slip.additions.key?(source)
              reasons.unshift(code: :source_added, path: source,
                              version: slip.additions[source])
            end
          end
          PrecheckReport::Entry.new(target, :reissue, node.sources,
                                    previous, node.action, reasons.uniq)
        end
      end

      # Generated plans whose recorded sources are affected, directly or
      # transitively, by the retracted source versions.
      def affected_by_retractions(slip)
        seen = {}
        queue = slip.retractions.keys
        affected = []
        until queue.empty?
          source = queue.shift
          @manifest.dependents(source).each do |dependent|
            next if seen[dependent]

            seen[dependent] = true
            affected << dependent
            queue << dependent
          end
        end
        affected
      end

      def reissue(entry)
        name = entry.target
        task = @application.lookup(name)
        if task.nil?
          Rake::FileTask.define_task({ name => entry.sources }, &entry.action)
          task = @application.lookup(name)
        else
          task.clear_prerequisites
          task.clear_actions if entry.action
          task.enhance(entry.sources, &entry.action)
          task.sources = entry.sources
        end
        task.reenable
        task.invoke
        record_generated(name, entry.sources)
      end

      def record_tree(task, seen = {})
        return if seen[task.name]

        seen[task.name] = true
        task.prerequisite_tasks.each do |prereq|
          record_tree(prereq, seen) if prereq.is_a?(Rake::FileTask)
        end
        if task.is_a?(Rake::FileTask) && !task.actions.empty?
          record_generated(task.name, task.sources)
        end
      end

      def record_generated(name, sources)
        provenance = {}
        sources.each do |source|
          version = @manifest.version(source)
          provenance[source] = version if version
        end
        @manifest.record_generated(name, version: fingerprint(name),
                                   sources: provenance, signed: true)
      end
    end
  end
end
