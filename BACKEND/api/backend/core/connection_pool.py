import asyncio
import hashlib
import json
import logging
import os
import urllib.parse
from typing import Dict, Any
from urllib.parse import urlparse
from sqlalchemy import create_engine, event
from sqlalchemy.pool import NullPool
from pymongo import MongoClient

from utils.encryption import decrypt_password
from core.mongo_uri import build_mongo_connection_string
from core.maven_db_guard import (
    MavenDBAccessRestrictedError,
    MAVEN_DB_OFF_HOURS_ERROR_CODE,
    install_maven_db_sqlalchemy_guard,
    is_maven_db_access_allowed,
    is_maven_db_connection,
    unwrap_maven_db_restriction,
)

logger = logging.getLogger(__name__)

# Configurable pool sizes via env vars.
# Defaults support multiple concurrent users sharing the same external datasource.
EXT_POOL_SIZE = int(os.getenv("EXT_DB_POOL_SIZE", "5"))
EXT_MAX_OVERFLOW = int(os.getenv("EXT_DB_MAX_OVERFLOW", "5"))
EXT_DB_CONNECT_TIMEOUT_SECONDS = int(os.getenv("EXT_DB_CONNECT_TIMEOUT_SECONDS", "10"))
EXT_DB_POOL_TIMEOUT_SECONDS = int(os.getenv("EXT_DB_POOL_TIMEOUT_SECONDS", "30"))


def _mysql_statement_timeout_command(server_version: Any, timeout_ms: int) -> str:
    if "mariadb" in str(server_version or "").lower():
        timeout_seconds = timeout_ms / 1000
        return f"SET SESSION max_statement_time = {timeout_seconds:g}"
    return f"SET SESSION max_execution_time = {timeout_ms}"


def _is_proxy_backed_host(host: Any) -> bool:
    raw_host = str(host or "").strip().lower()
    return raw_host.startswith(("http://", "https://"))


def _verify_pool_connectivity(pool: Any) -> None:
    """Open a real connection and run a trivial statement.

    `create_engine` is lazy, so a pool can exist for a database that is
    unreachable, that rejects the password, or whose database no longer
    exists. Establishing a connection must mean "authenticated and
    reachable", otherwise the UI shows a healthy connection that fails on
    the first real query and the scheduler keeps retrying it.

    Raises on failure; the caller disposes the pool and reports the
    connection as not established.
    """
    from sqlalchemy import text as _sql_text

    with pool.connect() as conn:
        conn.execute(_sql_text("SELECT 1")).fetchone()


def _normalize_external_host_and_port(connection_details: dict) -> tuple[str, int | None]:
    """
    Normalize legacy/malformed host and port inputs before building DB URLs.

    Handles cases like:
    - host='db.example.com:' with port=''
    - host='db.example.com:3306' with port=''
    - host='http://proxy.example.com:8080' (keeps parsed hostname/port)
    """
    raw_host = str(connection_details.get("host") or "").strip()
    raw_port = connection_details.get("port")

    normalized_port: int | None = None
    if raw_port is not None:
        raw_port_text = str(raw_port).strip()
        if raw_port_text:
            try:
                normalized_port = int(raw_port_text)
            except ValueError:
                logger.warning(
                    "Ignoring invalid external DB port value %r for host %r",
                    raw_port,
                    raw_host,
                )

    if "://" in raw_host:
        parsed = urlparse(raw_host)
        if parsed.scheme in ("mongodb", "mongodb+srv"):
            return raw_host, normalized_port or parsed.port
        normalized_host = parsed.hostname or raw_host
        if normalized_port is None and parsed.port:
            normalized_port = parsed.port
        return normalized_host, normalized_port

    normalized_host = raw_host
    if raw_host.startswith("[") and "]" in raw_host:
        host_part, _, remainder = raw_host.partition("]")
        normalized_host = f"{host_part}]"
        if normalized_port is None and remainder.startswith(":") and remainder[1:].strip():
            try:
                normalized_port = int(remainder[1:].strip())
            except ValueError:
                logger.warning(
                    "Ignoring invalid bracketed-host port value %r for host %r",
                    remainder[1:],
                    raw_host,
                )
        return normalized_host, normalized_port

    if raw_host.count(":") == 1:
        host_candidate, port_candidate = raw_host.split(":", 1)
        normalized_host = host_candidate.strip()
        if normalized_port is None and port_candidate.strip():
            try:
                normalized_port = int(port_candidate.strip())
            except ValueError:
                logger.warning(
                    "Ignoring invalid host-embedded port value %r for host %r",
                    port_candidate,
                    raw_host,
                )
        return normalized_host, normalized_port

    if raw_host.endswith(":"):
        normalized_host = raw_host[:-1].strip()

    return normalized_host, normalized_port


def _datasource_cache_key(connection_details: dict, decrypted_password: str) -> str:
    raw_read_only = connection_details.get("is_read_only")
    if raw_read_only is None:
        is_read_only = True
    else:
        is_read_only = bool(raw_read_only)

    raw_timeout = connection_details.get("statement_timeout_ms")
    if raw_timeout is None:
        statement_timeout_ms = 30000
    else:
        try:
            statement_timeout_ms = int(raw_timeout)
        except (ValueError, TypeError):
            statement_timeout_ms = 30000

    payload = {
        "type": str(connection_details.get("type") or "").strip().lower(),
        "host": str(connection_details.get("host") or "").strip().lower(),
        "port": connection_details.get("port"),
        "database": str(connection_details.get("database") or "").strip(),
        "username": str(connection_details.get("username") or "").strip(),
        "password": decrypted_password,
        "schema_name": str(connection_details.get("schema_name") or connection_details.get("schemaName") or "").strip(),
        "ssl_mode": str(connection_details.get("ssl_mode") or "prefer").strip().lower(),
        "is_read_only": is_read_only,
        "statement_timeout_ms": statement_timeout_ms,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def build_connection_datasource_key(connection_details: dict) -> str:
    """
    Build the normalized datasource fingerprint used for shared external pool reuse.

    Accepts the same connection-details payload used by `establish_connection`.
    """
    normalized_details = dict(connection_details)
    normalized_host, normalized_port = _normalize_external_host_and_port(normalized_details)
    normalized_details["host"] = normalized_host
    normalized_details["port"] = normalized_port
    decrypted_password = decrypt_password(normalized_details["encrypted_password"])
    return _datasource_cache_key(normalized_details, decrypted_password)

# Connection Pool Manager for External Databases
class ConnectionPoolManager:
    def __init__(self):
        self.pools: Dict[int, Any] = {}
        self.shared_pools: Dict[str, Any] = {}
        self.connection_keys: Dict[int, str] = {}
        self.lock = asyncio.Lock()

    @staticmethod
    def _prepare_maven_identity_details(connection_details: dict) -> tuple[dict, bool]:
        """Copy and normalize connection details for Maven classification (pre host override)."""
        identity_details = dict(connection_details)
        normalized_host, normalized_port = _normalize_external_host_and_port(identity_details)
        identity_details["host"] = normalized_host
        identity_details["port"] = normalized_port
        return identity_details, is_maven_db_connection(identity_details)

    @staticmethod
    def _should_block_maven_pool(pool_info: dict) -> bool:
        if not pool_info.get("is_maven_db"):
            return False
        return not is_maven_db_access_allowed()

    @staticmethod
    def _raise_maven_access_restricted(connection_id: int, operation: str) -> None:
        logger.info(
            "maven_db_access_restricted",
            extra={
                "operation": operation,
                "connection_id": connection_id,
                "error_code": MAVEN_DB_OFF_HOURS_ERROR_CODE,
            },
        )
        raise MavenDBAccessRestrictedError()

    async def _dispose_shared_pool_by_key_locked(self, datasource_key: str) -> None:
        """In-memory shared pool cleanup only — never pauses refresh or mutates Connection rows."""
        shared_pool = self.shared_pools.get(datasource_key)
        if shared_pool is None:
            return

        for conn_id in list(shared_pool.get("connection_ids", [])):
            self.pools.pop(conn_id, None)
            self.connection_keys.pop(conn_id, None)

        pool = shared_pool.get("pool")
        pool_type = shared_pool.get("type")
        try:
            if pool is not None:
                if pool_type in {"postgresql", "mysql"}:
                    await asyncio.to_thread(pool.dispose)
                elif pool_type == "mongodb":
                    await asyncio.to_thread(pool.close)
        except Exception as exc:
            logger.error(
                "Error disposing shared external pool during Maven cutoff (datasource_key=%s): %s",
                datasource_key[:12],
                exc,
            )
        finally:
            self.shared_pools.pop(datasource_key, None)

    async def _dispose_maven_shared_pool_for_connection_locked(self, connection_id: int) -> None:
        datasource_key = self.connection_keys.get(connection_id)
        if datasource_key:
            await self._dispose_shared_pool_by_key_locked(datasource_key)

    async def establish_connection(self, connection_id: int, connection_details: dict) -> bool:
        """Creates and stores a dedicated SQLAlchemy engine connection pool."""
        try:
            async with self.lock:
                _, is_maven = self._prepare_maven_identity_details(connection_details)

                if connection_id in self.pools:
                    if self._should_block_maven_pool(self.pools[connection_id]):
                        await self._dispose_maven_shared_pool_for_connection_locked(connection_id)
                        self._raise_maven_access_restricted(connection_id, "warm_pool_reuse")
                    return True

                # Block before password decrypt / create_engine / network. Dispose any
                # in-memory Maven shared pools so idle sockets cannot outlive cutoff.
                if is_maven and not is_maven_db_access_allowed():
                    disposed_any = False
                    for key in list(self.shared_pools.keys()):
                        info = self.shared_pools.get(key)
                        if info and info.get("is_maven_db"):
                            await self._dispose_shared_pool_by_key_locked(key)
                            disposed_any = True
                    self._raise_maven_access_restricted(
                        connection_id,
                        "shared_pool_reuse" if disposed_any else "establish_connection",
                    )

                working_details = dict(connection_details)

                if _is_proxy_backed_host(working_details.get("host")):
                    logger.info(
                        "Skipping direct DB pool creation for proxy-backed connection ID %s host=%r",
                        connection_id,
                        working_details.get("host"),
                    )
                    return True

                # Allow host override via env var for local/dev environments
                host_override = os.getenv("EXT_DB_HOST_OVERRIDE")
                if host_override and ":" in host_override:
                    src, dst = host_override.split(":", 1)
                    if working_details.get("host") == src:
                        logger.info(f"Overriding host {src} -> {dst} via EXT_DB_HOST_OVERRIDE")
                        working_details["host"] = dst

                normalized_host, normalized_port = _normalize_external_host_and_port(working_details)
                working_details["host"] = normalized_host
                working_details["port"] = normalized_port

                decrypted_password = decrypt_password(working_details["encrypted_password"])
                datasource_key = _datasource_cache_key(working_details, decrypted_password)
                existing_shared_pool = self.shared_pools.get(datasource_key)

                if existing_shared_pool is not None:
                    existing_shared_pool["connection_ids"].add(connection_id)
                    existing_shared_pool["ref_count"] = len(existing_shared_pool["connection_ids"])
                    self.pools[connection_id] = existing_shared_pool
                    self.connection_keys[connection_id] = datasource_key
                    logger.info(
                        "Reused shared connection pool for connection ID %s (shared_refs=%s)",
                        connection_id,
                        existing_shared_pool["ref_count"],
                    )
                    return True

                safe_password = urllib.parse.quote_plus(decrypted_password)

                conn_type = working_details["type"].lower()
                pool = None
                db_url = None

                port_str = f":{working_details['port']}" if working_details.get("port") is not None else ""

                if conn_type == "postgresql":
                    db_url = f"postgresql+psycopg2://{working_details['username']}:{safe_password}@{working_details['host']}{port_str}/{working_details['database']}"
                elif conn_type == "mysql":
                    db_url = f"mysql+pymysql://{working_details['username']}:{safe_password}@{working_details['host']}{port_str}/{working_details['database']}"
                elif conn_type == "mongodb":
                    connection_string = build_mongo_connection_string(
                        host=str(working_details.get("host") or ""),
                        port=working_details.get("port"),
                        database=str(working_details.get("database") or ""),
                        username=str(working_details.get("username") or ""),
                        password=decrypted_password,
                    )
                    pool = await asyncio.to_thread(
                        MongoClient,
                        connection_string,
                        serverSelectionTimeoutMS=15000,
                    )
                    await asyncio.to_thread(pool.admin.command, "ping")

                if db_url:
                    ssl_mode = str(working_details.get("ssl_mode") or "prefer").strip().lower()
                    raw_read_only = working_details.get("is_read_only")
                    is_read_only = True if raw_read_only is None else bool(raw_read_only)
                    if conn_type in {"mysql", "postgresql"}:
                        is_read_only = True
                    schema_name = str(working_details.get("schema_name") or working_details.get("schemaName") or "").strip()
                    raw_timeout = working_details.get("statement_timeout_ms")
                    try:
                        timeout_ms = int(raw_timeout) if raw_timeout is not None else 30000
                    except (ValueError, TypeError):
                        timeout_ms = 30000

                    connect_args = {"connect_timeout": EXT_DB_CONNECT_TIMEOUT_SECONDS}
                    init_cmds = []

                    if conn_type == "postgresql":
                        if ssl_mode:
                            connect_args["sslmode"] = ssl_mode

                        options_flags = []
                        if schema_name:
                            options_flags.append(f"-c search_path={schema_name},public")
                        if is_read_only:
                            options_flags.append("-c default_transaction_read_only=on")
                        if timeout_ms > 0:
                            options_flags.append(f"-c statement_timeout={timeout_ms}")

                        if options_flags:
                            connect_args["options"] = " ".join(options_flags)

                    elif conn_type == "mysql":
                        if ssl_mode in {"verify-ca", "verify-full"}:
                            raise ValueError(
                                "MySQL verify-ca/verify-full requires CA certificate support, "
                                "which is not configured for this connection"
                            )
                        if ssl_mode == "require":
                            connect_args["ssl"] = {}

                        if schema_name:
                            init_cmds.append(f"USE `{schema_name}`")
                        if is_read_only:
                            init_cmds.append("SET SESSION TRANSACTION READ ONLY")
                    engine_kwargs = {"connect_args": connect_args}
                    if is_maven:
                        engine_kwargs["poolclass"] = NullPool
                    else:
                        engine_kwargs.update({
                            "pool_size": EXT_POOL_SIZE,
                            "max_overflow": EXT_MAX_OVERFLOW,
                            "pool_timeout": EXT_DB_POOL_TIMEOUT_SECONDS,
                            "pool_recycle": 1800,
                            "pool_pre_ping": True,
                            "pool_use_lifo": True,
                        })
                    pool = await asyncio.to_thread(create_engine, db_url, **engine_kwargs)

                    if is_maven and pool is not None:
                        install_maven_db_sqlalchemy_guard(pool)

                    if conn_type == "mysql" and init_cmds and pool:
                        cmds_to_run = list(init_cmds)

                        @event.listens_for(pool, "connect")
                        def _on_mysql_connect(dbapi_connection, connection_record):
                            cursor = dbapi_connection.cursor()
                            try:
                                for cmd in cmds_to_run:
                                    cursor.execute(cmd)
                                if timeout_ms > 0:
                                    try:
                                        cursor.execute("SELECT VERSION()")
                                        version_row = cursor.fetchone()
                                        server_version = version_row[0] if version_row else ""
                                        cursor.execute(
                                            _mysql_statement_timeout_command(
                                                server_version,
                                                timeout_ms,
                                            )
                                        )
                                    except Exception as timeout_err:
                                        setattr(pool, "_proactive_statement_timeout_supported", False)
                                        logger.warning(
                                            "MySQL statement timeout unsupported; using application timeout: %s",
                                            timeout_err,
                                        )
                            finally:
                                cursor.close()

                if pool is None:
                    return False

                # `create_engine` is lazy: it validates the URL shape but
                # opens no socket and performs no authentication. Registering
                # the pool here reported a connection with a wrong password,
                # a revoked role or a missing database as "connected" --
                # the UI showed it green and the scheduler kept retrying it.
                #
                # Open one real connection and run a trivial statement so
                # that "established" means "authenticated and reachable".
                try:
                    await asyncio.to_thread(_verify_pool_connectivity, pool)
                except Exception as verify_err:
                    logger.error(
                        "Connection pool for ID %s failed connectivity check: %s",
                        connection_id,
                        verify_err,
                    )
                    try:
                        await asyncio.to_thread(pool.dispose)
                    except Exception:
                        pass
                    return False

                shared_entry = {
                    "pool": pool,
                    "type": conn_type,
                    "datasource_key": datasource_key,
                    "connection_ids": {connection_id},
                    "ref_count": 1,
                    "statement_timeout_ms": timeout_ms if db_url else None,
                    "is_read_only": is_read_only if db_url else None,
                    "is_maven_db": is_maven,
                    "verified": True,
                }
                self.shared_pools[datasource_key] = shared_entry
                self.connection_keys[connection_id] = datasource_key
                self.pools[connection_id] = shared_entry
                logger.info(f"Established connection pool for connection ID {connection_id}")
                return True

        except MavenDBAccessRestrictedError:
            raise
        except Exception as e:
            restricted = unwrap_maven_db_restriction(e)
            if restricted is not None:
                raise restricted
            logger.error(f"Failed to establish connection pool for ID {connection_id}: {e}")
            return False
    
    async def close_connection(self, connection_id: int):
        """Close a pool and remove it."""
        async with self.lock:
            if connection_id in self.pools:
                pool_info = self.pools[connection_id]
                datasource_key = self.connection_keys.pop(
                    connection_id,
                    pool_info.get("datasource_key"),
                )
                del self.pools[connection_id]

                shared_pool = self.shared_pools.get(datasource_key) if datasource_key else None
                if shared_pool is None:
                    logger.info(f"Removed connection mapping for ID {connection_id}")
                    return

                shared_pool["connection_ids"].discard(connection_id)
                shared_pool["ref_count"] = len(shared_pool["connection_ids"])

                if shared_pool["connection_ids"]:
                    logger.info(
                        "Detached connection ID %s from shared pool (shared_refs=%s)",
                        connection_id,
                        shared_pool["ref_count"],
                    )
                    return

                pool = shared_pool["pool"]
                try:
                    if shared_pool["type"] in ["postgresql", "mysql"]:
                        await asyncio.to_thread(pool.dispose)
                    elif shared_pool["type"] == "mongodb":
                        await asyncio.to_thread(pool.close)
                except Exception as e:
                    logger.error(f"Error closing pool {connection_id}: {e}")
                finally:
                    if datasource_key:
                        self.shared_pools.pop(datasource_key, None)
                        try:
                            from nlsql.agent_core.tools import invalidate_langchain_db_cache

                            invalidate_langchain_db_cache(datasource_key=datasource_key)
                        except Exception as exc:
                            logger.warning(
                                "Failed to invalidate langchain SQLDatabase cache for datasource %s: %s",
                                datasource_key[:12],
                                exc,
                            )
                    logger.info(f"Closed and removed pool for ID {connection_id}")
    
    async def close_all_connections(self):
        """Close all connection pools."""
        # Snapshot keys to avoid deadlocks (close_connection also acquires lock)
        async with self.lock:
            connection_ids = list(self.pools.keys())
            
        for conn_id in connection_ids:
            await self.close_connection(conn_id)
    
    async def shutdown(self):
        """Shutdown the connection manager."""
        await self.close_all_connections()
        
# Global connection pool manager
connection_pool = ConnectionPoolManager()

# Shutdown handler to clean up connections when server stops
