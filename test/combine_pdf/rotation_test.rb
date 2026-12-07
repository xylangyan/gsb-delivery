# frozen_string_literal: true

require 'minitest/autorun'
require 'tmpdir'
require 'fileutils'
require 'combine_pdf'

# Regression tests for the rotation-cleaning path (GSB1109-PERSONAL-62286):
# origin-correct MediaBox normalization, shared paper transform for page
# content / Rect / QuadPoints / AP-N appearances, idempotency and the
# small-ticket crop-out export.
class RotationCleaningTest < Minitest::Test
  # Minimal indirect-object PDF writer for the in-memory scenario roll.
  class MiniWriter
    def initialize
      @bodies = []
    end

    def add(body)
      @bodies << body.to_s
      @bodies.length
    end

    def stream(dict, content)
      content = content.to_s.b
      "<< /Length #{content.bytesize} #{dict} >>\nstream\n#{content}\nendstream".b
    end

    def render
      out = +"%PDF-1.4\n%\xFF\xFF\xFF\xFF\n".b
      offsets = []
      @bodies.each_with_index do |body, i|
        offsets << out.bytesize
        out << "#{i + 1} 0 obj\n".b << body << "\nendobj\n".b
      end
      xref = out.bytesize
      out << "xref\n0 #{@bodies.length + 1}\n0000000000 65535 f \n"
      offsets.each { |off| out << format("%010d 00000 n \n", off) }
      out << "trailer\n<< /Size #{@bodies.length + 1} /Root 1 0 R >>\nstartxref\n#{xref}\n%%EOF\n"
      out
    end
  end

  def marker(cx, cy, size, rgb)
    x = cx - size / 2.0
    y = cy - size / 2.0
    "q\n#{rgb.join(' ')} rg\n#{x} #{y} #{size} #{size} re\nf\nQ\n"
  end

  # Object layout: 1 catalog, 2 parent Pages, 3 page1, 4 page1 content,
  # 5 annot A, 6 annot B, 7 AP-A (shared), 8 AP-B, 9 page2, 10 page2 content,
  # 11 annot C (shares AP-A).
  def build_roll(options = {})
    with_page2 = options.fetch(:page2, true)
    quad_a = options.fetch(:quad_a, false)
    w = MiniWriter.new
    w.add('<< /Type /Catalog /Pages 2 0 R >>')
    kids = with_page2 ? '[3 0 R 9 0 R]' : '[3 0 R]'
    count = with_page2 ? 2 : 1
    w.add("<< /Type /Pages /MediaBox [10 20 110 220] /CropBox [20 40 100 180] " \
          "/Rotate 90 /Count #{count} /Kids #{kids} >>")
    w.add('<< /Type /Page /Parent 2 0 R /Contents 4 0 R /Annots [5 0 R 6 0 R] ' \
          '/Resources << >> >>')
    w.add(w.stream('', "q\n#{marker(25, 50, 2, [0, 0, 1])}#{marker(95, 170, 2, [1, 0, 0])}"))
    annot_a = +'<< /Type /Annot /Subtype /Square /Rect [25 50 45 65] /NM (A) '
    annot_a << '/QuadPoints [25 50 45 50 45 65 25 65] ' if quad_a
    annot_a << '/AP << /N 7 0 R >> >>'
    w.add(annot_a)
    w.add('<< /Type /Annot /Subtype /Square /Rect [95 170 105 190] /NM (B) ' \
          '/AP << /N 8 0 R >> >>')
    w.add(w.stream('/Type /XObject /Subtype /Form /BBox [0 0 4 2] ' \
                  '/Matrix [0 2 -3 0 10 5] /Resources << >>',
                  marker(0, 0, 1, [0, 0.75, 0]) +
                  marker(4, 0, 1, [1, 0.5, 0]) +
                  marker(0, 2, 1, [0.6, 0, 0.8])))
    w.add(w.stream('/Type /XObject /Subtype /Form /BBox [0 0 10 20] ' \
                  '/Matrix [1 0 0 1 0 0] /Resources << >>',
                  marker(3, 2, 1, [0, 0.8, 0.8]) +
                  marker(1, 18, 1, [0.8, 0, 0.8])))
    if with_page2
      w.add('<< /Type /Page /Parent 2 0 R /Contents 10 0 R /Annots [11 0 R] /Resources << >> >>')
      w.add(w.stream('', marker(30, 30, 2, [1, 1, 0])))
      w.add('<< /Type /Annot /Subtype /Square /Rect [25 50 45 65] /NM (C) ' \
            '/AP << /N 7 0 R >> >>')
    end
    w.render
  end

  def load_roll(**opts)
    CombinePDF.parse(build_roll(**opts))
  end

  def annot(pdf, name)
    pdf.pages.each do |page|
      page[:Annots].each do |elem|
        a = elem.is_a?(Hash) ? (elem[:referenced_object] || elem) : elem
        return a if a[:NM].to_s == name
      end
    end
    nil
  end

  def form_of(annot_hash)
    n = annot_hash[:AP][:N]
    n.is_a?(Hash) ? (n[:referenced_object] || n) : n
  end

  # Marker positions under the task's BBox/Matrix -> Rect display rule,
  # using the marker anchor coordinates authored in the appearance stream.
  def appearance_marker_positions(annot_hash, anchors)
    form = form_of(annot_hash)
    rule = CombinePDF::Rotation::Math.appearance_rule_matrix(
      form[:BBox], form[:Matrix], annot_hash[:Rect]
    )
    anchors.map { |x, y| CombinePDF::Rotation::Math.apply_matrix(rule, x, y) }
  end

  def assert_box(expected, actual, eps = 0.01)
    assert_equal expected.length, actual.length
    expected.each_with_index { |e, i| assert_in_delta e, actual[i].to_f, eps }
  end

  def test_full_straightening_boxes_and_annotation_rects
    pdf = load_roll
    pdf.pages[0].fix_rotation
    page = pdf.pages[0]
    assert_box [0, 0, 200, 100], page[:MediaBox]
    assert_box [20, 10, 160, 90], page[:CropBox]
    assert_nil page[:Rotate]

    a = annot(pdf, 'A')
    b = annot(pdf, 'B')
    assert_box [30, 65, 45, 85], a[:Rect]
    assert_box [150, 5, 170, 15], b[:Rect]

    index = pdf.rotation_index
    rb = index.find { |r| r[:name] == 'B' }
    assert_box [150, 10, 160, 15], rb[:visible_rect]
    ra = index.find { |r| r[:name] == 'A' }
    assert_box [30, 65, 45, 85], ra[:visible_rect]
    assert_equal 1, rb[:page_number]
    assert_equal 2, rb[:annotation_number]
  end

  def test_appearance_markers_follow_same_paper_transform
    pdf = load_roll
    pdf.pages[0].fix_rotation
    a = annot(pdf, 'A')
    b = annot(pdf, 'B')

    a_marks = appearance_marker_positions(a, [[0, 0], [4, 0], [0, 2]])
    assert_box [30, 65], a_marks[0]
    assert_box [45, 65], a_marks[1]
    assert_box [30, 85], a_marks[2]

    b_marks = appearance_marker_positions(b, [[3, 2], [1, 18]])
    assert_box [152, 12], b_marks[0]
    assert_box [168, 14], b_marks[1]

    # The processed appearance Matrix is the paper transform composed with
    # the original form Matrix; the BBox is untouched on the full path.
    assert_box [2, 0, 0, 3, -15, 100], form_of(a)[:Matrix]
    assert_box [0, 0, 4, 2], form_of(a)[:BBox]
    assert_box [0, -1, 1, 0, -20, 110], form_of(b)[:Matrix]
  end

  def test_unprocessed_page_and_shared_appearance_keep_original
    pdf = load_roll
    pdf.pages[0].fix_rotation
    page2 = pdf.pages[1]
    assert_in_delta 90, page2[:Rotate].to_f
    assert_box [10, 20, 110, 220], page2[:MediaBox]
    assert_box [20, 40, 100, 180], page2[:CropBox]

    c = annot(pdf, 'C')
    assert_box [25, 50, 45, 65], c[:Rect]
    c_marks = appearance_marker_positions(c, [[0, 0], [4, 0], [0, 2]])
    assert_box [45, 50], c_marks[0]
    assert_box [45, 65], c_marks[1]
    assert_box [25, 50], c_marks[2]
    assert_box [0, 2, -3, 0, 10, 5], form_of(c)[:Matrix]

    # Copy-on-write gave page1's A its own form object.
    a = annot(pdf, 'A')
    refute_same form_of(a), form_of(c)
  end

  def test_quad_points_keep_vertex_order
    pdf = load_roll(quad_a: true)
    pdf.pages[0].fix_rotation
    a = annot(pdf, 'A')
    assert_box [30, 85, 30, 65, 45, 65, 45, 85], a[:QuadPoints]
  end

  def test_fix_rotation_is_idempotent
    pdf = load_roll
    page = pdf.pages[0]
    page.fix_rotation
    first_rects = [annot(pdf, 'A')[:Rect].dup, annot(pdf, 'B')[:Rect].dup]
    page.fix_rotation
    assert_box first_rects[0], annot(pdf, 'A')[:Rect]
    assert_box first_rects[1], annot(pdf, 'B')[:Rect]

    # A Rotate-0 page is a pure no-op.
    fresh = CombinePDF.create_page([0, 0, 100, 200])
    fresh.fix_rotation
    assert_box [0, 0, 100, 200], fresh[:MediaBox]
  end

  def test_extra_crop_only_clips_visibility
    pdf = load_roll
    pdf.pages[0].fix_rotation(crop_box: [20, 10, 155, 90])
    page = pdf.pages[0]
    assert_box [0, 0, 200, 100], page[:MediaBox]
    assert_box [20, 10, 155, 90], page[:CropBox]
    b = annot(pdf, 'B')
    assert_box [150, 5, 170, 15], b[:Rect] # full annotation box retained
    visible = pdf.rotation_index.find { |r| r[:name] == 'B' }[:visible_rect]
    assert_box [150, 10, 155, 15], visible
    b_marks = appearance_marker_positions(b, [[3, 2], [1, 18]])
    assert_box [152, 12], b_marks[0] # appearance not re-fitted to the crop
  end

  def test_ticket_crop_out_small_page_and_marker_geometry
    pdf = load_roll
    pdf.extract_ticket(0, [20, 10, 155, 90])
    assert_equal 1, pdf.pages.count
    page = pdf.pages[0]
    assert_box [0, 0, 135, 80], page[:MediaBox]
    assert_box [0, 0, 135, 80], page[:CropBox]

    a = annot(pdf, 'A')
    b = annot(pdf, 'B')
    assert_box [10, 55, 25, 75], a[:Rect]
    assert_box [130, 0, 135, 5], b[:Rect]

    b_marks = appearance_marker_positions(b, [[3, 2], [1, 18]])
    assert_box [132, 2], b_marks[0]
    assert_box [148, 4], b_marks[1]

    # Re-crop the ticket once more: [131,1,134,4] -> [0,0,3,3], lone mark at (1,1).
    page.rotation_ticket!([131, 1, 134, 4])
    assert_box [0, 0, 3, 3], page[:MediaBox]
    assert_box [0, 0, 3, 3], page[:CropBox]
    assert_equal ['B'], pdf.rotation_index.map { |r| r[:name] }
    b2 = annot(pdf, 'B')
    assert_box [0, 0, 3, 3], b2[:Rect]
    b2_marks = appearance_marker_positions(b2, [[3, 2], [1, 18]])
    assert_box [1, 1], b2_marks[0]
    assert_box [17, 3], b2_marks[1]
  end

  def test_saved_artifact_reopens_with_geometry_intact
    dir = Dir.mktmpdir
    path = File.join(dir, 'roll.pdf')
    pdf = load_roll
    pdf.pages[0].fix_rotation
    pdf.save(path)

    reopened = CombinePDF.load(path)
    page = reopened.pages[0]
    assert_box [0, 0, 200, 100], page[:MediaBox]
    assert_box [20, 10, 160, 90], page[:CropBox]
    b = annot(reopened, 'B')
    assert_box [150, 5, 170, 15], b[:Rect]
    b_marks = appearance_marker_positions(b, [[3, 2], [1, 18]])
    assert_box [152, 12], b_marks[0]
    assert_box [168, 14], b_marks[1]

    # Re-running fix_rotation on the reopened product is a no-op.
    page.fix_rotation
    assert_box [0, 0, 200, 100], page[:MediaBox]
    assert_box [20, 10, 160, 90], page[:CropBox]
  ensure
    FileUtils.rm_rf(dir) if defined?(dir)
  end
end
