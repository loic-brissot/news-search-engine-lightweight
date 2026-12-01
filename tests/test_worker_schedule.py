from contextlib import contextmanager
from unittest.mock import MagicMock, patch

from newsearch.config import FeedConfig, SourceConfig, SourcesFileConfig
from newsearch.ingest.poller import PollResult
from newsearch.worker import FeedScheduler, poll_due_feeds


class _FakeClock:
    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _sources_cfg() -> SourcesFileConfig:
    return SourcesFileConfig(
        sources=[
            SourceConfig(
                id="fast_src",
                name="Fast",
                homepage="https://fast.example.com",
                country="GB",
                feeds=[
                    FeedConfig(
                        url="https://fast.example.com/rss",
                        language="en",
                        section="top",
                        poll_interval=60,
                    )
                ],
                article_hosts=["fast.example.com"],
                enabled=True,
            ),
            SourceConfig(
                id="slow_src",
                name="Slow",
                homepage="https://slow.example.com",
                country="FR",
                feeds=[
                    FeedConfig(
                        url="https://slow.example.com/rss",
                        language="fr",
                        section="top",
                        poll_interval=600,
                    )
                ],
                article_hosts=["slow.example.com"],
                enabled=True,
            ),
            SourceConfig(
                id="disabled_src",
                name="Disabled",
                homepage="https://disabled.example.com",
                country="DE",
                feeds=[
                    FeedConfig(
                        url="https://disabled.example.com/rss",
                        language="de",
                        section="top",
                        poll_interval=60,
                    )
                ],
                article_hosts=["disabled.example.com"],
                enabled=False,
            ),
        ]
    )


def test_scheduler_respects_poll_intervals_and_enabled_flag():
    cfg = _sources_cfg()
    clock = _FakeClock(1000.0)
    sched = FeedScheduler(cfg, clock=clock)

    polled: list[str] = []

    def fake_poll(_conn, _client, source, feed, _model, **_kwargs):
        polled.append(source.id)
        return PollResult(source_id=source.id, feed_url=str(feed.url), http_status=200)

    @contextmanager
    def fake_conn(_url):
        yield MagicMock()

    with patch("newsearch.worker.get_connection", fake_conn):
        # t=1000: both enabled feeds are due immediately; disabled is skipped
        poll_due_feeds("postgresql://unused", cfg, None, model_id="m", scheduler=sched, poll_fn=fake_poll)
        assert polled == ["fast_src", "slow_src"]
        assert sched.seconds_until_next() == 60.0

        # t=1030: neither is due yet
        clock.advance(30.0)
        polled.clear()
        poll_due_feeds("postgresql://unused", cfg, None, model_id="m", scheduler=sched, poll_fn=fake_poll)
        assert polled == []
        assert sched.seconds_until_next() == 30.0

        # t=1060: only fast_src (poll_interval=60) is due
        clock.advance(30.0)
        polled.clear()
        poll_due_feeds("postgresql://unused", cfg, None, model_id="m", scheduler=sched, poll_fn=fake_poll)
        assert polled == ["fast_src"]

        # t=1600: slow_src (poll_interval=600) is now due again too
        clock.advance(540.0)
        polled.clear()
        poll_due_feeds("postgresql://unused", cfg, None, model_id="m", scheduler=sched, poll_fn=fake_poll)
        assert polled == ["fast_src", "slow_src"]
