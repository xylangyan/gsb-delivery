module Ox
  module Relay
    # Serializes a batch snapshot. Every equipment, ref, and definition keeps
    # its source file, version, and starting line, and each equipment element
    # is embedded as standalone XML that Ox can parse again on its own.
    class DeliveryWriter
      HEADER = %(<?xml version="1.0" encoding="UTF-8"?>)

      def initialize(snapshot)
        @snapshot = snapshot
      end

      def to_xml
        out = [HEADER]
        out << %(<delivery xmlns:r="urn:ox:relay" r:ticket="#{esc(@snapshot.ticket)}" r:revision="#{@snapshot.revision}" r:status="#{@snapshot.status}">)
        out << %(  <r:generated from="#{esc(@snapshot.baseline || '')}" to="#{esc(@snapshot.ticket)}"/>)
        @snapshot.equipment.each { |result| out.concat(equipment_xml(result)) }
        out << '  <r:definitions>'
        @snapshot.definitions.each { |definition| out << definition_xml(definition) }
        out << '  </r:definitions>'
        out << '</delivery>'
        out.join("\n") << "\n"
      end

      def write(path)
        File.write(path, to_xml)
        path
      end

      private

      def equipment_xml(result)
        if result.removed?
          return [
            %(  <r:equipment id="#{esc(result.id)}" area="#{esc(result.area)}" r:status="removed" r:withdrawn="true">),
            %(    <r:source file="#{esc(result.source['source'])}" version="#{result.source['version']}" line="#{result.source['line']}" text="#{esc(result.source['text'])}"/>),
            '  </r:equipment>'
          ]
        end

        lines = []
        attrs = %(id="#{esc(result.id)}" area="#{esc(result.area)}" r:status="#{result.status}")
        lines << %(  <r:equipment #{attrs}>)
        lines << %(    <r:source file="#{esc(result.source['source'])}" version="#{result.source['version']}" line="#{result.source['line']}" text="#{esc(result.source['text'])}"/>)
        result.ref_states.each { |state| lines << ref_xml(state, result) }
        result.delivered_definitions.each do |definition|
          lines << %(    <r:uses uri="#{esc(definition.uri)}" doc="#{esc(definition.doc_id)}" id="#{esc(definition.id)}" version="#{definition.version}" file="#{esc(definition.evidence['source'])}" line="#{definition.line}"/>)
        end
        lines << %(    <r:item>#{esc(result.equipment_xml)}</r:item>)
        lines << '  </r:equipment>'
        lines
      end

      def ref_xml(state, result)
        ref = state.ref
        ev = ref.evidence
        attrs = %(uri="#{esc(ref.uri)}" doc="#{esc(ref.target_doc)}" id="#{esc(ref.id)}" status="#{state.status}")
        attrs << %( from="#{esc(ref.owner.key.join('|'))}") if ref.owner
        attrs << %( reason="#{esc(state.reason)}") if state.reason
        attrs << %( file="#{esc(ev['source'])}" version="#{ev['version']}" line="#{ev['line']}")
        if state.definition
          defn = state.definition
          dev = defn.evidence
          attrs << %( target-version="#{defn.version}" target-file="#{esc(dev['source'])}" target-line="#{dev['line']}")
        end
        inner = state.candidates.map { |candidate| candidate_xml(candidate) }
        if inner.empty?
          %(    <r:ref #{attrs}/>)
        else
          %(    <r:ref #{attrs}>#{inner.join}</r:ref>)
        end
      end

      def candidate_xml(candidate)
        ev = candidate.evidence
        %(<r:candidate uri="#{esc(candidate.uri)}" doc="#{esc(candidate.doc_id)}" id="#{esc(candidate.id)}" value="#{esc(candidate.value)}" file="#{esc(ev['source'])}" version="#{ev['version']}" line="#{ev['line']}"/>)
      end

      def definition_xml(definition)
        ev = definition.evidence
        attrs = %(uri="#{esc(definition.uri)}" doc="#{esc(definition.doc_id)}" id="#{esc(definition.id)}" version="#{definition.version}" file="#{esc(ev['source'])}" line="#{ev['line']}")
        lines = []
        lines << %(    <r:def #{attrs} value="#{esc(definition.value)}">)
        lines << %(      <r:source line="#{ev['line']}" text="#{esc(ev['text'])}"/>)
        definition.refs.each { |ref| lines << '      ' + nested_ref_xml(ref) }
        lines << %(      <r:item>#{esc(definition.node.standalone_xml)}</r:item>)
        lines << '    </r:def>'
        lines.join("\n")
      end

      # A ref found inside a definition. The +from+ attribute ties it back to
      # the definition so every link in a cycle can be checked separately.
      def nested_ref_xml(ref)
        ev = ref.evidence
        attrs = %(uri="#{esc(ref.uri)}" doc="#{esc(ref.target_doc)}" id="#{esc(ref.id)}" from="#{esc(ref.owner.key.join('|'))}" file="#{esc(ev['source'])}" version="#{ev['version']}" line="#{ev['line']}")
        %(<r:ref #{attrs}/>)
      end

      def esc(value)
        value.to_s
             .gsub('&', '&amp;')
             .gsub('<', '&lt;')
             .gsub('>', '&gt;')
             .gsub('"', '&quot;')
             .gsub("'", '&apos;')
      end
    end
  end
end
