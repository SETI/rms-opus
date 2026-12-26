"""Read what a schema holds beyond its tables, views and sequences, and every comment.

Every object of the schema is found catalog by catalog (`SCHEMA_OBJECTS`): each catalog
with a namespace column, and each that hangs off a relation, a type or the schema itself.
From that set the comparer reads:

- every comment (``pg_description``) and security label (``pg_seclabel``) on the schema or
  any object in it, columns and constraints among them, by the object's kind and identity
  as ``pg_identify_object`` writes them;
- every object that `benchmarks.pg_compare._catalog` does not compare field by field
  (`OBJECTS`): every type of the schema but the ones the server makes for a relation or as
  another type's array or multirange, enums and the import's own types among them; every
  materialized view, foreign table, function, procedure, aggregate, operator, operator
  class and family, conversion, text-search object, extension, cast, transform, default
  privilege and publication membership; and the indexes, constraints, triggers, rules and
  statistics objects of a relation that is not a table or view. Each is keyed by its kind
  and identity, with its definition where the catalog gives one cheaply, and its owner and
  privileges where it has them, so that an object on one side alone is a difference.

Identities and definitions have the schema's own qualification taken out
(`benchmarks.pg_compare._sql_text.unqualified`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from benchmarks.pg_compare._model import ObjectShape
from benchmarks.pg_compare._sql_text import unqualified

if TYPE_CHECKING:
    import psycopg

#: The relations of the schema compared field by field; with composite types', whose
#: type is read in their place; and the schema's tables.
_COMPARED_RELATIONS = "('r', 'p', 'v', 'S')"
_READ_AS_RELATIONS = "('r', 'p', 'v', 'S', 'c')"
_TABLES = "('r', 'p')"

#: Every object of the schema or of something in it, as ``(classid, objid)``: the schema
#: itself, and each catalog's objects that are in it or hang off one that is. Parameter
#: ``schema`` is the schema's oid.
SCHEMA_OBJECTS = """
schema_relations AS (
    SELECT oid FROM pg_class WHERE relnamespace = %(schema)s
), schema_types AS (
    SELECT oid FROM pg_type WHERE typnamespace = %(schema)s
), schema_objects (classid, objid) AS (
    SELECT 'pg_namespace'::regclass, %(schema)s::oid
    UNION ALL SELECT 'pg_class'::regclass, oid FROM schema_relations
    UNION ALL SELECT 'pg_type'::regclass, oid FROM schema_types
    UNION ALL SELECT 'pg_proc'::regclass, oid FROM pg_proc WHERE pronamespace = %(schema)s
    UNION ALL SELECT 'pg_constraint'::regclass, oid FROM pg_constraint
        WHERE connamespace = %(schema)s
    UNION ALL SELECT 'pg_collation'::regclass, oid FROM pg_collation
        WHERE collnamespace = %(schema)s
    UNION ALL SELECT 'pg_conversion'::regclass, oid FROM pg_conversion
        WHERE connamespace = %(schema)s
    UNION ALL SELECT 'pg_operator'::regclass, oid FROM pg_operator
        WHERE oprnamespace = %(schema)s
    UNION ALL SELECT 'pg_opclass'::regclass, oid FROM pg_opclass
        WHERE opcnamespace = %(schema)s
    UNION ALL SELECT 'pg_opfamily'::regclass, oid FROM pg_opfamily
        WHERE opfnamespace = %(schema)s
    UNION ALL SELECT 'pg_statistic_ext'::regclass, oid FROM pg_statistic_ext
        WHERE stxnamespace = %(schema)s OR stxrelid IN (SELECT oid FROM schema_relations)
    UNION ALL SELECT 'pg_ts_config'::regclass, oid FROM pg_ts_config
        WHERE cfgnamespace = %(schema)s
    UNION ALL SELECT 'pg_ts_dict'::regclass, oid FROM pg_ts_dict
        WHERE dictnamespace = %(schema)s
    UNION ALL SELECT 'pg_ts_parser'::regclass, oid FROM pg_ts_parser
        WHERE prsnamespace = %(schema)s
    UNION ALL SELECT 'pg_ts_template'::regclass, oid FROM pg_ts_template
        WHERE tmplnamespace = %(schema)s
    UNION ALL SELECT 'pg_extension'::regclass, oid FROM pg_extension
        WHERE extnamespace = %(schema)s
    UNION ALL SELECT 'pg_trigger'::regclass, oid FROM pg_trigger
        WHERE tgrelid IN (SELECT oid FROM schema_relations) AND NOT tgisinternal
    UNION ALL SELECT 'pg_rewrite'::regclass, oid FROM pg_rewrite
        WHERE ev_class IN (SELECT oid FROM schema_relations)
    UNION ALL SELECT 'pg_policy'::regclass, oid FROM pg_policy
        WHERE polrelid IN (SELECT oid FROM schema_relations)
    UNION ALL SELECT 'pg_default_acl'::regclass, oid FROM pg_default_acl
        WHERE defaclnamespace = %(schema)s
    UNION ALL SELECT 'pg_cast'::regclass, oid FROM pg_cast
        WHERE castsource IN (SELECT oid FROM schema_types)
        OR casttarget IN (SELECT oid FROM schema_types)
        OR castfunc IN (SELECT oid FROM pg_proc WHERE pronamespace = %(schema)s)
    UNION ALL SELECT 'pg_transform'::regclass, oid FROM pg_transform
        WHERE trftype IN (SELECT oid FROM schema_types)
    UNION ALL SELECT 'pg_publication_namespace'::regclass, oid FROM pg_publication_namespace
        WHERE pnnspid = %(schema)s
    UNION ALL SELECT 'pg_publication_rel'::regclass, oid FROM pg_publication_rel
        WHERE prrelid IN (SELECT oid FROM schema_relations)
)
"""

#: The definitions, owners and privileges of the objects compared here, by catalog: each
#: statement gives ``objid, definition, owner, privileges`` for the objects of its catalog
#: that `benchmarks.pg_compare._catalog` does not compare, every other object of the
#: catalog left out by its condition. ``{objects}`` is the object ids `SCHEMA_OBJECTS`
#: found in the catalog.
_DEFINITIONS = {
    'pg_class': (
        'SELECT c.oid, CASE '  # nosec B608 - fixed text
        "WHEN c.relkind = 'm' THEN pg_get_viewdef(c.oid) "
        "|| CASE WHEN c.relispopulated THEN '' ELSE ' WITH NO DATA' END "
        "WHEN c.relkind IN ('i', 'I') THEN pg_get_indexdef(c.oid) "
        "WHEN c.relkind = 'f' THEN '(' || coalesce((SELECT string_agg(quote_ident(a.attname) "
        "|| ' ' || format_type(a.atttypid, a.atttypmod) "
        "|| coalesce(' DEFAULT ' || pg_get_expr(d.adbin, d.adrelid), ''), ', ' ORDER BY a.attnum) "
        'FROM pg_attribute a LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum '
        'WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped), '
        "'') || ') SERVER ' || (SELECT s.srvname FROM pg_foreign_table ft "
        'JOIN pg_foreign_server s ON s.oid = ft.ftserver WHERE ft.ftrelid = c.oid) '
        "|| coalesce(' OPTIONS ' || (SELECT ft.ftoptions::text FROM pg_foreign_table ft "
        "WHERE ft.ftrelid = c.oid), '') "
        "ELSE 'relation kind ' || c.relkind::text END, "
        "pg_get_userbyid(c.relowner), coalesce(c.relacl, acldefault('r', c.relowner))::text[] "
        'FROM pg_class c WHERE c.oid IN ({objects}) '
        f'AND c.relkind NOT IN {_READ_AS_RELATIONS} '
        "AND NOT (c.relkind IN ('i', 'I') AND EXISTS (SELECT 1 FROM pg_index i "
        f'JOIN pg_class t ON t.oid = i.indrelid WHERE i.indexrelid = c.oid '
        f'AND t.relkind IN {_TABLES}))'
    ),
    'pg_type': (
        'SELECT t.oid, CASE t.typtype '
        "WHEN 'e' THEN 'enum' "
        "WHEN 'd' THEN 'domain over ' || format_type(t.typbasetype, t.typtypmod) "
        "|| coalesce(' COLLATE ' || (SELECT quote_ident(co.collname) FROM pg_collation co "
        "WHERE co.oid = t.typcollation), '') "
        "|| CASE WHEN t.typnotnull THEN ' NOT NULL' ELSE '' END "
        "|| coalesce(' DEFAULT ' || t.typdefault, '') "
        "|| coalesce((SELECT string_agg(' CONSTRAINT ' || quote_ident(con.conname) || ' ' "
        "|| pg_get_constraintdef(con.oid) || CASE WHEN con.convalidated THEN '' "
        "ELSE ' (not validated)' END, '' ORDER BY con.conname) "
        "FROM pg_constraint con WHERE con.contypid = t.oid), '') "
        "WHEN 'c' THEN 'composite (' || coalesce((SELECT string_agg(quote_ident(a.attname) "
        "|| ' ' || format_type(a.atttypid, a.atttypmod), ', ' ORDER BY a.attnum) "
        'FROM pg_attribute a WHERE a.attrelid = t.typrelid AND a.attnum > 0 '
        "AND NOT a.attisdropped), '') || ')' "
        "WHEN 'r' THEN 'range of ' || format_type(r.rngsubtype, NULL) "
        "|| ' multirange ' || format_type(r.rngmultitypid, NULL) "
        "|| coalesce(' COLLATE ' || (SELECT quote_ident(co.collname) FROM pg_collation co "
        "WHERE co.oid = r.rngcollation), '') "
        "|| ' operator class ' || (SELECT opc.opcname FROM pg_opclass opc "
        "WHERE opc.oid = r.rngsubopc) || ' canonical ' || r.rngcanonical::text "
        "|| ' subtype_diff ' || r.rngsubdiff::text "
        "ELSE 'type ' || t.typtype::text || ' input ' || t.typinput::text || ' output ' "
        "|| t.typoutput::text || ' length ' || t.typlen::text END, "
        "pg_get_userbyid(t.typowner), coalesce(t.typacl, acldefault('T', t.typowner))::text[] "
        'FROM pg_type t LEFT JOIN pg_range r ON r.rngtypid = t.oid '
        'WHERE t.oid IN ({objects}) '
        "AND NOT (t.typrelid <> 0 AND (SELECT relkind FROM pg_class WHERE oid = t.typrelid) <> 'c') "
        'AND NOT (t.typelem <> 0 AND EXISTS (SELECT 1 FROM pg_type e '
        'WHERE e.oid = t.typelem AND e.typarray = t.oid)) '
        "AND t.typtype <> 'm'"
    ),
    'pg_proc': (
        "SELECT p.oid, CASE WHEN p.prokind = 'a' THEN 'aggregate kind ' || a.aggkind::text "
        "|| ' transition ' || a.aggtransfn::text || ' state ' || format_type(a.aggtranstype, NULL) "
        "|| ' final ' || a.aggfinalfn::text || ' combine ' || a.aggcombinefn::text "
        "|| ' initial ' || coalesce(a.agginitval, '') ELSE pg_get_functiondef(p.oid) END, "
        "pg_get_userbyid(p.proowner), coalesce(p.proacl, acldefault('f', p.proowner))::text[] "
        'FROM pg_proc p LEFT JOIN pg_aggregate a ON a.aggfnoid = p.oid '
        'WHERE p.oid IN ({objects})'
    ),
    'pg_constraint': (
        'SELECT con.oid, pg_get_constraintdef(con.oid), NULL, NULL FROM pg_constraint con '  # nosec B608 - fixed text
        'WHERE con.oid IN ({objects}) AND con.contypid = 0 AND NOT EXISTS '
        f'(SELECT 1 FROM pg_class t WHERE t.oid = con.conrelid AND t.relkind IN {_TABLES})'
    ),
    'pg_conversion': (
        "SELECT c.oid, pg_encoding_to_char(c.conforencoding) || ' to ' "
        "|| pg_encoding_to_char(c.contoencoding) || ' by ' || c.conproc::text "
        "|| CASE WHEN c.condefault THEN ' default' ELSE '' END, "
        'pg_get_userbyid(c.conowner), NULL FROM pg_conversion c WHERE c.oid IN ({objects})'
    ),
    'pg_operator': (
        "SELECT o.oid, 'procedure ' || o.oprcode::text || ' restrict ' || o.oprrest::text "
        "|| ' join ' || o.oprjoin::text || ' commutator ' || o.oprcom::regoperator::text "
        "|| ' negator ' || o.oprnegate::regoperator::text || ' hashes ' || o.oprcanhash::text "
        "|| ' merges ' || o.oprcanmerge::text, pg_get_userbyid(o.oprowner), NULL "
        'FROM pg_operator o WHERE o.oid IN ({objects})'
    ),
    'pg_opclass': (
        "SELECT c.oid, 'for type ' || format_type(c.opcintype, NULL) || ' family ' "
        '|| (SELECT quote_ident(f.opfname) FROM pg_opfamily f WHERE f.oid = c.opcfamily) '
        "|| CASE WHEN c.opcdefault THEN ' default' ELSE '' END "
        "|| coalesce(' storage ' || format_type(nullif(c.opckeytype, 0), NULL), ''), "
        'pg_get_userbyid(c.opcowner), NULL FROM pg_opclass c WHERE c.oid IN ({objects})'
    ),
    'pg_opfamily': (
        "SELECT f.oid, 'operators ' || coalesce((SELECT string_agg(o.amopstrategy::text || ' ' "
        "|| o.amopopr::regoperator::text, ', ' ORDER BY o.amopstrategy, o.amopopr::regoperator::text) "
        "FROM pg_amop o WHERE o.amopfamily = f.oid), '') || ' functions ' "
        "|| coalesce((SELECT string_agg(p.amprocnum::text || ' ' || p.amproc::regprocedure::text, ', ' "
        'ORDER BY p.amprocnum, p.amproc::regprocedure::text) FROM pg_amproc p '
        "WHERE p.amprocfamily = f.oid), ''), pg_get_userbyid(f.opfowner), NULL "
        'FROM pg_opfamily f WHERE f.oid IN ({objects})'
    ),
    'pg_statistic_ext': (
        'SELECT s.oid, pg_get_statisticsobjdef(s.oid), pg_get_userbyid(s.stxowner), NULL '  # nosec B608 - fixed text
        'FROM pg_statistic_ext s WHERE s.oid IN ({objects}) AND NOT EXISTS '
        '(SELECT 1 FROM pg_class t WHERE t.oid = s.stxrelid '
        f'AND t.relnamespace = %(schema)s AND t.relkind IN {_TABLES})'
    ),
    'pg_ts_config': (
        "SELECT c.oid, 'parser ' || (SELECT quote_ident(p.prsname) FROM pg_ts_parser p "
        "WHERE p.oid = c.cfgparser) || ' mappings ' "
        "|| coalesce((SELECT string_agg(m.maptokentype::text || ':' || m.mapseqno::text || ' ' "
        "|| m.mapdict::regdictionary::text, ', ' ORDER BY m.maptokentype, m.mapseqno) "
        "FROM pg_ts_config_map m WHERE m.mapcfg = c.oid), ''), "
        'pg_get_userbyid(c.cfgowner), NULL FROM pg_ts_config c WHERE c.oid IN ({objects})'
    ),
    'pg_ts_dict': (
        "SELECT d.oid, 'template ' || (SELECT quote_ident(t.tmplname) FROM pg_ts_template t "
        "WHERE t.oid = d.dicttemplate) || coalesce(' options ' || d.dictinitoption, ''), "
        'pg_get_userbyid(d.dictowner), NULL FROM pg_ts_dict d WHERE d.oid IN ({objects})'
    ),
    'pg_ts_parser': (
        "SELECT p.oid, concat_ws(' ', p.prsstart::text, p.prstoken::text, p.prsend::text, "
        'p.prsheadline::text, p.prslextype::text), NULL, NULL '
        'FROM pg_ts_parser p WHERE p.oid IN ({objects})'
    ),
    'pg_ts_template': (
        "SELECT t.oid, concat_ws(' ', t.tmplinit::text, t.tmpllexize::text), NULL, NULL "
        'FROM pg_ts_template t WHERE t.oid IN ({objects})'
    ),
    'pg_extension': (
        "SELECT e.oid, 'version ' || e.extversion, pg_get_userbyid(e.extowner), NULL "
        'FROM pg_extension e WHERE e.oid IN ({objects})'
    ),
    'pg_trigger': (
        "SELECT t.oid, pg_get_triggerdef(t.oid) || ' enabled ' || t.tgenabled::text, NULL, NULL "  # nosec B608 - fixed text
        'FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid '
        f'WHERE t.oid IN ({{objects}}) AND c.relkind NOT IN {_COMPARED_RELATIONS}'
    ),
    'pg_rewrite': (
        "SELECT r.oid, pg_get_ruledef(r.oid) || ' enabled ' || r.ev_enabled::text, NULL, NULL "  # nosec B608 - fixed text
        'FROM pg_rewrite r JOIN pg_class c ON c.oid = r.ev_class '
        f'WHERE r.oid IN ({{objects}}) AND c.relkind NOT IN {_COMPARED_RELATIONS} '
        "AND r.rulename <> '_RETURN'"
    ),
    'pg_default_acl': (
        'SELECT d.oid, d.defaclacl::text, NULL, NULL FROM pg_default_acl d '
        'WHERE d.oid IN ({objects})'
    ),
    'pg_cast': (
        "SELECT c.oid, 'function ' || coalesce(nullif(c.castfunc, 0)::regprocedure::text, '-') "
        "|| ' context ' || c.castcontext::text || ' method ' || c.castmethod::text, NULL, NULL "
        'FROM pg_cast c WHERE c.oid IN ({objects})'
    ),
    'pg_transform': (
        "SELECT t.oid, 'from ' || t.trffromsql::text || ' to ' || t.trftosql::text, NULL, NULL "
        'FROM pg_transform t WHERE t.oid IN ({objects})'
    ),
    'pg_publication_namespace': (
        "SELECT p.oid, '', NULL, NULL FROM pg_publication_namespace p WHERE p.oid IN ({objects})"
    ),
    'pg_publication_rel': (
        "SELECT p.oid, coalesce('WHERE ' || pg_get_expr(p.prqual, p.prrelid), '') "
        "|| coalesce(' COLUMNS ' || p.prattrs::text, '') "
        "|| CASE WHEN (to_jsonb(p) ->> 'prexcept')::boolean THEN ' EXCEPT' ELSE '' END, "
        'NULL, NULL FROM pg_publication_rel p WHERE p.oid IN ({objects})'
    ),
}

#: The publications that publish every table or every sequence, and so the schema's:
#: identity, then what they publish. A column a server does not have reads as NULL.
_ALL_TABLES_PUBLICATIONS = (
    "SELECT p.pubname, p.puballtables, to_jsonb(p) ->> 'puballsequences', p.pubinsert, "
    'p.pubupdate, p.pubdelete, p.pubtruncate, p.pubviaroot FROM pg_publication p '
    "WHERE p.puballtables OR coalesce((to_jsonb(p) ->> 'puballsequences')::boolean, false) "
    'ORDER BY p.pubname'
)

#: The comments on the schema and the objects in it.
_COMMENTS = (
    f'WITH {SCHEMA_OBJECTS} '  # nosec B608 - fixed text
    'SELECT o.type, o.identity, d.description FROM pg_description d '
    'JOIN schema_objects s ON s.classid = d.classoid AND s.objid = d.objoid '
    'CROSS JOIN LATERAL pg_identify_object(d.classoid, d.objoid, d.objsubid) AS o'
)

#: The security labels on the schema and the objects in it.
_SECURITY_LABELS = (
    f'WITH {SCHEMA_OBJECTS} '  # nosec B608 - fixed text
    'SELECT l.provider, o.type, o.identity, l.label FROM pg_seclabel l '
    'JOIN schema_objects s ON s.classid = l.classoid AND s.objid = l.objoid '
    'CROSS JOIN LATERAL pg_identify_object(l.classoid, l.objoid, l.objsubid) AS o'
)

#: The objects `SCHEMA_OBJECTS` finds, by catalog.
_FOUND = (
    f'WITH {SCHEMA_OBJECTS} '  # nosec B608 - fixed text
    'SELECT s.classid::regclass::text, s.objid, o.type, o.identity FROM schema_objects s '
    'CROSS JOIN LATERAL pg_identify_object(s.classid, s.objid, 0) AS o'
)

#: The catalogs whose objects `SCHEMA_OBJECTS` finds and `_DEFINITIONS` does not read:
#: compared field by field by `benchmarks.pg_compare._catalog`.
COMPARED_ELSEWHERE = ('pg_namespace', 'pg_collation', 'pg_policy')


@dataclass(frozen=True)
class SchemaObjects:
    """What `read_objects` read.

    Attributes:
        comments: Every comment, by the object's kind and identity.
        security_labels: Every security label, by provider, kind and identity.
        objects: Every object not compared field by field, by kind and identity.
    """

    comments: dict[str, str] = field(default_factory=dict)
    security_labels: dict[str, str] = field(default_factory=dict)
    objects: dict[str, ObjectShape] = field(default_factory=dict)


def _key(kind: Any, identity: Any, *, schema: str, quoted: str) -> str:
    """Write an object's key: its kind and identity, the schema's own name taken out.

    The schema itself, the one object of its kind `SCHEMA_OBJECTS` finds, is ``schema``.
    The two kinds whose identity names the schema other than as a qualifier name it as
    ``the schema``: a default privilege's (``for role r in schema s on tables``) and a
    publication's of the schema (``s in publication p``).
    """
    if kind == 'schema':
        return 'schema'
    text = unqualified(str(identity), quoted)
    if kind == 'default acl':
        text = text.replace(f' in schema {quoted} ', ' in the schema ')
    elif kind == 'publication namespace':
        for name in (schema, quoted):
            text = text.replace(f'{name} in publication ', 'the schema in publication ', 1)
    return f'{kind} {text}'


def _execute(
    connection: psycopg.Connection[Any], statement: str, oid: int
) -> list[tuple[Any, ...]]:
    """Run a statement, giving it the schema's oid where it asks for it."""
    parameters = {'schema': oid} if '%(schema)s' in statement else None
    return list(connection.execute(statement, parameters).fetchall())


def read_objects(
    connection: psycopg.Connection[Any], oid: int, *, schema: str, quoted: str
) -> SchemaObjects:
    """Read the comments, security labels, and objects not compared field by field.

    Parameters:
        connection: A connection to the database holding the schema.
        oid: The schema's oid.
        schema: The schema's name.
        quoted: The schema's name as ``quote_ident`` writes it.

    Returns:
        What was read.
    """
    found: dict[str, list[tuple[int, str]]] = {}
    for catalog, objid, kind, identity in _execute(connection, _FOUND, oid):
        found.setdefault(str(catalog), []).append(
            (int(objid), _key(kind, identity, schema=schema, quoted=quoted))
        )
    objects = {}
    for catalog, statement in _DEFINITIONS.items():
        if catalog not in found:
            continue
        keys = dict(found[catalog])
        listed = ', '.join(str(objid) for objid in keys)
        for objid, definition, owner, privileges in _execute(
            connection, statement.replace('{objects}', listed), oid
        ):
            facts: dict[str, Any] = {}
            if owner is not None:
                facts['owner'] = str(owner)
            if privileges is not None:
                facts['privileges'] = tuple(sorted(str(item) for item in privileges))
            objects[keys[int(objid)]] = ObjectShape(
                definition=unqualified(str(definition or ''), quoted), facts=facts
            )
    for name, *publishes in _execute(connection, _ALL_TABLES_PUBLICATIONS, oid):
        objects[f'publication {name} for all tables or sequences'] = ObjectShape(
            definition=' '.join(str(item) for item in publishes)
        )
    return SchemaObjects(
        comments={
            _key(kind, identity, schema=schema, quoted=quoted): str(text)
            for kind, identity, text in _execute(connection, _COMMENTS, oid)
        },
        security_labels={
            f'{provider} {_key(kind, identity, schema=schema, quoted=quoted)}': str(label)
            for provider, kind, identity, label in _execute(connection, _SECURITY_LABELS, oid)
        },
        objects=objects,
    )
