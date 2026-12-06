# coding: utf-8
# typed: false
# frozen_string_literal: true

require 'pdf/reader/text_run'

module PDF
  class Reader
    # A marked-content sequence encountered while walking a page. BMC
    # sequences have no property dictionary. BDC sequences may have an inline
    # property dictionary and, if it contains an ActualText entry, are a
    # replacement declaration.
    class MarkedContent
      #: untyped
      attr_reader :page

      #: untyped
      attr_reader :tag

      #: String?
      attr_reader :actual_text

      #: Hash[Symbol, untyped]?
      attr_reader :properties

      #: Integer
      attr_reader :index

      #: Integer
      attr_reader :depth

      #: MarkedContent?
      attr_reader :parent

      #: Symbol
      attr_reader :op

      #: MarkedContent?
      attr_accessor :overridden_by

      #: Array[MarkedContent]
      attr_reader :overrides

      #: Integer?
      attr_accessor :delivered_at

      #: Array[TextDraw]
      attr_reader :draws

      #: Array[Integer]
      attr_accessor :draw_occurrences

      #: (untyped, Symbol?, Hash[Symbol, untyped]?, Integer, Integer,
      #:  MarkedContent?, Symbol) -> void
      def initialize(page, tag, properties, index, depth, parent, op)
        @page = page
        @tag = tag
        @properties = properties
        @actual_text = self.class.extract_actual_text(properties)
        @index = index
        @depth = depth
        @parent = parent
        @op = op
        @overridden_by = nil
        @overrides = []
        @delivered_at = nil
        @draws = []
        @draw_occurrences = []
        @consumed = false
      end

      #: (untyped) -> String?
      def self.extract_actual_text(properties)
        return nil unless properties.is_a?(Hash)

        value = properties[:ActualText]
        value = properties["ActualText"] if value.nil?
        return nil unless value.is_a?(String)

        PDF::Reader::EncodingUtils.string_to_utf8(value)
      end

      #: () -> bool
      def declaration?
        !@actual_text.nil?
      end

      alias :actual_text? :declaration?

      #: () -> bool
      def shadowed?
        !@overridden_by.nil?
      end

      alias :overridden? :shadowed?

      #: () -> bool
      def consumed?
        @consumed
      end

      #: (Integer?) -> void
      def consume!(occurrence = nil)
        @consumed = true
        @delivered_at = occurrence
      end

      #: () -> bool
      def bmc?
        op == :BMC
      end

      #: () -> bool
      def bdc?
        op == :BDC
      end

      #: () -> Integer?
      def page_number
        page.number if page.respond_to?(:number)
      end

      alias :occurrence :index
      alias :id :index
      alias :marker_index :index

      #: () -> String
      def to_s
        actual_text || tag.to_s
      end

      #: () -> String
      def inspect
        "#<PDF::Reader::MarkedContent #{index} #{op} #{tag} actual_text=#{actual_text.inspect} " \
          "page=#{page_number} shadowed=#{shadowed?}>"
      end

      #: (untyped) -> untyped
      def [](key)
        to_h[key.to_sym]
      end

      #: () -> Hash[Symbol, untyped]
      def to_h
        {
          :page => page,
          :page_number => page_number,
          :tag => tag,
          :actual_text => actual_text,
          :properties => properties,
          :index => index,
          :occurrence => occurrence,
          :depth => depth,
          :parent => parent,
          :op => op,
          :overridden_by => overridden_by,
          :overrides => overrides,
          :shadowed => shadowed?,
          :delivered_at => delivered_at,
          :draw_occurrences => draw_occurrences,
          :draws => draws,
        }
      end

      #: (untyped) -> bool
      def ==(other)
        if other.is_a?(MarkedContent)
          index == other.index && page_number == other.page_number
        elsif other.is_a?(Hash)
          other.all? { |key, value|
            key = key.to_sym
            if key == :page || key == :parent || key == :overridden_by ||
               key == :overrides || key == :draws
              true
            else
              to_h.key?(key) && to_h[key] == value
            end
          }
        elsif other.is_a?(String)
          actual_text == other || tag.to_s == other
        else
          false
        end
      end
    end

    # A single glyph paint on a page. Unlike a plain TextRun a TextDraw keeps
    # the provenance of the paint: the page, the marked-content frames that
    # were active, the draw occurrence number, and any Form invocation that
    # caused it.
    class TextDraw < TextRun
      #: untyped
      attr_accessor :page

      #: Integer?
      attr_accessor :page_number

      #: MarkedContent?
      attr_accessor :marker

      #: MarkedContent?
      attr_accessor :declaration

      #: MarkedContent?
      attr_accessor :owner

      #: Integer
      attr_accessor :occurrence

      #: Symbol
      attr_accessor :kind

      #: String?
      attr_accessor :replacement

      #: Array[Integer]
      attr_accessor :source_occurrences

      #: FormInvocation?
      attr_accessor :form_invocation

      #: Array[FormInvocation]
      attr_accessor :form_invocations

      #: Integer?
      attr_accessor :form_occurrence

      #: Symbol?
      attr_accessor :form_label

      #: (Numeric, Numeric, Numeric, Numeric, String, Integer, ?String) -> void
      def initialize(x, y, width, font_size, text, occurrence, display_text = nil)
        super(x, y, width, font_size, display_text || text)
        @original_text = text
        @page = nil
        @page_number = nil
        @marker = nil
        @declaration = nil
        @owner = nil
        @occurrence = occurrence
        @kind = :original
        @replacement = nil
        @source_occurrences = []
        @form_invocation = nil
        @form_invocations = []
        @form_occurrence = nil
        @form_label = nil
      end

      #: () -> String
      def original_text
        @original_text
      end

      # Build a copy of this draw that displays different text while keeping
      # the same position, width and occurrence provenance.
      #
      #: (String) -> PDF::Reader::TextDraw
      def with_text(new_text)
        copy = self.class.new(x, y, width, font_size, original_text, occurrence, new_text)
        copy.page = page
        copy.page_number = page_number
        copy.marker = marker
        copy.declaration = declaration
        copy.owner = owner
        copy.kind = kind
        copy.replacement = replacement
        copy.source_occurrences = source_occurrences.dup
        copy.form_invocation = form_invocation
        copy.form_invocations = form_invocations.dup
        copy.form_occurrence = form_occurrence
        copy.form_label = form_label
        copy
      end

      #: () -> Symbol?
      def tag
        marker.tag if marker
      end

      #: () -> Symbol?
      def marker_tag
        tag
      end

      #: () -> MarkedContent?
      def marked_content
        marker
      end

      #: () -> Integer?
      def tag_occurrence
        marker.index if marker
      end

      #: () -> Integer
      def occurrence_number
        occurrence
      end

      alias :index :occurrence
      alias :draw_occurrence :occurrence
      alias :draw_index :occurrence

      #: () -> Integer
      def zero_based_occurrence
        occurrence - 1
      end

      #: () -> bool
      def original?
        kind == :original
      end

      #: () -> bool
      def replacement?
        kind == :replacement
      end

      #: () -> bool
      def formal?
        !replacement.nil? || kind == :formal
      end

      #: () -> String
      def inspect
        "#<PDF::Reader::TextDraw #{occurrence} #{kind} #{text.inspect} " \
          "tag=#{tag.inspect} page=#{page_number}>"
      end

      #: () -> Array[MarkedContent]
      def markers
        list = []
        current = marker
        while current
          list.unshift(current)
          current = current.parent
        end
        list
      end

      #: (untyped) -> untyped
      def [](key)
        to_h[key.to_sym]
      end

      #: () -> Hash[Symbol, untyped]
      def to_h
        {
          :text => text,
          :page => page,
          :page_number => page_number,
          :marker => marker,
          :marked_content => marker,
          :tag => tag,
          :marker_tag => tag,
          :declaration => declaration,
          :owner => owner,
          :occurrence => occurrence,
          :occurrence_number => occurrence,
          :kind => kind,
          :replacement => replacement,
          :source_occurrences => source_occurrences,
          :form_invocation => form_invocation,
          :form_occurrences => form_invocations,
          :form_occurrence => form_occurrence,
          :form_label => form_label,
          :x => x,
          :y => y,
          :width => width,
          :font_size => font_size,
        }
      end

      #: (untyped) -> bool
      def ==(other)
        if other.is_a?(TextDraw)
          occurrence == other.occurrence && page_number == other.page_number
        elsif other.is_a?(Hash)
          other.all? { |key, value|
            key = key.to_sym
            if key == :page || key == :marker || key == :marked_content ||
               key == :declaration || key == :owner || key == :form_invocation ||
               key == :form_occurrences
              true
            else
              to_h.key?(key) && to_h[key] == value
            end
          }
        else
          super
        end
      end
    end

    # A concrete invocation of a Form XObject. The same Form may be painted
    # more than once; each invocation gets its own occurrence number and
    # owning marked-content context.
    class FormInvocation
      #: untyped
      attr_reader :page

      #: Symbol?
      attr_reader :label

      #: Integer
      attr_reader :index

      #: MarkedContent?
      attr_reader :marker

      #: MarkedContent?
      attr_reader :owner

      #: FormInvocation?
      attr_reader :parent

      #: untyped
      attr_reader :xobject

      #: (untyped, Symbol?, Integer, MarkedContent?, MarkedContent?,
      #:  FormInvocation?, untyped) -> void
      def initialize(page, label, index, marker, owner, parent, xobject)
        @page = page
        @label = label
        @index = index
        @marker = marker
        @owner = owner
        @parent = parent
        @xobject = xobject
        @draws = []
      end

      #: () -> Integer?
      def page_number
        page.number if page.respond_to?(:number)
      end

      alias :occurrence :index
      alias :form_occurrence :index
      alias :form_index :index

      #: () -> Array[TextDraw]
      def draws
        @draws
      end

      #: () -> Array[Integer]
      def draw_occurrences
        @draws.map(&:occurrence)
      end

      #: () -> Integer
      def count
        @draws.size
      end

      #: (TextDraw) -> void
      def add_draw(draw)
        @draws << draw
      end

      #: (untyped) -> untyped
      def [](key)
        to_h[key.to_sym]
      end

      #: () -> Hash[Symbol, untyped]
      def to_h
        {
          :page => page,
          :page_number => page_number,
          :label => label,
          :index => index,
          :occurrence => occurrence,
          :marker => marker,
          :owner => owner,
          :parent => parent,
          :draw_occurrences => draw_occurrences,
        }
      end
    end

    # The two ledgers produced for a page: the formal text (with outermost
    # ActualText replacements applied) and the original glyph paints that
    # actually occurred underneath it.
    class TextAudit
      #: untyped
      attr_reader :page

      #: PDF::Reader::PageTextReceiver
      attr_reader :receiver

      #: Hash[Symbol, untyped]
      attr_reader :options

      #: (untyped, PDF::Reader::PageTextReceiver, ?Hash[Symbol, untyped]) -> void
      def initialize(page, receiver, options = {})
        @page = page
        @receiver = receiver
        @options = options
        @formal_text = nil
        @original_text = nil
      end

      #: () -> String
      def formal_text
        @formal_text ||= begin
          runs = receiver.runs(options)
          mediabox = page_rectangles[:MediaBox]
          PDF::Reader::PageLayout.new(runs, mediabox).to_s
        end
      end

      alias :official_text :formal_text
      alias :canonical_text :formal_text
      alias :replacement_text :formal_text
      alias :text :formal_text

      #: () -> String
      def original_text
        @original_text ||= PDF::Reader::PageLayout.new(evidence, page_rectangles[:MediaBox]).to_s
      end

      alias :raw_text :original_text
      alias :source_text :original_text

      #: () -> Array[TextDraw]
      def formal_ledger
        receiver.formal_entries
      end

      alias :formal_runs :formal_ledger
      alias :official_ledger :formal_ledger
      alias :official_runs :formal_ledger

      #: () -> Array[PDF::Reader::TextRun]
      def runs
        receiver.runs(options)
      end

      #: () -> Array[TextDraw]
      def evidence
        receiver.evidence
      end

      #: () -> Hash[Symbol, untyped]
      def to_hash
        to_h
      end

      alias :drawings :evidence
      alias :draw_ledger :evidence
      alias :drawing_ledger :evidence
      alias :drawing_evidence :evidence
      alias :text_evidence :evidence
      alias :original_draws :evidence
      alias :original_runs :evidence
      alias :source_evidence :evidence

      #: () -> Array[TextDraw]
      def occurrences
        evidence
      end

      #: () -> Array[Integer]
      def occurrence_numbers
        evidence.map(&:occurrence)
      end

      #: (Integer) -> TextDraw?
      def occurrence(number)
        evidence.detect { |draw| draw.occurrence == number.to_i }
      end

      alias :draw_occurrence :occurrence
      alias :drawing :occurrence
      alias :draw :occurrence

      #: (Integer) -> TextDraw?
      def formal_occurrence(number)
        formal_ledger.detect { |entry| entry.occurrence == number.to_i }
      end

      #: () -> Array[MarkedContent]
      def markers
        receiver.markers
      end

      alias :marked_content :markers
      alias :marked_content_sequence :markers

      #: () -> Array[MarkedContent]
      def declarations
        markers.select(&:declaration?)
      end

      #: () -> Array[MarkedContent]
      def shadowed_declarations
        declarations.select(&:shadowed?)
      end

      alias :overridden_declarations :shadowed_declarations
      alias :shadowed_markers :shadowed_declarations

      #: () -> Array[FormInvocation]
      def form_invocations
        receiver.form_invocations
      end

      alias :forms :form_invocations
      alias :form_draws :form_invocations

      #: () -> Integer
      def draw_count
        evidence.size
      end

      #: () -> Integer
      def occurrence_count
        evidence.size
      end

      #: (untyped) -> untyped
      def [](key)
        to_h[key.to_sym]
      end

      #: (untyped, ?untyped) -> untyped
      def fetch(key, default = nil)
        to_h.fetch(key.to_sym, default)
      end

      #: () -> Array[Symbol]
      def keys
        to_h.keys
      end

      #: (untyped) -> bool
      def key?(key)
        to_h.key?(key.to_sym)
      end

      #: () -> Hash[Symbol, untyped]
      def to_h
        {
          :page => page,
          :page_number => page_number,
          :formal_text => formal_text,
          :official_text => formal_text,
          :formal_ledger => formal_ledger,
          :formal_runs => formal_runs,
          :text => formal_text,
          :original_text => original_text,
          :evidence => evidence,
          :drawings => evidence,
          :draw_ledger => evidence,
          :occurrences => evidence,
          :markers => markers,
          :declarations => declarations,
          :shadowed_declarations => shadowed_declarations,
          :overridden_declarations => shadowed_declarations,
          :form_invocations => form_invocations,
        }
      end

      #: () -> Integer?
      def page_number
        page.number if page.respond_to?(:number)
      end

      #: () -> String
      def inspect
        "#<PDF::Reader::TextAudit page=#{page_number} draws=#{draw_count} " \
          "formal=#{formal_text.inspect}>"
      end

      #: () -> Array[untyped]
      def to_ary
        [formal_text, evidence]
      end

      #: (untyped) -> bool
      def ==(other)
        if other.is_a?(Hash)
          to_h == other
        elsif other.is_a?(Array)
          to_ary == other
        else
          super
        end
      end

      private

      #: () -> Hash[Symbol, PDF::Reader::Rectangle]
      def page_rectangles
        page.rectangles
      end
    end

    TextEvidence = TextDraw
    PageTextAudit = TextAudit
    AuditLedger = TextAudit
  end
end
