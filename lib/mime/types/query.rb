# frozen_string_literal: true

require "mime/types/revision"

# A MIME::Types::Query is a version-pinned read session over a MIME::Types
# catalog. The moment the query is opened it snapshots the catalog revision
# version, the extension index, the active extensions, preferred extensions,
# and sort priorities of every registered definition.
#
# Later directory corrections (MIME::Types::Revision) do not affect the
# query, so a whole group of files looked up through the same query is
# always resolved against the clean catalog revision that was current when
# the verification session started, even if a correction is published
# between two file lookups.
#
# Every result is returned as a MIME::Types::Query::Match receipt carrying
# the concrete MIME::Type definition, the catalog revision used, and the
# extensions that were effective at snapshot time.
class MIME::Types::Query
  # A single lookup receipt. It identifies the concrete definition and
  # catalog that produced the match so that two receipts showing the same
  # display name can be told apart when they come from independent
  # registrations.
  Match = Struct.new(
    :type, :content_type, :version, :extensions,
    :preferred_extension, :catalog,
    keyword_init: true
  ) do
    # The object identity of the concrete MIME::Type definition.
    def definition_id
      type.object_id
    end

    # The object identity of the catalog holding the definition.
    def catalog_id
      catalog.object_id
    end

    # Indicates that two receipts display the same content type string.
    def same_display_name?(other)
      content_type == other.content_type
    end

    # Indicates that two receipts are backed by a different definition
    # object or a different catalog, i.e. independent registrations rather
    # than one shared definition.
    def distinct_from?(other)
      !type.equal?(other.type) || !catalog.equal?(other.catalog)
    end

    # A factual identification of the definition and catalog this receipt
    # was served by.
    def registration_note
      "#{content_type} is served by MIME::Type definition " \
        "0x#{definition_id.to_s(16)} registered in catalog " \
        "0x#{catalog_id.to_s(16)}".freeze
    end

    # Explains why another same-display-name receipt is a separate
    # registration. Returns nil when the two receipts are backed by the
    # same definition in the same catalog.
    def explain_distinction(other)
      return unless same_display_name?(other)
      return nil unless distinct_from?(other)

      reasons = []
      unless type.equal?(other.type)
        reasons << "different MIME::Type definition objects " \
          "(0x#{definition_id.to_s(16)} vs 0x#{other.definition_id.to_s(16)})"
      end
      unless catalog.equal?(other.catalog)
        reasons << "different catalogs " \
          "(0x#{catalog_id.to_s(16)} vs 0x#{other.catalog_id.to_s(16)})"
      end

      "#{content_type} matches come from separate registrations: " \
        "#{reasons.join(" and ")}".freeze
    end

    def to_s
      content_type
    end

    def inspect
      "#<#{self.class}: #{content_type} @v#{version} " \
        "extensions=#{extensions.inspect}>"
    end
  end

  # The catalog revision version this query is pinned to.
  attr_reader :version

  # Opens a version-pinned read session over +catalog+.
  def initialize(catalog)
    unless catalog.is_a?(MIME::Types)
      raise ArgumentError, "a MIME::Types catalog is required"
    end

    @catalog = catalog
    @version = catalog.revision_version
    @index = build_snapshot(catalog)
  end

  # Resolves one filename or an entire group of filenames against the
  # pinned catalog revision. Returns Match receipts ordered by the native
  # whole-group priority ordering, with preferred-extension adjustments
  # computed from the snapshot rather than live state.
  def type_for(filename)
    wanted = Array(filename).map { |fn|
      fn.chomp.downcase[/\.?([^.]*?)\z/m, 1]
    }

    seen = Set.new
    snapshots = wanted.flat_map { |ext| @index[ext] || EMPTY }
      .select { |snapshot| seen.add?(snapshot[:type]) }

    snapshots
      .sort { |a, b| priority_compare(a, b, wanted) }
      .map { |snapshot| build_match(snapshot) }
  end

  alias_method :of, :type_for

  private

  EMPTY = [].freeze
  private_constant :EMPTY

  def build_snapshot(catalog)
    index = catalog.send(:extension_snapshot)

    index.each_with_object({}) { |(extension, types), snapshot|
      snapshot[extension] = types.map { |type|
        {
          type: type,
          extensions: type.extensions.dup.freeze,
          preferred: type.preferred_extension,
          priority: type.__sort_priority,
          simplified: type.simplified
        }.freeze
      }.freeze
    }.freeze
  end

  # Mirrors MIME::Type#__extension_priority_compare using the pinned
  # snapshot values so live corrections cannot change the ordering.
  def priority_compare(left, right, wanted)
    left_priority = adjusted_priority(left, wanted)
    right_priority = adjusted_priority(right, wanted)

    if (cmp = left_priority <=> right_priority).zero?
      left[:simplified] <=> right[:simplified]
    else
      cmp
    end
  end

  def adjusted_priority(snapshot, wanted)
    priority = snapshot[:priority]

    if wanted.include?(snapshot[:preferred]) && (priority & 0b1000).nonzero?
      priority = (priority & 0b11110111) | 0b0111
    end

    priority
  end

  def build_match(snapshot)
    Match.new(
      type: snapshot[:type],
      content_type: snapshot[:type].content_type,
      version: version,
      extensions: snapshot[:extensions].dup,
      preferred_extension: snapshot[:preferred],
      catalog: @catalog
    )
  end
end
