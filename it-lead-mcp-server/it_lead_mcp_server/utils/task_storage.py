"""
Task Storage for IT Lead MCP Server
Handles storage of received and submitted tasks in PostgreSQL
"""
import json
import time
from datetime import datetime
from typing import Dict, List, Any, Optional
import logging


def format_datetime_value(val):
    """Helper function to safely convert datetime values from PostgreSQL"""
    if val is None:
        return None
    # If it's already a string, return as-is
    if isinstance(val, str):
        return val
    # Otherwise try isoformat() for datetime objects
    try:
        return val.isoformat()
    except AttributeError:
        return str(val)


# Canonical task status set — the single source of truth for the PG CHECK
# (plan P1). The live schema is migrated ONLY by this constant: the constraint
# is rebuilt from it on every init, so a fresh instance and production can
# never drift apart. `queued` and `awaiting_input` were written by the code
# but missing from the CHECK — every such write died in a swallowed
# CheckViolation (task-aichat-v2-002 postmortem).
TASK_STATUSES = (
    'submitted', 'received', 'pending_assignment', 'assigned',
    'requirements_collection', 'queued', 'awaiting_input', 'pending_routing', 'in_progress',
    'blocked', 'review', 'done', 'failed', 'cancelled', 'needs_revision',
    'rework_in_progress', 'regeneration_in_progress',
)

_STATUS_CHECK_SQL = "CHECK (status IN (" + ", ".join(
    "'" + st + "'" for st in TASK_STATUSES) + "))"


class TaskStorage:
    """Handles storage of tasks in PostgreSQL database"""

    def __init__(self, host: str = "localhost", port: int = 5432, database: str = "mcp_registry",
                 user: str = "postgres", password: str = "postgres"):
        self.host = host
        self.port = port
        self.database = database
        self.user = user
        self.password = password
        import threading as _th
        self._tl = _th.local()
        self._main_conn = None
        self._conn_args = {"host": self.host, "port": self.port,
                           "database": self.database, "user": self.user,
                           "password": self.password}
        self.connection = None
        self.backend = None

        try:
            from . import db_compat
            self.connection, self.backend = db_compat.connect(
                host=self.host, port=self.port, database=self.database,
                user=self.user, password=self.password)
            if self.backend == "postgres":
                self._init_db_postgres()
            else:
                self._init_db_sqlite()
            print(f"TaskStorage initialized successfully (backend={self.backend})")
        except Exception as e:
            print(f"Failed to initialize task storage: {e}")
            raise

    @staticmethod
    def _j(v):
        """Parse a JSON column that sqlite stores as TEXT (postgres jsonb
        arrives already parsed). Tolerates double-encoded values."""
        for _ in range(3):
            if isinstance(v, (str, bytes)):
                try:
                    v = json.loads(v)
                except (TypeError, ValueError):
                    return v
            else:
                return v
        return v

    def new_connection(self):
        """A separate connection for background threads.

        psycopg2 connections are not thread-safe: the recovery loop sharing the
        main one raised inside its own thread, so ticks were silently skipped and
        blocked tasks were never woken. Must really open a NEW connection:
        callers close what they get, so falling back to the shared one would
        leave the thread with a closed connection (seen: 'connection already
        closed' right after prereq_satisfied)."""
        try:
            from . import db_compat
            conn, _backend = db_compat.connect(**self._conn_args)
            return conn
        except Exception as e:
            print(f"⚠️ new_connection failed: {e}", flush=True)
            # never hand out the shared connection here: the caller will close it
            return None

    @property
    def connection(self):
        """A connection per thread.

        psycopg2 connections are not thread-safe, and the pipeline runs a thread
        per task plus a recovery sweeper, all sharing one object: the sweeper
        woke a blocked task, called get_task() from its own thread and died in
        a traceback the caller swallowed - so 'prereq_satisfied' appeared while
        the task stayed blocked. SQLite has the same hazard, so db_compat gets
        the same treatment."""
        conn = getattr(self._tl, "conn", None)
        if conn is None and getattr(self, "_conn_args", None):
            try:
                from . import db_compat
                conn, _backend = db_compat.connect(**self._conn_args)
                self._tl.conn = conn
            except Exception as e:
                print(f"⚠️ per-thread connection failed: {e}", flush=True)
                return getattr(self, "_main_conn", None)
        return conn if conn is not None else getattr(self, "_main_conn", None)

    @connection.setter
    def connection(self, value):
        if getattr(self, "_main_conn", None) is None:
            self._main_conn = value
        self._tl.conn = value

    def _connect_postgres(self):
        """Establish connection to PostgreSQL database"""
        try:
            self.connection = self.psycopg2.connect(
                host=self.host,
                port=self.port,
                database=self.database,
                user=self.user,
                password=self.password
            )
            print("Successfully connected to PostgreSQL task storage database")
        except Exception as e:
            print(f"Failed to connect to PostgreSQL: {e}")
            raise

    def _init_db_postgres(self):
        """Initialize the PostgreSQL database and create task_registry table if it doesn't exist"""
        try:
            cursor = self.connection.cursor()

            # Create task_registry table with full lifecycle tracking
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS task_registry (
                    id SERIAL PRIMARY KEY,
                    task_id VARCHAR(255) UNIQUE NOT NULL,
                    title TEXT NOT NULL,
                    description TEXT,
                    submitter VARCHAR(255) NOT NULL,
                    submitter_type VARCHAR(50) NOT NULL CHECK (submitter_type IN ('human', 'agent', 'system', 'api')),
                    transport_channel VARCHAR(50) NOT NULL DEFAULT 'unknown' CHECK (transport_channel IN ('http', 'stdio', 'streamable-http', 'api', 'websocket', 'unknown')),
                    assigned_to VARCHAR(255) DEFAULT 'unassigned',
                    status VARCHAR(50) NOT NULL DEFAULT 'received' CHECK (status IN ('submitted', 'received', 'pending_assignment', 'assigned', 'requirements_collection', 'queued', 'awaiting_input', 'pending_routing', 'in_progress', 'blocked', 'review', 'done', 'failed', 'cancelled', 'needs_revision', 'rework_in_progress', 'regeneration_in_progress')),
                    status_reason TEXT,
                    priority VARCHAR(20) NOT NULL DEFAULT 'medium' CHECK (priority IN ('low', 'medium', 'high', 'critical')),
                    deadline TIMESTAMP,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    assigned_at TIMESTAMP,
                    started_at TIMESTAMP,
                    completed_at TIMESTAMP,
                    source_server VARCHAR(255),
                    target_server VARCHAR(255),
                    result TEXT,
                    metadata JSONB DEFAULT '{}',
                    status_history JSONB DEFAULT '[]',
                    activity JSONB DEFAULT '[]'
                )
            """)

            # Create indexes for better performance
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_task_id ON task_registry(task_id)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_status ON task_registry(status)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_assigned_to ON task_registry(assigned_to)")
            # P7: platform-level state (gates_degraded / registry_degraded /
            # health_reader / reader_dead). DB-backed: an IT Lead restart
            # never loses a raised flag, and the resolved-path reads from here.
            # P6: deployment rows get an explicit lifecycle — after give_up
            # the row is closed (active=false), so the warden stops seeing a
            # dead container through `WHERE active` and ports cannot leak.
            cursor.execute("ALTER TABLE task_deployments ADD COLUMN IF NOT EXISTS active BOOLEAN NOT NULL DEFAULT TRUE")
            cursor.execute("ALTER TABLE task_deployments ADD COLUMN IF NOT EXISTS ended_at TIMESTAMP")
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS platform_state (
                    key TEXT PRIMARY KEY,
                    value JSONB NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            self.connection.commit()
            cursor.close()

            # Update constraint if needed (to add 'submitted' status)
            print("Updating task_registry status constraint if needed...")
            try:
                cursor = self.connection.cursor()
                cursor.execute("""
                    SELECT conname
                    FROM pg_constraint
                    WHERE conrelid = 'task_registry'::regclass
                      AND conname = 'task_registry_status_check'
                """)
                constraint = cursor.fetchone()
                if constraint:
                    print("  Dropping existing status constraint...")
                    cursor.execute("""
                        ALTER TABLE task_registry DROP CONSTRAINT IF EXISTS task_registry_status_check
                    """)
                    self.connection.commit()

                print("  Creating/updating status constraint...")
                cursor.execute("""
                    ALTER TABLE task_registry ADD CONSTRAINT task_registry_status_check
                    CHECK (status IN ('submitted', 'received', 'pending_assignment', 'assigned', 'requirements_collection', 'queued', 'awaiting_input', 'pending_routing', 'in_progress', 'blocked', 'review', 'done', 'failed', 'cancelled', 'needs_revision', 'rework_in_progress', 'regeneration_in_progress'))
                """)
                self.connection.commit()
                cursor.close()
                print("Status constraint updated successfully")
            except Exception as e:
                print(f"  Note: Could not update status constraint (may already exist or user lacks permissions): {e}")

            # Add activity log column for existing databases.
            # Guarded: only ALTER when missing, with a short lock_timeout so a
            # concurrent idle-in-transaction connection can never hang startup.
            try:
                cursor = self.connection.cursor()
                cursor.execute("""
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'task_registry' AND column_name = 'activity'
                """)
                if not cursor.fetchone():
                    cursor.execute("SET lock_timeout = '5s'")
                    cursor.execute("ALTER TABLE task_registry ADD COLUMN IF NOT EXISTS activity JSONB DEFAULT '[]'")
                    cursor.execute("RESET lock_timeout")
                    print("  Added activity column to task_registry")
                self.connection.commit()
                cursor.close()
            except Exception as e:
                print(f"  Note: Could not add activity column: {e}")
                try:
                    self.connection.rollback()
                except Exception as _sil_e:  # P11: silent swallow made visible
                    print(f"⚠️ except-pass task_storage.py:255: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")

        except Exception as e:
            print(f"Error initializing PostgreSQL task storage database: {e}")
            raise

    def _init_db_sqlite(self):
        """SQLite fallback schema: JSON columns stored as TEXT; db_compat
        translates the jsonb idioms to JSON1 functions. No CHECK constraints:
        the status vocabulary evolves (awaiting_input etc.)."""
        cursor = self.connection.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS task_registry (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT UNIQUE NOT NULL,
                title TEXT NOT NULL,
                description TEXT,
                submitter TEXT NOT NULL,
                submitter_type TEXT NOT NULL,
                transport_channel TEXT DEFAULT 'unknown',
                assigned_to TEXT DEFAULT 'unassigned',
                status TEXT NOT NULL DEFAULT 'received',
                status_reason TEXT,
                priority TEXT DEFAULT 'medium',
                deadline TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                assigned_at TEXT,
                started_at TEXT,
                completed_at TEXT,
                source_server TEXT,
                target_server TEXT,
                result TEXT,
                metadata TEXT DEFAULT '{}',
                status_history TEXT DEFAULT '[]',
                activity TEXT DEFAULT '[]',
                archived INTEGER DEFAULT 0
            )
        """)
        try:  # sqlite has no ADD COLUMN IF NOT EXISTS; older fallback DBs lack it
            cursor.execute("ALTER TABLE task_registry ADD COLUMN archived INTEGER DEFAULT 0")
        except Exception as _sil_e:  # P11: silent swallow made visible
            print(f"⚠️ except-pass task_storage.py:297: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_task_id ON task_registry(task_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_status ON task_registry(status)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_assigned_to ON task_registry(assigned_to)")
        self.connection.commit()
        cursor.close()

    def store_received_task(self, task_id: str, title: str, description: str,
                          submitter: str = "unknown", submitter_type: str = "system",
                          transport_channel: str = "unknown", assigned_to: Optional[str] = "unassigned",
                          priority: str = "medium", deadline: Optional[str] = None,
                          source_server: Optional[str] = None, target_server: Optional[str] = None,
                          metadata: Optional[Dict[str, Any]] = None,
                          status: str = "received", status_reason: Optional[str] = None) -> bool:
        """Store a received task in the database with full lifecycle tracking"""
        try:
            cursor = self.connection.cursor()

            # Prepare status history entry
            status_history_entry = {
                "status": status,
                "timestamp": time.time(),
                "reason": status_reason
            }

            # read-modify-write instead of a jsonb upsert: portable across
            # postgres and sqlite, same semantics (merge metadata, append
            # status_history once per status)
            cursor.execute(
                "SELECT metadata, status_history FROM task_registry WHERE task_id = %s",
                (task_id,))
            row = cursor.fetchone()
            meta_json = json.dumps(metadata) if metadata else '{}'
            hist_json = json.dumps([status_history_entry])
            if row:
                try:
                    base_meta = json.loads(row[0]) if isinstance(row[0], str) else (row[0] or {})
                except (TypeError, ValueError):
                    base_meta = {}
                try:
                    hist = json.loads(row[1]) if isinstance(row[1], str) else (row[1] or [])
                except (TypeError, ValueError):
                    hist = []
                if isinstance(base_meta, dict):
                    # always merge into the stored metadata (PG '||' semantics):
                    # an empty/absent patch must not wipe existing keys
                    if metadata:
                        base_meta.update(metadata)
                    meta_json = json.dumps(base_meta)
                if isinstance(hist, list) and not any(
                        isinstance(h, dict) and h.get("status") == status for h in hist):
                    hist.append(status_history_entry)
                hist_json = json.dumps(hist)
                cursor.execute("""
                    UPDATE task_registry SET
                        title = %s, description = %s, submitter = %s, submitter_type = %s,
                        transport_channel = %s, assigned_to = %s, status = %s,
                        status_reason = %s, priority = %s, deadline = %s, source_server = %s,
                        target_server = %s, updated_at = CURRENT_TIMESTAMP,
                        metadata = %s, status_history = %s
                    WHERE task_id = %s
                """, (title, description, submitter, submitter_type, transport_channel,
                      assigned_to, status, status_reason, priority, deadline, source_server,
                      target_server, meta_json, hist_json, task_id))
            else:
                cursor.execute("""
                    INSERT INTO task_registry
                    (task_id, title, description, submitter, submitter_type, transport_channel,
                     assigned_to, status, status_reason, priority, deadline, source_server, target_server,
                     metadata, status_history)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """, (
                    task_id, title, description, submitter, submitter_type, transport_channel,
                    assigned_to, status, status_reason, priority, deadline, source_server, target_server,
                    meta_json, hist_json,
                ))

            self.connection.commit()
            cursor.close()

            print(f"Received task stored: {task_id} (submitter: {submitter}, assigned_to: {assigned_to}, status: {status})")
            return True
        except Exception as e:
            print(f"Error storing received task: {e}")
            import traceback
            traceback.print_exc()
            self.connection.rollback()
            return False

    def store_submitted_task(self, task_id: str, title: str, description: str,
                           target_server: str, priority: str = "medium",
                           deadline: Optional[str] = None, metadata: Optional[Dict[str, Any]] = None) -> bool:
        """Store a submitted task in the database"""
        try:
            cursor = self.connection.cursor()

            cursor.execute("""
                INSERT INTO task_registry (task_id, title, description, status, target_server, priority, deadline, metadata)
                VALUES (%s, %s, %s, 'submitted', %s, %s, %s, %s)
                ON CONFLICT (task_id)
                DO UPDATE SET
                    title = EXCLUDED.title,
                    description = EXCLUDED.description,
                    status = 'submitted',
                    target_server = EXCLUDED.target_server,
                    priority = EXCLUDED.priority,
                    deadline = EXCLUDED.deadline,
                    updated_at = CURRENT_TIMESTAMP,
                    metadata = EXCLUDED.metadata
            """, (
                task_id, title, description, target_server, priority,
                deadline, json.dumps(metadata) if metadata else None
            ))

            self.connection.commit()
            cursor.close()

            print(f"Submitted task stored: {task_id}")
            return True
        except Exception as e:
            print(f"Error storing submitted task: {e}")
            self.connection.rollback()
            return False

    def update_task_status(self, task_id: str, status: str, result: Optional[str] = None) -> bool:
        """Update the status of a task"""
        try:
            cursor = self.connection.cursor()

            if result:
                cursor.execute("""
                    UPDATE task_registry
                    SET status = %s, result = %s, updated_at = CURRENT_TIMESTAMP
                    WHERE task_id = %s
                """, (status, result, task_id))
            else:
                cursor.execute("""
                    UPDATE task_registry
                    SET status = %s, updated_at = CURRENT_TIMESTAMP
                    WHERE task_id = %s
                """, (status, task_id))

            affected_rows = cursor.rowcount
            self.connection.commit()
            cursor.close()

            if affected_rows > 0:
                print(f"Task status updated: {task_id} -> {status}")
                return True
            else:
                print(f"Task not found for status update: {task_id}")
                return False
        except Exception as e:
            print(f"Error updating task status: {e}")
            self.connection.rollback()
            return False

    def get_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        """Get a specific task by ID from task_registry table"""
        try:
            cursor = self.connection.cursor()

            cursor.execute("""
                SELECT id, task_id, title, description, submitter, submitter_type, transport_channel,
                       status, status_reason, assigned_to, priority, deadline,
                       created_at, updated_at, assigned_at, started_at, completed_at,
                       source_server, target_server, result, metadata, status_history
                FROM task_registry
                WHERE task_id = %s
            """, (task_id,))

            row = cursor.fetchone()
            cursor.close()

            if row:
                return {
                    "id": row[0],
                    "task_id": row[1],
                    "title": row[2],
                    "description": row[3],
                    "submitter": row[4],
                    "submitter_type": row[5],
                    "transport_channel": row[6],
                    "status": row[7],
                    "status_reason": row[8],
                    "assigned_to": row[9],
                    "priority": row[10],
                    "deadline": format_datetime_value(row[11]),
                    "created_at": format_datetime_value(row[12]),
                    "updated_at": format_datetime_value(row[13]),
                    "assigned_at": format_datetime_value(row[14]),
                    "started_at": format_datetime_value(row[15]),
                    "completed_at": format_datetime_value(row[16]),
                    "source_server": row[17],
                    "target_server": row[18],
                    "result": row[19],
                    "metadata": self._j(row[20]),
                    "status_history": self._j(row[21])
                }

            return None
        except Exception as e:
            print(f"Error getting task: {e}")
            import traceback
            traceback.print_exc()
            return None

    def get_tasks_by_status(self, status: str) -> List[Dict[str, Any]]:
        """Get all tasks with a specific status"""
        try:
            cursor = self.connection.cursor()

            cursor.execute("""
                SELECT id, task_id, title, description, submitter, submitter_type, transport_channel,
                       status, status_reason, assigned_to, priority, deadline,
                       created_at, updated_at, assigned_at, started_at, completed_at,
                       source_server, target_server, result, metadata, status_history
                FROM task_registry
                WHERE status = %s
                ORDER BY created_at DESC
            """, (status,))

            rows = cursor.fetchall()
            cursor.close()

            tasks = []
            for row in rows:
                tasks.append({
                    "id": row[0],
                    "task_id": row[1],
                    "title": row[2],
                    "description": row[3],
                    "submitter": row[4],
                    "submitter_type": row[5],
                    "transport_channel": row[6],
                    "status": row[7],
                    "status_reason": row[8],
                    "assigned_to": row[9],
                    "priority": row[10],
                    "deadline": format_datetime_value(row[11]),
                    "created_at": format_datetime_value(row[12]),
                    "updated_at": format_datetime_value(row[13]),
                    "assigned_at": format_datetime_value(row[14]),
                    "started_at": format_datetime_value(row[15]),
                    "completed_at": format_datetime_value(row[16]),
                    "source_server": row[17],
                    "target_server": row[18],
                    "result": row[19],
                    "metadata": self._j(row[20]),
                    "status_history": self._j(row[21])
                })

            return tasks
        except Exception as e:
            print(f"Error getting tasks by status: {e}")
            import traceback
            traceback.print_exc()
            return []

    def get_all_tasks(self) -> List[Dict[str, Any]]:
        """Get all tasks from the registry"""
        try:
            cursor = self.connection.cursor()

            cursor.execute("""
                SELECT id, task_id, title, description, submitter, submitter_type, transport_channel,
                       status, status_reason, assigned_to, priority, deadline,
                       created_at, updated_at, assigned_at, started_at, completed_at,
                       source_server, target_server, result, metadata, status_history,
                       COALESCE(archived, false) AS archived
                FROM task_registry
                ORDER BY created_at DESC
            """)

            rows = cursor.fetchall()
            cursor.close()

            tasks = []
            for row in rows:
                tasks.append({
                    "id": row[0],
                    "task_id": row[1],
                    "title": row[2],
                    "description": row[3],
                    "submitter": row[4],
                    "submitter_type": row[5],
                    "transport_channel": row[6],
                    "status": row[7],
                    "status_reason": row[8],
                    "assigned_to": row[9],
                    "priority": row[10],
                    "deadline": format_datetime_value(row[11]),
                    "created_at": format_datetime_value(row[12]),
                    "updated_at": format_datetime_value(row[13]),
                    "assigned_at": format_datetime_value(row[14]),
                    "started_at": format_datetime_value(row[15]),
                    "completed_at": format_datetime_value(row[16]),
                    "source_server": row[17],
                    "target_server": row[18],
                    "result": row[19],
                    "metadata": self._j(row[20]),
                    "status_history": self._j(row[21]),
                    "archived": row[22]
                })

            return tasks
        except Exception as e:
            print(f"Error getting all tasks: {e}")
            import traceback
            traceback.print_exc()
            return []

    def fetch_all_tasks(self, limit: int = 100, offset: int = 0, status_filter: Optional[str] = None) -> List[Dict[str, Any]]:
        """Fetch all tasks from the registry with optional status filter and pagination"""
        try:
            cursor = self.connection.cursor()

            # Build query with optional status filter
            query = """
                SELECT id, task_id, title, description, submitter, submitter_type, transport_channel,
                       status, status_reason, assigned_to, priority, deadline,
                       created_at, updated_at, assigned_at, started_at, completed_at,
                       source_server, target_server, result, metadata, status_history
                FROM task_registry
            """
            params = []

            if status_filter:
                query += " WHERE status = %s"
                params.append(status_filter)

            query += " ORDER BY created_at DESC LIMIT %s OFFSET %s"

            cursor.execute(query, params + [limit, offset])

            rows = cursor.fetchall()
            cursor.close()

            tasks = []
            for row in rows:
                tasks.append({
                    "id": row[0],
                    "task_id": row[1],
                    "title": row[2],
                    "description": row[3],
                    "submitter": row[4],
                    "submitter_type": row[5],
                    "transport_channel": row[6],
                    "status": row[7],
                    "status_reason": row[8],
                    "assigned_to": row[9],
                    "priority": row[10],
                    "deadline": format_datetime_value(row[11]),
                    "created_at": format_datetime_value(row[12]),
                    "updated_at": format_datetime_value(row[13]),
                    "assigned_at": format_datetime_value(row[14]),
                    "started_at": format_datetime_value(row[15]),
                    "completed_at": format_datetime_value(row[16]),
                    "source_server": row[17],
                    "target_server": row[18],
                    "result": row[19],
                    "metadata": self._j(row[20]),
                    "status_history": self._j(row[21])
                })

            return tasks
        except Exception as e:
            print(f"Error fetching all tasks: {e}")
            import traceback
            traceback.print_exc()
            return []

    def delete_task(self, task_id: str) -> bool:
        """Delete a specific task from the registry. Returns True if deleted, False if not found."""
        try:
            cursor = self.connection.cursor()
            cursor.execute("DELETE FROM task_registry WHERE task_id = %s", (task_id,))
            deleted = cursor.rowcount > 0
            self.connection.commit()
            cursor.close()

            if deleted:
                print(f"Successfully deleted task: {task_id}")
            else:
                print(f"Task not found for deletion: {task_id}")
            return deleted
        except Exception as e:
            print(f"Error deleting task {task_id}: {e}")
            import traceback
            traceback.print_exc()
            return False

    def _get_task_metadata(self, task_id: str) -> Optional[str]:
        """Get current metadata for a task"""
        task = self.get_task(task_id)
        if task:
            return task.get("metadata")
        return None

    def update_task_result_reference(
        self,
        task_id: str,
        storage_ref: Dict[str, Any],
        metadata: Optional[Dict[str, Any]] = None,
        update_status: bool = True
    ) -> bool:
        """
        Update task with result storage reference.

        Instead of storing full result in DB, stores reference in metadata:
        {
            "storage_type": "git",
            "path": "results/task-123/",
            "commit_sha": "a1b2c3d4...",
            "file_path": "/var/mcp-results/results/task-123/result.py"
        }

        Args:
            task_id: Task identifier
            storage_ref: Storage reference dict from ResultRouter
            metadata: Additional metadata
            update_status: If True, updates status to 'done'. Set to False for workflow sequences.

        Returns:
            True if update succeeded
        """
        try:
            cursor = self.connection.cursor()

            # Build result reference JSON
            result_ref = {
                "storage_type": storage_ref.get("storage_type", "inline"),
                "path": storage_ref.get("path", ""),
                "commit_sha": storage_ref.get("commit_sha"),
                "file_path": storage_ref.get("code_file") or storage_ref.get("file_path")
            }

            # Merge with existing metadata
            existing_meta = {}
            task = self.get_task(task_id)
            if task and task.get("metadata"):
                try:
                    existing_meta = json.loads(task["metadata"]) if isinstance(task["metadata"], str) else task["metadata"]
                except BaseException as _sil_e:  # P11: silent swallow made visible
                    print(f"⚠️ except-pass task_storage.py:741: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")

            # Update metadata with result reference
            existing_meta["result_reference"] = result_ref
            existing_meta["completed_at"] = datetime.now().isoformat()

            cursor.execute("""
                UPDATE task_registry
                SET metadata = jsonb_set(
                    COALESCE(metadata, '{}'::jsonb),
                    '{result_reference}', %s::jsonb
                ),
                    updated_at = CURRENT_TIMESTAMP
                WHERE task_id = %s
            """, (json.dumps(result_ref), task_id))

            affected_rows = cursor.rowcount

            if affected_rows > 0:
                print(f"Task result reference updated: {task_id}")
                if update_status:
                    cursor.execute("UPDATE task_registry SET status = %s, updated_at = CURRENT_TIMESTAMP WHERE task_id = %s",
                                  ("done", task_id))
                    self.connection.commit()
                    print(f"Task {task_id} status updated to done, call_source=task_storage")
                else:
                    self.connection.commit()
                    print(f"Task {task_id} result reference updated (status NOT updated - workflow in progress)")
            else:
                print(f"Task not found for result reference update: {task_id}")

            cursor.close()
            return affected_rows > 0
        except Exception as e:
            print(f"Error updating task result reference: {e}")
            import traceback
            traceback.print_exc()
            self.connection.rollback()
            return False

    def update_task_with_git_url(self, task_id: str, git_url: str, deployment_url: str = None) -> bool:
        """
        Update task with Git URL result (for background thread updates).

        This method is called by background threads to update task status
        when async processing completes.

        Args:
            task_id: Task identifier
            git_url: Git URL from the agent
            deployment_url: Optional deployment URL if app was deployed

        Returns:
            True if update succeeded
        """
        try:
            cursor = self.connection.cursor()

            # Build metadata update
            metadata_update = {
                "storage_type": "git",
                "git_url": git_url,
                "path": git_url
            }
            if deployment_url:
                metadata_update["deployment_url"] = deployment_url

            # Update status to done and add Git URL to metadata
            cursor.execute("""
                UPDATE task_registry
                SET status = %s,
                    status_reason = %s,
                    metadata = metadata || %s::jsonb,
                    updated_at = CURRENT_TIMESTAMP
                WHERE task_id = %s
            """, (
                "done",
                "Task completed successfully. Result stored at: " + git_url,
                json.dumps(metadata_update),
                task_id
            ))

            affected_rows = cursor.rowcount
            self.connection.commit()
            cursor.close()

            if affected_rows > 0:
                msg = f"Task {task_id} updated with Git URL"
                if deployment_url:
                    msg += f" and deployment URL: {deployment_url}"
                print(msg)
                return True
            else:
                print(f"Task {task_id} not found for Git URL update")
                return False

        except Exception as e:
            print(f"Error updating task with Git URL: {e}")
            import traceback
            traceback.print_exc()
            self.connection.rollback()
            return False

    def close(self):
        """Close the database connection"""
        if self.connection:
            self.connection.close()
            print("Task storage database connection closed")

    def update_task_status_only(self, task_id: str, status: str, status_reason: str,
                               metadata: Optional[Dict[str, Any]] = None) -> bool:
        """
        Update task status without adding duplicate history entries.

        This method is used by _update_task_status to update status
        without duplicating entries in the status history.

        Args:
            task_id: Task identifier
            status: New status
            status_reason: Reason for status change
            metadata: Optional metadata to update

        Returns:
            True if update succeeded
        """
        try:
            cursor = self.connection.cursor()
            entry = json.dumps({"status": status, "timestamp": time.time(), "reason": status_reason})
            append_hist = """status_history = COALESCE(status_history, '[]'::jsonb) || %s::jsonb,"""
            if metadata:
                cursor.execute("""
                    UPDATE task_registry
                    SET status = %s,
                        status_reason = %s,
                        metadata = COALESCE(metadata, '{}'::jsonb) || %s::jsonb,
                        status_history = COALESCE(status_history, '[]'::jsonb) || %s::jsonb
                    WHERE task_id = %s
                """, (status, status_reason, json.dumps(metadata), "[" + entry + "]", task_id))
            else:
                cursor.execute("""
                    UPDATE task_registry
                    SET status = %s,
                        status_reason = %s,
                        status_history = COALESCE(status_history, '[]'::jsonb) || %s::jsonb
                    WHERE task_id = %s
                """, (status, status_reason, "[" + entry + "]", task_id))

            affected_rows = cursor.rowcount
            self.connection.commit()
            cursor.close()

            if affected_rows > 0:
                print(f"Task {task_id} status updated to {status}")
                return True
            else:
                print(f"Task {task_id} not found for status update")
                return False

        except Exception as e:
            # P1: a silent False is forbidden. The reason goes to stderr
            # (journald survives a dead task_registry) and, best-effort, to
            # the task's own activity log.
            import sys as _sys
            import traceback
            print(f"Error updating task status: {e}")
            traceback.print_exc()
            try:
                self.connection.rollback()
            except Exception as _sil_e:  # P11: silent swallow made visible
                print(f"⚠️ except-pass task_storage.py:911: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
            _sys.stderr.write(f"status_write_failed {task_id} -> {status}: {e}\n")
            try:
                self.log_activity(task_id, "status_write_failed", agent="system",
                                  detail=f"{status}: {str(e)[:200]}")
            except Exception as _sil_e:  # P11: silent swallow made visible
                print(f"⚠️ except-pass task_storage.py:917: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
            return False

    def read_short(self, sql, params=None):
        """B5: one-shot read on a DEDICATED short-lived connection.

        The shared self.connection is a single psycopg2 connection used by
        every thread of the process; psycopg2 connections are not
        thread-safe, and hot-path reads from concurrent threads (slot alert
        check, queue status display) raced on it. A fresh connection per
        read removes the sharing; OperationalError on connect is retried
        (transient), never silently fail-closed. Returns the first column of
        the first row, or None."""
        import psycopg2
        last = None
        for _ in range(3):
            conn = None
            try:
                conn = psycopg2.connect(**self._conn_args)
                cur = conn.cursor()
                cur.execute(sql, params or ())
                row = cur.fetchone()
                return row[0] if row else None
            except psycopg2.Error as e:
                last = e
                time.sleep(0.2)
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception as _sil_e:  # P11: silent swallow made visible
                        print(f"⚠️ except-pass task_storage.py:948: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
        raise last

    def log_activity(self, task_id: str, event: str, agent: Optional[str] = None,
                     detail: Optional[str] = None) -> bool:
        """Append a team-activity event (who was called, when it finished, etc.).

        Each entry: {ts, event, agent, detail}. Non-fatal on error.
        """
        try:
            cursor = self.connection.cursor()
            now = time.time()
            entry = json.dumps({"ts": now, "event": event,
                                "agent": agent, "detail": (detail[:2000] if detail else None)})
            # B3 protection layer: the same event+detail within 2s of the last
            # entry is a double-write (one source firing twice), not a real
            # repeat — the agent's own repeated commands are seconds/minutes
            # apart and pass through. Investigation 15.12 found no live double
            # writer; this guards against future ones.
            try:
                cursor.execute("SELECT activity::jsonb -> -1 FROM task_registry "
                               "WHERE task_id=%s", (task_id,))
                r0 = cursor.fetchone()
                last = r0[0] if r0 else None
                if isinstance(last, str):
                    last = json.loads(last)
                if (isinstance(last, dict) and last.get("event") == event
                        and last.get("detail") == json.loads(entry)["detail"]
                        and now - float(last.get("ts", 0)) < 2.0):
                    cursor.close()
                    return True
            except Exception as _sil_e:  # P11: silent swallow made visible
                print(f"⚠️ except-pass task_storage.py:980: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
            cursor.execute("""
                UPDATE task_registry
                SET activity = COALESCE(activity, '[]'::jsonb) || %s::jsonb
                WHERE task_id = %s
            """, ("[" + entry + "]", task_id))
            self.connection.commit()
            cursor.close()
            return True
        except Exception as e:
            print(f"Error logging activity for {task_id}: {e}")
            try:
                self.connection.rollback()
            except Exception as _sil_e:  # P11: silent swallow made visible
                print(f"⚠️ except-pass task_storage.py:994: {type(_sil_e).__name__}: {str(_sil_e)[:120]}")
            return False

    def get_task_activity(self, task_id: str):
        """Return the activity log list for a task (empty list if none)."""
        try:
            cursor = self.connection.cursor()
            cursor.execute("SELECT activity FROM task_registry WHERE task_id = %s", (task_id,))
            row = cursor.fetchone()
            cursor.close()
            if not row or row[0] is None:
                return []
            return row[0] if isinstance(row[0], list) else json.loads(row[0])
        except Exception as e:
            print(f"Error reading activity for {task_id}: {e}")
            return []
