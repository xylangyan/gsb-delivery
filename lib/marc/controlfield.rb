require "set"
require_relative "tag_change_notifications"

module MARC
  # MARC records contain control fields, each of which has a
  # tag and value. Tags for control fields must be in the
  # 001-009 range or be specially added to the @@control_tags Set

  class ControlField
    include TagChangeNotifications

    # Initially, control tags are the numbers 1 through 9 or the string '000'
    @@control_tags = Set.new(%w[000 001 002 003 004 005 006 007 008 009])

    def self.control_tags
      @@control_tags
    end

    # A tag is a control tag if tag.to_s is a member of the @@control_tags set.
    def self.control_tag?(tag)
      @@control_tags.include? tag.to_s
    end

    # The tag value (007, 008, etc); relabel through the notifying #tag= setter.
    attr_reader :tag

    # the value of the control field
    attr_accessor :value

    # Stable identity and physical provenance, shared with DataField.
    attr_accessor :uid, :source

    # The constructor which must be passed a tag value and
    # an optional value for the field.

    def initialize(tag, value = +"")
      @tag = tag
      @value = value
    end

    # Relabel the control field and keep referencing FieldMap indexes in
    # sync, mirroring MARC::DataField#tag=.
    def tag=(new_tag)
      old_tag = @tag
      return new_tag if old_tag == new_tag

      @tag = new_tag
      notify_tag_change(old_tag, new_tag)
      new_tag
    end

    # Returns true if there are no error messages associated with the field
    def valid?
      errors.none?
    end

    # Returns an array of validation errors
    def errors
      messages = []

      unless MARC::ControlField.control_tag?(@tag)
        messages << "tag #{@tag.inspect} must be in 001-009 or in the MARC::ControlField.control_tags set"
      end

      messages
    end

    # Two control fields are equal if their tags and values are equal.

    def ==(other)
      if !other.is_a?(ControlField)
        return false
      end
      if @tag != other.tag
        return false
      elsif @value != other.value
        return false
      end
      true
    end

    # turning it into a marc-hash element
    def to_marchash
      [@tag, @value]
    end

    # Turn the control field into a hash for MARC-in-JSON
    def to_hash
      {@tag => @value}
    end

    def to_s
      "#{tag} #{value}"
    end

    def =~(regex)
      to_s =~ regex
    end
  end
end
