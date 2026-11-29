module Ox
  module Relay
    # Holds the current version of every submitted document. Installing a
    # newer version drops the old one, so a correction never re-reads the
    # original it replaced. A store passed to a staged computation is a copy;
    # only the copy is mutated until the whole ticket succeeds.
    class Store
      def initialize(documents = {})
        @documents = documents
      end

      def install(document)
        current = @documents[document.doc_id]
        return current if current && current.version >= document.version

        @documents = @documents.merge(document.doc_id => document)
        document
      end

      def document(doc_id)
        @documents[doc_id.to_s]
      end

      def documents
        @documents.values
      end

      def current_version(doc_id)
        @documents[doc_id.to_s]&.version
      end

      # Exactly the definitions in the current version of +doc_id+ that match
      # the ref's actual namespace URI and id. Definitions in another doc id
      # never match, even when their uri and id are the same.
      def definitions(uri, doc_id, id)
        doc = @documents[doc_id.to_s]
        return [] if doc.nil?

        doc.definitions(uri, id)
      end

      # A copy that can be mutated without affecting this store.
      def dup
        Store.new(@documents.dup)
      end
    end
  end
end
