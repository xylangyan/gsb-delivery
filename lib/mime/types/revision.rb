# frozen_string_literal: true

# A MIME::Types::Revision is an atomic directory correction (a handover
# order) describing how the extensions and preferred extensions of one or
# more registered MIME::Type definitions must change.
#
# Each change is a Hash with these keys:
#
# +type+:: (required) the MIME::Type definition being corrected.
# +remove+:: an extension (or Array of extensions) to withdraw from the
#            definition.
# +add+:: an extension (or Array of extensions) to register on the
#         definition.
# +preferred_extension+:: the new preferred extension for the definition.
#                         Providing +nil+ explicitly clears a stored
#                         preference. When this key is absent, the
#                         preferred extension is left untouched.
#
# A revision only accepts non-empty ASCII extensions made of lowercase
# letters and digits (<tt>/\A[a-z0-9]+\z/</tt>). A revision that contains
# anything else is rejected before it can touch any registry. State-level
# validation (for example, trying to withdraw an extension that has already
# been removed) happens when the revision is applied and also rejects the
# whole revision atomically.
class MIME::Types::Revision
  # Raised when a revision cannot be constructed or applied because one of
  # its changes is invalid.
  class InvalidChange < ArgumentError
  end

  # The only extension shape accepted by a handover order.
  VALID_EXTENSION = /\A[a-z0-9]+\z/

  # The normalized, frozen changes carried by this revision.
  attr_reader :changes

  # Builds a revision from one change Hash or an Array of change Hashes.
  def initialize(changes)
    raw_changes = changes.is_a?(Hash) ? [changes] : Array(changes)

    if raw_changes.empty?
      raise InvalidChange, "a revision must contain at least one change"
    end

    @changes = raw_changes.map { |change| normalize(change) }.freeze

    validate_shape!
  end

  # Verifies that every change is consistent with the live state of the
  # provided registries. Returns the registries that would actually be
  # mutated. Raises InvalidChange when a change cannot be applied.
  def verify!(registries)
    affected = Set.new

    changes.each do |change|
      type = change.fetch(:type)

      owners = registries.select { |registry| registry.send(:owns_type?, type) }

      if owners.empty?
        raise InvalidChange,
          "#{type.content_type} is not registered in any of the target catalogs"
      end

      owners.each { |registry| affected.add(registry) }

      change[:remove].each do |extension|
        unless type.extensions.include?(extension)
          raise InvalidChange,
            "cannot withdraw #{extension.inspect} from #{type.content_type}: " \
            "the extension is not currently registered"
        end
      end

      if change[:set_preferred] && (preferred = change[:preferred_extension])
        retained = type.extensions - change[:remove]

        unless retained.include?(preferred) || change[:add].include?(preferred)
          raise InvalidChange,
            "preferred extension #{preferred.inspect} for #{type.content_type} " \
            "would not remain registered after the revision"
        end
      end
    end

    affected
  end

  private

  def normalize(change)
    unless change.is_a?(Hash) && change.key?(:type)
      raise InvalidChange, "each change must be a Hash containing a :type"
    end

    type = change.fetch(:type)

    unless type.is_a?(MIME::Type)
      raise InvalidChange, "the :type of a change must be a MIME::Type"
    end

    {
      type: type,
      remove: Array(change[:remove]).map { |ext| ext.to_s }.freeze,
      add: Array(change[:add]).map { |ext| ext.to_s }.freeze,
      set_preferred: change.key?(:preferred_extension),
      preferred_extension: change[:preferred_extension]&.to_s
    }.freeze
  end

  def validate_shape!
    seen_types = Set.new

    changes.each do |change|
      type = change.fetch(:type)

      unless seen_types.add?(type)
        raise InvalidChange,
          "#{type.content_type} is corrected more than once in one revision"
      end

      (change[:remove] + change[:add]).each do |extension|
        validate_extension!(extension, type)
      end

      if change[:set_preferred] && change[:preferred_extension]
        validate_extension!(change[:preferred_extension], type)
      end

      overlap = change[:remove] & change[:add]

      unless overlap.empty?
        raise InvalidChange,
          "extension #{overlap.first.inspect} is both removed and added to " \
          "#{type.content_type} in one revision"
      end
    end
  end

  def validate_extension!(extension, type)
    return if VALID_EXTENSION.match?(extension)

    raise InvalidChange,
      "invalid extension #{extension.inspect} for #{type.content_type}: " \
      "only non-empty ASCII lowercase letters and digits are allowed"
  end
end
