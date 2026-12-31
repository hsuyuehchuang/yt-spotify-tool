# yt-music-tools

## Ubuntu 桌面啟動

在專案目錄執行一次 `./install-ubuntu-launcher.sh`，之後雙擊桌面上的 **YT Music Tools**，或按 Super 鍵搜尋同名應用程式。若出現信任提示，右鍵點選捷徑並選擇「允許啟動」。專案移動位置後請重新安裝捷徑。

Ubuntu 的檔案管理員可能用文字編輯器開啟 `start.command`。需要查看啟動訊息時，請在終端機執行 `./start.command`。新機器可先執行 `sudo apt install python3 python3-venv ffmpeg curl xdg-utils`。

## MacBook 快速啟動

用 Mac 上的 VS Code 開啟本機專案資料夾，在終端機執行下列指令。若視窗左下角顯示 SSH 連到 Ubuntu，請先切回 Mac 本機視窗。

```bash
git pull --ff-only origin main
./start.command
```

首次啟動會建立專案專用的 `.venv`、安裝 Python 套件，再開啟預設瀏覽器。辨識套件在 macOS 使用 Python 3.10–3.12。若原本的 `.venv` 不相容，會保留它並改用 `.venv-mac`。若缺少相容的 Python 或 FFmpeg，腳本會用 [Homebrew](https://brew.sh/) 安裝缺少的工具。若尚未安裝 Homebrew 且缺少工具，請先安裝 Homebrew，然後重跑啟動指令。

日後可直接雙擊 Finder 裡的 `start.command`。服務運行時請保持終端機開啟。Mac 和 Ubuntu 各自執行本機服務，兩台都用 `http://127.0.0.1:8888/`，互不依賴。Mac 的 MP3 儲存在 `~/Music/YYYY-MM-DD/`。在 Finder 按 ⌘⇧G，輸入 `~/Music` 即可找到。帳號設定與登入狀態也各自保留在本機。

## 自訂下載位置與進度

貼上網址並選取下載動作，按「選擇資料夾」，在 Mac 或 Ubuntu 的系統視窗選擇目的地。歌曲會直接存入該位置，Bandcamp 專輯另建專輯子目錄。取消選擇會保留先前的位置。重新整理頁面或按「恢復預設」即可改回 `~/Music/YYYY-MM-DD/`。Ubuntu 的選擇器需要 Zenity。

進度條按播放清單項目平均計算。下方顯示目前項目及本首預估剩餘時間，來源未提供時間時顯示 `--:--`。轉檔結束且工作成功後才會顯示 100%。如需排查錯誤，請展開「詳細紀錄」。

## 本機網頁

第一次使用請先完成下方環境設定。執行 `./start.sh` 或 `make web`，開啟 [Music Tools](http://127.0.0.1:8888/)。服務只接受本機連線，按 Ctrl+C 停止。工作進度暫存於記憶體，重啟前請匯出需要的 TXT 或 CSV。

1. 貼上影片或播放清單網址，確認平台及可用動作。
2. 若要寫入 Spotify，先在網頁登入並選擇寫入清單。僅需取得曲目時可直接用 YouTube 音樂卡片或 Shazam。
3. 觀察進度與歌曲清單。下載的檔案保存在執行服務的電腦，請只處理有權使用的內容。

將 Spotify 憑證填入本機 `.env`，變更後重啟服務。舊版曾將憑證放入版本庫，請先在 Spotify 開發者後台輪替 Secret。網頁登入使用獨立的 `.web-token`，CLI 仍使用原本的 `.cache`。如需更改網頁快取位置，啟動時設定 `SPOTIFY_TOKEN_CACHE`。CLI 需要首次登入時請先停掉佔用 8888 埠的網頁服務。

開發測試請先執行 `.venv/bin/python -m pip install -r requirements-dev.txt`，再跑 `.venv/bin/python run_tests.py` 或 `make test`。測試會複製程式至暫存目錄，隔離 HOME、金鑰與快取。已安裝 Chrome 的電腦可另跑 `.venv/bin/python run_tests.py --browser` 驗證桌機、平板和手機版。

## 快速查閱

首次使用先完成下方「環境需求」的安裝。每次開新終端機，請在專案目錄啟用虛擬環境：

```bash
source .venv/bin/activate
```

也可以直接執行 `.venv/bin/python music.py`，不需先啟用環境；統一入口會沿用同一個 Python 執行各平台的子程式。

所有平台下載的 MP3 預設儲存在 `~/Music/YYYY-MM-DD/`，依當天日期共用資料夾；Bandcamp 專輯連結會再建立專輯名稱子資料夾。目錄不存在時會自動建立，不受啟動位置影響。

``` bash
python3 music.py                  # 統一入口：貼網址自動分流（Spotify/YouTube/Bandcamp/SoundCloud/Instagram，推薦）
python3 shazam_pipeline.py        # 長影片/混音 → Shazam 聲紋辨識 → Spotify（互動模式，直接貼網址）
python3 bandcamp-to-mp3.py        # 貼網址下載 MP3（Bandcamp / YouTube 單曲，互動模式）
python3 yt-to-spotify.py          # YouTube 自帶音樂卡片 → Spotify 播放清單
python3 spotify-to-mp3.py         # Spotify 播放清單 → MP3
python3 yt-to-mp3.py scrape       # YouTube 爬歌名 → 下載 MP3
python3 yt-to-mp3.py download     # YouTube 影片/Playlist → 下載 MP3
```

最方便的是 **`music.py`**：貼網址，自動判斷該走哪支（Spotify / Bandcamp / SoundCloud / Instagram 直接分流，
YouTube 會問一句要下載還是辨識）。底層用 subprocess 呼叫既有 script，不動現有程式。

### Instagram 影片／Reels → MP3

執行 `make run`（或 `python3 music.py`），貼上 IG 影片／Reels 分享網址並按 Enter，
就會直接下載成 MP3，不需要再選模式。也可以直接帶網址：

```bash
python3 music.py "https://www.instagram.com/reel/影片代碼/"
```

MP3 放在當天的 `~/Music/YYYY-MM-DD/` 資料夾，檔名包含標題與影片 ID，已存在的檔案不覆寫。
需安裝 `ffmpeg`；音訊包含影片原有的人聲與背景音樂。若 IG 要求登入或限制存取，
下載可能失敗，程式會顯示錯誤後回到貼網址的提示。

`shazam_pipeline` / `bandcamp` / `yt-to-mp3` / `spotify-to-mp3` 也都能各自直接跑（不帶參數）進**互動模式**，
跳提示貼網址，**不用引號、不用跳脫**。把網址當參數傳時，含 `&` 的網址記得用引號包住（見各節範例）。
（`yt-to-spotify` 仍只吃參數。）

> `shazam_pipeline.py` 與 `yt-to-spotify.py` 差異：後者只能抓 YouTube **自帶的音樂卡片**（DJ mix /
> 合輯這類未標記長影片沒有卡片，會抓不到）；前者直接對音軌做 Shazam 聲紋辨識，專治未標記長影片。

---

## 環境需求

一鍵設定（clone 到新機器後）：

```bash
make install                 # 建 .venv + 裝依賴 + 建 .env
sudo apt-get install ffmpeg  # 系統層，需另外裝
```

（不想用 make 也行：`python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`）

**clone 到別台機器會發生什麼**（git 只帶程式碼，不帶環境）：

| 東西 | 跟 git 走 | 新機器要做 |
|---|---|---|
| 程式碼 | 會 | - |
| Spotify 金鑰 | 不會 | 填 `.env` |
| 套件（shazamio 等，在 `.venv`） | 不會 | `make install` |
| ffmpeg（系統層） | 不會 | `apt install ffmpeg` |
| ACRCloud 金鑰 | 不會 | 填 `.env`（範本 `.env.example`） |
| Spotify 登入 token（`.cache`） | 不會 | 第一次跑開瀏覽器登入 |

Spotify API：前往 [Spotify Developer Dashboard](https://developer.spotify.com/dashboard) 建立 App，Redirect URI 填 `http://127.0.0.1:8888/callback`。將 `SPOTIFY_CLIENT_ID`、`SPOTIFY_CLIENT_SECRET` 填入 `.env`。

網頁讀取 Spotify 播放清單也需要登入。請在啟動服務的專案目錄設定本機 `.env`，不要把檔案或內容貼到對話或提交至版本庫。若只需讀取清單，可加入 `SPOTIFY_SCOPE_WRITE=playlist-read-private` 限定網頁登入的權限，這時無法寫入清單。等工作結束、匯出所需結果後重啟服務，開啟 [本機網頁](http://127.0.0.1:8888/)，點「登入 Spotify」並確認授權範圍。登入後再貼上 `https://open.spotify.com/playlist/…` 分享網址。

[Spotify 個人方案](https://developer.spotify.com/personal/documentation/web-api/concepts/access-tiers) 要求 App 擁有者具備 Premium。依 [播放清單項目 API](https://developer.spotify.com/personal/documentation/web-api/reference/get-playlists-items)，可讀取的內容取決於清單可見性及授權，Spotify 官方編輯清單會回傳 404。此 API 提供曲目資訊，沒有提供 MP3 檔案。
ACRCloud 金鑰放 `.env`（git 忽略；`config.py` 會自動讀），三個留空就只用 Shazam。

---

## shazam_pipeline.py

把 **未標記的長影片**（DJ mix、音樂合輯）丟進來，對音軌做 Shazam 聲紋辨識，命中的歌全部匯進**單一 Spotify 播放清單**。

### 快速開始（互動模式，推薦）

直接跑，照提示貼網址即可，**不用引號、不用跳脫**：

```bash
python3 shazam_pipeline.py
```
```
貼上 YouTube 播放清單或影片網址: https://www.youtube.com/watch?v=5NV6Rdv1a3I
Spotify 播放清單名稱（直接 Enter = 用影片標題）: 我的混音清單
```

只想先看辨識結果、不要寫 Spotify（不需登入）：

```bash
python3 shazam_pipeline.py --no-spotify
```

### 第一次寫入 Spotify

第一次要寫清單時會開瀏覽器要求 Spotify 登入授權，授權後 token 會存在 `.cache`，之後不再詢問。
帳號設定在 `.env`（Client ID / Secret / Redirect URI）。

### 進階：帶參數 / 多網址 / 跑整晚

可一次給**多個網址**（每個可以是單片或 playlist），互動模式則一行貼一個。網址含 `&` 時要用引號：

```bash
python3 shazam_pipeline.py "<url1>" "<url2>" "<url3>" "我的清單"
```

| 旗標 | 作用 |
|---|---|
| `--no-spotify` | 只辨識並寫 tracklist 檔，完全不碰 Spotify（不需登入） |
| `--refresh` | 忽略 `.shazam-cache` 既有 checkpoint，重新辨識 |

**整晚安全模式（預設行為）**：丟幾支 30–50 分鐘的長片跑一整晚很適合。設計成：
- **保守 pacing、序列不並行** —— 以不被限流/ban 為優先（速度慢沒關係）。
- **每找到一首就立刻**：先寫進 tracklist 檔，再加進 Spotify 清單 —— 中途中斷也有成果。
- **一定留下歌名**：先寫檔再碰 Spotify，就算 API 到頂/被 ban，tracklist 檔仍保有所有歌名（可手動找/加）。tracklist 檔**一律產生**，即時寫入：`./YYYY-MM-DD_<清單名>_tracklist.txt`。
- **被限流不會整批中止**：該片冷卻 90 秒後跳過、繼續下一支；連續 3 片都掛才停。
- **省 API**：辨識引擎只建一次（額度用完被停用的引擎不再被呼叫）；每片辨識完寫 checkpoint，重跑跳過已完成的。

建議搭配 `nohup python3 shazam_pipeline.py ... &` 或 tmux，關終端機也不會斷。先確保**已登入過一次 Spotify**（token 存 `.cache`，之後自動 refresh，整晚不會卡登入）。

### 運作方式

1. 解析 playlist/影片 → 每支先**免費抓 YouTube 自帶的音樂卡片**（YouTube 已認出的歌，0 辨識 API；battle/DJ 影片常有 8-10 首 Shazam 漏掉的歌，直接收）→ 再下載音軌（`yt-dlp`，暫存檔處理完即刪）。
2. **自適應掃描（不快轉，整段掃完）**：12 秒窗；沒命中前進 6 秒（重疊密掃，避免漏），命中前進 12 秒（不重疊，提速）。逐段送辨識引擎（預設 Shazam，可選加 ACRCloud），依「歌名+歌手」去重，並顯示即時進度條（百分比 / 已掃秒數 / 命中數 / 剩餘視窗 / ETA）。
3. **瀑布流**：Spotify 直接搜 → 沒中改用 YT Music / SoundCloud 拿乾淨歌名回頭再搜 Spotify。最終都落地到同一個 Spotify 清單；各平台有但 Spotify 沒有的只記進報告。

> 卡片與聲紋掃描**兩邊都會跑**（YouTube Content ID 偶爾會標錯，所以不跳過 Shazam）。每首歌會標**來源**（`YouTube卡片` / `Shazam` / `ACRCloud`）寫在 tracklist 與總結裡；兩邊對不一樣時，你可以自己看來源判斷哪首對。

### 注意

- `shazamio` 是逆向工程的非官方庫，會遇到限流/暫時封 IP。本管線內建退避重試；連續失敗會**優雅停止並保留進度**（每支影片辨識完即寫 `.shazam-cache/<video_id>.json`，重跑可接續）。
- 召回率 vs 速度由 `recognizer.py` 頂端的 `STEP_MISS` / `STEP_HIT` 控制：`STEP_MISS` 越小、沒命中的段落掃得越密（越不易漏，但越慢、越易被限流）；`STEP_HIT` 是命中後前進量。
- 找不到全部歌通常不是 bug：DJ mix 的混音/轉場，或該曲目不在 Shazam 資料庫，本來就辨識不出。
- YT Music 走 `ytmusicapi` 免授權搜尋；SoundCloud 官方 API 已關閉，client_id 於執行期從 web player 動態抓取（會隨改版失效，可在 `config.py` 關閉）。
- 僅供個人使用；逆向 Shazam 與下載音軌屬灰色地帶。

### 第二辨識引擎（可選：ACRCloud）

Shazam 對 DJ mix 的轉場/混音較弱。可加 **ACRCloud**（專為連續音訊設計）當第二引擎：
每個視窗 Shazam 沒命中時才打 ACRCloud（序列、不並行，降低被限流風險），結果跨引擎依歌名去重。

設定（去 [ACRCloud Console](https://console.acrcloud.com) 建 "Audio & Video Recognition" 專案拿金鑰）：

```bash
export ACRCLOUD_HOST=identify-xxx.acrcloud.com
export ACRCLOUD_ACCESS_KEY=xxxxxxxx
export ACRCLOUD_ACCESS_SECRET=xxxxxxxx
```

三個都設了才會啟用；沒設就只用 Shazam（行為不變）。金鑰走環境變數，不要 commit。

> **物理限制（換引擎也救不了）**：地下/未發行/bootleg 若不在任何商業資料庫，任何引擎都辨識不到；
> remix 是不同錄音，除非該 remix 本身被收錄，否則對不到原曲。
> 已知的有名 DJ mix，人工歌單庫（1001Tracklists、MixesDB）或 **TrackSniff**（網頁工具，無 API，手動貼網址）通常更有效。

### 架構（模組分工）

| 模組 | 職責 |
|---|---|
| `shazam_pipeline.py` | 主進入點，串接整條管線、互動/參數解析、輸出統計 |
| `audio_source.py` | yt-dlp 解析 playlist、下載單支音軌 |
| `slicer.py` | ffmpeg 把指定時間窗切成 16kHz mono wav |
| `recognizer.py` | 自適應掃描 + 多辨識引擎鏈（Shazam / ACRCloud）+ 容錯/pacing + checkpoint |
| `waterfall.py` | 跨平台搜尋（Spotify → YT Music → SoundCloud） |
| `spotify_client.py` | Spotify 搜尋/建立清單/去重/寫入（與 `yt-to-spotify.py` 共用） |
| `config.py` | 集中金鑰與設定 |

狀態機單元測試（不連網）：`python3 test_recognizer.py`

---

## yt-to-spotify.py

從 YouTube 影片或 Playlist 爬取「音樂」區塊的歌曲，可選擇建立 Spotify 播放清單。

```bash
# 只印歌單，不建 Spotify 播放清單
python yt-to-spotify.py "<yt_url>"

# 爬完後自動建立（或更新）Spotify 播放清單
python yt-to-spotify.py "<yt_url>" "播放清單名稱"
```

```bash
# 範例
python yt-to-spotify.py "https://www.youtube.com/watch?v=eSsYFGnZYAI"
python yt-to-spotify.py "https://www.youtube.com/playlist?list=PLxxx" "Weekender 2026"
```

**輸出：**
```
[1/26] 影片標題 ...

==================================================
歌曲列表（共 21 首）
==================================================
1. Extra, Extra!! - Paula Perry
2. It'z a Rap - Phat Kat
...

==================================================
各影片找到的歌曲
==================================================
影片標題
  - Extra, Extra!! - Paula Perry
```

**注意：**
- 第二個參數不給就只印歌單，不動 Spotify
- 有給名稱：若播放清單已存在則沿用，已有的歌不重複新增
- Spotify 搜尋兩輪：結構化查詢 → 純文字查詢，兩輪都做 title + artist 驗證
- 每支影片爬完後隨機等待 1.5–3 秒

---

## spotify-to-mp3.py

從 Spotify 播放清單讀取歌曲，搜尋 YouTube 下載為 MP3，並寫入封面、歌手、專輯等 ID3 Tags。

```bash
python spotify-to-mp3.py                                   # 互動模式，貼一個下一個（免引號）
python spotify-to-mp3.py "<spotify_playlist_url>"          # 直接給網址
python spotify-to-mp3.py "<spotify_playlist_url>" ./music  # 指定輸出資料夾
```

```bash
# 範例
python spotify-to-mp3.py "https://open.spotify.com/playlist/2b1UMpzBx73UmYn4D8Xcmv"
```

**輸出：**
```
=== 讀取 Spotify 播放清單 ===
播放清單: Weekender 2026
下載資料夾: ~/Music/2026-05-08
共 21 首歌

[1/21] Extra, Extra!! - Paula Perry
    [完成] ./2026-05-08/Extra, Extra!! - Paula Perry.mp3
[2/21] It'z a Rap - Phat Kat
    [找不到 YouTube 對應歌曲]
...

==================================================
完成：成功 18 | 已存在 0 | 失敗 3
  - 失敗: It'z a Rap - Phat Kat
```

**注意：**
- 不帶參數 → 互動模式（貼一個下一個，免引號）
- 下載資料夾預設為 `~/Music/YYYY-MM-DD`（使用者家目錄下的 Music，Linux / macOS 通用）（所有下載 script 共用同一個，不每次開新資料夾）；可用第二個參數指定別的資料夾
- 檔名格式：`歌名 - Artist.mp3`
- 搜尋優先 YouTube Music Topic 頻道，找不到才做一般搜尋，兩輪都要過 title + artist + 時長比對
- 前兩輪未命中時，再用 `"完整歌名" "主要歌手"` 搜尋並套用相同文字／時長驗證，避免 `In The Sun / Low Heat` 等常見詞被拆成不相關的結果。這一步不需要封面。
- 三輪文字配對皆未命中時，自動啟用封面補救（`music.py` 的 Spotify 分流也會使用）：
  - 讀取 Spotify 專輯封面與 YouTube 候選縮圖，不需人工截圖、不需付費圖片 API。
  - Spotify 圖片取自**清單中每首歌的 `track.album.images`**（單曲也是如此），絕不使用播放清單的封面。
  - 再做一輪歌名優先搜尋，合併候選並去重；歌手仍須符合、時長差不超過 5 秒。
  - 歌名允許小幅拼字差異（字元相似度至少 0.80）；remix/live 等版本標籤及曲名數字仍須一致。
  - 縮圖以中央正方形及幾種裁切比例去除留邊，比對色彩與空間結構，分數至少 90/100 才接受。
  - **90 分是圖片相似度指標，不是「90% 確定是同一首歌」**。同專輯可能共用封面，因此不會只憑圖片下載。
  - 多個候選達標且前兩名差距小於 2 分會跳過；缺圖、圖片讀取失敗、低細節純色圖也不會強行配對。
  - 這是保守的啟發式比對：大幅改圖、非置中的封面可能漏掉；同封面且歌名、時長都極近的不同歌曲仍可能誤判。
  - 首次更新請執行 `.venv/bin/python -m pip install -r requirements.txt` 安裝 Pillow，再用 `.venv/bin/python music.py` 啟動。
  - 終端會顯示各輪搜尋數量、候選被排除的原因、每個可讀縮圖的分數，以及成功配對的時長差。沒有合格候選會明確顯示「尚未比圖」，不再只顯示找不到歌曲。
- 已存在的 MP3 自動跳過，重跑安全
- 每首歌之間隨機等待 2–5 秒
- 第一次執行會開瀏覽器要求 Spotify 登入授權（token 存在 `.cache`）

---

## yt-to-mp3.py

兩種模式（scrape / download）。**不帶參數直接跑會進互動模式**：先問要哪個模式，再貼網址（免引號，貼一個跑一個）。

```bash
python yt-to-mp3.py            # 互動模式（先選模式再貼網址）
```

### scrape 模式

爬每支影片的音樂區塊，用 YouTube 直接提供的連結下載（最準確），找不到連結才做名稱搜尋。

```bash
python yt-to-mp3.py scrape "<yt_url>"
```

```bash
# 範例
python yt-to-mp3.py scrape "https://www.youtube.com/playlist?list=PLxxx"
python yt-to-mp3.py scrape "https://www.youtube.com/watch?v=xxx"
```

**輸出：**
```
[1/26] 影片標題
  [直接] Extra, Extra!! - Paula Perry
  [相似] Losing Out - Black Milk
[2/26] 影片標題
  [找不到] Some Track - Artist

==================================================
直接下載: 15 首
相似下載: 4 首
找不到:   2 首
  - Some Track - Artist
```

| 標記 | 意思 |
|---|---|
| `[直接]` | YouTube 音樂區塊提供的直接連結，100% 正確 |
| `[相似]` | 名稱搜尋找到，有比對 title + artist，但不保證 100% |
| `[找不到]` | 兩種方式都失敗 |

### download 模式

直接把 YouTube Playlist 或單一影片下載成 MP3，不做任何爬蟲。

```bash
python yt-to-mp3.py download "<yt_url>"
```

```bash
# 範例（Playlist）
python yt-to-mp3.py download "https://www.youtube.com/playlist?list=PLxxx"

# 範例（單一影片）
python yt-to-mp3.py download "https://www.youtube.com/watch?v=xxx"

# 範例（watch?v=...&list=... 格式會自動轉成 playlist）
python yt-to-mp3.py download "https://www.youtube.com/watch?v=xxx&list=PLxxx"
```

**輸出：**
```
下載資料夾: ~/Music/2026-05-08

[1/20] 影片標題
  影片標題  87%
  [完成] 影片標題
[2/20] 影片標題
  [已存在，跳過]
...

==================================================
完成：成功 18 | 已存在 2 | 失敗 0
```

**注意（scrape / download 共用）：**
- 不帶參數 → 互動模式（先選模式，再貼一個跑一個）
- 下載資料夾預設為 `~/Music/YYYY-MM-DD`（使用者家目錄下的 Music，Linux / macOS 通用）（所有下載 script 共用同一個，不每次開新資料夾）
- 已存在的 MP3 自動跳過，重跑安全
- 封面（YouTube thumbnail）自動嵌入 MP3，並寫入 artist / album / title 等 metadata
- 音質：`bestaudio/best` + MP3 VBR 最高品質
- 每支影片之間隨機等待 1.5–4 秒

---

## bandcamp-to-mp3.py

快速下載 MP3，支援 **Bandcamp** 與 **YouTube 單曲**，自動嵌入封面與 ID3 metadata。
- 只有直接貼上 Bandcamp 專輯連結（`https://藝人.bandcamp.com/album/專輯網址`）時，才會建立 `~/Music/YYYY-MM-DD/專輯名稱/`，將整張專輯的歌曲存入其中；資料夾使用網站提供的專輯名稱，無法用於檔名的字元會替換成底線。
- 單曲（`/track/...`）即使屬於某張專輯，仍直接存到日期資料夾；藝術家頁面與 YouTube 單曲也維持原本的儲存方式。
- Bandcamp 部分只下載平台允許播放的內容（免費下載 / 可串流預覽），不繞過付費機制
- YouTube 不支援 playlist（要下整個 playlist 請用 `yt-to-mp3.py`）

### 三種用法

```bash
# 1. 互動模式（最方便）：貼一個下載一個，空白 Enter 或 Ctrl+C 結束
python3 bandcamp-to-mp3.py
>>> https://artist.bandcamp.com/album/xxx
>>> https://www.youtube.com/watch?v=yyy
>>> [Enter]

# 2. 一次給多個 URL
python3 bandcamp-to-mp3.py "url1" "url2" "url3"

# 3. 單個 URL
python3 bandcamp-to-mp3.py "https://www.youtube.com/watch?v=xxx"
```

支援的 URL 類型：
- Bandcamp 單曲：`https://artist.bandcamp.com/track/song-name`
- Bandcamp 專輯：`https://artist.bandcamp.com/album/album-name`
- Bandcamp 藝術家頁面：`https://artist.bandcamp.com/music`
- YouTube 單一影片：`https://www.youtube.com/watch?v=xxx`

### 推薦：設 alias 更方便

在 `~/.bashrc` 加一行：

```bash
alias bc='cd ~/Desktop/vscode/github/yt-spotify-tool && python3 bandcamp-to-mp3.py'
```

之後輸入 `bc` 就直接進互動模式。

**注意：**
- 下載資料夾預設為 `~/Music/YYYY-MM-DD`（使用者家目錄下的 Music，Linux / macOS 通用）（所有下載 script 共用同一個，不每次開新資料夾）
- 檔名格式：`歌名 - Artist.mp3`
- 已存在的 MP3 自動跳過
- YouTube 帶 `list=` 或 `/playlist` 的 URL 會被擋下，要求改用 `yt-to-mp3.py`
- 每首歌之間隨機等待 1.5–4 秒

下載時不自動寫入 genre（曲風）；網站提供的曲風標籤不會帶入音檔，歌名、歌手、專輯與封面照常保留。

### Shazam 逐段逾時、掃描變慢

辨識依賴固定為 `shazamio==0.8.1`、`shazamio-core==1.1.2`。2026-11-01 同一段音訊的對照測試中，0.9.0 兩次皆超過 20 秒逾時，0.8.1 兩次皆在一秒內命中；這是本機測試結果，不保證所有音訊或網路狀況皆如此。

若已在執行掃描，先按 `Ctrl+C` 停止，再執行 `make install`、`make run`。已啟動的 Python 程序不會自動切換套件版本。`make install` 只主動升級 YouTube 下載依賴，其餘依照版本需求安裝，避免連帶升級辨識引擎。

### 長 mixtape 只下載前一小時

執行 `music`、貼上影片連結後選 **5：只下載前一小時 MP3**。透過 yt-dlp 的時間範圍下載與 ffmpeg 取得 00:00–01:00:00 的音訊，再轉 MP3；不足一小時的影片下載到結尾。檔案仍放在 `~/Music/YYYY-MM-DD/`，檔名加上 `[前一小時]`，與完整版分開。播放清單會對每支影片套用這個範圍。

也可執行 `.venv/bin/python yt-to-mp3.py download '<影片網址>' --first-hour`。這能縮短下載與轉檔工作，但不能保證排除 HTTP 403、登入或來源限制。

### YouTube 403／Shazam 尚未開始辨識

Shazam 需要先取得影片音訊，再切片辨識；「下載失敗，跳過」表示尚未進入聲紋辨識。
本專案使用 `yt-dlp[default]` 的 JavaScript challenge solver 與 Deno，並自動尋找目前 Python 環境中的 Deno，不需要先 activate。

更新或建立環境後重試：

```bash
make install                 # 預設使用 python3.12；可用 PYTHON=/path/to/python 指定
make run                     # 貼 DJ mix 網址後選 2
```

若只要歌名清單、不建立 Spotify 播放清單：

```bash
.venv/bin/python shazam_pipeline.py "YouTube 網址" --no-spotify
```

請使用專案的 `.venv/bin/python` 或 `make run`；直接使用其他 Python 可能仍會載入舊版 yt-dlp。
更新依賴可修復部分 YouTube 403 問題，但登入限制、影片可用性等原因仍需依實際錯誤診斷。
