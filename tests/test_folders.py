from unittest.mock import patch
from fastapi.testclient import TestClient

import utils
from web.app import create_app
from web.jobs import JobRecord

BASE = "http://127.0.0.1:8888"
HEADERS = {"X-YT-Folder": "pick"}


def test_pick_and_validate(tmp_path):
    app = create_app()
    params = {"action": "download", "url": "https://youtu.be/example"}
    folder = tmp_path / "音樂 & Sets"
    folder.mkdir()
    with TestClient(app, base_url=BASE) as client, patch("web.app.pick_folder") as pick:
        path = "/api/folders/pick"
        assert client.post(path).status_code == 403
        assert client.post(path, headers={**HEADERS, "origin":"https://example.com"}).status_code == 403
        pick.assert_not_called()
        pick.return_value = None
        assert client.post(path, headers=HEADERS).json() is None
        pick.return_value = folder
        chosen = client.post(path, headers=HEADERS).json()
        assert chosen["path"] == str(folder)
        with patch.object(app.state.job_manager, "create_job") as create:
            create.return_value = JobRecord("xx", params["url"], "youtube", "download")
            assert client.post("/api/jobs", json=dict(params, folder_id=str(folder))).status_code == 409
            params["folder_id"] = chosen["id"]
            assert client.post("/api/jobs", json=params).status_code == 200
            assert create.call_args.kwargs["output_dir"] == str(folder)
            folder.rmdir()
            assert client.post("/api/jobs", json=params).status_code == 409
            create.assert_called_once()


def test_custom_path_and_progress(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("YT_TOOL_WEB", "1")
    monkeypatch.setenv("YT_DOWNLOAD_DIR", str(tmp_path))
    assert utils.make_output_dir() == str(tmp_path)
    hook = utils.web_progress_options()["progress_hooks"][0]
    report = dict(status="downloading", downloaded_bytes=10, total_bytes=20, eta=9)
    hook(report)
    hook(report)
    assert capsys.readouterr().out == "YT_PROGRESS [50, 9]\n"


def test_playlist_progress():
    manager = create_app().state.job_manager
    job = JobRecord("demo", "", "youtube", "download")
    send = lambda line: manager._emit_download_line(job, line)
    send("[1/2] 100% 中文歌名")
    assert job.progress["pct"] == 0
    send("YT_PROGRESS [50, 9]")
    assert job.progress["pct"] == 25 and job.progress["eta"] == 9
    send("[2/2] Track 2")
    assert job.progress["pct"] == 50
    send("YT_PROGRESS [100, null]")
    assert job.progress["pct"] < 100 and job.progress["converting"]
    assert len(job.logs) == 2
    manager._finish_job(job, "completed")
    assert job.progress["pct"] == 100
