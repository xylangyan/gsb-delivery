# frozen_string_literal: true
require_relative 'helper'

module Psych
  class TestFragmentBundlerEdge < TestCase
    ALPHA = 'tag:edge.alpha.example,2026:'
    BETA  = 'tag:edge.beta.example,2026:'
    GAMMA = 'tag:edge.gamma.example,2026:'

    def approved
      {
        ALPHA => %w[!v! !w!],
        BETA  => %w[!v! !w!],
        GAMMA => %w[!v! !w!],
      }
    end

    def doc prefix, body, number: 1
      {number: number, yaml: "%TAG !v! #{prefix}\n--- !v!record\n#{body}"}
    end

    def test_same_uri_nodes_share_one_binding
      yaml = <<~YAML
        %TAG !v! #{ALPHA}
        --- !v!record
        a: !v!v 1
        b: !v!v 1
        c: !v!v 1
      YAML

      bundle = Psych.bundle_fragments([{number: 1, yaml: yaml}], approved: approved)

      assert_equal [['!v!', ALPHA]], bundle.to_h[:documents].first[:tag_directives]
      assert_equal({'tag:edge.alpha.example,2026:record' => '!v!record',
                    'tag:edge.alpha.example,2026:v' => '!v!v'},
                   bundle.to_h[:placements].first[:tags])
    end

    def test_cross_fragment_anchor_names_are_isolated
      fragments = [
        doc(ALPHA, "x: &a !v!v 1\ny: *a\n", number: 1),
        doc(BETA,  "x: &a !v!v 2\ny: *a\n", number: 2),
      ]

      bundle = Psych.bundle_fragments(fragments, approved: approved)
      mapping = Psych.parse_stream(bundle.yaml).children.first.root
      first = mapping.children[1]
      second = mapping.children[3]

      assert_equal 'a', first.children[1].anchor
      assert_equal 'a', first.children[3].anchor
      assert_equal 'f2_a', second.children[1].anchor
      assert_equal 'f2_a', second.children[3].anchor
      assert_equal BETA + 'record', second.tag
    end

    def test_anchors_within_one_fragment_are_unchanged
      yaml = "%TAG !v! #{ALPHA}\n--- &r !v!record\nx: &a !v!v 1\ny: *a\nself: *r\n"

      bundle = Psych.bundle_fragments([{number: 1, yaml: yaml}], approved: approved)
      mapping = Psych.parse_stream(bundle.yaml).children.first.root
      value = mapping.children[1]

      assert_equal 'r', value.anchor
      assert_equal 'a', value.children[1].anchor
      assert_equal 'a', value.children[3].anchor
      assert_equal 'r', value.children[5].anchor
    end

    def test_bidirectional_alias_survives
      yaml = "--- &root\nself: *root\n"

      bundle = Psych.bundle_fragments([{number: 1, yaml: yaml}], approved: approved)
      mapping = Psych.parse_stream(bundle.yaml).children.first.root
      value = mapping.children[1]

      assert_equal 'root', value.anchor
      assert_equal 'root', value.children[1].anchor
    end

    def test_scalar_values_keep_exact_content
      values = ['plain', 'true', '012', "a\nb\n", '', ' a ', 'a: b', 'null']
      body = values.each_with_index.map { |value, index| "k#{index}: #{value.inspect}\n" }.join
      yaml = "%TAG !v! #{ALPHA}\n--- !v!record\n#{body}"

      bundle = Psych.bundle_fragments([{number: 1, yaml: yaml}], approved: approved)
      root = Psych.parse_stream(bundle.yaml).children.first.root.children[1]
      actual = root.children.each_slice(2).map { |pair| pair[1].value }

      assert_equal values, actual
    end

    def test_bare_local_tag_is_readable_but_needs_approval
      error = assert_raise(UnapprovedTagError) do
        Psych.bundle_fragments(
          [{number: 1, yaml: "--- !custom thing\n"}],
          approved: approved
        )
      end

      assert_equal :no_approved_spelling, error.reason
      assert_equal [1], error.fragments
    end

    def test_undeclared_handle_is_unresolved
      error = assert_raise(UnresolvedSourceTagError) do
        Psych.bundle_fragments(
          [{number: 1, yaml: "--- !v!record\n"}],
          approved: approved
        )
      end

      assert_equal :unresolved_source_tag, error.reason
      assert_equal [1], error.fragments
    end

    def test_unapproved_uri_from_declared_handle_is_no_spelling
      error = assert_raise(UnapprovedTagError) do
        Psych.bundle_fragments(
          [{number: 1, yaml: "%TAG !v! tag:elsewhere.example,2026:\n--- !v!record\n"}],
          approved: approved
        )
      end

      assert_equal :no_approved_spelling, error.reason
      assert_equal [1], error.fragments
    end

    def test_standard_yaml_prefix_can_be_approved
      yaml = "--- !!str text\n"

      bundle = Psych.bundle_fragments(
        [{number: 1, yaml: yaml}],
        approved: {'tag:yaml.org,2002:' => ['!!']}
      )

      assert_equal [['!!', 'tag:yaml.org,2002:']], bundle.tag_directives.first
      root = Psych.parse_stream(bundle.yaml).children.first.root
      assert_equal 'tag:yaml.org,2002:str', root.children[1].tag
      assert_equal 'text', root.children[1].value
    end

    def test_standard_prefix_can_use_a_nonstandard_approved_handle
      bundle = Psych.bundle_fragments(
        [{number: 1, yaml: "--- !!str text\n"}],
        approved: {'tag:yaml.org,2002:' => ['!t!']}
      )

      assert_equal [['!t!', 'tag:yaml.org,2002:']],
        bundle.to_h[:documents].first[:tag_directives]
      assert_equal 'tag:yaml.org,2002:str', bundle.fragment(1).tag
      assert_equal 'text', bundle.fragment(1).value
    end

    def test_same_prefix_may_bind_multiple_approved_handles
      fragments = [
        {number: 1, yaml: "%TAG !local! #{ALPHA}\n--- !local!record\na: !local!v 1\n"},
      ]

      bundle = Psych.bundle_fragments(fragments, approved: approved)

      assert_equal '!v!record', bundle.to_h[:placements].first[:tags][ALPHA + 'record']
    end

    def test_receipt_exposes_documents_fragments_and_aliases
      fragments = [
        doc(ALPHA, "a: 1\n", number: 1),
        doc(BETA,  "b: 2\n", number: 2),
      ]

      bundle = Psych.bundle_fragments(fragments, approved: approved)
      receipt = bundle.receipt

      assert_equal receipt, bundle.to_h
      assert_equal 1, receipt[:document_count]
      assert_equal [[1, 2]], receipt[:documents].map { |entry| entry[:fragment_numbers] }
      assert_equal [1, 2], receipt[:assignments].map { |entry| entry[:fragment_number] }
      assert_equal receipt[:assignments], bundle[:placements]
    end

    def test_empty_fragment_list_is_an_empty_stream
      bundle = Psych.bundle_fragments([], approved: approved)

      assert_equal 0, bundle.document_count
      assert_equal '', bundle.yaml
      assert_equal true, bundle.verified?
    end

    def test_default_emitter_is_unchanged
      node = Nodes::Scalar.new('x', nil, ALPHA + 'v', false, false, 1)
      document = Nodes::Document.new([], [['!v!', ALPHA]], false)
      document.children << node
      stream = Nodes::Stream.new
      stream.children << document

      assert_equal "%TAG !v! #{ALPHA}\n--- !v!v x\n", stream.to_yaml
    end

    def test_fragment_number_can_be_a_string_in_hash_form
      bundle = Psych.bundle_fragments(
        {'site-a' => "%TAG !v! #{ALPHA}\n--- !v!record\n"},
        approved: approved
      )

      assert_equal ['site-a'], bundle.to_h[:placements].map { |entry| entry[:number] }
      assert_equal ['site-a'], bundle.to_h[:documents].first[:fragments]
    end

    def test_duplicate_fragment_numbers_are_rejected
      fragments = [
        {number: 4, yaml: "%TAG !v! #{ALPHA}\n--- !v!record\n"},
        {number: 4, yaml: "%TAG !v! #{BETA}\n--- !v!record\n"},
      ]

      assert_raise(ArgumentError) do
        Psych.bundle_fragments(fragments, approved: approved)
      end
    end

    def test_document_and_stream_nodes_can_be_bundled_directly
      stream = Psych.parse_stream(
        "%TAG !v! #{ALPHA}\n--- !v!record\na: 1\n...\n" \
        "%TAG !v! #{BETA}\n--- !v!record\nb: 2\n"
      )

      bundle = stream.bundle(approved: approved)

      assert_equal 1, bundle.document_count
      assert_equal [1, 2], bundle.to_h[:documents].first[:fragments]
      assert_equal ALPHA + 'record', bundle.fragment(1).tag
      assert_equal BETA + 'record', bundle.fragment(2).tag
    end

    def test_document_node_supplies_its_directives
      document = Psych.parse("%TAG !v! #{ALPHA}\n--- !v!record\na: 1\n")

      bundle = document.bundle(approved: approved, number: 9)

      assert_equal [9], bundle.to_h[:documents].first[:fragments]
      assert_equal ALPHA + 'record', bundle.fragment(9).tag
    end

    def test_multiple_documents_have_separate_directive_tables
      fragments = [
        doc(ALPHA, "a: 1\n", number: 1),
        doc(BETA,  "b: 2\n", number: 2),
        doc(GAMMA, "c: 3\n", number: 3),
      ]

      bundle = Psych.bundle_fragments(fragments, approved: approved)
      tables = bundle.to_h[:documents].map { |entry| entry[:tag_directives] }

      assert_equal 2, tables.length
      assert_equal [['!v!', ALPHA], ['!w!', BETA]], tables[0]
      assert_equal [['!v!', GAMMA]], tables[1]
      refute_equal tables[0], tables[1]
    end
  end
end
