"""Foreground ACP native RPC decisions. No mailbox wake or model prompt is used."""
import asyncio
import hashlib
import json
import secrets
import sqlite3
import time
import uuid
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote
from app import db

TTL=120.0
_active={}
_schema_initialized: set[tuple[Path, int, int]] = set()
_REQUIRED_TABLES = frozenset({
    "acp_profile_epochs",
    "acp_session_bindings",
    "acp_mcp_credentials",
    "acp_native_requests",
})


def _db_identity() -> tuple[Path, int, int] | None:
    path = Path(db.DB_PATH).resolve()
    try:
        st = path.stat()
    except OSError:
        return None
    return (path, st.st_dev, st.st_ino)


def _ro_uri(path: Path, *, immutable: bool = False) -> str:
    encoded = quote(str(path), safe="/")
    suffix = "mode=ro&immutable=1" if immutable else "mode=ro"
    return f"file:{encoded}?{suffix}"


def _tables_present_ro(path: Path) -> bool:
    if not path.is_file():
        return False
    for immutable in (False, True):
        try:
            conn = sqlite3.connect(_ro_uri(path, immutable=immutable), uri=True, timeout=1.0)
            try:
                rows = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
                    "('acp_profile_epochs','acp_session_bindings','acp_mcp_credentials','acp_native_requests')"
                ).fetchall()
                return {row[0] for row in rows} >= _REQUIRED_TABLES
            finally:
                conn.close()
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if not immutable and ("readonly" in msg or "unable to open" in msg):
                continue
            return False
    return False


def schema():
    ident = _db_identity()
    if ident is not None and ident in _schema_initialized:
        return
    if ident is not None and _tables_present_ro(ident[0]):
        _schema_initialized.add(ident)
        return
    with db._conn() as c:
        c.executescript("""CREATE TABLE IF NOT EXISTS acp_profile_epochs (
          profile_key TEXT PRIMARY KEY, epoch TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS acp_session_bindings (
          profile_key TEXT, native_id TEXT, owner_id TEXT, epoch TEXT,
          PRIMARY KEY(profile_key,native_id));
        CREATE TABLE IF NOT EXISTS acp_mcp_credentials (
          profile_key TEXT NOT NULL, native_id TEXT NOT NULL, token TEXT NOT NULL,
          legacy_proof INTEGER NOT NULL, replacement INTEGER NOT NULL,
          PRIMARY KEY(profile_key,native_id));
        CREATE TABLE IF NOT EXISTS acp_native_requests (
          id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, native_id TEXT NOT NULL,
          profile_key TEXT NOT NULL, epoch TEXT NOT NULL, transport TEXT NOT NULL,
          turn_id TEXT NOT NULL, rpc_id TEXT NOT NULL, binding TEXT NOT NULL,
          kind TEXT NOT NULL, payload TEXT NOT NULL, state TEXT NOT NULL,
          expires REAL NOT NULL, decision TEXT, created REAL NOT NULL,
          UNIQUE(transport,rpc_id));""")
    ident = _db_identity()
    if ident is not None:
        _schema_initialized.add(ident)


def profile_key(home):return hashlib.sha256(str(home.resolve()).encode()).hexdigest()


def _read_profile_epoch_ro(path: Path, key: str) -> str | None:
    if not path.is_file():
        return None
    for immutable in (False, True):
        try:
            conn = sqlite3.connect(_ro_uri(path, immutable=immutable), uri=True, timeout=1.0)
            try:
                row = conn.execute(
                    "SELECT epoch FROM acp_profile_epochs WHERE profile_key=?",
                    (key,),
                ).fetchone()
                return row[0] if row is not None else None
            finally:
                conn.close()
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if not immutable and ("readonly" in msg or "unable to open" in msg):
                continue
            return None
    return None


def profile_epoch(home):
    key = profile_key(home)
    path = Path(db.DB_PATH).resolve()
    cached = _read_profile_epoch_ro(path, key)
    if cached is not None:
        return cached
    schema()
    with db._conn() as c:
        row = c.execute(
            "SELECT epoch FROM acp_profile_epochs WHERE profile_key=?",
            (key,),
        ).fetchone()
        if row is not None:
            return row[0]
        c.execute("INSERT OR IGNORE INTO acp_profile_epochs VALUES (?,?)",(key,uuid.uuid4().hex))
        return c.execute("SELECT epoch FROM acp_profile_epochs WHERE profile_key=?",(key,)).fetchone()[0]


@dataclass(frozen=True)
class AcpMcpCredential:
    token: str = field(repr=False)
    legacy_proof: bool = False
    replacement: bool = False


def orchestra_mcp_name(app_id, token, *, replacement=False):
    seed = f"{app_id}:{token}" if replacement else app_id or token
    return "orchestra_" + hashlib.sha256(seed.encode()).hexdigest()[:12]


_BIND_WRITE_ATTEMPTS = 4
_BIND_WRITE_BACKOFF_S = 0.05


def _read_session_binding_ro(
    path: Path,
    key: str,
    native_id: str,
) -> tuple[str | None, str | None] | None:
    if not path.is_file():
        return None
    try:
        conn = sqlite3.connect(_ro_uri(path, immutable=False), uri=True, timeout=1.0)
        try:
            conn.execute("PRAGMA query_only=ON")
            row = conn.execute(
                "SELECT owner_id, epoch FROM acp_session_bindings WHERE profile_key=? AND native_id=?",
                (key, native_id),
            ).fetchone()
            return (row[0], row[1]) if row is not None else None
        finally:
            conn.close()
    except sqlite3.OperationalError:
        return None


def _check_write_epoch(connection, key, epoch):
    # The profile may have rotated while BEGIN IMMEDIATE waited.
    row = connection.execute("SELECT epoch FROM acp_profile_epochs WHERE profile_key=?", (key,)).fetchone()
    if row is not None and row[0] != epoch:
        raise ValueError("ACP profile epoch changed; explicit new profile required")


def bind_session(owner,native_id,app_id,resume=False,*,require_unbound=False,mcp_credential=None):
    schema()
    if profile_epoch(owner.home)!=owner.epoch:raise ValueError("ACP profile epoch changed; explicit new profile required")
    if not app_id:return  # Backend-only synthetic clients have no UI callbacks.
    key=profile_key(owner.home)
    if resume and not require_unbound and mcp_credential is None:
        existing = _read_session_binding_ro(Path(db.DB_PATH).resolve(), key, native_id)
        if existing is not None:
            existing_owner, existing_epoch = existing
            if existing_epoch != owner.epoch or existing_owner != app_id:
                raise ValueError("Stale or foreign ACP session binding")
            return
    for attempt in range(_BIND_WRITE_ATTEMPTS):
        try:
            with db._conn() as c:
                try:
                    c.execute("BEGIN IMMEDIATE")
                    _check_write_epoch(c, key, owner.epoch)
                    row=c.execute("SELECT * FROM acp_session_bindings WHERE profile_key=? AND native_id=?",(key,native_id)).fetchone()
                    if row and (require_unbound or row["epoch"]!=owner.epoch or row["owner_id"]!=app_id):raise ValueError("Stale or foreign ACP session binding")
                    if resume and row is None:raise ValueError("Unbound ACP resume requires explicit new session")
                    c.execute("INSERT OR IGNORE INTO acp_session_bindings VALUES (?,?,?,?)",(key,native_id,app_id,owner.epoch))
                    # Not a column of acp_session_bindings: a mux daemon from another
                    # release shares this database and inserts bindings by position.
                    c.execute("CREATE TABLE IF NOT EXISTS acp_profile_homes (profile_key TEXT PRIMARY KEY, home TEXT NOT NULL)")
                    c.execute("INSERT OR IGNORE INTO acp_profile_homes VALUES (?,?)",(key,str(owner.home.resolve())))
                    if mcp_credential is not None:
                        c.execute("INSERT INTO acp_mcp_credentials VALUES (?,?,?,0,?)",
                                  (key, native_id, mcp_credential.token, mcp_credential.replacement))
                    return
                except sqlite3.OperationalError:
                    if c.in_transaction:
                        c.rollback()
                    raise
        except sqlite3.OperationalError as exc:
            if not db.is_sqlite_lock_error(exc) or attempt + 1 >= _BIND_WRITE_ATTEMPTS:
                raise
            time.sleep(_BIND_WRITE_BACKOFF_S * (2 ** attempt))


def bound_session_home(native_id, app_id="", *, known=()):
    """Home that owns an existing native session, or None if it cannot be established.

    `known` homes also match bindings written before homes were recorded.
    """
    path = Path(db.DB_PATH).resolve()
    if not native_id or not path.is_file():
        return None
    try:
        with closing(sqlite3.connect(_ro_uri(path), uri=True, timeout=1)) as c:
            keys = c.execute(
                """SELECT DISTINCT profile_key FROM acp_session_bindings
                   WHERE native_id=? AND (?='' OR owner_id=?) LIMIT 2""", (native_id, app_id, app_id),
            ).fetchall()
            if len(keys) != 1:
                return None
            key = keys[0][0]
            for home in known:
                if profile_key(home) == key:
                    return home
            row = c.execute("SELECT home FROM acp_profile_homes WHERE profile_key=?", (key,)).fetchone()
    except sqlite3.OperationalError:
        return None
    return Path(row[0]) if row is not None and profile_key(Path(row[0])) == key else None


def acp_mcp_credential(owner, native_id, app_id):
    """Use the same credential for a native identity across both ACP transports."""
    schema()
    key = profile_key(owner.home)
    if native_id is not None:
        bind_session(owner, native_id, app_id, resume=True)

    def lookup(c):
        row = c.execute(
            """SELECT token, legacy_proof, replacement FROM acp_mcp_credentials
               WHERE profile_key=? AND native_id=?""", (key, native_id),
        ).fetchone()
        if row is not None:
            return AcpMcpCredential(row[0], bool(row[1]), bool(row[2]))

    with closing(sqlite3.connect(_ro_uri(Path(db.DB_PATH).resolve()), uri=True, timeout=1)) as c:
        c.execute("PRAGMA query_only=ON")
        if native_id is None:
            prior = c.execute("SELECT 1 FROM acp_session_bindings WHERE owner_id=? LIMIT 1", (app_id,)).fetchone()
            # A quarantined native session can still have a mounted MCP server.
            return AcpMcpCredential(secrets.token_hex(32), replacement=prior is not None)
        existing = lookup(c)
        if existing is not None:
            return existing

    # Legacy binding without a token. Recheck ownership after waiting for the
    # writer, and always return the winner of concurrent initialization.
    with db._conn() as c:
        c.execute("BEGIN IMMEDIATE")
        _check_write_epoch(c, key, owner.epoch)
        if app_id and not c.execute(
            """SELECT 1 FROM acp_session_bindings WHERE profile_key=? AND native_id=?
               AND owner_id=? AND epoch=?""", (key, native_id, app_id, owner.epoch),
        ).fetchone():
            raise ValueError("Stale or foreign ACP session binding")
        c.execute("INSERT OR IGNORE INTO acp_mcp_credentials VALUES (?,?,?,1,0)",
                  (key, native_id, secrets.token_hex(32)))
        return lookup(c)


def acp_legacy_proof_available(owner, native_id, app_id):
    """Retire the proof-only compatibility path once another credential exists."""
    with db._conn() as c:
        return c.execute("""SELECT 1 FROM acp_mcp_credentials AS m
                           JOIN acp_session_bindings AS b USING (profile_key, native_id)
                           WHERE b.owner_id=? AND (b.profile_key!=? OR b.native_id!=?) LIMIT 1""",
                         (app_id, profile_key(owner.home), native_id)).fetchone() is None


def validate_payload(params):
    tool=params.get("toolCall");options=params.get("options")
    if not isinstance(tool,dict) or not isinstance(tool.get("toolCallId"),str):raise ValueError("Missing native tool ID")
    if not isinstance(options,list) or not 1<=len(options)<=12:raise ValueError("Invalid native options")
    ids=set();clean=[];question=tool["toolCallId"].startswith("interaction_")
    for option in options:
        if not isinstance(option,dict):raise ValueError("Invalid native option")
        oid=option.get("optionId");kind=option.get("kind")
        if not isinstance(oid,str) or not oid.strip() or len(oid)>128 or oid in ids:raise ValueError("Invalid native option ID")
        if not question and kind not in {"allow_once","allow_always","reject_once","reject_always"}:raise ValueError("Unsupported permission option")
        ids.add(oid)
        warning=(option.get("_meta") or {}).get("agy.security.warning") or {}
        clean.append({"optionId":oid,"name":str(option.get("name") or oid)[:512],"kind":kind,
                      "warning":str(warning.get("message") or warning.get("title") or "")[:512] if isinstance(warning,dict) else ""})
    from app.acp_tools import bounded
    details={k:bounded(tool[k]) for k in ("name","kind","rawInput","content","locations") if k in tool}
    return {"title":str(tool.get("title") or "Choose an option")[:8000],"toolCallId":tool["toolCallId"][:256],
            "details":details,"options":clean,"kind":"question" if question else "permission","custom_answer":False}


@dataclass
class Pending:
    owner:object
    future:object
    app_id:str
    turn_id:str


def resource(row):
    if row is None:return None
    out={k:row[k] for k in ("id","owner_id","binding","kind","state","expires","decision")}
    out.update(json.loads(row["payload"]))
    return out


def get(request_id):
    schema()
    with db._conn() as c:row=c.execute("SELECT * FROM acp_native_requests WHERE id=?",(request_id,)).fetchone()
    return resource(row)


def pending_for(app_id):
    schema()
    with db._conn() as c:
        rows=c.execute("SELECT * FROM acp_native_requests WHERE owner_id=? AND state='pending' ORDER BY created,id",(app_id,)).fetchall()
    result=[]
    for row in rows:
        if row["id"] not in _active:
            finish(row["id"],"stale")
        else:result.append(resource(row))
    return result


def finish(request_id,state,decision=None):
    with db._conn() as c:c.execute("UPDATE acp_native_requests SET state=?,decision=COALESCE(?,decision) WHERE id=?",(state,decision,request_id))


async def request(owner,rpc_id,params,backend):
    if not backend.app_session_id: return {"outcome":{"outcome":"cancelled"}}
    payload=json.loads(backend._redact(json.dumps(validate_payload(params),ensure_ascii=False)));schema();rid=uuid.uuid4().hex
    binding=hashlib.sha256(json.dumps([backend.app_session_id,params["sessionId"],owner.epoch,owner.transport_generation,backend._turn_id,rpc_id,payload,hashlib.sha256(json.dumps(params,sort_keys=True).encode()).hexdigest()],sort_keys=True).encode()).hexdigest()
    now=time.time();future=asyncio.get_running_loop().create_future()
    with db._conn() as c:
        c.execute("INSERT INTO acp_native_requests VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (rid,backend.app_session_id,params["sessionId"],profile_key(owner.home),owner.epoch,owner.transport_generation,
             backend._turn_id,json.dumps(rpc_id),binding,payload["kind"],json.dumps(payload,ensure_ascii=False),"pending",now+TTL,None,now))
    _active[rid]=Pending(owner,future,backend.app_session_id,backend._turn_id)
    backend._flush_segment()
    backend._queue.put_nowait(__import__("app.events",fromlist=["AgentEvent"]).AgentEvent("native_request",json.dumps(get(rid),ensure_ascii=False),metadata={"item_id":"acp-native:"+rid}))
    try:
        try:outcome=await asyncio.wait_for(asyncio.shield(future),TTL)
        except TimeoutError:
            finish(rid,"expired","timeout");outcome={"outcome":{"outcome":"cancelled"}}
        return rid,outcome
    except asyncio.CancelledError:
        finish(rid,"stale");raise
    finally:_active.pop(rid,None)


def resolve(request_id,*,owner_id,binding,option_id=None,cancel=False):
    schema();live=_active.get(request_id)
    live_epoch=profile_epoch(live.owner.home) if live else None
    owner_row=db.get_session(owner_id)
    with db._conn() as c:
        c.execute("BEGIN IMMEDIATE")
        row=c.execute("SELECT * FROM acp_native_requests WHERE id=?",(request_id,)).fetchone()
        if row is None:raise KeyError(request_id)
        if row["owner_id"]!=owner_id or row["binding"]!=binding:raise PermissionError("Foreign or changed native request")
        decision="cancelled" if cancel else option_id
        if owner_row is None or owner_row.get("status")=="archived":raise ValueError("Stale native request owner")
        if row["state"]=="responded" and row["decision"]==decision:return resource(row)
        handler=live.owner.permission_handlers.get(row["native_id"]) if live else None
        if (not live or live.owner.failure or live.owner.transport_generation!=row["transport"] or live_epoch!=row["epoch"]
            or handler is None or handler.app_session_id!=owner_id or handler._turn_id!=row["turn_id"]):
            raise ValueError("Stale native request")
        if row["expires"]<=time.time():raise ValueError("Native request expired")
        decision="cancelled" if cancel else option_id
        if row["state"]!="pending":
            if row["decision"]==decision:return resource(row)
            raise ValueError("Native request already decided")
        payload=json.loads(row["payload"])
        if not cancel and option_id not in {x["optionId"] for x in payload["options"]}:raise ValueError("Invalid native option ID")
        c.execute("UPDATE acp_native_requests SET state='responding',decision=? WHERE id=? AND state='pending'",(decision,request_id))
    outcome={"outcome":{"outcome":"cancelled"}} if cancel else {"outcome":{"outcome":"selected","optionId":option_id}}
    if not live.future.done():live.future.set_result(outcome)
    return get(request_id)


def cancel_turn(owner,turn_id):
    for rid,live in list(_active.items()):
        if live.owner is owner and live.turn_id==turn_id and not live.future.done():
            finish(rid,"responding","cancelled");live.future.set_result({"outcome":{"outcome":"cancelled"}})
