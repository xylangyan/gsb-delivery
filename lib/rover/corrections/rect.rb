module Rover
  module Corrections
    # One contiguous cartesian rectangle: left rows [left_from, left_to)
    # paired with right rows [right_from, right_to). Pairs are never
    # enumerated; `cells` is only a count.
    AtomicRect = Struct.new(:left_from, :left_to, :right_from, :right_to, keyword_init: true) do
      def cells
        (left_to - left_from) * (right_to - right_from)
      end

      def empty?
        left_from >= left_to || right_from >= right_to
      end

      def intersect(other)
        lo_l = [left_from, other.left_from].max
        hi_l = [left_to, other.left_to].min
        lo_r = [right_from, other.right_from].max
        hi_r = [right_to, other.right_to].min
        return nil if lo_l >= hi_l || lo_r >= hi_r

        AtomicRect.new(left_from: lo_l, left_to: hi_l, right_from: lo_r, right_to: hi_r)
      end

      def subtract(other)
        overlap = intersect(other)
        return [self] unless overlap

        pieces = []
        if left_from < overlap.left_from
          pieces << AtomicRect.new(left_from: left_from, left_to: overlap.left_from,
                                   right_from: right_from, right_to: right_to)
        end
        if overlap.left_to < left_to
          pieces << AtomicRect.new(left_from: overlap.left_to, left_to: left_to,
                                   right_from: right_from, right_to: right_to)
        end
        if right_from < overlap.right_from
          pieces << AtomicRect.new(left_from: overlap.left_from, left_to: overlap.left_to,
                                   right_from: right_from, right_to: overlap.right_from)
        end
        if overlap.right_to < right_to
          pieces << AtomicRect.new(left_from: overlap.left_from, left_to: overlap.left_to,
                                   right_from: overlap.right_to, right_to: right_to)
        end
        pieces
      end

      def ==(other)
        other.is_a?(AtomicRect) &&
          left_from == other.left_from && left_to == other.left_to &&
          right_from == other.right_from && right_to == other.right_to
      end
      alias_method :eql?, :==

      def hash
        [left_from, left_to, right_from, right_to].hash
      end

      def to_h
        {left: interval_s(left_from, left_to), right: interval_s(right_from, right_to)}
      end

      def inspect
        "#<AtomicRect L=#{interval_s(left_from, left_to)} R=#{interval_s(right_from, right_to)} cells=#{cells}>"
      end

      private

      def interval_s(a, b)
        b - a == 1 ? a.to_s : "#{a}-#{b - 1}"
      end
    end

    # A set of cartesian rectangles. `subtract` returns pieces that tile
    # the input exactly. A repeated key takes (#left runs) x (#right runs)
    # rectangles, not rows x rows.
    class Block
      attr_reader :rects

      def self.empty
        new([])
      end

      def self.from(left:, right:)
        rects = []
        left.ranges.each do |la, lb|
          right.ranges.each do |ra, rb|
            rects << AtomicRect.new(left_from: la, left_to: lb, right_from: ra, right_to: rb)
          end
        end
        new(rects)
      end

      def initialize(rects)
        @rects = rects.reject(&:empty?)
      end

      def empty?
        @rects.empty?
      end

      def cells
        @rects.sum(&:cells)
      end
      alias_method :size, :cells
      alias_method :count, :cells

      def cover?(left_row, right_row)
        @rects.any? do |r|
          left_row >= r.left_from && left_row < r.left_to &&
            right_row >= r.right_from && right_row < r.right_to
        end
      end

      def intersect(other)
        Block.new(@rects.flat_map { |r| other.rects.filter_map { |o| r.intersect(o) } })
      end

      def subtract(other)
        remaining = @rects
        other.rects.each do |cover|
          remaining = remaining.flat_map { |r| r.subtract(cover) }
        end
        Block.new(remaining)
      end

      def union(other)
        Block.new(@rects + other.rects)
      end

      # Coverage test that groups both sides by left span and compares
      # right-side spans once, instead of subtracting rectangles
      # pairwise. Interleaved right values therefore cost one pass per
      # left span, not a rectangle-by-rectangle expansion.
      def covered_by?(covers)
        cover_rects = covers.flat_map { |c| c.is_a?(Block) ? c.rects : [c] }
        return false if @rects.empty? && cover_rects.empty?
        return true if @rects.empty?

        by_left = @rects.group_by { |r| [r.left_from, r.left_to] }
        cover_by_left = cover_rects.group_by { |r| [r.left_from, r.left_to] }
        by_left.all? do |span, pieces|
          wanted = IntervalSet.new(pieces.map { |r| [r.right_from, r.right_to] })
          available = IntervalSet.new((cover_by_left[span] || []).map { |r| [r.right_from, r.right_to] })
          wanted.subtract(available).empty?
        end
      end

      # coverage via a Block, kept separate so a Block is never mistaken
      # for an AtomicRect
      def covered_by_block?(cover)
        covered_by?([cover])
      end

      def to_h
        {cells: cells, rects: @rects.map(&:to_h)}
      end

      def inspect
        "#<Block cells=#{cells} rects=#{@rects.size}>"
      end
    end
  end
end
