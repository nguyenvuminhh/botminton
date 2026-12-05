"""Real HTTPS browser forms with mocked Telegram, DB and OAuth callback."""

import base64
import hashlib
import importlib.util
import ipaddress
import socket
import ssl
import tempfile
import threading
import time
import unittest
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from starlette.applications import Starlette

from backend.mcp.server import MCPInterface
from backend.mcp.settings import MCPSettings
from tests.test_mcp import MCPHarness, TelegramClient, matched


@unittest.skipUnless(
    importlib.util.find_spec("playwright"),
    "Install development requirements and Playwright Chromium",
)
class MCPBrowserTests(MCPHarness):
    def test_native_forms_complete_callback_and_token_exchange(self):
        from playwright.sync_api import Error, sync_playwright

        received = {}

        class CallbackHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                if urlsplit(self.path).path == "/callback":
                    received.update(parse_qs(urlsplit(self.path).query))
                    self.send_response(302)
                    self.send_header("Location", "/completed")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(b"ChatGPT callback reached")

            def log_message(self, format, *args):
                pass

        with tempfile.TemporaryDirectory(prefix="botminton-browser-test-") as temporary:
            key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
            certificate = (
                x509.CertificateBuilder()
                .subject_name(name)
                .issuer_name(name)
                .public_key(key.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(datetime.now(UTC) - timedelta(minutes=1))
                .not_valid_after(datetime.now(UTC) + timedelta(minutes=10))
                .add_extension(
                    x509.SubjectAlternativeName(
                        [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
                    ),
                    critical=False,
                )
                .sign(key, hashes.SHA256())
            )
            cert_path, key_path = (
                Path(temporary) / "cert.pem",
                Path(temporary) / "key.pem",
            )
            cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
            key_path.write_bytes(
                key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                )
            )
            callback_server = ThreadingHTTPServer(("127.0.0.1", 0), CallbackHandler)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert_path, key_path)
            callback_server.socket = context.wrap_socket(
                callback_server.socket, server_side=True
            )
            callback_thread = threading.Thread(
                target=callback_server.serve_forever, daemon=True
            )
            callback_thread.start()
            callback_url = f"https://127.0.0.1:{callback_server.server_port}/callback"
            listener = socket.socket()
            listener.bind(("127.0.0.1", 0))
            origin = f"https://127.0.0.1:{listener.getsockname()[1]}"
            # Production validation still permits only exact ChatGPT callbacks.
            settings = MCPSettings(
                origin,
                self.settings.client_id,
                self.settings.client_secret,
                (callback_url,),
                self.settings.allowed_admin_ids,
            )
            interface = MCPInterface(settings, self.db)

            @asynccontextmanager
            async def lifespan(app):
                async with interface.lifespan():
                    yield

            app = Starlette(routes=interface.routes, lifespan=lifespan)
            server = uvicorn.Server(
                uvicorn.Config(
                    app,
                    ssl_certfile=str(cert_path),
                    ssl_keyfile=str(key_path),
                    log_level="critical",
                    access_log=False,
                )
            )
            server_thread = threading.Thread(
                target=lambda: server.run(sockets=[listener]), daemon=True
            )
            server_thread.start()
            try:
                for _ in range(100):
                    if server.started:
                        break
                    time.sleep(0.02)
                self.assertTrue(server.started)
                verifier = "x" * 64
                challenge = (
                    base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
                    .decode()
                    .rstrip("=")
                )
                with sync_playwright() as playwright:
                    try:
                        browser = playwright.chromium.launch(headless=True)
                    except Error as error:
                        if "Executable doesn't exist" in str(error):
                            self.skipTest("Run python -m playwright install chromium")
                        raise
                    try:
                        page = browser.new_page(ignore_https_errors=True)
                        page.set_default_timeout(5000)
                        page.goto(
                            origin
                            + "/authorize?"
                            + urlencode(
                                {
                                    "client_id": settings.client_id,
                                    "redirect_uri": callback_url,
                                    "response_type": "code",
                                    "code_challenge_method": "S256",
                                    "code_challenge": challenge,
                                    "scope": "botminton:read botminton:write",
                                    "state": "browser-state",
                                    "resource": settings.resource,
                                }
                            )
                        )
                        page.locator('input[name="telegram_id"]').fill("111")
                        with page.expect_request(
                            lambda request: request.method == "POST"
                        ) as submitted:
                            page.get_by_role("button", name="Send login code").click()
                        page.locator('input[name="otp"]').wait_for()
                        self.assertEqual(submitted.value.header_value("origin"), origin)
                        code = matched(
                            r"code: (\d{6})", TelegramClient.sent[-1]["text"]
                        )
                        page.locator('input[name="otp"]').fill(code)
                        page.locator('input[name="consent"]').check()
                        page.get_by_role("button", name="Connect ChatGPT").click()
                        page.wait_for_url(
                            callback_url.replace("/callback", "/completed")
                        )
                        self.assertEqual(received["state"], ["browser-state"])
                        self.assertEqual(received["iss"], [settings.issuer])
                        with httpx.Client(base_url=origin, verify=False) as client:
                            response = client.post(
                                "/token",
                                data={
                                    "grant_type": "authorization_code",
                                    "client_id": settings.client_id,
                                    "client_secret": settings.client_secret,
                                    "code": received["code"][0],
                                    "code_verifier": verifier,
                                    "redirect_uri": callback_url,
                                    "resource": settings.resource,
                                },
                            )
                            self.assertEqual(response.status_code, 200, response.text)
                            response = client.post(
                                "/mcp",
                                headers={
                                    "Authorization": "Bearer "
                                    + response.json()["access_token"],
                                    "Accept": "application/json, text/event-stream",
                                },
                                json={
                                    "jsonrpc": "2.0",
                                    "id": 1,
                                    "method": "tools/call",
                                    "params": {
                                        "name": "get_my_access",
                                        "arguments": {},
                                    },
                                },
                            )
                            self.assertEqual(response.status_code, 200)
                            self.assertFalse(
                                response.json()["result"].get("isError", False)
                            )
                    finally:
                        browser.close()
            finally:
                server.should_exit = True
                server_thread.join(timeout=5)
                listener.close()
                callback_server.shutdown()
                callback_server.server_close()
                callback_thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
