# frozen_string_literal: true

require_relative "congruence"

class CSV
  class Catalog
    # An exact, compact description of a set of integers.
    #
    # A set is a base congruence with a finite list of excluded congruences:
    #
    #   positive: line % modulus == remainder
    #   excluded: line % modulus_i != remainder_i
    #
    # This representation is closed under intersection and difference without
    # enumerating a common period.  That is essential when step moduli are
    # large or do not divide one another.
    class CongruenceSet
      attr_reader :positive, :exclusions

      def initialize(positive = Congruence.new(1, 0), exclusions = [])
        @positive = positive
        @exclusions = []
        if positive
          exclusions.each do |exclusion|
            intersection = Congruence.combine([positive, exclusion])
            next if intersection.nil?
            if intersection.modulus == positive.modulus and
               intersection.remainder == positive.remainder
              @positive = nil
              break
            end
            @exclusions << exclusion
          end
          @exclusions.freeze
        else
          @exclusions = [].freeze
        end
        freeze
      end

      def empty?
        positive.nil?
      end

      def intersect(congruence)
        return self if congruence.nil?
        return self if empty?
        combined = Congruence.combine([positive, congruence])
        return EMPTY if combined.nil?
        self.class.new(combined, exclusions)
      end

      # Intersection with another CongruenceSet.  The result keeps the
      # combined positive congruence and the union of both exclusion lists.
      def intersect_set(other)
        return EMPTY if empty? or other.empty?
        combined = Congruence.combine([positive, other.positive])
        return EMPTY if combined.nil?
        self.class.new(combined, exclusions + other.exclusions)
      end

      def subtract(congruence)
        return self if congruence.nil? or empty?
        intersection = Congruence.combine([positive, congruence])
        return self if intersection.nil?
        if intersection.modulus == positive.modulus and
           intersection.remainder == positive.remainder
          return EMPTY
        end
        self.class.new(positive, exclusions + [congruence])
      end

      def include?(value)
        return false if empty?
        return false unless positive.remainder == value % positive.modulus
        exclusions.all? do |exclusion|
          value % exclusion.modulus != exclusion.remainder
        end
      end

      # Counts members in the half-open interval [start, stop).
      def count_in(start, stop)
        return 0 if empty? or stop <= start

        total = positive.count_in(start, stop)
        relevant = exclusions.reject do |exclusion|
          Congruence.combine([positive, exclusion]).nil?
        end
        (1..relevant.size).each do |subset_size|
          relevant.combination(subset_size) do |subset|
            intersection = Congruence.combine([positive, *subset])
            next if intersection.nil?
            count = intersection.count_in(start, stop)
            total += (subset_size.odd? ? -count : count)
          end
        end
        total
      end

      # Returns the first member at or after +start+, or +nil+.
      def first_at_or_after(start, stop = nil)
        return nil if empty?
        candidate = positive.first_at_or_after(start, nil)
        while candidate
          return nil if stop and candidate >= stop
          return candidate if include?(candidate)
          candidate = positive.first_at_or_after(candidate + 1, nil)
        end
        nil
      end

      # Yields members in [start, stop).  No common period is constructed.
      def each(start, stop)
        return enum_for(__method__, start, stop) unless block_given?
        return if empty?
        candidate = positive.first_at_or_after(start, nil)
        while candidate and candidate < stop
          yield candidate if include?(candidate)
          candidate = positive.first_at_or_after(candidate + 1, nil)
        end
        self
      end

      def ==(other)
        other.is_a?(self.class) and
          positive == other.positive and exclusions == other.exclusions
      end
      alias_method :eql?, :==

      def hash
        [self.class, positive, exclusions].hash
      end

      def union(other)
        Union.new([self, other])
      end

      EMPTY = new(nil, [])

      # A lazy union of CongruenceSets.
      class Union
        def initialize(sets)
          @sets = flatten(sets)
        end

        def intersect(congruence)
          return self if congruence.nil?
          Union.new(@sets.map {|set| set.intersect(congruence) })
        end

        def intersect_set(other)
          other_set = other
          if other_set.is_a?(Union)
            @sets.flat_map do |set|
              other_set.sets.map {|other_one| set.intersect_set(other_one) }
            end.then {|sets| Union.new(sets) }
          else
            Union.new(@sets.map {|set| set.intersect_set(other_set) })
          end
        end

        def empty?
          @sets.all?(&:empty?)
        end

        def sets
          @sets
        end

        def subtract(congruence)
          return self if congruence.nil?
          Union.new(@sets.map {|set| set.subtract(congruence) })
        end

        def count_in(start, stop)
          @sets.sum {|set| set.count_in(start, stop) }
        end

        def first_at_or_after(start, stop = nil)
          @sets.map {|set| set.first_at_or_after(start, stop) }.compact.min
        end

        def each(start, stop)
          return enum_for(__method__, start, stop) unless block_given?
          enumerators = @sets.map {|set| set.each(start, stop) }
          loop do
            enumerators.reject! {|enumerator| !next_value?(enumerator) }
            break if enumerators.empty?
            index = enumerators.each_index.min_by do |i|
              enumerators[i].peek
            end
            yield enumerators[index].next
          end
          self
        end

        private

        def next_value?(enumerator)
          begin
            enumerator.peek
            true
          rescue StopIteration
            false
          end
        end

        def flatten(sets)
          seen = []
          sets.each do |set|
            if set.is_a?(Union)
              seen.concat(set.instance_variable_get(:@sets))
            else
              seen << set
            end
          end
          seen
        end
      end
    end
  end
end
