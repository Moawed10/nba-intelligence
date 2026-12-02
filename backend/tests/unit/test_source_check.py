import json
from types import SimpleNamespace

from app.cli import source_check_command
from app.ingestion.client import NonRetryableSourceError


class Source:
    def __init__(self, live_error: Exception | None = None) -> None:
        self.live_error = live_error

    def fetch(self, endpoint_cls, **params):
        return SimpleNamespace(frames=[[1, 2, 3]])

    def fetch_live(self, endpoint_cls, **params):
        if self.live_error:
            raise self.live_error
        return {"scoreboard": {"games": [{}, {}]}}


def test_a_host_passes_only_when_both_nba_sources_answer(capsys):
    assert source_check_command(Source()) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["reachable"] and report["stats"]["rows"] == 3 and report["live"]["rows"] == 2

    assert source_check_command(Source(NonRetryableSourceError("HTTP 403"))) == 1
    report = json.loads(capsys.readouterr().out)
    assert not report["reachable"] and report["stats"]["reachable"]
    assert report["live"] == {"reachable": False, "error": "NonRetryableSourceError"}
