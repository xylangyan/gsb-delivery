module Ox
  module Relay
    # A published batch. Downstream observes only a complete snapshot: either
    # the state before a ticket or the state after it, never a partial one.
    #
    # +equipment+ is the delta the ticket delivers (changed results only);
    # +state+ is the full current equipment state used to answer queries.
    class Snapshot
      attr_reader :ticket, :revision, :baseline, :equipment, :definitions, :state

      def initialize(ticket:, revision:, baseline:, equipment:, definitions:, state: nil)
        @ticket = ticket
        @revision = revision
        @baseline = baseline
        @equipment = equipment.freeze
        @definitions = definitions.freeze
        @state = (state || equipment).freeze
        @state = @state.values if @state.is_a?(Hash)
        @by_key = {}
        @state.each { |result| @by_key[result.key] = result }
        freeze
      end

      def status
        @state.any? { |result| :conflict == result.status } ? 'conflicts' : 'complete'
      end

      def equipment_by_key
        @by_key
      end

      def equipment_for(id)
        @state.find { |result| result.id == id }
      end

      def complete_equipment
        @state.select(&:complete?)
      end

      def conflicts
        @state.select { |result| :conflict == result.status }
      end

      def to_xml
        DeliveryWriter.new(self).to_xml
      end

      def write(path)
        DeliveryWriter.new(self).write(path)
      end

      # Each delivered equipment can be re-read with Ox on its own.
      def reread
        @equipment.each_with_object({}) do |result, h|
          next if result.removed?

          h[result.id] = self.class.root_element(result.equipment_xml)
        end
      end

      def reread_definitions
        @definitions.each_with_object({}) do |definition, h|
          h[definition.key] = self.class.root_element(definition.node.standalone_xml)
        end
      end

      # Ox.parse returns an Element for a bare element and a Document for one
      # with a prolog. Both are valid re-reads of a delivered item.
      def self.root_element(xml)
        parsed = Ox.parse(xml)
        parsed.is_a?(Ox::Document) ? parsed.root : parsed
      end
    end
  end
end
