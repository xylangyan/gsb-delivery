# frozen_string_literal: true

require "securerandom"
require "time"

class Shrine
  module Plugins
    # Documentation can be found on https://shrinerb.com/docs/plugins/reclaim
    #
    # Adds reference-aware reclamation of old file generations. It works on
    # top of Shrine::Storage::Versioned: a generation is only eligible for
    # reclamation when no active reference (a held snapshot, an unfinished
    # export, a ticket ...) still points to it. Historical index entries left
    # behind by ordinary attachment replacement never block reclamation.
    module Reclaim
      def self.configure(uploader, **)
        uploader.opts[:reclaim] ||= { claims: [], reference_blocks: [], orders: {} }
      end

      # An active reference to a specific generation of a location.
      class Claim
        attr_reader :name, :storage_key, :id, :generation, :file

        def initialize(file, name:)
          @file        = file
          @name        = name
          @storage_key = file.storage_key
          @id          = file.id
          @generation  = file.pinned_generation || file.generation
          @released    = false
        end

        # Whether the claim still keeps the generation alive.
        def active?
          !@released
        end

        def release
          @released = true
          self
        end

        # Whether the claim pins the given generation of the given location.
        def matches?(storage_key, id, generation)
          active? &&
            @storage_key == storage_key.to_sym &&
            @id == id &&
            @generation == generation
        end

        def to_h
          {
            name:        name,
            storage:     storage_key,
            id:          id,
            generation:  generation,
            active:      active?,
          }
        end
      end

      # The durable result of a reclamation attempt. Orders are kept and can be
      # retried and queried by the generation they were issued for.
      class Order
        attr_reader :order_id, :storage_key, :id, :generation, :attempts
        attr_accessor :status, :receipt, :reference_names

        def initialize(storage_key:, id:, generation:)
          @order_id     = SecureRandom.hex(8)
          @storage_key  = storage_key
          @id           = id
          @generation   = generation
          @status       = :retained
          @attempts     = 0
          @receipt      = nil
          @reference_names = []
        end

        def record_attempt
          @attempts += 1
        end

        def unknown?
          status == :unknown
        end

        def retained?
          status == :retained
        end

        def completed?
          status == :completed
        end

        # Whether the generation was actually deleted by this order.
        def deleted?
          completed? && !!receipt
        end

        def key
          [storage_key, id, generation]
        end

        def to_h
          {
            order_id:         order_id,
            status:           status,
            storage:          storage_key,
            id:               id,
            generation:       generation,
            deleted:          deleted?,
            receipt:          receipt,
            references:       reference_names,
            attempts:         attempts,
          }
        end
      end

      module FileMethods
        # The generation the location currently points to on a versioned
        # storage. Returns the pinned generation for snapshots, or nil when the
        # storage isn't versioned.
        def generation
          return pinned_generation if pinned_generation

          storage.current_generation(id) if storage.respond_to?(:current_generation)
        end

        # Generation pinned by a snapshot. Regular uploaded files return nil.
        def pinned_generation
          metadata["generation"]
        end

        # Whether this uploaded file is a snapshot pinned to a generation.
        def snapshot?
          !!pinned_generation
        end

        # Returns a snapshot that keeps reading the current generation even
        # after the location moves on to a newer generation. On a storage that
        # isn't versioned the snapshot simply copies the current file.
        def snapshot
          pinned = generation
          snapshot_metadata = pinned ? metadata.merge("generation" => pinned) : metadata.dup
          self.class.new(data.merge("metadata" => snapshot_metadata))
        end

        private

        # Snapshots always open the generation they were taken against.
        def _open(**options)
          if pinned_generation && storage.respond_to?(:open_generation)
            storage.open_generation(id, pinned_generation, **options)
          else
            super
          end
        end
      end

      module AttacherClassMethods
        # Holds an active reference to the generation the file points to. The
        # returned claim keeps that generation protected until it is released.
        #
        #     claim = Shrine::Attacher.claim_reference(file, as: "preview snapshot")
        def claim_reference(file, as:)
          claim = Claim.new(file, name: as)
          reclaim_state[:claims] << claim
          claim
        end

        # Releases a previously held reference.
        def release_reference(claim)
          claim.release
          claim
        end

        # Registers a block that dynamically reports active references. The
        # block receives the storage key, location and generation being checked
        # and may return an uploaded file or an array of them.
        #
        #     Shrine::Attacher.reclaim_reference(:exports) do |storage, id, generation|
        #       ExportTicket.still_open.map(&:file)
        #     end
        def reclaim_reference(name, &block)
          reclaim_state[:reference_blocks] << [name, block] if block
          reclaim_state[:reference_blocks]
        end

        # All active references that pin the given generation.
        def active_references(storage_key, id, generation)
          references = reclaim_state[:claims].select do |claim|
            claim.matches?(storage_key, id, generation)
          end

          reclaim_state[:reference_blocks].each do |name, block|
            Array(block.call(storage_key.to_sym, id, generation)).flatten.compact.each do |file|
              file_generation = file.pinned_generation || file.generation
              next unless file.storage_key == storage_key.to_sym
              next unless file.id == id
              next unless file_generation == generation

              references << Claim.new(file, name: name)
            end
          end

          references
        end

        # Issues (or retries) a reclamation order for the generation the given
        # file points to. A completed order is never executed again: retrying
        # returns the original deletion result and never touches a newer
        # generation that may now occupy the location.
        def reclaim(file, **)
          generation = file.pinned_generation || file.generation
          key = [file.storage_key, file.id, generation]
          state = reclaim_state
          order = state[:orders][key]

          if order&.completed?
            order.record_attempt
            return order
          end

          order ||= Order.new(storage_key: file.storage_key, id: file.id, generation: generation)
          order.record_attempt
          order.reference_names = active_references(file.storage_key, file.id, generation).map(&:name)

          if order.reference_names.any?
            order.status = :retained
          else
            delete_generation(file, generation)
            order.status = :completed
            order.receipt = {
              storage:    file.storage_key,
              id:         file.id,
              generation: generation,
              deleted_at: Time.now.utc.iso8601,
            }
          end

          state[:orders][key] = order
          order
        end

        # Queries the reclamation state of an actual generation. Returns
        # :unknown when no order was ever issued, :retained while references
        # still protect it and :completed after a successful deletion.
        def reclaim_status(storage_key, id, generation)
          reclaim_lookup(storage_key, id, generation).status
        end

        # Like #reclaim_status, but returns the full picture: the stored order
        # (if any) and the references that are currently active. This makes it
        # possible to see, when nothing was deleted before, whether the
        # generation has gained active references in the meantime.
        def reclaim_lookup(storage_key, id, generation)
          storage_key = storage_key.to_sym
          order = reclaim_state[:orders][[storage_key, id, generation]]
          references = active_references(storage_key, id, generation)

          Lookup.new(order, references)
        end

        # All issued reclamation orders, including retained and completed ones.
        def reclaim_orders
          reclaim_state[:orders].values
        end

        private

        def reclaim_state
          shrine_class.opts[:reclaim]
        end

        def delete_generation(file, generation)
          if generation && file.storage.respond_to?(:delete_generation)
            file.storage.delete_generation(file.id, generation)
          else
            file.delete
          end
        end
      end

      # Result of a status lookup.
      class Lookup
        attr_reader :order, :references

        def initialize(order, references)
          @order      = order
          @references = references
        end

        def status
          order ? order.status : :unknown
        end

        def unknown?
          status == :unknown
        end

        def retained?
          status == :retained
        end

        def completed?
          status == :completed
        end

        # Whether the generation has already been deleted by an earlier order.
        def deleted?
          order&.deleted? || false
        end

        # Whether active references currently pin the generation.
        def referenced?
          references.any?
        end

        def reference_names
          references.map(&:name)
        end

        def to_h
          {
            status:     status,
            deleted:    deleted?,
            references: reference_names,
            order:      order&.to_h,
          }
        end
      end

      module AttacherMethods
        def claim_reference(file, **)
          shrine_class::Attacher.claim_reference(file, **)
        end

        def release_reference(claim)
          shrine_class::Attacher.release_reference(claim)
        end

        def active_references(...)
          shrine_class::Attacher.active_references(...)
        end

        def reclaim(file = self.file, **)
          fail Error, "no file is attached" unless file

          shrine_class::Attacher.reclaim(file, **)
        end

        def reclaim_status(...)
          shrine_class::Attacher.reclaim_status(...)
        end

        def reclaim_lookup(...)
          shrine_class::Attacher.reclaim_lookup(...)
        end
      end
    end

    register_plugin(:reclaim, Reclaim)
  end
end
