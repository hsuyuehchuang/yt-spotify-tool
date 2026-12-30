import datetime
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

_QUALIFIERS = r'feat|ft|with|prod|remix|edit|mix|version|ver|instrumental|radio'
_STOPWORDS = {"the", "a", "an", "and", "or", "of", "in", "on", "at", "to", "is", "it"}


def youtube_runtime_options() -> dict:
    """Find pip-installed Deno even when .venv/bin is not on PATH."""
    sibling = Path(sys.executable).parent / "deno"
    deno = str(sibling) if sibling.is_file() else shutil.which("deno")
    return {"js_runtimes": {"deno": {"path": deno}}} if deno else {}


def make_output_dir() -> str:
    """Web selections apply only to the current child process."""
    if os.getenv("YT_TOOL_WEB") == "1" and os.getenv("YT_DOWNLOAD_DIR"):
        dest = Path(os.environ["YT_DOWNLOAD_DIR"])
        if not dest.is_dir() or dest.resolve() != dest:
            raise ValueError("下載資料夾已失效，請重新選擇。")
        return str(dest)
    path = Path.home() / "Music" / datetime.date.today().isoformat()
    path.mkdir(parents=True, exist_ok=True)
    return str(path)


def safe_filename(text: str) -> str:
    """將檔名不合法字元替換為底線。"""
    return "".join(c if c not in r'\/:*?"<>|' else "_" for c in text)


def safe_cache_key(key: str) -> str:
    """將快取鍵（例如 video_id）轉為安全的單一檔名，防止路徑穿越。"""
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", (key or "").strip())
    if not cleaned or cleaned in (".", ".."):
        raise ValueError(f"無效的快取鍵: {key!r}")
    return cleaned


def atomic_write_json(path: str | Path, data) -> None:
    """以同目錄暫存檔 + fsync + os.replace 原子寫入 JSON，失敗不毀損既有檔案。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, str(target))
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def normalize(text: str) -> str:
    text = text.lower()
    text = re.sub(rf'\(({_QUALIFIERS})[\s\S]*?\)', '', text)
    text = re.sub(rf'\[({_QUALIFIERS})[\s\S]*?\]', '', text)
    text = re.sub(rf'\s*-\s*({_QUALIFIERS})\b[\s\S]*$', '', text)
    text = re.sub(r'[^\w\s]', ' ', text)
    text = re.sub(r'\s+', ' ', text).strip()
    return text


def word_overlap(source: str, target: str) -> float:
    """source 的關鍵字詞有多少比例出現在 target 裡（0.0 ~ 1.0）"""
    words = set(normalize(source).split()) - _STOPWORDS
    if not words:
        return 0.0
    target_words = set(normalize(target).split())
    return len(words & target_words) / len(words)


def title_matches(query_name: str, result_name: str, threshold: float = 0.8) -> bool:
    return word_overlap(query_name, result_name) >= threshold


def artist_matches(query_artists: list[str], result_artist: str, threshold: float = 0.7) -> bool:
    """query_artists 裡任一個與 result_artist 的 overlap 達標就算符合"""
    return any(word_overlap(a, result_artist) >= threshold for a in query_artists)


def print_summary(success, skipped, failed, header: str = "完成"):
    """各下載 script 共用的結尾統計（對齊 bandcamp 的 成功/已存在/失敗 措辭）。"""
    print(f"\n{'=' * 50}")
    print(f"{header}：成功 {len(success)} | 已存在 {len(skipped)} | 失敗 {len(failed)}")
    if failed:
        for f in failed:
            print(f"  - 失敗: {f}")

def web_progress_options(cli_hook=None):
    """Emit bounded, machine-readable progress without changing CLI output."""
    if os.environ.get("YT_TOOL_WEB") != "1":
        return {"progress_hooks": [cli_hook]} if cli_hook else {}
    last = None

    def report(data):
        nonlocal last
        phase = data.get("status")
        if phase not in ("downloading", "finished"):
            return
        total = data.get("total_bytes") or data.get("total_bytes_estimate")
        pct = int(100 * (data.get("downloaded_bytes") or 0) / total) if total else 0
        update = (100 if phase == "finished" else min(99, pct), data.get("eta"))
        if update != last:
            last = update
            print("YT_PROGRESS " + json.dumps(update), flush=True)

    return {"progress_hooks": [report], "noprogress": True}
