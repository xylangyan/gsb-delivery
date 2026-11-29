# frozen_string_literal: true

require 'zip'

require_relative 'package/encoding'
require_relative 'package/errors'
require_relative 'package/name_option'
require_relative 'package/card'
require_relative 'package/lookup_requirement'
require_relative 'package/catalog'
require_relative 'package/order_constraint'
require_relative 'package/assignment'
require_relative 'package/selections'
require_relative 'package/conflict'
require_relative 'package/conflict_analysis'
require_relative 'package/name_index'
require_relative 'package/central_order'
require_relative 'package/selector'
require_relative 'package/reader'
require_relative 'package/probes'
require_relative 'package/raw_writer'
require_relative 'package/package_file'
require_relative 'package/specification'
require_relative 'package/builder'

module Zip
  # Build a single ZIP package that satisfies several independent claim-card
  # lookup rules.
  #
  #   Zip::Package.build(cards: cards, lookups: lookups, order: order)
  #   # => "PK\x03\x04..."
  #   Zip::Package.write('delivery.zip', specification: spec)
  #
  # Raises Zip::Package::InfeasibleError with a ConflictReport when no
  # selection can satisfy every lookup requirement.
  module Package
    module_function

    # Solve and write the package to +path+ (or return the bytes when no path
    # is given). The output is only written once the selection is feasible.
    def build(cards = nil, specification: nil, lookups: [], order: [], path: nil, **keywords)
      cards = keywords.fetch(:cards, cards)
      spec =
        if specification
          specification
        elsif cards.kind_of?(Specification)
          cards
        else
          Specification.new(cards: cards, lookups: lookups, order: order)
        end
      Builder.new(spec).to_zip(path)
    end

    def write(path, cards = nil, specification: nil, lookups: [], order: [], **keywords)
      build(cards, specification: specification, lookups: lookups,
                  order: order, path: path, **keywords)
    end

    def solve(cards = nil, specification: nil, lookups: [], order: [], **keywords)
      cards = keywords.fetch(:cards, cards)
      spec = specification || (cards.kind_of?(Specification) ? cards : nil)
      (spec || Specification.new(cards: cards, lookups: lookups, order: order)).solve!
    end

    def open(path_or_io)
      PackageFile.new(read_bytes(path_or_io))
    end

    def from_bytes(bytes)
      PackageFile.new(bytes)
    end

    # :nodoc:
    def read_bytes(path_or_io)
      if path_or_io.respond_to?(:read)
        path_or_io.read.to_s.b
      elsif path_or_io.to_s.start_with?("PK\x03\x04".b)
        path_or_io.to_s.b
      else
        ::File.binread(path_or_io.to_s)
      end
    end
  end
end
