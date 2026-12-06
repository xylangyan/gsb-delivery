#!/usr/bin/env ruby
# coding: utf-8
#
# Acceptance-style verification for the handover.
#
# 1. Reopen every catalog stage with RDF::NQuads::Reader.
# 2. Merge exactly the graphs named in each required receiving view into one
#    plain RDF::Graph.
# 3. For each root, read with RDF::List and require valid? plus the original
#    element sequence.
# 4. Reapply the published change orders and require an exact graph match.
# 5. Run the library-level scenarios, including the signed-west refusal.
#
# Usage:
#   bundle exec ruby deliveries/listed-catalog/tools/verify.rb

require 'rdf'
require 'rdf/nquads'
require 'json'
require 'tmpdir'

ROOT_DIR = File.expand_path('../..', __FILE__)
DATA_DIR = File.join(ROOT_DIR, 'data')
PROV_DIR = File.join(ROOT_DIR, 'provenance')

GRAPHS = {
  'east'   => 'http://example.org/graphs/east',
  'middle' => 'http://example.org/graphs/middle',
  'west'   => 'http://example.org/graphs/west',
}.freeze

ELEMENTS = {
  'east'   => ['east-1', '原件'],
  'middle' => ['middle-1', '原件'],
  'west'   => ['west-1', '原件'],
}.freeze

STAGES = {
  'stage-1-original.nq' => [],
  'stage-2a-east-middle.nq' => %w[east+middle middle+west],
  'stage-2b-middle-west.nq' => %w[east+middle middle+west],
  'stage-2c-east-west.nq' => %w[east+middle middle+west east+west],
}.freeze

def read_repository(path)
  repository = RDF::Repository.new
  RDF::NQuads::Reader.open(path, validate: false) do |reader|
    reader.each_statement do |statement|
      repository << RDF::Statement(
        statement.subject, statement.predicate, statement.object,
        graph_name: statement.graph_name
      )
    end
  end
  repository
end

def merged_graph(repository, graph_names)
  plain = RDF::Graph.new
  repository.each_statement do |statement|
    name = statement.graph_name.to_s.split('/').last
    next unless graph_names.include?(name)
    plain << RDF::Statement(statement.subject, statement.predicate, statement.object)
  end
  plain
end

def root_for(repository, name)
  repository.each_statement.map(&:subject).find do |subject|
    subject.node? && subject.to_s == "_:#{name}-root"
  end
end

def verify_views(repository, view_names)
  failures = []
  %w[east middle west].each do |name|
    graph = merged_graph(repository, [name])
    list = RDF::List.new(subject: root_for(repository, name), graph: graph)
    failures << [:alone, name, :invalid] unless list.valid?
    failures << [:alone, name, :elements, list.to_a.map(&:to_s)] unless list.to_a.map(&:to_s) == ELEMENTS[name]
  end
  view_names.each do |view_name|
    names = view_name.split('+')
    graph = merged_graph(repository, names)
    names.each do |name|
      list = RDF::List.new(subject: root_for(repository, name), graph: graph)
      failures << [view_name, name, :invalid, list.to_a.map(&:to_s)] unless list.valid?
      failures << [view_name, name, :elements, list.to_a.map(&:to_s)] unless list.to_a.map(&:to_s) == ELEMENTS[name]
    end
  end
  failures
end

def verify_stages
  STAGES.each do |file, views|
    repository = read_repository(File.join(DATA_DIR, file))
    failures = verify_views(repository, views)
    raise "#{file}: #{failures.inspect}" unless failures.empty?

    stage = file.sub('.nq', '')
    provenance = JSON.parse(File.read(File.join(PROV_DIR, 'provenance.json')))
    rows = provenance.select {|row| row['stage'] == stage}
    raise "#{file}: missing provenance" unless rows.length == 3
    rows.each do |row|
      name = row['graph'].split('/').last
      raise "#{file}: root changed" if row['root_changed']
      raise "#{file}: element order changed in provenance" unless row['element_order'] == ELEMENTS[name]
      raise "#{file}: original element order changed" unless row['element_order_original'] == ELEMENTS[name]
    end
    puts "#{file}: reopenable, #{views.empty? ? 'alone' : views.join(', ')} valid, provenance matches"
  end
end

def verify_change_orders
  require File.expand_path('apply_change_orders', __dir__)
  # apply_change_orders only runs main under its own $PROGRAM_NAME; load it
  # under a separate program name is not possible, so invoke its logic via a
  # small subprocess instead.
  intermediate = File.join(Dir.tmpdir, 'rdf-list-stage-2a.nq')
  final = File.join(Dir.tmpdir, 'rdf-list-stage-2c.nq')
  source = File.join(DATA_DIR, 'stage-1-original.nq')
  orders = File.join(PROV_DIR, 'change-orders.nt')
  system(RbConfig.ruby, File.expand_path('apply_change_orders.rb', __dir__),
         source, orders, intermediate, '2a-east-middle') or raise 'apply 2a failed'
  system(RbConfig.ruby, File.expand_path('apply_change_orders.rb', __dir__),
         intermediate, orders, final, '2c-east-west') or raise 'apply 2c failed'

  expected = read_repository(File.join(DATA_DIR, 'stage-2c-east-west.nq'))
  actual = read_repository(final)
  raise 'applied change orders differ from stage 2c' unless
    actual.statements.to_a.sort_by(&:to_s) == expected.statements.to_a.sort_by(&:to_s)
  puts 'change orders replay to exact stage 2c'
end

def verify_library
  require 'rdf/model/list/reconciler'

  east = RDF::URI(GRAPHS['east'])
  middle = RDF::URI(GRAPHS['middle'])
  west = RDF::URI(GRAPHS['west'])
  tail = RDF::Node.new('t')
  roots = {
    east => RDF::Node.new('east-root'),
    middle => RDF::Node.new('middle-root'),
    west => RDF::Node.new('west-root'),
  }
  repo = RDF::Repository.new
  roots.each do |graph, root|
    name = graph.to_s.split('/').last
    repo << [root, RDF.first, "#{name}-1", graph]
    repo << [root, RDF.rest, tail, graph]
    repo << [tail, RDF.first, '原件', graph]
    repo << [tail, RDF.rest, RDF.nil, graph]
  end

  reconciler = RDF::List::Reconciler.new(repo, roots: roots)
  reconciler.pin(tail, east)
  reconciler.receive!([east, middle])
  raise 'east+middle added the wrong number of nodes' unless reconciler.added_nodes == 1
  reconciler.receive!([middle, west])
  raise 'middle+west added a node' unless reconciler.added_nodes == 1
  reconciler.receive!([east, west])
  raise 'east+west did not add a second node' unless reconciler.added_nodes == 2
  raise 'east+west should be satisfiable here' unless reconciler.compatible?

  rejected = RDF::List::Reconciler.new(repo, roots: roots)
  rejected.pin(tail, east)
  rejected.pin(tail, west)
  rejected.receive([east, west])
  raise 'signed west collision should be refused' unless rejected.compatible? == false
  raise 'refusal must not add nodes' unless rejected.added_nodes == 0

  puts 'library: incremental copy counts 1, 1, 2 and signed-west refusal hold'

  refusal = JSON.parse(File.read(File.join(PROV_DIR, 'signed-west-refusal.json')))
  blocked = refusal.find {|row| row['requested_view'] == 'east+west'}
  raise 'signed-west refusal missing' unless blocked
  raise 'signed-west view should be refused' unless blocked['status'] == 'refused'
  raise 'signed-west refusal must name both signed positions' unless
    blocked['signed_positions'].sort == [GRAPHS['east'], GRAPHS['west']].sort
  puts 'signed-west refusal record names east and west as signed positions'
end

def main
  verify_stages
  verify_change_orders
  verify_library
  puts 'all acceptance checks passed'
end

main if $PROGRAM_NAME == __FILE__
