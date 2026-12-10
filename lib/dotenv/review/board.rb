module Dotenv
  module Review
    # The receiving station: holds the indexes of every known revision of a
    # `.env` text (the old version plus any concurrent drafts) and compares
    # any pair of them on demand.
    class Board
      def initialize(env: {})
        @env = env
        @indexes = {}
      end

      def register(name, text)
        @indexes[name] = Index.build(text, env: @env)
      end

      def [](name)
        @indexes.fetch(name)
      end

      def names
        @indexes.keys
      end

      def compare(old_name, new_name)
        Comparison.new(self[old_name], self[new_name])
      end
    end
  end
end
