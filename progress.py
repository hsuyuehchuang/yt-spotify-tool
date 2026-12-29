"""進度計算與終端進度條（CLI / Web 共用）。

抽離原 shazam_pipeline.Progress 的百分比、命中數與 ETA 計算邏輯，
讓 Web SSE（透過 emit 回呼）與 CLI 終端進度條使用完全一致的公式。
"""

import time


def format_mmss(sec: float | int | None) -> str:
    """將秒數格式化為 MM:SS；None 時回傳 '--:--'。"""
    if sec is None:
        return "--:--"
    m, s = divmod(max(0, int(sec)), 60)
    return f"{m:02d}:{s:02d}"


class ProgressTracker:
    """單支或多支影片掃描進度計算器。

    回傳的事件字典保證符合介面約定：
      {'type': 'progress', 'pct': 0..100, 'hits': int, 'eta': float|None, ...}
    """

    def __init__(
        self,
        duration: float,
        *,
        video_index: int = 0,
        total_videos: int = 1,
        base_hits: int = 0,
        job_start: float | None = None,
        clock=None,
    ):
        self.duration = float(duration) if duration and duration > 0 else 1.0
        self.video_index = max(0, int(video_index))
        self.total_videos = max(1, int(total_videos))
        self.base_hits = max(0, int(base_hits))
        self._clock = clock or time.monotonic
        self.start = self._clock()
        self.job_start = self.start if job_start is None else job_start
        self.windows = 0
        self.hits = 0
        self.pos = 0.0

    @property
    def total_hits(self) -> int:
        return self.base_hits + self.hits

    def update(self, pos: float, track=None) -> dict:
        self.windows += 1
        self.pos = max(0.0, float(pos))
        video_ratio = min(1.0, self.pos / self.duration)
        overall_ratio = min(
            1.0, max(0.0, (self.video_index + video_ratio) / self.total_videos)
        )
        pct = round(overall_ratio * 100.0, 1)

        elapsed = max(0.0, self._clock() - self.job_start)
        if overall_ratio > 0.02:
            eta: float | None = round(max(0.0, elapsed / overall_ratio - elapsed), 1)
        else:
            eta = None

        avg_step = self.pos / self.windows if self.windows else 0.0
        remain = max(0, int((self.duration - self.pos) / avg_step)) if avg_step > 0 else 0
        return {
            "type": "progress",
            "pct": pct,
            "hits": self.total_hits,
            "eta": eta,
            "pos": round(self.pos, 1),
            "duration": round(self.duration, 1),
            "windows": self.windows,
            "remain": remain,
        }

    def record_hit(self, pos: float = 0.0, song: dict | None = None) -> int:
        self.hits += 1
        return self.total_hits

    def complete(self) -> dict:
        overall_ratio = min(1.0, (self.video_index + 1) / self.total_videos)
        pct = round(overall_ratio * 100.0, 1)
        if overall_ratio >= 1.0:
            eta: float | None = 0.0
        elif overall_ratio > 0.02:
            elapsed = max(0.0, self._clock() - self.job_start)
            eta = round(max(0.0, elapsed / overall_ratio - elapsed), 1)
        else:
            eta = None
        return {
            "type": "progress",
            "pct": pct,
            "hits": self.total_hits,
            "eta": eta,
            "pos": round(self.duration, 1),
            "duration": round(self.duration, 1),
            "windows": self.windows,
            "remain": 0,
        }


class StepProgressTracker:
    """步驟型工作（例如多支影片卡片爬取）的進度計算器。"""

    def __init__(self, total_steps: int, *, clock=None):
        self.total_steps = max(1, int(total_steps))
        self._clock = clock or time.monotonic
        self.start = self._clock()
        self.completed = 0
        self.hits = 0

    def advance(self, completed: int, *, hits: int | None = None) -> dict:
        self.completed = max(0, min(self.total_steps, int(completed)))
        if hits is not None:
            self.hits = max(0, int(hits))
        ratio = self.completed / self.total_steps
        pct = round(ratio * 100.0, 1)
        if ratio >= 1.0:
            eta: float | None = 0.0
        elif ratio > 0.02:
            elapsed = max(0.0, self._clock() - self.start)
            eta = round(max(0.0, elapsed / ratio - elapsed), 1)
        else:
            eta = None
        return {
            "type": "progress",
            "pct": pct,
            "hits": self.hits,
            "eta": eta,
        }


class TerminalProgress(ProgressTracker):
    """單支影片的終端機進度條（純文字，用 \\r 即時更新）。"""

    def update(self, pos: float, track=None) -> dict:
        info = super().update(pos, track)
        ratio = min(1.0, self.pos / self.duration)
        bar_n = 24
        filled = int(bar_n * ratio)
        bar = "#" * filled + "-" * (bar_n - filled)
        eta_str = format_mmss(info["eta"] if info["eta"] is not None else 0)
        print(
            f"\r  [{bar}] {ratio * 100:3.0f}%  {format_mmss(self.pos)}/{format_mmss(self.duration)}  "
            f"命中 {self.hits}  視窗 {self.windows}(剩~{info['remain']})  ETA {eta_str}  ",
            end="",
            flush=True,
        )
        return info

    def found(self, pos: float, song: dict) -> None:
        self.record_hit(pos, song)
        print(
            f"\r{' ' * 92}\r    {format_mmss(pos)} 命中: {song['song']} - {song['artist']}",
            flush=True,
        )

    def done(self) -> None:
        print()
