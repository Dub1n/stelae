import sqlite3

from stelae_lib.omo_jobs import progress


def test_saved_progress_is_redacted_bounded_and_turn_local():
    with sqlite3.connect(":memory:") as conn:
        assert progress.load(conn, "request-a") == {}
        original = progress.Capture(blocks=["original token=fake"], gap=False, truncated=False)
        progress.save(conn, "request-a", progress.ORIGINAL, original)
        followup = progress.Capture(blocks=["discarded", "a" + "😀" * 768], gap=False, truncated=False)
        progress.save(conn, "request-a", 0, followup)

        first = {"progress_tail": {"blocks": ["original [redacted]"], "gap": False, "truncated": False}}
        assert progress.load(conn, "request-a") == first
        assert progress.load(conn, "request-a", 0) == {
            "progress_tail": {"blocks": ["a" + "😀" * 767], "gap": True, "truncated": True},
        }
        assert progress.load(conn, "request-b", 0) == {}
        assert progress.load(conn, "request-a") == first
