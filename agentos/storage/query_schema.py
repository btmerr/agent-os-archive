"""Version 29: derived query documents and indexed graph discriminators."""

import hashlib


# Digests only narrow candidates; readers still compare the original value.
# This bounds index entries even when a graph key contains arbitrary long text.
FIELDS = ('kind', 'effect', 'run', 'engine', 'key', 'channel', 'attempt_receipt_id', 'name', 'status')
DDL = """
ALTER TABLE agentos.graph_nodes ADD COLUMN query_payload jsonb;
ALTER TABLE agentos.graph_nodes ADD COLUMN query_provenance jsonb;
CREATE FUNCTION agentos.query_document(body bytea) RETURNS jsonb
LANGUAGE plpgsql STABLE SET search_path=pg_catalog AS $$
BEGIN
 RETURN convert_from(body,'UTF8')::jsonb;
EXCEPTION WHEN data_exception THEN
 -- Original byte payloads may contain JSON that PostgreSQL cannot represent.
 -- Retain those bytes; scoped readers fall back to their original predicates.
 RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION agentos.query_document(bytea) FROM PUBLIC;
CREATE FUNCTION agentos.populate_query_documents() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,agentos AS $$
BEGIN
 NEW.query_payload := agentos.query_document(NEW.payload);
 NEW.query_provenance := agentos.query_document(NEW.provenance);
 RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION agentos.populate_query_documents() FROM PUBLIC;
CREATE TRIGGER graph_query_documents BEFORE INSERT OR UPDATE ON agentos.graph_nodes
 FOR EACH ROW EXECUTE FUNCTION agentos.populate_query_documents();
UPDATE agentos.graph_nodes SET query_payload=agentos.query_document(payload),
 query_provenance=agentos.query_document(provenance);
CREATE INDEX graph_query_unavailable ON agentos.graph_nodes(workspace_id,project_id,type)
 WHERE query_payload IS NULL OR query_provenance IS NULL;
""" + 'ALTER TABLE agentos.graph_nodes ' + ',\n'.join(
    f"ADD COLUMN query_{field} text GENERATED ALWAYS AS (md5(query_payload->>'{field}')) STORED"
    for field in FIELDS) + ';\n' + """
CREATE INDEX graph_receipt_run_effect ON agentos.graph_nodes
 (workspace_id,project_id,query_run,query_effect,created_at,id)
 WHERE type='Receipt';
CREATE INDEX graph_type_created ON agentos.graph_nodes(workspace_id,project_id,type,created_at,id);
CREATE INDEX graph_event_kind_order ON agentos.graph_nodes(workspace_id,project_id,query_kind,source_order)
 WHERE type='Event';
CREATE INDEX graph_receipt_effect_created ON agentos.graph_nodes
 (workspace_id,project_id,query_effect,created_at,id) WHERE type='Receipt';
""" + ''.join(
    f"CREATE INDEX graph_query_{field} ON agentos.graph_nodes "
    f"(workspace_id,project_id,type,query_{field},id) WHERE query_{field} IS NOT NULL;\n"
    for field in FIELDS) + ''.join(
    f"CREATE INDEX graph_event_{field}_head ON agentos.graph_nodes "
    f"(workspace_id,project_id,query_kind,query_{field},id) "
    "WHERE type='Event';\n" for field in ('engine', 'key')) + """
ALTER TABLE agentos.missions ADD COLUMN graph_present boolean NOT NULL DEFAULT false;
ALTER TABLE agentos.missions ADD COLUMN graph_repository_root text;
CREATE FUNCTION agentos.populate_mission_read_fields() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,agentos AS $$
BEGIN
 SELECT true,query_payload #>> '{repository,root}' INTO NEW.graph_present,NEW.graph_repository_root
 FROM agentos.graph_nodes WHERE workspace_id=NEW.workspace_id AND project_id=NEW.project_id AND id=NEW.id;
 NEW.graph_present := coalesce(NEW.graph_present,false);
 RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION agentos.populate_mission_read_fields() FROM PUBLIC;
CREATE TRIGGER mission_read_fields BEFORE INSERT OR UPDATE ON agentos.missions
 FOR EACH ROW EXECUTE FUNCTION agentos.populate_mission_read_fields();
CREATE FUNCTION agentos.refresh_mission_read_fields() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,agentos AS $$
BEGIN
 IF TG_OP<>'INSERT' THEN
  UPDATE agentos.missions SET graph_present=false
   WHERE workspace_id=OLD.workspace_id AND project_id=OLD.project_id AND id=OLD.id;
 END IF;
 IF TG_OP<>'DELETE' THEN
  UPDATE agentos.missions SET graph_present=false
   WHERE workspace_id=NEW.workspace_id AND project_id=NEW.project_id AND id=NEW.id;
 END IF;
 RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION agentos.refresh_mission_read_fields() FROM PUBLIC;
CREATE TRIGGER graph_mission_read_fields AFTER INSERT OR DELETE OR UPDATE OF payload,id,workspace_id,project_id
 ON agentos.graph_nodes FOR EACH ROW EXECUTE FUNCTION agentos.refresh_mission_read_fields();
UPDATE agentos.missions SET graph_present=false;
CREATE INDEX missions_visible_updated ON agentos.missions(workspace_id,project_id,updated_at,id)
 WHERE graph_present;
CREATE INDEX graph_work_node_order ON agentos.graph_nodes(workspace_id,project_id,source_order)
 WHERE type IN ('Idea','Conversation','Mission');
ALTER TABLE agentos.graph_edges ADD COLUMN query_work boolean NOT NULL DEFAULT false;
ALTER TABLE agentos.graph_edges ADD COLUMN query_source_order bigint;
ALTER TABLE agentos.graph_edges ADD COLUMN query_target_order bigint;
CREATE FUNCTION agentos.populate_work_edge() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,agentos AS $$
BEGIN
 SELECT s.source_order,d.source_order,NEW.kind='asserted' AND s.project_id=NEW.project_id AND d.project_id=NEW.project_id AND (
   NEW.type IN ('supersedes','derived_from','proposes') AND s.type IN ('Idea','Conversation','Mission')
    AND d.type IN ('Idea','Conversation','Mission')
   OR NEW.type='produced' AND s.type='Mission' AND d.type='Event'
    AND (d.query_payload->>'kind'='workflow.transition' OR d.query_payload IS NULL))
 INTO NEW.query_source_order,NEW.query_target_order,NEW.query_work
 FROM agentos.graph_nodes s JOIN agentos.graph_nodes d ON d.workspace_id=s.workspace_id
 WHERE s.workspace_id=NEW.workspace_id AND s.id=NEW.src AND d.id=NEW.dst;
 NEW.query_work := coalesce(NEW.query_work,false);
 RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION agentos.populate_work_edge() FROM PUBLIC;
CREATE TRIGGER graph_work_edge BEFORE INSERT OR UPDATE ON agentos.graph_edges
 FOR EACH ROW EXECUTE FUNCTION agentos.populate_work_edge();
UPDATE agentos.graph_edges SET query_work=false;
CREATE INDEX graph_work_edge_order ON agentos.graph_edges(workspace_id,project_id,id) WHERE query_work;
CREATE FUNCTION agentos.refresh_work_edges() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,agentos AS $$
BEGIN
 UPDATE agentos.graph_edges SET query_work=false WHERE workspace_id=NEW.workspace_id
  AND (src=NEW.id OR dst=NEW.id);
 RETURN NULL;
END $$;
REVOKE ALL ON FUNCTION agentos.refresh_work_edges() FROM PUBLIC;
CREATE TRIGGER graph_refresh_work_edges AFTER UPDATE OF type,payload ON agentos.graph_nodes
 FOR EACH ROW EXECUTE FUNCTION agentos.refresh_work_edges();
"""
DIGEST = hashlib.sha256(DDL.encode()).hexdigest()


def install(conn, runtime_role):
    conn.execute(DDL)
    conn.execute('ANALYZE agentos.graph_nodes,agentos.graph_edges,agentos.missions')
    conn.execute('INSERT INTO agentos.schema_versions VALUES(29,%s)', (DIGEST,))
