"""Exercise the actual FastAPI -> service -> SSE path with offline inputs."""
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from web.app import create_app


@pytest.mark.parametrize("action", ["cards", "shazam"])
def test_job_flow(tmp_path, monkeypatch, action):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SPOTIFY_TOKEN_CACHE", str(tmp_path / "token"))
    song = {"song": "測試", "artist": "本機", "pos": 12}
    playlist = ("Demo", [{"id": "demo", "title": "Example"}])
    with (
        patch("audio_source.parse_playlist", return_value=playlist),
        patch("youtube_cards.fetch_youtube_cards", return_value=[song]),
        patch("audio_source.fetch_youtube_cards", return_value=[]),
        patch("recognizer.load_checkpoint", return_value=[song]),
        patch("audio_source.download_audio", side_effect=AssertionError("offline")),
        patch("service.build_recognizer"),
        TestClient(create_app(), base_url="http://127.0.0.1:8888") as client,
    ):
        res = client.post("/api/jobs", json={
            "url": "https://youtu.be/exampleTest", "action": action, "spotify": False,
        })
        res.raise_for_status()
        path = "/api/jobs/" + res.json()["job_id"]
        events = client.get(path + "/events").text
        result = client.get(path).json()
        assert result["status"] == "completed", result["logs"]
        assert result["progress"]["pct"] == 100
        assert result["songs"][0]["song"] == "測試"
        assert "event: song" in events and "event: progress" in events
        for fmt in ("csv", "txt"):
            assert "測試" in client.get(path + "/tracklist?format=" + fmt).text


def test_reject_unsupported_spotify_tracks():
    with TestClient(create_app(), base_url="http://127.0.0.1:8888") as client:
        for path in ("/api/resolve", "/api/jobs"):
            res = client.post(path, json={
                "url": "https://open.spotify.com/track/example", "action": "download",
            })
            assert res.status_code == 400
            assert "播放清單" in res.json()["detail"]


def test_job_finishing_during_replay_delivers_queued_events():
    import asyncio
    from web.auth import SpotifyAuthManager
    from web.jobs import JobManager, JobRecord

    async def exercise():
        manager = JobManager(SpotifyAuthManager())
        job = JobRecord("demo", "https://youtu.be/example", "youtube", "cards")
        manager._publish(job, "status", {"status": "running"})
        stream = manager.subscribe(job)
        assert "retry:" in await anext(stream)
        assert "event: status" in await anext(stream)
        manager._publish(job, "song", {"song": "sample"})
        manager._finish_job(job, "completed")
        frames = [frame async for frame in stream]
        assert [frame.splitlines()[1] for frame in frames] == [
            "event: song", "event: progress", "event: done"
        ]
        assert not job.subscribers

    asyncio.run(exercise())
