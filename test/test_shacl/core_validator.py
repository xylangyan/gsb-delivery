"""
Minimal SHACL Core validation engine used to simulate the target, Core-only
validation service in the migration tests.

It is deliberately scoped to the SHACL Core constructs shexer emits in this
scenario:
  - sh:NodeShape with sh:targetNode / sh:targetClass /
    sh:targetSubjectsOf / sh:targetObjectsOf
  - sh:property property shapes
  - sh:path as a direct IRI or a single sh:inversePath
  - sh:node, sh:dataType, sh:nodeKind, sh:in, sh:minCount, sh:maxCount

The engine receives only the exported shapes Turtle and the data graph of the
day, exactly like the real service. It returns violations grouped by focus
node and the *business* shape that rules them, keeping the property path so
violations reached through sh:node stay traceable (e.g. Cabinet -> ex:meter).
"""

from rdflib import Graph, URIRef, RDF, Literal, BNode

SH = "http://www.w3.org/ns/shacl#"

_NODE_SHAPE = URIRef(SH + "NodeShape")
_TARGET_NODE = URIRef(SH + "targetNode")
_TARGET_CLASS = URIRef(SH + "targetClass")
_TARGET_SUBJECTS_OF = URIRef(SH + "targetSubjectsOf")
_TARGET_OBJECTS_OF = URIRef(SH + "targetObjectsOf")
_PROPERTY = URIRef(SH + "property")
_PATH = URIRef(SH + "path")
_INVERSE_PATH = URIRef(SH + "inversePath")
_NODE = URIRef(SH + "node")
_DATA_TYPE = URIRef(SH + "dataType")
_NODE_KIND = URIRef(SH + "nodeKind")
_IN = URIRef(SH + "in")
_MIN_COUNT = URIRef(SH + "minCount")
_MAX_COUNT = URIRef(SH + "maxCount")
_IRI_KIND = URIRef(SH + "IRI")
_LITERAL_KIND = URIRef(SH + "Literal")
_BNODE_KIND = URIRef(SH + "BlankNode")
_FIRST = URIRef("http://www.w3.org/1999/02/22-rdf-syntax-ns#first")
_REST = URIRef("http://www.w3.org/1999/02/22-rdf-syntax-ns#rest")
_NIL = URIRef("http://www.w3.org/1999/02/22-rdf-syntax-ns#nil")
_XSD_STRING = URIRef("http://www.w3.org/2001/XMLSchema#string")


class Violation(object):

    def __init__(self, focus_node, shape_uri, path_uri=None, message=""):
        self.focus_node = focus_node
        self.shape_uri = shape_uri
        self.path_uri = path_uri
        self.message = message

    def key(self):
        return str(self.focus_node), str(self.shape_uri)

    def __repr__(self):
        return "Violation(node={}, shape={}, path={})".format(
            self.focus_node, self.shape_uri, self.path_uri)


class CoreShaclValidator(object):

    def __init__(self, shapes_graph, data_graph):
        self._shapes = shapes_graph
        self._data = data_graph
        self._node_shapes = set(self._shapes.subjects(RDF.type, _NODE_SHAPE))

    @classmethod
    def from_turtle(cls, shapes_turtle, data_graph):
        shapes_graph = Graph()
        shapes_graph.parse(data=shapes_turtle, format="turtle")
        return cls(shapes_graph=shapes_graph, data_graph=data_graph)

    def validate(self):
        violations = []
        for a_shape in self._node_shapes:
            if isinstance(a_shape, BNode):
                # Anonymous bridge shapes only expand the targets of the business
                # shapes they point at through sh:node; they are not validated alone.
                continue
            for a_target in self.effective_targets(a_shape):
                violations.extend(self._validate_node_against_shape(
                    node=a_target,
                    shape=a_shape))
        return self._dedupe(violations)

    def effective_targets(self, business_shape):
        """Nodes that a business shape must check, including FOCUS-bridge routes."""
        result = set(self._targets_of(business_shape))
        for a_shape in self._node_shapes:
            if not isinstance(a_shape, BNode):
                continue
            for bridge_target in self._targets_of(a_shape):
                for a_property in self._shapes.objects(a_shape, _PROPERTY):
                    if business_shape not in self._shapes.objects(a_property, _NODE):
                        continue
                    is_inverse, path = self._resolve_path(a_property)
                    result.update(self._values_for_path(bridge_target, is_inverse, path))
        return result

    def _targets_of(self, shape):
        targets = set()
        for node in self._shapes.objects(shape, _TARGET_NODE):
            targets.add(node)
        for a_class in self._shapes.objects(shape, _TARGET_CLASS):
            for instance in self._data.subjects(RDF.type, a_class):
                targets.add(instance)
        for a_predicate in self._shapes.objects(shape, _TARGET_SUBJECTS_OF):
            for subject in self._data.subjects(a_predicate):
                targets.add(subject)
        for a_predicate in self._shapes.objects(shape, _TARGET_OBJECTS_OF):
            for obj in self._data.objects(predicate=a_predicate):
                targets.add(obj)
        return targets

    def _validate_node_against_shape(self, node, shape):
        violations = []
        for a_property in self._shapes.objects(shape, _PROPERTY):
            violations.extend(self._validate_property_shape(node, shape, a_property))
        return violations

    def _validate_property_shape(self, node, owner_shape, property_shape):
        is_inverse, path = self._resolve_path(property_shape)
        values = list(self._values_for_path(node, is_inverse, path))
        violations = []

        min_count = self._optional_int(property_shape, _MIN_COUNT)
        max_count = self._optional_int(property_shape, _MAX_COUNT)
        if min_count is not None and len(values) < min_count:
            violations.append(Violation(node, owner_shape, path,
                                        "minCount {} not met (got {})".format(min_count, len(values))))
        if max_count is not None and len(values) > max_count:
            violations.append(Violation(node, owner_shape, path,
                                        "maxCount {} exceeded (got {})".format(max_count, len(values))))

        for a_value in values:
            violations.extend(self._check_value_constraints(node, owner_shape, property_shape, path, a_value))
            for referenced_shape in self._shapes.objects(property_shape, _NODE):
                if self._fails_shape(a_value, referenced_shape):
                    violations.append(Violation(node, owner_shape, path,
                                                "sh:node {} failed".format(referenced_shape)))
        return violations

    def _check_value_constraints(self, node, owner_shape, property_shape, path, value):
        violations = []
        for data_type in self._shapes.objects(property_shape, _DATA_TYPE):
            if not (isinstance(value, Literal) and self._literal_matches_datatype(value, data_type)):
                violations.append(Violation(node, owner_shape, path,
                                            "dataType {} expected".format(data_type)))
        for node_kind in self._shapes.objects(property_shape, _NODE_KIND):
            if not self._matches_node_kind(value, node_kind):
                violations.append(Violation(node, owner_shape, path,
                                            "nodeKind {} expected".format(node_kind)))
        for in_list_root in self._shapes.objects(property_shape, _IN):
            allowed = self._read_rdf_list(in_list_root)
            if value not in allowed:
                violations.append(Violation(node, owner_shape, path,
                                            "value not in sh:in list"))
        return violations

    def _fails_shape(self, node, shape):
        return len(self._validate_node_against_shape(node=node,
                                                     shape=shape)) > 0

    def _resolve_path(self, property_shape):
        path_node = next(self._shapes.objects(property_shape, _PATH))
        if isinstance(path_node, BNode):
            inverse = next(self._shapes.objects(path_node, _INVERSE_PATH))
            return True, inverse
        return False, path_node

    def _values_for_path(self, node, is_inverse, path):
        if is_inverse:
            return self._data.subjects(path, node)
        return self._data.objects(node, path)

    @staticmethod
    def _matches_node_kind(value, node_kind):
        if node_kind == _IRI_KIND:
            return isinstance(value, URIRef)
        if node_kind == _LITERAL_KIND:
            return isinstance(value, Literal)
        if node_kind == _BNODE_KIND:
            return isinstance(value, BNode)
        return True

    @staticmethod
    def _literal_matches_datatype(value, data_type):
        # In SHACL, a plain literal (no datatype, no language tag) is treated as xsd:string.
        if value.datatype is None and data_type == _XSD_STRING:
            return value.language is None
        return value.datatype == data_type

    def _read_rdf_list(self, root):
        values = []
        current = root
        while current != _NIL:
            values.extend(self._shapes.objects(current, _FIRST))
            current = next(self._shapes.objects(current, _REST))
        return values

    def _optional_int(self, subject, predicate):
        for a_value in self._shapes.objects(subject, predicate):
            return int(a_value)
        return None

    @staticmethod
    def _dedupe(violations):
        seen = set()
        result = []
        for a_violation in violations:
            signature = (a_violation.key(), a_violation.path_uri, a_violation.message)
            if signature not in seen:
                seen.add(signature)
                result.append(a_violation)
        return result
