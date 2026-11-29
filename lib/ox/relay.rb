module Ox
  # Relay extracts equipment from a supplier XML feed and hands each piece of
  # equipment to downstream together with the calibration definitions it
  # actually uses.
  # == Collection
  #
  # Equipment is collected from the fixed location +/feed/area/equipment+. The
  # elements on that path are not namespaced in this format. The roster is read
  # forward-only, once; Ox's SAX parser walks the stream and Relay keeps the
  # element tree, its line, and the namespace bindings in scope for every
  # node. A namespace prefix is resolved by the document that declares it, so
  # two areas may bind the same prefix to different URIs.
  #
  # == Follow rules
  #
  # Each area has its own permission: the namespace URIs it may follow and the
  # document ids it may follow. A +ref+ is followed by its actual namespace
  # URI, +doc+ and +id+; it looks for a +def+ with the same URI and id in the
  # target document. A ref whose permission is denied keeps its original
  # meaning and the equipment is delivered as an original only.
  #
  # == Delivery
  #
  # Every equipment element is delivered as standalone XML that Ox can parse
  # again on its own, with the namespace bindings it needs. Each equipment,
  # ref, and definition records its source file, version, and starting line.
  # A definition is delivered once per delivery even when several equipment
  # reach it.
  #
  # When a ref has no definition, or several, the delivery lists that ref and
  # the candidate evidence, withholds the calibration set as a whole, and still
  # delivers the equipment original.
  #
  # == Corrections
  #
  # A ticket replaces whole documents as one unit. All replacements are parsed
  # and version-checked before any published state changes, and the batch's
  # equipment results are swapped in at the end, so downstream sees the state
  # before or after a ticket, never a partial one. A version lower than or
  # equal to the current one changes nothing.
  #
  # A correction never re-reads an old original and never re-walks every
  # equipment. The changed definitions are located from the new versions, a
  # reverse index marks the equipment that reached them (including refs that
  # were previously blocked), and only those are re-expanded. Equipment that
  # share a definition graph reuse one expansion under the same permission,
  # and unchanged equipment are not re-published.
  #
  # == Example
  #
  #   engine = Ox::Relay::Engine.new(permissions: {
  #     'east' => { uris: %w[urn:cal urn:unit], docs: %w[chain route units] },
  #     'west' => { uris: [], docs: [] }
  #   })
  #   snapshot = engine.collect(ticket: 'T1', documents: [
  #     { doc_id: 'roster', version: 1, xml: roster_xml },
  #     { doc_id: 'chain', version: 1, xml: chain_xml },
  #     { doc_id: 'units', version: 1, xml: units_xml }
  #   ])
  #   snapshot.write('delivery.xml')
  #
  #   next_snapshot = engine.correct(ticket: 'T2', documents: [
  #     { doc_id: 'units', version: 2, xml: units_v2_xml }
  #   ])
  #   next_snapshot.equipment.map(&:id) # only the equipment that changed
  module Relay
    VERSION = '1.0.0'

    # Read a roster string or IO as a Document. The stream is consumed once;
    # the Document keeps the parsed tree and the original lines for evidence.
    def self.load(source, doc_id: 'roster', version: 1, source_name: nil)
      xml = source.respond_to?(:read) ? source.read : source.to_s
      Document.new(doc_id: doc_id, version: version, source_name: source_name, xml: xml)
    end
  end
end

require 'ox/relay/scan'
require 'ox/relay/permission'
require 'ox/relay/document'
require 'ox/relay/store'
require 'ox/relay/graph'
require 'ox/relay/delivery_writer'
require 'ox/relay/snapshot'
require 'ox/relay/engine'
