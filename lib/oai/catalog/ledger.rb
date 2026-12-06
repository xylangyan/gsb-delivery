require 'set'

module OAI
  module Catalog
    # One observation of a member in one archived response. `status` is :live or
    # :deleted, and `evidence` carries the response path and 1-based line/column
    # of the original OAI `<header>`.
    Observation = Struct.new(:identifier, :library, :set_spec, :metadata_prefix,
                             :generation, :scope, :status, :page_id, :path,
                             :line, :column, :datestamp, :received_at, :request_token,
                             keyword_init: true) do
      def location
        "#{path}:#{line}:#{column}"
      end

      def live?
        status == :live
      end

      def deleted?
        status == :deleted
      end
    end

    # A proven deletion. `scope` is :library for an effective deleted header and
    # :set_format for an absence from every possible completed chain.
    DeletionEvent = Struct.new(:identifier, :library, :set_spec, :metadata_prefix,
                               :generation, :scope, :kind, :evidence, :note,
                               :received_at, keyword_init: true) do
      def library_wide?
        scope == :library
      end
    end

    Conflict = Struct.new(:identifier, :library, :set_spec, :metadata_prefix,
                          :generation, :kind, :evidence, :note, :resolved,
                          keyword_init: true) do
      def resolved?
        !!resolved
      end
    end

    Coverage = Struct.new(:library, :set_spec, :metadata_prefix, :generation,
                          :scope, :complete, :chains, :dangling, :note,
                          :received_at, keyword_init: true) do
      def key
        [library, set_spec, metadata_prefix, generation, scope]
      end

      def complete?
        complete
      end

      def proves_absence?
        scope == :full && complete
      end
    end

    CatalogueEntry = Struct.new(:identifier, :library, :set_spec, :metadata_prefix,
                                :generation, :status, :evidence, :note,
                                keyword_init: true) do
      def present?
        status == :present
      end
    end

    # The reconciling ledger. Feed it archived pages and signed page tags; ask
    # it for the current catalogue and a human-readable report.
    #
    # Reconciliation rules, in order:
    # * only a full harvest that runs from a first page through real
    #   resumptionToken values to a terminal page proves coverage of that
    #   (library, set, format) range;
    # * a live header is positive evidence of a member's presence, and an
    #   effective deleted header applies across the whole library;
    # * an absence proves removal only when every possible completed chain for
    #   the range excludes the member; if one possible chain includes it and
    #   another excludes it, the member stays pending with both pieces of
    #   evidence;
    # * the greatest publication generation wins; a late lower-generation live
    #   header cannot undo a higher-generation deletion;
    # * at the same generation, live and deleted evidence conflicts instead of
    #   one silently winning;
    # * a completed range or an independent library stands on its own evidence
    #   even after an upstream chain is corrected;
    # * pages and attestations are deduplicated, so replaying a chain is
    #   idempotent.
    class Ledger
      attr_reader :pages, :attestations

      def initialize
        @pages = {}
        @page_order = []
        @attestations = []
        @attestation_keys = Set.new
        @cached = nil
      end

      def add_page(page)
        invalidate
        if @pages.key?(page.uid)
          existing = @pages[page.uid]
          existing.add_location(page.path)
          return existing
        end
        @pages[page.uid] = page
        @page_order << page.uid
        page
      end

      def add_attestation(attestation)
        invalidate
        key = attestation_key(attestation)
        return attestation if @attestation_keys.include?(key)
        @attestation_keys << key
        @attestations << attestation
        attestation
      end

      def ingest_page(manifest, base_dir: nil)
        add_page(Page.from_manifest(manifest, base_dir: base_dir))
      end

      def ingest_attestation(manifest)
        add_attestation(Attestation.from_manifest(manifest))
      end

      def all_pages
        @page_order.map { |uid| @pages[uid] }
      end

      # --- attestations ----------------------------------------------------

      # Returns [target_page, error_note]. A tag may name a page id, a digest,
      # or (only when unambiguous) a request token.
      def resolve_target(attestation)
        if attestation.page
          matches = all_pages.select { |page| page.page_id == attestation.page }
          return [matches.first, nil] if matches.size == 1
          if matches.empty?
            return [nil, "attestation #{attestation.attestation_id} names unknown page " \
                         "#{attestation.page}"]
          end
          return [nil, "attestation #{attestation.attestation_id} matches #{matches.size} " \
                       'responses']
        end

        if attestation.digest
          matches = all_pages.select { |page| page.digest == attestation.digest }
          return [matches.first, nil] if matches.size == 1
          return [nil, "attestation #{attestation.attestation_id} digest matches " \
                       "#{matches.size} responses"]
        end

        if attestation.token
          matches = all_pages.select { |page| page.request_token == attestation.token }
          return [matches.first, nil] if matches.size == 1
          if matches.size > 1
            return [nil, "attestation #{attestation.attestation_id} token " \
                         "#{attestation.token} matches #{matches.size} divergent responses; " \
                         'name a page id or digest']
          end
          return [nil, "attestation #{attestation.attestation_id} token " \
                       "#{attestation.token} matches no archived response"]
        end

        [nil, "attestation #{attestation.attestation_id} names no page"]
      end

      def revoked_page_ids
        @revoked_page_ids ||= begin
          ids = Set.new
          @revocation_errors = []
          @attestations.each do |attestation|
            next unless attestation.revoked?
            page, note = resolve_target(attestation)
            if page
              ids << page.page_id
            else
              @revocation_errors << [attestation, note]
            end
          end
          ids
        end
      end

      def replacement_page_ids
        @replacement_page_ids ||= @attestations.filter_map { |a| a.replacement }.to_set
      end

      def eligible?(page)
        !revoked_page_ids.include?(page.page_id)
      end

      def eligible_pages
        all_pages.select { |page| eligible?(page) }
      end

      def revocation_errors
        revoked_page_ids
        @revocation_errors || []
      end

      def valid_confirmations
        @valid_confirmations ||= @attestations.select(&:valid).filter_map do |attestation|
          page, _note = resolve_target(attestation)
          page ? [attestation, page] : nil
        end
      end

      # --- analysis --------------------------------------------------------

      def coverage
        analyse[:coverage]
      end

      def entries
        analyse[:entries]
      end

      # The current catalogue contains only members with positive, winning
      # live evidence. Deleted and pending members are reported separately.
      def catalogue
        entries.select(&:present?)
      end

      alias holdings catalogue

      def removed
        entries.select { |entry| entry.status == :deleted }
      end

      def conflicts
        analyse[:conflicts]
      end

      def resolved_conflicts
        analyse[:resolved]
      end

      def report
        analyse[:report]
      end

      def analyse
        return @cached if @cached
        @cached = build_analysis
      end

      private

      def invalidate
        @cached = nil
        @scope_data = nil
        @revoked_page_ids = nil
        @replacement_page_ids = nil
        @revocation_errors = nil
        @valid_confirmations = nil
      end

      def attestation_key(attestation)
        [attestation.attestation_id, attestation.page, attestation.token,
         attestation.digest, attestation.revoked, attestation.replacement,
         attestation.valid]
      end

      def build_analysis
        eligible = eligible_pages
        groups = eligible.group_by(&:group_key)

        coverage = []
        group_data = {}

        groups.each do |key, group_pages|
          data = analyse_group(key, group_pages)
          group_data[key] = data
          coverage << data[:coverage]
        end

        observations = collect_observations(eligible)
        deletions = collect_explicit_deletions(observations)
        conflicts = []
        absence_deletions = []

        scope_data.each do |_key, data|
          newest = data[:newest_complete_full]
          newest_group = data[:newest_complete_full_group]
          next unless newest && newest_group

          analyse_absences(newest_group, newest,
                           observations, absence_deletions, conflicts)
          data[:pre_revocation] = pre_revocation_groups(newest)
        end

        keyed = build_keyed_evidence(observations, deletions, absence_deletions, conflicts)
        entries, conflict_records, resolved_records = reconcile(keyed)
        @late_notes = late_notes_for(keyed)
        @attestation_notes = attestation_notes

        {
          coverage: coverage,
          entries: entries,
          conflicts: conflict_records,
          resolved: resolved_records,
          report: build_report(coverage, entries, conflict_records, resolved_records,
                               group_data, pre_revocation_summary)
        }
      end

      # What the newest completed full harvest for a scope would prove without
      # any page tags: used to say which conclusions depended on an
      # attestation. Each entry is [identifier, status, chains].
      def pre_revocation_groups(coverage)
        raw_pages = all_pages.select do |page|
          page.evidence_key == [coverage.library, coverage.set_spec,
                                coverage.metadata_prefix] &&
            page.generation == coverage.generation && page.scope == :full
        end
        chains = dedupe_chains(
          raw_pages.select(&:first_page?).flat_map do |first|
            complete_chains(first, raw_pages)
          end
        )

        universe = raw_pages.flat_map(&:headers)
                            .reject { |h| h[:status].to_s == 'deleted' }
                            .map { |h| h[:identifier] }.uniq
        present_by_chain = chains.map do |chain|
          chain.flat_map do |page|
            page.headers.reject { |h| h[:status].to_s == 'deleted' }
                        .map { |h| h[:identifier] }
          end.uniq
        end
        in_all = present_by_chain.reduce { |memo, ids| memo & ids } || []
        in_some = present_by_chain.flatten.uniq
        {absent: universe - in_some, split: in_some - in_all, chains: chains, in_all: in_all}
      end

      def pre_revocation_summary
        @scope_data.values.filter_map do |data|
          next unless data[:pre_revocation]
          data[:pre_revocation].merge(coverage: data[:newest_complete_full])
        end
      end

      def scope_data
        return @scope_data if @scope_data
        @scope_data = {}
        eligible_pages.group_by(&:evidence_key).each do |key, scope_pages|
          generations = scope_pages.group_by { |page| [page.generation, page.scope] }
          data = {pages: scope_pages, generations: {}, coverage: [],
                  observations: scope_pages.flat_map(&:headers)}
          generations.each do |(generation, scope), group_pages|
            group = analyse_group([key[0], key[1], key[2], generation, scope], group_pages)
            data[:generations][[generation, scope]] = group
            data[:coverage] << group[:coverage]
          end
          data[:coverage].sort_by! { |fact| [fact.generation, fact.scope == :full ? 0 : 1] }
          full = data[:generations].select { |(_g, scope), _| scope == :full }
          complete = full.select { |_k, group| group[:coverage].complete? }
          data[:newest_complete_full] = if complete.empty?
                                          nil
                                        else
                                          complete.max_by { |(generation, _), _| generation }.last[:coverage]
                                        end
          data[:newest_complete_full_group] = if complete.empty?
                                                nil
                                              else
                                                complete.max_by { |(generation, _), _| generation }.last
                                              end
          @scope_data[key] = data
        end
        @scope_data
      end

      def analyse_group(key, group_pages)
        library, set_spec, prefix, generation, scope = key
        firsts = group_pages.select(&:first_page?)
        chains = firsts.flat_map do |first|
          complete_chains(first, group_pages)
        end
        chains = dedupe_chains(chains)
        dangling = dangling_chains(firsts, group_pages)

        coverage = Coverage.new(
          library: library, set_spec: set_spec, metadata_prefix: prefix,
          generation: generation, scope: scope,
          complete: !chains.empty?,
          chains: chains,
          dangling: dangling,
          received_at: group_pages.map(&:received_at).compact.max,
          note: scope == :partial ? 'partial increment: no coverage proof' : nil
        )
        { key: key, pages: group_pages, firsts: firsts, chains: chains,
          dangling: dangling, coverage: coverage,
          observations: group_pages.flat_map(&:headers) }
      end

      # Every walk from a first page along evidenced next tokens to a page that
      # emits no token. A walk that reaches a token with no archived response,
      # or revisits a page, is not complete.
      def complete_chains(first, group_pages)
        results = []
        walk_chain(first, [first], Set.new([first.uid]), group_pages, results)
        results
      end

      def walk_chain(page, path, seen, group_pages, results)
        if page.terminal?
          results << path
          return
        end
        token = page.next_token
        successors = group_pages.select do |candidate|
          candidate.request_token == token && !seen.include?(candidate.uid)
        end
        return if successors.empty?
        successors.each do |successor|
          walk_chain(successor, path + [successor], seen + [successor.uid],
                     group_pages, results)
        end
      end

      def dangling_chains(firsts, group_pages)
        results = []
        firsts.each do |first|
          walk_dangling(first, [first], Set.new([first.uid]), group_pages, results)
        end
        results
      end

      def walk_dangling(page, path, seen, group_pages, results)
        return if page.terminal?
        token = page.next_token
        successors = group_pages.select do |candidate|
          candidate.request_token == token && !seen.include?(candidate.uid)
        end
        if successors.empty?
          results << {chain: path, missing_token: token}
          return
        end
        successors.each do |successor|
          walk_dangling(successor, path + [successor], seen + [successor.uid],
                        group_pages, results)
        end
      end

      def dedupe_chains(chains)
        seen = {}
        chains.each do |chain|
          key = chain.map(&:uid)
          seen[key] ||= chain
        end
        seen.values
      end

      def collect_observations(pages)
        observations = []
        pages.each do |page|
          page.headers.each do |header|
            identifier = header[:identifier]
            next if identifier.nil? || identifier.empty?
            observations << Observation.new(
              identifier: identifier,
              library: page.library,
              set_spec: page.set_spec,
              metadata_prefix: page.metadata_prefix,
              generation: page.generation,
              scope: page.scope,
              status: header[:status].to_s == 'deleted' ? :deleted : :live,
              page_id: page.page_id,
              path: page.path,
              line: header[:line],
              column: header[:column],
              datestamp: header[:datestamp],
              received_at: page.received_at,
              request_token: page.request_token
            )
          end
        end
        # Replaying the same archived response must not duplicate evidence.
        observations.uniq { |o| [o.page_id, o.identifier, o.status, o.line, o.column] }
      end

      def collect_explicit_deletions(observations)
        observations.select(&:deleted?).map do |observation|
          DeletionEvent.new(
            identifier: observation.identifier,
            library: observation.library,
            set_spec: observation.set_spec,
            metadata_prefix: observation.metadata_prefix,
            generation: observation.generation,
            scope: :library,
            kind: :header,
            evidence: [observation],
            received_at: observation.received_at,
            note: 'effective deleted header applies throughout the library'
          )
        end
      end

      # For a completed full range, compare each historically seen member with
      # every possible chain. All chains omitting it prove removal; a split
      # verdict stays as a conflict carrying both pieces of evidence.
      def analyse_absences(data, coverage, observations, absence_deletions, conflicts)
        universe = observations.select do |observation|
          observation.library == coverage.library &&
            observation.set_spec == coverage.set_spec &&
            observation.metadata_prefix == coverage.metadata_prefix &&
            observation.generation <= coverage.generation &&
            observation.live?
        end.map(&:identifier).uniq

        chains = data[:chains]
        present_by_chain = chains.map do |chain|
          chain.flat_map do |page|
            page.headers.select { |h| h[:status].to_s != 'deleted' }
                      .map { |h| h[:identifier] }
          end.uniq
        end

        present_in_all = present_by_chain.reduce { |memo, ids| memo & ids } || []
        present_in_some = present_by_chain.flatten.uniq
        omitted_by_all = universe - present_in_some
        split = present_in_some - present_in_all

        omitted_by_all.each do |identifier|
          evidence = chains.map(&:last)
          absence_deletions << DeletionEvent.new(
            identifier: identifier,
            library: coverage.library,
            set_spec: coverage.set_spec,
            metadata_prefix: coverage.metadata_prefix,
            generation: coverage.generation,
            scope: :set_format,
            kind: :absence,
            evidence: evidence,
            received_at: coverage.received_at,
            note: "no coverage chain that fully reached a terminal page lists it " \
                  "in #{coverage.set_spec}/#{coverage.metadata_prefix}"
          )
        end

        split.each do |identifier|
          containing = chains.select { |chain| observation_for(chain, identifier) }
          omitting = chains.reject { |chain| observation_for(chain, identifier) }
          evidence = containing.map { |chain| observation_for(chain, identifier) }.compact
          evidence += omitting.map do |chain|
            {kind: :omission, chain: chain, note: 'possible completed chain omits the member'}
          end
          conflicts << Conflict.new(
            identifier: identifier,
            library: coverage.library,
            set_spec: coverage.set_spec,
            metadata_prefix: coverage.metadata_prefix,
            generation: coverage.generation,
            kind: :branch,
            evidence: evidence,
            resolved: false,
            note: 'one possible completed chain contains the member and another omits it'
          )
        end
      end

      def chain_live_ids(chain)
        chain.flat_map do |page|
          page.headers.select { |h| h[:status].to_s != 'deleted' }
                    .map { |h| h[:identifier] }
        end
      end

      def observation_for(chain, identifier)
        chain.each do |page|
          header = page.headers.find { |h| h[:identifier] == identifier }
          next unless header
          return Observation.new(
            identifier: identifier,
            library: page.library,
            set_spec: page.set_spec,
            metadata_prefix: page.metadata_prefix,
            generation: page.generation,
            scope: page.scope,
            status: header[:status].to_s == 'deleted' ? :deleted : :live,
            page_id: page.page_id,
            path: page.path,
            line: header[:line],
            column: header[:column],
            datestamp: header[:datestamp],
            received_at: page.received_at,
            request_token: page.request_token
          )
        end
        nil
      end

      # Combine observations, deletions, absence deletions, and branch
      # conflicts per (library, set, format, identifier). Explicit deletions
      # are library-wide and therefore fan out to every seen format in the
      # library.
      def build_keyed_evidence(observations, deletions, absence_deletions, conflicts)
        keys = {}

        observations.select(&:live?).each do |observation|
          key = [observation.library, observation.set_spec, observation.metadata_prefix,
                 observation.identifier]
          keys[key] ||= new_evidence_bucket
          keys[key][:presence] << observation
        end

        absence_deletions.each do |deletion|
          key = [deletion.library, deletion.set_spec, deletion.metadata_prefix,
                 deletion.identifier]
          keys[key] ||= new_evidence_bucket
          keys[key][:deletion] << deletion
        end

        conflicts.each do |conflict|
          key = [conflict.library, conflict.set_spec, conflict.metadata_prefix,
                 conflict.identifier]
          keys[key] ||= new_evidence_bucket
          keys[key][:conflict] << conflict
        end

        # Explicit deleted headers apply throughout the library: add the event
        # to every observed (set, format) in that library where the identifier
        # was ever seen. The deleting response's own range is always included.
        deletions.each do |deletion|
          key = [deletion.library, deletion.set_spec, deletion.metadata_prefix,
                 deletion.identifier]
          keys[key] ||= new_evidence_bucket
          keys[key][:deletion] << deletion

          seen = observations.select do |observation|
            observation.library == deletion.library &&
              observation.identifier == deletion.identifier
          end
          seen.each do |observation|
            key = [observation.library, observation.set_spec,
                   observation.metadata_prefix, observation.identifier]
            keys[key] ||= new_evidence_bucket
            keys[key][:deletion] << deletion
          end
        end

        keys
      end

      def new_evidence_bucket
        {presence: [], deletion: [], conflict: []}
      end

      def reconcile(keyed)
        entries = []
        conflicts_out = []
        resolved_conflicts = []

        keyed.each do |key, evidence|
          library, set_spec, format, identifier = key
          presence = evidence[:presence]
          deletions = evidence[:deletion]
          branch_conflicts = evidence[:conflict]

          max_presence = presence.max_by(&:generation)
          max_deletion = deletions.max_by(&:generation)
          max_conflict = branch_conflicts.max_by(&:generation)

          max_presence_gen = max_presence&.generation
          deletion_gen = max_deletion&.generation
          conflict_gen = max_conflict&.generation

          leading_gen = [max_presence_gen, deletion_gen, conflict_gen].compact.max
          next if leading_gen.nil?

          at_gen = []
          at_gen << :presence if max_presence_gen == leading_gen
          at_gen << :deletion if deletion_gen == leading_gen
          at_gen << :conflict if conflict_gen == leading_gen

          status =
            if at_gen.include?(:conflict)
              :conflict
            elsif at_gen.include?(:deletion) && at_gen.include?(:presence)
              :conflict
            elsif at_gen.include?(:deletion)
              :deleted
            else
              :present
            end

          if status == :conflict
            conflict = Conflict.new(
              identifier: identifier,
              library: library,
              set_spec: set_spec,
              metadata_prefix: format,
              generation: leading_gen,
              kind: at_gen.include?(:conflict) ? :branch : :generation_tie,
              evidence: conflict_evidence(presence, deletions, branch_conflicts,
                                          leading_gen),
              resolved: false,
              note: conflict_note(at_gen)
            )
            conflicts_out << conflict
            entries << CatalogueEntry.new(
              identifier: identifier, library: library, set_spec: set_spec,
              metadata_prefix: format, generation: leading_gen,
              status: :conflict, evidence: conflict.evidence, note: conflict.note
            )
            next
          end

          if status == :deleted
            note = deletion_gen == leading_gen ? max_deletion.note : nil
            entries << CatalogueEntry.new(
              identifier: identifier, library: library, set_spec: set_spec,
              metadata_prefix: format, generation: leading_gen,
              status: :deleted, evidence: max_deletion, note: note
            )
            record_resolution(resolved_conflicts, library, set_spec, format,
                              identifier, presence, deletions, branch_conflicts,
                              :deleted, leading_gen)
            next
          end

          # present
          note = nil
          if max_deletion && deletion_gen < leading_gen
            note = "higher-generation live evidence (generation #{leading_gen}) " \
                   "outweighs deletion at generation #{deletion_gen}"
          elsif max_conflict && conflict_gen < leading_gen
            note = "higher-generation live evidence (generation #{leading_gen}) " \
                   "supersedes the generation-#{conflict_gen} branch conflict"
          end
          entries << CatalogueEntry.new(
            identifier: identifier, library: library, set_spec: set_spec,
            metadata_prefix: format, generation: leading_gen,
            status: :present, evidence: max_presence, note: note
          )
          record_resolution(resolved_conflicts, library, set_spec, format,
                            identifier, presence, deletions, branch_conflicts,
                            :present, leading_gen)
        end

        [entries.sort_by { |e| [e.library, e.set_spec, e.metadata_prefix, e.identifier] },
         conflicts_out.sort_by { |c| [c.library, c.set_spec, c.metadata_prefix, c.identifier] },
         resolved_conflicts]
      end

      # Keep superseded disagreements in the audit trail: a generation-tie or
      # split that a higher generation has since resolved still explains why
      # the member was once pending.
      def record_resolution(resolved_out, library, set_spec, format, identifier,
                            presence, deletions, branch_conflicts, final_status,
                            leading_gen)
        generations = (presence.map(&:generation) & deletions.map(&:generation))
        generations += branch_conflicts.map(&:generation)
        generations = generations.uniq.select { |generation| generation < leading_gen }

        generations.each do |generation|
          evidence = []
          branch_conflicts.select { |c| c.generation == generation }.each do |conflict|
            evidence << conflict
          end
          if presence.any? { |o| o.generation == generation } &&
             deletions.any? { |o| o.generation == generation }
            evidence << presence.find { |o| o.generation == generation }
            evidence << deletions.find { |o| o.generation == generation }
          end
          next if evidence.empty?

          note = case final_status
                 when :present
                   "generation #{leading_gen} live evidence restored the member"
                 when :deleted
                   "superseded by effective deletion at generation #{leading_gen}"
                 end
          resolved_out << Conflict.new(
            identifier: identifier, library: library, set_spec: set_spec,
            metadata_prefix: format, generation: generation,
            kind: :superseded, evidence: evidence, resolved: true, note: note
          )
        end
      end

      # Record late, lower-generation live evidence that arrives after a
      # higher-generation deletion: it is noted but never revives the member.
      # Record a lower-generation live header that reached the union library
      # only after the deletion was already current. A same-day, late lower
      # generation never revives the member; the note names both responses.
      def late_notes_for(keyed)
        notes = []
        keyed.each do |key, evidence|
          library, set_spec, format, identifier = key
          presence = evidence[:presence]
          deletions = evidence[:deletion]
          next if presence.empty? || deletions.empty?
          max_deletion = deletions.max_by(&:generation)
          deletion_observation = max_deletion.evidence.find { |e| e.is_a?(Observation) }
          deletion_time = parse_time(max_deletion.received_at) ||
                         parse_time(deletion_observation&.received_at)
          presence.each do |observation|
            next unless observation.generation < max_deletion.generation
            observation_time = parse_time(observation.received_at)
            next unless observation_time && deletion_time
            next unless observation_time > deletion_time
            notes << "#{library}/#{set_spec}/#{format} #{identifier}: late live header " \
                     "generation #{observation.generation} at " \
                     "#{observation.path}:#{observation.line}:#{observation.column} " \
                     "(received #{observation.received_at}) cannot undo deletion at " \
                     "generation #{max_deletion.generation} " \
                     "(received #{max_deletion.received_at})#{datestamp_note(observation, deletion_observation)}"
          end
        end
        notes
      end

      def parse_time(value)
        return nil unless value
        Time.iso8601(value.to_s)
      rescue ArgumentError
        nil
      end

      def datestamp_note(observation, deletion_observation)
        return '' unless observation && deletion_observation
        return '' unless observation.datestamp == deletion_observation.datestamp
        "; protocol datestamps are equal (#{observation.datestamp}), so arrival order decides"
      end

      def conflict_evidence(presence, deletions, branch_conflicts, generation)
        evidence = []
        branch_conflicts.select { |c| c.generation == generation }.each do |conflict|
          evidence.concat(conflict.evidence)
        end
        if (p = presence.find { |o| o.generation == generation })
          evidence << {kind: :tie, observation: p} unless duplicate_header_evidence?(evidence, p)
        end
        if (d = deletions.find { |o| o.generation == generation })
          evidence << {kind: :deletion, deletion: d}
        end
        evidence
      end

      def duplicate_header_evidence?(evidence, observation)
        evidence.any? do |item|
          item.is_a?(Observation) && item.path == observation.path &&
            item.line == observation.line && item.column == observation.column
        end
      end

      def conflict_note(at_gen)
        if at_gen.include?(:conflict)
          'possible completed chains disagree: one contains the member, another omits it'
        else
          'live and deleted evidence at the same generation conflict; protocol datestamps ' \
            'do not order events within the same day'
        end
      end

      # Report --------------------------------------------------------------

      def build_report(coverage, entries, conflicts, resolved, group_data, pre_revocation)
        lines = []
        lines << 'Coverage'
        coverage.each do |fact|
          lines << coverage_line(fact, group_data[fact.key])
        end

        lines << ''
        lines << 'Catalogue (confirmed holdings)'
        present = entries.select(&:present?)
        if present.empty?
          lines << '- none'
        else
          present.each do |entry|
            location = citation(entry.evidence)
            lines << "- #{entry.library}/#{entry.set_spec}/#{entry.metadata_prefix} " \
                     "#{entry.identifier} (generation #{entry.generation}) " \
                     "#{location}#{suffix(entry.note)}"
          end
        end

        lines << ''
        lines << 'Removed'
        removed = entries.select { |entry| entry.status == :deleted }
        if removed.empty?
          lines << '- none'
        else
          removed.each do |entry|
            locations = deletion_locations(entry.evidence)
            lines << "- #{entry.library}/#{entry.set_spec}/#{entry.metadata_prefix} " \
                     "#{entry.identifier} (generation #{entry.generation}) " \
                     "#{locations.join(', ')}#{suffix(entry.note)}"
          end
        end

        lines << ''
        lines << 'Pending verification / conflicts'
        if conflicts.empty?
          lines << '- none'
        else
          conflicts.each do |conflict|
            lines << "- #{conflict.library}/#{conflict.set_spec}/" \
                     "#{conflict.metadata_prefix} #{conflict.identifier} " \
                     "(generation #{conflict.generation}): #{conflict.note}"
            conflict.evidence.each do |item|
              lines << "    #{evidence_line(item)}"
            end
          end
        end

        unless resolved.empty?
          lines << ''
          lines << 'Earlier evidence now superseded (kept for audit)'
          resolved.each do |item|
            lines << "- #{item.library}/#{item.set_spec}/#{item.metadata_prefix} " \
                     "#{item.identifier} (generation #{item.generation}): #{item.note}"
            item.evidence.each { |evidence| lines << "    #{evidence_line(evidence)}" }
          end
        end
        unless (@late_notes || []).empty?
          lines << ''
          lines << 'Late or ineffective evidence'
          @late_notes.each { |note| lines << "- #{note}" }
        end

        unless attestation_notes.empty?
          lines << ''
          lines << 'Attestations'
          attestation_notes.each { |note| lines << "- #{note}" }
        end

        unless pre_revocation.empty?
          lines << ''
          lines << 'Conclusions that depend on a page tag'
          pre_revocation.each do |data|
            fact = data[:coverage]
            next if fact.nil?
            if data[:absent].empty? && data[:split].empty?
              lines << "- #{fact.library}/#{fact.set_spec}/#{fact.metadata_prefix} " \
                       "generation #{fact.generation}: no conclusion changes; every " \
                       'archived chain agrees'
              next
            end
            details = []
            unless data[:split].empty?
              details << "the archived chains disagreed on #{data[:split].join(', ')}"
            end
            unless data[:absent].empty?
              details << "both archived chains already omitted #{data[:absent].join(', ')}"
            end
            lines << "- #{fact.library}/#{fact.set_spec}/#{fact.metadata_prefix} " \
                     "generation #{fact.generation}: #{details.join('; ')}; " \
                     'one chain is revoked, and the valid replacement chain proves the absences'
          end
        end

        lines.join("\n")
      end

      def coverage_line(fact, data)
        range = "#{fact.library}/#{fact.set_spec}/#{fact.metadata_prefix} " \
                "generation #{fact.generation} " \
                "#{fact.scope == :full ? 'full harvest' : 'partial increment'}"
        if fact.complete?
          if fact.scope == :partial
            citations = fact.chains.map { |chain| chain_citation(chain) }
            "- #{range}: complete increment chain read in full #{citations.join('; ')} " \
              '(no coverage proof: partial increment)'
          else
            citations = fact.chains.map { |chain| chain_citation(chain) }
            "- #{range}: coverage confirmed by #{fact.chains.size} possible complete " \
              "chain#{fact.chains.size == 1 ? '' : 's'} #{citations.join('; ')}"
          end
        elsif fact.scope == :partial
          "- #{range}: no coverage proof (partial increment)"
        else
          dangling = data ? data[:dangling] : []
          detail = if dangling.empty?
                     'a first page was archived, but no real resumptionToken path ' \
                     'reached a terminal page'
                   else
                     dangling.map do |d|
                       chain_citation(d[:chain]) + " -> missing token #{d[:missing_token]}"
                     end.join('; ')
                   end
          "- #{range}: coverage NOT confirmed (#{detail})"
        end
      end

      def chain_citation(chain, with_tokens: true)
        pages = chain.map do |page|
          location = page_location(page)
          next location unless with_tokens
          if page.request_token.nil?
            "#{location} (first page, emits #{page.next_token.inspect})"
          elsif page.next_token.nil?
            "#{location} (request token #{page.request_token.inspect}, terminal page)"
          else
            "#{location} (request token #{page.request_token.inspect}, " \
              "emits #{page.next_token.inspect})"
          end
        end
        pages.join(' -> ')
      end

      # Cite the start of a page. Pages without member headers are still cited
      # by their record element or response date so a proof never points at
      # "no location".
      def page_location(page)
        header = page.headers.first
        return "#{page.path}:#{header[:line]}:#{header[:column]}" if header
        line = page.xml.to_s.lines.index { |l| l.include?('<record') } ||
               page.xml.to_s.lines.index { |l| l.include?('<ListRecords') } || 0
        "#{page.path}:#{line + 1}:1"
      end

      def citation(evidence)
        observation = case evidence
                      when Observation then evidence
                      when Array then evidence.find { |e| e.is_a?(Observation) }
                      else evidence
                      end
        return 'no location' unless observation.respond_to?(:path) && observation.path
        "#{observation.path}:#{observation.line}:#{observation.column}"
      end

      def deletion_location(event)
        case event
        when Observation
          "#{event.path}:#{event.line}:#{event.column}"
        when DeletionEvent
          case event.kind
          when :header
            observation = event.evidence.find { |e| e.is_a?(Observation) }
            "#{observation.path}:#{observation.line}:#{observation.column}"
          when :absence
            pages = event.evidence.select { |e| e.respond_to?(:path) }
            return 'absences recorded at terminal pages' if pages.empty?
            'absent from terminal page' +
              (pages.size == 1 ? ' ' : 's ') +
              pages.map do |page|
                header = page.headers.select { |h| h[:status].to_s != 'deleted' }.first
                if header
                  "#{page.path}:#{header[:line]}:#{header[:column]}"
                else
                  page_location(page)
                end
              end.join(', ')
          end
        end
      end

      def evidence_line(item)
        case item
        when Observation
          "header #{item.status} at #{observation_location(item)}"
        when DeletionEvent
          "deletion: #{deletion_locations(item).join(', ')}#{suffix(item.note)}"
        when Conflict
          "earlier conflict (generation #{item.generation}): #{item.note}"
        when Hash
          evidence_line_hash(item)
        else
          item.inspect
        end
      end

      def evidence_line_hash(item)
        case item[:kind]
        when :header
          observation = item[:observation]
          if observation.nil? && item[:header]
            header = item[:header]
            page = item[:page]
            observation = "#{page ? page.path : 'unknown'}:#{header[:line]}:#{header[:column]}"
          end
          status = observation.respond_to?(:status) ? observation.status : 'live'
          "header #{status} at #{observation_location(observation)}"
        when :omission
          'possible completed chain omits member: ' + chain_citation(item[:chain])
        when :branch_member
          'possible completed chain contains member: ' + chain_citation(item[:chain])
        when :deletion
          deletion = item[:deletion]
          "deletion: #{deletion_locations(deletion).join(', ')}#{suffix(deletion.note)}"
        when :tie
          observation = item[:observation]
          "same-generation live header at #{observation_location(observation)}"
        else
          item.inspect
        end
      end

      def deletion_locations(evidence)
        items = case evidence
                when nil then []
                when Array then evidence
                when DeletionEvent, Observation then [evidence]
                else [evidence]
                end
        items.map { |item| deletion_location(item) }.compact
      end

      def observation_location(observation)
        return 'unknown' if observation.nil?
        if observation.respond_to?(:path) && observation.path
          "#{observation.path}:#{observation.line}:#{observation.column}"
        elsif observation.is_a?(Hash) && observation[:path]
          "#{observation[:path]}:#{observation[:line]}:#{observation[:column]}"
        else
          'unknown'
        end
      end

      def suffix(note)
        note ? " -- #{note}" : ''
      end

      def attestation_notes
        notes = []
        @attestations.each do |attestation|
          page, error = resolve_target(attestation)
          if error
            notes << "unresolved: #{error}"
          end
          if attestation.revoked? && page
            replacement = attestation.replacement ? "replacement #{attestation.replacement}" : 'no replacement'
            notes << "revoked #{page.page_id} (#{page.path}) -> #{replacement}"
          elsif attestation.valid && page
            notes << "confirmed valid #{page.page_id} (#{page.path})"
          end
        end
        notes
      end
    end
  end
end
