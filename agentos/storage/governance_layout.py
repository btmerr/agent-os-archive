"""Portable catalog commitment for the explicitly installed identity schema."""

from agentos.ids import content_digest


def signature(conn, tables):
    return content_digest(describe(conn, tables))


def describe(conn, tables):
    from psycopg.rows import tuple_row
    with conn.cursor(row_factory=tuple_row) as cursor:
        prior = cursor.execute("SELECT current_setting('search_path')").fetchone()[0]
        cursor.execute("SELECT set_config('search_path','pg_catalog',true)")
        try:
            metadata = {}
            metadata['tables'] = cursor.execute(
                "SELECT c.relname,c.relrowsecurity,c.relforcerowsecurity,pg_get_userbyid(c.relowner) "
                "FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                "WHERE n.nspname='agentos' AND c.relname=ANY(%s) ORDER BY c.relname", (list(tables),)).fetchall()
            metadata['privileges'] = cursor.execute(
                "SELECT c.relname,pg_get_userbyid(a.grantor),"
                "CASE WHEN a.grantee=0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END,"
                "a.privilege_type,a.is_grantable FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                "CROSS JOIN LATERAL aclexplode(coalesce(c.relacl,acldefault('r',c.relowner))) a "
                "WHERE n.nspname='agentos' AND c.relname=ANY(%s) ORDER BY 1,2,3,4,5", (list(tables),)).fetchall()
            metadata['columns'] = cursor.execute(
                "SELECT c.relname,a.attname,format_type(a.atttypid,a.atttypmod),a.attnotnull,"
                "coalesce(pg_get_expr(d.adbin,d.adrelid),'') FROM pg_attribute a "
                "JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace "
                "LEFT JOIN pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum "
                "WHERE n.nspname='agentos' AND c.relname=ANY(%s) AND a.attnum>0 AND NOT a.attisdropped "
                "ORDER BY c.relname,a.attnum", (list(tables),)).fetchall()
            metadata['column_privileges'] = cursor.execute(
                "SELECT c.relname,col.attname,pg_get_userbyid(a.grantor),"
                "CASE WHEN a.grantee=0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END,"
                "a.privilege_type,a.is_grantable FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                "JOIN pg_attribute col ON col.attrelid=c.oid CROSS JOIN LATERAL aclexplode(col.attacl) a "
                "WHERE n.nspname='agentos' AND c.relname=ANY(%s) AND col.attnum>0 AND NOT col.attisdropped "
                "ORDER BY 1,2,3,4,5,6", (list(tables),)).fetchall()
            metadata['constraints'] = cursor.execute(
                "SELECT c.relname,k.conname,pg_get_constraintdef(k.oid) FROM pg_constraint k "
                "JOIN pg_class c ON c.oid=k.conrelid JOIN pg_namespace n ON n.oid=c.relnamespace "
                "WHERE n.nspname='agentos' AND (c.relname=ANY(%s) OR k.conname IN "
                "('catalog_journal_scope','governance_machine_person','governance_person_binding')) "
                "ORDER BY c.relname,k.conname", (list(tables),)).fetchall()
            metadata['triggers'] = cursor.execute(
                "SELECT c.relname,t.tgname,t.tgenabled,pg_get_triggerdef(t.oid),pg_get_functiondef(p.oid) "
                "FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace "
                "JOIN pg_proc p ON p.oid=t.tgfoid WHERE n.nspname='agentos' AND NOT t.tgisinternal "
                "AND (c.relname=ANY(%s) OR t.tgname='governance_principal_person') "
                "ORDER BY c.relname,t.tgname", (list(tables),)).fetchall()
            metadata['policies'] = cursor.execute(
                "SELECT tablename,policyname,permissive,roles::text,cmd,qual,with_check FROM pg_policies "
                "WHERE schemaname='agentos' AND tablename=ANY(%s) ORDER BY tablename,policyname",
                (list(tables),)).fetchall()
            metadata['access_guard'] = cursor.execute(
                "SELECT pg_get_functiondef('agentos.require_access(uuid,boolean)'::regprocedure)").fetchone()[0]
            metadata['function_authority'] = cursor.execute(
                "SELECT p.oid::regprocedure::text,pg_get_userbyid(p.proowner),pg_get_userbyid(a.grantor),"
                "CASE WHEN a.grantee=0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END,"
                "a.privilege_type,a.is_grantable FROM pg_proc p "
                "CROSS JOIN LATERAL aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a "
                "WHERE p.oid='agentos.require_access(uuid,boolean)'::regprocedure OR p.oid IN "
                "(SELECT t.tgfoid FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid "
                "JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='agentos' AND NOT t.tgisinternal "
                "AND (c.relname=ANY(%s) OR t.tgname='governance_principal_person')) ORDER BY 1,2,3,4,5,6",
                (list(tables),)).fetchall()
            metadata['schema_authority'] = cursor.execute(
                "SELECT pg_get_userbyid(n.nspowner),pg_get_userbyid(a.grantor),"
                "CASE WHEN a.grantee=0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END,"
                "a.privilege_type,a.is_grantable FROM pg_namespace n "
                "CROSS JOIN LATERAL aclexplode(coalesce(n.nspacl,acldefault('n',n.nspowner))) a "
                "WHERE n.nspname='agentos' ORDER BY 1,2,3,4,5").fetchall()
            if 'auth_owner_setup' in tables:
                metadata['authentication_roles'] = cursor.execute(
                    "SELECT DISTINCT r.rolname,r.rolsuper,r.rolinherit,r.rolcreaterole,r.rolcreatedb,"
                    "r.rolcanlogin,r.rolreplication,r.rolbypassrls,r.rolconnlimit,"
                    "coalesce(parent.rolname,''),coalesce(m.admin_option,false),coalesce(m.inherit_option,false),coalesce(m.set_option,false) "
                    "FROM pg_policy p JOIN pg_roles r ON r.oid=ANY(p.polroles) "
                    "LEFT JOIN pg_auth_members m ON m.member=r.oid LEFT JOIN pg_roles parent ON parent.oid=m.roleid "
                    "WHERE p.polname='authentication_service' AND p.polrelid IN "
                    "(SELECT c.oid FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                    "WHERE n.nspname='agentos' AND c.relname=ANY(%s)) ORDER BY 1,10",(list(tables),)).fetchall()
                from .governance_owner_role import READ
                metadata['authentication_extra_authority'] = cursor.execute(
                    "SELECT DISTINCT r.rolname,EXISTS(SELECT 1 FROM pg_database d WHERE d.datname=current_database() AND d.datdba=r.oid),"
                    "EXISTS(SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                    "WHERE n.nspname='agentos' AND c.relkind IN ('r','p','v','m','f') AND NOT c.relname=ANY(%s) "
                    "AND (has_table_privilege(r.oid,c.oid,'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER') "
                    "OR has_any_column_privilege(r.oid,c.oid,'SELECT,INSERT,UPDATE,REFERENCES'))) "
                    "FROM pg_policy p JOIN pg_roles r ON r.oid=ANY(p.polroles) "
                    "WHERE p.polname='authentication_service' AND p.polrelid IN "
                    "(SELECT c.oid FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                    "WHERE n.nspname='agentos' AND c.relname=ANY(%s)) ORDER BY 1",(list(READ),list(tables))).fetchall()
            return metadata
        finally:
            cursor.execute("SELECT set_config('search_path',%s,true)", (prior,))
