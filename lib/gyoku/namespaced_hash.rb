require "gyoku/namespace"
require "gyoku/prettifier"
require "gyoku/xml_key"
require "gyoku/xml_value"

module Gyoku
  # Optional XML serialization path for documents whose namespace prefixes are
  # meaningful. It resolves prefixed attributes against the namespaces in scope
  # for each individual element instead of treating "xsi:nil" as a fixed name.
  module NamespacedHash
    module_function

    SPECIAL_KEYS = [:attributes!, :order!, "@attributes!", "@order!"].freeze
    NESTED_ELEMENT_NAME = "element"

    def to_xml(hash, options = {})
      xml = render_children(hash, Namespace.root_scope(options), options, [])
      if options[:pretty_print]
        Prettifier.prettify(xml, options)
      else
        xml
      end
    end

    # Renders a top-level Array with the same key and attribute conventions as
    # Gyoku::Array.to_xml.
    def to_xml_array(array, key, escape_xml = true, attributes = {}, options = {})
      self_closing = options.fetch(:self_closing, false)
      location = {element: key.to_s, path: [key.to_s]}
      render_list(key.to_s, array, attributes, Namespace.root_scope(options), options, location, self_closing, escape_xml)
    end

    def render_children(hash, inherited_scope, options, path)
      positional_attributes = attribute_table(hash)
      xml = +""

      ordered_keys(hash).each do |key|
        next if special_key?(key)
        next if Namespace.explicit_attribute?(key)

        xml << render_key(
          key,
          hash[key],
          positional_for(positional_attributes, key, options),
          inherited_scope,
          options,
          path
        )
      end

      xml
    end

    def render_key(key, value, positional_attributes, inherited_scope, options, path)
      name = key.to_s
      self_closing = name[-1, 1] == "/"
      escape_xml = name[-1, 1] != "!"
      xml_key = XMLKey.create(key, options)
      location = {element: xml_key, path: path + [xml_key]}

      if ::Array === value
        render_list(xml_key, value, positional_attributes, inherited_scope, options, location, self_closing, escape_xml)
      else
        render_item(xml_key, value, positional_attributes, inherited_scope, options, location, self_closing, escape_xml)
      end
    end

    def render_list(key, array, positional_attributes, inherited_scope, options, location, self_closing, escape_xml)
      if unwrap?(options.fetch(:unwrap, false), key)
        return render_unwrapped_list(key, array, positional_attributes, inherited_scope, options, location, self_closing, escape_xml)
      end

      array.each_with_index.map do |item, index|
        attrs = attributes_at(positional_attributes, index)
        item_location = location.merge(position: index + 1, index: index)
        render_item(key, item, attrs, inherited_scope, options, item_location, self_closing, escape_xml)
      end.join
    end

    def render_unwrapped_list(key, array, positional_attributes, inherited_scope, options, location, self_closing, escape_xml)
      attrs = attributes_at(positional_attributes, 0)
      return self_closing_tag(key, attrs) if self_closing

      inner = array.each_with_index.map do |item, index|
        item_location = location.merge(position: index + 1, index: index)
        if ::Hash === item
          item_scope = item_declarations(item, inherited_scope)
          render_children(item, item_scope, options, location[:path])
        else
          render_item(key, item, attributes_at(positional_attributes, index), inherited_scope,
            options, item_location, false, escape_xml)
        end
      end.join

      open_tag(key, attrs) + inner + close_tag(key)
    end

    def item_declarations(item, inherited_scope)
      Namespace.scope(inherited_scope, declaration_pairs(item))
    end

    def unwrap?(unwrap, key)
      unwrap.is_a?(::Array) ? unwrap.include?(key.to_sym) : unwrap
    end

    def render_item(key, raw, positional_attributes, inherited_scope, options, location, self_closing, escape_xml)
      if raw.respond_to?(:each_pair)
        render_hash_element(key, raw, positional_attributes, inherited_scope, options, location, self_closing, escape_xml)
      else
        render_scalar_element(key, raw, positional_attributes, inherited_scope, options, location, self_closing, escape_xml)
      end
    end

    def render_hash_element(key, raw, positional_attributes, inherited_scope, options, location, self_closing, escape_xml)
      content_given, content, attributes, effective_scope =
        Namespace.element_parts(raw, positional_attributes, inherited_scope)

      if content_given && !self_closing
        validate_positional_nil!(attributes, effective_scope, key, location, raw)
      end

      return self_closing_tag(key, attributes) if self_closing

      if content_given
        if content.nil?
          nil_element(key, attributes, effective_scope, location)
        elsif ::Array === content
          render_list(key, content, attributes, effective_scope, options, location, false, escape_xml)
        elsif ::Hash === content
          inner_scope = render_children(content, element_declarations(raw, effective_scope), options, location[:path])
          open_tag(key, attributes) + inner_scope + close_tag(key)
        else
          text_element(key, content, attributes, escape_xml, options)
        end
      else
        remaining = Namespace.remaining_hash(raw)
        if remaining.respond_to?(:empty?) && remaining.empty?
          open_tag(key, attributes) + close_tag(key)
        else
          inner_scope = render_children(raw, element_declarations(raw, effective_scope), options, location[:path])
          open_tag(key, attributes) + inner_scope + close_tag(key)
        end
      end
    end

    def element_declarations(raw, effective_scope)
      return effective_scope unless raw.respond_to?(:each_pair)

      Namespace.scope(effective_scope, declaration_pairs(raw))
    end

    def declaration_pairs(raw)
      raw.map do |key, value|
        next unless Namespace.explicit_attribute?(key)

        name = key.to_s[1..]
        [name, value] if Namespace.declaration?(name)
      end.compact
    end

    def render_scalar_element(key, raw, positional_attributes, inherited_scope, options, location, self_closing, escape_xml)
      attributes, effective_scope = Namespace.merge_attributes(positional_attributes, [], inherited_scope)

      return self_closing_tag(key, attributes) if self_closing

      if raw.nil?
        nil_element(key, attributes, effective_scope, location)
      elsif ::Array === raw
        open_tag(key, attributes) + render_list(
          NESTED_ELEMENT_NAME, raw, {}, effective_scope, options,
          location.merge(element: NESTED_ELEMENT_NAME), false, escape_xml
        ) + close_tag(key)
      else
        text_element(key, raw, attributes, escape_xml, options)
      end
    end

    def nil_element(key, attributes, effective_scope, location)
      Namespace.nil_attributes(attributes, effective_scope, key, location)
      self_closing_tag(key, attributes)
    end

    # A positional Schema Instance nil can survive an explicit override when the
    # explicit marker belongs to a different namespace. Such a surviving marker
    # must still agree with the missing value it now describes.
    def validate_positional_nil!(attributes, effective_scope, key, location, raw)
      explicit_nil = raw.keys.any? do |raw_key|
        next false unless Namespace.explicit_attribute?(raw_key)

        name = raw_key.to_s[1..]
        Namespace.expanded_name(name, effective_scope) == Namespace.expanded_nil_name
      end
      return unless explicit_nil

      attributes.each do |name, value|
        next unless Namespace.expanded_name(name, effective_scope) == Namespace.expanded_nil_name

        Namespace.validate_nil_value!(value, key, location)
      end
    end

    def text_element(key, value, attributes, escape_xml, options)
      open_tag(key, attributes) + XMLValue.create(value, escape_xml, options) + close_tag(key)
    end

    def self_closing_tag(key, attributes)
      "<#{key}#{attribute_string(attributes)}/>"
    end

    def open_tag(key, attributes)
      "<#{key}#{attribute_string(attributes)}>"
    end

    def close_tag(key)
      "</#{key}>"
    end

    def attribute_string(attributes)
      attributes.map do |name, value|
        %( #{name}="#{escape_attribute(value.to_s)}")
      end.join
    end

    def escape_attribute(value)
      value
        .gsub("&", "&amp;")
        .gsub("<", "&lt;")
        .gsub(">", "&gt;")
        .gsub('"', "&quot;")
        .gsub("\n", "&#10;")
        .gsub("\r", "&#13;")
    end

    def attribute_table(hash)
      hash[:attributes!] || hash["attributes!"] || {}
    end

    def positional_for(table, key, options = {})
      table[key] || table[key.to_s] || begin
        converted = XMLKey.create(key, options)
        table[converted] || table[converted.to_sym]
      end || {}
    end

    # Mirrors the legacy positional attribute behavior for repeated elements:
    # Array values are selected by index, while scalars apply to every item.
    def attributes_at(positional_attributes, index)
      positional_attributes.each_with_object({}) do |(key, value), result|
        selected = value.is_a?(::Array) ? value[index] : value
        result[key.to_s] = selected unless selected.nil?
      end
    end

    def special_key?(key)
      SPECIAL_KEYS.include?(key) || %w[attributes! order! @attributes! @order!].include?(key.to_s)
    end

    def ordered_keys(hash)
      order = hash[:order!] || hash["order!"]
      keys = hash.keys.reject { |key| special_key?(key) || Namespace.explicit_attribute?(key) }
      return keys unless order.is_a?(::Array)

      orderable = order.reject { |key| Namespace.explicit_attribute?(key) }
      missing = keys - orderable
      spurious = orderable - keys
      raise ArgumentError, "Missing elements in :order! #{missing.inspect}" unless missing.empty?
      raise ArgumentError, "Spurious elements in :order! #{spurious.inspect}" unless spurious.empty?

      orderable
    end
  end
end
