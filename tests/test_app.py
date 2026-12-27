import unittest

from tomato_gateway.main import app, homepage


class AppEntryPointTests(unittest.TestCase):
    def test_root_redirects_visitors_to_public_api_docs(self):
        response = homepage()
        self.assertEqual(response.status_code, 307)
        self.assertEqual(response.headers["location"], "/docs")
        self.assertTrue(any(getattr(route, "path", None) == "/" for route in app.routes))


if __name__ == "__main__":
    unittest.main()
