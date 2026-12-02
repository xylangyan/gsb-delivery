# frozen_string_literal: true
require_relative 'helper'

module Psych
  class TestFragmentBundler < TestCase
    ALPHA = 'tag:review.alpha.example,2026:'
    BETA  = 'tag:review.beta.example,2026:'
    GAMMA = 'tag:review.gamma.example,2026:'

    def approved
      {
        ALPHA => ['!v!', '!w!'],
        BETA  => ['!v!', '!w!'],
        GAMMA => ['!v!', '!w!'],
      }
    end

    def fragment number, prefix, body, handle: '!v!'
      {
        number: number,
        yaml: "%TAG #{handle} #{prefix}\n--- #{handle}record\n#{body}",
      }
    end

    def test_two_prefixes_share_one_document
      one = fragment(1, ALPHA, "site: alpha\nkind: #{'!v!v'} 1\n")
      two = fragment(2, BETA,  "site: beta\nkind: #{'!v!v'} 2\n")

      bundle = Psych.bundle_fragments([one, two], approved: approved)

      assert_equal 1, bundle.document_count
      assert_equal [1, 2], bundle.to_h[:documents].first[:fragments]
      assert_equal [['!v!', ALPHA], ['!w!', BETA]],
        bundle.to_h[:documents].first[:tag_directives]
    end

    def test_three_prefixes_need_two_documents
      fragments = [
        fragment(1, ALPHA, "site: alpha\n"),
        fragment(2, BETA,  "site: beta\n"),
        fragment(3, GAMMA, "site: gamma\n"),
      ]

      bundle = Psych.bundle_fragments(fragments, approved: approved)

      assert_equal 2, bundle.document_count
      assert_equal [[1, 2], [3]], bundle.to_h[:documents].map { |doc| doc[:fragments] }
      assert_equal [1, 2, 3], bundle.to_h[:placements].map { |p| p[:number] }
    end

    def test_same_uri_reuses_existing_directive
      fragments = [
        fragment(1, ALPHA, "site: alpha\n"),
        fragment(2, BETA,  "site: beta\n"),
        fragment(4, ALPHA, "site: alpha again\nkind: #{'!v!v'} 4\n"),
      ]

      bundle = Psych.bundle_fragments(fragments, approved: approved)

      assert_equal 1, bundle.document_count
      assert_equal [1, 2, 4], bundle.to_h[:documents].first[:fragments]
      alpha_tags = bundle.to_h[:placements].select { |p| [1, 4].include?(p[:number]) }
      assert_equal [['!v!record'], ['!v!record', '!v!v']],
        alpha_tags.map { |p| p[:tags].values }
    end

    def test_mapping_sequence_and_scalar_tags_survive_reparse
      yaml = <<~YAML
        %TAG !v! #{ALPHA}
        --- !v!record
        map: !v!map
          key: !v!v one
        list: !v!list
        - !v!v two
        - !v!v three
        scalar: !v!v value
      YAML

      bundle = Psych.bundle_fragments([{number: 9, yaml: yaml}], approved: approved)
      document = Psych.parse_stream(bundle.yaml).children.first.root
      reparsed = document.children[1]

      assert_equal 'tag:review.alpha.example,2026:record', reparsed.tag
      map = reparsed.children[1]
      assert_equal 'tag:review.alpha.example,2026:map', map.tag
      assert_equal 'tag:review.alpha.example,2026:v', map.children[1].tag
      assert_equal 'one', map.children[1].value

      list = reparsed.children[3]
      assert_equal 'tag:review.alpha.example,2026:list', list.tag
      assert_equal ['tag:review.alpha.example,2026:v'] * 2,
        list.children.map(&:tag)
      assert_equal %w[two three], list.children.map(&:value)

      scalar = reparsed.children[5]
      assert_equal 'tag:review.alpha.example,2026:v', scalar.tag
      assert_equal 'value', scalar.value
    end

    def test_identical_visible_text_keeps_distinct_tags
      fragments = [
        fragment(1, ALPHA, "text: same\n"),
        fragment(2, BETA,  "text: same\n"),
      ]

      bundle = Psych.bundle_fragments(fragments, approved: approved)
      document = Psych.parse_stream(bundle.yaml).children.first.root
      first = document.children[1]
      second = document.children[3]

      assert_equal ['same', 'same'], [first.children[1].value, second.children[1].value]
      assert_equal [ALPHA + 'record', BETA + 'record'], [first.tag, second.tag]
    end

    def test_unaligned_fragment_numbers_do_not_decide_packing
      fragments = [
        fragment(30, GAMMA, "site: gamma\n"),
        fragment(10, ALPHA, "site: alpha\n"),
        fragment(20, BETA,  "site: beta\n"),
      ]

      bundle = Psych.bundle_fragments(fragments, approved: approved)

      assert_equal 2, bundle.document_count
      assert_equal [[10, 20], [30]],
        bundle.to_h[:documents].map { |doc| doc[:fragments] }
      assert_equal [10, 20, 30], bundle.yaml.scan(/^(\d+):/).flatten.map(&:to_i)
    end

    def test_document_limit_reports_conflicting_fragments
      fragments = [
        fragment(1, ALPHA, "site: alpha\n"),
        fragment(2, BETA,  "site: beta\n"),
        fragment(3, GAMMA, "site: gamma\n"),
      ]

      error = assert_raise(FragmentDocumentLimitError) do
        Psych.bundle_fragments(fragments, approved: approved, max_documents: 1)
      end

      assert_equal :document_limit_exceeded, error.reason
      assert_equal 2, error.details[:required_documents]
      assert_equal [[1, 2, 3]], error.conflicts
      assert_equal [1, 2, 3], error.fragments
    end

    def test_unresolved_source_tag_is_distinct
      error = assert_raise(UnresolvedSourceTagError) do
        Psych.bundle_fragments(
          [{number: 1, yaml: "--- !v!record\nsite: alpha\n"}],
          approved: approved
        )
      end

      assert_equal :unresolved_source_tag, error.reason
      assert_equal [1], error.fragments
      assert_match(/undefined tag handle|undeclared/, error.message)
    end

    def test_unapproved_prefix_is_distinct
      error = assert_raise(UnapprovedTagError) do
        Psych.bundle_fragments(
          [{number: 8, yaml: "%TAG !v! tag:other.example,2026:\n--- !v!record\n"}],
          approved: approved
        )
      end

      assert_equal :no_approved_spelling, error.reason
      assert_equal [8], error.fragments
    end

    def test_one_handle_per_prefix_uses_more_documents
      bundle = Psych.bundle_fragments(
        [{number: 1, yaml: "%TAG !v! #{ALPHA}\n--- !v!record\n"},
         {number: 2, yaml: "%TAG !v! #{BETA}\n--- !v!record\n"},
         {number: 3, yaml: "%TAG !v! #{GAMMA}\n--- !v!record\n"}],
        approved: {ALPHA => ['!v!'], BETA => ['!v!'], GAMMA => ['!v!']}
      )

      assert_equal 3, bundle.document_count
      assert_equal [[1], [2], [3]],
        bundle.to_h[:documents].map { |doc| doc[:fragments] }
    end

    def test_business_tags_are_not_converted_to_ruby
      yaml = <<~YAML
        %TAG !v! #{ALPHA}
        --- !v!Kernel
        run: !v!system echo nope
      YAML

      bundle = nil
      assert_nothing_raised do
        bundle = Psych.bundle_fragments([{number: 1, yaml: yaml}], approved: approved)
      end
      document = Psych.parse_stream(bundle.yaml).children.first.root
      assert_equal 'tag:review.alpha.example,2026:Kernel', document.children[1].tag
    end

    def test_string_fragments_use_hash_numbers
      bundle = Psych.bundle_fragments(
        {'5' => "%TAG !v! #{ALPHA}\n--- !v!record\nsite: alpha\n"},
        approved: approved
      )

      assert_equal ['5'], bundle.to_h[:placements].map { |p| p[:number] }
      assert_equal ['5'], bundle.to_h[:documents].first[:fragments]
    end

    def test_source_tags_are_read_without_loading_ruby_classes
      yaml = <<~YAML
        %TAG !v! #{ALPHA}
        --- !v!Object
        method: !v!send
        args: !v!v
        - system
        - echo
      YAML

      bundle = nil
      assert_nothing_raised do
        bundle = Psych.bundle_fragments([{number: 1, yaml: yaml}], approved: approved)
      end

      root = bundle.fragment_nodes['1']
      assert_equal ALPHA + 'Object', root.tag
      assert_equal ALPHA + 'send', root.children[1].tag
      assert_equal ALPHA + 'v', root.children[3].tag
      assert_equal %w[system echo], root.children[3].children.map(&:value)
    end

    def test_existing_emitter_still_uses_its_default_spelling
      document = Nodes::Document.new(
        [],
        [['!v!', ALPHA]],
        false
      )
      document.children << Nodes::Scalar.new('x', nil, ALPHA + 'v', false, false, 1)
      stream = Nodes::Stream.new
      stream.children << document

      assert_equal "%TAG !v! #{ALPHA}\n--- !v!v x\n", stream.to_yaml
    end

    def test_exact_prefix_tag_cannot_be_spelled_as_a_short_handle
      error = assert_raise(UnapprovedTagError) do
        Psych.bundle_fragments(
          [{number: 1, yaml: "--- !<#{ALPHA}> value\n"}],
          approved: approved
        )
      end

      assert_equal :no_approved_spelling, error.reason
      assert_equal ALPHA, error.details[:tag]
    end

    def test_failure_receipt_names_fragments_and_reasons
      fragments = [
        fragment(1, ALPHA, "site: alpha\n"),
        fragment(2, BETA,  "site: beta\n"),
        fragment(3, GAMMA, "site: gamma\n"),
      ]

      error = assert_raise(FragmentDocumentLimitError) do
        Psych.bundle_fragments(fragments, approved: approved, max_documents: 1)
      end

      assert_equal [1, 2, 3], error.blocked_fragments
      assert_equal [[1, 2, 3]], error.conflicting_fragments
      assert_equal [[1, 2, 3]], error.details[:conflicts] if error.details.key?(:conflicts)
    end

    def test_bundle_yaml_writes_to_io_and_accepts_options
      bundle = Psych.bundle_fragments(
        [fragment(1, ALPHA, "a: 1\n")],
        approved: approved
      )
      io = StringIO.new

      assert_same io, bundle.yaml(io)
      assert_equal bundle.to_h[:yaml], io.string
      assert_match(/\n    a: 1\n/, bundle.yaml(indentation: 4))
    end
  end
end
