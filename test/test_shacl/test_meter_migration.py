import os.path as pth
import unittest

from rdflib import Graph, URIRef

from shexer.shaper import Shaper
from shexer.consts import TURTLE, SHACL_TURTLE, FIXED_SHAPE_MAP
from shexer.model.graph.rdflib_sgraph import RdflibSgraph
from shexer.utils.factories.shape_map_parser_factory import get_shape_map_parser
from test.const import BASE_FILES
from test.test_shacl.core_validator import CoreShaclValidator

_BASE_DIR = BASE_FILES + "shacl" + pth.sep + "migration" + pth.sep

_EX = "http://example.org/"
_SH = "http://www.w3.org/ns/shacl#"
_METER_SHAPE = URIRef("http://weso.es/shapes/Meter")
_CABINET_SHAPE = URIRef("http://weso.es/shapes/Cabinet")

_NAMESPACES = {_EX: "ex",
               "http://www.w3.org/2001/XMLSchema#": "xsd",
               "http://www.w3.org/1999/02/22-rdf-syntax-ns#": "rdf"}


def _load_graph(file_name):
    graph = Graph()
    graph.parse(_BASE_DIR + file_name, format="turtle")
    return graph


def _export_shapes_once():
    # The export runs only once, against the publishing-day graph and the
    # existing Shaper + ShapeMap entry points.
    shaper = Shaper(graph_file_input=_BASE_DIR + "day1.ttl",
                    input_format=TURTLE,
                    namespaces_dict=dict(_NAMESPACES),
                    shape_map_file=_BASE_DIR + "meter.shape_map",
                    shape_map_format=FIXED_SHAPE_MAP,
                    disable_comments=True)
    return shaper.shex_graph(string_output=True, output_format=SHACL_TURTLE)


def _old_shape_map_targets(data_file):
    # The legacy behaviour: solve the ShapeMap selectors against the data graph
    # of the day to obtain the target nodes of each business shape.
    sgraph = RdflibSgraph(source_file=_BASE_DIR + data_file, format=TURTLE)
    parser = get_shape_map_parser(format=FIXED_SHAPE_MAP,
                                  sgraph=sgraph,
                                  namespaces_prefix_dict=dict(_NAMESPACES))
    shape_map = parser.parse_shape_map(source_file=_BASE_DIR + "meter.shape_map")
    by_exported_shape = {}
    for an_item in shape_map.yield_items():
        business_label = an_item.shape_label.lstrip("%")
        exported_shape = URIRef("http://weso.es/shapes/" + business_label.split("/")[-1])
        by_exported_shape.setdefault(exported_shape, set()).update(
            URIRef(node) for node in an_item.node_selector.get_target_nodes())
    return by_exported_shape


def _violations_by_shape(violations):
    result = {}
    for a_violation in violations:
        result.setdefault(a_violation.shape_uri, []).append(a_violation)
    return result


class TestMeterMigration(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.exported_shapes_turtle = _export_shapes_once()
        cls.shapes_graph = Graph()
        cls.shapes_graph.parse(data=cls.exported_shapes_turtle, format="turtle")

    def test_export_is_reusable_core_and_does_not_enumerate_day_nodes(self):
        # The business Meter shape must not hard-code the meters of the publishing day.
        self.assertEqual(list(self.shapes_graph.objects(_METER_SHAPE, URIRef(_SH + "targetNode"))),
                         [])
        # Fixed IRIs survive as targetNode of bridge/anchor shapes, not of Meter.
        target_nodes = {str(node) for node in self.shapes_graph.objects(predicate=URIRef(_SH + "targetNode"))}
        self.assertEqual(target_nodes, {_EX + "north", _EX + "reserve", _EX + "C"})
        # Everything used is SHACL Core: no SPARQL targets or non-core vocabulary.
        core_terms = {"NodeShape", "PropertyShape", "property", "path", "inversePath", "node",
                      "dataType", "nodeKind", "minCount", "maxCount", "targetNode", "in", "type"}
        for predicate in self.shapes_graph.predicates():
            if str(predicate) == "http://www.w3.org/1999/02/22-rdf-syntax-ns#type":
                continue
            self.assertTrue(str(predicate).startswith(_SH))
            self.assertIn(str(predicate)[len(_SH):], core_terms)

    def test_publishing_day_validates_clean(self):
        validator = CoreShaclValidator.from_turtle(self.exported_shapes_turtle, _load_graph("day1.ttl"))
        self.assertEqual(validator.validate(), [])

    def test_bridge_targets_match_legacy_shape_map_on_both_days(self):
        for data_file in ("day1.ttl", "day2.ttl", "day2_with_A_serial.ttl"):
            validator = CoreShaclValidator.from_turtle(self.exported_shapes_turtle, _load_graph(data_file))
            legacy_by_shape = _old_shape_map_targets(data_file)
            for shape_uri, legacy_nodes in legacy_by_shape.items():
                self.assertEqual(validator.effective_targets(shape_uri), legacy_nodes,
                                 "target mismatch on {} for {}".format(data_file, shape_uri))

    def test_day2_targets_exclude_unselected_meters(self):
        validator = CoreShaclValidator.from_turtle(self.exported_shapes_turtle, _load_graph("day2.ttl"))
        meter_targets = validator.effective_targets(_METER_SHAPE)
        # B and D are in scope (B through both routes, D only through north);
        # A is no longer selected and E only sits at the south station.
        self.assertEqual(meter_targets, {URIRef(_EX + "B"), URIRef(_EX + "D")})
        self.assertEqual(validator.effective_targets(_CABINET_SHAPE), {URIRef(_EX + "C")})

    def test_day2_violations_are_b_d_meter_and_c_cabinet(self):
        validator = CoreShaclValidator.from_turtle(self.exported_shapes_turtle, _load_graph("day2.ttl"))
        violations = validator.validate()
        by_shape = _violations_by_shape(violations)

        meter_violations = by_shape[_METER_SHAPE]
        self.assertEqual(len(meter_violations), 2)
        self.assertEqual({v.focus_node for v in meter_violations},
                         {URIRef(_EX + "B"), URIRef(_EX + "D")})
        self.assertEqual({str(v.path_uri) for v in meter_violations}, {_EX + "serial"})

        cabinet_violations = by_shape[_CABINET_SHAPE]
        self.assertEqual(len(cabinet_violations), 1)
        cabinet_violation = cabinet_violations[0]
        self.assertEqual(cabinet_violation.focus_node, URIRef(_EX + "C"))
        # The Cabinet failure stays traceable to the ex:meter edge pointing at A.
        self.assertEqual(str(cabinet_violation.path_uri), _EX + "meter")

        # E is only at the south station and A is out of Meter scope, so neither appears.
        violating_nodes = {v.focus_node for v in violations}
        self.assertNotIn(URIRef(_EX + "E"), violating_nodes)
        self.assertNotIn(URIRef(_EX + "A"), violating_nodes)

    def test_adding_serial_to_a_clears_cabinet_but_keeps_b_and_d(self):
        validator = CoreShaclValidator.from_turtle(
            self.exported_shapes_turtle, _load_graph("day2_with_A_serial.ttl"))
        violations = validator.validate()
        by_shape = _violations_by_shape(violations)

        self.assertNotIn(_CABINET_SHAPE, by_shape)
        meter_violations = by_shape[_METER_SHAPE]
        self.assertEqual(len(meter_violations), 2)
        self.assertEqual({v.focus_node for v in meter_violations},
                         {URIRef(_EX + "B"), URIRef(_EX + "D")})

    def test_same_export_file_is_reused_unchanged_across_runs(self):
        # Re-running with another day's graph must use the exact same exported bytes.
        first = CoreShaclValidator.from_turtle(self.exported_shapes_turtle, _load_graph("day1.ttl")).validate()
        second = CoreShaclValidator.from_turtle(self.exported_shapes_turtle, _load_graph("day2.ttl")).validate()
        third = CoreShaclValidator.from_turtle(
            self.exported_shapes_turtle, _load_graph("day2_with_A_serial.ttl")).validate()
        self.assertEqual(first, [])
        self.assertEqual(len(second), 3)
        self.assertEqual(len(third), 2)
