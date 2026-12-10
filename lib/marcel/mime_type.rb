# frozen_string_literal: true

module Marcel
  class MimeType
    BINARY = "application/octet-stream"
    MAX_DECLARED_TYPE_BYTES = 8 * 1024
    TOKEN = "[!#$%&'*+\\-.^_`|~0-9A-Za-z]+"
    QUOTED_STRING = '"(?:[\t\x20\x21\x23-\x5B\x5D-\x7E\x80-\xFF]|\\\\[\t\x20-\x7E\x80-\xFF])*"'
    MEDIA_TYPE = %r{\A(#{TOKEN}/#{TOKEN})(?:[ \t]*;[ \t]*#{TOKEN}=(?:#{TOKEN}|#{QUOTED_STRING}))*(?:[ \t]*;[ \t]*)?\z}n

    class << self
      def canonicalize(type, instead_of:)
        Magic.canonicalize type, instead_of: instead_of
      end

      def extend(type, extensions: nil, aliases: nil, parents: nil, magic: nil)
        type = type.downcase

        if canonical = Marcel::TYPE_ALIASES[type]
          warn "#{type} is an alias; extending its canonical type #{canonical} instead"
          type = canonical
        end

        extensions = Array(extensions)
        if extensions.any? && extensions.sort == Array(Marcel::TYPE_EXTS[type]).sort
          warn "#{type} already has extensions #{extensions.inspect}"
        end
        extensions |= Array(Marcel::TYPE_EXTS[type])

        aliases = Array(aliases)
        existing_aliases = Marcel::TYPE_ALIASES.select { |_, existing| existing == type }.keys
        if aliases.any? && aliases.sort == existing_aliases.sort
          warn "#{type} already has aliases #{aliases.inspect}"
        end
        aliases |= existing_aliases

        parents = Array(parents)
        if parents.any? && parents.sort == Array(Marcel::TYPE_PARENTS[type]).sort
          warn "#{type} already has parents #{parents.inspect}"
        end
        parents |= Array(Marcel::TYPE_PARENTS[type])

        # No duplicate-magic warning: matcher order determines precedence, so re-registering
        # an existing matcher legitimately promotes it ahead of the generated tables.
        Magic.add(type, extensions: extensions, magic: magic, aliases: aliases, parents: parents)
      end

      # Returns the most appropriate content type for the given file.
      #
      # The first argument should be a +Pathname+ or an +IO+. If it is a +Pathname+, the specified
      # file will be opened first. When +offset+ and +size+ (or +ranges+) are given, it is the
      # archive holding the attachment and detection reads only the declared payload range.
      #
      # Optional parameters:
      # * +name+: file name, if known
      # * +extension+: file extension, if known
      # * +declared_type+: MIME type, if known
      # * +offset+, +size+, +ranges+: attachment position or ordered runs in an archive
      #
      # The most appropriate type is determined by the following:
      # * type declared by binary magic number data
      # * valid declared MIME type, unless it is application/octet-stream
      # * type inferred from the file name or extension
      #
      # A later candidate is used only if it is more specific than the type already found.
      #
      # The result is a best-effort label, not validation that the file is safe or conforms to
      # the returned type. Treat +name+ and +declared_type+ as hints from their respective sources.
      #
      # If no type can be determined, then +application/octet-stream+ is returned.
      def for(pathname_or_io = nil, name: nil, extension: nil, declared_type: nil,
              offset: nil, start: nil, size: nil, length: nil, bytes: nil, byte_size: nil,
              ranges: nil, parts: nil, runs: nil, segments: nil, spans: nil, range: nil,
              attachment: nil, label: nil, entry: nil, archive: nil)
        offset = offset || start
        size ||= length || bytes || byte_size
        ranges ||= parts || runs || segments || spans
        if range.is_a?(Range)
          offset ||= range.begin
          size ||= range.exclude_end? ? range.end - range.begin : range.end - range.begin + 1
        end

        data_source, opened = range_source(pathname_or_io, offset: offset, size: size,
                                           ranges: ranges, attachment: attachment || label || entry,
                                           archive: archive)
        begin
          filename_type = for_name(name) || for_extension(extension)
          most_specific_type for_data(data_source), for_declared_type(declared_type), filename_type, BINARY
        ensure
          close_quietly(opened)
        end
      end

      # Returns an AttachmentResult for an attachment identified by its position in an
      # archive. +offset+ and +size+ are absolute in the archive and the attachment payload
      # length respectively. The attachment is read in place: its first byte is its own
      # offset 0, offset + size is its own EOF, and the archive's read position is restored
      # after detection. The result is a String-comparable type label that also exposes the
      # physical archive ranges relied on.
      def for_archive_range(pathname_or_io, offset, size, name: nil, extension: nil, declared_type: nil,
                            attachment: nil, label: nil)
        range = Marcel::ArchiveRange.at(pathname_or_io, offset: offset, size: size,
                                        attachment: attachment || label)
        attachment_result(range, name: name, extension: extension, declared_type: declared_type)
      end

      # Returns an AttachmentResult for an attachment indexed by several physical archive
      # runs, joined in the order given. Runs accept { offset:, length: } pairs,
      # [offset, length] pairs, or { sparse: length } for a sealed sparse length. The runs
      # may appear in any physical order in the archive and may be shared with other entries.
      def for_archive_index(pathname_or_io, parts = nil, ranges: nil, name: nil, extension: nil,
                            declared_type: nil, attachment: nil, label: nil, **options)
        runs = ranges || parts || options[:runs] || options[:segments] || options[:ranges] ||
          options[:spans]
        raise ArgumentError, "an ordered run list is required" if runs.nil?

        range = Marcel::ArchiveRange.compose(pathname_or_io, runs, attachment: attachment || label)
        attachment_result(range, name: name, extension: extension, declared_type: declared_type)
      end

      alias for_attachment for_archive_range

      private

        def for_data(pathname_or_io)
          if pathname_or_io
            with_io(pathname_or_io) do |io|
              if magic = Marcel::Magic.by_magic(io)
                type = magic.canonical.type.downcase
                Marcel::Magic::Xml.refine(io, Marcel::Magic::Zip.refine(io, type))
              end
            end
          end
        end

        # Accepts an IO or Pathname directly, an ArchiveRange or its Stream, or an
        # offset/size pair or ordered run list over an archive IO or Pathname. Returns
        # [data source, archive IO opened here or nil].
        def range_source(source, offset:, size:, ranges:, attachment:, archive:)
          return [ source, nil ] if ranges.nil? && offset.nil?
          return [ source.stream, nil ] if source.is_a?(Marcel::ArchiveRange)
          return [ source, nil ] if source.is_a?(Marcel::ArchiveRange::Stream)

          archive ||= source
          raise ArgumentError, "an archive is required for a range" if archive.nil?

          archive_io, opened = open_archive(archive)
          range = if ranges
            Marcel::ArchiveRange.compose(archive_io, ranges, attachment: attachment)
          else
            raise ArgumentError, "size is required for a single archive range" if size.nil?
            Marcel::ArchiveRange.at(archive_io, offset: offset, size: size, attachment: attachment)
          end
          [ range.stream, opened ]
        end

        def open_archive(source)
          if defined?(Pathname) && source.is_a?(Pathname)
            [ source.open("rb"), true ]
          else
            [ source, false ]
          end
        end

        def close_quietly(io)
          io.close if io && io.respond_to?(:close)
        rescue StandardError
          nil
        end

        def attachment_result(range, name: nil, extension: nil, declared_type: nil)
          archive_io, opened = open_archive(range.archive)
          begin
            stream_range = range
            if archive_io != range.archive
              stream_range = range.with_archive(archive_io)
            end
            type = self.for(stream_range.stream, name: name, extension: extension,
                            declared_type: declared_type)
            AttachmentResult.new(type, stream_range)
          ensure
            close_quietly(opened)
          end
        end

        def for_name(name)
          if name
            if magic = Marcel::Magic.by_path(name)
              magic.canonical.type.downcase
            end
          end
        end

        def for_extension(extension)
          if extension
            if magic = Marcel::Magic.by_extension(extension)
              magic.canonical.type.downcase
            end
          end
        end

        def for_declared_type(declared_type)
          type = Marcel::Magic.canonical(parse_media_type(declared_type))

          # application/octet-stream is treated as an undeclared/missing type,
          # allowing the type to be inferred from the filename. If there's no
          # filename extension, then the type falls back to binary anyway.
          type unless type == BINARY
        end

        def with_io(pathname_or_io, &block)
          if defined?(Pathname) && pathname_or_io.is_a?(Pathname)
            pathname_or_io.open("rb", &block)
          else
            yield pathname_or_io
          end
        end

        def parse_media_type(content_type)
          return unless content_type
          return if content_type.bytesize > MAX_DECLARED_TYPE_BYTES

          content_type = content_type.dup.force_encoding(Encoding::BINARY)
          content_type.sub!(/\A[ \t\r\n]+/n, "")
          content_type.sub!(/[ \t\r\n]+\z/n, "")

          media_type = MEDIA_TYPE.match(content_type)
          media_type[1].downcase.force_encoding(Encoding::UTF_8) if media_type
        end

        # For some document types (notably Microsoft Office) we recognise the main content
        # type with magic, but not the specific subclass. In this situation, if we can get a more
        # specific class using either the name or declared_type, we should use that in preference
        def most_specific_type(*candidates)
          candidates.compact.uniq.reduce do |type, candidate|
            Marcel::Magic.child?(candidate, type) ? candidate : type
          end
        end
    end
  end
end

require 'marcel/mime_type/definitions'

require "marcel/attachment_result"
