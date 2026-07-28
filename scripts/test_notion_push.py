"""Unit tests for in-place push + dispatch, using a recording fake for the
Notion API so no network is touched."""
import io
import unittest
from unittest import mock

import notion_push


class InPlaceUpdateTests(unittest.TestCase):
    def test_update_issues_title_clear_then_append_and_never_creates(self):
        calls = []

        def fake_api(token, method, path, body=None, max_retries=5):
            calls.append((method, path.split("?")[0], body))
            if method == "GET" and "/children" in path:
                return {"results": [{"id": "blk1"}, {"id": "blk2"}],
                        "has_more": False}
            return {}

        with mock.patch.object(notion_push, "api_call", fake_api), \
             mock.patch.object(notion_push.time, "sleep", lambda *a, **k: None):
            notion_push.update_page_in_place(
                "tok", "page9", "05 — Homiletical", "# Hi\n\nBody text.")

        methods = [(m, p) for m, p, _ in calls]
        self.assertEqual(methods[0], ("PATCH", "/pages/page9"))      # title first
        self.assertIn(("GET", "/blocks/page9/children"), methods)    # list children
        self.assertIn(("DELETE", "/blocks/blk1"), methods)           # delete each
        self.assertIn(("DELETE", "/blocks/blk2"), methods)
        self.assertIn(("PATCH", "/blocks/page9/children"), methods)  # append new
        self.assertNotIn("POST", [m for m, _ in methods])            # never recreates


class PushStageDispatchTests(unittest.TestCase):
    def test_existing_title_updates_in_place(self):
        with mock.patch.object(notion_push, "update_page_in_place") as upd, \
             mock.patch.object(notion_push, "create_page") as crt:
            pid = notion_push.push_stage(
                "tok", "parent", "05 — Homiletical", "md",
                {"05 — Homiletical": {"id": "p5"}})
        upd.assert_called_once()
        crt.assert_not_called()
        self.assertEqual(pid, "p5")

    def test_absent_title_creates(self):
        with mock.patch.object(notion_push, "update_page_in_place") as upd, \
             mock.patch.object(notion_push, "create_page",
                               return_value="newid") as crt:
            pid = notion_push.push_stage("tok", "parent", "05 — Homiletical",
                                         "md", {})
        crt.assert_called_once()
        upd.assert_not_called()
        self.assertEqual(pid, "newid")


class ApiRetryTests(unittest.TestCase):
    def test_api_call_retries_on_connection_reset(self):
        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b'{"ok": true}'

        calls = {"n": 0}

        def fake_urlopen(req, context=None, timeout=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ConnectionResetError(54, "Connection reset by peer")
            return FakeResp()

        with mock.patch.object(notion_push.urllib.request, "urlopen",
                               fake_urlopen), \
             mock.patch.object(notion_push.time, "sleep", lambda *a, **k: None):
            result = notion_push.api_call("tok", "GET", "/x")

        self.assertEqual(result, {"ok": True})
        self.assertEqual(calls["n"], 2)  # one reset, one success


class RichTextRunCapTests(unittest.TestCase):
    """Notion rejects any block whose rich_text array exceeds 100 elements.

    A heavily formatted blockquote hits that easily, and the API error names an
    opaque block index, so it reads like a script bug rather than a limit.
    """

    def _text_of(self, runs):
        return "".join(r["text"]["content"] for r in runs)

    def test_adjacent_plain_runs_are_coalesced(self):
        # The splitter would otherwise emit one run per span either side of the
        # bold, so plain prose alone could blow the cap.
        runs = notion_push.rich_text("plain " * 300 + "**bold**")
        self.assertEqual(len(runs), 2)
        self.assertEqual(runs[1]["annotations"], {"bold": True})

    def test_heavily_formatted_block_is_capped_without_losing_text(self):
        md = " ".join(f"**b{i}** plain{i}" for i in range(120))
        with mock.patch.object(notion_push.sys, "stderr", io.StringIO()) as err:
            runs = notion_push.rich_text(md)
        self.assertLessEqual(len(runs), notion_push.MAX_RUNS)
        self.assertEqual(self._text_of(runs), md.replace("**", ""))
        self.assertIn("run cap", err.getvalue())

    def test_ordinary_formatting_is_untouched(self):
        runs = notion_push.rich_text("a **b** c *d*")
        self.assertEqual(
            [(r["text"]["content"], r.get("annotations")) for r in runs],
            [("a ", None), ("b", {"bold": True}),
             (" c ", None), ("d", {"italic": True})])

    def test_overlong_flattened_tail_still_respects_both_limits(self):
        # The flattened tail must be re-chunked at MAX_TEXT without pushing the
        # array back over MAX_RUNS.
        md = " ".join(f"**b{i}** {'x' * 300}" for i in range(200))
        with mock.patch.object(notion_push.sys, "stderr", io.StringIO()):
            runs = notion_push.rich_text(md)
        self.assertLessEqual(len(runs), notion_push.MAX_RUNS)
        self.assertTrue(all(len(r["text"]["content"]) <= notion_push.MAX_TEXT
                            for r in runs))
        self.assertEqual(self._text_of(runs), md.replace("**", ""))


if __name__ == "__main__":
    unittest.main()
