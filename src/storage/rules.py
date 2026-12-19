from uuid import UUID

from psycopg.types.json import Jsonb
from pydantic import ValidationError

from contracts.models import REGISTRY, MessageWithContext, ProfileRef
from moderation.profile import LoadedProfile, Profile, UnknownProfile, digest


async def create_version(conn, tenant: str, integration: str, source_key: UUID, profile_id: str,
                         document: dict, *, author_ref: str, previous_id: UUID | None = None,
                         request_id: UUID | None = None, request_hash: str | None = None) -> ProfileRef:
    profile = Profile.model_validate(document)
    scope = (tenant, integration, source_key)
    # Concurrent drafts can share a parent, but must have different sequence numbers.
    async with conn.transaction():
        await conn.execute('SELECT pg_advisory_xact_lock(409921318, hashtext(%s))', (str(source_key),))
        cur = await conn.execute('''
            INSERT INTO pg_rule_versions(tenant_id,integration_id,source_key,profile_id,previous_id,author_ref,
                document,profile_digest,registry_digest,registry_version,request_id,request_hash,version_no)
            SELECT %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,coalesce(max(version_no),0)+1
            FROM pg_rule_versions WHERE tenant_id=%s AND integration_id=%s AND source_key=%s RETURNING id
        ''', (*scope, profile_id, previous_id, author_ref, Jsonb(profile.model_dump(mode='json')),
              digest(profile), REGISTRY.digest, REGISTRY.version, request_id, request_hash, *scope))
        return ProfileRef(source_key=source_key, version_id=(await cur.fetchone())['id'])


async def template_snapshot(conn, tenant, integration, template: LoadedProfile) -> UUID:
    key = (tenant, integration, template.id, REGISTRY.digest, template.digest)
    document = template.profile.model_dump(mode='json')
    lookup = '''SELECT id,document FROM pg_rule_versions WHERE tenant_id=%s AND integration_id=%s
                AND profile_id=%s AND registry_digest=%s AND profile_digest=%s AND source_key IS NULL'''
    row = await (await conn.execute(lookup, key)).fetchone()
    if row is None:
        await conn.execute('''
            INSERT INTO pg_rule_versions(tenant_id,integration_id,profile_id,registry_digest,profile_digest,
                                         registry_version,document) VALUES (%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT DO NOTHING
        ''', (*key, REGISTRY.version, Jsonb(document)))
        row = await (await conn.execute(lookup, key)).fetchone()
    if row is None or row['document'] != document:
        raise UnknownProfile(template.id)
    return row['id']


async def load_version(conn, tenant, integration, message: MessageWithContext, version_id: UUID) -> LoadedProfile:
    ref = message.profile_ref
    if ref and ref.version_id != version_id:
        raise UnknownProfile(message.profile_id)
    return await read_private(conn, tenant, integration, ref.source_key if ref else None, message.profile_id, version_id)


async def read_private(conn, tenant, integration, source_key, profile_id, version_id):
    cur = await conn.execute('''
        SELECT document,profile_digest FROM pg_rule_versions
        WHERE id=%s AND tenant_id=%s AND integration_id=%s AND profile_id=%s
          AND source_key IS NOT DISTINCT FROM %s AND registry_digest=ANY(%s)
    ''', (version_id, tenant, integration, profile_id, source_key, list(REGISTRY.compatible_digests)))
    row = await cur.fetchone()
    if not row:
        raise UnknownProfile(profile_id)
    try:
        profile = Profile.model_validate(row['document'])
    except ValidationError:
        raise UnknownProfile(profile_id) from None
    if digest(profile) != row['profile_digest']:
        raise UnknownProfile(profile_id)
    return LoadedProfile(profile_id, row['profile_digest'], profile)

async def version_request_id(conn, scope, version_id):
    row = await (
        await conn.execute(
            """
        SELECT request_id FROM pg_rule_versions
        WHERE tenant_id=%s AND integration_id=%s AND source_key=%s AND id=%s
    """,
            (*scope, version_id),
        )
    ).fetchone()
    return row["request_id"]

async def lock_request(conn, scope, request_id):
    await conn.execute("SELECT pg_advisory_xact_lock(409921318, hashtext(%s))", (str(scope[2]),))
    return await (
        await conn.execute(
            """
        SELECT id,request_hash,profile_digest FROM pg_rule_versions
        WHERE tenant_id=%s AND integration_id=%s AND source_key=%s AND request_id=%s
    """,
            (*scope, request_id),
        )
    ).fetchone()

async def list_versions(conn, scope, before_number):
    rows = await conn.execute(
        """
        SELECT id AS version_id,profile_id,version_no,previous_id,profile_digest,registry_digest,author_ref,created_at
        FROM pg_rule_versions WHERE tenant_id=%s AND integration_id=%s AND source_key=%s
          AND (%s::integer IS NULL OR version_no < %s) ORDER BY version_no DESC LIMIT 50
    """,
        (*scope, before_number, before_number),
    )
    return await rows.fetchall()
