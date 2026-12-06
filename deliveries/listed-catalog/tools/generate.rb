#!/usr/bin/env ruby
# coding: utf-8
#
# Builds the handover artifacts for the named-graph RDF list catalog.
#
# Stage 1 is the original three-graph dataset.  Stage 2a applies the change
# order needed for east+middle.  Stage 2b adds the change order needed for
# middle+west (none).  Stage 2c adds the change order needed for east+west.
# Every stage keeps the original graph names, roots, and element order.
#
# Run with `bundle exec ruby deliveries/listed-catalog/tools/generate.rb`.

require 'rdf'
require 'rdf/nquads'
require 'fileutils'
require 'json'

ROOT_DIR = File.expand_path('../..', __FILE__)
DATA_DIR = File.join(ROOT_DIR, 'data')
PROV_DIR = File.join(ROOT_DIR, 'provenance')

GRAPHS = {
  'east'   => RDF::URI('http://example.org/graphs/east'),
  'middle' => RDF::URI('http://example.org/graphs/middle'),
  'west'   => RDF::URI('http://example.org/graphs/west'),
}.freeze

ROOTS = {
  'east'   => RDF::Node.new('east-root'),
  'middle' => RDF::Node.new('middle-root'),
  'west'   => RDF::Node.new('west-root'),
}.freeze

# One actual shared tail node.  All three graphs deliberately point at it.
TAIL = RDF::Node.new('t')

ELEMENTS = {
  'east'   => ['east-1', '原件'],
  'middle' => ['middle-1', '原件'],
  'west'   => ['west-1', '原件'],
}.freeze

VIEWS = {
  'alone'         => [%w[east], %w[middle], %w[west]],
  'east+middle'   => [%w[east middle]],
  'middle+west'   => [%w[middle west]],
  'east+west'     => [%w[east west]],
}.freeze

def q(subject, predicate, object, graph)
  RDF::Statement.new(subject, predicate, object, graph_name: graph)
end

def original_repository
  repo = RDF::Repository.new
  %w[east middle west].each do |name|
    graph = GRAPHS[name]
    root = ROOTS[name]
    repo << q(root, RDF.first, RDF::Literal(ELEMENTS[name][0]), graph)
    repo << q(root, RDF.rest, TAIL, graph)
    repo << q(TAIL, RDF.first, RDF::Literal(ELEMENTS[name][1]), graph)
    repo << q(TAIL, RDF.rest, RDF.nil, graph)
  end
  repo
end

def write_repository(path, repository)
  FileUtils.mkdir_p(File.dirname(path))
  File.open(path, 'w') do |file|
    writer = RDF::NQuads::Writer.new(file, validate: false)
    repository.each_statement.sort_by do |statement|
      [statement.graph_name.to_s, statement.subject.to_s, statement.predicate.to_s, statement.object.to_s]
    end.each do |statement|
      file.puts writer.format_statement(statement)
    end
  end
end

def read_repository(path)
  repo = RDF::Repository.new
  RDF::NQuads::Reader.open(path, validate: false) do |reader|
    reader.each_statement do |statement|
      statement = statement.dup
      statement.graph_name = statement.graph_name
      repo << statement
    end
  end
  repo
end

def copy_repository(repository)
  result = RDF::Repository.new
  repository.each_statement {|statement| result << statement}
  result
end

def apply_orders(repository, orders)
  result = copy_repository(repository)
  orders.each {|order| order.changeset.apply(result)}
  result
end

def merged_graph(repository, graph_names)
  plain = RDF::Graph.new
  repository.each_statement do |statement|
    if graph_names.include?(statement.graph_name.to_s.split('/').last)
      plain << RDF::Statement(statement.subject, statement.predicate, statement.object)
    end
  end
  plain
 end

def root_for(repository, name)
  repository.each_statement.map(&:subject).find do |subject|
    subject.node? && subject.to_s == "_:#{name}-root"
  end
end

# Read every requested view with the existing RDF::List reader and valid?.
def check(repository, view_names, expected_counts: {})
  failures = []
  VIEWS.fetch('alone').each do |graph_names|
    graph = merged_graph(repository, graph_names)
    graph_names.each do |name|
      list = RDF::List.new(subject: root_for(repository, name), graph: graph)
      failures << [graph_names.join('+'), name, :invalid] unless list.valid?
      failures << [graph_names.join('+'), name, :elements] unless list.to_a.map(&:to_s) == ELEMENTS[name]
    end
  end
  view_names.each do |view_name|
    graph_names = view_name.split('+')
    graph = merged_graph(repository, graph_names)
    graph_names.each do |name|
      list = RDF::List.new(subject: root_for(repository, name), graph: graph)
      failures << [view_name, name, :invalid] unless list.valid?
      failures << [view_name, name, :elements] unless list.to_a.map(&:to_s) == ELEMENTS[name]
    end
  end
  failures
end

def write_change_orders(path, stages)
  ex = 'http://example.org/vocab/change#'
  graph = RDF::Graph.new

  stages.each do |stage, orders|
    orders.each do |order|
      id = RDF::URI("http://example.org/change/#{stage}/#{order.graph.to_s.split('/').last}")
      graph << [id, RDF.type, RDF::URI("#{ex}ChangeOrder")]
      graph << [id, RDF::URI("#{ex}stage"), RDF::Literal(stage)]
      graph << [id, RDF::URI("#{ex}graph"), order.graph]
      order.sources.each do |source|
        graph << [id, RDF::URI("#{ex}source"), source]
      end
      order.replacements.each do |replacement|
        graph << [id, RDF::URI("#{ex}replacement"), replacement]
      end
      graph << [id, RDF::URI("#{ex}addedNodes"), RDF::Literal(order.added_nodes, datatype: RDF::XSD.integer)]
      order.views.each do |view|
        graph << [id, RDF::URI("#{ex}unlocksView"), RDF::Literal(view.graphs.map {|g| g.to_s.split('/').last}.join('+'))]
      end

      order.deleted.each_with_index do |statement, index|
        write_statement(graph, ex, id, "#{ex}deletes", statement,
          RDF::Node.new("deleted-#{stage}-#{order.graph.to_s.split('/').last}-#{index}"))
      end
      order.inserted.each_with_index do |statement, index|
        write_statement(graph, ex, id, "#{ex}inserts", statement,
          RDF::Node.new("inserted-#{stage}-#{order.graph.to_s.split('/').last}-#{index}"))
      end
      order.references.each_with_index do |statement, index|
        write_statement(graph, ex, id, "#{ex}rewires", statement,
          RDF::Node.new("rewires-#{stage}-#{order.graph.to_s.split('/').last}-#{index}"))
      end
    end
  end

  FileUtils.mkdir_p(File.dirname(path))
  RDF::NTriples::Writer.open(path, validate: false) do |writer|
    graph.each_statement.sort_by(&:to_s).each {|statement| writer << statement}
  end
end

def write_statement(graph, ex, id, predicate, statement, cell)
  graph << [id, RDF::URI(predicate), cell]
  graph << [cell, RDF::URI("#{ex}subject"), statement.subject]
  graph << [cell, RDF::URI("#{ex}predicate"), statement.predicate]
  graph << [cell, RDF::URI("#{ex}object"), statement.object]
  graph << [cell, RDF::URI("#{ex}graph"), statement.graph_name]
end

def write_provenance(path, stages)
  rows = []
  stages.each do |stage, repository|
    %w[east middle west].each do |name|
      graph = GRAPHS[name]
      root = root_for(repository, name)
      list = RDF::List.new(subject: root, graph: RDF::Graph.new(graph_name: graph, data: repository))
      original = RDF::List.new(subject: ROOTS[name], graph: RDF::Graph.new(graph_name: graph, data: original_repository))
      rows << {
        stage: stage,
        graph: graph.to_s,
        root_original: ROOTS[name].to_s,
        root: root.to_s,
        root_changed: root.to_s != ROOTS[name].to_s,
        element_order_original: original.to_a.map(&:to_s),
        element_order: list.to_a.map(&:to_s),
        cells_original: original.each_subject.map(&:to_s),
        cells: list.each_subject.map(&:to_s),
      }
    end
  end
  File.open(path, 'w') {|file| file.puts JSON.pretty_generate(rows)}
end

# Records the signed-west variant as an explicit refusal.  The available
# views are delivered; the blocked view and both signed positions are named.
def write_refusal(path)
  rows = []
  repo = original_repository
  roots = {
    GRAPHS['east'] => ROOTS['east'],
    GRAPHS['middle'] => ROOTS['middle'],
    GRAPHS['west'] => ROOTS['west'],
  }
  reconciler = RDF::List::Reconciler.new(repo, roots: roots)
  reconciler.pin(TAIL, GRAPHS['east'])
  reconciler.pin(TAIL, GRAPHS['west'])
  reconciler.receive([GRAPHS['east'], GRAPHS['middle']])
  rows << {
    variant: 'west-tail-signed',
    requested_view: 'east+middle',
    status: reconciler.compatible? ? 'accepted' : 'refused',
    added_nodes: reconciler.added_nodes,
  }
  reconciler.receive([GRAPHS['middle'], GRAPHS['west']])
  rows << {
    variant: 'west-tail-signed',
    requested_view: 'middle+west',
    status: reconciler.compatible? ? 'accepted' : 'refused',
    added_nodes: reconciler.added_nodes,
  }
  reconciler.receive([GRAPHS['east'], GRAPHS['west']])
  conflict = reconciler.conflicts.last
  rows << {
    variant: 'west-tail-signed',
    requested_view: 'east+west',
    status: 'refused',
    blocked_node: conflict.node,
    signed_positions: conflict.pinned.map(&:to_s),
    message: conflict.message,
    added_nodes: reconciler.added_nodes,
  }
  File.open(path, 'w') {|file| file.puts JSON.pretty_generate(rows)}
end

def main
  original = original_repository
  stage1_path = File.join(DATA_DIR, 'stage-1-original.nq')
  write_repository(stage1_path, original)

  failures = check(original, [], expected_counts: {})
  raise "stage 1 alone failed: #{failures.inspect}" unless failures.empty?

  merged_failures = check(original, %w[east+middle], expected_counts: {})
  raise 'stage 1 east+middle unexpectedly valid' unless merged_failures.any? {|f| f[2] == :invalid}

  # Reconciliation for the first required merge.
  reconciler = RDF::List::Reconciler.new(original, roots: {
    GRAPHS['east'] => ROOTS['east'],
    GRAPHS['middle'] => ROOTS['middle'],
    GRAPHS['west'] => ROOTS['west'],
  })
  reconciler.pin(TAIL, GRAPHS['east'])
  reconciler.receive!([GRAPHS['east'], GRAPHS['middle']])
  raise 'east+middle did not add exactly one node' unless reconciler.added_nodes == 1
  stage2a = apply_orders(original, reconciler.change_orders)
  failures = check(stage2a, %w[east+middle])
  raise "stage 2a failed: #{failures.inspect}" unless failures.empty?

  # The next required merge must not add another node for middle+west.
  reconciler.receive!([GRAPHS['middle'], GRAPHS['west']])
  raise 'middle+west added an unnecessary node' unless reconciler.added_nodes == 1
  stage2b = apply_orders(original, reconciler.change_orders)
  failures = check(stage2b, %w[east+middle middle+west])
  raise "stage 2b failed: #{failures.inspect}" unless failures.empty?

  # Adding east+west necessarily adds one more node; the west tail is not
  # signed in this scenario, so it can move.
  reconciler.receive!([GRAPHS['east'], GRAPHS['west']])
  raise 'east+west did not add exactly two nodes in total' unless reconciler.added_nodes == 2

  stage2c = apply_orders(original, reconciler.change_orders)
  failures = check(stage2c, %w[east+middle middle+west east+west])
  raise "stage 2c failed: #{failures.inspect}" unless failures.empty?

  # Write all stages.
  stage2a_path = File.join(DATA_DIR, 'stage-2a-east-middle.nq')
  stage2b_path = File.join(DATA_DIR, 'stage-2b-middle-west.nq')
  stage2c_path = File.join(DATA_DIR, 'stage-2c-east-west.nq')
  write_repository(stage2a_path, stage2a)
  write_repository(stage2b_path, stage2b)
  write_repository(stage2c_path, stage2c)

  # Every stage must reopen with the N-Quads reader and still read the same
  # original roots and element order.
  {
    stage1_path => [],
    stage2a_path => %w[east+middle],
    stage2b_path => %w[east+middle middle+west],
    stage2c_path => %w[east+middle middle+west east+west],
  }.each do |path, views|
    reopened = read_repository(path)
    failures = check(reopened, views)
    raise "reopen #{path} failed: #{failures.inspect}" unless failures.empty?
  end

  write_change_orders(File.join(PROV_DIR, 'change-orders.nt'),
    '2a-east-middle' => reconciler.change_orders.select {|o| o.graph.to_s.end_with?('/middle')},
    '2c-east-west' => reconciler.change_orders.select {|o| o.graph.to_s.end_with?('/west')},
  )
  write_provenance(File.join(PROV_DIR, 'provenance.json'),
    'stage-1-original' => original,
    'stage-2a-east-middle' => stage2a,
    'stage-2b-middle-west' => stage2b,
    'stage-2c-east-west' => stage2c,
  )
  write_refusal(File.join(PROV_DIR, 'signed-west-refusal.json'))

  puts 'wrote:'
  [stage1_path, stage2a_path, stage2b_path, stage2c_path].each do |path|
    puts "  #{path} (#{read_repository(path).count} statements)"
  end
  puts "  #{File.join(PROV_DIR, 'change-orders.nt')}"
  puts "  #{File.join(PROV_DIR, 'provenance.json')}"
  puts "  #{File.join(PROV_DIR, 'signed-west-refusal.json')}"
  puts "actual nodes added by the complete assignment: #{reconciler.added_nodes}"
end

main if $PROGRAM_NAME == __FILE__
