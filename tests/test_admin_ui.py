import asyncio
import re
import unittest
from urllib.parse import urlencode
from unittest.mock import patch

from fastapi import HTTPException
from starlette.requests import Request
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tomato_gateway.core.database import Base, get_db
from tomato_gateway.core.models_db import ApiKey, Team
from tomato_gateway.storage.repositories_db import ControlPlaneRepository
from tomato_gateway.api.admin_ui import (
    _new_csrf_token,
    _render_page,
    _verify_csrf_token,
    create_key,
    require_admin,
)
from fastapi.security import HTTPBasicCredentials


class AdminUITests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.factory = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.db = self.factory()
        self.team = ControlPlaneRepository(self.db).create_team("admin-ui-team", budget_limit=500)

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    @staticmethod
    def make_request(form: dict[str, str]) -> Request:
        body = urlencode(form).encode()

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        scope = {
            "type": "http",
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/admin/keys/create",
            "query_string": b"",
            "headers": [(b"content-type", b"application/x-www-form-urlencoded")],
            "server": ("test", 80),
            "client": ("test", 1234),
        }
        return Request(scope, receive)

    def test_admin_auth_and_csrf_token(self):
        with patch.dict("os.environ", {"TOMATO_ADMIN_TOKEN": "test-admin-secret"}):
            require_admin(HTTPBasicCredentials(username="admin", password="test-admin-secret"))
            token = _new_csrf_token("test-admin-secret")
            self.assertTrue(_verify_csrf_token(token, "test-admin-secret"))
            self.assertFalse(_verify_csrf_token(token, "wrong-secret"))
            with self.assertRaises(HTTPException) as raised:
                require_admin(HTTPBasicCredentials(username="admin", password="wrong"))
        self.assertEqual(raised.exception.status_code, 401)

    def test_admin_can_create_budgeted_one_time_api_key(self):
        with patch.dict("os.environ", {"TOMATO_ADMIN_TOKEN": "test-admin-secret"}):
            token = _new_csrf_token("test-admin-secret")
            response = asyncio.run(
                create_key(
                    self.make_request(
                        {
                            "csrf": token,
                            "team_id": str(self.team.id),
                            "name": "one-time-key",
                        }
                    ),
                    None,
                    self.db,
                )
            )
        self.assertEqual(response.status_code, 200)
        body = response.body.decode()
        self.assertIn("will not be shown again", body)
        match = re.search(r"<pre>(tk_[^<]+)</pre>", body)
        self.assertIsNotNone(match)
        raw_key = match.group(1)
        with self.factory() as db:
            stored = db.query(ApiKey).filter(ApiKey.name == "one-time-key").one()
            self.assertNotEqual(stored.key_hash, raw_key)
            self.assertEqual(db.query(Team).filter(Team.id == self.team.id).one().budget_limit, 500)
        page = _render_page(self.db)
        self.assertIn("admin-ui-team", page.body.decode())
        self.assertEqual(page.headers["cache-control"], "no-store")
        self.assertNotIn(raw_key, page.body.decode())

    def test_admin_page_escapes_team_names(self):
        self.team.name = "<script>alert(1)</script>"
        self.db.commit()
        page = _render_page(self.db)
        rendered = page.body.decode()
        self.assertNotIn("<script>alert(1)</script>", rendered)
        self.assertIn("&lt;script&gt;", rendered)


if __name__ == "__main__":
    unittest.main()
