"""YouTube 長影片 -> Shazam/ACRCloud 辨識 -> 單一 Spotify 清單（整晚安全模式）。

針對 DJ mix / 合輯這類「未標記長影片」。核心管線與進度計算已抽至 service.py 與
progress.py 與 Web 共用，本檔保留完整 CLI 指令、互動模式、多網址與即時 tracklist 檔。

用法：
    python3 shazam_pipeline.py                         互動：一行一個網址貼，空白 Enter 結束
    python3 shazam_pipeline.py URL1 URL2 ... [清單名] [--no-spotify] [--refresh] [--fine]

旗標：
    --no-spotify   只辨識並寫 tracklist 檔，完全不碰 Spotify（不需登入）
    --refresh      忽略 .shazam-cache 既有 checkpoint，重新辨識
    --fine         細掃（每 6 秒一窗）。預設是每 30 秒一窗（DJ 每首放 30-60 秒夠用又省）；
                   只有超快 rapid mix（每首 <30 秒）想抓細節時才加這個。
"""

import asyncio
import datetime
import sys

import config
import music
import spotify_client
from progress import TerminalProgress, format_mmss
from service import (
    COOLDOWN_SEC,
    DEFAULT_STEP,
    MAX_CONSECUTIVE_BLOCKS,
    STATUS_LABEL,
    TrackSink,
    build_recognizer,
    reset_engines,
    run_shazam_urls,
)
from utils import safe_filename

# 相容舊名稱匯出
Progress = TerminalProgress
_STATUS_LABEL = STATUS_LABEL
_mmss = format_mmss
_safe_filename = safe_filename
_reset_engines = reset_engines


def _build_recognizer():
    """Shazam 一定有；三個 ACRCloud 環境變數都填了才加 ACRCloud 當第二引擎。"""
    host, key, secret = config.get_acrcloud_config()
    return build_recognizer(
        enable_acrcloud=bool(host and key and secret),
        log_fn=lambda msg: print(f"  {msg}", flush=True),
    )


def _print_final_list(results):
    print(f"\n{'=' * 50}")
    print(f"全部辨識到的歌（共 {len(results)} 首）")
    print(f"{'=' * 50}")
    for i, r in enumerate(results, 1):
        tag = STATUS_LABEL.get(r["status"], r["status"])
        if r["status"] == "not_found" and r.get("exists_on"):
            tag += f"，其他平台有: {', '.join(r['exists_on'])}"
        print(f"{i:>3}. {r['song']} - {r['artist']}  [{tag}]（{r.get('source') or '?'}）")


def _parse_args(argv=None):
    raw_args = sys.argv[1:] if argv is None else list(argv)
    flags = {"--no-spotify", "--refresh", "--save-list", "--fine"}
    args = [a for a in raw_args if a not in flags]
    no_spotify = "--no-spotify" in raw_args
    refresh = "--refresh" in raw_args
    fine = "--fine" in raw_args

    urls = [a for a in args if a.startswith("http")]
    names = [a for a in args if not a.startswith("http")]
    name_arg = names[0] if names else None

    if not urls:
        if config.is_web_mode():
            print("[錯誤] Web 模式禁止互動輸入，請提供 YouTube 網址參數。", flush=True)
            return [], name_arg, no_spotify, refresh, fine
        print("貼上 YouTube 網址（可多個，一行一個，空白 Enter 結束）：")
        while True:
            u = input(">>> ").strip()
            if not u:
                break
            urls.append(u)
        if urls:
            name_arg = input("Spotify 清單名稱（Enter = 用第一支標題）: ").strip() or None
    return urls, name_arg, no_spotify, refresh, fine


async def main(argv=None) -> int:
    urls, name_arg, no_spotify, refresh, fine = _parse_args(argv)
    if not urls:
        print("沒有輸入網址，結束。")
        return 1 if config.is_web_mode() else 0

    for u in urls:
        if music.detect_platform(u) != "youtube":
            print(f"[錯誤] 只支援有效的 YouTube 網址: {u}", flush=True)
            return 1

    print(f"=== 解析 {len(urls)} 個來源 ==={' (--refresh)' if refresh else ''}")

    sp = None
    if not no_spotify:
        try:
            sp = spotify_client.get_client(non_interactive=config.is_web_mode())
        except Exception as exc:
            print(f"[錯誤] Spotify 授權失敗: {exc}", flush=True)
            return 1

    created_tracklist: list[str] = []

    def init_tracklist(effective_name: str) -> str:
        today = datetime.date.today().strftime("%Y-%m-%d")
        path = f"./{today}_{safe_filename(effective_name)}_tracklist.txt"
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"# {effective_name}  ({today})\n\n")
        print(f"tracklist（即時寫入）: {path}", flush=True)
        created_tracklist.append(path)
        return path

    def on_event(ev: dict):
        if ev.get("type") == "log":
            print(ev["message"], flush=True)

    host, key, secret = config.get_acrcloud_config()
    result = await run_shazam_urls(
        urls,
        name_arg,
        emit=on_event,
        sp=sp,
        fine=fine,
        refresh=refresh,
        acrcloud=bool(host and key and secret),
        tracklist_path_fn=init_tracklist,
        progress_factory=TerminalProgress,
    )

    if result.get("playlist_url"):
        print(f"清單連結: {result['playlist_url']}", flush=True)

    _print_final_list(result["songs"])
    summary = result["summary"]
    print("\n=== 完成 ===")
    print(
        f"辨識到 {summary['total']} 首；新增 Spotify {summary['added']} 首"
        f" | 已在清單 {summary['already_exists']} 首"
        f" | 錯誤 {summary['errors']} 首"
        f"{'（--no-spotify，只記名）' if no_spotify else ''}"
    )
    if created_tracklist:
        print(f"tracklist: {created_tracklist[0]}")
    return 0 if result["status"] == "completed" else 1


if __name__ == "__main__":
    code = asyncio.run(main())
    sys.stdout.flush()
    sys.stderr.flush()
    sys.exit(code)
