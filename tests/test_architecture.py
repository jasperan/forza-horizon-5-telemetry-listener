"""Architecture rules that used to live as prose in CLAUDE.md, enforced by tests."""

import ast
import inspect
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml
from fastapi.testclient import TestClient

import app
from src.api.routes import create_app
from src.db_writer import create_pool

ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT / "dashboard"

# Every non-test module that ships with the platform or the legacy listener.
SOURCES = [ROOT / "app.py", ROOT / "listener.py", *sorted((ROOT / "src").rglob("*.py"))]


def _imports(path: Path) -> list[ast.stmt]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))]


def _imports_struct(node: ast.stmt) -> bool:
    if isinstance(node, ast.Import):
        return any(alias.name.split(".")[0] == "struct" for alias in node.names)
    return (node.module or "").split(".")[0] == "struct"


def test_wire_format_is_parsed_only_in_data_packet():
    """src/data_packet.py owns the struct layout; every other module goes through ForzaDataPacket."""
    offenders = [
        path.relative_to(ROOT).as_posix()
        for path in SOURCES
        if path.name != "data_packet.py" and any(_imports_struct(n) for n in _imports(path))
    ]
    assert offenders == [], f"modules parsing the wire format themselves: {offenders}"


@pytest.mark.parametrize("consumer", ["src/telemetry_hub.py", "listener.py"])
def test_packet_consumers_import_the_canonical_parser(consumer):
    imported = [
        alias.name
        for node in _imports(ROOT / consumer)
        if isinstance(node, ast.ImportFrom) and node.module == "src.data_packet"
        for alias in node.names
    ]
    assert "ForzaDataPacket" in imported


def test_platform_modules_load_without_an_oracle_driver():
    """--no-db must work on a machine without Oracle: no module may import a driver at import time."""
    code = (
        "import sys\n"
        "import app\n"
        "import src.telemetry_hub, src.api.routes, src.coach.engine, src.coach.llm_coach\n"
        "import src.analytics.car_dna, src.analytics.lap_analyzer, src.analytics.track_mapper\n"
        "loaded = sorted(m for m in ('oracledb', 'cx_Oracle') if m in sys.modules)\n"
        "print('loaded:', loaded)\n"
        "sys.exit(1 if loaded else 0)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_no_db_run_never_creates_a_pool(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["app.py", "--no-db"])
    monkeypatch.setattr(app, "create_pool", lambda **_: pytest.fail("--no-db must not touch Oracle"))
    built = {}

    def fake_create_app(*args, **kwargs):
        built.update(inspect.signature(create_app).bind_partial(*args, **kwargs).arguments)
        return object()

    monkeypatch.setattr(app, "create_app", fake_create_app)
    monkeypatch.setattr(app.uvicorn, "run", lambda *args, **kwargs: None)

    app.main()

    assert built["db_pool"] is None
    assert built["hub"].db_writer.pool is None


def test_wallet_dir_is_relative_to_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    config = tmp_path / "config.yaml"
    config.write_text(
        yaml.safe_dump(
            {"db": {"username": "u", "password": "p", "dsn": "d"}, "WALLET_DIR": "wallets/forza"}
        )
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("TNS_ADMIN", "sentinel")  # create_pool overwrites it; monkeypatch restores it
    monkeypatch.setitem(sys.modules, "oracledb", MagicMock())

    assert create_pool(str(config)) is not None
    assert os.environ["TNS_ADMIN"] == f"{home}/wallets/forza"


def test_dashboard_is_plain_static_files_served_by_fastapi():
    client = TestClient(create_app())

    index = client.get("/")
    assert index.status_code == 200
    assert "text/html" in index.headers["content-type"]
    for asset in ("index.html", "app.js", "style.css"):
        assert client.get(f"/dashboard/{asset}").status_code == 200, asset

    build_files = [
        "package.json",
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "vite.config.js",
        "vite.config.ts",
        "webpack.config.js",
        "tsconfig.json",
        "node_modules",
    ]
    present = [name for name in build_files if (ROOT / name).exists() or (DASHBOARD / name).exists()]
    assert present == [], f"the dashboard has no build step: {present}"


def test_cli_ports_have_documented_defaults_and_are_configurable(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["app.py"])
    defaults = app.parse_args()
    assert (defaults.port, defaults.web_port) == (65530, 8080)

    monkeypatch.setattr(sys, "argv", ["app.py", "--port", "1234", "--web-port", "4321"])
    custom = app.parse_args()
    assert (custom.port, custom.web_port) == (1234, 4321)


def test_dockerfile_exposes_the_default_ports(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["app.py"])
    args = app.parse_args()
    exposed = {
        line.split()[1]
        for line in (ROOT / "Dockerfile").read_text().splitlines()
        if line.startswith("EXPOSE ")
    }
    assert exposed == {f"{args.port}/udp", f"{args.web_port}/tcp"}
