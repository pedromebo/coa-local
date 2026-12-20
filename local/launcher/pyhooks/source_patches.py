"""Source patches for COA_SOURCE_PATCHES (see sitecustomize.py): name -> [(module, old, new)].

`old` is either exact text, which must appear exactly once, or (regex, expected number of
matches) with `new` as its replacement template. If any edit of a module does not match,
the whole module loads unpatched (and sitecustomize says so on stderr).

neo4j-entity-labels
    graphrag-toolkit's LocalEntityRewritesGraphBuilder looks entities up by id with
    unlabelled patterns, MATCH (n), (c) WHERE n.`~id` = ... On Neptune the id is the
    vertex id, id(n), and the lookup is direct. On Neo4j it is a property, `~id`, indexed
    per label only (__Entity__<tenant>__ ...), so an unlabelled pattern cannot use any index
    and Neo4j reads every node of the database (AllNodesScan) for each lookup: about 1.1 s
    with 1.4 M nodes, and growing with the graph, so ingestion slows down batch after batch.
    Every node these queries look up by entityId is an entity, so they get the
    `__Entity__` label, which the multi-tenant store turns into the namespace's label, as it
    already does for the one labelled pattern in the same file. The lookup then uses the
    ~id index: about 2 ms.

    DeleteSources (stopping or deleting a source) has the same problem in all its 19
    queries: MATCH (f) WHERE f.`~id` IN $factIds ... Each query starts from a variable whose
    type the file keeps fixed (s source, c chunk, t topic, l statement, f fact, e entity),
    so that variable gets its label.
"""

import re

_BUILDER = "graphrag_toolkit.lexical_graph.indexing.build.local_entity_rewrites_graph_builder"
_DELETE = "graphrag_toolkit.lexical_graph.indexing.build.delete_sources"
_DELETE_LABELS = {"s": "__Source__", "c": "__Chunk__", "t": "__Topic__", "l": "__Statement__",
                  "f": "__Fact__", "e": "__Entity__"}

PATCHES: dict[str, list[tuple]] = {
    "neo4j-entity-labels": [
        (_BUILDER,  # copy complement relationships to subject
         "MATCH (n),\n                (s)-[r:`__RELATION__`]->(c)-[:`__OBJECT__`]->(f)",
         "MATCH (n:`__Entity__`),\n                (s)-[r:`__RELATION__`]->(c:`__Entity__`)-[:`__OBJECT__`]->(f)"),
        (_BUILDER,  # delete complement relationships
         "MATCH (s)-[r1:`__RELATION__`]->(c)-[r2:`__OBJECT__`]->(f)",
         "MATCH (s)-[r1:`__RELATION__`]->(c:`__Entity__`)-[r2:`__OBJECT__`]->(f)"),
        (_BUILDER,  # get complements matching subject
         "MATCH (n),\n                    (c:`__Entity__`{{search_str",
         "MATCH (n:`__Entity__`),\n                    (c:`__Entity__`{{search_str"),
        (_BUILDER,  # get subjects matching complement
         "MATCH (n), (c)\n",
         "MATCH (n:`__Entity__`), (c:`__Entity__`)\n"),
        (_DELETE,  # every query: MATCH (<var>)... WHERE <var>.`~id` ...
         (re.compile(r"MATCH \(([sctlfe])\)"), 19),
         lambda m: f"MATCH ({m.group(1)}:`{_DELETE_LABELS[m.group(1)]}`)"),
    ],
}
