# frozen_string_literal: true

require "shrine"
require "thread"

class Shrine
  module Storage
    # Wraps another storage and keeps every generation of content ever written
    # to a given location, while the location itself keeps pointing to the
    # current generation. Uploading new content to the same location creates a
    # new generation instead of overwriting the previous one.
    #
    #   versioned = Shrine::Storage::Versioned.new(Shrine::Storage::Memory.new)
    #   versioned.upload(io, "document.txt")
    #   versioned.current_generation("document.txt") #=> 1
    #   versioned.upload(other_io, "document.txt")
    #   versioned.current_generation("document.txt") #=> 2
    #   versioned.open_generation("document.txt", 1) # still reads generation 1
    #
    # The wrapped storage only holds the individual generation blobs; the
    # generation index and the pointer to the current generation are managed by
    # the wrapper and survive ordinary replacement attachments.
    class Versioned
      attr_reader :storage, :prefix

      # Holds the generation index for a single location.
      class Record
        # Generation numbers whose blobs are still stored.
        attr_reader :generations

        # Generation number the location currently points to.
        attr_accessor :current

        def initialize
          @generations = []
          @next_generation = 0
          @current = nil
        end

        # Reserves and returns the next monotonically increasing generation
        # number. Numbers are never reused, even after generations are deleted.
        def reserve_generation
          @next_generation += 1
        end

        def remember_generation(generation)
          @generations << generation unless @generations.include?(generation)
          @next_generation = generation if generation > @next_generation
        end

        def forget_generation(generation)
          @generations.delete(generation)
          @current = nil if @current == generation
        end
      end

      def initialize(storage, prefix: "__shrine_generations__")
        @storage = storage
        @prefix  = prefix
        @records = Hash.new { |hash, id| hash[id] = Record.new }
        @mutex   = Mutex.new
      end

      # Uploads the IO as a new generation and points the location to it.
      def upload(io, id, **options)
        @mutex.synchronize do
          generation = record!(id).reserve_generation
          storage.upload(io, blob_key(id, generation), **options)
          record!(id).remember_generation(generation)
          record!(id).current = generation
        end
      end

      # Opens the generation the location currently points to.
      def open(id, **options)
        generation = current_generation(id)

        fail Shrine::FileNotFound, "file #{id.inspect} not found on storage" unless generation

        storage.open(blob_key(id, generation), **options)
      end

      # Opens any stored generation of the location, including old ones.
      def open_generation(id, generation, **options)
        storage.open(blob_key(id, generation), **options)
      end

      def exists?(id)
        generation = current_generation(id)
        !!generation && storage.exists?(blob_key(id, generation))
      end

      # Returns whether the given generation blob is still stored.
      def generation_exists?(id, generation)
        storage.exists?(blob_key(id, generation))
      end

      def url(id, **options)
        generation = current_generation(id)
        return nil unless generation

        storage.url(blob_key(id, generation), **options)
      end

      # Deletes the current generation and removes the pointer. Historical
      # generations are left untouched, so ordinary attachment replacement
      # keeps working exactly as on an unwrapped storage.
      def delete(id)
        generation = current_generation(id)
        return unless generation

        delete_generation(id, generation)
      end

      # Deletes an individual generation regardless of whether it is current.
      # Returns whether a blob was actually removed.
      def delete_generation(id, generation)
        @mutex.synchronize do
          existed = storage.exists?(blob_key(id, generation))
          storage.delete(blob_key(id, generation))
          record(id)&.forget_generation(generation)
          existed
        end
      end

      # Removes every generation whose location starts with the given prefix.
      def delete_prefixed(delete_prefix)
        @mutex.synchronize do
          @records.keys.each { |id| remove(id) if id.start_with?(delete_prefix) }
        end
      end

      def clear!
        @mutex.synchronize do
          @records.each_key { |id| remove(id) }
        end
      end

      # Generation number the location currently points to.
      def current_generation(id)
        @mutex.synchronize { record(id)&.current }
      end

      # Generation numbers whose blobs are still stored at the location.
      def generations(id)
        @mutex.synchronize { record(id)&.generations&.dup || [] }
      end

      # All locations that have ever received an upload, including locations
      # whose generations have all been deleted. Listing them never opens a
      # stored blob.
      def ids
        @mutex.synchronize { @records.keys.dup }
      end

      # Points the location back to an already stored generation. This is used
      # when an old generation gets formally borrowed again.
      def restore_generation(id, generation)
        @mutex.synchronize do
          unless generation_exists?(id, generation)
            fail Shrine::Error, "generation #{generation.inspect} of #{id.inspect} doesn't exist"
          end

          record!(id).remember_generation(generation)
          record!(id).current = generation
          generation
        end
      end

      private

      # Returns the index entry for the location without creating one.
      def record(id)
        @records[id] if @records.key?(id)
      end

      # Returns the index entry, creating an empty one on first access.
      def record!(id)
        @records[id]
      end

      # Removes all generations of a location and drops its index entry.
      def remove(id)
        record!(id).generations.dup.each { |generation| storage.delete(blob_key(id, generation)) }
        @records.delete(id)
      end

      # Internal location of a generation blob on the wrapped storage.
      def blob_key(id, generation)
        File.join(prefix, id, generation.to_s)
      end
    end
  end
end
