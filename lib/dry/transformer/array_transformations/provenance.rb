# frozen_string_literal: true

module Dry
  module Transformer
    module ArrayTransformations
      # Lossless grouping and ungrouping with provenance information.
      #
      # This is the implementation behind the optional provenance mode of
      # {ArrayTransformations.group} and {ArrayTransformations.ungroup}. A
      # grouped page keeps every source order separate, keeps a header value
      # apart from detail rows, and records whether the detail key was empty or
      # absent.
      #
      # @api private
      module Provenance
        # Raised when an unattributable adjustment is configured to fail
        class UnmatchedAdjustmentError < StandardError
          attr_reader :adjustment

          def initialize(adjustment)
            @adjustment = adjustment
            super("Adjustment cannot be attributed to an order: #{adjustment.inspect}")
          end
        end

        DEFAULT_HEADER_KEY = :header
        DEFAULT_ORDERS_KEY = :orders
        DEFAULT_ORDER_KEY = :order
        DEFAULT_FIELDS_KEY = :fields
        DEFAULT_ADJUSTMENTS_KEY = :adjustments
        DEFAULT_REVIEW_KEY = :needs_review

        # Keys that identify a correction rather than its replacement values.
        META_KEYS = %i[
          kind type target
          order order_id order_no order_number id
          index position detail_index
          line row detail_line line_no
          changes values data patch update
          header details needs_review
        ].freeze

        class << self
          # Any non-empty option hash enables provenance mode. This keeps the
          # original three-argument call completely unchanged.
          #
          # @api private
          def enabled?(options, page = nil)
            normalized = normalize(options)
            return false if normalized[:provenance] == false
            return true unless normalized.empty?

            summary?(page)
          end

          # @api private
          def normalize(options)
            options =
              case options
              when nil, false then {}
              when true then {provenance: true}
              when Array then {adjustments: options}
              when Hash then options
              else
                raise ArgumentError,
                      "options must be a Hash, Array or true, got #{options.inspect}"
              end

            normalized = options.each_with_object({}) do |(key, value), result|
              result[key.to_sym] = value
            end

            provenance = normalized[:provenance]
            if provenance.is_a?(Hash)
              provenance.each { |key, value| normalized[key.to_sym] = value }
              normalized[:provenance] = true
            end

            # `header: true` is convenient for callers that only want the
            # default header container; `header: :common` also names it.
            header = normalized[:header]
            if header.is_a?(String) || header.is_a?(Symbol)
              normalized[:header_key] ||= header
            end

            orders = normalized[:orders]
            if orders.is_a?(String) || orders.is_a?(Symbol)
              normalized[:orders_key] ||= orders
            end

            normalized
          end

          # A page produced by provenance grouping is recognizable without
          # repeating the original options.
          #
          # @api private
          def summary?(page)
            return false unless page.respond_to?(:key?)
            return false if fetch?(page, :details)

            orders = fetch(page, DEFAULT_ORDERS_KEY)
            return false unless orders.is_a?(Array) && !orders.empty?
            return false unless orders.all? do |order|
              order.respond_to?(:key?) && fetch?(order, DEFAULT_ORDER_KEY)
            end

            orders.any? do |order|
              fetch?(order, DEFAULT_HEADER_KEY) ||
                fetch?(order, :details) ||
                fetch?(order, DEFAULT_FIELDS_KEY)
            end
          end

          # @api private
          def group(array, key, keys, options = {})
            settings = Settings.new(options)
            grouped = {}
            order_ids = Hash.new(0)

            Array(array).each do |raw|
              source = Hash[raw].dup
              header = take_header(source, keys, settings)
              details_present = key?(source, key)
              details = details_present ? deep_dup(delete(source, key)) : nil
              order_id = take_order_id(source, settings)
              order_id_given = !order_id.nil?
              identity, fields = split_identity(source, settings)

              grouped[identity] ||= []
              order_ids[identity] += 1
              order_id ||= order_ids[identity]

              entry = {settings.order_key => order_id}
              entry[settings.header_key] = header unless header.empty?
              entry[key] = details if details_present
              # A source-supplied identifier is a real column and must come
              # back on ungroup. A generated one is bookkeeping only.
              fields = {settings.order_key => order_id}.merge(fields) if order_id_given
              entry[settings.fields_key] = fields unless fields.empty?

              grouped[identity] << entry
            end

            grouped.map do |identity, orders|
              identity.merge(settings.orders_key => orders)
            end
          end

          # @api private
          def ungroup(array, key, keys, options = {})
            settings = Settings.new(options)

            Array(array).flat_map do |raw|
              ungroup_page(Hash[raw], key, keys, settings)
            end
          end

          # @api private
          def deep_dup(value)
            case value
            when Hash
              value.each_with_object({}) do |(name, item), copy|
                copy[name] = deep_dup(item)
              end
            when Array
              value.map { |item| deep_dup(item) }
            else
              value
            end
          end

          private

          def split_identity(source, settings)
            names = settings.group_by
            return [source, {}] if names.nil?

            identity = {}
            fields = {}

            source.each do |name, value|
              target = names.include?(name) ? identity : fields
              target[name] = value
            end

            [identity, fields]
          end

          def take_header(source, keys, settings)
            header = fetch(source, settings.header_key)
            header = {} unless header.is_a?(Hash)
            delete(source, settings.header_key)

            Array(keys).each do |name|
              key = actual_key(source, name)
              header[name] = deep_dup(source.delete(key)) if key
            end

            header
          end

          def take_order_id(source, settings)
            name = settings.order_key
            key = actual_key(source, name)
            return source.delete(key) if key

            # An order may already carry its identifier inside the header.
            header = fetch(source, settings.header_key)
            if header.respond_to?(:key?) && fetch?(header, name)
              return delete(header, name)
            end

            nil
          end

          def ungroup_page(page, key, keys, settings)
            orders = fetch(page, settings.orders_key)
            root = page.reject do |name, _|
              same_key?(name, settings.orders_key) ||
                same_key?(name, settings.adjustments_key)
            end

            return [restore_order(root, key, settings)] if orders.nil?
            return [review_marker(root, orders, settings)] unless orders.is_a?(Array)

            orders = deep_dup(orders)
            pending = apply_adjustments(
              orders,
              collect_adjustments(page, settings),
              key,
              keys,
              settings,
              root
            )

            restored = orders.map do |order|
              source = root.merge(order)
              order_pending = delete(source, settings.review_key)
              if order_pending
                pending << {
                  settings.order_key => fetch(order, settings.order_key),
                  :unapplied => order_pending
                }
              end
              restore_order(source, key, settings)
            end

            restored << review_marker(root, pending, settings) unless pending.empty?
            restored
          end

          def collect_adjustments(page, settings)
            from_options = settings.adjustments
            from_page = fetch(page, settings.adjustments_key)

            [
              *array_of_adjustments(from_options),
              *array_of_adjustments(from_page)
            ]
          end

          def array_of_adjustments(value)
            return [] if value.nil?
            return value if value.is_a?(Array)

            [value]
          end

          def restore_order(order, key, settings)
            order = Hash[order].dup
            fields = delete(order, settings.fields_key)
            delete(order, settings.order_key)
            header = delete(order, settings.header_key)
            details_present = key?(order, key)
            details = delete(order, key)

            order = fields.merge(order) if fields.is_a?(Hash)
            order = order.merge(header) if header.is_a?(Hash)
            order[key] = details if details_present
            order
          end

          def apply_adjustments(orders, adjustments, key, keys, settings, root)
            adjustments.each_with_object([]) do |raw, pending|
              adjustment = normalize_adjustment(raw)
              order = find_order(orders, adjustment[:order], root, settings)

              if order.nil?
                pending << raw
                next
              end

              kind = adjustment_kind(adjustment, key, keys, settings)
              applied = apply_adjustment(order, kind, adjustment, key, settings)
              pending << raw unless applied
            end
          end

          def normalize_adjustment(raw)
            adjustment = raw.respond_to?(:to_hash) ? Hash[raw] : {}
            changes = adjustment_changes(adjustment)

            unless changes.is_a?(Hash)
              changes = adjustment.reject do |name, _|
                META_KEYS.include?(name.to_sym)
              end
            end

            {
              order: adjustment_order(adjustment),
              index: adjustment_index(adjustment),
              line: adjustment_line(adjustment),
              kind: adjustment_kind_name(adjustment),
              changes: changes,
              header: fetch(adjustment, :header)
            }
          end

          def adjustment_changes(adjustment)
            %i[changes values data patch update].each do |name|
              return fetch(adjustment, name) if fetch?(adjustment, name)
            end
            nil
          end

          def adjustment_order(adjustment)
            %i[order order_id order_no order_number id].each do |name|
              return fetch(adjustment, name) if fetch?(adjustment, name)
            end
            nil
          end

          def adjustment_index(adjustment)
            %i[index position detail_index].each do |name|
              return fetch(adjustment, name) if fetch?(adjustment, name)
            end
            nil
          end

          def adjustment_line(adjustment)
            %i[line row detail_line line_no].each do |name|
              return fetch(adjustment, name) if fetch?(adjustment, name)
            end
            nil
          end

          def adjustment_kind_name(adjustment)
            %i[kind type target].each do |name|
              return fetch(adjustment, name) if fetch?(adjustment, name)
            end
            nil
          end

          def find_order(orders, reference, root, settings)
            return nil if reference.nil?

            if reference.respond_to?(:to_hash) && !reference.is_a?(Integer)
              criteria = Hash[reference]
              return orders.find do |order|
                criteria.all? do |name, value|
                  order_value(order, name, root, settings) == value
                end
              end
            end

            found = orders.find do |order|
              order_value(order, settings.order_key, root, settings) == reference
            end
            return found if found
            return nil unless reference.is_a?(Integer)

            # A zero-based position is also accepted for callers that build
            # corrections from an array index rather than from the page.
            position = reference
            position = reference - 1 if position >= 1 && position <= orders.length
            return nil if position.negative? || position >= orders.length

            orders[position]
          end

          def order_value(order, name, root, settings)
            return order[name] if order.key?(name)

            fields = fetch(order, settings.fields_key)
            if fields.respond_to?(:key?) && fetch?(fields, name)
              return fetch(fields, name)
            end

            fetch(root, name)
          end

          def adjustment_kind(adjustment, key, keys, settings)
            kind = adjustment[:kind]
            return kind.to_s if kind.is_a?(String)
            return kind if kind.is_a?(Symbol)

            return :header if adjustment[:header].is_a?(Hash)

            if adjustment[:line].is_a?(Integer) || adjustment[:index].is_a?(Integer)
              return :detail
            end

            changes = adjustment[:changes]
            if changes.is_a?(Hash)
              return :header if changes.key?(settings.header_key)
              return :detail if changes.key?(key)
              return :header unless (changes.keys & Array(keys)).empty?
            end

            :header
          end

          def apply_adjustment(order, kind, adjustment, key, settings)
            case kind.to_s
            when "detail", "line", "row", "item"
              apply_detail_adjustment(order, adjustment, key, settings)
            when "header", "head", "common", "shared"
              apply_header_adjustment(order, adjustment, settings)
            when "order", "fields", "field"
              apply_order_adjustment(order, adjustment, settings)
            else
              false
            end
          end

          def apply_detail_adjustment(order, adjustment, key, settings)
            list = fetch(order, key)
            return false unless list.is_a?(Array)

            position =
              if adjustment[:index].is_a?(Integer)
                adjustment[:index]
              elsif adjustment[:line].is_a?(Integer)
                adjustment[:line] - settings.line_base
              else
                return false
              end

            return false if position.negative? || position >= list.length
            return false unless list[position].is_a?(Hash)
            return false unless adjustment[:changes].is_a?(Hash)

            list[position] = list[position].merge(adjustment[:changes])
            true
          end

          def apply_header_adjustment(order, adjustment, settings)
            changes = adjustment[:changes]
            if (!changes.is_a?(Hash) || changes.empty?) &&
                adjustment[:header].is_a?(Hash)
              changes = adjustment[:header]
            end
            return false unless changes.is_a?(Hash)

            header = fetch(order, settings.header_key)
            header = {} unless header.is_a?(Hash)
            order[settings.header_key] = header.merge(changes)
            true
          end

          def apply_order_adjustment(order, adjustment, settings)
            changes = adjustment[:changes]
            return false unless changes.is_a?(Hash)

            fields = fetch(order, settings.fields_key)
            fields = {} unless fields.is_a?(Hash)
            order[settings.fields_key] = fields.merge(changes)
            true
          end

          def review_marker(root, pending, settings)
            case settings.on_unmatched
            when :raise
              raise UnmatchedAdjustmentError, pending.first
            when :ignore
              root
            else
              root.merge(settings.review_key => deep_dup(pending))
            end
          end

          def fetch(hash, name)
            key = actual_key(hash, name)
            hash[key] if key
          end

          def fetch?(hash, name)
            !actual_key(hash, name).nil?
          end

          def key?(hash, name)
            fetch?(hash, name)
          end

          def delete(hash, name)
            key = actual_key(hash, name)
            hash.delete(key) if key
          end

          def same_key?(left, right)
            left.to_s == right.to_s
          end

          def actual_key(hash, name)
            return name if hash.key?(name)

            alternative = name.is_a?(Symbol) ? name.to_s : name.to_sym
            alternative if hash.key?(alternative)
          end
        end

        # Normalized provenance options.
        #
        # @api private
        class Settings
          attr_reader :header_key, :orders_key, :order_key, :fields_key,
                      :adjustments_key, :review_key, :group_by, :on_unmatched,
                      :line_base, :adjustments

          def initialize(options)
            options = Provenance.normalize(options)
            @header_key = options.fetch(:header_key, DEFAULT_HEADER_KEY)
            @orders_key = options.fetch(:orders_key, DEFAULT_ORDERS_KEY)
            @order_key = options.fetch(:order_key, DEFAULT_ORDER_KEY)
            @fields_key = options.fetch(:fields_key, DEFAULT_FIELDS_KEY)
            @adjustments_key =
              options.fetch(:adjustments_key, DEFAULT_ADJUSTMENTS_KEY)
            @review_key = options.fetch(:review_key, DEFAULT_REVIEW_KEY)
            @line_base = options.fetch(:line_base, 1)
            @on_unmatched = options.fetch(:on_unmatched, :mark).to_sym
            @group_by = options[:group_by]
            @group_by = Array(@group_by) if @group_by
            @adjustments = options[:adjustments] || options[:corrections]
          end
        end
      end
    end
  end
end
