"""Windows operator CLI and pythonw watchdog for the OMS HTTPS endpoint."""
import argparse
import errno
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import http.client
import ipaddress
import json
import logging
from logging.handlers import RotatingFileHandler
import msvcrt
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import time

import psutil

SCRIPT = Path(__file__).resolve()
ROOT = SCRIPT.parents[1]
sys.path.insert(0, str(ROOT))

HOME_DIR = Path(os.environ["LOCALAPPDATA"]) / "OMS-RAG-Public"
HOST, PORT = os.environ.get("OMS_RAG_HOST", "127.0.0.1"), 8113
VPN_HOSTS = tuple(host.strip() for host in os.environ.get("OMS_RAG_VPN_HOSTS", "").split(",") if host.strip())
USE_HTTPS = os.environ.get("OMS_RAG_HTTPS") == "1"
PYTHONW = ROOT / "var/web-venv/Scripts/pythonw.exe"
CERT, KEY = HOME_DIR / "service.crt", HOME_DIR / "service.key"
PAUSED = HOME_DIR / "paused"
LOG = HOME_DIR / "watchdog.jsonl"
DSNS = ("OMS_RAG_READ_DSN", "OMS_RAG_SCOPED_DSN")
ARGS = [str(SCRIPT), "serve"]


def emit(event, **fields):
    record = dict(time=datetime.now(timezone.utc).isoformat(), event=event, address=f"{HOST}:{PORT}", **fields)
    line = json.dumps(record, ensure_ascii=False)
    handler = RotatingFileHandler(LOG, maxBytes=2_000_000, backupCount=4, encoding="utf-8")
    try:
        handler.emit(logging.LogRecord("watchdog", logging.INFO, "", 0, line, (), None))
    finally:
        handler.close()
    if sys.stdout:
        print(line)


@contextmanager
def control_lock():
    with (HOME_DIR / "control.lock").open("a+b") as lock:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def provision():
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    if CERT.exists() != KEY.exists():
        raise ValueError("Incomplete TLS key pair; inspect the deployment directory.")
    if not CERT.exists():
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, HOST)])
        now = datetime.now(timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
                .not_valid_after(now + timedelta(days=365))
                .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(HOST))]), False)
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
                .add_extension(x509.ExtendedKeyUsage([x509.ExtendedKeyUsageOID.SERVER_AUTH]), False)
                .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()), False)
                .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
                .sign(key, hashes.SHA256()))
        KEY.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption()))
        CERT.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    emit("provisioned", certificate_sha256=hashlib.sha256(ssl.PEM_cert_to_DER_cert(CERT.read_text())).hexdigest())


def configure_dsns():
    file = HOME_DIR / "database.json"
    if file.exists():
        settings = json.loads(file.read_text(encoding="utf-8-sig"))
        if not isinstance(settings, dict) or settings.keys() - set(DSNS):
            raise ValueError("Invalid database.json keys.")
        for key, value in settings.items():
            if not isinstance(value, str):
                raise ValueError("Invalid database.json value.")
            os.environ[key] = value


def service_hosts():
    assigned = {addr.address for addrs in psutil.net_if_addrs().values() for addr in addrs
                if addr.family == socket.AF_INET}
    return [HOST, *(host for host in VPN_HOSTS if host in assigned)]


def owners():
    return sorted({c.pid for c in psutil.net_connections(kind="tcp") if c.status == psutil.CONN_LISTEN
                   and c.laddr.port == PORT and c.laddr.ip in (HOST, *VPN_HOSTS, "0.0.0.0", "::")})


def managed(pid):
    try:
        proc = psutil.Process(pid)
        valid = (Path(proc.exe()) in {PYTHONW, Path(sys.base_prefix) / "pythonw.exe"}
                 and proc.cmdline()[1:] == ARGS
                 and proc.username().casefold() == psutil.Process().username().casefold())
        return proc if valid else None
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return None


def health():
    if USE_HTTPS:
        context = ssl.create_default_context(cafile=str(CERT))
        conn = http.client.HTTPSConnection(HOST, PORT, context=context, timeout=2)
    else:
        conn = http.client.HTTPConnection(HOST, PORT, timeout=2)
    try:
        conn.request("GET", "/health")
        response = conn.getresponse()
        if response.status != 200:
            return False
        data = json.loads(response.read(1024))
        return isinstance(data, dict) and data.get("service") == "oms-rag" and data.get("status") == "ok"
    except (OSError, ValueError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def terminate(proc):
    try:
        proc.terminate()  # psutil checks creation time before terminating a PID.
        proc.wait(6)
    except psutil.NoSuchProcess:
        pass


def inspect_port():
    pids = owners()
    if len(pids) == 1 and (proc := managed(pids[0])):
        bound = {c.laddr.ip for c in proc.net_connections(kind="tcp")
                 if c.status == psutil.CONN_LISTEN and c.laddr.port == PORT}
        return ("healthy" if set(service_hosts()) <= bound and health() else "unhealthy"), proc, pids
    return ("port_conflict" if pids else "down"), None, pids


def supervise(action):
    if action == "stop":
        PAUSED.touch()
    elif action == "start":
        PAUSED.unlink(missing_ok=True)
    state, proc, pids = inspect_port()
    if action == "status":
        emit("status", state=state, pids=pids, paused=PAUSED.exists(),
             database_configured={name: bool(os.environ.get(name)) for name in DSNS})
        return 0 if state == "healthy" else 1
    if state == "port_conflict":
        emit("port_conflict", pids=pids, action=action)
        return 2
    if PAUSED.exists():
        if proc:
            terminate(proc)
        emit("paused", action=action, previous_pids=pids)
        return 0
    if state == "healthy":
        emit("already_running", pid=proc.pid)
        return 0
    if proc:
        emit("unhealthy_restart", pid=proc.pid)
        terminate(proc)
    child = subprocess.Popen([str(PYTHONW), *ARGS], cwd=ROOT, creationflags=subprocess.CREATE_NO_WINDOW,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        state, proc, pids = inspect_port()
        if state == "healthy":
            emit("started", pid=proc.pid)
            return 0
        if state == "port_conflict":
            emit("port_conflict", pids=pids, action=action)
            return 2
        if child.poll() is not None:
            break
        time.sleep(.25)
    # A timed-out launcher may still own a venv redirector and a worker.
    # Reap only this launch tree before the next scheduled retry.
    exit_code = child.poll()
    if exit_code is None:
        try:
            launcher = psutil.Process(child.pid)
            for worker in launcher.children(recursive=True):
                if managed(worker.pid):
                    terminate(worker)
        except psutil.NoSuchProcess:
            pass
        child.terminate()
        child.wait(6)
    emit("start_failed", launcher_pid=child.pid, exit_code=exit_code)
    return 3


def serve():
    import uvicorn
    from oms_rag.web import create_app
    handler = RotatingFileHandler(HOME_DIR / "server.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, handlers=[handler],
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        configure_dsns()
        app = create_app(target=os.environ.get("OMS_RAG_TARGET", "demo"), log_path=HOME_DIR / "requests.jsonl")
        tls = {"ssl_certfile": str(CERT), "ssl_keyfile": str(KEY)} if USE_HTTPS else {}
        config = uvicorn.Config(app, **tls, log_config=None,
                                access_log=False, proxy_headers=False)
        with ExitStack() as stack:
            sockets = []
            for host in service_hosts():
                sock = stack.enter_context(socket.socket())
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                sock.bind((host, PORT))
                sockets.append(sock)
            uvicorn.Server(config).run(sockets=sockets)
    except Exception:
        logging.exception("OMS HTTPS startup or runtime failure")
        return 1
    return 0


def watch_session():
    """Run the existing five-minute check in the Windows session that logged in."""
    with (HOME_DIR / "session-watchdog.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as error:
            if error.errno != errno.EACCES:
                raise
            return 0  # Another logged-in session for this account already supervises 8113.
        emit("session_watchdog_started", pid=os.getpid(), interval=300)
        while (HOME_DIR / "session-watchdog.enabled").is_file():
            try:
                with control_lock():
                    supervise("check")
            except Exception as error:
                emit("control_error", action="check", error=type(error).__name__, detail=str(error))
            time.sleep(300)
    return 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("provision", "serve", "check", "start", "stop", "status", "watch-session"))
    action = parser.parse_args().action
    if action == "serve":
        return serve()
    if not HOME_DIR.is_dir():
        parser.exit(1, "Run tools/install_windows.ps1 first.\n")
    try:
        if action == "watch-session":
            return watch_session()
        with control_lock():
            if action == "provision":
                provision()
                return 0
            if action == "status":
                configure_dsns()
            return supervise(action)
    except Exception as error:
        emit("control_error", action=action, error=type(error).__name__, detail=str(error))
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
