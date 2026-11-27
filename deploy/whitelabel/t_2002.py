#!/usr/bin/env python3
# -*- coding: utf-8 -*-

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
import psycopg2
import psycopg2.pool
import traceback
import sys
import time
import json
import re
import os
from html import escape as xml_escape
from threading import BoundedSemaphore, Lock

try:
    from dotenv import load_dotenv
    env_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env')
    if os.path.exists(env_file):
        load_dotenv(env_file)
    else:
        load_dotenv()
except Exception:
    pass

try:
    import redis
except Exception:
    redis = None

DB_CONFIG = {
    "host": os.getenv("FS_DB_HOST", "127.0.0.1"),
    "port": int(os.getenv("FS_DB_PORT", "5432")),
    "database": os.getenv("FS_DB_NAME", "freeswitch"),
    "user": os.getenv("FS_DB_USER", "freeswitch"),
    "password": os.getenv("FS_DB_PASSWORD"),
}

DIALPLAN_TABLE = "dialplan_xml"
DID_ROUTES_TABLE = "did_routes"

# Database safety and cache settings (tuned for low-latency xml_curl lookups)
EXT_CACHE_TTL_SECONDS = 600
DID_CACHE_TTL_SECONDS = 600
XML_CACHE_TTL_SECONDS = 150
DEFAULT_CACHE_MAX_SIZE = 10000
# Static admin token for /admin/cache/flush requests.
# Change this value and restart service when rotating the token.
CACHE_FLUSH_TOKEN = os.getenv("CACHE_FLUSH_TOKEN", "")

# Redis gate for customer service blocking by customer_id presence.
REDIS_ENABLED = os.getenv("REDIS_ENABLED", "true").strip().lower() in ("1", "true", "yes", "on")
REDIS_HOST = os.getenv("LOOKUP_REDIS_HOST", "127.0.0.1")
REDIS_PORT = int(os.getenv("LOOKUP_REDIS_PORT", "6379"))
REDIS_DB = int(os.getenv("LOOKUP_REDIS_DB", "2"))
REDIS_PASSWORD = os.getenv("LOOKUP_REDIS_PASSWORD", "")
REDIS_SOCKET_TIMEOUT = float(os.getenv("REDIS_SOCKET_TIMEOUT", "0.2"))
REDIS_SOCKET_CONNECT_TIMEOUT = float(os.getenv("REDIS_SOCKET_CONNECT_TIMEOUT", "0.2"))

# Customer IDs over the rate limit are stored in this Redis SET.
OVERLIMIT_CUSTOMERS_SET_KEY = os.getenv("OVERLIMIT_CUSTOMERS_SET_KEY", "blacklist:customers:overlimit")

# If true and Redis fails, block calls to avoid revenue leakage. Default false (fail-open).
BLOCK_ON_REDIS_ERROR = os.getenv("BLOCK_ON_REDIS_ERROR", "false").strip().lower() in ("1", "true", "yes", "on")

# Routing DB for outbound lookups
ROUTING_DB_CONFIG = {
    "host": os.getenv("ROUTING_DB_HOST", "127.0.0.1"),
    "port": int(os.getenv("ROUTING_DB_PORT", "5432")),
    "database": os.getenv("ROUTING_DB_NAME", "subtest"),
    "user": os.getenv("ROUTING_DB_USER", "subadmin"),
    "password": os.getenv("ROUTING_DB_PASSWORD"),
}

# Wait briefly for a free connection instead of failing immediately during a
# burst of concurrent XML-curl requests. Keep this below FreeSWITCH's XML-curl
# request timeout so a busy pool cannot stall call setup indefinitely.
DB_POOL_WAIT_SECONDS = max(0.0, float(os.getenv("DB_POOL_WAIT_SECONDS", "2")))


KM1_INTERNAL_IP = os.getenv("KM1_INTERNAL_IP", "10.30.0.61:5070")
FS_RECORDING_PATH = os.getenv("FS_RECORDING_PATH", "/mnt/freeswitch-recordings/recordings").rstrip("/")


NOT_FOUND_XML = """<?xml version="1.0" encoding="UTF-8"?>
<document type="freeswitch/xml">
  <section name="result"><result status="not found"/></section>
</document>
"""

_CACHE_MISS = object()

class TTLCache:
    def __init__(self, ttl_seconds: int, max_size: int = DEFAULT_CACHE_MAX_SIZE):
        self.ttl_seconds = ttl_seconds
        self.max_size = max_size
        self._data = {}
        self._lock = Lock()

    def get(self, key):
        now = time.time()
        with self._lock:
            item = self._data.get(key)
            if not item:
                return _CACHE_MISS

            value, expires_at = item
            if expires_at < now:
                self._data.pop(key, None)
                return _CACHE_MISS

            return value

    def set(self, key, value):
        now = time.time()
        expires_at = now + self.ttl_seconds
        with self._lock:
            if len(self._data) >= self.max_size:
                # Remove expired entries first; if still full, drop one oldest-ish entry.
                expired_keys = [k for k, (_, exp) in self._data.items() if exp < now]
                for k in expired_keys:
                    self._data.pop(k, None)
                if len(self._data) >= self.max_size:
                    first_key = next(iter(self._data), None)
                    if first_key is not None:
                        self._data.pop(first_key, None)

            self._data[key] = (value, expires_at)

    def clear(self):
        with self._lock:
            count = len(self._data)
            self._data.clear()
            return count

    def delete(self, key):
        with self._lock:
            return self._data.pop(key, None) is not None

    def delete_matching(self, predicate):
        with self._lock:
            keys = [k for k in self._data.keys() if predicate(k)]
            for k in keys:
                self._data.pop(k, None)
            return len(keys)

    def count(self):
        now = time.time()
        with self._lock:
            expired_keys = [k for k, (_, exp) in self._data.items() if exp < now]
            for k in expired_keys:
                self._data.pop(k, None)
            return len(self._data)

    def items(self):
        now = time.time()
        with self._lock:
            expired_keys = [k for k, (_, exp) in self._data.items() if exp < now]
            for k in expired_keys:
                self._data.pop(k, None)

            result = []
            for key, (value, expires_at) in self._data.items():
                if isinstance(value, dict):
                    value_data = value
                elif isinstance(value, str):
                    value_data = value[:200]
                else:
                    value_data = value

                result.append({
                    "key": key,
                    "value": value_data,
                    "expires_in": round(expires_at - now, 3),
                })

            result.sort(key=lambda item: str(item["key"]))
            return result


# Cache frequently repeated lookups from xml_curl traffic.
DID_TARGET_CACHE = TTLCache(DID_CACHE_TTL_SECONDS)
EXTENSION_CACHE = TTLCache(EXT_CACHE_TTL_SECONDS)
XML_CACHE = TTLCache(XML_CACHE_TTL_SECONDS)
OUTBOUND_ENDPOINT_CACHE = TTLCache(300)  # 5 min cache


def _build_customer_xml_pattern(customer_code: str):
    # Match ids such as ivr1_1001, ivr2_1001, ring1_1001, ext1_1001 and nested keys like __1, __2
    return re.compile(rf"^[A-Za-z]+\d*_{re.escape(customer_code)}(?:__.*)?$")


def _extract_customer_code(customer_code: str | None = None, extension_number: str | None = None):
    """Extract customer code in new format: 1 letter + 4 digits (e.g., U0004, C0006)."""
    customer = (customer_code or "").strip()
    extension = (extension_number or "").strip()

    if customer:
        # Validate new format: 1 letter + 4 digits (e.g., U0004, C0006)
        if len(customer) != 5 or not customer[0].isalpha() or not customer[1:].isdigit():
            return None
        return customer

    if extension:
        # Extensions now in format: letter + 6 digits (e.g., U000401, C000602)
        # Extract first 5 chars as customer code
        if len(extension) < 7 or not extension[0].isalpha() or not extension[1:].isdigit():
            return None
        return extension[:5]

    return None


def is_probable_did_number(destination: str | None) -> bool:
    """Allow DID lookup only for numeric public numbers (not ivr/ext/ring dialplan ids)."""
    if not destination:
        return False

    did = destination.strip()
    if did.startswith("+"):
        did = did[1:]

    return did.isdigit() and 10 <= len(did) <= 15


def flush_did_cache(did: str | None = None):
    did_key = (did or "").strip()
    if not did_key:
        return {
            "ok": False,
            "error": "missing did",
        }

    linked_key = None
    cached_value = DID_TARGET_CACHE.get(did_key)
    if cached_value is not _CACHE_MISS and isinstance(cached_value, dict):
        linked_key = str(cached_value.get("target_key") or "").strip() or None

    cleared_did = 1 if DID_TARGET_CACHE.delete(did_key) else 0
    cleared_linked = 0
    if linked_key and linked_key != did_key:
        cleared_linked = 1 if DID_TARGET_CACHE.delete(linked_key) else 0

    return {
        "ok": True,
        "api": "did",
        "did": did_key,
        "cleared": {
            "did": cleared_did + cleared_linked,
            "extension": 0,
            "xml": 0,
        },
        "linked_did_key": linked_key,
    }


def flush_customer_caches(customer_code: str | None = None, extension_number: str | None = None):
    customer = _extract_customer_code(customer_code=customer_code, extension_number=extension_number)
    if not customer:
        return {
            "ok": False,
            "error": "provide customer=letter+4digits (e.g. U0004) or extension (e.g. U000401)",
        }

    xml_pattern = _build_customer_xml_pattern(customer)
    cleared_xml = XML_CACHE.delete_matching(lambda k: bool(xml_pattern.match(str(k))))
    cleared_extension = EXTENSION_CACHE.delete_matching(
        lambda k: str(k).startswith(customer)
    )

    return {
        "ok": True,
        "api": "customer",
        "customer": customer,
        "cleared": {
            "did": 0,
            "extension": cleared_extension,
            "xml": cleared_xml,
        },
    }


def build_cache_stats(limit: int = 50, customer_code: str | None = None):
    return {
        "ok": True,
        "counts": {
            "did": DID_TARGET_CACHE.count(),
            "extension": EXTENSION_CACHE.count(),
            "xml": XML_CACHE.count(),
            "carrier": OUTBOUND_ENDPOINT_CACHE.count(),
        },
        "total": DID_TARGET_CACHE.count() + EXTENSION_CACHE.count() + XML_CACHE.count() + OUTBOUND_ENDPOINT_CACHE.count(),
        "data": {
            "did": DID_TARGET_CACHE.items(),
            "extension": EXTENSION_CACHE.items(),
            "xml": XML_CACHE.items(),
            "carrier": OUTBOUND_ENDPOINT_CACHE.items(),
        },
    }

def build_original_caller_id_capture_xml() -> str:
    return """
          <action application="set" data="original_caller_number=${caller_id_number}"/>
          <action application="set" data="original_caller_name=${caller_id_name}"/>
          <action application="export" data="original_caller_number=${caller_id_number}"/>
          <action application="export" data="original_caller_name=${caller_id_name}"/>
""".strip()


def build_did_entry_xml(did: str, target_key: str, customer_id: str | None = None) -> str:
    if not is_probable_did_number(did) or not re.fullmatch(r'[A-Za-z0-9_]+', str(target_key or '')):
        raise ValueError('invalid DID route XML operand')
    did = xml_escape(did, quote=True)
    target_key = xml_escape(target_key, quote=True)
    original_caller_id_xml = build_original_caller_id_capture_xml()
    if customer_id and not re.fullmatch(r'[A-Za-z][0-9]{4,}', str(customer_id)):
        raise ValueError('invalid DID customer identity')
    billing_xml = f'''<action application="export" data="billing_session_id=${{uuid}}"/>
          <action application="export" data="billing_customer_id={xml_escape(customer_id, quote=True)}"/>
          <action application="export" data="billing_direction=INBOUND"/>''' if customer_id else ''

    return f"""<?xml version="1.0" encoding="UTF-8"?>
<document type="freeswitch/xml">
  <section name="dialplan">
    <context name="public">
      <extension name="did_{did}_entry">
        <condition field="destination_number" expression="^{did}$">

          <action application="set" data="continue_on_fail=true"/>
          <action application="set" data="hangup_after_bridge=true"/>
          <action application="set" data="call_timeout=20"/>
          <action application="set" data="ignore_early_media=true"/>

          {billing_xml}

          <action application="set" data="inbound_did={did}"/>
          <action application="export" data="inbound_did={did}"/>

          <action application="set" data="route_key={target_key}"/>
          <action application="export" data="route_key={target_key}"/>

          {original_caller_id_xml}

          <action application="transfer" data="{target_key} XML public"/>
        </condition>
      </extension>
    </context>
  </section>
</document>
"""


def build_customer_blocked_xml(did: str, reason: str = "SERVICE_UNAVAILABLE") -> str:
    if not is_probable_did_number(did) or not re.fullmatch(r'[A-Z_]+', reason):
        raise ValueError('invalid blocked DID XML operand')
    did = xml_escape(did, quote=True)
    reason = xml_escape(reason, quote=True)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<document type="freeswitch/xml">
  <section name="dialplan">
    <context name="public">
      <extension name="did_{did}_blocked">
        <condition field="destination_number" expression="^{did}$">
          <action application="hangup" data="{reason}"/>
        </condition>
      </extension>
    </context>
  </section>
</document>
"""


class RedisState:
    client = None
    init_done = False

    @classmethod
    def get_client(cls):
        if not REDIS_ENABLED or redis is None:
            return None

        if cls.init_done:
            return cls.client

        cls.init_done = True
        try:
            cls.client = redis.Redis(
                host=REDIS_HOST,
                port=REDIS_PORT,
                db=REDIS_DB,
                password=REDIS_PASSWORD or None,
                decode_responses=True,
                socket_timeout=REDIS_SOCKET_TIMEOUT,
                socket_connect_timeout=REDIS_SOCKET_CONNECT_TIMEOUT,
            )
            cls.client.ping()
            print(f"[REDIS] Connected {REDIS_HOST}:{REDIS_PORT}/{REDIS_DB}")
        except Exception as e:
            cls.client = None
            print(f"[REDIS] Disabled due to connection error: {e}")

        return cls.client


def is_customer_blocked(customer_id: str | int | None):
    """
    Return tuple: (blocked: bool, reason: str)
        Rule:
            - if customer_id is present in Redis overlimit set => blocked
        Customer format: 1 letter + 4 digits (e.g., U0004, C0006)
    """
    cid = str(customer_id or "").strip()
    if not cid:
        # If mapping is broken, block only when explicitly configured.
        return (BLOCK_ON_REDIS_ERROR, "SERVICE_UNAVAILABLE")

    client = RedisState.get_client()
    if client is None:
        return (BLOCK_ON_REDIS_ERROR, "SERVICE_UNAVAILABLE")

    try:
        # Check Redis overlimit set with the provided customer_id
        # Expected format: letter + 4 digits (e.g., U0004, C0006)
        if OVERLIMIT_CUSTOMERS_SET_KEY and client.sismember(OVERLIMIT_CUSTOMERS_SET_KEY, cid):
            return (True, "INSUFFICIENT_BALANCE")

        return (False, "")
    except Exception as e:
        print(f"[REDIS] customer gate lookup error for {cid}: {e}")
        return (BLOCK_ON_REDIS_ERROR, "SERVICE_UNAVAILABLE")

class _BoundedDBPool:
    pool = None
    _slots = None
    _init_lock = Lock()
    _maxconn = 0
    _config = None

    @classmethod
    def init_pool(cls):
        if cls.pool is None:
            with cls._init_lock:
                if cls.pool is None:
                    pool = psycopg2.pool.ThreadedConnectionPool(
                        minconn=1, maxconn=cls._maxconn, **cls._config
                    )
                    cls._slots = BoundedSemaphore(cls._maxconn)
                    cls.pool = pool

    @classmethod
    def get_conn(cls):
        cls.init_pool()
        if not cls._slots.acquire(timeout=DB_POOL_WAIT_SECONDS):
            raise TimeoutError(f"{cls.__name__} connection pool busy for {DB_POOL_WAIT_SECONDS:g}s")
        try:
            return cls.pool.getconn()
        except Exception:
            cls._slots.release()
            raise

    @classmethod
    def put_conn(cls, conn):
        if conn is not None:
            try:
                cls.pool.putconn(conn)
            finally:
                cls._slots.release()


class DB(_BoundedDBPool):
    _maxconn = 6
    _config = DB_CONFIG
    _init_lock = Lock()

def db_get_did_route(did: str):
    cached = DID_TARGET_CACHE.get(did)
    if cached is not _CACHE_MISS:
        return cached

    conn = None
    try:
        conn = DB.get_conn()
        with conn.cursor() as cur:
            cur.execute(
                f'SELECT target_key, customer_id FROM "{DID_ROUTES_TABLE}" WHERE did = %s',
                (did,)
            )
            row = cur.fetchone()
            value = {
                "target_key": row[0],
                "customer_id": row[1],
            } if row else None
            DID_TARGET_CACHE.set(did, value)
            return value
    except Exception:
        traceback.print_exc()
        return None
    finally:
        DB.put_conn(conn)

# Separate pool for outbound lookup DB (subtest.extensions)
class RoutingDB(_BoundedDBPool):
    _maxconn = 4
    _config = ROUTING_DB_CONFIG
    _init_lock = Lock()

def db_get_extension_details(extension_number: str):
    cached = EXTENSION_CACHE.get(extension_number)
    if cached is not _CACHE_MISS:
        return cached

    conn = None
    try:
        conn = RoutingDB.get_conn()
        with conn.cursor() as cur:
            cur.execute(
                '''SELECT "extensionNumber", name, "outboundCallerIdNumber", "recordingEnabled"
                   FROM extensions
                   WHERE "extensionNumber" = %s
                   LIMIT 1''',
                (extension_number,)
            )
            row = cur.fetchone()
            if row:
                value = {
                    'extension_number': row[0],
                    'name': row[1],
                    'outbound_caller_id_number': row[2],
                    'recording_enabled': bool(row[3])
                }
                EXTENSION_CACHE.set(extension_number, value)
                return value

            EXTENSION_CACHE.set(extension_number, None)
            return None
    except Exception:
        traceback.print_exc()
        return None
    finally:
        RoutingDB.put_conn(conn)

def db_get_tenant_outbound_endpoint(customer_code: str):
    """
    Lookup the outbound endpoint for a tenant by customer code.
    Returns dict with sip_host, sip_port, prefix, strip_plus,
    caller_id_mode, caller_id_number, transport, or None.
    """
    cached = OUTBOUND_ENDPOINT_CACHE.get(customer_code)
    if cached is not _CACHE_MISS:
        return cached

    conn = None
    try:
        conn = RoutingDB.get_conn()
        with conn.cursor() as cur:
            cur.execute('''
                SELECT e."sipHost", e."sipPort", e.prefix, e."stripPlus",
                       e."callerIdMode", e."callerIdNumber", e.transport
                FROM outbound_endpoints e
                JOIN tenants t ON t."outboundEndpointId" = e.id
                WHERE t."customerCode" = %s AND e."isActive" = true
                LIMIT 1
            ''', (customer_code,))
            row = cur.fetchone()
            if row:
                value = {
                    'sip_host': row[0],
                    'sip_port': row[1],
                    'prefix': row[2] or '',
                    'strip_plus': row[3],
                    'caller_id_mode': row[4] or 'extension',
                    'caller_id_number': row[5],
                    'transport': row[6] or 'udp',
                }
            else:
                value = None
            OUTBOUND_ENDPOINT_CACHE.set(customer_code, value)
            return value
    except Exception:
        traceback.print_exc()
        return None
    finally:
        RoutingDB.put_conn(conn)

def is_outbound_pattern(destination: str) -> bool:
    # Allow NANP-like outbound formats: +1XXXXXXXXXX, 1XXXXXXXXXX, XXXXXXXXXX
    return normalize_dial_number(destination) is not None

def normalize_dial_number(destination: str) -> str | None:
    if not destination:
        return None

    dial = destination.strip()
    if dial.startswith("+"):
        dial = dial[1:]

    if not dial.isdigit():
        return None

    if len(dial) == 11 and dial.startswith("1"):
        return dial[1:]

    if len(dial) == 10:
        return dial

    return None

def build_outbound_xml(caller_ext: str, dial_number: str, caller_id_number: str, endpoint: dict, original_dest: str, recording_enabled: bool = False) -> str:
    """
    Build outbound XML using the tenant's outbound carrier endpoint details.
    Sets X-Carrier-Host SIP header so Kamailio knows where to relay.

    dial_str = prefix (as configured) + original_dest (as dialed)
    No +1 is added automatically. If the carrier needs +1, set prefix to "+1".
    """
    carrier_host = f"{endpoint['sip_host']}:{endpoint['sip_port']}"
    # Build final dial string: configured prefix prepended verbatim to the dialed number.
    # Examples:
    #   prefix=""    + dest="5802051753"   -> "5802051753"
    #   prefix="+1"  + dest="5802051753"   -> "+15802051753"
    #   prefix="1234"+ dest="+15802051753" -> "1234+15802051753"
    prefix = endpoint.get('prefix') or ''
    if not re.fullmatch(r'[A-Za-z][0-9]{4,}', str(caller_ext)) or not re.fullmatch(r'[0-9]{10}', str(dial_number)):
        raise ValueError('invalid outbound extension or number')
    if not re.fullmatch(r'[+0-9]*', str(prefix)) or not re.fullmatch(r'\+?[0-9]{10,15}', str(original_dest)):
        raise ValueError('invalid outbound dial string')
    if not re.fullmatch(r'[A-Za-z0-9.\[\]:-]+', str(endpoint['sip_host'])):
        raise ValueError('invalid outbound carrier host')
    try:
        carrier_port = int(endpoint['sip_port'])
    except (ValueError, TypeError):
        raise ValueError('invalid outbound carrier port') from None
    if not 1 <= carrier_port <= 65535:
        raise ValueError('invalid outbound carrier port')
    dial_str = f"{prefix}{original_dest}"
    # Caller ID override
    if endpoint.get('caller_id_mode') == 'override' and endpoint.get('caller_id_number'):
        caller_id_number = endpoint['caller_id_number']

    # Caller ID is ultimately stored in a tenant-controlled record. Reject values
    # that could change FreeSWITCH's application arguments, then escape at the
    # XML attribute boundary (the same rule applies to all interpolated values).
    if not re.fullmatch(r'\+?[0-9]{3,20}', str(caller_id_number or '')):
        raise ValueError('invalid outbound caller ID')
    caller_id_xml = xml_escape(str(caller_id_number), quote=True)
    caller_ext_xml = xml_escape(str(caller_ext), quote=True)
    dial_number_xml = xml_escape(str(dial_number), quote=True)
    dial_str_xml = xml_escape(str(dial_str), quote=True)
    carrier_host_xml = xml_escape(str(carrier_host), quote=True)
    customer_code_xml = xml_escape(caller_ext[:5], quote=True)
    if not re.fullmatch(r'/[A-Za-z0-9_./-]+', FS_RECORDING_PATH):
        raise ValueError('invalid recording path')
    recording_xml = f'''<action application="export" data="billing_recording_requested=true"/>
          <action application="set" data="RECORD_STEREO=true"/>
          <action application="set" data="media_bug_answer_req=true"/>
          <action application="set" data="recording_follow_transfer=true"/>
          <action application="set" data="execute_on_answer=record_session {xml_escape(FS_RECORDING_PATH, quote=True)}/{customer_code_xml}/${{uuid}}.mp3"/>''' if recording_enabled else ''

    # Bridge goes to Kamailio (KM1), which reads X-Carrier-Host to route to carrier
    bridge_target = KM1_INTERNAL_IP

    return f"""<?xml version="1.0" encoding="UTF-8"?>
<document type="freeswitch/xml">
  <section name="dialplan">
    <context name="public">
      <extension name="outbound_{caller_ext_xml}_{dial_number_xml}">
        <condition field="destination_number" expression=".*">
          <action application="set" data="hangup_after_bridge=true"/>
          <action application="set" data="continue_on_fail=true"/>
          <action application="set" data="ignore_early_media=true"/>
          <action application="export" data="billing_session_id=${{uuid}}"/>
          <action application="export" data="billing_customer_id={customer_code_xml}"/>
          <action application="export" data="billing_direction=OUTBOUND"/>
          <action application="export" data="billing_call_type=OUTBOUND"/>
          <action application="export" data="billing_normalized_number={dial_number_xml}"/>
          {recording_xml}
          <action application="set" data="effective_caller_id_number={caller_id_xml}"/>
          <action application="set" data="effective_caller_id_name={caller_id_xml}"/>
          <action application="set" data="outbound_caller_id_number={caller_id_xml}"/>
          <action application="set" data="outbound_caller_id_name={caller_id_xml}"/>
          <action application="limit" data="hash outbound {caller_ext_xml} 2 !USER_BUSY"/>
          <action application="export" data="sip_invite_to_uri=sip:{dial_str_xml}@{carrier_host_xml}"/>
          <action application="set" data="sip_h_X-Carrier-Host={carrier_host_xml}"/>
          <action application="bridge" data="sofia/internal/{dial_str_xml}@{xml_escape(str(bridge_target), quote=True)}"/>
        </condition>
      </extension>
    </context>
  </section>
</document>
"""

def is_internal_call_pattern(destination: str) -> bool:
    """Check if destination is an internal extension in new format: letter + 4+ digits (e.g., U0004)."""
    return len(destination) >= 5 and destination[0].isalpha() and destination[1:].isdigit()

def is_internal_caller_pattern(caller_number: str) -> bool:
    """Check if caller is an internal extension in new format: letter + 4+ digits (e.g., U000401)."""
    return len(caller_number) >= 5 and caller_number[0].isalpha() and caller_number[1:].isdigit()

def is_dtmf_transfer_pattern(destination: str) -> bool:
    """
    Match transfer shortcut destinations generated by FreeSWITCH (xfer_01)
    or direct SIP transfers from softphones (*01 or *01*).
    """
    if not destination:
        return False
    return re.match(r"^(?:xfer_|\*)([0-9]{2})\*?$", destination.strip()) is not None

def build_target_extension_from_dtmf(caller_ext: str, transfer_code: str, route_key: str | None = None) -> str | None:
    """
    Example: caller_ext = U000101, transfer_code = xfer_05 (or *05 or *05*) -> result = U000105
    """
    match = re.match(r"^(?:xfer_|\*)([0-9]{2})\*?$", transfer_code.strip())
    if not match:
        return None
    target_suffix = match.group(1)

    customer_prefix = None
    if caller_ext and is_internal_caller_pattern(caller_ext):
        customer_prefix = caller_ext[:5]
    elif route_key:
        prefix_match = re.search(r"([A-Za-z][0-9]{4})", route_key)
        if prefix_match:
            customer_prefix = prefix_match.group(1)

    if not customer_prefix:
        return None

    return f"{customer_prefix}{target_suffix}"

def build_preserved_caller_id_xml() -> str:
    """
    Apply original caller ID to the new bridge leg during internal transfer.
    """
    return """
          <action application="set" data="effective_caller_id_number=${original_caller_number}"/>
          <action application="set" data="effective_caller_id_name=${original_caller_name}"/>
          <action application="export" data="effective_caller_id_number=${original_caller_number}"/>
          <action application="export" data="effective_caller_id_name=${original_caller_name}"/>
""".strip()

def build_dtmf_transfer_bindings_xml() -> str:
    """
    Generate FreeSWITCH DTMF transfer bindings (*01* to *99*).
    We use 'both,self' so it listens to DTMF on both the caller (A) and agent (B) legs,
    and executes the transfer on the A-leg to route the caller to the new destination.
    """
    lines = []
    for i in range(1, 100):
        code = f"{i:02d}"
        lines.append(
            f'<action application="bind_digit_action" '
            f'data="balatrix_xfer,*{code}*,exec:transfer,xfer_{code} XML public,both,self"/>'
        )

    # Activate the realm on the current leg (A-leg)
    lines.append('<action application="digit_action_set_realm" data="balatrix_xfer"/>')
    # Export it so when the agent (B-leg) answers, it activates the realm there too
    lines.append('<action application="export" data="nolocal:execute_on_answer=digit_action_set_realm balatrix_xfer"/>')

    return "\n          ".join(lines)

def build_internal_transfer_xml(destination: str, preserve_original_caller_id: bool = True, initial_call: bool = False) -> str:
    if not re.fullmatch(r'[A-Za-z][0-9]{4,}', str(destination or '')):
        raise ValueError('invalid transfer extension')
    destination = xml_escape(destination, quote=True)
    dtmf_transfer_bindings = build_dtmf_transfer_bindings_xml()
    preserved_caller_id_xml = build_preserved_caller_id_xml() if preserve_original_caller_id else ""
    billing_xml = f'''<action application="export" data="billing_session_id=${{uuid}}"/>
          <action application="export" data="billing_customer_id={destination[:5]}"/>
          <action application="export" data="billing_direction=INTERNAL"/>
          <action application="export" data="billing_call_type=INTERNAL"/>''' if initial_call else ''

    return f"""<?xml version="1.0" encoding="UTF-8"?>
<document type="freeswitch/xml">
  <section name="dialplan">
    <context name="public">
      <extension name="internal_transfer_{destination}">
        <condition field="destination_number" expression=".*">
          <action application="set" data="continue_on_fail=true"/>
          <action application="set" data="hangup_after_bridge=true"/>
          <action application="set" data="call_timeout=30"/>

          {billing_xml}

          {preserved_caller_id_xml}

          {dtmf_transfer_bindings}

          <action application="bridge"
                  data="{{rtp_use_codec_string=true,absolute_codec_string=PCMU,PCMA,telephone-event-rate=8000}}sofia/internal/{destination}@{KM1_INTERNAL_IP}"/>
        </condition>
      </extension>
    </context>
  </section>
</document>
"""

def db_get_xml(dialplan_id: str):
    cached = XML_CACHE.get(dialplan_id)
    if cached is not _CACHE_MISS:
        return cached

    conn = None
    try:
        conn = DB.get_conn()
        with conn.cursor() as cur:
            cur.execute(
                f'SELECT xml_content FROM "{DIALPLAN_TABLE}" WHERE dialplan_id = %s',
                (dialplan_id,)
            )
            row = cur.fetchone()
            value = row[0] if row else None
            XML_CACHE.set(dialplan_id, value)
            return value
    except Exception:
        traceback.print_exc()
        return None
    finally:
        DB.put_conn(conn)

def voicemail_entry_allowed(dialplan_id: str) -> tuple[bool, bool]:
    """Check the tenant switch and storage quota on every mailbox entry."""
    match = re.fullmatch(r"vm(\d+)_([A-Za-z0-9_-]+)", dialplan_id or "")
    if not match:
        return False, False
    conn = None
    try:
        conn = RoutingDB.get_conn()
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '500ms'")
            cur.execute('''SELECT b.enabled, f."voicemailEnabled", f."voicemailStorageLimitMb",
                                  t."serviceBlocked", t.status, t.id, b.id
                           FROM voicemail_boxes b
                           JOIN tenants t ON t.id = b."tenantId"
                           JOIN tenant_features f ON f."tenantId" = t.id
                           WHERE b."sequenceId" = %s AND LOWER(t."customerCode") = LOWER(%s)
                                 AND b."retiredAt" IS NULL LIMIT 1''',
                        (int(match.group(1)), match.group(2)))
            row = cur.fetchone()
            if not row or not row[0] or not row[1] or row[3] or row[4] != 'ACTIVE':
                return False, False
            limit_bytes = int(row[2]) * 1024 * 1024
            if limit_bytes:
                cur.execute('''SELECT COALESCE(SUM("audioBytes"), 0) FROM voicemail_messages
                               WHERE "tenantId"=%s AND status='READY' AND "deletedAt" IS NULL''', (row[5],))
                used_bytes = int(cur.fetchone()[0])
                if used_bytes + 3_840_000 > limit_bytes:
                    return False, True
            return True, False
    except Exception as exc:
        print(f"[VOICEMAIL] Admission check failed for {dialplan_id}: {exc}")
        return False, False
    finally:
        if conn is not None:
            conn.rollback()
            RoutingDB.put_conn(conn)


def build_voicemail_unavailable_xml(dialplan_id: str, full: bool = False) -> str:
    prompt = os.getenv('VOICEMAIL_FULL_PROMPT' if full else 'VOICEMAIL_UNAVAILABLE_PROMPT',
                       '/opt/ivr_audio/system/voicemail_full.wav' if full else '/opt/ivr_audio/system/ext_unavailable.wav')
    if not re.fullmatch(r'/[A-Za-z0-9_./-]+\.wav', prompt) or '..' in prompt:
        prompt = '/opt/ivr_audio/system/ext_unavailable.wav'
    key = xml_escape(re.escape(dialplan_id), quote=True)
    return f'''<?xml version="1.0" encoding="UTF-8"?>
<document type="freeswitch/xml"><section name="dialplan"><context name="public">
<extension name="voicemail_unavailable"><condition field="destination_number" expression="^{key}$">
<action application="answer"/><action application="playback" data="{prompt}"/>
<action application="hangup" data="NORMAL_CLEARING"/>
</condition></extension></context></section></document>'''


class FSHandler(BaseHTTPRequestHandler):

    # ? IMPORTANT: handle lowercase "post" from FreeSWITCH
    def do_post(self):
        return self.do_POST()

    def do_GET(self):
        try:
            parsed_path = urlparse(self.path)
            query_fields = parse_qs(parsed_path.query, keep_blank_values=True)

            if parsed_path.path == "/admin/cache/stats":
                self.handle_cache_stats(query_fields)
                return

            self.respond_json(404, {"ok": False, "error": "not found"})
        except Exception as e:
            print("Error:", e)
            traceback.print_exc()
            self.respond_json(500, {"ok": False, "error": "internal error"})

    def _is_flush_authorized(self):
        expected = CACHE_FLUSH_TOKEN.strip()
        provided = (self.headers.get("X-Cache-Token") or "").strip()
        if not expected:
            return False
        return provided == expected

    def respond_json(self, status_code: int, payload: dict):
        body = json.dumps(payload)
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body.encode("utf-8"))

    def handle_did_flush(self, fields):
        if not self._is_flush_authorized():
            self.respond_json(403, {"ok": False, "error": "forbidden"})
            return

        did = (fields.get("did") or fields.get("key") or [None])[0]
        result = flush_did_cache(did=did)
        status = 200 if result.get("ok") else 400
        self.respond_json(status, result)

    def handle_customer_flush(self, fields):
        if not self._is_flush_authorized():
            self.respond_json(403, {"ok": False, "error": "forbidden"})
            return

        customer_code = (fields.get("customer") or [None])[0]
        extension_number = (fields.get("extension") or [None])[0]
        result = flush_customer_caches(customer_code=customer_code, extension_number=extension_number)
        status = 200 if result.get("ok") else 400
        self.respond_json(status, result)

    def handle_carrier_flush(self, fields):
        if not self._is_flush_authorized():
            self.respond_json(403, {"ok": False, "error": "forbidden"})
            return

        customer_code = (fields.get("customer") or [None])[0]
        if customer_code:
            cleared = 1 if OUTBOUND_ENDPOINT_CACHE.delete(customer_code) else 0
        else:
            cleared = OUTBOUND_ENDPOINT_CACHE.clear()

        self.respond_json(200, {"ok": True, "api": "carrier", "cleared": cleared})

    def handle_cache_stats(self, fields):
        if not self._is_flush_authorized():
            self.respond_json(403, {"ok": False, "error": "forbidden"})
            return

        result = build_cache_stats()
        self.respond_json(200, result)

    def do_POST(self):
        try:
            parsed_path = urlparse(self.path)
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8", errors="ignore")
            fields = parse_qs(raw, keep_blank_values=True)
            query_fields = parse_qs(parsed_path.query, keep_blank_values=True)
            merged = dict(query_fields)
            merged.update(fields)

            # Admin endpoint used by backend after DB writes to avoid stale cache windows.
            if parsed_path.path == "/admin/cache/flush/did":
                self.handle_did_flush(merged)
                return

            if parsed_path.path == "/admin/cache/flush/customer":
                self.handle_customer_flush(merged)
                return

            if parsed_path.path == "/admin/cache/flush/carrier":
                self.handle_carrier_flush(merged)
                return

            if parsed_path.path == "/admin/cache/flush":
                self.respond_json(
                    410,
                    {
                        "ok": False,
                        "error": "deprecated endpoint",
                        "use": ["/admin/cache/flush/did", "/admin/cache/flush/customer"],
                    },
                )
                return

            dest = (fields.get("Caller-Destination-Number") or [None])[0]
            route_key = (fields.get("variable_route_key") or [None])[0]
            call_direction = (
                (fields.get("Call-Direction") or [None])[0]
                or (fields.get("variable_call_direction") or [None])[0]
                or ""
            ).strip().lower()
            # Kamailio strips client/carrier copies of this header and adds the
            # digest username only for authenticated extension INVITEs.
            authenticated_extension = (fields.get("variable_sip_h_X-Authenticated-User") or [None])[0]
            caller_ext = (
                authenticated_extension
                or (fields.get("Caller-Username") or [None])[0]
                or (fields.get("Caller-Caller-ID-Number") or [None])[0]
            )

            if not dest:
                self.respond(NOT_FOUND_XML)
                return

            print(f"Looking for dialplan_id = {dest}  (route_key={route_key}, call_direction={call_direction or 'unknown'})")

            # 0) DTMF transfer shortcut:
            # Example: U000101 presses *05 -> FreeSWITCH transfers to xfer_05 XML public -> Python converts to U000105
            if is_dtmf_transfer_pattern(dest):
                target_ext = build_target_extension_from_dtmf(caller_ext, dest, route_key)

                if target_ext:
                    dest_info = db_get_extension_details(target_ext)

                    if dest_info:
                        print(f"[DTMF-XFER] {caller_ext} -> {target_ext} via {dest}")
                        self.respond(build_internal_transfer_xml(target_ext, preserve_original_caller_id=True))
                        return

                    print(f"[DTMF-XFER] Blocked: target extension {target_ext} not found")
                else:
                    print(f"[DTMF-XFER] Blocked: invalid caller_ext={caller_ext}, dest={dest}")

                self.respond(NOT_FOUND_XML)
                return

            # 1) If inbound/unknown direction and dest looks like a public DID, check did_routes.
            if call_direction in ("", "inbound") and is_probable_did_number(dest):
                did_route = db_get_did_route(dest)
                if did_route and did_route.get("target_key"):
                    target_key = did_route["target_key"]
                    did_customer_id = did_route.get("customer_id")

                    # Cross-tenant guard: if the request comes from an authenticated extension
                    # (caller_ext is set), only use DID routing when the DID belongs to the
                    # same tenant as the calling extension.  If they differ, this is an outbound
                    # call that happens to dial a DID owned by another tenant -- fall through to
                    # the outbound path below instead of routing internally to the wrong tenant.
                    if authenticated_extension and is_internal_caller_pattern(authenticated_extension):
                        calling_tenant = authenticated_extension[:5]  # e.g. U1003 from U100302
                        did_tenant = str(did_customer_id or "")
                        if calling_tenant != did_tenant:
                            print(
                                f"[DID-XTEN] Skipping DID route: caller {caller_ext} "
                                f"(tenant {calling_tenant}) dialed {dest} owned by tenant "
                                f"{did_tenant} -> treating as outbound for {calling_tenant}"
                            )
                            # Do NOT return here; fall through to outbound handling below.
                        else:
                            # Same-tenant: inbound DID or same-tenant internal DID call.
                            blocked, reason = is_customer_blocked(did_customer_id)
                            if blocked:
                                print(f"[DID-BLOCK] did={dest} customer_id={did_customer_id} reason={reason}")
                                self.respond(build_customer_blocked_xml(dest, reason))
                                return

                            print(f"Found DID route: {dest} -> {target_key} (customer_id={did_customer_id})")
                            self.respond(build_did_entry_xml(dest, target_key, did_customer_id))
                            return
                    else:
                        # No caller_ext → genuine carrier-side inbound call; DID routing is valid.
                        blocked, reason = is_customer_blocked(did_customer_id)
                        if blocked:
                            print(f"[DID-BLOCK] did={dest} customer_id={did_customer_id} reason={reason}")
                            self.respond(build_customer_blocked_xml(dest, reason))
                            return

                        print(f"Found DID route: {dest} -> {target_key} (customer_id={did_customer_id})")
                        self.respond(build_did_entry_xml(dest, target_key, did_customer_id))
                        return

            # 1a) Internal extension-to-extension: allow only when caller and destination share same customer prefix
            if authenticated_extension and is_internal_call_pattern(dest) and is_internal_caller_pattern(authenticated_extension):
                caller_prefix = authenticated_extension[:5]  # New format: letter + 4 digits (e.g., U0004)
                dest_prefix = dest[:5]

                if caller_prefix == dest_prefix:
                    dest_info = db_get_extension_details(dest)

                    if dest_info:
                        print(f"[INTERNAL] {caller_ext} -> {dest} (prefix {caller_prefix})")
                        self.respond(build_internal_transfer_xml(dest, preserve_original_caller_id=True, initial_call=True))
                        return

                    print(f"[INTERNAL] Blocked: destination extension {dest} not found")
                else:
                    print(f"[INTERNAL] Blocked: {caller_ext} (prefix {caller_prefix}) to {dest} (prefix {dest_prefix})")

            # 1b) Outbound handling: +1XXXXXXXXXX, 1XXXXXXXXXX, or XXXXXXXXXX
            # Requirement: caller's extension must exist and have an outbound DID
            if authenticated_extension and is_outbound_pattern(dest):
                dial_number = normalize_dial_number(dest)
                if dial_number:
                    ext_info = db_get_extension_details(caller_ext)
                    if ext_info and ext_info['outbound_caller_id_number']:
                        caller_id_number = ext_info['outbound_caller_id_number']

                        # Look up tenant's outbound carrier endpoint
                        customer_code = _extract_customer_code(extension_number=caller_ext)
                        endpoint = db_get_tenant_outbound_endpoint(customer_code) if customer_code else None

                        if not endpoint:
                            print(f"[OUTBOUND] Blocked: tenant {customer_code} has no outbound endpoint assigned")
                            self.respond(NOT_FOUND_XML)
                            return

                        print(f"[OUTBOUND] {caller_ext} -> {dest} (dial_str={endpoint.get('prefix', '')}{dest}) via {endpoint['sip_host']}:{endpoint['sip_port']}, CID {caller_id_number}")
                        self.respond(build_outbound_xml(caller_ext, dial_number, caller_id_number, endpoint, dest, ext_info['recording_enabled']))
                        return
                    else:
                        print(f"[OUTBOUND] Blocked: extension {caller_ext} missing or has no outbound DID")
                else:
                    print(f"[OUTBOUND] Pattern mismatch after normalization: {dest} -> {dial_number}")

            # 2) If numeric code and route_key exists -> fetch route_key__code
            if dest.isdigit() and route_key:
                key = f"{route_key}__{dest}"
                xml = db_get_xml(key)
                if xml:
                    print(f"Found XML for {key}")
                    self.respond(xml)
                    return

            # 3) Direct lookup by dest (ivr1_1001 / ring1_1001 / ext1_1001)
            if dest.startswith('vm'):
                allowed, full = voicemail_entry_allowed(dest)
                if not allowed:
                    self.respond(build_voicemail_unavailable_xml(dest, full))
                    return
            xml = db_get_xml(dest)
            if xml:
                print(f"Found XML for {dest}")
                self.respond(xml)
                return

            print(f"No XML found for {dest}")
            self.respond(NOT_FOUND_XML)

        except Exception as e:
            print("Error:", e)
            traceback.print_exc()
            self.respond(NOT_FOUND_XML)

    def respond(self, xml: str):
        self.send_response(200)
        self.send_header("Content-Type", "application/xml")
        self.end_headers()
        self.wfile.write(xml.encode("utf-8"))

if __name__ == "__main__":
    HOST, PORT = "0.0.0.0", 8000
    # Ensure logs are flushed line-by-line even when output is redirected.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(line_buffering=True)
    if not CACHE_FLUSH_TOKEN.strip():
        print("WARNING: CACHE_FLUSH_TOKEN is empty; /admin/cache/flush will reject requests")
    print(f"Listening on {HOST}:{PORT}")
    ThreadingHTTPServer((HOST, PORT), FSHandler).serve_forever()

