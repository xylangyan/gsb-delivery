# encoding: UTF-8

require 'set'
require 'prometheus/client'
require 'prometheus/client/registry'
require 'prometheus/client/formats/text'

module Prometheus
  module Client
    # OfflineMerge plans how several locally archived metric registries are
    # renamed and merged into one native Prometheus::Client::Registry, so that
    # every approved time slice renders through the existing Text format
    # without two different sources ever emitting the same sample.
    #
    # A "family" is one original metric (counter/gauge/histogram/summary). Each
    # family keeps exactly one name for the whole merge, including slices where
    # it has no observations. Renaming a family carries a one-off cost; the
    # planner returns the cheapest feasible assignment, ties broken by the
    # order in which families and their allowed names were declared.
    module OfflineMerge
      # Raised when no assignment of family names can satisfy both the sample
      # collisions and the read-side signed sample names. #conflicts lists the
      # original families and slices that genuinely block every alternative.
      class InfeasibleMergeError < StandardError
        attr_reader :conflicts

        def initialize(message, conflicts)
          super(message)
          @conflicts = conflicts
        end
      end

      # One observed sample as actually rendered on the wire.
      Sample = Struct.new(:family, :type, :name, :labels, :value,
                          keyword_init: true) do
        def signature
          [name, canonical_labels]
        end

        # The same label dictionary is one set, regardless of insertion order.
        def canonical_labels
          labels.sort_by { |key, _| key.to_s }
        end
      end

      # A time slice: the families that really ship together on it. An empty
      # slice for a family does not mean the family is absent forever.
      Slice = Struct.new(:id, :families, keyword_init: true) do
        def initialize(*)
          super
          self.families ||= []
        end
      end

      # Family describes one original metric family across the whole merge.
      #
      #   original_name : symbol the family was archived under
      #   type          : :counter, :gauge, :histogram or :summary
      #   docstring     : text emitted on the # HELP line
      #   labels        : declared (non-reserved) label names as symbols
      #   buckets       : histogram bucket upper bounds (nil otherwise)
      #   choices       : array of [name, cost] pairs in approval order. A
      #                   zero-cost entry keeps the base name.
      #   observations  : slice id => array of [label_hash, payload] entries.
      #                   payload is a number for counter/gauge and an array of
      #                   observed values (or one number) for histogram/summary.
      Family = Struct.new(:original_name, :type, :docstring, :labels,
                          :buckets, :choices, :observations,
                          keyword_init: true) do
        def initialize(*)
          super
          self.labels       ||= []
          self.buckets      ||= Histogram::DEFAULT_BUCKETS if type == :histogram
          self.choices      ||= [[original_name, 0]]
          self.observations ||= {}
        end
      end

      # One blocking collision, in terms of original family names and slices.
      Conflict = Struct.new(:slice_id, :families, :sample_names,
                            keyword_init: true)

      # Plan is the immutable result of a successful merge.
      class Plan
        attr_reader :assignment, :cost, :slices, :signed_names,
                    :sample_index, :family_metadata

        def initialize(assignment:, cost:, slices:, signed_names:,
                       sample_index:, family_metadata:)
          @assignment      = assignment
          @cost            = cost
          @slices          = slices
          @signed_names    = signed_names
          @sample_index    = sample_index
          @family_metadata = family_metadata
        end

        def family_names
          assignment.keys
        end

        def rendered_name(family_name)
          assignment.fetch(family_name)
        end

        def family(family_name)
          family_metadata.fetch(family_name)
        end

        # Native registry reopened for one slice; its # TYPE/# HELP lines and
        # samples render through the ordinary Prometheus Text formatter.
        def registry_for(slice_id)
          slice = find_slice(slice_id)
          Renderer.build_registry(self, slice)
        end

        # The exact text the receiver reads for a slice, produced by the stock
        # Prometheus::Client::Formats::Text output.
        def render(slice_id)
          Formats::Text.marshal(registry_for(slice_id))
        end

        def renders
          slices.each_with_object({}) do |slice, memo|
            memo[slice.id] = render(slice.id)
          end
        end

        # Every sample a family emits under the chosen names, per slice.
        def samples_for(family_name, slice_id = nil)
          per_slice = sample_index.fetch(family_name)
          slice_id.nil? ? per_slice : per_slice.fetch(slice_id, [])
        end

        private

        def find_slice(slice_id)
          slice = slices.find { |candidate| candidate.id == slice_id }
          raise KeyError, "unknown slice #{slice_id.inspect}" unless slice
          slice
        end
      end

      class << self
        # families     : Array[Family]
        # slices       : Array[Slice] in approval order (the tie-break order)
        # signed_names : sample names the read side already signed off. A
        #                renamed family must not render one of these unless
        #                that family emitted the name under its original name.
        def plan(families, slices, signed_names: [])
          Planner.new(families, slices, signed_names).run
        end
      end

      # Internal: caches the concrete sample set each family expands to in each
      # slice, then searches the cheapest valid naming assignment.
      class Planner
        def initialize(families, slices, signed_names)
          @families        = families
          @slices          = slices
          @signed_names    = signed_names.to_set
          @deepest_index   = -1
          @dead_end_reasons = []
          @metadata        = families.each_with_object({}) do |family, memo|
            memo[family.original_name] = family
          end
          # family name => slice id => Array[Sample] using original sample
          # names. Observation expansion runs once; only the rendered prefix
          # changes when a candidate name is tried.
          @sample_cache = build_sample_cache
        end

        def run
          assignment = search
          Plan.new(assignment: assignment,
                   cost: total_cost(assignment),
                   slices: @slices,
                   signed_names: @signed_names.to_a,
                   sample_index: index_under(assignment),
                   family_metadata: @metadata)
        end

        private

        # ---- observation expansion (computed once per family/slice) ----

        def build_sample_cache
          @families.each_with_object({}) do |family, memo|
            memo[family.original_name] = {}
            @slices.each do |slice|
              next unless active?(family, slice)

              memo[family.original_name][slice.id] = expand(family, slice)
            end
          end
        end

        def active?(family, slice)
          slice.families.include?(family.original_name)
        end

        def expand(family, slice)
          family.observations.fetch(slice.id, []).flat_map do |label_hash, payload|
            expand_samples(family, stringify(label_hash), payload)
          end
        end

        def expand_samples(family, labels, payload)
          case family.type
          when :histogram then histogram_samples(family, labels, Array(payload))
          when :summary   then summary_samples(family, labels, Array(payload))
          else
            [Sample.new(family: family.original_name,
                        type: family.type,
                        name: base_name(family).to_s,
                        labels: labels,
                        value: payload)]
          end
        end

        # The base choice is the name the family was already emitting under;
        # its signed sample names are derived from it, not from the family id.
        def base_name(family)
          family.choices.first.first
        end

        def histogram_samples(family, labels, observations)
          totals = histogram_totals(family.buckets, observations)
          base = base_name(family)
          samples = family.buckets.map do |upper|
            Sample.new(family: family.original_name,
                       type: :histogram,
                       name: "#{base}_bucket",
                       labels: labels.merge(le: upper.to_s),
                       value: totals[:bucket][upper.to_s])
          end
          samples << Sample.new(family: family.original_name,
                                type: :histogram,
                                name: "#{base}_bucket",
                                labels: labels.merge(le: '+Inf'),
                                value: totals[:inf])
          samples << Sample.new(family: family.original_name,
                                type: :histogram,
                                name: "#{base}_sum",
                                labels: labels,
                                value: totals[:sum])
          samples << Sample.new(family: family.original_name,
                                type: :histogram,
                                name: "#{base}_count",
                                labels: labels,
                                value: totals[:inf])
          samples
        end

        def summary_samples(family, labels, observations)
          base = base_name(family)
          sum = observations.inject(0.0) { |acc, value| acc + value }
          [
            Sample.new(family: family.original_name, type: :summary,
                       name: "#{base}_sum",
                       labels: labels, value: sum),
            Sample.new(family: family.original_name, type: :summary,
                       name: "#{base}_count",
                       labels: labels, value: observations.size.to_f),
          ]
        end

        # Mirrors Histogram#accumulate_buckets: cumulative bucket counts plus
        # the +Inf count and the observation sum.
        def histogram_totals(buckets, observations)
          per_bucket = buckets.each_with_object({}) do |upper, memo|
            memo[upper.to_s] = 0.0
          end
          overflow = 0.0
          sum = 0.0
          observations.each do |value|
            sum += value
            upper = buckets.bsearch { |limit| limit >= value }
            if upper
              per_bucket[upper.to_s] += 1.0
            else
              overflow += 1.0
            end
          end

          cumulative = 0.0
          buckets.each do |upper|
            raw = per_bucket[upper.to_s]
            per_bucket[upper.to_s] = raw + cumulative
            cumulative += raw
          end
          { bucket: per_bucket, inf: cumulative + overflow, sum: sum }
        end

        # ---- search ----

        def search
          best = { assignment: nil, cost: Float::INFINITY }
          depth_first_search({}, 0, best)
          return best[:assignment] if best[:assignment]

          conflicts = @dead_end_reasons.uniq do |conflict|
            [conflict.slice_id, conflict.families, conflict.sample_names]
          end
          if conflicts.empty?
            conflicts << Conflict.new(
              slice_id: @slices.map(&:id),
              families: @families.map(&:original_name),
              sample_names: ['no globally consistent assignment']
            )
          end
          raise_infeasible(conflicts)
        end

        # Families and choices are visited in declaration order, so the first
        # assignment found at the minimum cost wins ties by approval order.
        def depth_first_search(chosen, index, best)
          return if current_lower_bound(chosen, index) >= best[:cost]
          return settle(chosen, best) if index == @families.size

          family = @families[index]
          feasible_choices = family.choices.select do |candidate_name, _|
            feasible?(family, candidate_name, chosen)
          end

          if feasible_choices.empty?
            record_dead_end(index, family, chosen)
            return
          end

          feasible_choices.each do |candidate_name, _|
            chosen[family.original_name] = candidate_name
            depth_first_search(chosen, index + 1, best)
            chosen.delete(family.original_name)
          end
        end

        # Keep the deepest dead end: its blockers are the families actually
        # involved, including chains longer than a single pair.
        def record_dead_end(index, family, chosen)
          return if index < @deepest_index

          @dead_end_reasons = [] if index > @deepest_index
          @deepest_index = index
          family.choices.each do |candidate_name, _|
            @dead_end_reasons.concat(conflicts_for(family, candidate_name, chosen))
          end
        end

        def conflicts_for(family, candidate_name, chosen)
          result = []
          unless signed_ok?(family, candidate_name)
            result << Conflict.new(slice_id: active_slice_ids(family),
                                   families: [family.original_name],
                                   sample_names: signed_violations(family,
                                                                   candidate_name))
          end

          chosen.each do |other_name, other_rendered|
            other = @metadata[other_name]
            shared_slice_ids(family, other).each do |slice_id|
              if candidate_name.to_s == other_rendered.to_s
                result << Conflict.new(
                  slice_id: slice_id,
                  families: [family.original_name, other_name].sort,
                  sample_names: [candidate_name.to_s]
                )
              end

              overlap = (signatures(family, slice_id, candidate_name) &
                         signatures(other, slice_id, other_rendered))
                        .map(&:first).uniq
              next if overlap.empty?

              result << Conflict.new(
                slice_id: slice_id,
                families: [family.original_name, other_name].sort,
                sample_names: overlap
              )
            end
          end
          result
        end

        def signed_violations(family, candidate_name)
          rendered = rendered_names(family, candidate_name).to_set
          original = rendered_names(family, base_name(family)).to_set
          ((@signed_names & original).reject { |name| rendered.include?(name) } +
           (rendered & @signed_names).reject { |name| original.include?(name) })
            .to_a.sort.uniq
        end

        def settle(chosen, best)
          cost = total_cost(chosen)
          return unless cost < best[:cost]

          best[:cost] = cost
          best[:assignment] = chosen.dup
        end

        # Costs already decided plus zero for the undecided families is a valid
        # lower bound, which keeps branch-and-bound pruning safe.
        def current_lower_bound(chosen, index)
          chosen.sum { |name, _| cost_of(@metadata[name], chosen[name]) } +
            @families[index..].sum { |family| family.choices.map(&:last).min }
        end

        def feasible?(family, candidate_name, chosen)
          signed_ok?(family, candidate_name) &&
            base_name_free?(family, candidate_name, chosen) &&
            no_collision?(family, candidate_name, chosen)
        end

        # A native Registry rejects two metrics registered under the same base
        # name on one slice, even when their label dictionaries differ. Slices
        # are reopened as separate registries, so sharing a name across slices
        # the families never appear on together is allowed.
        def base_name_free?(family, candidate_name, chosen)
          chosen.each do |other_name, other_rendered|
            next unless share_slice?(family, @metadata[other_name])
            return false if candidate_name.to_s == other_rendered.to_s
          end
          true
        end

        # Signed sample names must keep coming from their original owner: a
        # family that emits a signed name may not rename away, and no other
        # family may render a signed name it did not originally own.
        def signed_ok?(family, candidate_name)
          rendered = rendered_names(family, candidate_name).to_set
          original = rendered_names(family, base_name(family)).to_set
          (@signed_names & original).all? { |name| rendered.include?(name) } &&
            (rendered & @signed_names).all? { |name| original.include?(name) }
        end

        def rendered_names(family, metric_name)
          case family.type
          when :histogram
            %W[#{metric_name}_bucket #{metric_name}_sum #{metric_name}_count]
          when :summary
            %W[#{metric_name}_sum #{metric_name}_count]
          else
            [metric_name.to_s]
          end
        end

        # Two families collide when, on a slice they share, they render the
        # same sample name with an identical label dictionary. Same name on
        # slices they never share, or with different labels, is allowed.
        def no_collision?(family, candidate_name, chosen)
          chosen.each do |other_name, other_rendered|
            other = @metadata[other_name]
            shared_slice_ids(family, other).each do |slice_id|
              mine   = signatures(family, slice_id, candidate_name)
              theirs = signatures(other, slice_id, other_rendered)
              return false unless (mine & theirs).empty?
            end
          end
          true
        end

        def shared_slice_ids(family, other)
          active_slice_ids(family) & active_slice_ids(other)
        end

        def share_slice?(family, other)
          !shared_slice_ids(family, other).empty?
        end

        def active_slice_ids(family)
          @slices.select { |slice| active?(family, slice) }.map(&:id)
        end

        def signatures(family, slice_id, metric_name)
          samples = @sample_cache.dig(family.original_name, slice_id) || []
          source = base_name(family)
          samples.map do |sample|
            [rename(sample.name, source, metric_name),
             sample.canonical_labels]
          end.to_set
        end

        def rename(sample_name, source_name, metric_name)
          sample_name.sub(source_name.to_s, metric_name.to_s)
        end

        def raise_infeasible(conflicts)
          detail = conflicts.map do |conflict|
            "slice #{conflict.slice_id.inspect}: " \
              "#{conflict.families.join(' vs ')} -> " \
              "#{conflict.sample_names.join(', ')}"
          end.join('; ')
          raise InfeasibleMergeError.new(
            "no feasible family naming: #{detail}", conflicts
          )
        end

        def total_cost(assignment)
          assignment.sum { |name, rendered| cost_of(@metadata[name], rendered) }
        end

        def cost_of(family, rendered)
          family.choices.find { |name, _| name == rendered }.last
        end

        def index_under(assignment)
          @families.each_with_object({}) do |family, memo|
            per_slice = {}
            source = base_name(family)
            @sample_cache[family.original_name].each do |slice_id, samples|
              per_slice[slice_id] = samples.map do |sample|
                renamed = sample.dup
                renamed.name = rename(sample.name, source,
                                      assignment[family.original_name])
                renamed
              end
            end
            memo[family.original_name] = per_slice
          end
        end

        def stringify(label_hash)
          label_hash.each_with_object({}) do |(key, value), memo|
            memo[key.to_sym] = value.to_s
          end
        end
      end

      # Internal: turns a Plan slice into a native Registry with real metric
      # objects carrying the planned observations.
      module Renderer
        module_function

        def build_registry(plan, slice)
          registry = Registry.new

          plan.family_names.each do |family_name|
            next unless slice.families.include?(family_name)

            family = plan.family(family_name)
            metric = register_metric(registry, plan, family)
            populate(metric, family, slice)
          end

          registry
        end

        def register_metric(registry, plan, family)
          rendered = plan.rendered_name(family.original_name).to_sym
          common = { docstring: family.docstring, labels: family.labels }
          case family.type
          when :counter   then registry.counter(rendered, **common)
          when :gauge     then registry.gauge(rendered, **common)
          when :summary   then registry.summary(rendered, **common)
          when :histogram then registry.histogram(rendered, **common,
                                                  buckets: family.buckets)
          end
        end

        def populate(metric, family, slice)
          family.observations.fetch(slice.id, []).each do |label_hash, payload|
            labels = symbolize(label_hash)
            case family.type
            when :counter then metric.increment(labels: labels, by: payload)
            when :gauge   then metric.set(payload, labels: labels)
            else
              Array(payload).each do |value|
                metric.observe(value, labels: labels)
              end
            end
          end
        end

        def symbolize(label_hash)
          label_hash.each_with_object({}) do |(key, value), memo|
            memo[key.to_sym] = value
          end
        end
      end
    end
  end
end
