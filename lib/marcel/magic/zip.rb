# frozen_string_literal: true

module Marcel
  class Magic
    # Procedural refinement of ZIP-based container types.
    #
    # The declarative magic tables scan a bounded prefix of the file (matchers are capped at
    # 64KB offsets when the tables are generated), so ZIP containers whose distinguishing
    # members are catalogued later in the archive — such as OOXML documents with
    # [Content_Types].xml stored past the 64KB mark — fall back to their generic container
    # type. This module instead parses the ZIP central directory, a bounded read from the end
    # of the file, to recover the specific document type, including macro-enabled variants,
    # which no prefix bytes can distinguish.
    module Zip
      EOCD_SIGNATURE = "PK\x05\x06".b
      ZIP64_EOCD_SIGNATURE = "PK\x06\x06".b
      ZIP64_EOCD_LOCATOR_SIGNATURE = "PK\x06\x07".b
      CENTRAL_DIRECTORY_SIGNATURE = "PK\x01\x02".b

      EOCD_SIZE = 22
      ZIP64_EOCD_SIZE = 56
      ZIP64_EOCD_LOCATOR_SIZE = 20
      MAX_COMMENT_SIZE = 0xFFFF

      # The end-of-central-directory record sits at most a maximal comment from the end of
      # the file, possibly preceded by a Zip64 locator.
      MAX_EOCD_SEARCH = EOCD_SIZE + MAX_COMMENT_SIZE + ZIP64_EOCD_LOCATOR_SIZE + ZIP64_EOCD_SIZE

      # A malformed trailer full of EOCD signature bytes could otherwise force a quadratic
      # backward scan; real archives find the record on the first candidate.
      MAX_EOCD_CANDIDATES = 64

      CENTRAL_DIRECTORY_HEADER_SIZE = 46
      MAX_CENTRAL_DIRECTORY_READ = 1 << 20
      MAX_ENTRIES = 8192
      MAX_ZIP64_LOCATOR_CANDIDATES = 64

      # Container types a central directory listing can make more specific. Macro-enabled
      # types are included so classification is idempotent; a generic container label can
      # still gain a family-specific type.
      REFINABLE_TYPES = [
        "application/zip",
        "application/x-tika-ooxml",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "application/vnd.ms-word.document.macroenabled.12",
        "application/vnd.ms-excel.sheet.macroenabled.12",
        "application/vnd.ms-powerpoint.presentation.macroenabled.12"
      ].freeze

      # Standardised OPC part names identifying each OOXML document family:
      # main part, macro part, and the types each implies.
      DOCUMENT_FAMILIES = [
        [ "word/document.xml", "word/vbaProject.bin",
          "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
          "application/vnd.ms-word.document.macroenabled.12" ],
        [ "xl/workbook.xml", "xl/vbaProject.bin",
          "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
          "application/vnd.ms-excel.sheet.macroenabled.12" ],
        [ "ppt/presentation.xml", "ppt/vbaProject.bin",
          "application/vnd.openxmlformats-officedocument.presentationml.presentation",
          "application/vnd.ms-powerpoint.presentation.macroenabled.12" ]
      ].freeze

      DISCRIMINATING_PARTS = DOCUMENT_FAMILIES.flat_map { |main, macro, *| [main, macro] }.freeze

      class << self
        # Returns a more specific type than +base_type+ if the IO's ZIP central directory
        # identifies one, or +base_type+ unchanged. Unseekable IOs, partial reads and
        # malformed archives refine nothing: the base type stands. A declared archive
        # range that cannot be read in full is an archive failure and is reported rather
        # than folded into the base type.
        def refine(io, base_type)
          return base_type unless REFINABLE_TYPES.include?(base_type)

          io = StringIO.new(io.to_s) unless io.respond_to?(:read)
          return base_type unless io.respond_to?(:seek) && io.respond_to?(:size)

          parts = begin
            discriminating_parts(io)
          rescue ArchiveError
            raise
          rescue StandardError
            nil
          ensure
            begin
              io.rewind
            rescue StandardError
              nil
            end
          end

          parts ? classify(parts, base_type) : base_type
        end

        # Reads the ZIP window from an attachment range and restores the range's own
        # cursor, so a caller's next read continues where it left off.
        def from_range(range, base_type)
          stream = range.is_a?(ArchiveRange::Stream) ? range : range.stream
          refine(stream, base_type)
        end

        private

          def classify(parts, base_type)
            DOCUMENT_FAMILIES.each do |main_part, macro_part, type, macro_type|
              return parts.include?(macro_part) ? macro_type : type if parts.include?(main_part)
            end
            base_type
          end

          # Reads the archive's central directory and returns the OOXML part names it
          # catalogues, or nil if no well-formed central directory is found.
          def discriminating_parts(io)
            size = io.size
            return nil unless size.is_a?(Integer) && size >= EOCD_SIZE

            tail_size = [size, MAX_EOCD_SEARCH].min
            tail = read_window(io, size - tail_size, tail_size)
            return nil unless tail && tail.bytesize == tail_size
            tail = tail.dup.force_encoding(Encoding::BINARY)

            eocd_pos = locate_eocd(tail)
            return nil unless eocd_pos

            entries, directory_size, directory_offset = parse_eocd(io, tail, eocd_pos)
            return nil unless entries && directory_offset + directory_size <= size

            read_parts(io, entries, directory_size, directory_offset)
          end

          # Reads +length+ bytes beginning at +position+. A reader may hand back only a
          # bounded piece per call even though more remains; short reads are accumulated
          # until the window is filled or the reader itself reaches EOF. A reader error is
          # raised unchanged so an archive-range failure keeps its physical location.
          def read_window(io, position, length)
            io.seek(position)
            data = "".b
            while data.bytesize < length
              chunk = io.read(length - data.bytesize)
              break if chunk.nil? || chunk.empty?
              chunk = chunk.dup.force_encoding(Encoding::BINARY)
              chunk = chunk.byteslice(0, length - data.bytesize) if chunk.bytesize > length - data.bytesize
              data << chunk
            end
            data
          end

          # Scans backward through the file's tail for the end-of-central-directory record,
          # validating each candidate signature against its comment length.
          def locate_eocd(tail)
            pos = tail.bytesize - EOCD_SIZE
            MAX_EOCD_CANDIDATES.times do
              return nil unless pos && pos >= 0 && (pos = tail.rindex(EOCD_SIGNATURE, pos))
              comment_size = tail[pos + 20, 2].unpack1("v")
              return pos if pos + EOCD_SIZE + comment_size == tail.bytesize
              pos -= 1
            end
            nil
          end

          # Returns [entry count, central directory size, central directory offset], following
          # the Zip64 records when the classic fields overflow. Multi-disk archives and
          # malformed records return nil.
          def parse_eocd(io, tail, eocd_pos)
            disk, directory_disk, entries, directory_size, directory_offset =
              tail[eocd_pos + 4, 16].unpack("vvx2vVV")
            return nil unless disk == 0 && directory_disk == 0

            if entries == 0xFFFF || directory_size == 0xFFFFFFFF || directory_offset == 0xFFFFFFFF
              parse_zip64_eocd(io, tail, eocd_pos)
            else
              [entries, directory_size, directory_offset]
            end
          end

          # The locator normally precedes the classic EOCD record, but a comment or other
          # trailer bytes may separate them. Search a bounded window immediately before the
          # EOCD record for the locator instead of assuming a fixed distance.
          def locate_zip64_locator(tail, eocd_pos)
            # The locator's 20 bytes must fall wholly before the classic record. Scan at
            # most the whole tail: a comment may sit between the locator and the record.
            pos = eocd_pos - ZIP64_EOCD_LOCATOR_SIZE
            MAX_ZIP64_LOCATOR_CANDIDATES.times do
              return nil unless pos && pos >= 0 && (pos = tail.rindex(ZIP64_EOCD_LOCATOR_SIGNATURE, pos))
              return pos if pos + ZIP64_EOCD_LOCATOR_SIZE <= eocd_pos &&
                tail[pos + 4, 16]&.bytesize == 16
              pos -= 1
            end
            nil
          end


          def parse_zip64_eocd(io, tail, eocd_pos)
            locator_pos = locate_zip64_locator(tail, eocd_pos)
            return nil unless locator_pos

            locator_disk, zip64_eocd_offset, total_disks = tail[locator_pos + 4, 16].unpack("VQ<V")
            return nil unless locator_disk == 0 && total_disks == 1

            record = read_window(io, zip64_eocd_offset, ZIP64_EOCD_SIZE)
            return nil unless record && record.bytesize == ZIP64_EOCD_SIZE
            record = record.dup.force_encoding(Encoding::BINARY)
            return nil unless record[0, 4] == ZIP64_EOCD_SIGNATURE

            disk, directory_disk, _, entries, directory_size, directory_offset =
              record[16, 40].unpack("VVQ<Q<Q<Q<")
            return nil unless disk == 0 && directory_disk == 0

            [entries, directory_size, directory_offset]
          end

          # Walks central directory entries, collecting the OOXML part names that
          # discriminate between document families. Entries are read one header at a time
          # through the same bounded window reader, so a reader capped at a few bytes per
          # call cannot truncate a name or mistake a cap for the directory's end. Reads and
          # entry counts are bounded; the walk stops early once a family and its macro part
          # are both seen.
          def read_parts(io, entries, directory_size, directory_offset)
            parts = []
            [ entries, MAX_ENTRIES ].min.times do
              header = read_window(io, directory_offset, CENTRAL_DIRECTORY_HEADER_SIZE)
              break unless header.bytesize == CENTRAL_DIRECTORY_HEADER_SIZE &&
                header[0, 4] == CENTRAL_DIRECTORY_SIGNATURE

              name_size, extra_size, comment_size = header[28, 6].unpack("vvv")
              name = read_window(io, directory_offset + CENTRAL_DIRECTORY_HEADER_SIZE, name_size)
              break unless name.bytesize == name_size

              parts << name if DISCRIMINATING_PARTS.include?(name)
              break if complete?(parts)

              directory_offset += CENTRAL_DIRECTORY_HEADER_SIZE + name_size + extra_size + comment_size
            end
            parts
          end

          # A main part plus its macro part is as specific as classification gets.
          def complete?(parts)
            DOCUMENT_FAMILIES.any? do |main_part, macro_part, *|
              parts.include?(main_part) && parts.include?(macro_part)
            end
          end
      end
    end
  end
end
