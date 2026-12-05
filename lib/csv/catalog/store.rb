# frozen_string_literal: true

require "json"

require_relative "database"

class CSV
  class Catalog
    # A snapshot stored in a file.
    #
    # Snapshots are plain JSON and may hold very large template counts without
    # expanding them.
    class Store
      attr_reader :path

      def initialize(path)
        @path = path
      end

      def snapshot
        data = JSON.parse(File.read(path), symbolize_names: true)
        if data[:versions]
          data[:versions] = data[:versions].to_h do |key, value|
            [Integer(key.to_s), value]
          end
        end
        data
      end

      def load
        Database.from_snapshot(snapshot)
      end

      def save(database)
        File.write(path, JSON.generate(database.snapshot))
        database
      end

      def self.open(path, source = nil, **options)
        store = new(path)
        if source
          database = Database.new(source, **options)
          store.save(database)
          database
        else
          store.load
        end
      end
    end
  end
end
