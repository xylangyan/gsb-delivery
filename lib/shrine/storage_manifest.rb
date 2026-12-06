# frozen_string_literal: true

require "shrine"
require "stringio"
require "json"
require "shrine/storage/memory"

class Shrine
  # Plans and replays backfills of an archived attachment from a local
  # manifest. The planner works on physical warehouses, while permits are
  # registered as directed transfers between Shrine storage names.
  class StorageManifest
    class Error < Shrine::Error; end

    Receipt = Struct.new(
      :storage, :warehouse, :id, :generation, :digest, :location,
      :verified, :existing, :hop_index,
      keyword_init: true
    ) do
      def verified?
        verified != false
      end

      def existing?
        existing == true
      end

      def generation_key
        Shrine::StorageManifest.generation_key(generation)
      end

      def metadata
        {
          "id"         => id,
          "generation" => generation,
          "digest"     => digest,
        }
      end

      def to_h
        {
          "kind"       => existing? ? "existing" : "new",
          "storage"    => storage&.to_s,
          "warehouse"  => warehouse,
          "id"         => id,
          "generation" => generation,
          "digest"     => digest,
          "location"   => location,
          "verified"   => verified?,
          "hop_index"  => hop_index,
        }
      end
    end

    Permit = Struct.new(
      :id, :from, :to, :from_generation, :to_generation, :cost, :relay,
      :from_warehouse, :to_warehouse,
      keyword_init: true
    ) do
      def relay?
        relay == true
      end

      def from_generation_key
        Shrine::StorageManifest.generation_key(from_generation)
      end

      def to_generation_key
        Shrine::StorageManifest.generation_key(to_generation)
      end

      def sort_key
        value = id
        if value.is_a?(Numeric)
          [0, value]
        else
          digits = value.to_s[/\A(\d+)\z/, 1]
          digits ? [0, digits.to_i] : [1, value.to_s]
        end
      end

      def to_h
        {
          "id"              => id,
          "from"            => from.to_s,
          "to"              => to.to_s,
          "from_warehouse"  => from_warehouse,
          "to_warehouse"    => to_warehouse,
          "from_generation" => from_generation,
          "to_generation"   => to_generation,
          "cost"            => cost,
          "relay"           => relay?,
        }
      end
    end

    Hop = Struct.new(
      :index, :permit, :source_receipt, :receipt, :cost,
      keyword_init: true
    ) do
      def permit_id
        permit.id
      end

      def from
        permit.from
      end

      def to
        permit.to
      end

      def from_warehouse
        permit.from_warehouse
      end

      def to_warehouse
        permit.to_warehouse
      end

      def relay?
        permit.relay?
      end

      def basis
        source_receipt
      end

      def basis_kind
        source_receipt.existing? ? "existing" : "new"
      end

      def basis_hop_index
        source_receipt.hop_index
      end

      def basis_description
        if source_receipt.existing?
          "existing receipt at #{source_receipt.warehouse} " \
            "(#{source_receipt.storage}, generation #{source_receipt.generation})"
        else
          "receipt produced by hop #{source_receipt.hop_index} at #{source_receipt.warehouse}"
        end
      end

      def to_h
        {
          "index"            => index,
          "permit_id"        => permit_id,
          "from"             => from.to_s,
          "to"               => to.to_s,
          "from_warehouse"   => from_warehouse,
          "to_warehouse"     => to_warehouse,
          "cost"             => cost,
          "relay"            => relay?,
          "basis"            => source_receipt.to_h.merge(
            "kind" => basis_kind,
            "hop_index" => basis_hop_index,
          ),
          "basis_description" => basis_description,
          "receipt"          => receipt.to_h,
        }
      end
    end

    class Plan
      attr_reader :manifest, :target, :hops, :covered, :uncovered, :reasons

      def initialize(manifest:, target:, hops:, covered:, uncovered:, reasons:)
        @manifest  = manifest
        @target    = target
        @hops      = hops
        @covered   = covered
        @uncovered = uncovered
        @reasons   = reasons
      end

      def feasible?
        uncovered.empty?
      end
      alias success? feasible?

      def minimum_cost
        feasible? ? hops.sum(&:cost) : nil
      end
      alias cost minimum_cost

      def permit_ids
        hops.map(&:permit_id)
      end

      def to_h
        {
          "feasible"       => feasible?,
          "target"         => target,
          "minimum_cost"   => minimum_cost,
          "permit_ids"     => permit_ids,
          "covered"        => covered,
          "uncovered"      => uncovered,
          "reasons"        => reasons,
          "hops"           => hops.map(&:to_h),
        }
      end

      def to_json(*)
        require "json"
        to_h.to_json(*)
      end
    end

    class Replay
      attr_reader :manifest, :plan, :content, :storages, :uploads, :reopened,
                  :readable_receipts, :unexpected_uploads, :errors

      def initialize(manifest:, plan:, content:, shrine_class: nil, storages: nil)
        @manifest = manifest
        @plan = plan
        @content = content
        @provided_shrine_class = shrine_class
        @provided_storages = storages
        @uploads = []
        @reopened = {}
        @readable_receipts = []
        @unexpected_uploads = []
        @errors = []
      end

      def call
        unless plan.feasible?
          @errors << "plan cannot restore every target warehouse"
          @errors.concat(plan.reasons)
          return self
        end

        prepare_shrine
        seed_existing_receipts
        reset_transfer_log

        plan.hops.each do |hop|
          replay_hop(hop)
        end

        verify_targets
        audit_transfers
        verify_target_generations
        self
      end

      def success?
        errors.empty?
      end

      def target_locations
        plan.covered.each_with_object({}) do |warehouse, result|
          receipt = latest_target_receipt(warehouse)
          next unless receipt

          result[warehouse] = {
            "storage"  => (receipt.storage || manifest.door_for(warehouse)).to_s,
            "location" => receipt.location,
            "generation" => receipt.generation,
          }
        end
      end

      def recovered?
        success? && plan.feasible?
      end

      def to_h
        {
          "success"             => success?,
          "recovered"           => recovered?,
          "errors"              => errors,
          "uploads"             => uploads,
          "unexpected_uploads"  => unexpected_uploads,
          "reopened"            => reopened,
          "readable_receipts"   => readable_receipts,
          "target_locations"    => target_locations,
        }
      end

      private

      def prepare_shrine
        if @provided_storages
          @storages = @provided_storages.transform_keys(&:to_sym)
        else
          @storages = {}
          trackers = {}

          manifest.registrations.each do |storage, warehouse|
            @storages[storage] = trackers[warehouse] ||= MemoryTracker.new
          end
        end

        @shrine_class = @provided_shrine_class || Class.new(Shrine)
        @shrine_class.storages = @storages
      end

      def seed_existing_receipts
        manifest.existing_receipts.each do |receipt|
          manifest.doors_for(receipt.warehouse).each do |storage|
            next unless @storages[storage]

            upload_io(StringIO.new(content), storage, receipt.location, receipt.metadata)
          end
        end
      ensure
        reset_transfer_log
      end

      def reset_transfer_log
        @uploads.clear
        @storages.each_value do |storage|
          storage.reset_transfer_log! if storage.respond_to?(:reset_transfer_log!)
        end
      end

      def replay_hop(hop)
        source = hop.source_receipt
        source_storage = hop.from
        source_location = source.location

        unless @storages[source_storage]
          @errors << "source storage #{source_storage.inspect} is not registered"
          return
        end

        source_file = @shrine_class.uploaded_file(
          id: source_location,
          storage: source_storage,
          metadata: source.metadata,
        )

        begin
          source_file.open do |io|
            unless io.read == content
              raise Shrine::Error, "basis receipt does not contain the target bytes"
            end
          end
        rescue => error
          @errors << "hop #{hop.index}: cannot use basis receipt: #{error.message}"
          return
        end

        destination_storage = hop.to
        destination_location = hop.receipt.location

        uploaded = @shrine_class.upload(
          source_file,
          destination_storage,
          location: destination_location,
          metadata: hop.receipt.metadata,
          mirror:   false,
        )

        raise Shrine::Error, "replay wrote #{uploaded.storage_key.inspect} instead of #{destination_storage.inspect}" \
          unless uploaded.storage_key == destination_storage
        raise Shrine::Error, "replay wrote #{uploaded.id.inspect} instead of #{destination_location.inspect}" \
          unless uploaded.id == destination_location

        @uploads << {
          "index"    => hop.index,
          "permit_id" => hop.permit_id,
          "storage"  => destination_storage.to_s,
          "location" => destination_location,
        }
      rescue => error
        @errors << "hop #{hop.index}: #{error.message}"
      end

      def verify_targets
        plan.covered.each do |warehouse|
          receipt = latest_target_receipt(warehouse)

          unless receipt
            @errors << "warehouse #{warehouse} has no target receipt after replay"
            next
          end

          storage = receipt.storage || manifest.door_for(warehouse)
          file = @shrine_class.uploaded_file(
            id: receipt.location,
            storage: storage,
            metadata: receipt.metadata,
          )

          begin
            unless file.exists?
              @errors << "warehouse #{warehouse} target cannot be found after replay"
              next
            end

            readback = file.open(&:read)
            unless readback == content
              @errors << "warehouse #{warehouse} target reopened with different bytes"
              next
            end

            reopened[warehouse] = {
              "storage"  => storage.to_s,
              "location" => receipt.location,
              "generation" => receipt.generation,
              "digest"   => receipt.digest,
              "size"     => readback.bytesize,
            }
          rescue => error
            @errors << "warehouse #{warehouse} target cannot be reopened: #{error.message}"
          end
        end

        manifest.existing_receipts.each do |receipt|
          next unless receipt.verified?
          next unless receipt.id == manifest.target.id && receipt.digest == manifest.target.digest

          storage = receipt.storage || manifest.door_for(receipt.warehouse)
          next unless storage && @storages[storage]

          file = @shrine_class.uploaded_file(
            id: receipt.location,
            storage: storage,
            metadata: receipt.metadata,
          )

          begin
            readable = file.exists? && file.open(&:read) == content
            readable_receipts << receipt.to_h.merge("readable" => readable)
            @errors << "existing receipt at #{receipt.warehouse} is no longer readable" unless readable
          rescue => error
            @errors << "existing receipt at #{receipt.warehouse} cannot be reopened: #{error.message}"
          end
        end
      end

      def latest_target_receipt(warehouse)
        plan.hops.reverse_each do |hop|
          return hop.receipt if hop.to_warehouse == warehouse
        end

        manifest.target_receipt_for(warehouse)
      end

      def verify_target_generations
        plan.covered.each do |warehouse|
          receipt = latest_target_receipt(warehouse)
          next unless receipt

          unless receipt.generation_key == manifest.target.generation_key &&
              receipt.id == manifest.target.id &&
              receipt.digest == manifest.target.digest
            @errors << "warehouse #{warehouse} was not restored at the target generation"
          end
        end
      end

      def audit_transfers
        selected = plan.hops.map { |hop| [hop.to.to_s, hop.receipt.location] }.uniq

        uploads.each do |upload|
          key = [upload["storage"], upload["location"]]
          unexpected_uploads << upload unless selected.include?(key)
        end

        @storages.each do |storage_name, storage|
          next unless storage.respond_to?(:transfer_log)

          storage.transfer_log.each do |location|
            key = [storage_name.to_s, location]
            next if selected.include?(key)

            unexpected_uploads << {
              "storage"  => storage_name.to_s,
              "location" => location,
            }
          end
        end

        unexpected_uploads.uniq!
        unexpected_uploads.each do |upload|
          @errors << "unselected storage #{upload["storage"]} received an upload"
        end
      end

      def upload_io(io, storage, location, metadata)
        @shrine_class.upload(io, storage, location: location, metadata: metadata)
      end
    end

    class MemoryTracker < Shrine::Storage::Memory
      attr_reader :transfer_log

      def initialize(*)
        super
        @transfer_log = []
      end

      def upload(io, id, **)
        result = super
        @transfer_log << id
        result
      end

      def reset_transfer_log!
        @transfer_log.clear
      end
    end

    class << self
      def generation_key(generation)
        generation.to_s
      end

      def call(manifest)
        new(manifest)
      end

      def from_file(path, **options)
        new(JSON.parse(File.read(path)), **options)
      end

      def from_json(json, **options)
        new(JSON.parse(json), **options)
      end
    end

    attr_reader :target, :registrations, :permits, :target_warehouses,
                :existing_receipts

    def initialize(manifest = nil, target: nil, registrations: nil, receipts: nil,
                   permits: nil, targets: nil, content: nil)
      source = symbolize_keys(manifest) if manifest
      target ||= source&.fetch(:target, nil) || source&.fetch(:attachment, nil)
      registrations ||= source&.fetch(:registrations, nil) || source&.fetch(:storages, nil)
      receipts ||= source&.fetch(:receipts, nil) || source&.fetch(:copies, nil)
      permits ||= source&.fetch(:permits, nil) || source&.fetch(:transfers, nil)
      targets ||= source&.fetch(:targets, nil)
      @content = content || source&.fetch(:content, nil)

      raise Error, "missing attachment target" unless target
      raise Error, "missing storage registrations" unless registrations
      raise Error, "missing permits" unless permits

      raw_target = symbolize_keys(target)
      @registrations = normalize_registrations(registrations)
      raw_targets = targets || raw_target[:targets] || raw_target[:copies] ||
        raw_target[:warehouses] || raw_target[:storage_names]
      @target_warehouses = normalize_targets(Array(raw_targets))
      @target = normalize_target(raw_target)
      @existing_receipts = normalize_receipts(Array(receipts))
      @permits = normalize_permits(Array(permits))

      validate_manifest!
    end

    def plan
      Planner.new(self).call
    end

    def replay(plan: self.plan, content: @content, shrine_class: nil, storages: nil)
      raise Error, "replay requires the target attachment content" if content.nil?

      Replay.new(
        manifest: self,
        plan: plan,
        content: content,
        shrine_class: shrine_class,
        storages: storages,
      ).call
    end

    def receipt_matches_target?(receipt)
      receipt.id == target.id &&
        receipt.digest == target.digest &&
        receipt.generation_key == target.generation_key
    end

    def target_receipts
      existing_receipts.select { |receipt| receipt.verified? && receipt_matches_target?(receipt) }
    end

    def target_receipt_for(warehouse)
      target_receipts.find { |receipt| receipt.warehouse == warehouse }
    end

    def initial_ready_warehouses
      target_receipts.map(&:warehouse).uniq
    end

    def door_for(warehouse)
      registrations.find { |_storage, physical| physical == warehouse }&.first
    end

    def doors_for(warehouse)
      registrations.select { |_storage, physical| physical == warehouse }.keys
    end

    def location_for(warehouse, generation)
      configured = target.locations[warehouse.to_s]
      return configured if configured

      "#{target.id}/#{self.class.generation_key(generation)}"
    end

    def old_or_unsigned_receipts(warehouse)
      existing_receipts.select do |receipt|
        receipt.warehouse == warehouse &&
          receipt.id == target.id &&
          receipt.digest == target.digest &&
          !(receipt_matches_target?(receipt) && receipt.verified?)
      end
    end

    def to_h
      {
        "target"         => target.to_h,
        "registrations"  => registrations.transform_values(&:to_s),
        "targets"        => target_warehouses,
        "receipts"       => existing_receipts.map(&:to_h),
        "permits"        => permits.map(&:to_h),
      }
    end

    private

    Target = Struct.new(:id, :generation, :digest, :locations, keyword_init: true) do
      def generation_key
        Shrine::StorageManifest.generation_key(generation)
      end

      def to_h
        {
          "id"         => id,
          "generation" => generation,
          "digest"     => digest,
          "locations"  => locations,
        }
      end
    end

    def normalize_target(value)
      value = symbolize_keys(value)
      id = value[:id] || value[:attachment_id] || value[:name]
      generation = value[:generation] || value[:version] || value[:generation_number]
      digest = value[:digest] || value[:checksum] || value[:sha256]

      raise Error, "target must include an id" unless id
      raise Error, "target must include a generation" if generation.nil?
      raise Error, "target must include a digest" unless digest

      locations = {}
      raw_locations = value[:locations] || {}
      raw_locations = symbolize_keys(raw_locations) if raw_locations.is_a?(Hash)
      raw_locations.each do |warehouse, location|
        locations[warehouse.to_s] = location.to_s
      end

      if value[:location]
        @target_warehouses.each do |warehouse|
          locations[warehouse] ||= value[:location].to_s
        end
      end

      Target.new(
        id: id.to_s,
        generation: generation,
        digest: digest.to_s,
        locations: locations,
      )
    end

    def normalize_registrations(value)
      value.each_with_object({}) do |(storage, warehouse), result|
        result[storage.to_sym] = warehouse.to_s
      end
    end

    def normalize_receipts(value)
      value.map do |raw|
        raw = symbolize_keys(raw)
        storage = raw[:storage] || raw[:storage_name] || raw[:door]
        storage = storage.to_sym if storage
        warehouse = raw[:warehouse] || raw[:physical] || raw[:physical_warehouse]
        if warehouse
          warehouse = warehouse.to_s
          if storage.nil?
            storage = registrations.find { |_door, physical| physical == warehouse }&.first
          end
        end
        warehouse ||= registrations[storage] if storage

        unless warehouse
          raise Error, "receipt must include a warehouse or registered storage"
        end
        if storage && !registrations.key?(storage)
          raise Error, "receipt storage #{storage.inspect} is not registered"
        end

        generation = raw[:generation] || raw[:version] || raw[:generation_number]
        raise Error, "receipt at #{warehouse} must include a generation" if generation.nil?

        verified = raw.key?(:verified) ? raw[:verified] : raw.fetch(:trusted, true)
        verified = raw[:signed] if raw.key?(:signed)

        Receipt.new(
          storage: storage || door_for(warehouse),
          warehouse: warehouse,
          id: (raw[:id] || target.id).to_s,
          generation: generation,
          digest: (raw[:digest] || raw[:checksum] || target.digest).to_s,
          location: (raw[:location] || raw[:id_location] ||
            location_for(warehouse, generation)),
          verified: verified != false,
          existing: true,
          hop_index: nil,
        )
      end
    end

    def normalize_permits(value)
      seen = {}
      value.map do |raw|
        raw = symbolize_keys(raw)
        id = raw[:id] || raw[:permit_id] || raw[:number]
        raise Error, "permit must include an id" if id.nil?
        raise Error, "duplicate permit id #{id.inspect}" if seen.key?(id)
        seen[id] = true

        from = (raw[:from] || raw[:source] || raw[:from_storage]).to_sym
        to = (raw[:to] || raw[:destination] || raw[:to_storage]).to_sym

        unless registrations.key?(from)
          raise Error, "permit #{id.inspect} source #{from.inspect} is not registered"
        end
        unless registrations.key?(to)
          raise Error, "permit #{id.inspect} destination #{to.inspect} is not registered"
        end

        from_generation = raw[:from_generation] || raw[:read_generation] ||
          raw[:source_generation] || raw[:generation_read]
        to_generation = raw[:to_generation] || raw[:signed_generation] ||
          raw[:destination_generation] || raw[:generation_signed]

        raise Error, "permit #{id.inspect} must include the source generation" if from_generation.nil?
        raise Error, "permit #{id.inspect} must include the signed generation" if to_generation.nil?

        cost = raw[:cost]
        raise Error, "permit #{id.inspect} must include a cost" if cost.nil?
        unless cost.is_a?(Numeric) && cost >= 0
          raise Error, "permit #{id.inspect} cost must be a non-negative number"
        end

        relay = raw.key?(:relay) ? raw[:relay] :
          raw.fetch(:relay_allowed, raw.fetch(:allow_relay, false))

        Permit.new(
          id: id,
          from: from,
          to: to,
          from_generation: from_generation,
          to_generation: to_generation,
          cost: cost,
          relay: relay == true,
          from_warehouse: registrations.fetch(from),
          to_warehouse: registrations.fetch(to),
        )
      end
    end

    def normalize_targets(value)
      value.map do |raw|
        if raw.is_a?(Hash)
          raw = symbolize_keys(raw)
          warehouse = raw[:warehouse] || raw[:physical] || raw[:physical_warehouse]
          warehouse ||= registrations[raw[:storage].to_sym] if raw[:storage]
          warehouse ||= raw[:id]
          warehouse
        else
          registrations[raw.to_sym] || raw
        end.to_s
      end.uniq
    end

    def validate_manifest!
      if target_warehouses.empty?
        raise Error, "at least one target warehouse is required"
      end

      target_warehouses.each do |warehouse|
        unless registrations.value?(warehouse) ||
            existing_receipts.any? { |receipt| receipt.warehouse == warehouse }
          raise Error, "target warehouse #{warehouse.inspect} is not registered"
        end
      end

      existing_receipts.each do |receipt|
        unless registrations.value?(receipt.warehouse)
          raise Error, "receipt warehouse #{receipt.warehouse.inspect} is not registered"
        end
      end

      permits.each do |permit|
        unless registrations.value?(permit.from_warehouse) &&
            registrations.value?(permit.to_warehouse)
          raise Error, "permit #{permit.id.inspect} references an unregistered warehouse"
        end
      end
    end

    def symbolize_keys(value)
      return value unless value.is_a?(Hash)
      value.each_with_object({}) { |(key, item), result| result[key.to_sym] = item }
    end

    class Planner
      def initialize(manifest)
        @manifest = manifest
        @target = manifest.target
        @warehouses = (manifest.registrations.values + manifest.target_warehouses +
          manifest.existing_receipts.map(&:warehouse) +
          manifest.permits.flat_map { |permit| [permit.from_warehouse, permit.to_warehouse] }).uniq
        @index = @warehouses.each_index.to_h { |i| [@warehouses[i], i] }
        @target_mask = manifest.target_warehouses.sum { |warehouse| bit(warehouse) }
        @initial_ready_mask = manifest.initial_ready_warehouses.sum { |warehouse| bit(warehouse) }
        @initial_done_mask = @initial_ready_mask
        @initial_receipts = {}
        manifest.target_receipts.each do |receipt|
          @initial_receipts[receipt.warehouse] ||= receipt
        end
        @permits = manifest.permits.select do |permit|
          permit.from_generation_key == @target.generation_key &&
            permit.to_generation_key == @target.generation_key
        end
      end

      def call
        start = Node.new(
          cost: 0,
          sequence_keys: [],
          sequence_ids: [],
          used_permits: {},
          done_mask: @initial_done_mask,
          ready_mask: @initial_ready_mask,
          hops: [],
          receipts: @initial_receipts.dup,
        )

        best = { state_key(start) => start }
        queue = MinHeap.new
        queue.push(start)
        best_goal = nil

        while (node = queue.pop)
          break if best_goal && node.cost > best_goal.cost

          incumbent = best[state_key(node)]
          next unless incumbent && same_or_better?(node, incumbent)

          if complete?(node)
            best_goal = choose_goal(best_goal, node)
            next
          end

          @permits.each do |permit|
            candidate = transition(node, permit)
            next unless candidate

            key = state_key(candidate)
            current = best[key]
            next unless current.nil? || better?(candidate, current)

            best[key] = candidate
            queue.push(candidate)
          end
        end

        best_goal ? success_plan(best_goal) : failure_plan
      end

      private

      Node = Struct.new(
        :cost, :sequence_keys, :sequence_ids, :used_permits,
        :done_mask, :ready_mask, :hops, :receipts,
        keyword_init: true
      ) do
        def <=>(other)
          comparison = cost <=> other.cost
          return comparison unless comparison.zero?
          sequence_keys <=> other.sequence_keys
        end
      end

      def transition(node, permit)
        source = permit.from_warehouse
        destination = permit.to_warehouse
        return nil if destination == source
        return nil if node.used_permits.key?(permit.id)

        source_bit = bit(source)
        destination_bit = bit(destination)

        return nil unless (node.ready_mask & source_bit) != 0
        return nil if (node.done_mask & destination_bit) != 0

        next_done = node.done_mask | destination_bit
        next_ready = node.ready_mask
        next_ready |= destination_bit if permit.relay?

        return nil if next_done == node.done_mask && next_ready == node.ready_mask

        source_receipt = node.receipts.fetch(source)
        hop_index = node.hops.length + 1
        receipt = Receipt.new(
          storage: permit.to,
          warehouse: destination,
          id: @target.id,
          generation: @target.generation,
          digest: @target.digest,
          location: @manifest.location_for(destination, @target.generation),
          verified: true,
          existing: false,
          hop_index: hop_index,
        )

        hop = Hop.new(
          index: hop_index,
          permit: permit,
          source_receipt: source_receipt,
          receipt: receipt,
          cost: permit.cost,
        )

        receipts = node.receipts.dup
        receipts[destination] = receipt

        Node.new(
          cost: node.cost + permit.cost,
          sequence_keys: node.sequence_keys + [permit.sort_key],
          sequence_ids: node.sequence_ids + [permit.id],
          used_permits: node.used_permits.merge(permit.id => true),
          done_mask: next_done,
          ready_mask: next_ready,
          hops: node.hops + [hop],
          receipts: receipts,
        )
      end

      def complete?(node)
        (node.done_mask & @target_mask) == @target_mask
      end

      def success_plan(node)
        Plan.new(
          manifest: @manifest,
          target: @manifest.target.to_h,
          hops: node.hops,
          covered: @manifest.target_warehouses.dup,
          uncovered: [],
          reasons: [],
        )
      end

      def failure_plan
        reachable = reachable_summary
        uncovered = @manifest.target_warehouses - reachable[:done]
        reasons = failure_reasons(uncovered, reachable)

        Plan.new(
          manifest: @manifest,
          target: @manifest.target.to_h,
          hops: [],
          covered: @manifest.target_warehouses - uncovered,
          uncovered: uncovered,
          reasons: reasons,
        )
      end

      def reachable_summary
        ready = @manifest.initial_ready_warehouses.dup

        loop do
          added = false
          @permits.each do |permit|
            next unless permit.relay?
            next unless ready.include?(permit.from_warehouse)
            next if ready.include?(permit.to_warehouse)

            ready << permit.to_warehouse
            added = true
          end
          break unless added
        end

        done = ready.dup
        @permits.each do |permit|
          done << permit.to_warehouse if ready.include?(permit.from_warehouse)
        end

        { ready: ready.uniq, done: done.uniq }
      end

      def failure_reasons(uncovered, reachable)
        reasons = []

        if @manifest.initial_ready_warehouses.empty?
          reasons << "no verified receipt for #{target_label}; old generations and unsigned copies cannot be used as a source"
        end

        uncovered.each do |warehouse|
          candidates = @manifest.permits.select do |permit|
            permit.to_warehouse == warehouse &&
              permit.from_generation_key == @target.generation_key &&
              permit.to_generation_key == @target.generation_key
          end

          if candidates.empty?
            wrong_generation = @manifest.permits.select { |permit| permit.to_warehouse == warehouse }
            if wrong_generation.empty?
              reasons << "warehouse #{warehouse}: no permit writes #{target_label} into it"
            else
              reasons << "warehouse #{warehouse}: no permit reads and signs #{target_label}"
            end
            next
          end

          blocked = candidates.map(&:from_warehouse).uniq.reject do |source|
            reachable[:ready].include?(source)
          end

          details = blocked.map do |source|
            if reachable[:done].include?(source)
              "#{source} has a receipt but no relay authorization"
            else
              "#{source} has no reachable verified #{target_label} receipt"
            end
          end

          reasons << "warehouse #{warehouse}: no usable incoming permit (#{details.join('; ')})"
        end

        @manifest.target_warehouses.each do |warehouse|
          old = @manifest.old_or_unsigned_receipts(warehouse)
          next if old.empty?

          generations = old.map(&:generation).uniq
          unsigned = old.any? { |receipt| !receipt.verified? }
          reason = "warehouse #{warehouse}: matching-digest copy at generation " \
            "#{generations.join(', ')} cannot substitute #{target_label}"
          reason += " because its receipt is not trusted" if unsigned
          reasons << reason
        end

        reasons.uniq
      end

      def target_label
        "generation #{@target.generation} (#{@target.id}, #{@target.digest})"
      end

      def state_key(node)
        [node.done_mask, node.ready_mask]
      end

      def better?(candidate, incumbent)
        return true if candidate.cost < incumbent.cost
        return false if candidate.cost > incumbent.cost

        comparison = candidate.sequence_keys <=> incumbent.sequence_keys
        comparison < 0
      end

      def same_or_better?(node, incumbent)
        node.cost == incumbent.cost &&
          node.sequence_keys == incumbent.sequence_keys
      end

      def choose_goal(current, candidate)
        return candidate if current.nil?
        return candidate if candidate.cost < current.cost
        return current if candidate.cost > current.cost

        comparison = candidate.sequence_keys <=> current.sequence_keys
        comparison < 0 ? candidate : current
      end

      def bit(warehouse)
        1 << @index.fetch(warehouse)
      end

      class MinHeap
        def initialize
          @items = []
        end

        def push(item)
          @items << item
          sift_up(@items.length - 1)
        end

        def pop
          return nil if @items.empty?

          first = @items.first
          last = @items.pop
          unless @items.empty?
            @items[0] = last
            sift_down(0)
          end
          first
        end

        private

        def sift_up(index)
          while index > 0
            parent = (index - 1) / 2
            break if (@items[index] <=> @items[parent]) >= 0
            @items[index], @items[parent] = @items[parent], @items[index]
            index = parent
          end
        end

        def sift_down(index)
          loop do
            left = index * 2 + 1
            right = left + 1
            smallest = index
            smallest = left if left < @items.length && (@items[left] <=> @items[smallest]) < 0
            smallest = right if right < @items.length && (@items[right] <=> @items[smallest]) < 0
            break if smallest == index
            @items[index], @items[smallest] = @items[smallest], @items[index]
            index = smallest
          end
        end
      end
    end
  end
end
