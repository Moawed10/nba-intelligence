from app.sync.worker import stalled_loops


def test_only_a_loop_past_its_limit_counts_as_stalled():
    beats = {"main": 0.0, "live": 0.0}
    assert stalled_loops(beats, 500.0) == []
    assert stalled_loops(beats, 700.0) == ["live"]
    assert stalled_loops(beats, 3700.0) == ["live", "main"]
    assert stalled_loops({}, 10_000.0) == []
