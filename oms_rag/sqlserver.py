"""Explicit ODBC execution of a registered read-only OMS plan."""

from contextlib import closing
import os
import re

from .planner import Plan
from .website import lookup
from .queries import ROW_LIMIT, compile_query, read_rows


REFERENCE_ROW_LIMIT = 200

# The Windows service can use its existing SSPI identity to open the session.
# Lock it to the deployment's database user before any query reaches the cursor.
LOCK_OMS_READER = """IF DB_NAME() <> N'omsdata' OR NOT EXISTS (
    SELECT 1 FROM sys.databases WHERE database_id = DB_ID()
    AND is_trustworthy_on = 0 AND is_db_chaining_on = 0
) THROW 51001, 'OMS database isolation required', 1;
EXECUTE AS USER = N'oms_rag_reader' WITH NO REVERT;"""

CHECK_SCOPED_USER = """IF DB_NAME() <> N'omsdata' OR USER_NAME() <> N'oms_rag_reader'
    THROW 51002, 'OMS scoped user required', 1;"""

# Check the effective login/user tokens, including public and inherited roles.
# Only reviewed SELECT templates are executable even after this check succeeds.
READ_ONLY_CHECK = """IF EXISTS (
    SELECT 1 FROM sys.fn_my_permissions(NULL, 'SERVER')
    WHERE permission_name NOT IN ('CONNECT SQL','VIEW ANY DATABASE','VIEW SERVER STATE',
                                  'VIEW ANY DEFINITION')
) OR EXISTS (
    SELECT 1 FROM sys.fn_my_permissions(NULL, 'DATABASE')
    WHERE permission_name NOT IN ('CONNECT','SELECT','VIEW DEFINITION','VIEW DATABASE STATE',
                                  'SHOWPLAN','VIEW ANY COLUMN ENCRYPTION KEY DEFINITION',
                                  'VIEW ANY COLUMN MASTER KEY DEFINITION')
) OR EXISTS (
    SELECT 1 FROM sys.user_token t JOIN sys.database_principals p ON p.principal_id=t.principal_id
    WHERE p.is_fixed_role=1 AND p.name NOT IN ('db_datareader','db_denydatawriter','db_denydatareader')
) OR EXISTS (
    SELECT 1 FROM sys.database_permissions p JOIN sys.user_token t ON t.principal_id=p.grantee_principal_id
    WHERE p.state IN ('G','W') AND (p.state='W' OR p.permission_name NOT IN
          ('CONNECT','SELECT','VIEW DEFINITION','VIEW ANY COLUMN ENCRYPTION KEY DEFINITION',
           'VIEW ANY COLUMN MASTER KEY DEFINITION'))
      AND (p.class<>1 OR ISNULL(OBJECTPROPERTY(p.major_id,'IsMSShipped'),0)=0)
      -- A database-level DENY EXECUTE on this user overrides inherited procedure grants.
      AND NOT (p.class=1 AND p.minor_id=0 AND p.state='G' AND p.permission_name='EXECUTE'
               AND EXISTS (SELECT 1 FROM sys.database_permissions d
                           WHERE d.class=0 AND d.grantee_principal_id=USER_ID()
                             AND d.state='D' AND d.permission_name='EXECUTE'))
) OR EXISTS (
    SELECT 1 FROM sys.schemas s JOIN sys.user_token t ON s.principal_id=t.principal_id
    WHERE s.name NOT IN ('db_datareader','db_denydatareader','db_denydatawriter')
) OR EXISTS (
    SELECT 1 FROM sys.objects o JOIN sys.user_token t ON o.principal_id=t.principal_id
    WHERE o.is_ms_shipped=0
) THROW 51000, 'OMS read-only principal required', 1;"""


def require_readonly_website(cursor):
    # GRANT output can contain authentication metadata. Never return or log its text.
    cursor.execute("SELECT * FROM OPENQUERY(MYSQL, 'SHOW GRANTS')")
    grants = [str(row[0]).upper() for row in cursor.fetchall()]
    if not grants or any(not re.match(r"^GRANT (?:USAGE|SELECT|SHOW VIEW)(?:, (?:SELECT|SHOW VIEW))* ON ", grant)
                         or "WITH GRANT OPTION" in grant for grant in grants):
        raise ValueError("网站链接服务器需要专用只读映射。")


class MissingReadConnection(ValueError):
    pass


class OperationalReadError(RuntimeError):
    """The read session or its permissions failed independently of the query plan."""


class ReadQueryTimeout(RuntimeError):
    """The driver timed out executing a statement after read-only session setup."""


_QUERY_STATE = re.compile(r"\bSQLSTATE (?:42S22|42S02|42000|22018|22003|07006)\b")
# SQLSTATE 42000 covers syntax and access violations. The native diagnostic
# identifies denied reads and the scoped-user checks even on a localized server.
_ACCESS_CODE = re.compile(r"\((?:229|230|262|297|300|916|4060|15151|15247|15517|51000|51001|51002)\)"
                          r"(?=\s*(?:\([A-Za-z]\w*\)\s*)?(?:;|$))")


def is_query_rejection(error: RuntimeError) -> bool:
    return not isinstance(error, OperationalReadError) and bool(_QUERY_STATE.search(str(error)))


def run_sqlserver(plan: Plan) -> tuple[list[dict], bool]:
    sql, params = compile_query(plan)
    return run_read_query(sql, params, plan=plan)


def run_read_query(sql, params, *, plan=None, row_limit=ROW_LIMIT, require_oms_reader=False):
    if type(row_limit) is not int or not 1 <= row_limit <= REFERENCE_ROW_LIMIT:
        raise ValueError("Invalid read query row limit")
    return _read(sql, params, plan=plan, row_limit=row_limit, require_oms_reader=require_oms_reader)


def visible_columns_sql(names=None):
    # Test effective access per column, including column-level grants and denials.
    params = tuple(names or ())
    sql = """SELECT s.name AS schema_name, o.name AS table_name, c.name AS column_name,
        TYPE_NAME(c.system_type_id) AS type_name, c.scale AS scale, c.column_id AS ordinal,
        CASE WHEN c.is_nullable=1 THEN 'YES' ELSE 'NO' END AS nullable
        FROM sys.objects AS o
        JOIN sys.schemas AS s ON s.schema_id=o.schema_id
        JOIN sys.columns AS c ON c.object_id=o.object_id
        WHERE o.type IN ('U','V') AND o.is_ms_shipped=0 AND c.is_hidden=0"""
    if params:
        markers = ", ".join("?" for _ in params)
        sql += f" AND s.name + N'.' + o.name IN ({markers})"
    sql += """
        AND HAS_PERMS_BY_NAME(QUOTENAME(s.name)+'.'+QUOTENAME(o.name),'OBJECT','SELECT',c.name,'COLUMN')=1"""
    return sql, params


def catalog_columns(names=None):
    if names is not None and not names:
        return []
    source, params = visible_columns_sql(names)
    sql = ("SELECT schema_name, table_name, column_name, type_name FROM (" + source
           + ") v ORDER BY schema_name, table_name, ordinal")
    return _read(sql, params, catalog=True)


def _read(sql, params, *, plan=None, catalog=False, row_limit=ROW_LIMIT, require_oms_reader=False):
    setting = "OMS_RAG_READ_DSN"
    connection_string = os.environ.get(setting, "").strip()
    scoped = os.environ.get("OMS_RAG_SCOPED_DSN", "").strip()
    if connection_string and scoped:
        raise ValueError("请只选择一种 OMS 只读连接配置。")
    if not (connection_string or scoped):
        raise MissingReadConnection(f"请先用 {setting} 指定专用只读身份的 SQL Server ODBC 连接串。")
    try:
        import pyodbc
    except ImportError:
        raise RuntimeError("SQL Server 模式需要 pyodbc，请安装 requirements-sqlserver.txt 中的依赖。") from None

    stage = "连接"
    try:
        with closing(pyodbc.connect(scoped or connection_string, readonly=True, autocommit=True, timeout=5)) as connection:
            stage = "设置读取会话"
            connection.timeout = 15
            with closing(connection.cursor()) as cursor:
                stage = "验证只读身份"
                if scoped:
                    cursor.execute(LOCK_OMS_READER)
                if scoped or require_oms_reader:
                    cursor.execute(CHECK_SCOPED_USER)
                cursor.execute(READ_ONLY_CHECK)
                stage = "设置读取会话"
                cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                cursor.execute("SET LOCK_TIMEOUT 3000")
                stage = "执行只读查询"
                if plan and plan.intent == "website.identity":
                    stage = "核对收货批次及网站只读记录"
                    require_readonly_website(cursor)
                    return lookup(cursor, plan.value, server=True, limit=ROW_LIMIT)
                # Check on the same batch as the SELECT as well, so a driver
                # session reset cannot run it with the SSPI bootstrap identity.
                cursor.execute(CHECK_SCOPED_USER + "\n" + sql if scoped or require_oms_reader else sql, params)
                # ODBC can expose an optimizer notice before the SELECT result set.
                while cursor.description is None:
                    if not cursor.nextset():
                        raise RuntimeError("只读查询没有返回结果集。")
                if catalog:
                    return [tuple(row) for row in cursor]
                return read_rows(cursor, row_limit=row_limit)
    except pyodbc.Error as error:
        # Driver messages can contain hostnames, SQL and login details.
        state = str(error.args[0]) if error.args else ""
        diagnostic = f"（SQLSTATE {state}）" if re.fullmatch(r"[A-Z0-9]{5}", state) else ""
        failure = RuntimeError
        if stage != "执行只读查询" or catalog or any(_ACCESS_CODE.search(str(arg)) for arg in error.args[1:]):
            failure = OperationalReadError
        elif state in {"HYT00", "HYT01"}:
            failure = ReadQueryTimeout
        raise failure(f"SQL Server {stage}失败{diagnostic}。请核对只读连接、对象权限或查询超时。") from None
