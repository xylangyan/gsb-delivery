# frozen_string_literal: true

require_relative "./lens/versioned_description_store"
require_relative "./lens/description_loader"

class BatchLoader
  module Lens
    # Versioned lens-description loading on top of the standard BatchLoader.
    #
    # Two kinds of handles are handed over together for each lens:
    #
    #   * snapshot handle - pinned to one published version; every expansion
    #     reads that immutable version, so an unexpanded snapshot always
    #     resolves to the original data even after newer versions are approved.
    #   * active handle - unpinned; each expansion reads the current published
    #     version and reports the provenance (dedicated ticket vs. station
    #     default) and the tickets it was built from.
    #
    # Resolution order: a lens-specific (dedicated) value wins, including an
    # explicit empty string. Only when no dedicated record exists does the
    # station default for the same version apply. A dedicated miss from one
    # version is never combined with a default from another version into a
    # seemingly successful resolution; see VersionStitchError.
    #
    # VersionedDescriptionStore is the pausable stand-in: it keeps every
    # published version immutable, records per-version change manifests (which
    # dedicated/default records actually changed), and logs one ticket per
    # physical source/version/key fetch, coalescing concurrent callers onto the
    # same in-flight ticket.
    #
    # DescriptionLoader reuses an unchanged found row from an older version on
    # the same proxy when the intervening change manifests do not mention its
    # key, so each source/version/key is fetched from the store only when there
    # is a real need. Old miss rows are never reused across versions.
  end
end
