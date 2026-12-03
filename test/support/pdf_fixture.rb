# -*- encoding : utf-8 -*-
# frozen_string_literal: true

require 'zlib'
require 'stringio'

module CombinePDFTestSupport
  # Builds a small, xref-correct PDF from object bodies. The goal is to make
  # legal fixtures in memory without depending on external PDF tooling.
  class PDFBuilder
    # A raw indirect reference. Plain strings are written as PDF strings, so
    # references need an explicit type.
    class Ref
      attr_reader :id

      def initialize(id)
        @id = id
      end

      def to_s
        "#{@id} 0 R"
      end
    end

    # A pre-rendered PDF value, for arrays of references.
    class Raw
      def initialize(value)
        @value = value
      end

      def to_s
        @value
      end
    end

    attr_reader :objects

    def initialize
      @objects = {}
    end

    def add(body)
      id = (@objects.keys.max || 0) + 1
      @objects[id] = body
      id
    end

    def stream(dictionary, data, compress: false)
      if compress
        data = Zlib::Deflate.deflate(data)
        dictionary = dictionary.merge(Filter: :FlateDecode)
      end
      dictionary = dictionary.merge(Length: data.bytesize)
      "#{dictionary_to_pdf(dictionary)}\nstream\n#{data}\nendstream"
    end

    def dictionary_to_pdf(hash)
      pairs = hash.map { |key, value| "/#{key} #{value_to_pdf(value)}" }
      "<< #{pairs.join(' ')} >>"
    end

    def value_to_pdf(value)
      case value
      when Raw
        value.to_s
      when Hash
        dictionary_to_pdf(value)
      when Array
        "[#{value.map { |item| value_to_pdf(item) }.join(' ')}]"
      when Symbol
        "/#{value}"
      when String
        "(#{value.gsub('\\', '\\\\\\\\').gsub('(', '\\(').gsub(')', '\\)')})"
      when TrueClass
        'true'
      when FalseClass
        'false'
      when nil
        'null'
      else
        value.to_s
      end
    end

    def reference(id)
      Ref.new(id)
    end

    def to_pdf(root_id, compress: false)
      out = StringIO.new(+''.b)
      out << "%PDF-1.4\n%\xE2\xE3\xCF\xD3\n".b
      offsets = {}
      @objects.each do |id, body|
        offsets[id] = out.string.bytesize
        out << "#{id} 0 obj\n#{body}\nendobj\n"
      end
      xref_offset = out.string.bytesize
      count = @objects.keys.max + 1
      out << "xref\n0 #{count}\n0000000000 65535 f \n"
      (1...count).each { |id| out << format("%010d 00000 n \n", offsets[id]) }
      out << "trailer\n<< /Size #{count} /Root #{reference(root_id)} >>\n"
      out << "startxref\n#{xref_offset}\n%%EOF\n"
      out.string.force_encoding(Encoding::ASCII_8BIT)
    end
  end

  module_function

  # Builds a one-page ticket. The page owns a Font named /R and a Form XObject
  # named /R. The Form has its own local /R and /R0 fonts.
  #
  # tag differs between the base and review pages so that the resource
  # contents can be told apart after merging.
  def ticket_pdf(tag, form_resource: true, compress: false, inline_image: nil, split_contents: false)
    builder = PDFBuilder.new

    # Reserve object numbers up front so references can be written while
    # building the objects.
    catalog_id = builder.add(nil)
    pages_id = builder.add(nil)
    page_id = builder.add(nil)

    font_id = builder.add(
      builder.dictionary_to_pdf(Type: :Font, Subtype: :Type1, BaseFont: :"#{tag}-Font", Encoding: :WinAnsiEncoding)
    )
    adjacent_font_id = builder.add(
      builder.dictionary_to_pdf(Type: :Font, Subtype: :Type1, BaseFont: :"#{tag}-R0", Encoding: :WinAnsiEncoding)
    )
    form_font_id = builder.add(
      builder.dictionary_to_pdf(Type: :Font, Subtype: :Type1, BaseFont: :"#{tag}-FormFont", Encoding: :WinAnsiEncoding)
    )
    form_r0_id = builder.add(
      builder.dictionary_to_pdf(Type: :Font, Subtype: :Type1, BaseFont: :"#{tag}-FormR0", Encoding: :WinAnsiEncoding)
    )
    nested_form_id = form_resource ? builder.add(nil) : nil
    nested_font_id = form_resource ? builder.add(nil) : nil

    form_id = builder.add(nil)

    form_dictionary = {
      Type: :XObject,
      Subtype: :Form,
      FormType: 1,
      BBox: [0, 0, 200, 100],
      Resources: {
        Font: { R: builder.reference(form_font_id), R0: builder.reference(form_r0_id) }
      }
    }
    form_content = "/R 10 Tf\n(FORM #{tag} /R) Tj\n/R0 10 Tf\n(FORM #{tag} /R0) Tj\n"
    builder.objects[form_id] = builder.stream(form_dictionary, form_content.b, compress: compress)

    if nested_form_id
      builder.objects[nested_font_id] = builder.dictionary_to_pdf(
        Type: :Font, Subtype: :Type1, BaseFont: :"#{tag}-NestedFont", Encoding: :WinAnsiEncoding
      )
      nested_content = "/R 10 Tf\n(NESTED #{tag} /R) Tj\n"
      builder.objects[nested_form_id] = builder.stream(
        { Type: :XObject, Subtype: :Form, BBox: [0, 0, 200, 100], Resources: { Font: { R: builder.reference(nested_font_id) } } },
        nested_content.b,
        compress: compress
      )
    end

    xobject_resources = { R: builder.reference(form_id) }
    xobject_resources[:Nested] = builder.reference(nested_form_id) if nested_form_id

    page_content = +"/R 10 Tf\n(PAGE #{tag} /R) Tj\n/R Do\nq\n"
    page_content << "0 0 20 20 cm\n/Nested Do\nQ\n" if nested_form_id

    if inline_image
      page_content << "BI /W #{inline_image[:width]} /H #{inline_image[:height]} " \
                      "/BPC #{inline_image[:bits]} /CS /#{inline_image[:color_space]} " \
                      "ID #{inline_image[:data]} EI\n"
    end

    if split_contents
      first_id = builder.add(builder.stream({}, "/R 10 Tf\n(PAGE #{tag} /R) Tj\n".b, compress: compress))
      second_id = builder.add(builder.stream({}, page_content.sub("/R 10 Tf\n(PAGE #{tag} /R) Tj\n", '').b, compress: compress))
      contents_reference = PDFBuilder::Raw.new("[#{builder.reference(first_id)} #{builder.reference(second_id)}]")
    else
      content_id = builder.add(nil)
      builder.objects[content_id] = builder.stream({}, page_content.b, compress: compress)
      contents_reference = builder.reference(content_id)
    end

    page_dictionary = {
      Type: :Page,
      Parent: builder.reference(pages_id),
      MediaBox: [0, 0, 300, 200],
      Contents: contents_reference,
      Resources: {
        Font: { R: builder.reference(font_id) },
        XObject: xobject_resources
      }
    }
    builder.objects[page_id] = builder.dictionary_to_pdf(page_dictionary)

    builder.objects[pages_id] = builder.dictionary_to_pdf(Type: :Pages, Count: 1, Kids: [builder.reference(page_id)])
    builder.objects[catalog_id] = builder.dictionary_to_pdf(Type: :Catalog, Pages: builder.reference(pages_id))

    builder.to_pdf(catalog_id, compress: compress)
  end

  # A legal, uncompressed 4x1 RGB inline image. Its 12 data bytes are exactly
  # "a /R EI b!xx", so the bytes contain white-space, /R and EI.
  INLINE_IMAGE = {
    width: 4,
    height: 1,
    bits: 8,
    color_space: :RGB,
    data: 'a /R EI b!xx'
  }.freeze

  def actual_object(object)
    object.is_a?(Hash) ? (object[:referenced_object] || object) : object
  end

  def content_bytes(page)
    pages = page[:Contents]
    pages = [pages] unless pages.is_a?(Array)
    pages.map do |content|
      stream = actual_object(content)
      if stream[:Filter]
        stream = stream.dup
        CombinePDF::PDFFilter.inflate_object(stream)
      end
      stream[:raw_stream_content]
    end.join("\n".b)
  end

  def stream_bytes(stream)
    stream = stream.dup
    CombinePDF::PDFFilter.inflate_object(stream) if stream[:Filter]
    stream[:raw_stream_content]
  end

  def resources(page)
    actual_object(page[:Resources])
  end

  def resource_dictionary(page, category)
    actual_object(resources(page)[category]) || {}
  end

  def resolve(page, category, name)
    actual_object(resource_dictionary(page, category)[name])
  end

  # Returns the resource-name tokens used directly before an operator in the
  # page's own content streams.
  def names_before(page, operator)
    tokens = content_bytes(page).split(/[\s]+/)
    names = []
    tokens.each_index do |index|
      next unless tokens[index] == operator
      (index - 1).downto(0) do |back|
        if tokens[back].start_with?('/')
          names << tokens[back]
          break
        end
      end
    end
    names
  end

  def resource_name_for(page, category, object)
    dictionary = resource_dictionary(page, category)
    dictionary.each do |name, value|
      return name if actual_object(value) == object
    end
    nil
  end

  def font_by_base_name(pdf, base_name)
    pdf.objects.find do |object|
      object.is_a?(Hash) && object[:Type] == :Font && object[:BaseFont] == base_name.to_sym
    end
  end

  def form_by_marker(pdf, marker)
    pdf.objects.find do |object|
      object.is_a?(Hash) && object[:Subtype] == :Form && object[:raw_stream_content].to_s.b.include?(marker)
    end
  end
end
