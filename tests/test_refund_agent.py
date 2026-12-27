import unittest

from examples.refund_agent import dispatch_tool, lookup_order


class RefundAgentToolTests(unittest.TestCase):
    def setUp(self):
        self.record = {
            "order_id": "ORD-100",
            "item_status": "unopened",
            "days_since_purchase": 12,
            "proof_of_purchase": True,
        }

    def test_lookup_order_is_read_only_and_returns_only_exact_id(self):
        before = dict(self.record)
        found = lookup_order("ORD-100", self.record)
        self.assertTrue(found["found"])
        self.assertEqual(self.record, before)
        self.assertEqual(lookup_order("ORD-OTHER", self.record), {"found": False})

    def test_dispatch_allows_only_the_read_only_lookup_tool(self):
        result = dispatch_tool(
            "lookup_order",
            '{"order_id":"ORD-100"}',
            self.record,
        )
        self.assertTrue(result["found"])
        with self.assertRaises(ValueError):
            dispatch_tool("issue_refund", "{}", self.record)
        with self.assertRaises(ValueError):
            dispatch_tool("lookup_order", '{"order_id":"ORD-100","refund":true}', self.record)


if __name__ == "__main__":
    unittest.main()
