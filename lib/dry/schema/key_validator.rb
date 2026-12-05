# frozen_string_literal: true

require "dry/initializer"
require "dry/schema/constants"

module Dry
  module Schema
    # @api private
    class KeyValidator
      extend ::Dry::Initializer

      # @api private
      option :key_map

      # @api private
      def call(result)
        input = result.to_h

        validate_hash(input, key_map, EMPTY_ARRAY.dup, input, result) if input.is_a?(::Hash)

        result
      end

      private

      # @api private
      def validate_hash(hash, current_key_map, path, input, result)
        hash.each do |key, value|
          declared_key = find_key(current_key_map, key)

          if declared_key
            validate_value(declared_key, value, path + [path_key(key)], input, result)
          else
            result.add_error([:unexpected_key, [path + [path_key(key)], input]])
          end
        end
      end

      # @api private
      def validate_value(declared_key, value, path, input, result)
        case declared_key
        when Key::Hash
          validate_hash(value, declared_key.members, path, input, result) if value.is_a?(::Hash)
        when Key::Array
          validate_array(value, declared_key.member, path, input, result) if value.is_a?(::Array)
        else
          validate_actual_shape(value, path, input, result)
        end
      end

      # An unconstrained key may still hold a hash or an array. Compare the
      # keys that actually exist underneath it, without assuming any declared
      # deeper shape.
      #
      # @api private
      def validate_actual_shape(value, path, input, result)
        case value
        when ::Hash, ::Array
          add_unexpected_paths(value, path, input, result)
        end
      end

      # @api private
      def add_unexpected_paths(container, path, input, result)
        nested_key_paths(container).each do |relative_path|
          next if relative_path.empty?

          result.add_error([:unexpected_key, [path + relative_path, input]])
        end
      end

      # Return paths to keys that actually exist in the container. Empty
      # containers are reported as the terminal path; scalar array members do
      # not introduce key paths.
      #
      # @api private
      def nested_key_paths(value)
        case value
        when ::Hash
          value.empty? ? [EMPTY_ARRAY] : descend_paths(value)
        when ::Array
          paths = descend_paths(value)
          paths.empty? ? [EMPTY_ARRAY] : paths
        else
          [EMPTY_ARRAY]
        end
      end

      # @api private
      def descend_paths(container)
        case container
        when ::Hash
          container.flat_map { |key, value|
            nested_key_paths(value).map { |path| [path_key(key), *path] }
          }
        when ::Array
          container.each_with_index.flat_map { |element, index|
            next EMPTY_ARRAY unless element.is_a?(::Hash) || element.is_a?(::Array)

            descend_paths(element).map { |path| [index, *path] }
          }
        else
          EMPTY_ARRAY
        end
      end

      # @api private
      def validate_array(array, member_key_map, path, input, result)
        array.each_with_index do |element, index|
          case element
          when ::Hash
            validate_hash(element, member_key_map, path + [index], input, result)
          when ::Array
            validate_array(element, member_key_map, path + [index], input, result)
          end
        end
      end

      # @api private
      def find_key(current_key_map, key)
        name = key.to_s

        current_key_map.find { |declared_key| declared_key.name.to_s == name }
      end

      # @api private
      def path_key(key)
        key.is_a?(::Symbol) ? key : key.to_s.to_sym
      end
    end
  end
end
