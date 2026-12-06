require_relative 'spec_helper'

describe RDF::List::Reconciler do
  let(:east_graph)   { RDF::URI('http://example.org/graphs/east') }
  let(:middle_graph) { RDF::URI('http://example.org/graphs/middle') }
  let(:west_graph)   { RDF::URI('http://example.org/graphs/west') }

  # One actual shared tail node, used in all three graphs.
  let(:tail) { RDF::Node.new('t') }

  let(:repo) { RDF::Repository.new }
  let(:roots) do
    {
      east_graph => RDF::Node.new('east-root'),
      middle_graph => RDF::Node.new('middle-root'),
      west_graph => RDF::Node.new('west-root'),
    }
  end

  before do
    roots.each do |graph, root|
      label = graph.to_s.split('/').last
      repo << [root, RDF.first, "#{label}-1", graph]
      repo << [root, RDF.rest, tail, graph]
      repo << [tail, RDF.first, '原件', graph]
      repo << [tail, RDF.rest, RDF.nil, graph]
    end
  end

  def merged(repository, graphs)
    graph = RDF::Graph.new
    repository.each_statement do |statement|
      graph << [statement.subject, statement.predicate, statement.object] if graphs.include?(statement.graph_name)
    end
    graph
  end

  def apply_orders(repository, reconciler)
    result = RDF::Repository.new
    repository.each_statement {|statement| result << statement}
    reconciler.change_orders.each {|order| order.changeset.apply(result)}
    result
  end

  context 'the three handover graphs' do
    let(:reconciler) { described_class.new(repo, roots: roots) }

    it 'reads each graph alone before reconciliation' do
      [east_graph, middle_graph, west_graph].each do |graph|
        list = RDF::List.new(subject: roots[graph], graph: merged(repo, [graph]))
        expect(list.to_a.map(&:to_s)).to eq %W[#{graph.to_s.split('/').last}-1 原件]
        expect(list).to be_valid
      end
    end

    it 'fails every merge before reconciliation' do
      [[east_graph, middle_graph], [middle_graph, west_graph], [east_graph, west_graph]].each do |graphs|
        graph = merged(repo, graphs)
        graphs.each do |name|
          expect(RDF::List.new(subject: roots[name], graph: graph)).not_to be_valid
        end
      end
    end

    it 'adds exactly one node for east+middle and leaves east on the signed t' do
      reconciler.pin(tail, east_graph)
      reconciler.receive!([east_graph, middle_graph])

      expect(reconciler.added_nodes).to eq 1
      expect(reconciler.replacement_for(tail, east_graph)).to be_nil
      replacement = reconciler.replacement_for(tail, middle_graph)
      expect(replacement).to be_a(RDF::Node)

      result = apply_orders(repo, reconciler)
      [east_graph, middle_graph].each do |graph|
        list = RDF::List.new(subject: roots[graph], graph: merged(result, [east_graph, middle_graph]))
        expect(list.to_a.map(&:to_s)).to eq %W[#{graph.to_s.split('/').last}-1 原件]
        expect(list).to be_valid
      end
    end

    it 'adds no further node for middle+west after east+middle' do
      reconciler.pin(tail, east_graph)
      reconciler.receive!([east_graph, middle_graph])
      reconciler.receive!([middle_graph, west_graph])

      expect(reconciler.added_nodes).to eq 1

      result = apply_orders(repo, reconciler)
      [middle_graph, west_graph].each do |graph|
        list = RDF::List.new(subject: roots[graph], graph: merged(result, [middle_graph, west_graph]))
        expect(list.to_a.map(&:to_s)).to eq %W[#{graph.to_s.split('/').last}-1 原件]
        expect(list).to be_valid
      end
    end

    it 'adds one more node when east+west is also required' do
      reconciler.pin(tail, east_graph)
      reconciler.receive!([east_graph, middle_graph])
      reconciler.receive!([middle_graph, west_graph])
      reconciler.receive!([east_graph, west_graph])

      expect(reconciler.added_nodes).to eq 2

      result = apply_orders(repo, reconciler)
      [[east_graph, middle_graph], [middle_graph, west_graph], [east_graph, west_graph]].each do |graphs|
        graphs.each do |graph|
          list = RDF::List.new(subject: roots[graph], graph: merged(result, graphs))
          expect(list.to_a.map(&:to_s)).to eq %W[#{graph.to_s.split('/').last}-1 原件]
          expect(list).to be_valid
        end
      end
    end

    it 'refuses east+west when west is also signed to t' do
      reconciler.pin(tail, east_graph)
      reconciler.pin(tail, west_graph)
      reconciler.receive([east_graph, west_graph])

      expect(reconciler).not_to be_compatible
      expect(reconciler.added_nodes).to eq 0
      conflict = reconciler.conflicts.first
      expect(conflict.message).to match(/signed occurrence/)
      expect(conflict.pinned.map(&:to_s)).to include(east_graph.to_s, west_graph.to_s)
    end
  end

  context 'a late collision in a long list' do
    let(:east_graph)   { RDF::URI('http://example.org/graphs/east') }
    let(:middle_graph) { RDF::URI('http://example.org/graphs/middle') }
    let(:tail) { RDF::Node.new('shared-tail') }

    before do
      repo.clear
      roots.clear
      roots[east_graph] = RDF::Node.new('east-root')
      roots[middle_graph] = RDF::Node.new('middle-root')

      roots.each do |graph, root|
        prefix = graph.to_s.split('/').last
        previous = root
        (1..5).each do |index|
          cell = RDF::Node.new("#{prefix}-#{index}")
          repo << [previous, RDF.first, "#{prefix}-#{index}", graph]
          repo << [previous, RDF.rest, cell, graph]
          previous = cell
        end
        repo << [previous, RDF.first, "#{prefix}-6", graph]
        repo << [previous, RDF.rest, tail, graph]
        repo << [tail, RDF.first, '原件', graph]
        repo << [tail, RDF.rest, RDF.nil, graph]
      end
    end

    it 'rewires the preceding rdf:rest, not only the tail value' do
      reconciler = described_class.new(repo, roots: roots)
      reconciler.pin(tail, east_graph)
      reconciler.receive!([east_graph, middle_graph])

      order = reconciler.change_orders.first
      expect(order.references.length).to eq 1
      reference = order.references.first
      expect(reference.predicate).to eq RDF.rest
      expect(reference.subject).to be_a(RDF::Node)
      expect(reference.object.eql?(tail)).to be true
      expect(order.inserted).to include(
        RDF::Statement(reference.subject, RDF.rest, order.replacements.first)
      )
      expect(reconciler.added_nodes).to eq 1
    end

    it 'splits a shared cell whose rdf:rest successor differs' do
      middle_successor = RDF::Node.new('middle-successor')
      repo.delete(repo.query({subject: tail, predicate: RDF.rest, graph_name: middle_graph}).first)
      repo << [tail, RDF.rest, middle_successor, middle_graph]
      repo << [middle_successor, RDF.first, 'middle-7', middle_graph]
      repo << [middle_successor, RDF.rest, RDF.nil, middle_graph]

      reconciler = described_class.new(repo, roots: roots)
      reconciler.pin(tail, east_graph)
      reconciler.receive!([east_graph, middle_graph])

      expect(reconciler.added_nodes).to eq 1
      order = reconciler.change_orders.first
      expect(order.sources.map(&:to_s)).to eq ['_:shared-tail']
      # Only the graph that moved needs a rewire; the pinned graph keeps its
      # original preceding cell -> shared-tail reference.
      expect(order.references.length).to eq 1

      result = apply_orders(repo, reconciler)
      [[east_graph, 7], [middle_graph, 8]].each do |graph, length|
        list = RDF::List.new(subject: roots[graph], graph: merged(result, [east_graph, middle_graph]))
        expect(list).to be_valid
        expect(list.to_a.length).to eq length
      end
    end

    it 'does not merge merely because rdf:first values are equal' do
      # Both lists end in the same actual node and both have value '原件',
      # but a different rdf:rest successor still distinguishes the cells.
      other = RDF::Node.new('other')
      old_rest = repo.query({subject: tail, predicate: RDF.rest, graph_name: middle_graph}).first
      repo.delete(old_rest)
      repo << [tail, RDF.rest, other, middle_graph]
      repo << [other, RDF.first, '原件', middle_graph]
      repo << [other, RDF.rest, RDF.nil, middle_graph]

      reconciler = described_class.new(repo, roots: roots)
      reconciler.pin(tail, east_graph)
      reconciler.receive!([east_graph, middle_graph])

      result = apply_orders(repo, reconciler)
      [east_graph, middle_graph].each do |graph|
        list = RDF::List.new(subject: roots[graph], graph: merged(result, [east_graph, middle_graph]))
        expect(list).to be_valid
        # east has six cells plus the original tail; middle has six cells plus
        # the copied tail and one more cell before nil.
        expected = graph == east_graph ? 7 : 8
        expect(list.to_a.length).to eq expected
      end
    end
  end

  it 'does not merge distinct blank nodes that merely share a label in one serialization' do
    # Equality of rdf:first alone must never cause two occurrences to merge.
    # Build two graphs with visually equal tails that are distinct nodes.
    repo.clear
    east = east_graph
    middle = middle_graph
    roots.clear
    roots[east] = RDF::Node.new('east-root')
    roots[middle] = RDF::Node.new('middle-root')
    tails = {east => RDF::Node.new('east-tail'), middle => RDF::Node.new('middle-tail')}
    roots.each do |graph, root|
      label = graph.to_s.split('/').last
      repo << [root, RDF.first, "#{label}-1", graph]
      repo << [root, RDF.rest, tails[graph], graph]
      repo << [tails[graph], RDF.first, '原件', graph]
      repo << [tails[graph], RDF.rest, RDF.nil, graph]
    end

    reconciler = described_class.new(repo, roots: roots)
    reconciler.receive!([east, middle])
    expect(reconciler.added_nodes).to eq 0

    result = apply_orders(repo, reconciler)
    [east, middle].each do |graph|
      list = RDF::List.new(subject: roots[graph], graph: merged(result, [east, middle]))
      expect(list).to be_valid
    end
  end

  it 'preserves root numbering in the catalog' do
    reconciler = described_class.new(repo, roots: roots)
    reconciler.pin(tail, east_graph)
    reconciler.receive!([east_graph, middle_graph])
    reconciler.receive!([middle_graph, west_graph])
    reconciler.receive!([east_graph, west_graph])

    catalog = reconciler.catalog
    roots.each do |graph, root|
      expect(catalog.each_statement.map(&:subject)).to include(root)
    end
    expect(reconciler.provenance.map {|row| row[:root_original]}).to match_array(roots.values.map(&:to_s))
  end
end
