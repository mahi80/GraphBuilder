# Gremlin Server configured like Amazon Neptune (string ids, single-cardinality properties) with the graph
# persisted to /opt/gremlin-server/data (mount a volume there). Used by Azure Container Apps and optional locally.
FROM tinkerpop/gremlin-server:3.7.3
COPY tinkergraph-empty.properties /opt/gremlin-server/conf/tinkergraph-empty.properties
EXPOSE 8182
