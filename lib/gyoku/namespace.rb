module Gyoku
  module Namespace
    SCHEMA_INSTANCE = "http://www.w3.org/2001/XMLSchema-instance"
    XMLNS = "xmlns"

    NIL_MARKER_OPTIONS = [
      :namespace_aware,
      :namespace_handling,
      :namespace_aware_nil,
      :nil_namespace,
      :nil_namespace_aware,
      :nil_handling,
      :nil_serialization,
      :namespaced_nil,
      :namespace_nil,
      :namespace_resolution,
      :resolve_namespaces,
      :xmlns_aware,
      :namespaces
    ].freeze

    TRUE_NIL_VALUES = %w[true 1].freeze
    FALSE_NIL_VALUES = %w[false 0].freeze
    PREFIX_CANDIDATES = %w[nil xsi schema_instance nil0].freeze

    module_function

    # Returns whether the caller opted into namespace-aware nil serialization.
    def enabled?(options)
      NIL_MARKER_OPTIONS.any? do |key|
        value = options[key]
        !value.nil? && value != false
      end
    end

    # Builds an initial scope from an optional namespace map passed as an
    # option, allowing callers to declare prefixes without a wrapper element.
    def root_scope(options)
      [:namespaces, :xmlns].inject({}) do |result, key|
        value = options[key]
        next result unless value.is_a?(::Hash)

        value.inject(result) { |scope, (prefix, uri)| scope.merge(prefix.to_s => uri.to_s) }
      end
    end

    def declaration?(key)
      key = key.to_s
      key == XMLNS || key.start_with?("#{XMLNS}:")
    end

    def declaration_prefix(key)
      key = key.to_s
      key == XMLNS ? "" : key.split(":", 2).last
    end

    # Builds an effective prefix => namespace scope from inherited bindings and
    # attributes declared on the current element. Later declarations win.
    def scope(inherited, pairs)
      pairs.inject(inherited.dup) do |result, (key, value)|
        next result unless declaration?(key)

        result[declaration_prefix(key)] = value.to_s
        result
      end
    end

    # Returns the expanded {namespace}local name for an attribute in +scope+.
    # Unprefixed attributes never inherit the default namespace in XML.
    def expanded_name(name, scope)
      name = name.to_s
      return name if declaration?(name)
      return name unless name.include?(":")

      prefix, local = name.split(":", 2)
      uri = scope[prefix]
      uri && !uri.empty? ? "{#{uri}}#{local}" : name
    end

    def expanded_nil_name
      "{#{SCHEMA_INSTANCE}}nil"
    end

    # Merges positional attributes (usually from :attributes!) with explicit
    # "@" attributes. Explicit attributes win over positional attributes by
    # expanded name, not merely by their original spelling.
    def merge_attributes(positional, explicit, inherited_scope)
      pairs = positional.map { |key, value| [key.to_s, value] } +
        explicit.map { |key, value| [key.to_s, value] }
      effective_scope = scope(inherited_scope, pairs)

      result = {}
      positional.each { |key, value| result[key.to_s] = value }

      explicit.each do |key, value|
        key = key.to_s
        if declaration?(key)
          result.delete(key)
          result[key] = value
          next
        end

        expanded = expanded_name(key, effective_scope)
        result.keys.each do |existing|
          next if declaration?(existing)
          result.delete(existing) if expanded_name(existing, effective_scope) == expanded
        end
        result[key] = value
      end

      [result, effective_scope]
    end

    # Splits a Hash representing one element into its content, merged
    # attributes and effective namespace scope.
    def element_parts(raw, positional, inherited_scope)
      explicit = []
      content_given = false
      content = nil

      if raw.respond_to?(:each_pair)
        raw.each_pair do |key, value|
          if explicit_attribute?(key)
            explicit << [key.to_s[1..], value]
          elsif content_key?(key)
            content_given = true
            content = value
          end
        end
      end

      attributes, effective_scope = merge_attributes(positional, explicit, inherited_scope)

      value = if raw.respond_to?(:each_pair)
        content_given ? content : remaining_hash(raw)
      else
        raw
      end

      value = "" if !content_given && value.respond_to?(:empty?) && value.empty?
      [content_given, value, attributes, effective_scope]
    end

    def remaining_hash(hash)
      hash.reject { |key, _| explicit_attribute?(key) || content_key?(key) }
    end

    def explicit_attribute?(key)
      key.to_s.start_with?("@")
    end

    def content_key?(key)
      key.to_s == "content!"
    end

    # Adds a genuine Schema Instance nil marker to +attributes+ when the
    # element has no Schema Instance nil attribute already.
    def nil_attributes(attributes, effective_scope, element, location = {})
      existing = attributes.keys.find do |key|
        !declaration?(key) && expanded_name(key, effective_scope) == expanded_nil_name
      end

      if existing
        validate_nil_value!(attributes[existing], element, location)
        return attributes
      end

      prefix = schema_instance_prefix(effective_scope, attributes)
      unless effective_scope[prefix] == SCHEMA_INSTANCE
        attributes["#{XMLNS}:#{prefix}"] = SCHEMA_INSTANCE
      end
      attributes["#{prefix}:nil"] = "true"
      attributes
    end

    def validate_nil_value!(value, element, location)
      normalized = value.to_s
      return if TRUE_NIL_VALUES.include?(normalized)

      position = location[:position]
      index = location[:index]
      detail = if FALSE_NIL_VALUES.include?(normalized)
        "explicit nil=\"#{normalized}\" conflicts with a missing value"
      else
        "invalid nil value #{normalized.inspect} for a missing value"
      end
      raise NilConflictError.new(element, position, index, detail)
    end

    # Chooses a prefix already bound to Schema Instance when possible. If the
    # effective scope has no such prefix, generates a deterministic, unbound
    # prefix and declares it on the element.
    def schema_instance_prefix(effective_scope, attributes)
      bound = effective_scope.find { |prefix, uri| !prefix.empty? && uri == SCHEMA_INSTANCE }
      return bound.first if bound

      PREFIX_CANDIDATES.find do |candidate|
        !effective_scope.key?(candidate) && !attributes.key?("#{XMLNS}:#{candidate}")
      end || begin
        index = 0
        loop do
          candidate = "xsi#{index}"
          break candidate unless effective_scope.key?(candidate) || attributes.key?("#{XMLNS}:#{candidate}")
          index += 1
        end
      end
    end
  end

  class NilConflictError < ArgumentError
    attr_reader :element, :position, :index

    def initialize(element, position, index, detail)
      @element = element
      @position = position
      @index = index

      place = if position
        "position #{position} (index #{index})"
      else
        "element #{element}"
      end
      super("Conflicting nil marker for #{element.inspect} at #{place}: #{detail}")
    end
  end
end
