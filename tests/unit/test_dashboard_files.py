"""The dashboard's deployment files agree with the API and with each other."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from hermetic.web.app import _SECURITY_HEADERS, create_app
from tests.unit.test_web import MemoryStore

ROOT = Path(__file__).parent.parent.parent
COMPOSE = ROOT / "docker" / "docker-compose.dashboard.yml"
NGINX_HEADERS = ROOT / "frontend" / "nginx" / "security-headers.conf"
NGINX_SITE = ROOT / "frontend" / "nginx" / "default.conf.template"


def compose() -> dict[str, Any]:
    loaded = yaml.safe_load(COMPOSE.read_text())
    assert isinstance(loaded, dict)
    return loaded


def test_nginx_sends_the_headers_the_api_sends() -> None:
    sent = dict(re.findall(r'add_header (\S+) "(.*)" always;', NGINX_HEADERS.read_text()))
    assert sent == _SECURITY_HEADERS


def test_every_nginx_location_includes_the_headers_and_hides_the_backends() -> None:
    site = NGINX_SITE.read_text()
    locations = re.findall(r"location [^{]*\{(.*?)\n    \}", site, re.S)
    assert len(locations) == 4
    for body in locations:
        # a location with its own add_header would otherwise drop the inherited ones
        assert "include /etc/nginx/security-headers.conf;" in body
        if "proxy_pass" in body:
            for header in _SECURITY_HEADERS:
                assert f"proxy_hide_header {header};" in body


def test_the_backend_serves_no_page_of_its_own() -> None:
    client = TestClient(create_app(MemoryStore()), base_url="http://localhost")
    for path in ("/", "/index.html", "/static/app.js"):
        assert client.get(path).status_code == 404


def test_the_stack_is_four_services_started_in_order() -> None:
    services = compose()["services"]
    assert set(services) == {"postgres", "migrate", "backend", "frontend"}
    assert services["migrate"]["command"] == ["db", "upgrade"]
    assert services["migrate"]["depends_on"]["postgres"]["condition"] == "service_healthy"
    assert services["backend"]["depends_on"]["migrate"]["condition"] == (
        "service_completed_successfully"
    )
    assert services["frontend"]["depends_on"]["backend"]["condition"] == "service_healthy"
    for name in ("postgres", "backend", "frontend"):
        assert "healthcheck" in services[name]
    assert "hermetic-db" in compose()["volumes"]


def test_only_the_frontend_publishes_a_port_and_on_loopback_by_default() -> None:
    services = compose()["services"]
    assert [name for name, spec in services.items() if "ports" in spec] == ["frontend"]
    (port,) = services["frontend"]["ports"]
    assert port.startswith("${HERMETIC_BIND:-127.0.0.1}:")


def test_nothing_in_the_stack_mounts_the_docker_socket_or_keeps_a_password_in_the_file() -> None:
    text = COMPOSE.read_text()
    assert "docker.sock" not in text
    assert "volumes" not in compose()["services"]["backend"]
    # every use of the password refuses to start without it, so none has a default in the file
    uses = [line for line in text.splitlines() if "${HERMETIC_DB_PASSWORD" in line]
    assert len(uses) == 2 and all("${HERMETIC_DB_PASSWORD:?" in line for line in uses)


def test_the_backend_reads_its_database_from_the_environment_not_its_command_line() -> None:
    backend = compose()["services"]["backend"]
    assert "postgresql://" not in " ".join(backend["command"])
    assert "HERMETIC_HISTORY" in backend["environment"]
    assert "HERMETIC_DATABASE_URL" in compose()["services"]["migrate"]["environment"]


@pytest.mark.parametrize("name", ["frontend/Dockerfile", "docker/Dockerfile"])
def test_images_are_pinned_by_digest(name: str) -> None:
    text = (ROOT / name).read_text()
    flags = r"(?:--\S+ )*"  # e.g. FROM --platform=$BUILDPLATFORM image
    stages = set(re.findall(rf"^FROM {flags}\S+ AS (\S+)", text, re.M))
    froms = [
        image for image in re.findall(rf"^FROM {flags}(\S+)", text, re.M) if image not in stages
    ]
    assert froms
    assert all("@sha256:" in image for image in froms)


def test_the_dockerfile_builds_a_cli_image_and_a_dashboard_image() -> None:
    text = (ROOT / "docker/Dockerfile").read_text()
    assert re.findall(r"^FROM \S+ AS (\S+)", text, re.M)[-2:] == ["dashboard", "cli"]
    assert text.count("--require-hashes") >= 3  # the build and both installs
    assert "--extra dashboard" in text


def test_every_service_has_a_published_image_and_a_local_build() -> None:
    for name, service in compose()["services"].items():
        if name != "postgres":
            assert service["image"].startswith("ghcr.io/subhiandrews/hermetic-dashboard-")
            assert service["image"].endswith(":${HERMETIC_VERSION:-latest}")
            assert "build" in service


def test_the_release_publishes_the_three_images() -> None:
    text = (ROOT / ".github/workflows/release.yml").read_text()
    for image in ("hermetic", "hermetic-dashboard-api", "hermetic-dashboard-web"):
        assert f"name: {image}," in text
