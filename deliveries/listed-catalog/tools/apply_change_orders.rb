#!/usr/bin/env ruby
# coding: utf-8
#
# Applies the RDF change-order catalog to a starting N-Quads repository and
# writes the resulting repository.  This demonstrates that the change orders
# are complete: every deleted cell, every inserted cell, and every rewired
# rdf:rest reference is present in the catalog itself.
#
# Usage:
#   bundle exec ruby deliveries/listed-catalog/tools/apply_change_orders.rb \
#     data/stage-1-original.nq provenance/change-orders.nt data/from-orders.nq [stage]

require 'rdf'
require 'rdf/nquads'

def read_repository(path)
  repo = RDF::Repository.new
  RDF::NQuads::Reader.open(path, validate: false) do |reader|
    reader.each_statement do |statement|
      repo << RDF::Statement(statement.subject, statement.predicate, statement.object,
                             graph_name: statement.graph_name)
    end
  end
  repo
end

def term(graph, cell, predicate)
  graph.first_object(subject: cell, predicate: predicate)
end

# Resolve a decoded term against the target repository.  Blank nodes are
# identified by their label within one document, so a change order loaded
# from N-Quads must be re-anchored to the repository's node objects before a
# delete pattern can match.
def canonical(repository, term)
  return term unless term.node?
  repository.each_statement.map(&:subject).find {|node| node.node? && node.to_s == term.to_s} ||
    repository.each_statement.map(&:object).find {|node| node.node? && node.to_s == term.to_s} ||
    term
end

def apply_order(repository, order_graph, order_id, ex)
  cells = order_graph.query({subject: order_id, predicate: RDF::URI("#{ex}deletes")}).map(&:object)
  cells.each do |cell|
    subject = term(order_graph, cell, RDF::URI("#{ex}subject"))
    predicate = term(order_graph, cell, RDF::URI("#{ex}predicate"))
    object = term(order_graph, cell, RDF::URI("#{ex}object"))
    graph_name = term(order_graph, cell, RDF::URI("#{ex}graph"))
    repository.delete([canonical(repository, subject), predicate,
                      canonical(repository, object), graph_name])
  end

  cells = order_graph.query({subject: order_id, predicate: RDF::URI("#{ex}inserts")}).map(&:object)
  cells.each do |cell|
    subject = term(order_graph, cell, RDF::URI("#{ex}subject"))
    predicate = term(order_graph, cell, RDF::URI("#{ex}predicate"))
    object = term(order_graph, cell, RDF::URI("#{ex}object"))
    graph_name = term(order_graph, cell, RDF::URI("#{ex}graph"))
    repository << [canonical(repository, subject), predicate,
                   canonical(repository, object), graph_name]
  end
end

def main
  source_path, orders_path, output_path, stage = ARGV
  abort 'usage: apply_change_orders.rb SOURCE ORDERS OUTPUT [STAGE]' unless source_path && orders_path && output_path

  repository = read_repository(source_path)
  orders = read_repository(orders_path)
  ex = 'http://example.org/vocab/change#'
  selected = orders.query({predicate: RDF.type, object: RDF::URI("#{ex}ChangeOrder")}).map(&:subject)
  if stage
    selected = selected.select do |order|
      orders.first_object(subject: order, predicate: RDF::URI("#{ex}stage")) == RDF::Literal(stage)
    end
  end

  selected.each do |order|
    apply_order(repository, orders, order, ex)
  end

  File.open(output_path, 'w') do |file|
    writer = RDF::NQuads::Writer.new(file, validate: false)
    repository.each_statement.sort_by {|s| [s.graph_name.to_s, s.subject.to_s, s.predicate.to_s, s.object.to_s]}.each do |statement|
      file.puts writer.format_statement(statement)
    end
  end
  puts "applied #{selected.length} change order(s) to #{output_path}"
end

main if $PROGRAM_NAME == __FILE__
