# frozen_string_literal: true

require "test_helper"
require "html_pipeline/node_filter/table_of_contents_filter"

class HTMLPipeline
  class NodeFilter
    class TableOfContentsFilterTest < Minitest::Test
      TocFilter = HTMLPipeline::NodeFilter::TableOfContentsFilter

      TocPipeline =
        HTMLPipeline.new(convert_filter: HTMLPipeline::ConvertFilter::MarkdownFilter.new, node_filters: [
          TocFilter.new,
        ])

      FragmentPipeline =
        HTMLPipeline.new(sanitization_config: nil, node_filters: [
          TocFilter.new(context: { anchor_html: %(<span>¶</span>) }),
        ])

      ANCHORED_HTML = <<~HTML.delete("\n")
        <h2>第一季 <a href="#spring" aria-hidden="true"></a><em>春讯</em> &amp; <a href="#sources">来源</a> 尾声</h2>
        <h2>编辑说明 <a href="#spring">去首篇</a></h2>
        <h2><strong>第二页</strong> <a href="#spring" aria-hidden="true"></a> 续篇</h2>
        <h2><a href="#spring-1" aria-hidden="true"></a>个别公告</h2>
        <p id="spring-2">固定附录</p>
        <p id="sources"><a href="#spring-2">去附录</a></p>
      HTML

      EXPECTED_ANCHORED_TOC = [
        { href: "#spring", text: "第一季 春讯 &amp; 来源 尾声" },
        { href: "#spring-3", text: "第二页 续篇" },
        { href: "#spring-1", text: "个别公告" },
      ].freeze

      def toc_s(content)
        result = TocPipeline.call(content, context: {}, result: result)
        result[:toc].to_s
      end

      def section_anchor(id)
        %(<a href="##{id}" aria-hidden="true" id="#{id}" class="anchor"><span>¶</span></a>)
      end

      def test_anchors_and_list_are_added_properly
        orig = %(# Ice cube\n\nWill swarm on any motherfucker in a blue uniform)
        result = TocPipeline.call(orig)

        assert_includes(result[:output], "<a href=")
      end

      def test_custom_anchor_html_added_properly
        orig = %(# Ice cube)
        expected = %(<h1><a href="#ice-cube" aria-hidden="true" id="ice-cube" class="anchor">#</a>Ice cube</h1>)
        pipeline = HTMLPipeline.new(convert_filter: HTMLPipeline::ConvertFilter::MarkdownFilter.new, node_filters: [
          TocFilter.new(context: { anchor_html: "#" }),
        ])
        result = pipeline.call(orig)

        assert_equal(expected, result[:output])
      end

      def test_toc_list_added_properly
        orig = %(# Ice cube\n\nWill swarm on any motherfucker in a blue uniform)
        result = TocPipeline.call(orig)

        assert_equal({ href: "#ice-cube", text: "Ice cube" }, result[:toc].first)
      end

      def test_anchors_have_sane_names
        orig = %(# Dr. Dre\n\n# Ice Cube\n\n# Eazy-E\n\n# MC Ren)

        result = TocPipeline.call(orig)[:output]

        assert_includes(result, '"dr-dre"')
        assert_includes(result, '"ice-cube"')
        assert_includes(result, '"eazy-e"')
        assert_includes(result, '"mc-ren"')
      end

      def test_anchors_have_aria_hidden
        orig = "# Straight Outta Compton"
        result = TocPipeline.call(orig)[:output]

        assert_includes(result, 'aria-hidden="true"')
      end

      def test_toc_hrefs_have_sane_values
        orig = %(# Dr. Dre\n\n# Ice Cube\n\n# Eazy-E\n\n# MC Ren)
        result = TocPipeline.call(orig)[:output]

        assert_includes(result, '"#dr-dre"')
        assert_includes(result, '"#ice-cube"')
        assert_includes(result, '"#eazy-e"')
        assert_includes(result, '"#mc-ren"')
      end

      def test_dupe_headers_have_unique_trailing_identifiers
        orig = <<~STR
          # Straight Outta Compton

          ## Dopeman

          ### Express Yourself

          # Dopeman
        STR

        result = TocPipeline.call(orig)[:output]

        assert_includes(result, '"dopeman"')
        assert_includes(result, '"dopeman-1"')
      end

      def test_dupe_headers_have_unique_toc_anchors
        orig = <<~STR
          # Straight Outta Compton

          ## Dopeman

          ### Express Yourself

          # Dopeman
        STR

        assert_includes(toc_s(orig), '"#dopeman"')
        assert_includes(toc_s(orig), '"#dopeman-1"')
      end

      def test_all_header_tags_are_found_when_adding_anchors
        orig = <<~STR
          # "Funky President" by James Brown
          ## "It's My Thing" by Marva Whitney
          ### "Boogie Back" by Roy Ayers
          #### "Feel Good" by Fancy
          ##### "Funky Drummer" by James Brown
          ###### "Ruthless Villain" by Eazy-E
        STR

        result = TocPipeline.call(orig, context: {}, result: result)

        doc = Nokogiri::HTML(result[:output])

        assert_equal(6, doc.search("a").size)
      end

      def test_toc_outputs_escaped_html
        orig = %(# &lt;img src="x" onerror="alert(42)"&gt;)

        refute_includes(toc_s(orig), %(<img src="x" onerror="alert(42)">))
      end

      def test_toc_is_complete
        orig = <<~STR
          # "Funky President" by James Brown
          ## "It's My Thing" by Marva Whitney
          ### "Boogie Back" by Roy Ayers
          #### "Feel Good" by Fancy
          ##### "Funky Drummer" by James Brown
          ###### "Ruthless Villain" by Eazy-E
        STR

        result = TocPipeline.call(orig)[:toc]
        expected = [
          { href: "#funky-president-by-james-brown", text: "&quot;Funky President&quot; by James Brown" },
          { href: "#its-my-thing-by-marva-whitney", text: "&quot;It's My Thing&quot; by Marva Whitney" },
          { href: "#boogie-back-by-roy-ayers", text: "&quot;Boogie Back&quot; by Roy Ayers" },
          { href: "#feel-good-by-fancy", text: "&quot;Feel Good&quot; by Fancy" },
          { href: "#funky-drummer-by-james-brown", text: "&quot;Funky Drummer&quot; by James Brown" },
          { href: "#ruthless-villain-by-eazy-e", text: "&quot;Ruthless Villain&quot; by Eazy-E" },
        ]

        0..6.times do |i|
             assert_equal(expected[i], result[i])
           end
      end

      def test_anchors_with_utf8_characters
        orig = <<~STR
          # 日本語

          # Русский
        STR

        rendered_h1s = Nokogiri::HTML(TocPipeline.call(orig)[:output]).search("h1").map(&:to_s)

        assert_equal(
          "<h1>\n<a href=\"#%E6%97%A5%E6%9C%AC%E8%AA%9E\" aria-hidden=\"true\" id=\"%E6%97%A5%E6%9C%AC%E8%AA%9E\" class=\"anchor\"><span aria-hidden=\"true\" class=\"anchor\"></span></a>日本語</h1>",
          rendered_h1s[0],
        )
        assert_equal(
          "<h1>\n<a href=\"#%D1%80%D1%83%D1%81%D1%81%D0%BA%D0%B8%D0%B9\" aria-hidden=\"true\" id=\"%D1%80%D1%83%D1%81%D1%81%D0%BA%D0%B8%D0%B9\" class=\"anchor\"><span aria-hidden=\"true\" class=\"anchor\"></span></a>Русский</h1>",
          rendered_h1s[1],
        )
      end

      def test_toc_with_utf8_characters
        orig = <<~STR
          # 日本語

          # Русский
        STR

        result = TocPipeline.call(orig)[:toc]

        expected = [
          {
            href: "#%E6%97%A5%E6%9C%AC%E8%AA%9E",
            text: "日本語",
          },
          {
            href: "#%D1%80%D1%83%D1%81%D1%81%D0%BA%D0%B8%D0%B9",
            text: "Русский",
          },
        ]

        0..2.times do |i|
          assert_equal(expected[i], result[i])
        end
      end

      def test_fragment_toc_includes_emphasis_and_ordinary_link_text
        result = FragmentPipeline.call(ANCHORED_HTML)

        assert_equal(EXPECTED_ANCHORED_TOC, result[:toc])
      end

      def test_fragment_section_anchors_are_rewritten_with_single_icon
        result = FragmentPipeline.call(ANCHORED_HTML)

        %w[spring spring-3 spring-1].each do |id|
          assert_includes(result[:output], section_anchor(id))
        end
        assert_equal(3, result[:output].scan(%r{<span>¶</span>}).size)
      end

      def test_fragment_ordinary_in_page_links_are_untouched
        result = FragmentPipeline.call(ANCHORED_HTML)

        [
          %(<a href="#sources">来源</a>),
          %(<a href="#spring">去首篇</a>),
          %(<a href="#spring-2">去附录</a>),
        ].each { |link| assert_includes(result[:output], link) }
      end

      def test_fragment_headers_without_section_anchor_have_no_toc_entry
        result = FragmentPipeline.call(ANCHORED_HTML)

        assert_equal(3, result[:toc].size)
      end

      def test_fragment_existing_ids_block_section_anchors_even_when_later
        html = ANCHORED_HTML + %(<p id="spring">首篇附录</p>)
        expected = [
          { href: "#spring-3", text: "第一季 春讯 &amp; 来源 尾声" },
          { href: "#spring-4", text: "第二页 续篇" },
          { href: "#spring-1", text: "个别公告" },
        ]

        result = FragmentPipeline.call(html)

        assert_equal(expected, result[:toc])
        assert_includes(result[:output], %(<p id="spring">首篇附录</p>))
        assert_includes(result[:output], %(<a href="#spring">去首篇</a>))
      end

      def test_fragment_processing_is_idempotent
        first = FragmentPipeline.call(ANCHORED_HTML)
        second = FragmentPipeline.call(first[:output])

        assert_equal(first[:toc], second[:toc])
        assert_equal(first[:output], second[:output])
        assert_equal(EXPECTED_ANCHORED_TOC, second[:toc])
        refute(second[:toc].any? { |entry| entry[:text].include?("¶") })
      end

      def test_fragment_headers_with_only_ordinary_links_produce_empty_toc
        html = %(<h2>引用 <a href="#sources">来源</a></h2><p id="sources">资料</p>)

        result = FragmentPipeline.call(html)

        assert_empty(result[:toc])
        assert_equal(html, result[:output])
      end

      def test_fragment_pipeline_runs_keep_independent_tocs
        first = FragmentPipeline.call(ANCHORED_HTML)
        appended = FragmentPipeline.call(ANCHORED_HTML + %(<p id="spring">首篇附录</p>))
        ordinary = FragmentPipeline.call(%(<h2>引用 <a href="#sources">来源</a></h2><p id="sources">资料</p>))

        assert_equal(EXPECTED_ANCHORED_TOC, first[:toc])
        assert_equal("#spring-3", appended[:toc].first[:href])
        assert_empty(ordinary[:toc])
      end
    end
  end
end
