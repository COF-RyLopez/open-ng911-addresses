"""
Address UID and NGUID (ADR 0002).

Every real-world address gets one Address UID: derived from the Source agency's own ID where it has one,
otherwise minted the first time we see the address (from the Overture GERS ID it carried then) and carried
forward by the lineage ledger when Overture re-issues the ID. NGUIDs are built from the Address UID, never
from a GERS ID, which changes whenever any attribute or location changes.

The UIDs are UUIDv5s, so a rebuild of the same inputs gives the same UIDs:

    agency_uid('us-vt-e911', '123456')      -> uuid5(NS, 'record:us-vt-e911:123456')
    minted_uid('<gers id>')                  -> uuid5(NS, 'gers:<gers id>')   (first sighting only)

NGUID (NENA-STA-006.3):  urn:emergency:uid:gis:<layer>:<Address UID>:<agency domain>

The agency domain is the opted-in agency's own domain (ADR 0003, 0004). Until someone confirms from an address
on that domain, a package is built under a placeholder in the reserved `.invalid` TLD, so nothing we publish
can be mistaken for an agency's own identifier.
"""
import uuid

# Fixed namespace for this project's UUIDv5s. Changing it changes every Address UID and every NGUID.
NAMESPACE = uuid.UUID("6f1d7a3e-9b0c-5d2a-8e4f-0a6b1c2d3e4f")
PLACEHOLDER_TLD = "invalid"


def agency_uid(source_key, source_id):
    return str(uuid.uuid5(NAMESPACE, f"record:{source_key}:{source_id}"))


def minted_uid(gers_id):
    return str(uuid.uuid5(NAMESPACE, f"gers:{gers_id}"))


def placeholder_domain(package_key):
    """'us-vt-50007' -> 'us-vt-50007.unclaimed.invalid'"""
    return f"{package_key}.unclaimed.{PLACEHOLDER_TLD}"


def nguid(layer, address_uid, domain):
    return f"urn:emergency:uid:gis:{layer}:{address_uid}:{domain}"


def uuid5_sql(name):
    """uuid5(NAMESPACE, name) as plain SQL, so any DuckDB gives the same UIDs: the build, and a recipe run by another
    program (recipe.py). name: a SQL expression."""
    h = f"sha1(from_hex('{NAMESPACE.hex}') || encode({name}))"
    return f"_uuid5_text({h})"


def install(c):
    """The same functions as SQL macros, so a whole table gets its UIDs in one statement."""
    # SHA-1's first 128 bits with the version (5) and the variant bits (10xx) set, as RFC 9562 has it
    c.execute("""CREATE OR REPLACE MACRO _uuid5_text(h) AS
                     h[1:8] || '-' || h[9:12] || '-5' || h[14:16] || '-'
                     || substr('89ab89ab89ab89ab', strpos('0123456789abcdef', h[17]), 1) || h[18:20] || '-' || h[21:32]""")
    c.execute(f"""CREATE OR REPLACE MACRO agency_uid(source_key, source_id) AS
                     {uuid5_sql("'record:' || source_key || ':' || source_id")}""")
    c.execute(f"CREATE OR REPLACE MACRO minted_uid(gers_id) AS {uuid5_sql("'gers:' || gers_id")}")
    c.execute("""CREATE OR REPLACE MACRO build_nguid(layer, address_uid, domain) AS
                     'urn:emergency:uid:gis:' || layer || ':' || address_uid || ':' || domain""")
