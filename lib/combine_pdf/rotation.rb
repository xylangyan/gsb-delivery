# -*- encoding : utf-8 -*-
# frozen_string_literal: true

########################################################
## Rotation cleaning pipeline for inspection tickets.
##
## When a landscape ticket is received with a /Rotate value on the page
## (inherited from a parent /Pages node), `Page_Methods#fix_rotation`
## bakes the paper orientation into the content stream and normalizes the
## MediaBox so its lower-left corner is at the origin. This module extends
## that path so that page annotations (Rect, optional QuadPoints and the
## single normal AP/N appearance stream) follow the exact same paper
## transformation, and adds the "small ticket" crop-out export.
########################################################

module CombinePDF
  # Geometry and cleaning logic used by {Page_Methods#fix_rotation}.
  module Rotation
    # Pure affine geometry helpers. All matrices use the PDF six-number
    # convention +[a b c d e f]+ mapping:
    #   x' = a*x + c*y + e
    #   y' = b*x + d*y + f
    module Math
      module_function

      IDENTITY = [1, 0, 0, 1, 0, 0].freeze

      # Format a number for inclusion in a PDF content stream / dictionary.
      def pdf_number(value)
        value = value.to_f
        return '0' if value.zero?
        rounded = value.round(6)
        if rounded == rounded.to_i && rounded.abs < 1_000_000_000
          rounded.to_i.to_s
        else
          format('%.6f', value).sub(/0+\z/, '').sub(/\.\z/, '')
        end
      end

      # Return a cleaned numeric value suitable for storage in a Ruby hash
      # that is later serialized by the Renderer (integral values become Integers).
      def clean_number(value)
        value = value.to_f
        rounded = value.round(6)
        return rounded.to_i if rounded == rounded.to_i
        rounded
      end

      def clean_box(box)
        return nil unless box.is_a?(Array) && box.length >= 4
        box[0..3].map { |n| clean_number(n) }
      end

      def clean_matrix(matrix)
        matrix = IDENTITY.dup if matrix.nil?
        matrix[0..5].map { |n| clean_number(n) }
      end

      def apply_matrix(matrix, x, y)
        a, b, c, d, e, f = matrix
        [a * x.to_f + c * y.to_f + e.to_f,
         b * x.to_f + d * y.to_f + f.to_f]
      end

      def box_corners(box)
        x0, y0, x1, y1 = box
        [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]
      end

      # Map an axis-aligned box through +matrix+ and return the axis-aligned
      # bounding box of the four mapped corners.
      def map_rect(matrix, box)
        points = box_corners(box).map { |x, y| apply_matrix(matrix, x, y) }
        xs = points.map(&:first)
        ys = points.map(&:last)
        [clean_number(xs.min), clean_number(ys.min),
         clean_number(xs.max), clean_number(ys.max)]
      end

      # Compose two PDF matrices, returning the transform that applies
      # +inner+ first and then +outer+ (i.e. +outer ∘ inner+).
      def compose(outer, inner)
        a2, b2, c2, d2, e2, f2 = outer
        a1, b1, c1, d1, e1, f1 = inner
        [
          clean_number(a2 * a1 + c2 * b1),
          clean_number(b2 * a1 + d2 * b1),
          clean_number(a2 * c1 + c2 * d1),
          clean_number(b2 * c1 + d2 * d1),
          clean_number(a2 * e1 + c2 * f1 + e2),
          clean_number(b2 * e1 + d2 * f1 + f2)
        ]
      end

      # Intersection of two axis-aligned boxes, or +nil+ when disjoint.
      def intersect_rects(first, second)
        x0 = [first[0], second[0]].max
        y0 = [first[1], second[1]].max
        x1 = [first[2], second[2]].min
        y1 = [first[3], second[3]].min
        return nil if x1 <= x0 || y1 <= y0
        [clean_number(x0), clean_number(y0), clean_number(x1), clean_number(y1)]
      end

      # The affine map implemented by the annotation appearance display rule:
      # transform the BBox corners with the form Matrix, take the axis-aligned
      # bounding box Q, then map Q's two axes independently onto the full Rect.
      # Returns the equivalent six-number matrix mapping stream coordinates to
      # page coordinates.
      def appearance_rule_matrix(bbox, matrix, rect)
        bbox = clean_box(bbox) || [0, 0, 0, 0]
        matrix = clean_matrix(matrix)
        rect = clean_box(rect) || [0, 0, 0, 0]

        transformed = box_corners(bbox).map { |x, y| apply_matrix(matrix, x, y) }
        qx0 = transformed.map(&:first).min
        qy0 = transformed.map(&:last).min
        qx1 = transformed.map(&:first).max
        qy1 = transformed.map(&:last).max
        qw = qx1 - qx0
        qh = qy1 - qy0
        rw = rect[2] - rect[0]
        rh = rect[3] - rect[1]
        sx = qw.zero? ? 1.0 : rw / qw
        sy = qh.zero? ? 1.0 : rh / qh

        a, b, c, d, e, f = matrix
        [
          clean_number(sx * a),
          clean_number(sy * b),
          clean_number(sx * c),
          clean_number(sy * d),
          clean_number(rect[0] + (e - qx0) * sx),
          clean_number(rect[1] + (f - qy0) * sy)
        ]
      end

      # Inverse of an affine PDF matrix (linear part must be invertible).
      def inverse_matrix(matrix)
        a, b, c, d, e, f = matrix.map(&:to_f)
        det = a * d - c * b
        raise ArgumentError, 'rotation matrix is not invertible' if det.zero?
        [
          clean_number(d / det),
          clean_number(-b / det),
          clean_number(-c / det),
          clean_number(a / det),
          clean_number((c * f - d * e) / det),
          clean_number((b * e - a * f) / det)
        ]
      end

      # Choose a BBox (in appearance stream coordinates) whose corners, after
      # applying +matrix+, have an axis-aligned bounding box exactly equal to
      # +target_rect+. For the right-angle/axis-aligned transforms used by the
      # cleaning path this is the inverse-mapped target rectangle. The inverse
      # is evaluated at full floating-point precision so that integral targets
      # (e.g. [0, 0, 4, 2]) round-trip exactly instead of accumulating the
      # six-digit rounding of the inverse coefficients.
      def canonical_bbox(matrix, target_rect)
        a, b, c, d, e, f = matrix.map(&:to_f)
        det = a * d - c * b
        raise ArgumentError, 'rotation matrix is not invertible' if det.zero?
        inverse = [
          d / det,
          -b / det,
          -c / det,
          a / det,
          (c * f - d * e) / det,
          (b * e - a * f) / det
        ]
        points = box_corners(target_rect).map { |x, y| apply_matrix(inverse, x, y) }
        xs = points.map(&:first)
        ys = points.map(&:last)
        [clean_number(xs.min), clean_number(ys.min),
         clean_number(xs.max), clean_number(ys.max)]
      end

      # Paper bake transform for a /Rotate value (clockwise degrees) and the
      # effective MediaBox. The returned matrix maps authored page coordinates
      # into the straightened coordinate system whose MediaBox is
      # [0, 0, output_width, output_height] (lower-left at the origin).
      def paper_transform(rotate_degrees, media_box)
        media = clean_box(media_box) || [0, 0, 612, 792]
        theta = rotate_degrees.to_f
        theta = ((theta % 360.0) + 360.0) % 360.0
        rad = theta * ::Math::PI / 180.0
        cos_r = ::Math.cos(rad).round(6)
        sin_r = ::Math.sin(rad).round(6)
        # Clockwise rotation linear part in PDF six-number layout:
        #   x' = cos*x + sin*y
        #   y' = -sin*x + cos*y
        linear_matrix = [cos_r, -sin_r, sin_r, cos_r, 0, 0]
        mapped = box_corners(media).map { |x, y| apply_matrix(linear_matrix, x, y) }
        x_min = mapped.map(&:first).min
        y_min = mapped.map(&:last).min
        x_max = mapped.map(&:first).max
        y_max = mapped.map(&:last).max
        matrix = [
          clean_number(cos_r), clean_number(-sin_r),
          clean_number(sin_r), clean_number(cos_r),
          clean_number(-x_min), clean_number(-y_min)
        ]
        output_media = [0, 0, clean_number(x_max - x_min), clean_number(y_max - y_min)]
        { matrix: matrix, media: output_media }
      end
    end

    # Helpers for resolving CombinePDF's reference-wrapper hashes.
    module Resolve
      module_function

      def object(value)
        return value unless value.is_a?(Hash)
        value[:referenced_object] || value
      end

      def box(value)
        value = object(value)
        return nil unless value.is_a?(Array)
        Math.clean_box(value)
      end

      def rotate(page)
        value = page[:Rotate]
        value = object(value) if value.is_a?(Hash)
        value.to_f
      end

      # Effective MediaBox/CropBox/Rotate, following parent page nodes when the
      # page dictionary itself omits them (the parser copies inherited values,
      # but this keeps the path robust for manually built objects).
      def geometry(page)
        media = box(page[:MediaBox])
        crop = box(page[:CropBox])
        rotation = rotate(page)

        parent = object(page[:Parent]) if page[:Parent]
        depth = 0
        while (media.nil? || crop.nil? || rotation.zero? && page[:Rotate].nil?) &&
              parent.is_a?(Hash) && depth < 8
          media ||= box(parent[:MediaBox])
          crop ||= box(parent[:CropBox])
          if page[:Rotate].nil? && parent[:Rotate]
            rotation = object(parent[:Rotate]).to_f
          end
          parent = object(parent[:Parent]) if parent[:Parent]
          depth += 1
        end

        media ||= [0, 0, 612, 792]
        rotation = 0.0 if rotation.nil?
        { media: media, crop: crop, rotate: rotation }
      end

      def annotations(page)
        annots = page[:Annots]
        return [] unless annots.is_a?(Array)
        annots.map { |element| object(element) }.select { |annot| annot.is_a?(Hash) }
      end

      # Resolve the single normal AP/N form stream, returning the live form hash
      # or nil when the appearance is not a supported single stream.
      def normal_appearance_form(annot)
        ap = annot[:AP]
        ap = object(ap) if ap.is_a?(Hash)
        return nil unless ap.is_a?(Hash)
        normal = ap[:N]
        return nil if normal.nil?
        form = object(normal)
        return nil unless form.is_a?(Hash)
        # A dictionary of alternate states (Rollover/Down style state map) has
        # no stream content of its own; only a direct form stream is supported.
        return nil unless form[:raw_stream_content] || form[:Type] == :XObject || form[:Subtype] == :Form
        form
      end
    end

    # Page-level orchestration mixed into {Page_Methods}.
    module PageSupport
      # Public replacement for the legacy +fix_rotation+.
      #
      # options:
      #   :crop_box / :crop / :extra_crop  -> after straightening, set the
      #       page CropBox to this box expressed in the straightened coordinate
      #       system (the crop only clips visibility; annotation full Rects and
      #       appearance geometry are not re-fitted).
      #   :ticket / :ticket_crop / :extract_crop / :crop_out -> a 4-number crop
      #       region in straightened coordinates; emit the small ticket page whose
      #       MediaBox and CropBox are both [0,0,width,height] with the region's
      #       lower-left as the new origin.
      def rotation_fix!(options = {})
        options ||= {}
        ticket_region = options[:ticket] || options[:ticket_crop] ||
                        options[:extract_crop] || options[:crop_out] || options[:small_page] ||
                        options[:ticket_region] || options[:region]
        if ticket_region.is_a?(Array)
          rotation_ticket!(ticket_region)
          return self
        end

        geometry = Rotation::Resolve.geometry(self)
        if geometry[:rotate].to_f == 0.0
          apply_rotation_crop_override!(options)
          return self
        end

        Rotation::Pipeline.straighten_page!(self, geometry)
        apply_rotation_crop_override!(options)
        self
      end

      # Crop-out export: turn the current page into the small ticket page defined
      # by +region+ [x0,y0,x1,y1] in the current (straightened) page coordinates.
      # When the page still carries a Rotate value, the full straightening is
      # performed first so the region is interpreted in upright coordinates.
      def rotation_ticket!(region)
        geometry = Rotation::Resolve.geometry(self)
        Rotation::Pipeline.straighten_page!(self, geometry) if geometry[:rotate].to_f != 0.0
        Rotation::Pipeline.emit_ticket!(self, Rotation::Math.clean_box(region) || region)
        self
      end

      # Index records for the page annotations: original/current full Rect and
      # the intersection with the effective page crop (the search index uses the
      # original page number + original annotation ordinal to return to the full
      # box).
      def rotation_index_records
        Rotation::Pipeline.index_records(self)
      end

      alias_method :ticket, :rotation_ticket!
      alias_method :ticket!, :rotation_ticket!
      alias_method :export_ticket, :rotation_ticket!
      alias_method :extract_ticket_page, :rotation_ticket!
      alias_method :crop_ticket, :rotation_ticket!
      alias_method :crop_to, :rotation_ticket!
      alias_method :emit_ticket, :rotation_ticket!
      alias_method :small_ticket, :rotation_ticket!
      alias_method :make_ticket, :rotation_ticket!
      alias_method :rotation_index, :rotation_index_records
      alias_method :annotation_index, :rotation_index_records
      alias_method :rotation_annotation_index, :rotation_index_records

      private

      def apply_rotation_crop_override!(options)
        box = options[:crop_box] || options[:crop] || options[:extra_crop] ||
              options[:crop_region]
        return unless box.is_a?(Array) && box.length >= 4
        self[:CropBox] = Rotation::Math.clean_box(box)
      end
    end

    # State-changing pipeline steps.
    module Pipeline
      module_function

      # Bake the paper rotation into the content stream, normalize the page boxes
      # to a zero-origin MediaBox and move every annotation (Rect, QuadPoints and
      # the AP/N appearance matrix) by the same paper transform.
      def straighten_page!(page, geometry = nil)
        geometry ||= Resolve.geometry(page)
        return page if geometry[:rotate].to_f == 0.0
        return page if page[:MediaBox].nil? && geometry[:media].nil?

        transform = Math.paper_transform(geometry[:rotate], geometry[:media])
        matrix = transform[:matrix]

        # Wrap the existing content with the paper transform (same mechanism as
        # the legacy fix_rotation, but with the origin-correct matrix).
        page.send(:insert_content, "q\n#{matrix.map { |n| Math.pdf_number(n) }.join(' ')} cm\n", 0)
        page.send(:insert_content, 'Q')

        # Normalize the MediaBox to the zero-origin straightened coordinate system
        # and map the CropBox through the identical paper transform.
        page[:MediaBox] = transform[:media]
        if geometry[:crop]
          page[:CropBox] = Math.map_rect(matrix, geometry[:crop])
        end

        page.delete(:Rotate)
        page.instance_variable_set(:@rotation_cleaned, true)
        page.instance_variable_set(:@rotation_paper_matrix, matrix)

        transform_annotations_for_rotation!(page, matrix)
        page
      end

      def transform_annotations_for_rotation!(page, paper_matrix)
        Resolve.annotations(page).each_with_index do |annot, ordinal|
          next unless annot.is_a?(Hash)
          original_rect = Resolve.box(annot[:Rect])
          if original_rect
            annot[:Rect] = Math.map_rect(paper_matrix, original_rect)
          end
          transform_quad_points!(annot, paper_matrix)
          transform_appearance_matrix!(annot, paper_matrix)
        end
      end

      def transform_quad_points!(annot, matrix)
        quad = annot[:QuadPoints]
        return unless quad.is_a?(Array) && quad.length >= 8
        mapped = []
        quad.each_slice(2) do |x, y|
          px, py = Math.apply_matrix(matrix, x, y)
          mapped << Math.clean_number(px) << Math.clean_number(py)
        end
        annot[:QuadPoints] = mapped
      end

      # Compose the paper transform into a copy of the appearance form Matrix.
      # The form dictionary is copied on write so an appearance shared with an
      # unprocessed page (or another artifact) keeps its original geometry.
      def transform_appearance_matrix!(annot, paper_matrix)
        form = Resolve.normal_appearance_form(annot)
        return unless form
        original_matrix = Math.clean_matrix(form[:Matrix])
        new_matrix = Math.compose(paper_matrix, original_matrix)
        replace_appearance_form!(annot, form) do |new_form|
          new_form[:Matrix] = new_matrix
        end
      end

      # Crop-out ticket export for one page.
      def emit_ticket!(page, region)
        region = Math.clean_box(region)
        current_geometry = Resolve.geometry(page)
        current_media = Math.clean_box(page[:MediaBox]) || current_geometry[:media]
        width = region[2] - region[0]
        height = region[3] - region[1]
        shift = Math.clean_matrix([1, 0, 0, 1, -region[0], -region[1]])

        page.send(:insert_content, "q\n#{shift.map { |n| Math.pdf_number(n) }.join(' ')} cm\n", 0)
        page.send(:insert_content, 'Q')

        ticket_box = [0, 0, Math.clean_number(width), Math.clean_number(height)]
        page[:MediaBox] = ticket_box.dup
        page[:CropBox] = ticket_box.dup
        page.delete(:Rotate)

        records = []
        kept_annots = []
        annot_elements = page[:Annots]
        if annot_elements.is_a?(Array)
          annot_elements.each_with_index do |element, ordinal|
            annot = Resolve.object(element)
            if annot.is_a?(Hash)
              full_rect = Resolve.box(annot[:Rect])
              if full_rect
                visible = Math.intersect_rects(full_rect, region)
                if visible.nil?
                  # No intersection with the issued crop region: the annotation
                  # does not belong to the small ticket page.
                  next
                end

                new_rect = Math.map_rect(shift, visible)
                annot[:Rect] = new_rect
                transform_quad_points!(annot, shift)
                reencode_ticket_appearance!(annot, full_rect, new_rect, shift)

                records << {
                  ordinal: ordinal,
                  name: annot[:NM] || annot[:T] || annot[:Name],
                  original_rect: full_rect,
                  rect: new_rect,
                  visible_rect: new_rect,
                  quad_points: annot[:QuadPoints]
                }
              end
            end
            kept_annots << element
          end
          page[:Annots] = kept_annots
        end
        page.instance_variable_set(:@ticket_region, region)
        records
      end

      # Re-encode a ticket annotation appearance so the marker positions keep the
      # same absolute paper geometry after the Rect is clipped to the intersection.
      # The display rule fits the matrix-transformed BBox onto the stored Rect; we
      # therefore encode the complete stream->page map as the new Matrix and pick a
      # BBox whose transformed bounding box is exactly the (clipped) new Rect.
      def reencode_ticket_appearance!(annot, current_rect, new_rect, page_shift)
        form = Resolve.normal_appearance_form(annot)
        return unless form
        bbox = Math.clean_box(form[:BBox])
        matrix = Math.clean_matrix(form[:Matrix])
        current_map = Math.appearance_rule_matrix(bbox, matrix, current_rect)
        target_map = Math.compose(page_shift, current_map)
        new_bbox = Math.canonical_bbox(target_map, new_rect)
        replace_appearance_form!(annot, form) do |new_form|
          new_form[:Matrix] = target_map
          new_form[:BBox] = new_bbox
        end
      end

      # Replace an annotation's AP/N form with a copied, independently writable
      # form hash and a fresh reference wrapper. The yielded block mutates the copy.
      def replace_appearance_form!(annot, original_form)
        ap = annot[:AP]
        ap = Resolve.object(ap) if ap.is_a?(Hash) && ap[:is_reference_only]
        return unless ap.is_a?(Hash)
        new_form = original_form.dup
        yield(new_form) if block_given?
        ap[:N] = { is_reference_only: true, referenced_object: new_form }
        new_form
      end

      def index_records(page)
        geometry = Resolve.geometry(page)
        crop_box = Math.clean_box(page[:CropBox]) || geometry[:crop] || Math.clean_box(page[:MediaBox])
        Resolve.annotations(page).each_with_index.map do |annot, ordinal|
          rect = Resolve.box(annot[:Rect])
          visible = rect && crop_box ? Math.intersect_rects(rect, crop_box) : rect
          {
            page: page,
            ordinal: ordinal,
            name: annot[:NM] || annot[:T] || annot[:Name],
            rect: rect,
            full_rect: rect,
            visible_rect: visible,
            crop_box: crop_box,
            quad_points: annot[:QuadPoints],
            rotate: Resolve.rotate(page)
          }
        end
      end
    end
  end
end

# Mix the page API into the existing Page_Methods module so every parsed page
# and PDFWriter gains the ticket/index helpers.
module CombinePDF
  module Page_Methods
    include Rotation::PageSupport
  end
end

# Convenience PDF-level ticket export: returns the PDF containing only the
# requested ticket page (all other pages removed).
module CombinePDF
  class PDF
    # Produce a single-page "small ticket" PDF from +page_index+ using the crop
    # region +region+ expressed in straightened coordinates. Mutates and returns
    # the receiver. Accepts either +extract_ticket(page_index, region)+ or the
    # region-first shorthand +extract_ticket(region)+ / +ticket(region)+.
    def extract_ticket(page_index = 0, region = nil)
      if page_index.is_a?(Array)
        region = page_index
        page_index = 0
      end
      raise ArgumentError, 'a crop region [x0,y0,x1,y1] is required' unless region.is_a?(Array) && region.length >= 4
      target = pages[page_index]
      raise IndexError, "page index #{page_index} out of range" unless target
      target.rotation_ticket!(region)
      (pages.length - 1).downto(0) do |i|
        remove(i) unless pages[i].equal?(target)
      end
      self
    end

    alias_method :ticket, :extract_ticket

    # Run fix_rotation on every page (options are forwarded to each page).
    def fix_all_rotations(options = {})
      pages.each { |page| page.fix_rotation(options) }
      self
    end

    # Index records for every annotation on every page, tagged with the 1-based
    # original page number and the 0-based annotation ordinal.
    def rotation_index
      pages.each_with_index.flat_map do |page, page_index|
        page.rotation_index_records.map do |record|
          record.merge(page_number: page_index + 1, page_index: page_index,
                       annotation_number: record[:ordinal] + 1)
        end
      end
    end
  end
end
