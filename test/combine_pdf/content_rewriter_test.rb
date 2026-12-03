# -*- encoding : utf-8 -*-
# frozen_string_literal: true

require 'minitest/autorun'
$LOAD_PATH.unshift File.expand_path('../support', __dir__)
require 'pdf_fixture'
require 'combine_pdf'

# Overlaying a review page must keep page-level resource references in their
# own lexical categories, leave literal text and Form-local resources alone,
# and never reinterpret inline-image bytes as content tokens.
class ContentRewriterTest < Minitest::Test
  include CombinePDFTestSupport

  def rewrite(data, maps)
    CombinePDF::ContentStreamRewriter.rewrite(data.b, maps).b
  end

  def test_font_and_xobject_names_share_a_name_but_are_rewritten_separately
    maps = { Font: { R: :RNFont }, XObject: { R: :RNForm } }
    input = '/R 10 Tf (/R) Tj /R Do /R0 10 Tf'
    expected = '/RNFont 10 Tf (/R) Tj /RNForm Do /R0 10 Tf'
    assert_equal expected.b, rewrite(input, maps)
  end

  def test_names_in_strings_arrays_and_comments_are_not_rewritten
    maps = { Font: { R: :RNFont }, XObject: { R: :RNForm } }
    input = "% /R Do\n(literal /R) Tj\n<2F52> Tj\n[/R /R0] Tj\n/R Do\n"
    expected = "% /R Do\n(literal /R) Tj\n<2F52> Tj\n[/R /R0] Tj\n/RNForm Do\n"
    assert_equal expected.b, rewrite(input, maps)
  end

  def test_category_operators_use_the_right_resource_dictionary
    maps = {
      Font: { R: :RFont },
      XObject: { R: :RXObject },
      ExtGState: { R: :RGState },
      ColorSpace: { R: :RColorSpace },
      Shading: { R: :RShading },
      Pattern: { R: :RPattern },
      Properties: { R: :RProperties }
    }
    input = '/R 10 Tf /R Do /R gs /R cs /R sh /R scn /Tag /R BDC'
    expected = '/RFont 10 Tf /RXObject Do /RGState gs /RColorSpace cs /RShading sh /RPattern scn /Tag /RProperties BDC'
    assert_equal expected.b, rewrite(input, maps)
  end

  def test_bdc_tag_name_is_not_mistaken_for_a_property_resource
    maps = { Properties: { Tag: :RProperties } }
    input = '/Tag << /R 1 >> BDC /Tag DP'
    expected = '/Tag << /R 1 >> BDC /Tag DP'
    assert_equal expected.b, rewrite(input, maps)
  end

  def test_inline_image_length_is_computed_and_its_bytes_are_untouched
    maps = { Font: { R: :RFont }, XObject: { R: :RXObject } }
    # 4 x 1 RGB at 8 bits per component == exactly 12 bytes.
    input = 'BI /W 4 /H 1 /BPC 8 /CS /RGB ID a /R EI b!xx EI /R Do'
    expected = 'BI /W 4 /H 1 /BPC 8 /CS /RGB ID a /R EI b!xx EI /RXObject Do'
    assert_equal expected.b, rewrite(input, maps)
  end

  def test_multi_byte_values_in_the_inline_image_dictionary
    maps = { Font: { R: :RFont } }
    # 4 x 1 gray image at 8 bits per component: 4 bytes of image data.
    input = 'BI /W 4 /H 1 /BPC 8 /CS /G ID xyzw EI /R 10 Tf'
    expected = 'BI /W 4 /H 1 /BPC 8 /CS /G ID xyzw EI /RFont 10 Tf'
    assert_equal expected.b, rewrite(input, maps)
  end

  def test_compressed_page_content_is_inflated_before_rewriting
    page = CombinePDF.parse(ticket_pdf('BASE', compress: true, inline_image: INLINE_IMAGE)).pages[0]
    source_content = content_bytes(page).dup
    page_copy = page.copy(true)
    rewritten = content_bytes(page_copy)

    assert_includes rewritten, 'ID a /R EI b!xx EI'
    refute_includes rewritten, 'ID /R'
    assert_equal source_content.b, content_bytes(page).b
    # The fixture uses two different Do operands (/R for the Form and /Nested
    # for the nested Form); each must point at the renamed XObject.
    assert_equal 2, names_before(page_copy, 'Do').length
    assert_equal 2, names_before(page_copy, 'Do').uniq.length
  end

  def test_inline_image_with_a_filter_reports_the_stream_and_offset
    page = CombinePDF.parse(ticket_pdf('BASE', inline_image: INLINE_IMAGE)).pages[0]
    content_stream(page)[:raw_stream_content] =
      content_stream(page)[:raw_stream_content].sub('/CS /RGB', '/F /FlateDecode /CS /RGB')

    error = assert_raises(CombinePDF::UnsafeContentStreamError) { page.copy(true) }
    assert_equal 0, error.stream_index
    assert_kind_of Integer, error.offset
    assert_match(/inline image/, error.message)
  end

  def test_unsupported_content_filter_reports_the_stream_index
    page = CombinePDF.parse(ticket_pdf('BASE')).pages[0]
    content_stream(page)[:Filter] = :ASCII85Decode

    error = assert_raises(CombinePDF::UnsafeContentStreamError) { page.copy(true) }
    assert_equal 0, error.stream_index
    assert_match(/ASCII85Decode/, error.message)
  end

  def test_predictor_decode_parameters_are_rejected
    page = CombinePDF.parse(ticket_pdf('BASE', compress: true)).pages[0]
    content_stream(page)[:DecodeParms] = { Predictor: 12 }

    error = assert_raises(CombinePDF::UnsafeContentStreamError) { page.copy(true) }
    assert_equal 0, error.stream_index
    assert_match(/decode parameters/, error.message)
  end

  protected

  def content_stream(page)
    contents = page[:Contents]
    contents = [contents] unless contents.is_a?(Array)
    actual_object(contents.first)
  end

  def xobject_token_for(page, marker)
    names_before(page, 'Do').find do |token|
      object = resolve(page, :XObject, token.to_s.sub('/', '').to_sym)
      object.is_a?(Hash) && stream_bytes(object).to_s.b.include?(marker)
    end
  end
end

class PageOverlayTest < Minitest::Test
  include CombinePDFTestSupport

  def merge(base_tag, review_page, compress: false)
    base = CombinePDF.parse(ticket_pdf(base_tag, compress: compress, inline_image: INLINE_IMAGE))
    base.pages[0] << review_page
    CombinePDF.parse(base.to_pdf)
  end

  def test_two_pages_with_same_names_are_overlaid_visibly_and_safely
    review = CombinePDF.parse(ticket_pdf('REVIEW', inline_image: INLINE_IMAGE))
    review_before = content_bytes(review.pages[0]).dup

    output = merge('BASE1', review.pages[0])
    page = output.pages[0]
    content = content_bytes(page)

    font_token = names_before(page, 'Tf').last
    xobject_token = xobject_token_for(page, 'FORM REVIEW')
    font_name = font_token.to_s.sub('/', '').to_sym
    xobject_name = xobject_token.to_s.sub('/', '').to_sym

    # The review page's own /R resources resolve in the right dictionaries.
    assert_equal :'REVIEW-Font', resolve(page, :Font, font_name)[:BaseFont]
    assert_equal :Form, resolve(page, :XObject, xobject_name)[:Subtype]

    # The base page's original names still point at base resources.
    assert_equal :'BASE1-Font', resolve(page, :Font, :R)[:BaseFont]
    assert_equal :Form, resolve(page, :XObject, :R)[:Subtype]

    # Literal page-level text and inline image bytes are not renamed.
    assert_includes content, '(PAGE REVIEW /R) Tj'
    assert_includes content, 'ID a /R EI b!xx EI'
    refute_includes content, 'ID /R'

    # The review Form keeps its own /R and /R0 fonts: these are distinct font
    # objects from the page-level /R font.
    form = resolve(page, :XObject, xobject_name)
    form_content = stream_bytes(form)
    assert_includes form_content, '/R 10 Tf'
    assert_includes form_content, '/R0 10 Tf'
    assert_includes form_content, '(FORM REVIEW /R) Tj'
    assert_includes form_content, '(FORM REVIEW /R0) Tj'
    refute_includes form_content, 'Combine'
    assert_equal :'REVIEW-FormFont', actual_object(form[:Resources][:Font][:R])[:BaseFont]
    assert_equal :'REVIEW-FormR0', actual_object(form[:Resources][:Font][:R0])[:BaseFont]

    # A nested Form (if present) also keeps its own local /R font. The page
    # level /R must not be substituted inside either Form stream.
    nested = resource_dictionary(page, :XObject).values.map { |value| actual_object(value) }
                                             .find { |object| object.is_a?(Hash) && stream_bytes(object).to_s.b.include?('NESTED REVIEW') }
    if nested
      assert_equal :'REVIEW-NestedFont', actual_object(nested[:Resources][:Font][:R])[:BaseFont]
      assert_includes stream_bytes(nested).b, '/R 10 Tf'
    end

    # Copying for injection must not modify the source review page.
    assert_equal review_before.b, content_bytes(review.pages[0]).b
  end

  def test_review_page_is_reusable_across_two_bases
    review = CombinePDF.parse(ticket_pdf('REVIEW', compress: true, inline_image: INLINE_IMAGE))
    original = content_bytes(review.pages[0]).dup
    first = merge('BASE1', review.pages[0], compress: true)
    second = merge('BASE2', review.pages[0], compress: true)

    assert_equal 1, first.pages.length
    assert_equal 1, second.pages.length
    assert_equal original.b, content_bytes(review.pages[0]).b
    assert_equal :'BASE1-Font', resolve(first.pages[0], :Font, :R)[:BaseFont]
    assert_equal :'BASE2-Font', resolve(second.pages[0], :Font, :R)[:BaseFont]

    # Each output is an independent PDF that can be reopened on its own and
    # still carries page-level review text plus the Form with local /R and /R0.
    [['BASE1', first], ['BASE2', second]].each do |tag, pdf|
      page = pdf.pages[0]
      content = content_bytes(page)
      assert_includes content, '(PAGE REVIEW /R) Tj'
      assert_includes content, 'ID a /R EI b!xx EI'

      form_token = xobject_token_for(page, 'FORM REVIEW')
      form = resolve(page, :XObject, form_token.to_s.sub('/', '').to_sym)
      assert_equal :Form, form[:Subtype]
      form_content = stream_bytes(form)
      assert_includes form_content, '/R 10 Tf'
      assert_includes form_content, '/R0 10 Tf'
      assert_equal :'REVIEW-FormFont', actual_object(form[:Resources][:Font][:R])[:BaseFont]
      assert_equal :'REVIEW-FormR0', actual_object(form[:Resources][:Font][:R0])[:BaseFont]
      assert_equal :"#{tag}-Font", resolve(page, :Font, :R)[:BaseFont]
    end
  end

  def test_unsafe_stream_does_not_leave_a_half_rewritten_page
    base = CombinePDF.parse(ticket_pdf('BASE1', inline_image: INLINE_IMAGE))
    review = CombinePDF.parse(ticket_pdf('REVIEW', inline_image: INLINE_IMAGE))
    content_stream(review.pages[0])[:raw_stream_content] =
      content_stream(review.pages[0])[:raw_stream_content].sub('/CS /RGB', '/F /FlateDecode /CS /RGB')

    error = assert_raises(CombinePDF::UnsafeContentStreamError) { base.pages[0] << review.pages[0] }
    assert_equal 0, error.stream_index
    assert_kind_of Integer, error.offset
    # The base page is still intact and can be saved without emitting a partial
    # review overlay.
    saved = CombinePDF.parse(base.to_pdf)
    assert_includes content_bytes(saved.pages[0]), '(PAGE BASE1 /R) Tj'
    refute_includes content_bytes(saved.pages[0]), 'PAGE REVIEW'
  end

  def test_plain_stamp_operator_still_works
    base = CombinePDF.parse(ticket_pdf('BASE1', inline_image: INLINE_IMAGE))
    review = CombinePDF.parse(ticket_pdf('REVIEW', inline_image: INLINE_IMAGE))
    base.pages[0] << review.pages[0]
    assert_equal 1, base.pages.length
    assert base.to_pdf.bytesize.positive?
  end

  def test_indirect_array_of_content_streams_is_supported
    review = CombinePDF.parse(ticket_pdf('REVIEW', split_contents: true, inline_image: INLINE_IMAGE))
    output = merge('BASE1', review.pages[0])
    page = output.pages[0]
    assert_includes content_bytes(page), '(PAGE REVIEW /R) Tj'
    assert_includes content_bytes(page), 'ID a /R EI b!xx EI'
    assert_equal 1, output.pages.length
  end

  def test_unsafe_second_stream_reports_index_one_and_leaves_page_intact
    review = CombinePDF.parse(ticket_pdf('REVIEW', split_contents: true, inline_image: INLINE_IMAGE))
    streams = review.pages[0][:Contents]
    streams = [streams] unless streams.is_a?(Array)
    second = actual_object(streams[1])
    second[:raw_stream_content] = second[:raw_stream_content].sub('/CS /RGB', '/F /FlateDecode /CS /RGB')

    base = CombinePDF.parse(ticket_pdf('BASE1', inline_image: INLINE_IMAGE))
    error = assert_raises(CombinePDF::UnsafeContentStreamError) { base.pages[0] << review.pages[0] }
    assert_equal 1, error.stream_index
    assert_kind_of Integer, error.offset
    assert_includes content_bytes(base.pages[0]), '(PAGE BASE1 /R) Tj'
    refute_includes content_bytes(base.pages[0]), 'PAGE REVIEW'
  end

  protected

  def content_stream(page)
    contents = page[:Contents]
    contents = [contents] unless contents.is_a?(Array)
    actual_object(contents.first)
  end

  def xobject_token_for(page, marker)
    names_before(page, 'Do').find do |token|
      object = resolve(page, :XObject, token.to_s.sub('/', '').to_sym)
      object.is_a?(Hash) && stream_bytes(object).to_s.b.include?(marker)
    end
  end
end
