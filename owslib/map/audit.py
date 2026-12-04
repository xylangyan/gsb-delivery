# -*- coding: ISO-8859-15 -*-

"""
Composite WMS tile audit support.

An investigation console displays a comparison image assembled from several
historical WMS source tiles. Each tile reaches the display surface through an
ordered chain of raster operations recorded on the intake sheet:

* the original GetMap request against a real WMS source;
* one or more crops against pixel windows;
* integer zoom factors applied independently per axis;
* quarter turns (multiples of 90 degrees);
* integer translations;
* transparency masks.

When an auditor clicks a comparison cell, :class:`CompositeMapAudit` inverts
the full chain for every tile covering the point, using exact half-open pixel
boundaries ``[x0, x1) x [y0, y1)`` at every step. A point landing on a mask, on
the excluded (right / bottom) edge of a crop window, or outside the original
source image never produces a request. The tile whose pixel is actually
displayed at that point - decided by the recorded stacking order, not by a
spatial bbox - owns the GetFeatureInfo request, which is issued through the
ordinary OWSLib WMS client so that WMS 1.1.1 sends ``X``/``Y`` and WMS 1.3.0
sends ``I``/``J`` with the native EPSG:4326 axis ordering.
"""

from urllib.parse import parse_qsl, urlsplit


class AuditError(ValueError):
    """Raised when an audit chain is constructed with invalid geometry."""


class PixelBox(object):
    """A half-open integer pixel rectangle ``[x0, x1) x [y0, y1)``.

    All coordinate bookkeeping in the audit chain uses these boxes. A single
    clicked pixel is represented by ``PixelBox(x, y, x + 1, y + 1)``; the
    half-open convention means the right column ``x1`` and bottom row ``y1``
    are not part of the box, which is exactly the WMS pixel semantics needed
    for crop and mask exclusion checks.
    """

    __slots__ = ('x0', 'y0', 'x1', 'y1')

    def __init__(self, x0, y0, x1, y1):
        self.x0, self.y0 = int(x0), int(y0)
        self.x1, self.y1 = int(x1), int(y1)
        if self.x1 <= self.x0 or self.y1 <= self.y0:
            raise AuditError(
                'Pixel box must be a positive half-open rectangle, got %r'
                % ((self.x0, self.y0, self.x1, self.y1),))

    @property
    def width(self):
        return self.x1 - self.x0

    @property
    def height(self):
        return self.y1 - self.y0

    @property
    def origin(self):
        """The inclusive top-left pixel coordinate."""
        return self.x0, self.y0

    def clipped_to(self, other):
        """Intersect two boxes, returning ``None`` when they do not overlap.

        Touching only on an excluded half-open edge (for example
        ``self.x1 == other.x0``) yields no intersection.
        """
        x0 = max(self.x0, other.x0)
        y0 = max(self.y0, other.y0)
        x1 = min(self.x1, other.x1)
        y1 = min(self.y1, other.y1)
        if x0 >= x1 or y0 >= y1:
            return None
        return PixelBox(x0, y0, x1, y1)

    def contained_in(self, other):
        return (other.x0 <= self.x0 and other.y0 <= self.y0
                and self.x1 <= other.x1 and self.y1 <= other.y1)

    def as_dict(self):
        return {'x0': self.x0, 'y0': self.y0, 'x1': self.x1, 'y1': self.y1}

    def __eq__(self, other):
        if not isinstance(other, PixelBox):
            return NotImplemented
        return (self.x0, self.y0, self.x1, self.y1) == \
            (other.x0, other.y0, other.x1, other.y1)

    def __repr__(self):
        return 'PixelBox(%d, %d, %d, %d)' % (self.x0, self.y0, self.x1, self.y1)


class _Step(object):
    """Base class for one recorded raster operation."""

    name = 'step'

    def params(self):
        raise NotImplementedError

    def invert(self, box):
        """Inverse-map a display-side box to the box before this step.

        Returns ``None`` when the box is excluded by the operation (a crop
        window edge or a transparency mask).
        """
        raise NotImplementedError

    def describe(self):
        data = {'op': self.name}
        data.update(self.params())
        return data


class CropStep(_Step):
    """Crop to the half-open window ``[x, x + width) x [y, y + height)``.

    The cropped image gets its own pixel grid, so output pixel ``(0, 0)``
    corresponds to input pixel ``(x, y)``. The inverse mapping first rejects
    boxes outside the cropped grid, then adds the window origin back to
    recover the input image coordinates.
    """

    name = 'crop'

    def __init__(self, x, y, width, height):
        self.x = int(x)
        self.y = int(y)
        self.width = int(width)
        self.height = int(height)
        if self.width <= 0 or self.height <= 0:
            raise AuditError('Crop window must have positive width and height')
        self.grid = PixelBox(0, 0, self.width, self.height)

    def params(self):
        return {'x': self.x, 'y': self.y, 'width': self.width,
                'height': self.height}

    def invert(self, box):
        if box.clipped_to(self.grid) != box:
            return None
        return PixelBox(box.x0 + self.x, box.y0 + self.y,
                        box.x1 + self.x, box.y1 + self.y)


class ScaleStep(_Step):
    """Nearest-neighbour integer zoom, one factor per axis."""

    name = 'scale'

    def __init__(self, factor_x, factor_y=None):
        factor_y = factor_x if factor_y is None else factor_y
        self.factor_x = int(factor_x)
        self.factor_y = int(factor_y)
        if self.factor_x <= 0 or self.factor_y <= 0:
            raise AuditError('Scale factors must be positive integers')

    def params(self):
        return {'factor_x': self.factor_x, 'factor_y': self.factor_y}

    def invert(self, box):
        return PixelBox(box.x0 // self.factor_x,
                        box.y0 // self.factor_y,
                        -((-box.x1) // self.factor_x),
                        -((-box.y1) // self.factor_y))


class RotateStep(_Step):
    """Rotate by an integer number of quarter turns clockwise.

    ``quarter_turns`` is normalised to ``0..3``; the inverse mapping uses the
    dimensions of the image fed into the rotation, which are recorded on the
    intake sheet as ``input_width`` / ``input_height``.
    """

    name = 'rotate'

    def __init__(self, quarter_turns, input_width, input_height):
        self.quarter_turns = int(quarter_turns) % 4
        self.input_width = int(input_width)
        self.input_height = int(input_height)
        if self.input_width <= 0 or self.input_height <= 0:
            raise AuditError('Rotation input dimensions must be positive')

    def params(self):
        return {'quarter_turns': self.quarter_turns,
                'input_width': self.input_width,
                'input_height': self.input_height}

    def invert(self, box):
        w, h = self.input_width, self.input_height
        k = self.quarter_turns
        if k == 0:
            return PixelBox(box.x0, box.y0, box.x1, box.y1)
        if k == 1:
            # forward (x, y) -> (h - 1 - y, x)
            return PixelBox(box.y0, h - box.x1, box.y1, h - box.x0)
        if k == 2:
            # forward (x, y) -> (w - 1 - x, h - 1 - y)
            return PixelBox(w - box.x1, h - box.y1, w - box.x0, h - box.y0)
        # k == 3, forward (x, y) -> (y, w - 1 - x)
        return PixelBox(w - box.y1, box.x0, w - box.y0, box.x1)


class TranslateStep(_Step):
    """Integer shift on the display surface."""

    name = 'translate'

    def __init__(self, delta_x, delta_y):
        self.delta_x = int(delta_x)
        self.delta_y = int(delta_y)

    def params(self):
        return {'delta_x': self.delta_x, 'delta_y': self.delta_y}

    def invert(self, box):
        return PixelBox(box.x0 - self.delta_x, box.y0 - self.delta_y,
                        box.x1 - self.delta_x, box.y1 - self.delta_y)


class MaskStep(_Step):
    """Transparency mask over the half-open box ``[x0, x1) x [y0, y1)``.

    Pixels inside the masked box are transparent on the display surface and
    must not receive a GetFeatureInfo request, even though another layer may
    show through beneath them.
    """

    name = 'mask'

    def __init__(self, x0, y0, x1, y1):
        self.mask_box = PixelBox(x0, y0, x1, y1)

    def params(self):
        return self.mask_box.as_dict()

    def invert(self, box):
        if box.clipped_to(self.mask_box) is not None:
            return None
        return PixelBox(box.x0, box.y0, box.x1, box.y1)


class AuditTrace(object):
    """The inverse trace of one display point through a single tile chain."""

    def __init__(self, tile_name, display_point, frames, source_box,
                 valid, reason=None):
        self.tile_name = tile_name
        self.display_point = display_point
        self.frames = frames
        self.source_box = source_box
        self.valid = valid
        self.reason = reason

    @property
    def source_pixel(self):
        """Original-image pixel ``(x, y)`` the clicked cell points back to."""
        if not self.valid:
            return None
        return self.source_box.origin

    def as_dict(self):
        return {
            'tile': self.tile_name,
            'display_point': self.display_point,
            'valid': self.valid,
            'reason': self.reason,
            'source_pixel': self.source_pixel,
            'chain': list(self.frames),
        }


class ImageTransform(object):
    """The recorded operation chain taking one source image to the display."""

    def __init__(self, name, source_width, source_height, steps):
        self.name = name
        self.source_width = int(source_width)
        self.source_height = int(source_height)
        if self.source_width <= 0 or self.source_height <= 0:
            raise AuditError('Source image dimensions must be positive')
        self.source_box = PixelBox(0, 0, self.source_width, self.source_height)
        self.steps = tuple(steps)
        for step in self.steps:
            if not isinstance(step, _Step):
                raise AuditError('Invalid transform step: %r' % (step,))

    def trace(self, display_x, display_y):
        """Invert the chain for display pixel ``(display_x, display_y)``.

        The returned :class:`AuditTrace` is always present; ``valid`` is
        ``False`` (with a machine-readable ``reason``) when the point hits a
        mask, a crop-window exclusion edge or falls outside the source.
        """
        point = (int(display_x), int(display_y))
        box = PixelBox(point[0], point[1], point[0] + 1, point[1] + 1)
        frames = [{'stage': 'display', 'op': None,
                   'box': PixelBox(box.x0, box.y0, box.x1, box.y1).as_dict()}]
        for index in range(len(self.steps) - 1, -1, -1):
            step = self.steps[index]
            try:
                next_box = step.invert(box)
            except AuditError:
                next_box = None
            frames.append({
                'stage': 'after_inverse_%s' % step.name,
                'op': step.name,
                'step_index': index,
                'params': step.params(),
                'box': None if next_box is None else next_box.as_dict(),
            })
            if next_box is None:
                frames[-1]['excluded'] = True
                return AuditTrace(self.name, point, frames, None, False,
                                  reason='excluded_by_%s' % step.name)
            box = next_box
        if not box.contained_in(self.source_box):
            frames.append({'stage': 'source', 'op': None,
                           'box': box.as_dict(), 'excluded': True})
            return AuditTrace(self.name, point, frames, box, False,
                              reason='outside_source')
        frames.append({'stage': 'source', 'op': None, 'box': box.as_dict()})
        return AuditTrace(self.name, point, frames, box, True)


class SourceWms(object):
    """The original WMS GetMap request a tile was fetched with."""

    def __init__(self, wms, layers, bbox, srs='EPSG:4326', styles=None,
                 image_format='image/png', transparent=True,
                 info_format='application/json', feature_count=20,
                 query_layers=None, **extra):
        self.wms = wms
        self.layers = list(layers)
        self.bbox = tuple(bbox)
        self.srs = srs
        self.styles = list(styles) if styles is not None else [''] * len(self.layers)
        self.image_format = image_format
        self.transparent = transparent
        self.info_format = info_format
        self.feature_count = feature_count
        self.query_layers = list(query_layers) if query_layers is not None \
            else list(self.layers)
        self.extra = dict(extra)
        if len(self.bbox) != 4:
            raise AuditError('bbox must have four values')
        if len(self.styles) != len(self.layers):
            raise AuditError('styles must match layers in length')

    @property
    def version(self):
        return self.wms.version


class DisplayedTile(object):
    """A source WMS image, its transform chain and its stacking position.

    ``z_index`` decides which tile owns an overlapping point: the higher
    value sits on top. When it is left as ``None`` the audit assigns the
    insertion order (first tile at the bottom), matching the display order
    recorded on the intake sheet.
    """

    def __init__(self, name, source, transform, z_index=None):
        self.name = name
        self.source = source
        self.transform = transform
        self.z_index = None if z_index is None else int(z_index)
        self.source_width = transform.source_width
        self.source_height = transform.source_height
        if transform.name != name:
            raise AuditError(
                'Transform %r does not belong to tile %r'
                % (transform.name, name))


class FeatureInfoReceipt(object):
    """Verifiable record of the GetFeatureInfo request actually issued."""

    def __init__(self, tile, trace, request_url, response, content_type):
        self.tile_name = tile.name
        self.version = tile.source.version
        self.request_url = request_url
        self.response = response
        self.content_type = content_type
        self.source_pixel = trace.source_pixel
        self.params = dict(parse_qsl(urlsplit(request_url).query))
        self.chain = trace.as_dict()

    @property
    def pixel_parameter(self):
        """The wire pixel parameter pair and its WMS key names."""
        if self.version == '1.1.1':
            return 'x', 'y', int(self.params['x']), int(self.params['y'])
        return 'i', 'j', int(self.params['i']), int(self.params['j'])

    def read(self):
        return self.response


class AuditResult(object):
    """Outcome of resolving a click against the stacked tiles."""

    def __init__(self, display_point, traces, selected=None, pending=None,
                 resolution='empty'):
        self.display_point = display_point
        self.traces = traces
        self.selected = selected
        self.pending = pending or []
        self.resolution = resolution

    @property
    def is_pending(self):
        """True when overlapping tiles have no explicit display priority."""
        return self.resolution == 'ambiguous'

    @property
    def candidates(self):
        """Valid traces in stacking order, topmost first."""
        return [trace for trace in self.traces if trace.valid]

    def trace_for(self, tile_name):
        for trace in self.traces:
            if trace.tile_name == tile_name:
                return trace
        return None


class CompositeMapAudit(object):
    """Resolve clicks on a composite comparison image to real source requests."""

    def __init__(self, tiles=None):
        self.tiles = []
        for tile in tiles or []:
            self.add(tile)

    def add(self, tile):
        if not isinstance(tile, DisplayedTile):
            raise AuditError('CompositeMapAudit only accepts DisplayedTile')
        if any(existing.name == tile.name for existing in self.tiles):
            raise AuditError('Duplicate tile name: %s' % tile.name)
        if tile.z_index is None:
            tile.z_index = len(self.tiles)
        self.tiles.append(tile)
        return self

    def resolve(self, display_x, display_y, exclude=None):
        """Trace the point through every tile and apply stacking rules.

        ``exclude`` names tiles whose displayed pixel has been confirmed
        transparent from the real fetched source image; the audit then falls
        through to the next visible source instead of treating that tile's
        spatial footprint as authoritative.
        """
        excluded_names = set(exclude or ())
        point = (int(display_x), int(display_y))
        traces = []
        for tile in self.tiles:
            trace = tile.transform.trace(point[0], point[1])
            if tile.name in excluded_names and trace.valid:
                trace.valid = False
                trace.reason = 'excluded_transparent_source'
            traces.append(trace)

        valid = [trace for trace in traces if trace.valid]
        if not valid:
            return AuditResult(point, traces, resolution='empty')

        z_of = {trace.tile_name: self._z_of(trace.tile_name) for trace in valid}
        top_z = max(z_of.values())
        top_group = [trace for trace in valid if z_of[trace.tile_name] == top_z]
        ordered = sorted(valid, key=lambda trace: z_of[trace.tile_name],
                         reverse=True)

        if len(top_group) > 1:
            return AuditResult(point, traces, pending=top_group,
                               resolution='ambiguous')

        selected = ordered[0]
        return AuditResult(point, traces, selected=selected,
                           resolution='resolved')

    def _z_of(self, tile_name):
        for tile in self.tiles:
            if tile.name == tile_name:
                return tile.z_index
        raise AuditError('Unknown tile: %s' % tile_name)

    def request_feature_info(self, trace, method='Get', timeout=None):
        """Issue the real GetFeatureInfo for a resolved trace.

        The request goes through the tile's own OWSLib WMS client, so WMS
        1.1.1 uses ``X``/``Y`` while WMS 1.3.0 uses ``I``/``J`` and flips the
        EPSG:4326 bbox to the native latitude-longitude wire order.
        """
        if not trace.valid or trace.source_pixel is None:
            raise AuditError('Cannot query an invalid trace: %s' % trace.reason)
        tile = self._tile_of(trace.tile_name)
        source = tile.source
        pixel_x, pixel_y = trace.source_pixel

        if pixel_x < 0 or pixel_x >= tile.source_width \
                or pixel_y < 0 or pixel_y >= tile.source_height:
            raise AuditError('Source pixel (%d, %d) outside the original %dx%d '
                             'image' % (pixel_x, pixel_y,
                                        tile.source_width, tile.source_height))

        wms = source.wms
        common_kwargs = dict(
            layers=source.layers,
            styles=source.styles,
            srs=source.srs,
            bbox=source.bbox,
            format=source.image_format,
            size=(tile.source_width, tile.source_height),
            transparent=source.transparent,
            query_layers=source.query_layers,
            xy=(pixel_x, pixel_y),
            info_format=source.info_format,
            feature_count=source.feature_count,
            method=method,
            timeout=timeout,
        )
        common_kwargs.update(source.extra)
        response = wms.getfeatureinfo(**common_kwargs)
        content = response.read()
        content_type = response.info().get('Content-Type', '')
        return FeatureInfoReceipt(tile, trace, wms.request, content,
                                  content_type)

    def _tile_of(self, tile_name):
        for tile in self.tiles:
            if tile.name == tile_name:
                return tile
        raise AuditError('Unknown tile: %s' % tile_name)
