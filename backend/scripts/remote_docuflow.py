"""Temporary SSH forwarding for the DBeaver docuflow profile; no saved credentials."""

from contextlib import contextmanager
import getpass
import os
from pathlib import Path
import socket
import subprocess
import time


def add_remote_arguments(parser):
    parser.add_argument(
        "--remote-docuflow",
        action="store_true",
        help="Use the DBeaver SSH target; never fall back to local DB.",
    )
    parser.add_argument("--ssh-host", default="149.28.23.31")
    parser.add_argument("--ssh-user", default="adminuser")
    parser.add_argument("--ssh-key", type=Path, default=Path.home() / ".ssh/id_ed25519")
    parser.add_argument("--ssh-port", type=int, default=22)
    parser.add_argument("--remote-db-host", default="172.18.0.2")
    parser.add_argument("--remote-db-port", type=int, default=5432)
    parser.add_argument("--remote-db-name", default="docuflow")
    parser.add_argument("--remote-db-user", default="docuflow")
    parser.add_argument(
        "--embedding-base-url",
        help="Override Ollama endpoint for this run (no .env changes).",
    )


@contextmanager
def connection_settings(args):
    """Load local configuration first, then override DB only for this process.

    Password comes from DOCUFLOW_REMOTE_DB_PASSWORD or a hidden terminal prompt.
    SSH uses the existing agent/key and known_hosts. Authentication failures never
    cause local fallback. The process owns and closes only its own temporary tunnel.
    """
    from dotenv import load_dotenv
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import URL

    load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=False)
    previous = {key: os.environ.get(key) for key in ("DATABASE_URL", "OLLAMA_BASE_URL")}
    tunnel = None
    try:
        if args.embedding_base_url:
            os.environ["OLLAMA_BASE_URL"] = args.embedding_base_url.rstrip("/")
        if not args.remote_docuflow:
            yield
            return
        if not args.ssh_key.is_file():
            raise ValueError(f"SSH key file not found: {args.ssh_key}")
        password = os.getenv("DOCUFLOW_REMOTE_DB_PASSWORD")
        if password is None:
            import sys

            if not sys.stdin.isatty():
                raise ValueError(
                    "Run in an interactive PowerShell to enter the remote DB password, "
                    "or set DOCUFLOW_REMOTE_DB_PASSWORD in the process environment."
                )
            password = getpass.getpass(
                f"Remote PostgreSQL password ({args.remote_db_user}@{args.remote_db_name}): "
            )
        if not password:
            raise ValueError("Remote DB password is empty.")
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        command = [
            "ssh",
            "-N",
            "-T",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "ExitOnForwardFailure=yes",
            "-o",
            "ConnectTimeout=8",
            "-o",
            "ServerAliveInterval=15",
            "-o",
            "ServerAliveCountMax=2",
            "-p",
            str(args.ssh_port),
            "-i",
            str(args.ssh_key),
            "-L",
            f"127.0.0.1:{port}:{args.remote_db_host}:{args.remote_db_port}",
            f"{args.ssh_user}@{args.ssh_host}",
        ]
        tunnel = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        for _ in range(100):
            if tunnel.poll() is not None:
                raise ValueError(
                    "SSH tunnel could not start. Check key/ssh-agent/known_hosts with normal ssh first. "
                    "No local DB fallback was attempted."
                )
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.1)
        else:
            raise ValueError("SSH tunnel startup timed out.")
        url = URL.create(
            "postgresql+psycopg",
            username=args.remote_db_user,
            password=password,
            host="127.0.0.1",
            port=port,
            database=args.remote_db_name,
        )
        # Confirm actual PostgreSQL authentication before exposing the temporary URL.
        engine = create_engine(
            url, connect_args={"connect_timeout": 8}, hide_parameters=True
        )
        try:
            with engine.connect() as connection:
                connection.execute(text("SET TRANSACTION READ ONLY"))
                actual = connection.scalar(text("SELECT current_database()"))
                if actual != args.remote_db_name:
                    raise ValueError("Unexpected database name; stopped.")
        except Exception:
            raise ValueError(
                "Remote PostgreSQL connection failed. Verify the DB password (not the SSH key passphrase), "
                "DB host and username from DBeaver. No local DB fallback was attempted."
            ) from None
        finally:
            engine.dispose()
        os.environ["DATABASE_URL"] = url.render_as_string(hide_password=False)
        print(
            f"REMOTE DB: SSH {args.ssh_user}@{args.ssh_host}:{args.ssh_port} -> "
            f"{args.remote_db_host}:{args.remote_db_port}/{args.remote_db_name} "
            f"(temporary localhost:{port}; read-only queries)",
            flush=True,
        )
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        if tunnel is not None:
            if tunnel.poll() is None:
                tunnel.terminate()
                try:
                    tunnel.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    tunnel.kill()
                    tunnel.wait(timeout=5)
            if tunnel.stderr:
                tunnel.stderr.close()


def self_test():
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    args = SimpleNamespace(
        remote_docuflow=True,
        embedding_base_url=None,
        ssh_key=Path(__file__),
        ssh_host="example.invalid",
        ssh_user="fixture",
        ssh_port=22,
        remote_db_host="127.0.0.1",
        remote_db_port=5432,
        remote_db_name="docuflow",
        remote_db_user="docuflow",
    )
    process, engine = MagicMock(), MagicMock()
    process.poll.return_value = None
    engine.connect.return_value.__enter__.return_value.scalar.return_value = "docuflow"
    with patch.dict(
        os.environ,
        {"DOCUFLOW_REMOTE_DB_PASSWORD": "fixture-only", "DATABASE_URL": "original"},
    ), patch("subprocess.Popen", return_value=process), patch(
        "socket.create_connection"
    ), patch(
        "sqlalchemy.create_engine", return_value=engine
    ), patch(
        "builtins.print"
    ):
        try:
            with connection_settings(args):
                assert "127.0.0.1" in os.environ["DATABASE_URL"]
                raise RuntimeError("fixture body failure")
        except RuntimeError:
            pass
        assert os.environ["DATABASE_URL"] == "original"
        process.terminate.assert_called_once()
        process.wait.assert_called_once()
        engine.dispose.assert_called_once()
        engine.connect.side_effect = RuntimeError("fixture-only must not leak")
        try:
            with connection_settings(args):
                raise AssertionError("Failed authentication must not yield.")
        except ValueError as error:
            assert "fixture-only" not in str(error)
            assert "No local DB fallback" in str(error)
        else:
            raise AssertionError("Failed authentication accepted.")
    print(
        "PASS: SSH tunnel cleanup, environment restoration, auth failure stops without fallback (mocked)."
    )
