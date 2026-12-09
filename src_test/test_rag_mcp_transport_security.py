# Copyright 2025-2026 Jakub Stuglik
# SPDX-License-Identifier: Apache-2.0

"""Host / Origin allowlist of the HTTP transport (MCP_ALLOWED_HOSTS, MCP_ALLOWED_ORIGINS).

The pinned MCP SDK (1.26) turns DNS rebinding protection on by itself only
for the bind addresses 127.0.0.1, localhost and ::1. ``MCP_ALLOWED_HOSTS``
turns it on for any address; unset keeps the old behaviour and logs a
warning when the server listens on a non-loopback address. The SDK answers
a wrong Host with 421 and a wrong Origin with 403. Nothing here opens a
port: the HTTP tests drive the ASGI app in memory.
"""

from __future__ import annotations

import contextlib
import sys
import types
from pathlib import Path
from unittest.mock import patch

import pytest

_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(_ROOT / "src"), str(_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import rag_mcp  # noqa: E402  # sys.path is set up above
from mcp.server.transport_security import TransportSecuritySettings  # noqa: E402  # sys.path is set up above
from qdrant_client import QdrantClient, models  # noqa: E402  # sys.path is set up above
from src_test.shared.test_index_meta import DIM  # noqa: E402  # sys.path is set up above
from src_test.test_rag_mcp_serving import COLL, _cfg, _run_main  # noqa: E402  # sys.path is set up above

OTHER_HOST = "mcp.example.test"


@pytest.fixture
def qclient():
    c = QdrantClient(":memory:")
    c.create_collection(COLL, vectors_config=models.VectorParams(size=DIM, distance=models.Distance.COSINE))
    return c


INIT_BODY = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "unit-test", "version": "1"},
    },
}
HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def _ns(**kw):
    return types.SimpleNamespace(**kw)


class TestConfigStrList:
    @pytest.mark.parametrize("value", [None, [], (), set(), "", "   ", [""], ["  ", ""]])
    def test_unset_and_blank_values_are_empty(self, value):
        assert rag_mcp._config_str_list(_ns(MCP_ALLOWED_HOSTS=value), "MCP_ALLOWED_HOSTS") == []

    def test_missing_attribute_is_empty(self):
        assert rag_mcp._config_str_list(_ns(), "MCP_ALLOWED_HOSTS") == []

    def test_list_is_stripped_and_blanks_dropped(self):
        cfg = _ns(MCP_ALLOWED_HOSTS=[" localhost:* ", "", "a.test"])
        assert rag_mcp._config_str_list(cfg, "MCP_ALLOWED_HOSTS") == ["localhost:*", "a.test"]

    def test_bare_string_is_one_entry_not_characters(self):
        assert rag_mcp._config_str_list(_ns(MCP_ALLOWED_HOSTS="a.test"), "MCP_ALLOWED_HOSTS") == ["a.test"]

    def test_tuple_is_accepted(self):
        assert rag_mcp._config_str_list(_ns(X=("a", "b")), "X") == ["a", "b"]

    @pytest.mark.parametrize("value", [5, True, {"a": 1}, 1.5, object()])
    def test_wrong_container_type_is_an_error(self, value):
        with pytest.raises(ValueError, match="MCP_ALLOWED_HOSTS must be a list of strings"):
            rag_mcp._config_str_list(_ns(MCP_ALLOWED_HOSTS=value), "MCP_ALLOWED_HOSTS")

    @pytest.mark.parametrize("value", [["ok", 5], [None], [["nested"]], [b"bytes"]])
    def test_non_string_entry_is_an_error(self, value):
        with pytest.raises(ValueError, match="only strings"):
            rag_mcp._config_str_list(_ns(MCP_ALLOWED_HOSTS=value), "MCP_ALLOWED_HOSTS")


class TestBuildTransportSecurity:
    @pytest.mark.parametrize("hosts", [None, [], [""], "  "])
    def test_no_hosts_means_no_settings(self, hosts):
        cfg = _ns(MCP_ALLOWED_HOSTS=hosts, MCP_ALLOWED_ORIGINS=["http://localhost:*"])
        assert rag_mcp.build_transport_security(cfg) is None

    def test_missing_settings_mean_no_settings(self):
        assert rag_mcp.build_transport_security(_ns()) is None

    def test_hosts_only(self):
        sec = rag_mcp.build_transport_security(_ns(MCP_ALLOWED_HOSTS=["localhost:*"]))
        assert isinstance(sec, TransportSecuritySettings)
        assert sec.enable_dns_rebinding_protection is True
        assert sec.allowed_hosts == ["localhost:*"]
        assert sec.allowed_origins == []

    def test_hosts_and_origins(self):
        cfg = _ns(MCP_ALLOWED_HOSTS=["a.test", "a.test:8123"], MCP_ALLOWED_ORIGINS=["https://a.test"])
        sec = rag_mcp.build_transport_security(cfg)
        assert sec.allowed_hosts == ["a.test", "a.test:8123"]
        assert sec.allowed_origins == ["https://a.test"]

    def test_empty_origins_with_hosts(self):
        sec = rag_mcp.build_transport_security(_ns(MCP_ALLOWED_HOSTS=["a"], MCP_ALLOWED_ORIGINS=[]))
        assert sec.allowed_origins == []

    def test_invalid_origins_are_an_error(self):
        with pytest.raises(ValueError, match="MCP_ALLOWED_ORIGINS"):
            rag_mcp.build_transport_security(_ns(MCP_ALLOWED_HOSTS=["a"], MCP_ALLOWED_ORIGINS=3))

    def test_invalid_hosts_are_an_error_even_without_valid_entries(self):
        with pytest.raises(ValueError, match="MCP_ALLOWED_HOSTS"):
            rag_mcp.build_transport_security(_ns(MCP_ALLOWED_HOSTS=7))


class TestTransportSecurityWarnings:
    SECURITY = TransportSecuritySettings(allowed_hosts=["localhost:*"])

    @pytest.mark.parametrize("host", ["0.0.0.0", OTHER_HOST, "::", ""])
    def test_non_loopback_http_without_allowlist_warns_once(self, host):
        msgs = rag_mcp.transport_security_warnings(_ns(), host, "streamable-http", None)
        assert len(msgs) == 1
        assert "MCP_ALLOWED_HOSTS" in msgs[0]
        assert f"listens on {host}" in msgs[0]
        assert "docs/mcp-server.md" in msgs[0]

    @pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1"])
    def test_loopback_without_allowlist_does_not_warn(self, host):
        assert rag_mcp.transport_security_warnings(_ns(), host, "streamable-http", None) == []

    @pytest.mark.parametrize("host", ["0.0.0.0", "127.0.0.1", OTHER_HOST])
    def test_stdio_never_warns(self, host):
        cfg = _ns(MCP_ALLOWED_ORIGINS=["http://x"])
        assert rag_mcp.transport_security_warnings(cfg, host, "stdio", None) == []

    @pytest.mark.parametrize("host", ["0.0.0.0", "127.0.0.1"])
    def test_allowlist_set_does_not_warn(self, host):
        assert rag_mcp.transport_security_warnings(_ns(), host, "streamable-http", self.SECURITY) == []

    def test_origins_without_hosts_are_reported_as_ignored(self):
        cfg = _ns(MCP_ALLOWED_ORIGINS=["http://localhost:*"])
        msgs = rag_mcp.transport_security_warnings(cfg, "127.0.0.1", "streamable-http", None)
        assert len(msgs) == 1 and "MCP_ALLOWED_ORIGINS is ignored" in msgs[0]
        both = rag_mcp.transport_security_warnings(cfg, "0.0.0.0", "streamable-http", None)
        assert len(both) == 2

    def test_empty_origins_are_not_reported(self):
        cfg = _ns(MCP_ALLOWED_ORIGINS=[])
        assert rag_mcp.transport_security_warnings(cfg, "127.0.0.1", "streamable-http", None) == []


def _main(tmp_path, qclient, argv=("--lazy-init",), **cfg_kw):
    """Run main() with fakes; return (FastMCP server, [warnings], [log lines])."""
    warnings: list[str] = []
    lines: list[str] = []
    with patch.object(rag_mcp, "log_warn", side_effect=warnings.append), \
            patch.object(rag_mcp, "log", side_effect=lines.append):
        mcp = _run_main(_cfg(tmp_path, **cfg_kw), qclient, list(argv))
    return mcp, warnings, lines


class TestMainWiring:
    def test_allowlist_reaches_fastmcp_on_all_interfaces(self, tmp_path, qclient):
        mcp, warnings, lines = _main(
            tmp_path, qclient, MCP_HOST="0.0.0.0",
            MCP_ALLOWED_HOSTS=["localhost:*", OTHER_HOST], MCP_ALLOWED_ORIGINS=["https://" + OTHER_HOST],
        )
        sec = mcp.settings.transport_security
        assert sec.enable_dns_rebinding_protection is True
        assert sec.allowed_hosts == ["localhost:*", OTHER_HOST]
        assert sec.allowed_origins == ["https://" + OTHER_HOST]
        assert warnings == []
        assert "[MCP] Host check on: 2 allowed host(s), 1 allowed origin(s)" in lines

    def test_allowlist_replaces_the_loopback_defaults(self, tmp_path, qclient):
        mcp, warnings, _ = _main(tmp_path, qclient, MCP_HOST="127.0.0.1", MCP_ALLOWED_HOSTS=[OTHER_HOST])
        assert mcp.settings.transport_security.allowed_hosts == [OTHER_HOST]
        assert mcp.settings.transport_security.allowed_origins == []
        assert warnings == []

    def test_unset_on_all_interfaces_keeps_old_behaviour_and_warns(self, tmp_path, qclient):
        mcp, warnings, lines = _main(tmp_path, qclient, MCP_HOST="0.0.0.0")
        assert mcp.settings.transport_security is None
        assert len(warnings) == 1 and "MCP_ALLOWED_HOSTS" in warnings[0]
        assert not any("Host check on" in line for line in lines)

    def test_default_config_host_warns(self, tmp_path, qclient):
        # The shipped default MCP_HOST is 0.0.0.0: unchanged, but now reported.
        mcp, warnings, _ = _main(tmp_path, qclient)
        assert mcp.settings.host == "0.0.0.0"
        assert mcp.settings.transport_security is None
        assert len(warnings) == 1

    @pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1"])
    def test_unset_on_loopback_keeps_the_sdk_default_without_warning(self, tmp_path, qclient, host):
        mcp, warnings, _ = _main(tmp_path, qclient, MCP_HOST=host)
        sec = mcp.settings.transport_security
        assert sec is not None and sec.enable_dns_rebinding_protection is True
        assert "localhost:*" in sec.allowed_hosts
        assert warnings == []

    @pytest.mark.parametrize("hosts", [[], [""], None])
    def test_empty_allowlist_is_treated_as_unset(self, tmp_path, qclient, hosts):
        mcp, warnings, _ = _main(tmp_path, qclient, MCP_HOST="0.0.0.0", MCP_ALLOWED_HOSTS=hosts)
        assert mcp.settings.transport_security is None
        assert len(warnings) == 1

    def test_stdio_does_not_warn_or_log_the_host_check(self, tmp_path, qclient):
        # stdio never calls FastMCP.run, so the helper has no server to return (KeyError);
        # anyio.run stands in for the stdin/stdout loop.
        with patch.object(rag_mcp, "log_warn") as warn, patch("anyio.run") as run, \
                pytest.raises(KeyError):
            _run_main(_cfg(tmp_path, MCP_HOST="0.0.0.0"), qclient, ["--lazy-init", "--transport", "stdio"])
        warn.assert_not_called()
        run.assert_called_once()

    def test_invalid_allowlist_stops_the_server(self, tmp_path, qclient):
        errors: list[str] = []
        with patch.object(rag_mcp, "log_error", side_effect=errors.append), pytest.raises(SystemExit) as stop:
            _run_main(_cfg(tmp_path, MCP_ALLOWED_HOSTS=5), qclient, ["--lazy-init"])
        assert stop.value.code == 1
        assert any("MCP_ALLOWED_HOSTS must be a list of strings" in e for e in errors)

    def test_allowed_origins_without_hosts_is_reported(self, tmp_path, qclient):
        mcp, warnings, _ = _main(
            tmp_path, qclient, MCP_HOST="127.0.0.1", MCP_ALLOWED_ORIGINS=["http://localhost:*"]
        )
        assert any("MCP_ALLOWED_ORIGINS is ignored" in w for w in warnings)
        assert "localhost:*" in mcp.settings.transport_security.allowed_hosts  # SDK default, unchanged


@contextlib.contextmanager
def _serving(mcp):
    """Run the real ASGI app in memory; yield ``post(host, origin=None) -> status``.

    One client per server: the SDK's session manager can only start once.
    """
    from starlette.testclient import TestClient

    def post(host: str | None, origin: str | None = None) -> int:
        headers = dict(HEADERS)
        if host is not None:
            headers["Host"] = host
        if origin is not None:
            headers["Origin"] = origin
        return client.post("/mcp", json=INIT_BODY, headers=headers).status_code

    with TestClient(mcp.streamable_http_app()) as client:
        yield post


class TestHttpHostCheck:
    ALLOW = ["localhost:*", "127.0.0.1:*", OTHER_HOST, OTHER_HOST + ":8123"]

    @pytest.fixture
    def guarded(self, tmp_path, qclient):
        mcp, _, _ = _main(
            tmp_path, qclient, MCP_HOST="0.0.0.0", MCP_ALLOWED_HOSTS=self.ALLOW,
            MCP_ALLOWED_ORIGINS=["https://" + OTHER_HOST, "http://localhost:*"],
        )
        return mcp

    def test_allowed_hosts_are_served(self, guarded):
        with _serving(guarded) as post:
            assert post("localhost:8123") == 200
            assert post("127.0.0.1:9") == 200
            assert post(OTHER_HOST) == 200
            assert post(OTHER_HOST + ":8123") == 200

    @pytest.mark.parametrize(
        "host",
        [
            "evil.example",            # DNS rebinding: attacker name resolving to this machine
            OTHER_HOST + ":9999",      # allowed name, port not listed and no wildcard
            "localhost",               # "localhost:*" needs an explicit port in the Host header
            "localhostevil.test:1",    # prefix of an allowed name is not a match
            "LOCALHOST:8123",          # exact, case-sensitive comparison
            "",                        # empty Host header
        ],
    )
    def test_other_hosts_get_421(self, guarded, host):
        with _serving(guarded) as post:
            assert post(host) == 421

    def test_wildcard_port_matches_any_port(self, guarded):
        with _serving(guarded) as post:
            assert [post(f"localhost:{p}") for p in (1, 80, 8123, 65535)] == [200] * 4

    def test_requests_without_an_origin_header_pass(self, guarded):
        with _serving(guarded) as post:
            assert post("localhost:8123", origin=None) == 200

    def test_allowed_origins_pass_including_wildcard_port(self, guarded):
        with _serving(guarded) as post:
            assert post("localhost:8123", origin="https://" + OTHER_HOST) == 200
            assert post("localhost:8123", origin="http://localhost:5173") == 200

    @pytest.mark.parametrize("origin", ["https://evil.example", "http://" + OTHER_HOST, "null"])
    def test_other_origins_get_403(self, guarded, origin):
        with _serving(guarded) as post:
            assert post("localhost:8123", origin=origin) == 403

    def test_bad_host_wins_over_good_origin(self, guarded):
        with _serving(guarded) as post:
            assert post("evil.example", origin="https://" + OTHER_HOST) == 421

    def test_empty_origin_list_rejects_every_browser_request(self, tmp_path, qclient):
        mcp, _, _ = _main(tmp_path, qclient, MCP_HOST="0.0.0.0", MCP_ALLOWED_HOSTS=["localhost:*"])
        with _serving(mcp) as post:
            assert post("localhost:8123") == 200
            assert post("localhost:8123", origin="http://localhost:8123") == 403

    def test_unset_on_all_interfaces_is_still_unchecked(self, tmp_path, qclient):
        mcp, _, _ = _main(tmp_path, qclient, MCP_HOST="0.0.0.0")
        with _serving(mcp) as post:
            assert post("evil.example") == 200
            assert post("localhost:8123", origin="https://evil.example") == 200

    def test_unset_on_loopback_keeps_the_sdk_check(self, tmp_path, qclient):
        mcp, _, _ = _main(tmp_path, qclient, MCP_HOST="127.0.0.1")
        with _serving(mcp) as post:
            assert post("evil.example") == 421
            assert post("127.0.0.1:8123") == 200


class TestPackagedFrontEnd:
    """The installable front end writes a loopback config and loads overrides.py last."""

    @pytest.fixture
    def repo_cfg(self, tmp_path, monkeypatch):
        from hybrid_code_rag_mcp import configgen
        from hybrid_code_rag_mcp.settings import Repo, Settings

        monkeypatch.setenv("HCR_HOME", str(tmp_path / "hcr-home"))
        folder = tmp_path / "plain"
        folder.mkdir()
        repo = Repo(name="plain", path=str(folder), kind="folder", extensions=[".md"])
        return configgen, Settings(), repo

    @staticmethod
    def _load(path):
        import config_loader

        return config_loader.get_config(config_path=str(path))

    def test_generated_config_is_unchanged_and_binds_loopback(self, repo_cfg):
        configgen, settings, repo = repo_cfg
        path = configgen.write_config(settings, repo)
        cfg = self._load(path)
        assert cfg.MCP_HOST == "127.0.0.1"
        assert not hasattr(cfg, "MCP_ALLOWED_HOSTS") and not hasattr(cfg, "MCP_ALLOWED_ORIGINS")
        assert "MCP_ALLOWED" not in path.read_text(encoding="utf-8")
        assert rag_mcp.build_transport_security(cfg) is None
        assert rag_mcp.transport_security_warnings(cfg, cfg.MCP_HOST, "streamable-http", None) == []

    def test_overrides_can_set_the_host_check(self, repo_cfg):
        configgen, settings, repo = repo_cfg
        path = configgen.write_config(settings, repo)
        (path.parent / "overrides.py").write_text(
            'MCP_HOST = "0.0.0.0"\nMCP_ALLOWED_HOSTS = ["localhost:*"]\n'
            'MCP_ALLOWED_ORIGINS = ["http://localhost:*"]\n',
            encoding="utf-8",
        )
        cfg = self._load(path)
        assert cfg.MCP_HOST == "0.0.0.0"
        sec = rag_mcp.build_transport_security(cfg)
        assert sec.enable_dns_rebinding_protection is True
        assert sec.allowed_hosts == ["localhost:*"]
        assert sec.allowed_origins == ["http://localhost:*"]
        assert rag_mcp.transport_security_warnings(cfg, cfg.MCP_HOST, "streamable-http", sec) == []
        # Rewriting the generated file keeps the overrides next to it.
        configgen.write_config(settings, repo)
        assert (path.parent / "overrides.py").is_file()
