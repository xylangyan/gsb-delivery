# coding: utf-8
# typed: true
# frozen_string_literal: true

require 'forwardable'
require 'pdf/reader/page_layout'
require 'pdf/reader/text_audit'

module PDF
  class Reader

    # Builds a UTF-8 string of all the text on a single page by processing all
    # the operaters in a content stream.
    #
    # In addition to the text runs used by Page#text, this receiver also keeps
    # an evidence ledger of every glyph paint that actually occurred. The
    # evidence retains the original glyph text and the marked-content and
    # Form-invocation context, even when an ActualText replacement hides the
    # original text from the formal reading.
    #
    class PageTextReceiver
      extend Forwardable

      SPACE = " " #: String

      #: untyped
      attr_reader :state

      #: untyped
      attr_reader :options

      #: (?Hash[Symbol, untyped]) -> void
      def initialize(options = {})
        @options = options
      end

      ########## BEGIN FORWARDERS ##########
      # Graphics State Operators
      def_delegators :@state, :save_graphics_state, :restore_graphics_state

      # Matrix Operators
      def_delegators :@state, :concatenate_matrix

      # Text Object Operators
      def_delegators :@state, :begin_text_object, :end_text_object

      # Text State Operators
      def_delegators :@state, :set_character_spacing, :set_horizontal_text_scaling
      def_delegators :@state, :set_text_font_and_size, :font_size
      def_delegators :@state, :set_text_leading, :set_text_rendering_mode
      def_delegators :@state, :set_text_rise, :set_word_spacing

      # Text Positioning Operators
      def_delegators :@state, :move_text_position, :move_text_position_and_set_leading
      def_delegators :@state, :set_text_matrix_and_text_line_matrix, :move_to_start_of_next_line
      ##########  END FORWARDERS  ##########

      # starting a new page
      def page=(page)
        @state = PageState.new(page)
        @page = page
        @content = []
        @characters = []
        @formal_entries = []
        @evidence = []
        @markers = []
        @marker_stack = []
        @form_invocations = []
        @form_invocation_stack = []
        @draw_occurrence = 0
        @form_occurrence = 0
        @audit = nil
      end

      def runs(opts = {})
        runs = @characters

        if rect = opts.fetch(:rect, @page.rectangles[:CropBox])
          runs = BoundingRectangleRunsFilter.runs_within_rect(runs, rect)
        end

        if opts.fetch(:skip_zero_width, true)
          runs = ZeroWidthRunsFilter.exclude_zero_width_runs(runs)
        end

        if opts.fetch(:skip_overlapping, true)
          runs = OverlappingRunsFilter.exclude_redundant_runs(runs)
        end

        runs = NoTextFilter.exclude_empty_strings(runs)

        if opts.fetch(:merge, true)
          runs = merge_runs(runs)
        end

        if (only_filter = opts.fetch(:only, nil))
          runs = AdvancedTextRunFilter.only(runs, only_filter)
        end

        if (exclude_filter = opts.fetch(:exclude, nil))
          runs = AdvancedTextRunFilter.exclude(runs, exclude_filter)
        end

        runs
      end

      # deprecated
      #: () -> String
      def content
        mediabox = @page.rectangles[:MediaBox]
        PageLayout.new(runs, mediabox).to_s
      end

      # Return the formal (ActualText-resolved) entries, unfiltered and in
      # glyph-paint order. Each entry points at the glyph occurrence that
      # caused it to be delivered.
      #
      #: () -> Array[PDF::Reader::TextDraw]
      def formal_entries
        @formal_entries
      end

      alias :formal_ledger :formal_entries
      alias :official_entries :formal_entries
      alias :formal_runs :formal_entries
      alias :official_runs :formal_entries

      #: () -> String
      def formal_text
        PageLayout.new(@formal_entries, @page.rectangles[:MediaBox]).to_s
      end

      alias :official_text :formal_text

      # Return every original glyph paint that occurred on the page. These are
      # never merged or deduplicated, so repeated text from nested marked
      # content or repeated Form invocations remains separately addressable.
      #
      #: () -> Array[PDF::Reader::TextDraw]
      def evidence
        @evidence
      end

      alias :draws :evidence
      alias :draw_evidence :evidence
      alias :original_entries :evidence

      #: () -> Array[PDF::Reader::MarkedContent]
      def markers
        @markers
      end

      alias :marked_content :markers

      #: () -> Array[PDF::Reader::FormInvocation]
      def form_invocations
        @form_invocations
      end

      # Return the evidence entry for a 1-based draw occurrence.
      #
      #: (Integer) -> PDF::Reader::TextDraw?
      def occurrence(number)
        @evidence.detect { |draw| draw.occurrence == number.to_i }
      end

      alias :draw_occurrence :occurrence

      # Return a structured audit containing both the formal text and the
      # original drawing evidence for this page.
      #
      #: (?Hash[Symbol, untyped]) -> PDF::Reader::TextAudit
      def audit(opts = {})
        @audit = TextAudit.new(@page, self, opts)
      end

      alias :text_audit :audit

      #####################################################
      # Text Showing Operators
      #####################################################
      # record text that is drawn on the page
      def show_text(string) # Tj (AWAY)
        internal_show_text(string)
      end

      def show_text_with_positioning(params) # TJ [(A) 120 (WA) 20 (Y)]
        params.each do |arg|
          if arg.is_a?(String)
            internal_show_text(arg)
          elsif arg.is_a?(Numeric)
            @state.process_glyph_displacement(0, arg, false)
          else
            # skip it
          end
        end
      end

      def move_to_next_line_and_show_text(str) # '
        @state.move_to_start_of_next_line
        show_text(str)
      end

      def set_spacing_next_line_show_text(aw, ac, string) # "
        @state.set_word_spacing(aw)
        @state.set_character_spacing(ac)
        move_to_next_line_and_show_text(string)
      end

      #####################################################
      # Marked Content
      #####################################################
      def begin_marked_content(tag)
        push_marked_content(tag, nil, :BMC)
      end

      def begin_marked_content_with_pl(tag, properties)
        push_marked_content(tag, properties.is_a?(Hash) ? properties : nil, :BDC)
      end

      def end_marked_content
        @marker_stack.pop
      end

      #####################################################
      # XObjects
      #####################################################
      def invoke_xobject(label)
        @state.invoke_xobject(label) do |xobj|
          case xobj
          when PDF::Reader::FormXObject then
            @form_occurrence += 1
            invocation = FormInvocation.new(
              @page,
              label,
              @form_occurrence,
              current_marker,
              active_owner,
              @form_invocation_stack.last,
              xobj
            )
            @form_invocations << invocation
            @form_invocation_stack.push(invocation)
            xobj.walk(self)
            @form_invocation_stack.pop
          end
        end
      end

      private

      #: (untyped, Hash[Symbol, untyped]?, Symbol) -> void
      def push_marked_content(tag, properties, op)
        parent = @marker_stack.last
        marker = MarkedContent.new(
          @page,
          tag,
          properties,
          @markers.size + 1,
          @marker_stack.size + 1,
          parent,
          op
        )

        if marker.declaration? && (outer = active_owner)
          marker.overridden_by = outer
          outer.overrides << marker
        end

        @markers << marker
        @marker_stack.push(marker)
      end

      #: () -> PDF::Reader::MarkedContent?
      def current_marker
        @marker_stack.last
      end

      # The outermost active actual-text declaration owns every real paint in
      # its BDC/EMC span. A plain BMC is transparent for ownership.
      #
      #: () -> PDF::Reader::MarkedContent?
      def active_owner
        @marker_stack.find(&:declaration?)
      end

      #: () -> PDF::Reader::MarkedContent?
      def innermost_declaration
        @marker_stack.reverse.find(&:declaration?)
      end

      #: (String) -> void
      def internal_show_text(string)
        PDF::Reader::Error.validate_type_as_malformed(string, "string", String)
        if @state.current_font.nil?
          raise PDF::Reader::MalformedPDFError, "current font is invalid"
        end
        glyphs = @state.current_font.unpack(string)
        glyphs.each_with_index do |glyph_code, index|
          # paint the current glyph
          bl = @state.trm_transform_point(Point::ZERO_ZERO)
          text_origin = apply_rotation(bl)

          original_text = @state.current_font.to_utf8(glyph_code)

          # apply to glyph displacment for the current glyph so the next
          # glyph will appear in the correct position
          glyph_width = @state.current_font.glyph_width_in_text_space(glyph_code)
          th = 1
          scaled_glyph_width = glyph_width * @state.font_size * th

          @draw_occurrence += 1
          draw = TextDraw.new(
            text_origin.x,
            text_origin.y,
            scaled_glyph_width,
            @state.font_size,
            original_text,
            @draw_occurrence
          )
          decorate_draw(draw, original_text)

          owner = active_owner
          if owner
            if owner.consumed?
              # An outer declaration has already delivered its replacement.
              # This paint remains visible in the evidence ledger but adds
              # nothing to the formal text.
              draw.kind = :suppressed
            else
              owner.consume!(@draw_occurrence)
              replacement_text = owner.actual_text
              formal_draw = draw.with_text(replacement_text)
              formal_draw.kind = :replacement
              formal_draw.replacement = replacement_text
              formal_draw.source_occurrences = [draw.occurrence]
              @formal_entries << formal_draw
              @characters << formal_draw unless replacement_text == SPACE
            end
          else
            draw.kind = :original
            draw.source_occurrences = [draw.occurrence]
            formal_draw = draw.with_text(original_text)
            formal_draw.kind = :original
            formal_draw.source_occurrences = [draw.occurrence]
            @formal_entries << formal_draw
            @characters << formal_draw unless original_text == SPACE
          end

          @evidence << draw
          record_draw_on_markers(draw)

          # Original glyph displacement is independent of any replacement so
          # subsequent glyphs and text positioning remain unchanged.
          @state.process_glyph_displacement(glyph_width, 0, original_text == SPACE)
        end
      end

      #: (PDF::Reader::TextDraw, String) -> void
      def decorate_draw(draw, original_text)
        draw.page = @page
        draw.page_number = @page.number if @page.respond_to?(:number)
        draw.marker = current_marker
        draw.declaration = innermost_declaration
        draw.owner = active_owner
        draw.form_invocation = @form_invocation_stack.last
        draw.form_invocations = @form_invocation_stack.dup
        if (invocation = @form_invocation_stack.last)
          draw.form_occurrence = invocation.index
          draw.form_label = invocation.label
          invocation.add_draw(draw)
        end
        draw.replacement = nil if original_text.empty?
      end

      #: (PDF::Reader::TextDraw) -> void
      def record_draw_on_markers(draw)
        @marker_stack.each do |marker|
          marker.draws << draw
          marker.draw_occurrences << draw.occurrence
        end
      end

      #: (Point) -> Point
      def apply_rotation(pt)
        if @page.rotate == 90
          Point.new(pt.y, pt.x * -1)
        elsif @page.rotate == 180
          Point.new(pt.x * -1, pt.y * -1)
        elsif @page.rotate == 270
          Point.new(pt.y * -1, pt.x)
        else
          pt
        end
      end

      # take a collection of TextRun objects and merge any that are in close
      # proximity
      #
      #: (Array[PDF::Reader::TextRun]) -> Array[PDF::Reader::TextRun]
      def merge_runs(runs)
        runs.group_by { |char|
          char.y.to_i
        }.map { |y, chars|
          group_chars_into_runs(chars.sort)
        }.flatten.sort
      end

      def group_chars_into_runs(chars)
        chars.each_with_object([]) do |char, runs|
          if runs.empty?
            runs << char
          elsif runs.last.mergable?(char)
            runs[-1] = runs.last + char
          else
            runs << char
          end
        end
      end

    end
  end
end
