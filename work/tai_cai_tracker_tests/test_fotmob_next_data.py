import unittest

from outputs.tai_cai_tracker.fotmob import _next_data


class NextDataParsingTest(unittest.TestCase):
    def test_crossorigin_attribute(self):
        page = (
            '<html><body><script id="__NEXT_DATA__" type="application/json" '
            'crossorigin="anonymous">{"props":{"value":42}}</script></body></html>'
        )
        self.assertEqual(_next_data(page)["props"]["value"], 42)

    def test_legacy_tag_without_extra_attributes(self):
        page = (
            '<script id="__NEXT_DATA__" type="application/json">'
            '{"props":{"value":"legacy"}}</script>'
        )
        self.assertEqual(_next_data(page)["props"]["value"], "legacy")

    def test_reordered_attributes(self):
        page = (
            '<script type="application/json" id="__NEXT_DATA__" '
            'nonce="abc" defer>{"props":{"value":7}}</script>'
        )
        self.assertEqual(_next_data(page)["props"]["value"], 7)

    def test_missing_tag_raises_original_message(self):
        with self.assertRaises(ValueError) as ctx:
            _next_data("<html><body>no data</body></html>")
        self.assertEqual(
            str(ctx.exception), "FotMob __NEXT_DATA__ block was not found"
        )


if __name__ == "__main__":
    unittest.main()
