#!/usr/bin/env python3
"""Tests for gdoc_review.py — no network, all fixtures.

The interesting logic is anchor matching. Google stores a comment's anchor as the
text looked when the comment was made, and returns it HTML-escaped, while the
Docs API returns real characters. Get the normalisation wrong and roughly a third
of real anchors fail to match and are wrongly reported as orphaned — which is the
failure that would quietly hide feedback, so it is the bulk of what is tested here.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from gdoc_review import (  # noqa: E402
    build_records, extract_doc_id, heading_for, locate, normalise, resolve_doc,
)


class NormaliseTests(unittest.TestCase):
    def test_html_entities_are_unescaped(self):
        # Drive returns anchors HTML-escaped; the Docs body does not.
        self.assertEqual(normalise("I&#39;d set it up well."), "I'd set it up well.")
        self.assertEqual(normalise("&quot;a-Go Sunday&quot;"), '"a-Go Sunday"')

    def test_smart_quotes_and_dashes_are_folded(self):
        self.assertEqual(normalise("the preacher’s part"), "the preacher's part")
        self.assertEqual(normalise("“quoted”"), '"quoted"')
        self.assertEqual(normalise("a — b"), "a - b")

    def test_nbsp_and_runs_of_whitespace_collapse(self):
        self.assertEqual(normalise("your  much better"), "your much better")
        self.assertEqual(normalise("a\n\n  b\t c"), "a b c")

    def test_zero_width_space_is_stripped(self):
        self.assertEqual(normalise("fi​re"), "fire")


class LocateTests(unittest.TestCase):
    def setUp(self):
        self.body = normalise(
            "I'd set it up well. I thought. "
            "Paper, kindling, arranged so it'd catch fast. "
            "It burned. Then it dwindled."
        )

    def test_exact_match(self):
        self.assertEqual(locate("I'd set it up well.", self.body), 0)

    def test_escaped_anchor_matches_unescaped_body(self):
        # The regression this whole module exists for.
        self.assertGreaterEqual(locate("I&#39;d set it up well.", self.body), 0)

    def test_edited_anchor_falls_back_to_opening_words(self):
        # Reviewer anchored a long range; the tail has since been reworded.
        anchor = "Paper, kindling, arranged so it'd catch fast and heat the chimney"
        self.assertGreaterEqual(locate(anchor, self.body), 0)

    def test_genuinely_absent_anchor_is_a_miss(self):
        self.assertEqual(locate("Housing a visible incarnational presence", self.body), -1)

    def test_empty_anchor_is_a_miss(self):
        self.assertEqual(locate("", self.body), -1)

    def test_short_anchor_is_not_matched_by_loose_fallback(self):
        # A 2-word anchor must not be fuzzy-matched into the wrong place.
        self.assertEqual(locate("zzz qqq", self.body), -1)


class HeadingTests(unittest.TestCase):
    def setUp(self):
        self.headings = [(0, "Title"), (100, "First half"), (500, "Second half")]

    def test_picks_nearest_preceding_heading(self):
        self.assertEqual(heading_for(150, self.headings), "First half")
        self.assertEqual(heading_for(500, self.headings), "Second half")
        self.assertEqual(heading_for(9999, self.headings), "Second half")

    def test_before_any_heading(self):
        self.assertEqual(heading_for(0, [(50, "Later")]), "(before the first heading)")


def _comment(cid, anchor, content, **kw):
    c = {
        "id": cid,
        "author": {"displayName": kw.get("author", "A Person")},
        "content": content,
        "createdTime": kw.get("created", "2026-07-30T00:00:00Z"),
        "resolved": kw.get("resolved", False),
        "deleted": kw.get("deleted", False),
        "quotedFileContent": {"value": anchor} if anchor else {},
        "replies": kw.get("replies", []),
    }
    return c


class BuildRecordsTests(unittest.TestCase):
    def setUp(self):
        self.body = "Alpha beat one text here. Beta beat two text here. Gamma beat three text here."
        self.headings = [(0, "Alpha beat one text here.")]

    def test_placed_are_returned_in_document_order_not_date_order(self):
        # Newest comment anchors earliest in the doc — document order must win.
        comments = [
            _comment("late-but-early", "Alpha beat one", "first in doc", created="2026-08-01T00:00:00Z"),
            _comment("early-but-late", "Gamma beat three", "last in doc", created="2026-07-01T00:00:00Z"),
        ]
        placed, orphaned = build_records(comments, self.body, self.headings)
        self.assertEqual([r["id"] for r in placed], ["late-but-early", "early-but-late"])
        self.assertEqual(orphaned, [])

    def test_unmatched_anchor_goes_to_orphaned_not_position_zero(self):
        # The dangerous failure: a miss silently sorting to the top of the brief.
        comments = [_comment("gone", "text that was cut entirely", "stale note")]
        placed, orphaned = build_records(comments, self.body, self.headings)
        self.assertEqual(placed, [])
        self.assertEqual([r["id"] for r in orphaned], ["gone"])

    def test_deleted_comments_are_dropped(self):
        comments = [_comment("x", "Alpha beat one", "gone", deleted=True)]
        placed, orphaned = build_records(comments, self.body, self.headings)
        self.assertEqual((placed, orphaned), ([], []))

    def test_deleted_replies_are_dropped_but_comment_survives(self):
        comments = [_comment("x", "Alpha beat one", "keep", replies=[
            {"author": {"displayName": "R"}, "content": "kept", "createdTime": "2026-07-30T00:00:00Z", "deleted": False},
            {"author": {"displayName": "R"}, "content": "dropped", "createdTime": "2026-07-30T00:00:00Z", "deleted": True},
        ])]
        placed, _ = build_records(comments, self.body, self.headings)
        self.assertEqual(len(placed[0]["replies"]), 1)
        self.assertEqual(placed[0]["replies"][0]["content"], "kept")

    def test_no_beat_number_is_stored_on_a_record(self):
        # The renumbering guard: identity is the anchor, position is derived.
        # A record must carry no field that would go stale if a beat were inserted.
        comments = [_comment("x", "Beta beat two", "note")]
        placed, _ = build_records(comments, self.body, self.headings)
        self.assertNotIn("beat", placed[0])
        self.assertIn("pos", placed[0])
        self.assertIn("anchor", placed[0])

    def test_position_shifts_when_a_beat_is_inserted_above(self):
        # Same comment, same anchor, body gained a section above it. The record
        # must still resolve — to a NEW position — rather than break.
        comments = [_comment("x", "Gamma beat three", "note")]
        before, _ = build_records(comments, self.body, self.headings)
        wider = "Inserted brand new beat text. " + self.body
        after, _ = build_records(comments, wider, self.headings)
        self.assertGreater(after[0]["pos"], before[0]["pos"])
        self.assertEqual(after[0]["anchor"], before[0]["anchor"])


class ResolveDocTests(unittest.TestCase):
    """--doc beats the manifest; absent both, exit rather than guess."""

    def test_override_wins_over_manifest(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            (folder / ".gdoc-sync.json").write_text(json.dumps({"document_id": "from-manifest"}))
            doc, src = resolve_doc(folder, "from-flag")
            self.assertEqual(doc, "from-flag")
            self.assertEqual(src, "--doc")

    def test_manifest_used_when_no_override(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            (folder / ".gdoc-sync.json").write_text(json.dumps({"document_id": "from-manifest"}))
            doc, src = resolve_doc(folder, None)
            self.assertEqual(doc, "from-manifest")
            self.assertIn("gdoc-sync", src)

    def test_no_doc_anywhere_exits_rather_than_defaulting(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(SystemExit):
                resolve_doc(Path(d), None)


class ExtractDocIdTests(unittest.TestCase):
    def test_bare_id_passes_through(self):
        self.assertEqual(extract_doc_id("1fRJZyO_S0zT"), "1fRJZyO_S0zT")

    def test_full_url_is_reduced_to_the_id(self):
        url = "https://docs.google.com/document/d/1fRJZyO_S0zT/edit?tab=t.0"
        self.assertEqual(extract_doc_id(url), "1fRJZyO_S0zT")


if __name__ == "__main__":
    unittest.main(verbosity=2)
