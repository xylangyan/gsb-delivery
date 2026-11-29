from shexer.consts import RDF_TYPE

class NodeSelector(object):

    def __init__(self, raw_selector, sgraph):
        self._raw_selector = raw_selector
        self._sgraph = sgraph

    @property
    def sgraph(self):
        return self._sgraph

    def get_target_nodes(self):
        """
        It returns a list of target URIs. It may require to execute some query against a given endpoint

        :return:
        """
        raise NotImplementedError()

    def yield_graph_of_target_nodes(self, depth=1, classes_at_last_level=True, instantiation_property=RDF_TYPE ):
        for a_triple in self._sgraph.yield_p_o_triples_of_target_nodes(target_nodes=self.get_target_nodes(),
                                                                       depth=depth,
                                                                       classes_at_last_level=classes_at_last_level,
                                                                       instantiation_property=instantiation_property,
                                                                       already_visited=None):
            yield a_triple



    @property
    def raw_selector(self):
        return self._raw_selector


########################################################


class NodeSelectorNoSparql(NodeSelector):

    def __init__(self, raw_selector, sgraph, target_node):
        super().__init__(raw_selector=raw_selector, sgraph=sgraph)
        self._target_nodes = [target_node]

    def get_target_nodes(self):
        return self._target_nodes


########################################################



class NodeSelectorSparql(NodeSelector):

    def __init__(self, raw_selector, sgraph, sparql_query_selector, id_variable_query):
        super().__init__(raw_selector=raw_selector, sgraph=sgraph)
        self._sparql_query_selector = sparql_query_selector
        self._id_variable_query = id_variable_query
        self._target_nodes = None

    @property
    def sparql_query_selector(self):
        return self._sparql_query_selector

    def get_target_nodes(self):
        if self._target_nodes is None:
            self._target_nodes = self._solve_target_nodes_at_endpoint()
        return self._target_nodes



    def _solve_target_nodes_at_endpoint(self):
        return self._sgraph.query_single_variable(str_query=self._sparql_query_selector,
                                                  variable_id=self._id_variable_query)


class NodeSelectorFocusTriple(NodeSelectorSparql):
    """
    A single-triple FOCUS selector whose non-FOCUS end is a fixed IRI, e.g.
    {<http://example.org/north> <http://example.org/installed> FOCUS} or
    {FOCUS <http://www.w3.org/1999/02/22-rdf-syntax-ns#type> <http://xmlns.com/foaf/0.1/Person>}.

    Unlike a generic SPARQL selector, its target rule can be expressed in SHACL Core
    (sh:targetObjectsOf / sh:targetSubjectsOf), so it stays reusable across data graphs.
    The SPARQL query is kept for solving the target nodes against a concrete graph.
    """

    FOCUS_AS_SUBJECT = "subject"
    FOCUS_AS_OBJECT = "object"

    def __init__(self, raw_selector, sgraph, sparql_query_selector, id_variable_query,
                 focus_position, predicate_uri, fixed_node_uri):
        super().__init__(raw_selector=raw_selector,
                         sgraph=sgraph,
                         sparql_query_selector=sparql_query_selector,
                         id_variable_query=id_variable_query)
        self._focus_position = focus_position
        self._predicate_uri = predicate_uri
        self._fixed_node_uri = fixed_node_uri

    @property
    def focus_position(self):
        return self._focus_position

    @property
    def predicate_uri(self):
        return self._predicate_uri

    @property
    def fixed_node_uri(self):
        return self._fixed_node_uri

    @property
    def focus_is_subject(self):
        return self._focus_position == self.FOCUS_AS_SUBJECT



