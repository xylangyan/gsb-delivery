# frozen_string_literal: true

require "json"
require "digest"
require "set"

# Multi-book archives for handed-over classification catalogs.
#
# The classes in this file model the archive workflow described by the
# GSB1109-PERSONAL-62466 task:
#
# * {MIME::Types::Book} is one classification book handed over by a counter.
#   Every definition occurrence keeps its original 1-based occurrence number
#   and the state declared by that particular book.
# * {MIME::Types::Archive} opens several books from one archive. Definitions
#   whose complete record is identical are stored once as a shared physical
#   {MIME::Type}; every book occurrence still links back to its book and
#   occurrence number. Counter queries cover every opened book through one
#   deterministic merged index.
# * {MIME::Types::Receipt} is the append-only work receipt. It records the
#   original query actions, the returned values, provenance, and the actual
#   file-read / issue burden. A receipt can be replayed against the current
#   books ({MIME::Types::Receipt#verify}).
# * {MIME::Types::Reconciler} reconstructs a compatible succession from a
#   historical receipt. It returns an {MIME::Types::Succession::Adopted}
#   history when evidence is unique (shared records are deduplicated), an
#   {MIME::Types::Succession::Ambiguous} result with exactly two complete,
#   reopenable alternatives when attribution cannot be proven, or an
#   {MIME::Types::Succession::Incompatible} result when no compatible
#   succession exists.
# * {MIME::Types::Ledger} is the long ledger: adding one independent category
#   only reads the new book; already verified books are never reopened.
module MIME
  class Types
    # Helpers shared by the multi-book archive layer.
    module Books
      module_function

      # Open an {Archive} from one or more book paths or a directory.
      def open(*paths, dir: nil, receipt: nil, id: "archive")
        Archive.open(*paths, dir: dir, receipt: receipt, id: id)
      end

      # Reconcile books and a historical receipt.
      #
      # @param books [Array<String, Book>, Archive, String] book sources
      # @param receipt [Receipt, Hash, String] receipt object, hash, or path
      def reconcile(books:, receipt:)
        Reconciler.reconcile(books: books, receipt: receipt)
      end
    end

    # One handed-over attachment classification book (分类册) from one counter
    # (柜口). A book owns an ordered list of {Entry} occurrences and its own
    # classification index, so per-book lookup state remains available even
    # after the book is merged into an {Archive}.
    class Book
      # One definition occurrence inside a {Book}.
      class Entry
        attr_reader :book, :number, :type, :local_attributes, :fingerprint

        def initialize(book, number, type, local_attributes = nil)
          @book = book
          @number = number
          @type = type
          @local_attributes = local_attributes || type.to_h
          @fingerprint = Book.fingerprint_type(type)
        end

        alias_method :occurrence_number, :number

        def content_type
          type.content_type
        end

        def simplified
          type.simplified
        end

        def extensions
          type.extensions
        end

        # The lookup-relevant state as declared by this book.
        def state
          {
            "content-type" => type.content_type,
            "extensions" => type.extensions,
            "preferred-extension" => type.preferred_extension,
            "registered" => type.registered?,
            "obsolete" => type.obsolete?,
            "complete" => type.complete?
          }
        end

        # Provenance reference used by receipts and reconciliation.
        def ref
          { "book_id" => book.id, "number" => number, "content_type" => type.content_type }
        end

        def to_h
          {
            "number" => number,
            "content-type" => type.content_type,
            "fingerprint" => fingerprint
          }
        end
      end

      attr_reader :id, :name, :source, :format, :entries, :io, :status, :fingerprint

      def initialize(id:, records: nil, path: nil, name: nil, format: nil)
        @id = id.to_s
        @name = name || @id
        @source = nil
        @format = nil
        @entries = []
        @io = { "path" => nil, "kind" => "records", "bytes" => 0, "reads" => 0, "records" => 0 }
        @status = :unopened
        @registry = MIME::Types.new

        if path
          load_path(path, format)
        elsif records
          load_records(records)
        else
          raise ArgumentError, "Book requires a path or records"
        end
      end

      # Load a book from a JSON or YAML file.
      def self.load(path, id: nil, name: nil)
        new(id: id || File.basename(path, File.extname(path)), path: path, name: name)
      end

      # Build a book from an array of type hashes or {MIME::Type} objects.
      def self.from_records(records, id:, name: nil)
        new(id: id, records: records, name: name)
      end

      # Query only this book's own classification index.
      def type_for(filename)
        @registry.type_for(filename)
      end
      alias_method :of, :type_for

      def [](query, **options)
        @registry[query, **options]
      end

      def types
        entries.map(&:type)
      end

      def verified?
        @status == :verified
      end

      def mark_verified!
        @status = :verified
        self
      end

      # Write the complete definition catalog as a JSON array that can be
      # reopened with {Book.load}.
      def write_catalog(path)
        File.write(path, JSON.pretty_generate(entries.map { |entry| entry.type.to_h }))
        path
      end

      def to_h
        {
          "id" => id,
          "name" => name,
          "source" => source,
          "format" => format,
          "fingerprint" => fingerprint,
          "status" => status.to_s,
          "io" => io,
          "entries" => entries.map(&:to_h)
        }
      end

      # Stable fingerprint of the effective record (sort priority excluded).
      def self.fingerprint_type(type)
        record = type.to_h
        record.delete("sort-priority")
        Digest::SHA256.hexdigest(canonical_json(canonicalize(record)))
      end

      def self.canonical_json(value)
        JSON.generate(canonicalize(value))
      end

      def self.canonicalize(value)
        case value
        when Hash
          value.keys.sort.each_with_object({}) { |key, hash|
            hash[key.to_s] = canonicalize(value[key])
          }
        when Array
          value.map { |item| canonicalize(item) }
        when Set
          value.to_a.map { |item| canonicalize(item) }
        else
          value
        end
      end

      private

      def load_path(path, format)
        expanded = File.expand_path(path)
        @source = expanded
        @format = format || detect_format(expanded)
        bytes = File.binread(expanded)
        @io = {
          "path" => expanded,
          "kind" => "file",
          "bytes" => bytes.bytesize,
          "reads" => 1,
          "records" => 0
        }

        records =
          case @format
          when "json"
            JSON.parse(bytes)
          when "yaml", "yml"
            parse_yaml(bytes)
          else
            raise ArgumentError, "Unsupported book format #{expanded.inspect}"
          end

        unless records.is_a?(Array)
          raise ArgumentError, "Book #{expanded} must contain an array of definitions"
        end

        load_records(records)
      end

      def load_records(records)
        records.each_with_index do |record, index|
          type = coerce_type(record)
          local_attributes = record.is_a?(Hash) ? record : type.to_h
          entry = Entry.new(self, index + 1, type, local_attributes)
          @entries << entry
          @registry.add_type(type, true)
        end

        @io["records"] = @entries.size
        @fingerprint = Digest::SHA256.hexdigest(entries.map(&:fingerprint).join("|"))
        @status = :loaded
      end

      def coerce_type(record)
        case record
        when MIME::Type
          record
        when Hash
          MIME::Type.new(record)
        else
          raise ArgumentError, "Book records must be MIME::Type objects or hashes, got #{record.inspect}"
        end
      end

      def detect_format(path)
        case File.extname(path).downcase
        when ".json" then "json"
        when ".yaml", ".yml" then "yaml"
        else
          nil
        end
      end

      def parse_yaml(bytes)
        require "yaml"

        if Gem::Version.new(YAML::VERSION) < Gem::Version.new("3.1")
          YAML.safe_load(bytes, [MIME::Type])
        else
          YAML.safe_load(bytes, permitted_classes: [MIME::Type])
        end
      end
    end

    # A {Receipt} entry is one recorded action (a counter query, a book open,
    # or an intake) with its serializable result and provenance references.
    class Receipt
      class Entry
        attr_reader :seq, :kind, :action, :result, :provenance, :io, :at, :meta

        def initialize(seq, kind, action:, result: nil, provenance: nil, io: nil, at: nil, meta: {})
          @seq = seq
          @kind = kind.to_s
          @action = action
          @result = result
          @provenance = provenance
          @io = io
          @at = at
          @meta = meta || {}
        end

        def self.from_h(hash)
          known = %w[seq kind action result provenance io at]
          meta = hash.reject { |key, _| known.include?(key) }
          new(
            hash["seq"] || 0,
            hash["kind"],
            action: hash["action"],
            result: hash["result"],
            provenance: hash["provenance"],
            io: hash["io"],
            at: hash["at"],
            meta: meta
          )
        end

        def to_h
          hash = { "seq" => seq, "kind" => kind, "action" => action }
          hash["result"] = result unless result.nil?
          hash["provenance"] = provenance unless provenance.nil? || Array(provenance).empty?
          hash["io"] = io unless io.nil?
          hash["at"] = at if at
          hash.merge!(meta)
          hash
        end
      end

      # Result of replaying a receipt against an archive.
      class Verification
        class Check
          attr_reader :entry, :current, :error

          def initialize(entry, archive)
            @entry = entry
            @current = []
            @error = nil
            begin
              @current = archive.execute(entry.action).map(&:to_s)
            rescue => e
              @error = e.message
            end
          end

          def expected
            Array(entry.result)
          end

          def ok?
            error.nil? && current == expected
          end

          def to_h
            {
              "seq" => entry.seq,
              "kind" => entry.kind,
              "action" => entry.action,
              "expected" => expected,
              "current" => current,
              "ok" => ok?,
              "error" => error
            }
          end
        end

        # Checks that recorded book-open / category-intake actions still map
        # to the same books and occurrence counts in the current archive.
        class IntakeCheck
          attr_reader :entry, :error

          def initialize(entry, archive)
            @entry = entry
            @error = validate(archive)
          end

          def ok?
            error.nil?
          end

          def to_h
            {
              "seq" => entry.seq,
              "kind" => entry.kind,
              "action" => entry.action,
              "ok" => ok?,
              "error" => error
            }
          end

          private

          def validate(archive)
            case entry.kind
            when "open"
              book_id = entry.action.is_a?(Hash) ? entry.action["add_book"] : nil
              book = archive.book(book_id)
              return "book #{book_id.inspect} is not present in the current archive" unless book

              expected = entry.result.is_a?(Hash) ? entry.result["entries"] : nil
              if expected && book.entries.size != expected
                return "book #{book_id.inspect} now has #{book.entries.size} entries, receipt recorded #{expected}"
              end

              nil
            when "category"
              book_id = entry.result.is_a?(Hash) ? entry.result["book_id"] : nil
              unless archive.book(book_id)
                return "category book #{book_id.inspect} is not present in the current archive"
              end

              nil
            end
          rescue => e
            e.message
          end
        end

        attr_reader :receipt, :archive, :checks, :intake_checks

        def initialize(receipt, archive)
          @receipt = receipt
          @archive = archive
          @checks = receipt.query_entries.map { |entry| Check.new(entry, archive) }
          @intake_checks = receipt.entries
            .reject { |entry| entry.kind == "query" }
            .map { |entry| IntakeCheck.new(entry, archive) }
        end

        def ok?
          checks.all?(&:ok?) && intake_checks.all?(&:ok?) && missing_provenance.empty?
        end

        def failures
          (checks + intake_checks).reject(&:ok?)
        end

        def missing_provenance
          return [] unless archive.respond_to?(:book)

          refs = receipt.entries.flat_map { |entry| Array(entry.provenance) }
          refs.reject { |ref| provenance_resolves?(ref) }
        end

        def to_h
          {
            "ok" => ok?,
            "checks" => checks.map(&:to_h),
            "intake_checks" => intake_checks.map(&:to_h),
            "missing_provenance" => missing_provenance
          }
        end

        private

        def provenance_resolves?(ref)
          book = archive.book(ref["book_id"])
          return false unless book

          book.entries.any? { |entry| entry.number == ref["number"] }
        end
      end

      attr_reader :id, :entries, :clock

      def initialize(id: "receipt", clock: nil)
        @id = id
        @entries = []
        @seq = 0
        @clock = clock || -> { Time.now.utc.strftime("%Y-%m-%dT%H:%M:%SZ") }
      end

      def record(kind, action:, result: nil, provenance: nil, io: nil, meta: {})
        @seq += 1
        entry = Entry.new(
          @seq,
          kind,
          action: action,
          result: result,
          provenance: provenance,
          io: io,
          at: @clock.call,
          meta: meta
        )
        @entries << entry
        entry
      end

      def query_entries
        entries.select { |entry| entry.kind == "query" }
      end

      # Aggregated actual read and issue burden auditable from the receipt.
      def stats
        open_entries = entries.select { |entry| entry.kind == "open" && entry.io }
        query_entries_list = query_entries
        {
          "id" => id,
          "entries" => entries.size,
          "books_opened" => open_entries.size,
          "files_read" => open_entries.map { |entry| entry.io["path"] }.compact.uniq.size,
          "read_events" => open_entries.size,
          "bytes_read" => open_entries.sum { |entry| entry.io["bytes"].to_i },
          "records_read" => open_entries.sum { |entry| entry.io["records"].to_i },
          "queries" => query_entries_list.size,
          "items_issued" => query_entries_list.sum { |entry| Array(entry.result).size },
          "intakes" => entries.count { |entry| %w[add receive category].include?(entry.kind) }
        }
      end

      def verify(archive)
        Verification.new(self, archive)
      end

      def verify!(archive)
        verification = verify(archive)
        return verification if verification.ok?

        details = verification.failures.map { |check|
          "seq #{check.entry.seq}: expected #{check.expected.inspect}, got #{check.current.inspect}"
        }
        raise VerificationError, "Receipt verification failed:\n#{details.join("\n")}"
      end

      def to_h
        { "id" => id, "format" => "mime-types-book-receipt/1", "entries" => entries.map(&:to_h) }
      end

      def to_json(*args)
        JSON.pretty_generate(to_h, *args)
      end

      def write(path)
        File.write(path, to_json)
        path
      end

      def self.from_h(hash)
        receipt = new(id: hash["id"] || "receipt")
        Array(hash["entries"]).each do |entry_hash|
          entry = Entry.from_h(entry_hash)
          receipt.entries << entry
          receipt.__send__(:advance_seq, entry.seq)
        end
        receipt
      end

      def self.load(path)
        from_h(JSON.parse(File.read(path)))
      end

      private

      class VerificationError < StandardError; end

      def advance_seq(seq)
        @seq = [@seq, seq.to_i].max
      end
    end

    # An archive opens several {Book}s from one archive. It keeps one merged
    # deterministic registry plus canonical shared definitions and occurrence
    # provenance, and records every counter action on its {Receipt}.
    class Archive
      include Enumerable

      attr_reader :id, :books, :receipt, :registry

      def initialize(id: "archive", books: [], receipt: nil)
        @id = id
        @receipt = receipt || Receipt.new(id: "#{id}-work")
        @books = []
        @book_by_id = {}
        @registry = MIME::Types.new
        @canonical = {}
        @occurrences = Hash.new { |hash, key| hash[key] = [] }

        Array(books).each { |book| add_book(book) }
      end

      # Open books from explicit paths or every JSON/YAML book in +dir+.
      def self.open(*paths, dir: nil, receipt: nil, id: "archive")
        sources = paths.flatten.compact
        if dir
          sources.concat(
            Dir[File.join(dir, "*.json")] +
              Dir[File.join(dir, "*.yaml")] +
              Dir[File.join(dir, "*.yml")]
          )
        end

        sources = sources.map { |source| File.expand_path(source) }.uniq.sort
        new(id: id, receipt: receipt, books: sources.map { |path| Book.load(path) })
      end

      # Add a book (a {Book}, a path, or an array of records) and merge its
      # definitions into the canonical registry. Only the supplied source is
      # read; already opened books are untouched.
      def add_book(source, id: nil)
        book = coerce_book(source, id)
        if @book_by_id.key?(book.id)
          raise ArgumentError, "Duplicate book id #{book.id.inspect}"
        end

        merge_book(book)
        @receipt.record(
          "open",
          action: { "add_book" => book.id, "source" => book.source },
          result: { "entries" => book.entries.size, "fingerprint" => book.fingerprint },
          io: book.io
        )
        book
      end

      def book(id)
        @book_by_id[id.to_s]
      end

      # Counter extension/filename lookup across every opened book. The action
      # is recorded on the work receipt with returned labels and provenance.
      def type_for(filename)
        perform({ "type_for" => filename })
      end
      alias_method :of, :type_for

      # Counter content-type / pattern lookup across every opened book.
      def [](type_id, complete: false, registered: false)
        action_spec =
          case type_id
          when Regexp
            { "regexp" => type_id.source }
          when MIME::Type
            type_id.simplified
          else
            type_id
          end

        types = @registry[type_id, complete: complete, registered: registered]
        record_action({ "[]" => action_spec }, types)
        types
      end

      # Execute a receipt action against the merged registry without recording.
      def execute(action)
        key, spec = action.first
        case key.to_s
        when "type_for", "of"
          @registry.type_for(spec)
        when "[]"
          query = spec.is_a?(Hash) && spec.key?("regexp") ? Regexp.new(spec["regexp"]) : spec
          @registry[query]
        else
          raise ArgumentError, "Unknown archive action #{action.inspect}"
        end
      end

      # Execute and record a generic action.
      def perform(action)
        types = execute(action)
        record_action(action, types)
        types
      end

      # The preferred (first priority-sorted) media type for an extension.
      def preferred(filename)
        type_for(filename).first
      end

      # All book occurrences backing a canonical MIME::Type.
      def provenance(type)
        @occurrences[Book.fingerprint_type(type)] || []
      end

      def occurrences(fingerprint)
        @occurrences[fingerprint] || []
      end

      # Definitions shared (identical complete record) by more than one book.
      def shared_definitions
        @canonical.each_with_object([]) { |(fingerprint, type), list|
          occurrences = @occurrences[fingerprint]
          next unless occurrences.size > 1

          list << {
            "fingerprint" => fingerprint,
            "content_type" => type.content_type,
            "stored_once" => true,
            "occurrences" => occurrences.map(&:ref)
          }
        }.sort_by { |entry| entry["content_type"] }
      end

      def count
        @registry.count
      end

      def each(&block)
        @registry.each(&block)
      end

      # Stable sorted complete records of the canonical merged registry.
      def canonical_records
        @canonical.values
          .sort_by { |type| [type.content_type, Book.fingerprint_type(type)] }
          .map(&:to_h)
      end

      # Self-contained, reopenable representation preserving every book's
      # ordered records.
      def to_records
        books.map { |book|
          {
            "id" => book.id,
            "name" => book.name,
            "source" => book.source,
            "records" => book.types.map(&:to_h)
          }
        }
      end

      def to_h
        {
          "id" => id,
          "format" => "mime-types-archive/1",
          "receipt" => @receipt.id,
          "books" => to_records,
          "shared_definitions" => shared_definitions,
          "canonical_records" => canonical_records
        }
      end

      def write_json(path)
        File.write(path, JSON.pretty_generate(to_h))
        path
      end

      def write_records(path)
        File.write(path, JSON.pretty_generate(to_records))
        path
      end

      def self.from_records(book_records, id: "archive", receipt: nil)
        archive = new(id: id, receipt: receipt)
        Array(book_records).each do |spec|
          archive.add_book(
            Book.from_records(
              spec["records"] || [],
              id: spec["id"] || "book",
              name: spec["name"]
            )
          )
        end
        archive
      end

      def self.from_h(hash, receipt: nil)
        from_records(hash["books"] || [], id: hash["id"] || "archive", receipt: receipt)
      end

      def self.load_json(path)
        from_h(JSON.parse(File.read(path)))
      end

      def cross_check(receipt = @receipt)
        receipt.verify(self)
      end

      private

      def coerce_book(source, id)
        case source
        when Book
          source
        when String
          Book.load(source, id: id)
        when Array
          Book.from_records(source, id: id || "book-#{@books.size + 1}")
        else
          raise ArgumentError, "Cannot add #{source.inspect} to an Archive"
        end
      end

      def merge_book(book)
        book.entries.each do |entry|
          fingerprint = entry.fingerprint
          unless @canonical.key?(fingerprint)
            @canonical[fingerprint] = entry.type
            @registry.add_type(entry.type, true)
          end
          @occurrences[fingerprint] << entry
        end

        @books << book
        @book_by_id[book.id] = book
      end

      def record_action(action, types)
        provenance =
          types.flat_map { |type| provenance(type) }.map(&:ref).uniq { |ref|
            [ref["book_id"], ref["number"]]
          }

        @receipt.record(
          "query",
          action: action,
          result: types.map(&:to_s),
          provenance: provenance
        )
      end
    end

    # Reconstruct a compatible succession from a historical receipt and the
    # books currently opened from the same archive.
    class Reconciler
      Candidate = Struct.new(:book, :types, :signature, keyword_init: true) do
        def labels
          types.map(&:to_s)
        end
      end

      Resolution = Struct.new(:entry, :candidates, :groups, :status, keyword_init: true) do
        def candidate_books
          candidates.map(&:book)
        end

        def question_h
          {
            "seq" => entry.seq,
            "checkpoint" => entry.meta["checkpoint"],
            "action" => entry.action,
            "recorded" => entry.result,
            "status" => status.to_s,
            "candidate_books" => candidate_books.map(&:id)
          }
        end

        def evidence_h
          question_h.merge(
            "interpretations" => groups.map { |group|
              {
                "signature" => group[:signature],
                "books" => group[:books].map(&:id)
              }
            }
          )
        end
      end

      def initialize(archive, receipt)
        @archive = archive
        @receipt = receipt
      end

      # Convenience constructor accepting paths, books, an archive, a receipt
      # object, a receipt hash, or a receipt path.
      def self.reconcile(books:, receipt:)
        archive =
          if books.is_a?(Archive)
            books
          elsif books.is_a?(String)
            Archive.open(books)
          else
            Archive.new(books: Array(books).map { |source|
              source.is_a?(String) ? Book.load(source) : source
            })
          end

        receipt_object =
          case receipt
          when Receipt
            receipt
          when Hash
            Receipt.from_h(receipt)
          when String
            Receipt.load(receipt)
          else
            raise ArgumentError, "receipt must be a Receipt, Hash, or path"
          end

        new(archive, receipt_object).reconcile
      end

      # Convenience counterpart of {#reconcile!} accepting the same sources as
      # {.reconcile}.
      def self.reconcile!(books:, receipt:)
        outcome = reconcile(books: books, receipt: receipt)
        raise Succession::IncompatibleHistory.new(outcome) if outcome.incompatible?

        outcome
      end

      def reconcile
        resolutions = @receipt.query_entries.map { |entry| resolve_entry(entry) }

        unmatched = resolutions.select { |resolution| resolution.status == :unmatched }
        return Succession::Incompatible.from_resolutions(unmatched, @receipt) if unmatched.any?

        ambiguous = resolutions.select { |resolution| resolution.status == :ambiguous }
        return build_ambiguous(ambiguous, resolutions) if ambiguous.any?

        Succession::Adopted.new(archive: @archive, resolutions: resolutions, receipt: @receipt)
      end

      # Reconcile and raise {Succession::IncompatibleHistory} when no
      # compatible succession exists. Ambiguity is a valid answer and is
      # returned with its two alternatives.
      def reconcile!
        outcome = reconcile
        raise Succession::IncompatibleHistory.new(outcome) if outcome.incompatible?

        outcome
      end

      private

      def resolve_entry(entry)
        recorded = Array(entry.result)
        candidates = @archive.books.filter_map { |book| candidate_for(book, entry, recorded) }

        groups =
          candidates.group_by(&:signature).map { |signature, group_candidates|
            {
              signature: signature,
              books: group_candidates.map(&:book),
              types: group_candidates.first.types
            }
          }

        status =
          if candidates.empty?
            :unmatched
          elsif groups.size > 1
            :ambiguous
          elsif candidates.size == 1
            :unique
          else
            :common
          end

        Resolution.new(entry: entry, candidates: candidates, groups: groups, status: status)
      end

      def candidate_for(book, entry, recorded)
        types = execute_on(book, entry.action)
        return nil unless types.map(&:to_s) == recorded

        signature = types.map { |type| Book.fingerprint_type(type) }
        Candidate.new(book: book, types: types, signature: signature)
      end

      def execute_on(book, action)
        key, spec = action.first
        case key.to_s
        when "type_for", "of"
          book.type_for(spec)
        when "[]"
          query = spec.is_a?(Hash) && spec.key?("regexp") ? Regexp.new(spec["regexp"]) : spec
          book[query]
        else
          raise ArgumentError, "Unknown receipt action #{action.inspect}"
        end
      end

      def build_ambiguous(ambiguous, resolutions)
        candidate_books =
          ambiguous.flat_map(&:candidate_books).uniq { |book| book.id }
                  .sort_by { |book| @archive.books.index(book) || 0 }

        alternatives = candidate_books.map do |book|
          alternative_archive = Archive.new(id: "alternative-#{book.id}", books: [book])
          divergence = ambiguous.map { |resolution| divergence_for(resolution, book) }

          Succession::Alternative.new(
            label: book.id,
            book: book,
            archive: alternative_archive,
            evidence: ambiguous.map { |resolution|
              {
                "seq" => resolution.entry.seq,
                "checkpoint" => resolution.entry.meta["checkpoint"],
                "action" => resolution.entry.action
              }
            },
            divergence: divergence
          )
        end

        Succession::Ambiguous.new(
          alternatives: alternatives,
          resolutions: resolutions,
          receipt: @receipt
        )
      end

      def divergence_for(resolution, book)
        candidate = resolution.candidates.find { |candidate| candidate.book.id == book.id }
        {
          "seq" => resolution.entry.seq,
          "action" => resolution.entry.action,
          "recorded" => resolution.entry.result,
          "counter" => book.id,
          "returned" => candidate ? candidate.types.map(&:to_h) : []
        }
      end
    end

    # Disposition of a succession reconstruction.
    module Succession
      class Outcome
        attr_reader :receipt

        def status
          raise NotImplementedError
        end

        def to_h
          raise NotImplementedError
        end

        def to_json(*args)
          JSON.pretty_generate(to_h, *args)
        end

        def write(path)
          File.write(path, to_json)
          path
        end

        def adopted?
          false
        end

        def ambiguous?
          false
        end

        def incompatible?
          false
        end
      end

      # Unique evidenced common history: the canonical {Archive} is the
      # compatible successor; shared physical records are stored once and all
      # occurrence numbers remain on their books.
      class Adopted < Outcome
        attr_reader :archive, :resolutions, :evidence

        def initialize(archive:, resolutions: [], receipt: nil)
          @archive = archive
          @resolutions = resolutions
          @receipt = receipt
          @evidence = resolutions.map(&:evidence_h)
        end

        def status
          "adopted"
        end

        def adopted?
          true
        end

        def to_h
          {
            "status" => "adopted",
            "reason" => "Every recorded action has a unique evidenced history; " \
                        "identical shared definitions are stored once.",
            "archive" => archive.to_h,
            "evidence" => evidence
          }
        end
      end

      # One complete, independently reopenable interpretation of an ambiguous
      # receipt, backed by one counter's complete book.
      class Alternative
        attr_reader :label, :book, :archive, :evidence, :divergence

        def initialize(label:, book:, archive:, evidence: [], divergence: [])
          @label = label
          @book = book
          @archive = archive
          @evidence = evidence
          @divergence = divergence
        end

        # Write the complete catalog and archive records under +dir+.
        def write_to(dir)
          Dir.mkdir(dir) unless Dir.exist?(dir)

          catalog_path = File.join(dir, "alternative-#{label}.json")
          archive_path = File.join(dir, "alternative-#{label}-archive.json")
          book.write_catalog(catalog_path)
          archive.write_records(archive_path)
          { "catalog" => catalog_path, "archive" => archive_path }
        end

        def to_h
          {
            "label" => label,
            "book_id" => book.id,
            "complete_catalog" => book.types.map(&:to_h),
            "archive" => archive.to_h,
            "evidence" => evidence,
            "divergence" => divergence
          }
        end
      end

      # No unique attribution exists: exactly two complete reopenable
      # alternatives are provided.
      class Ambiguous < Outcome
        attr_reader :alternatives, :resolutions, :questions

        def initialize(alternatives:, resolutions: [], receipt: nil)
          @alternatives = alternatives
          @resolutions = resolutions
          @receipt = receipt
          @questions = resolutions
            .select { |resolution| resolution.status == :ambiguous }
            .map(&:question_h)
        end

        def status
          "ambiguous"
        end

        def ambiguous?
          true
        end

        def write_alternatives(dir)
          alternatives.map { |alternative| alternative.write_to(dir) }
        end

        def to_h
          {
            "status" => "ambiguous",
            "reason" => "The receipt determines the returned values but not the counter; " \
                        "two complete reopenable histories fit.",
            "questions" => questions,
            "alternatives" => alternatives.map(&:to_h)
          }
        end
      end

      # No opened book can reproduce the recorded history; there is no
      # compatible succession path.
      class Incompatible < Outcome
        attr_reader :reasons

        def initialize(reasons:, receipt: nil)
          @reasons = reasons
          @receipt = receipt
        end

        def status
          "incompatible"
        end

        def incompatible?
          true
        end

        def to_h
          {
            "status" => "incompatible",
            "reason" => "No compatible succession path exists for the recorded receipt.",
            "reasons" => reasons
          }
        end

        def self.from_resolutions(resolutions, receipt = nil)
          reasons = resolutions.map { |resolution|
            entry = resolution.entry
            {
              "seq" => entry.seq,
              "checkpoint" => entry.meta["checkpoint"],
              "action" => entry.action,
              "expected" => entry.result,
              "reason" => "No opened book reproduces the recorded result from its own classification."
            }
          }
          new(reasons: reasons, receipt: receipt)
        end
      end

      # Raised by {Reconciler#reconcile!} for an incompatible history.
      class IncompatibleHistory < StandardError
        attr_reader :outcome

        def initialize(outcome)
          @outcome = outcome
          super("No compatible succession: #{outcome.reasons.map { |reason| reason["reason"] }.join("; ")}")
        end
      end
    end

    # The long classification ledger. Verified books are cached and are not
    # read again when a single independent category is appended. A manifest
    # records verified book fingerprints for audit.
    class Ledger
      attr_reader :archive, :manifest_path

      def initialize(archive: nil, manifest_path: nil)
        @archive = archive || Archive.new(id: "long-ledger")
        @manifest_path = manifest_path
        @verified_sources = {}
        @source_book_ids = {}
        @manifest = load_manifest
      end

      # Open every JSON/YAML book in +dir+ once and record a manifest.
      def self.open(dir, manifest_path: nil, receipt: nil)
        ledger = new(
          archive: Archive.new(id: "long-ledger", receipt: receipt),
          manifest_path: manifest_path
        )
        Archive.open(dir).books.each { |book| ledger.add_book(book) }
        ledger.save_manifest if manifest_path
        ledger
      end

      # Add a book source. A path already verified in this ledger is returned
      # from the cache without reading it again.
      def add_book(source, id: nil)
        if source.is_a?(String)
          path = File.expand_path(source)
          if @verified_sources.key?(path)
            return @archive.book(@source_book_ids[path])
          end

          book = @archive.add_book(path, id: id)
          @verified_sources[path] = true
          @source_book_ids[path] = book.id
          update_manifest(path, book)
          save_manifest if @manifest_path
          book
        else
          @archive.add_book(source, id: id)
        end
      end

      # Append one independent category as a new synthetic book (no source file
      # is read and no other book is reopened).
      def add_category(content_type, extensions, **attributes)
        record = {
          "content-type" => content_type,
          "extensions" => Array(extensions)
        }.merge(attributes)
        book = Book.from_records([record], id: "category-#{@archive.books.size + 1}", name: content_type)
        @archive.add_book(book)
        @archive.receipt.record(
          "category",
          action: { "add_category" => content_type, "extensions" => Array(extensions) },
          result: { "book_id" => book.id, "entries" => book.entries.size },
          provenance: book.entries.map(&:ref)
        )
        book
      end

      def read_burden
        @archive.receipt.stats
      end

      def verified?(source)
        source.is_a?(String) && @verified_sources.key?(File.expand_path(source))
      end

      def manifest
        @manifest.dup
      end

      def save_manifest(path = @manifest_path)
        return nil unless path

        File.write(path, JSON.pretty_generate(@manifest))
        path
      end

      private

      def load_manifest
        return {} unless @manifest_path && File.exist?(@manifest_path)

        JSON.parse(File.read(@manifest_path))
      rescue JSON::ParserError
        {}
      end

      def update_manifest(path, book)
        @manifest[path] = {
          "id" => book.id,
          "fingerprint" => book.fingerprint,
          "bytes" => book.io["bytes"],
          "records" => book.io["records"],
          "verified_at" => Time.now.utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        }
      end
    end
  end

  # Convenience constants for callers that prefer the top-level namespace.
  Book = Types::Book
  Archive = Types::Archive
  Receipt = Types::Receipt
  Reconciler = Types::Reconciler
  Ledger = Types::Ledger
  Succession = Types::Succession
  Books = Types::Books
end
