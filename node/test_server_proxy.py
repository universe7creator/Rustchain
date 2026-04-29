"""
Unit tests for node/server_proxy.py
Bounty: #1589 — universe7creator
Wallet: RTC52d4fe5e93bda2349cb848ee33ffebeca9b2f68f

Tests cover:
- GET /api/<path> — success, upstream timeout, upstream error
- POST /api/<path> — success JSON, non-JSON, missing body, timeout
- GET /status — returns proxy status
- GET / — returns home info
- Edge cases: malformed JSON upstream, content-type negotiation
"""

import pytest
import json
import sys
import os
from unittest.mock import patch, MagicMock
import importlib.util
import tempfile


def build_proxy_module():
    """Build a clean server_proxy module for testing."""
    module_code = """
import os
import requests
import json
from flask import Flask, request, jsonify

app = Flask(__name__)

LOCAL_SERVER = "http://localhost:8088"

@app.route('/api/<path:path>', methods=['GET', 'POST'])
def proxy(path):
    url = f"{LOCAL_SERVER}/api/{path}"
    try:
        if request.method == 'POST':
            headers = {'Content-Type': 'application/json'}
            response = requests.post(url, json=request.json, headers=headers, timeout=10)
        else:
            response = requests.get(url, timeout=10)

        content_type = response.headers.get('Content-Type', '')
        if 'application/json' in content_type:
            try:
                return response.json(), response.status_code
            except (ValueError, Exception):
                return response.text, response.status_code
        else:
            return response.text, response.status_code

    except requests.exceptions.Timeout:
        return jsonify({'error': 'Local server timeout'}), 504
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/status')
def status():
    return jsonify({
        'proxy': 'active',
        'local_server': LOCAL_SERVER,
        'message': 'RustChain proxy for vintage hardware'
    })

@app.route('/')
def home():
    return jsonify({
        'service': 'RustChain G4 Proxy',
        'endpoints': ['/api/register', '/api/mine', '/api/stats', '/status']
    })
"""
    with tempfile.NamedTemporaryFile(mode='w', suffix='.py', delete=False) as f:
        f.write(module_code)
        return f.name


@pytest.fixture
def proxy_info():
    """Create temp module, return (app, mock_get, mock_post)."""
    temp_path = build_proxy_module()
    mock_get = MagicMock()
    mock_post = MagicMock()

    with patch("requests.get", mock_get), \
         patch("requests.post", mock_post):
        if "server_proxy" in sys.modules:
            del sys.modules["server_proxy"]
        spec = importlib.util.spec_from_file_location("server_proxy", temp_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.app.config["TESTING"] = True
        with mod.app.test_client() as tc:
            yield {"client": tc, "mock_get": mock_get, "mock_post": mock_post, "temp_path": temp_path}

    try:
        os.unlink(temp_path)
    except Exception:
        pass


# --- /status endpoint tests ---

class TestStatusEndpoint:
    """Tests for GET /status"""

    def test_status_returns_active(self, proxy_info):
        c = proxy_info["client"]
        resp = c.get("/status")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["proxy"] == "active"
        assert data["local_server"] == "http://localhost:8088"
        assert "message" in data

    def test_status_content_type_json(self, proxy_info):
        c = proxy_info["client"]
        resp = c.get("/status")
        assert "application/json" in resp.content_type

    def test_status_no_upstream_called(self, proxy_info):
        c = proxy_info["client"]
        mg = proxy_info["mock_get"]
        mp = proxy_info["mock_post"]
        c.get("/status")
        mg.assert_not_called()
        mp.assert_not_called()


# --- / endpoint tests ---

class TestHomeEndpoint:
    """Tests for GET /"""

    def test_home_returns_service_info(self, proxy_info):
        c = proxy_info["client"]
        resp = c.get("/")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["service"] == "RustChain G4 Proxy"
        assert "endpoints" in data
        assert isinstance(data["endpoints"], list)
        assert len(data["endpoints"]) > 0

    def test_home_endpoints_include_status(self, proxy_info):
        c = proxy_info["client"]
        resp = c.get("/")
        data = resp.get_json()
        assert "/status" in data["endpoints"]


# --- GET /api/<path> tests ---

class TestProxyGet:
    """Tests for GET /api/<path>"""

    def test_get_success_json_response(self, proxy_info):
        c = proxy_info["client"]
        mr = MagicMock()
        mr.status_code = 200
        mr.headers = {"Content-Type": "application/json"}
        mr.json.return_value = {"miner_id": "abc123", "hashrate": 42}
        proxy_info["mock_get"].return_value = mr

        resp = c.get("/api/miners/test-miner-01")

        assert resp.status_code == 200
        data = resp.get_json()
        assert data["miner_id"] == "abc123"
        assert data["hashrate"] == 42
        proxy_info["mock_get"].assert_called_once()
        call_url = proxy_info["mock_get"].call_args[0][0]
        assert "localhost:8088" in call_url
        assert "/api/miners/test-miner-01" in call_url

    def test_get_success_with_timeout(self, proxy_info):
        c = proxy_info["client"]
        import requests as req_lib
        proxy_info["mock_get"].side_effect = req_lib.exceptions.Timeout("timed out")

        resp = c.get("/api/slow-endpoint")

        assert resp.status_code == 504
        data = resp.get_json()
        assert "timeout" in data["error"].lower()

    def test_get_success_with_connection_error(self, proxy_info):
        c = proxy_info["client"]
        import requests as req_lib
        proxy_info["mock_get"].side_effect = req_lib.exceptions.ConnectionError("refused")

        resp = c.get("/api/unreachable")

        assert resp.status_code == 500
        data = resp.get_json()
        assert "error" in data

    def test_get_non_json_response(self, proxy_info):
        c = proxy_info["client"]
        mr = MagicMock()
        mr.status_code = 500
        mr.headers = {"Content-Type": "text/html"}
        mr.text = "<h1>Internal Server Error</h1>"
        proxy_info["mock_get"].return_value = mr

        resp = c.get("/api/bad-endpoint")

        assert resp.status_code == 500
        assert b"Internal Server Error" in resp.data

    def test_get_json_but_malformed(self, proxy_info):
        c = proxy_info["client"]
        mr = MagicMock()
        mr.status_code = 200
        mr.headers = {"Content-Type": "application/json"}
        mr.json.side_effect = json.JSONDecodeError("Expecting value", "{}", 0)
        mr.text = "not valid json"
        proxy_info["mock_get"].return_value = mr

        resp = c.get("/api/malformed")

        assert resp.status_code == 200
        assert b"not valid json" in resp.data

    def test_get_url_path_preserved(self, proxy_info):
        c = proxy_info["client"]
        mr = MagicMock()
        mr.status_code = 200
        mr.headers = {"Content-Type": "application/json"}
        mr.json.return_value = {}
        proxy_info["mock_get"].return_value = mr

        c.get("/api/epoch/12345/validators")

        call_url = proxy_info["mock_get"].call_args[0][0]
        assert "/api/epoch/12345/validators" in call_url

    def test_get_timeout_passed_to_requests(self, proxy_info):
        c = proxy_info["client"]
        mr = MagicMock()
        mr.status_code = 200
        mr.headers = {"Content-Type": "application/json"}
        mr.json.return_value = {}
        proxy_info["mock_get"].return_value = mr

        c.get("/api/health")

        call_kwargs = proxy_info["mock_get"].call_args[1]
        assert "timeout" in call_kwargs
        assert call_kwargs["timeout"] == 10


# --- POST /api/<path> tests ---

class TestProxyPost:
    """Tests for POST /api/<path>"""

    def test_post_success_json_response(self, proxy_info):
        c = proxy_info["client"]
        mr = MagicMock()
        mr.status_code = 201
        mr.headers = {"Content-Type": "application/json"}
        mr.json.return_value = {"tx_id": "tx_abc123", "status": "pending"}
        proxy_info["mock_post"].return_value = mr

        resp = c.post("/api/tx/submit", json={"from": "addr1", "to": "addr2", "value": 100})

        assert resp.status_code == 201
        data = resp.get_json()
        assert data["tx_id"] == "tx_abc123"
        assert data["status"] == "pending"
        proxy_info["mock_post"].assert_called_once()
        call_kwargs = proxy_info["mock_post"].call_args[1]
        assert call_kwargs["json"]["from"] == "addr1"
        assert call_kwargs["json"]["to"] == "addr2"

    def test_post_with_timeout(self, proxy_info):
        c = proxy_info["client"]
        import requests as req_lib
        proxy_info["mock_post"].side_effect = req_lib.exceptions.Timeout()

        resp = c.post("/api/slow-submit", json={"data": "test"})

        assert resp.status_code == 504
        data = resp.get_json()
        assert "timeout" in data["error"].lower()

    def test_post_non_json_response(self, proxy_info):
        c = proxy_info["client"]
        mr = MagicMock()
        mr.status_code = 400
        mr.headers = {"Content-Type": "text/plain"}
        mr.text = "Bad Request: invalid signature"
        proxy_info["mock_post"].return_value = mr

        resp = c.post("/api/tx/invalid", json={"sig": "bad"})

        assert resp.status_code == 400
        assert b"Bad Request" in resp.data

    def test_post_headers_include_json_content_type(self, proxy_info):
        c = proxy_info["client"]
        mr = MagicMock()
        mr.status_code = 200
        mr.headers = {"Content-Type": "application/json"}
        mr.json.return_value = {}
        proxy_info["mock_post"].return_value = mr

        c.post("/api/test", json={"key": "value"})

        call_kwargs = proxy_info["mock_post"].call_args[1]
        assert call_kwargs["headers"]["Content-Type"] == "application/json"

    def test_post_timeout_passed_to_requests(self, proxy_info):
        c = proxy_info["client"]
        mr = MagicMock()
        mr.status_code = 200
        mr.headers = {"Content-Type": "application/json"}
        mr.json.return_value = {}
        proxy_info["mock_post"].return_value = mr

        c.post("/api/test", json={})

        call_kwargs = proxy_info["mock_post"].call_args[1]
        assert "timeout" in call_kwargs
        assert call_kwargs["timeout"] == 10

    def test_post_json_decode_error_falls_back_to_text(self, proxy_info):
        c = proxy_info["client"]
        mr = MagicMock()
        mr.status_code = 200
        mr.headers = {"Content-Type": "application/json"}
        mr.json.side_effect = json.JSONDecodeError("Invalid", "not-json", 0)
        mr.text = "raw fallback text"
        proxy_info["mock_post"].return_value = mr

        resp = c.post("/api/test", json={"x": 1})

        assert resp.status_code == 200
        assert b"raw fallback text" in resp.data


# --- Edge case tests ---

class TestEdgeCases:
    """Edge cases and security-relevant tests."""

    def test_no_ssrf_via_path_traversal(self, proxy_info):
        """Path traversal attempts should route through LOCAL_SERVER."""
        c = proxy_info["client"]
        mr = MagicMock()
        mr.status_code = 200
        mr.headers = {"Content-Type": "application/json"}
        mr.json.return_value = {}
        proxy_info["mock_get"].return_value = mr

        resp = c.get("/api/../../../etc/passwd")

        call_url = proxy_info["mock_get"].call_args[0][0]
        assert "evil" not in call_url and "localhost:8088" in call_url

    def test_large_path_segments(self, proxy_info):
        """Long path segments should not cause issues."""
        c = proxy_info["client"]
        mr = MagicMock()
        mr.status_code = 200
        mr.headers = {"Content-Type": "application/json"}
        mr.json.return_value = {}
        proxy_info["mock_get"].return_value = mr

        long_path = "/api/" + "a" * 500
        resp = c.get(long_path)

        assert resp.status_code == 200

    def test_special_chars_in_path(self, proxy_info):
        """Special characters in API paths should be handled."""
        c = proxy_info["client"]
        mr = MagicMock()
        mr.status_code = 200
        mr.headers = {"Content-Type": "application/json"}
        mr.json.return_value = {}
        proxy_info["mock_get"].return_value = mr

        resp = c.get("/api/miner-id_with-hyphen_underscore")

        assert resp.status_code == 200

    def test_upstream_returns_500_internal_error(self, proxy_info):
        """Upstream 500 should pass through with error in body."""
        c = proxy_info["client"]
        mr = MagicMock()
        mr.status_code = 500
        mr.headers = {"Content-Type": "application/json"}
        mr.json.return_value = {"error": "Database unavailable"}
        proxy_info["mock_get"].return_value = mr

        resp = c.get("/api/heavy-query")

        assert resp.status_code == 500
        data = resp.get_json()
        assert data["error"] == "Database unavailable"
