# frozen_string_literal: true

require "selma"

class HTMLPipeline
  class NodeFilter
    # Generates a Table of Contents: an array of hashes containing:
    # * `href`: the relative link to the header
    # * `text`: the text of the header, including text wrapped in emphasis or
    #   ordinary links, but excluding the section anchor icon
    #
    # Section anchors are recognized as in-header links whose `href` starts
    # with `#` and that carry `aria-hidden="true"`. Only the first section
    # anchor of each header produces a table of contents entry; ordinary
    # in-page links inside headers are left untouched.
    #
    # The first occurrence of each section anchor name is preserved, along
    # with every `id` already present in the document (even when the element
    # carrying it appears later). A section anchor that cannot keep its name
    # receives the smallest available numeric suffix, applied to both its
    # `id` and `href`.
    #
    # The document is streamed twice with Selma (a read-only planning pass and
    # the rewriting pass); no DOM is built for the whole document.
    #
    # Examples
    #
    #  TocPipeline =
    #    HTMLPipeline.new [
    #      HTMLPipeline::TableOfContentsFilter
    #    ]
    #  # => #<HTMLPipeline:0x007fc13c4528d8...>
    #  orig = %(<h1>Ice cube</h1><p>is not for the pop chart</p>)
    #  # => "<h1>Ice cube</h1><p>is not for the pop chart</p>"
    #  result = {}
    #  # => {}
    #  TocPipeline.call(orig, {}, result)
    #  # => {:toc=> ...}
    #  result[:toc]
    #  # => "{:href=>"#ice-cube", :text=>"Ice cube"}"
    #  result[:output].to_s
    #  # => "<h1>\n<a id=\"ice-cube\" class=\"anchor\" href=\"#ice-cube\">..."
    class TableOfContentsFilter < NodeFilter
      HEADER_TAGS = %w[h1 h2 h3 h4 h5 h6].freeze
      private_constant :HEADER_TAGS

      HEADER_SELECTOR = HEADER_TAGS.join(", ")
      ANCHOR_IN_HEADER_SELECTOR = HEADER_TAGS.map { |tag| "#{tag} a[href]" }.join(", ")

      SELECTOR = Selma::Selector.new(
        match_element: "#{HEADER_SELECTOR}, #{ANCHOR_IN_HEADER_SELECTOR}",
        match_text_within: HEADER_SELECTOR,
      )

      # Read-only streaming pass: reserves the ids already present in the
      # document and records section anchors in document order.
      SCANNER_SELECTOR = Selma::Selector.new(
        match_element: "#{HEADER_SELECTOR}, [id], #{ANCHOR_IN_HEADER_SELECTOR}",
      )

      def selector
        SELECTOR
      end

      # The icon that will be placed next to an anchored rendered markdown header
      def anchor_html
        @context[:anchor_html] || %(<span aria-hidden="true" class="anchor"></span>)
      end

      # The class that will be attached on the anchored rendered markdown header
      def classes
        context[:classes] || "anchor"
      end

      def after_initialize
        result[:toc] = []
        @anchor_ids = []
        @current_header = nil
        @section_anchor_depth = 0
      end

      # Streaming pre-pass invoked by HTMLPipeline before the rewriting pass.
      # Collects existing ids and section anchors, then assigns each section
      # anchor a final id without building a DOM. It runs with the same
      # sanitizer as the rewriting pass so URL-bearing attributes (such as
      # `href`) are normalized identically in both passes.
      def prepare(html, sanitizer: nil)
        scanner = Scanner.new
        Selma::Rewriter.new(sanitizer: sanitizer, handlers: [scanner]).rewrite(html)
        @anchor_ids = self.class.plan_anchor_ids(scanner.anchor_raw_ids, scanner.blocking_ids)
      end

      def handle_element(element)
        tag = element.tag_name

        if HEADER_TAGS.include?(tag)
          @current_header = { text: +"", anchor_id: nil }
          @section_anchor_depth = 0
          return
        end

        return unless header_anchor?(element)

        if aria_hidden_anchor?(element)
          @section_anchor_depth += 1
          rewrite_section_anchor(element) unless @current_header[:anchor_id]
        end
      end

      def on_end_tag(end_tag)
        tag = end_tag.tag_name

        if tag == "a"
          @section_anchor_depth -= 1 if @section_anchor_depth.positive?
          return
        end

        return unless HEADER_TAGS.include?(tag)

        header = @current_header
        @current_header = nil
        @section_anchor_depth = 0
        return unless header && header[:anchor_id]

        result[:toc] << {
          href: "##{header[:anchor_id]}",
          text: normalize_text(header[:text]),
        }
      end

      def handle_text_chunk(text)
        return unless @current_header
        return if @section_anchor_depth.positive?

        @current_header[:text] << text.to_s
      end

      # Assigns final ids to the ordered section anchor raw ids.
      #
      # Existing ids always win. The first section anchor claiming a name keeps
      # it; collisions get the smallest unused numeric suffix, continuing past
      # suffixes already present in the document.
      def self.plan_anchor_ids(raw_ids, blocking_ids)
        taken = blocking_ids.dup
        counters = seed_counters(blocking_ids)

        raw_ids.map do |candidate|
          if taken.key?(candidate)
            assign_suffixed_id(candidate, taken, counters)
          else
            taken[candidate] = true
            candidate
          end
        end
      end

      def self.seed_counters(ids)
        ids.each_key.with_object({}) do |id, counters|
          match = id.match(/\A(?<base>.*)-(?<number>\d+)\z/)
          next unless match

          base = match[:base]
          counters[base] = [counters[base] || 0, match[:number].to_i].max
        end
      end
      private_class_method :seed_counters

      def self.assign_suffixed_id(candidate, taken, counters)
        base = candidate.sub(/-\d+\z/, "")
        number = counters[base] || 0

        loop do
          number += 1
          candidate_id = "#{base}-#{number}"
          next if taken.key?(candidate_id)

          counters[base] = number
          taken[candidate_id] = true
          break candidate_id
        end
      end
      private_class_method :assign_suffixed_id

      private

      def rewrite_section_anchor(element)
        final_id = @anchor_ids.shift
        @current_header[:anchor_id] = final_id

        element["id"] = final_id
        element["href"] = "##{final_id}"
        element["class"] = classes
        element.set_inner_content(anchor_html, as: :html)
      end

      def header_anchor?(element)
        element.tag_name == "a" &&
          element.ancestors.any? { |ancestor| HEADER_TAGS.include?(ancestor) } &&
          element["href"]&.start_with?("#")
      end

      def aria_hidden_anchor?(element)
        element["aria-hidden"] == "true"
      end

      def normalize_text(text)
        text.gsub(/[[:space:]]+/, " ").strip
      end

      # Read-only Selma handler backing the planning pass.
      class Scanner
        attr_reader :blocking_ids, :anchor_raw_ids

        def selector
          SCANNER_SELECTOR
        end

        def initialize
          @blocking_ids = {}
          @anchor_raw_ids = []
          @header_has_section_anchor = false
        end

        def handle_element(element)
          tag = element.tag_name

          if HEADER_TAGS.include?(tag)
            @header_has_section_anchor = false
          elsif section_anchor?(element)
            @header_has_section_anchor = true
            @anchor_raw_ids << element["href"][1..]
          elsif element.has_attribute?("id")
            @blocking_ids[element["id"]] = true
          end
        end

        def on_end_tag(end_tag)
          return unless HEADER_TAGS.include?(end_tag.tag_name)

          @header_has_section_anchor = false
        end

        private

        def section_anchor?(element)
          return false unless element.tag_name == "a"
          return false if @header_has_section_anchor
          return false unless element.ancestors.any? { |ancestor| HEADER_TAGS.include?(ancestor) }

          href = element["href"]
          return false unless href&.start_with?("#")

          element["aria-hidden"] == "true"
        end
      end

      private_constant :Scanner
    end
  end
end
