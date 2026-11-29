# frozen_string_literal: true

require 'stringio'
require 'tempfile'

module Zip
  module Package
    # The packing desk. It solves a specification and writes the final
    # package. Nothing is written unless a feasible, minimum-cost selection
    # exists.
    class Builder
      def initialize(specification)
        @specification = specification
      end

      def directory
        @directory ||= Directory.new(@specification)
      end

      def selection
        directory.selection
      end

      # Writes atomically: the final path only appears once the complete,
      # verified byte string is ready. A failed solve therefore never leaves a
      # partial archive at +path+.
      def to_zip(path = nil)
        bytes = directory.bytes
        atomic_write(path, bytes) if path
        bytes
      end

      # Writes to an already-open IO-like object. Like the file form, this is
      # only called after the selection has been verified.
      def write(io)
        io.write(directory.bytes)
        io
      end

      def inspect
        "#<#{self.class.name} #{@specification.to_h.inspect}>"
      end

      private

      def atomic_write(path, bytes)
        directory_name = ::File.dirname(path)
        temp = ::Tempfile.create(['.zip-package', '.tmp'], directory_name)
        temp.binmode
        temp.write(bytes)
        temp.close
        ::File.rename(temp.path, path)
      ensure
        temp&.unlink if temp && ::File.exist?(temp.path)
      end
    end

    # The final, verified archive for a specification.
    class Directory
      attr_reader :selection, :bytes

      def initialize(specification)
        @selection = specification.solve!
        @bytes = render(@selection)
        self.class.verify!(@bytes, @selection)
        freeze
      end

      def package
        PackageFile.new(@bytes)
      end

      # Runs the A/B receiving rules over the written bytes. The report lists
      # the card key and local-header offset reached by each required lookup.
      def acceptance_report(catalog, selection = @selection)
        Acceptance.new(@bytes).report(catalog, selection)
      end

      def total_cost
        @selection.total_cost
      end

      def central_order
        @selection.central_order
      end

      def local_order
        @selection.local_order
      end

      def to_h
        @selection.to_h
      end

      def self.verify!(bytes, selection)
        package = PackageFile.new(bytes)
        if package.local_records.size != selection.assignments.size
          raise VerificationError, 'Local header count does not match the selected cards'
        end

        selection.assignments.each do |assignment|
          local = package.local_records[assignment.local_index]
          unless local && local.name == assignment.primary_bytes
            raise VerificationError, "Local header mismatch for card #{assignment.key.inspect}"
          end
          unless local.content == assignment.content
            raise VerificationError, "Content mismatch for card #{assignment.key.inspect}"
          end
          unless local.flags & ::Zip::Entry::EFS == 0
            raise VerificationError, "UTF-8 flag set for card #{assignment.key.inspect}"
          end
          unless local.method == ::Zip::COMPRESSION_METHOD_STORE
            raise VerificationError, "Non-STORE entry for card #{assignment.key.inspect}"
          end
        end
        true
      end

      private

      def render(selection)
        buffer = StringIO.new
        buffer.binmode
        writer = RawWriter.new(buffer)
        writer.write_locals(selection.assignments)
        writer.write_central(selection.central)
        writer.finish
        buffer.string.b
      end
    end
  end
end
