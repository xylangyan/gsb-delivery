# frozen_string_literal: true

require "digest"
require "stringio"
require "securerandom"

class Shrine
  module Plugins
    # Documentation can be found on https://shrinerb.com/docs/plugins/migration
    #
    # Migrates file generations from a hot storage to a cold storage while
    # tickets (export jobs and similar readers) keep reading the generation
    # they were issued against:
    #
    # * a migration copies the hot generation byte-for-byte to the cold
    #   storage and verifies the checksums match, but never deletes the hot
    #   generation itself;
    # * tickets keep reading the hot storage until the handover is committed,
    #   and only tickets explicitly approved for the switch start reading the
    #   exact cold generation afterwards;
    # * a never-approved ticket keeps pinning the hot generation, which also
    #   blocks reclamation;
    # * handover and cleanup results are reopenable and report which
    #   generations were actually read, protected and deleted, without ever
    #   reopening stored bodies during an inventory.
    module Migration
      def self.load_dependencies(uploader, **)
        uploader.plugin :reclaim
      end

      def self.configure(uploader, cold: :cold, **)
        uploader.opts[:migration] ||= { migrations: {}, tickets: [] }
        uploader.opts[:migration][:cold] = cold
      end

      # A reader's ticket for one generation of a location. A ticket starts
      # unapproved and reads the hot storage; approving it marks it as allowed
      # to switch, but the switch only takes effect once the matching
      # migration handover is committed.
      class Ticket
        attr_reader :ticket_id, :storage_key, :id, :generation, :claim

        def initialize(file, claim:)
          @ticket_id   = SecureRandom.hex(8)
          @storage_key = file.storage_key
          @id          = file.id
          @generation  = file.pinned_generation || file.generation
          @claim       = claim
          @approved    = false
          @switched    = false
        end

        # Whether the ticket has been approved for the hot-to-cold switch.
        def approved?
          @approved
        end

        # Whether the ticket already reads from the cold storage.
        def switched?
          @switched
        end

        def approve!
          @approved = true
          self
        end

        def switched!
          @switched = true
          self
        end

        # Tickets that were never approved keep reading the hot generation.
        def reads_hot?
          !switched?
        end

        def key
          [storage_key, id, generation]
        end

        def to_h
          {
            ticket_id:  ticket_id,
            storage:    storage_key,
            id:         id,
            generation: generation,
            approved:   approved?,
            switched:   switched?,
          }
        end
      end

      # The persistent record of one hot-to-cold migration. It is reopenable:
      # reopening it never reads stored bodies again.
      class Migration
        attr_reader :migration_id, :hot_storage, :cold_storage, :id,
                    :hot_generation, :cold_generation, :checksum
        attr_accessor :committed, :deleted_generations, :handover, :cleanup

        def initialize(hot_storage:, cold_storage:, id:, hot_generation:, cold_generation:, checksum:)
          @migration_id       = SecureRandom.hex(8)
          @hot_storage        = hot_storage
          @cold_storage       = cold_storage
          @id                 = id
          @hot_generation     = hot_generation
          @cold_generation     = cold_generation
          @checksum           = checksum
          @committed          = false
          @deleted_generations = []
        end

        def committed?
          !!@committed
        end

        # The generation that was actually read on the hot storage.
        def read_generation
          hot_generation
        end

        def key
          [hot_storage, id, hot_generation]
        end

        # Reopens the migration result without touching any stored body.
        def reopen
          self
        end

        def to_h
          {
            migration_id:        migration_id,
            hot_storage:         hot_storage,
            cold_storage:        cold_storage,
            id:                  id,
            hot_generation:      hot_generation,
            cold_generation:     cold_generation,
            checksum:            checksum,
            committed:           committed?,
            read_generation:     read_generation,
            deleted_generations: deleted_generations,
          }
        end
      end

      # Result of committing the handover. Reopenable and free of IO.
      class Handover
        attr_reader :migration, :switched_tickets, :protected_tickets

        def initialize(migration, switched_tickets, protected_tickets)
          @migration         = migration
          @switched_tickets  = switched_tickets
          @protected_tickets = protected_tickets
        end

        # Generation whose bytes were handed over.
        def read_generation
          migration.hot_generation
        end

        # Generations still protected by hot-reading tickets.
        def protected_generations
          protected_tickets.map(&:generation).uniq
        end

        def deleted_generations
          migration.deleted_generations
        end

        def reopen
          self
        end

        def to_h
          {
            read_generation:      read_generation,
            protected_generations: protected_generations,
            deleted_generations:  deleted_generations,
            switched_tickets:     switched_tickets.map(&:ticket_id),
            protected_tickets:    protected_tickets.map(&:ticket_id),
          }
        end
      end

      # Result of a cleanup run. Reopenable; existence is checked through the
      # generation index only, so no stored body is reopened.
      class Cleanup
        attr_reader :migration, :status, :protected_tickets

        def initialize(migration, status, protected_tickets, deleted_generation)
          @migration           = migration
          @status              = status
          @protected_tickets   = protected_tickets
          @deleted_generation  = deleted_generation
        end

        def completed?
          status == :completed
        end

        def retained?
          status == :retained
        end

        # Cleanup never reads bodies, so this is always empty.
        def read_generations
          []
        end

        def protected_generations
          protected_tickets.map(&:generation).uniq
        end

        def deleted_generations
          @deleted_generation ? [@deleted_generation] : []
        end

        def reopen
          self
        end

        def to_h
          {
            status:                status,
            read_generations:      read_generations,
            protected_generations: protected_generations,
            deleted_generations:   deleted_generations,
            protected_tickets:     protected_tickets.map(&:ticket_id),
          }
        end
      end

      module AttacherClassMethods
        # Copies the generation the file points to from its hot storage to the
        # configured cold storage and verifies that the bytes are identical.
        # The hot generation is kept.
        def migrate(file, to: migration_state[:cold])
          hot_storage_key  = file.storage_key
          cold_storage_key = to.to_sym
          cold_storage     = shrine_class.find_storage(cold_storage_key)
          hot_generation   = file.pinned_generation || file.generation

          hot_content = file.open { |io| io.read }
          checksum    = Digest::SHA256.hexdigest(hot_content)

          shrine_class.upload(StringIO.new(hot_content), cold_storage_key, location: file.id)
          cold_generation = cold_storage.current_generation(file.id) if cold_storage.respond_to?(:current_generation)

          cold_content = read_generation(cold_storage, file.id, cold_generation)
          unless Digest::SHA256.hexdigest(cold_content) == checksum
            rollback_cold_copy(cold_storage, file.id, cold_generation)
            fail Error, "cold copy of #{file.id.inspect} doesn't match the hot generation"
          end

          migration = Migration.new(
            hot_storage:     hot_storage_key,
            cold_storage:    cold_storage_key,
            id:              file.id,
            hot_generation:  hot_generation,
            cold_generation: cold_generation,
            checksum:        checksum,
          )
          migration_state[:migrations][migration.key] = migration
          migration
        end

        # Issues an export ticket for the file's current generation. The
        # ticket holds an active reference on the hot generation, so it stays
        # protected until the ticket is closed.
        def issue_ticket(file)
          claim = claim_reference(file, as: "ticket")
          ticket = Ticket.new(file, claim: claim)
          migration_state[:tickets] << ticket
          ticket
        end
        alias_method :ticket, :issue_ticket

        # Approves a ticket for the hot-to-cold switch. It still reads the hot
        # storage until the handover is committed.
        def approve_ticket(ticket)
          ticket.approve!
          ticket
        end

        # Commits the handover: approved tickets switch to the exact cold
        # generation (releasing their hot references), while tickets that were
        # never approved keep reading the hot generation. Reopening a committed
        # handover returns the recorded result without changing ticket state.
        def commit_migration(migration)
          return migration.handover if migration.handover

          migration.committed = true

          tickets = tickets_for(migration)
          switched  = tickets.select(&:approved?)
          protected = tickets.reject(&:approved?)

          switched.each do |ticket|
            release_reference(ticket.claim)
            ticket.switched!
          end

          handover = Handover.new(migration, switched, protected)
          migration.handover = handover
          handover
        end

        # Deletes the hot generation only when no ticket still reads it and the
        # recorded cold generation is still present. The check uses the
        # generation index, never the stored bytes. A completed cleanup is
        # reopened as-is; a retained one is re-evaluated so it can complete
        # once the last hot reader is gone.
        def cleanup_migration(migration)
          return migration.cleanup if migration.cleanup&.completed?

          protected_tickets = tickets_for(migration).select(&:reads_hot?)

          if protected_tickets.any? || !cold_generation_present?(migration)
            cleanup = Cleanup.new(migration, :retained, protected_tickets, nil)
          else
            hot_storage = shrine_class.find_storage(migration.hot_storage)
            delete_hot_generation(hot_storage, migration)
            migration.deleted_generations << migration.hot_generation
            cleanup = Cleanup.new(migration, :completed, [], migration.hot_generation)
          end

          migration.cleanup = cleanup
          cleanup
        end

        # Closes a ticket and releases the hot generation reference it held.
        def close_ticket(ticket)
          release_reference(ticket.claim) if ticket.claim.active?
          migration_state[:tickets].delete(ticket)
          ticket
        end

        # Returns an uploaded file that reads through the ticket: the exact
        # cold generation for switched tickets, the hot generation otherwise.
        def ticket_file(ticket)
          migration = migration_state[:migrations][ticket.key]

          if ticket.switched? && migration
            file_for(migration.cold_storage, ticket.id, migration.cold_generation)
          else
            file_for(ticket.storage_key, ticket.id, ticket.generation)
          end
        end

        # Inventory of all migrations using index data only; no body is
        # reopened.
        def migration_report
          migration_state[:migrations].values.map do |migration|
            {
              migration:             migration.to_h,
              tickets:               tickets_for(migration).map(&:to_h),
              cold_generation_live: cold_generation_present?(migration),
            }
          end
        end

        def migrations
          migration_state[:migrations].values
        end

        def tickets
          migration_state[:tickets].dup
        end

        private

        def migration_state
          shrine_class.opts[:migration]
        end

        def tickets_for(migration)
          migration_state[:tickets].select { |ticket| ticket.key == migration.key }
        end

        def read_generation(storage, id, generation)
          if generation && storage.respond_to?(:open_generation)
            storage.open_generation(id, generation).read
          else
            storage.open(id).read
          end
        end

        def cold_generation_present?(migration)
          cold_storage = shrine_class.find_storage(migration.cold_storage)

          if migration.cold_generation && cold_storage.respond_to?(:generation_exists?)
            cold_storage.generation_exists?(migration.id, migration.cold_generation)
          else
            cold_storage.exists?(migration.id)
          end
        end

        def delete_hot_generation(hot_storage, migration)
          if migration.hot_generation && hot_storage.respond_to?(:delete_generation)
            hot_storage.delete_generation(migration.id, migration.hot_generation)
          else
            hot_storage.delete(migration.id)
          end
        end

        # Removes a cold copy that failed the byte-identical verification.
        def rollback_cold_copy(cold_storage, id, generation)
          if generation && cold_storage.respond_to?(:delete_generation)
            cold_storage.delete_generation(id, generation)
          else
            cold_storage.delete(id)
          end
        end

        def file_for(storage_key, id, generation)
          if generation
            shrine_class::UploadedFile.new(
              id:       id,
              storage:  storage_key,
              metadata: { "generation" => generation },
            )
          else
            shrine_class::UploadedFile.new(id: id, storage: storage_key, metadata: {})
          end
        end
      end

      module AttacherMethods
        def migrate(file = self.file, **)
          fail Error, "no file is attached" unless file

          shrine_class::Attacher.migrate(file, **)
        end

        def issue_ticket(file = self.file, **)
          fail Error, "no file is attached" unless file

          shrine_class::Attacher.issue_ticket(file, **)
        end
        alias_method :ticket, :issue_ticket

        def approve_ticket(...)
          shrine_class::Attacher.approve_ticket(...)
        end

        def commit_migration(...)
          shrine_class::Attacher.commit_migration(...)
        end

        def cleanup_migration(...)
          shrine_class::Attacher.cleanup_migration(...)
        end

        def close_ticket(...)
          shrine_class::Attacher.close_ticket(...)
        end

        def ticket_file(...)
          shrine_class::Attacher.ticket_file(...)
        end

        def migration_report(...)
          shrine_class::Attacher.migration_report(...)
        end
      end
    end

    register_plugin(:migration, Migration)
  end
end
