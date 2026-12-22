<div align="center">

# NTU COOL Get Class Material

**一行指令，將 NTU COOL 教材存到本機、Google 雲端硬碟，或同時保留兩份**

Download NTU COOL course files, announcements, pages, and videos to your computer, Google Drive, or both.

[![PyPI](https://img.shields.io/pypi/v/get-class-material?color=blue)](https://pypi.org/project/get-class-material/)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue)](https://www.python.org/downloads/)
[![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS-lightgrey)](#快速開始)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

📄 講義附件 · 📢 公告 · 📝 課程頁面 · 🎬 上課影片 · 🤖 Gemini Notebook 匯入

</div>

---

## 1.2.4 更新重點

- **Chromium 被 Windows 封鎖時改用 Chrome 或 Edge**　「應用程式控制原則」擋下 `chrome.dll`（0x11C7）時，登入會自動改用已安裝的 Google Chrome 或 Microsoft Edge。首次切換需重新登入。
- **讓 AI 助理下載教材**　新增選用的 MCP 伺服器，可從 Claude Code 或 Claude Desktop 列出課程並下載，見[設定方式](#讓-ai-助理下載mcp)。

已安裝舊版的使用者可執行 `get-class-material`，看到更新提示時按 Enter。升級會保留原本的儲存設定。

## 目錄

- [快速開始](#快速開始)
- [下載結果](#下載結果)
- [常用指令](#常用指令)
- [儲存位置與雙向同步](#儲存位置與雙向同步)
- [讓 AI 助理下載（MCP）](#讓-ai-助理下載mcp)
- [疑難排解](#疑難排解)
- [授權、隱私與使用規範](#授權隱私與使用規範)

## 快速開始

> **事前準備**：先安裝 [Python 3.11 以上](https://www.python.org/downloads/)。Windows 安裝時若有 **Add Python to PATH** 選項，請勾選，裝完再開新的 PowerShell。macOS 可使用 [python.org 的安裝程式](https://www.python.org/downloads/macos/)。

**Windows（PowerShell）**

```powershell
python -m pip install get-class-material
get-class-material
```

1.2.1 起，Windows 的指令改由 Python 直接啟動，不再產生 `get-class-material.exe`，開啟「智慧型應用程式控制」的電腦也能執行。

**macOS（終端機）**

```bash
python3 -m pip install get-class-material
get-class-material
```

## 下載結果

教材優先使用「文件（Documents）」下的 `gcm_material`。舊版建立的 `ntu-cool-gcm_material` 會照原位置繼續使用：先找 Documents，再找目前目錄。也可以用 `--out` 指定位置。每門課會建立「課程名稱（課程 ID）」資料夾，單元名稱有週次時會依週次整理。

老師把原本只在 COOL「檔案」裡的教材加入週次後，下次下載會按 Canvas 檔案 ID 對應，採用週次內的標題及原始副檔名。版本與內容核對相符時會直接沿用本機檔案。週次檔案就緒後，舊的受管理副本會收在課程的 `.previous-course-files`，Gemini Notebook 掃描時會略過這個備份目錄。

```text
gcm_material/
└── 課程名稱 (57544)/
    ├── course_overview.md        ← 課程索引，從這裡開始
    ├── announcements/
    │   └── announcements.md
    ├── files/                      ← 只出現在 Canvas「檔案」區的教材
    ├── week1/
    │   ├── 講義.pdf
    │   ├── 課程頁面.md
    │   ├── 上課錄影.mp4
    │   └── attachments/
    └── week2/ …
```

| 內容 | 存檔方式 |
| --- | --- |
| 講義與附件 | 保留原始檔案格式 |
| 課程頁面與公告 | 頁面存成 Markdown，公告集中在 `announcements/announcements.md` |
| YouTube 與 NTU COOL 上課錄影 | 下載成功的影片存為 `.mp4` |
| 課程索引 | 從 `course_overview.md` 查看單元和檔案位置 |

> **提示**：可隨時重跑。補抓教材或下載中斷時，重新執行 `get-class-material` 並選同一門課。程式會重用已完成的檔案，並在伺服器支援時續傳中斷的檔案。

新版首次重跑時會重新下載舊清單中的 Canvas 檔案，因為舊紀錄可能只比對過檔案大小。下載成功後，後續重跑會沿用新的下載紀錄。

啟用 Gemini Notebook 匯入時，MP4 會用 `ffmpeg` 和 `ffprobe` 抽出聲音，只上傳 `.m4a` 聲音檔；Gemini Notebook 對影片本來就只保留語音逐字稿，所以內容不變，上傳快很多。原始 MP4 會保留，聲音檔只放在暫存資料夾，上傳後刪除。已經上傳過的影片不會重傳。聲音檔仍超過 200 MB（約 3.5 小時以上）時，才會把影片分成 `part 1`、`part 2` 等可獨立播放的檔案，每段最多 200 MB，各占一個來源名額。

匯入時預設只顯示略過的檔案總數。加上 `--show-skipped` 可查看每種原因和對應的檔案，也能搭配 `--dry-run` 預覽。

預覽只列出候選檔案，不下載教材、不轉檔、不連線到 Notebook。雲端課程仍需讀取 Drive 的檔案清單。選定筆記本後才會轉換 Excel／CSV、處理影片並比對重複內容，因此最後的來源數可能不同。只下載課程時會保留原始試算表，不會自動產生 Markdown。

`--verify-only` 只核對現有紀錄與 Notebook 來源，不會上傳檔案或建立雲端資料夾。用雲端課程 ID 核對時，工具會把匯入紀錄和影片分段紀錄讀到獨立暫存目錄，結束後清除。指定本機課程資料夾時，則只使用本機紀錄。

更新 Gemini Notebook 公告時，需要先有一個空位上傳新版。新版就緒後，工具才會依匯入紀錄的來源 ID 移除舊版。舊版工具留下的無 ID 紀錄會保留原來源，`--verify-only` 會把它列為無法核對。

## 常用指令

從 1.2.2 起，每次執行 `get-class-material` 都會在檢查相依套件和登入前先向 PyPI 查詢新版。一般安裝看到更新提示時按 Enter，程式會安裝新版、確認版本，再用原本的參數重新啟動。輸入 `n` 可略過，非互動模式不會自動安裝主程式。

連不上 PyPI 時會參考上次成功查詢的結果。若啟動或下載失敗，程式會再查一次，同一次執行不會重複詢問相同版本。查詢 `--help` 或 `--version` 時不會檢查更新。

| 要做什麼 | 指令 |
| --- | --- |
| 只下載附件、頁面與公告 | `get-class-material --skip-youtube --skip-cool-videos` |
| 指定下載位置 | `get-class-material --out "我的課程"` |
| 依課程 ID 下載（網址中 `courses/` 後的數字） | `ntu-cool-materials download-course --course-id 57544` |
| 重新登入 NTU COOL | `get-class-material --refresh-session` |
| 檢查環境 | `ntu-cool-materials doctor` |
| 查看選項與版本 | `get-class-material --help`、`get-class-material --version` |
| 更新工具 | Windows 用 `python -m pip install --upgrade get-class-material`，macOS 用 `python3 -m pip install --upgrade get-class-material` |

## 儲存位置與雙向同步

第一次互動執行 `get-class-material` 時，請選擇教材的儲存位置。

| 選項 | 說明 |
| --- | --- |
| 這台電腦 `local` | 只存到本機教材資料夾，不同步至 Drive |
| Google 雲端硬碟 `drive` | 存在「我的雲端硬碟/gcm_material」。下載時先暫存在本機，結束時只清除已核對大小及 SHA-256 且未再修改的副本，保留未完成的下載 |
| 兩邊都存 `both` | 本機一份，雲端硬碟一份 |

選擇「兩邊都存」後，每次下載所選課程時，工具先從 Drive 補回本機缺少的教材，再向 NTU COOL 檢查更新，最後將本機新增或較新的檔案同步到 Drive。這只會處理本次選取的課程，不會在背景同步整個資料庫。兩邊同名教材若內容不同且修改時間在同一秒，會保留兩份並提示衝突。從 Drive 下載時會先核對檔案大小與校驗碼，再將檔案放到目的地。

設定儲存位置時，若拒絕搬移舊教材，工具會在本機記下目前資料夾的檔案資訊，後續同步會略過未變動的舊檔。新增或變更的檔案仍會同步。若要補傳整個資料庫，重新執行 `ntu-cool-materials storage both` 並同意搬移。單獨匯入 Notebook 時只會同步有變動的匯入和影片分段紀錄。

存在雲端硬碟時，換一台電腦也能接著下載和匯入 Gemini Notebook，已經下載或匯入過的檔案不會重做。匯入時 PDF 直接用雲端硬碟連結加入，老師更新 PDF 後會在 Gemini Notebook 原地更新；影片等其他檔案只在需要上傳時才從雲端硬碟抓下來。

| 要做什麼 | 指令 |
| --- | --- |
| 查看目前的存放位置 | `ntu-cool-materials storage` |
| 改成只存本機 | `ntu-cool-materials storage local` |
| 改成兩邊都存 | `ntu-cool-materials storage both` |
| 改成雲端硬碟（會問要不要上傳本機現有的課程） | `ntu-cool-materials storage drive` |
| 這次改用別的位置 | 加上 `--storage local`、`--storage drive` 或 `--storage both` |

使用雲端硬碟要先安裝：Windows 用 `python -m pip install "get-class-material[drive]"`，macOS 改用 `python3`。雲端硬碟和 Gemini Notebook 共用同一次 Google 登入：第一次使用時登入一次 Google，再按一次「允許」就好，之後都不用再登入。工具只要求 `drive.file` 權限，只看得到自己建立的檔案。詳見[隱私權政策](https://jabir95tsai.github.io/get-class-material/privacy.html)。兩邊登入的帳號不同時會提醒，PDF 改用上傳。

同步時不會把一邊的刪除操作套用到另一邊，因此手動刪除的教材下次可能會再次出現。請勿同時在兩台電腦處理同一門課。

<details>
<summary>其他指令與相容性</summary>

- `--skip-pdfs` 跳過單元檔案和「檔案」區補抓。頁面及公告連同各自的附件，可分別用 `--skip-pages` 和 `--skip-announcements` 跳過。
- 加上 `--lang en` 使用英文介面，或加上 `--keep-terminal` 在結束時保留終端機。
- 舊指令 `ntu-cool-gcm` 仍可使用。
- 列出可見課程可執行 `ntu-cool-materials courses --refresh-session`。單獨下載並顯示公告可執行 `ntu-cool-materials announcements --course-id 57544 --refresh-session --print`。
- 使用自訂 Canvas 網址時，先用 `ntu-cool-session --base-url https://你的Canvas網域 --headers-file 路徑` 匯出該網域專用的登入檔，再用同一個網址與登入檔執行下載。

</details>

## 讓 AI 助理下載（MCP）

接上 Claude Code 或 Claude Desktop 後，可以直接說「列出我的課程」或「下載演算法和線性代數的教材」。伺服器在你的電腦上執行，網頁版與手機版無法使用。

先安裝選用套件（macOS 改用 `python3`），並登入一次：

```powershell
python -m pip install --upgrade "get-class-material[mcp]"
ntu-cool-materials courses --refresh-session
```

**Claude Code**

```powershell
claude mcp add --scope user ntu-cool -- ntu-cool-materials mcp
```

**Claude Desktop**　在設定檔 `claude_desktop_config.json` 加入以下內容，再重新啟動。找不到 `python` 時，`command` 請改填 Python 的完整路徑。

```json
{
  "mcpServers": {
    "ntu-cool": { "command": "python", "args": ["-P", "-m", "ntu_cool_materials", "mcp"] }
  }
}
```

| 工具 | 用途 |
| --- | --- |
| `list_courses` | 列出進行中的課程與課程 ID |
| `download_courses` | 在背景依序下載一門或多門課。預設略過影片，要求時才會下載 |
| `download_status` | 查詢每門課的進度、存放位置與失敗項目 |

- 教材存到你原本設定的位置，選 `drive` 或 `both` 時也會同步到雲端硬碟。
- 多門課會依序下載，一門失敗不影響其他課。整批結束後才能再開始下一批，同時開著多個 AI 程式時也一樣。
- 關閉 AI 程式會中斷下載，重新下載相同課程即可接續。
- 登入過期時，請自己在終端機執行上面的登入指令。帳號密碼不會經過 AI，但課程名稱與下載紀錄會傳給你使用的 AI 服務。

## 疑難排解

| 遇到的狀況 | 處理方式 |
| --- | --- |
| Drive 有教材，但本機資料夾是空的 | 用 `ntu-cool-materials storage` 查看設定。若顯示 `drive`，請執行 `ntu-cool-materials storage both`，再執行 `get-class-material` 並選取該課程。 |
| 同時間的檔案內容不同 | 先備份兩份檔案，確認要保留的版本後重新儲存，再同步該課程。 |
| 找不到 `python` 或版本太舊 | 安裝 Python 3.11 以上並重開終端機。macOS 用 `python3 --version` 確認。 |
| 已安裝套件，但找不到 `get-class-material` | Windows 可用 `python -m ntu_cool_materials pick` 啟動，macOS 請改用 `python3`。 |
| NTU COOL 登入已過期 | 執行 `get-class-material --refresh-session`，在瀏覽器完成登入。 |
| Windows 重新登入時顯示 `spawn UNKNOWN` | Chromium 無法啟動時，工具會依序嘗試 Google Chrome 和 Microsoft Edge。各瀏覽器使用獨立的登入資料夾，首次切換時請重新登入。若三者都失敗，請確認 Chrome 或 Edge 已安裝且可執行，再執行 `get-class-material --refresh-session`。 |
| 缺少 Chromium、FFmpeg 或 Node.js | 執行 `ntu-cool-materials doctor --fix`。若指令找不到，可改用 `python -m ntu_cool_materials doctor --fix`（macOS 用 `python3`）。 |
| Windows 顯示「應用程式控制原則已封鎖此檔案」（WinError 4551） | 若被封鎖的是 `get-class-material.exe`，表示還在用 1.2.1 之前的版本：先執行 `python -m pip install --upgrade get-class-material`，再重新執行 `get-class-material`；仍無法啟動時改用 `python -m ntu_cool_materials pick`。若被封鎖的是 Chromium（包括 `chrome.dll`，錯誤碼 `0x11C7`），請更新到 1.2.4 以上，工具會自動改用 Google Chrome 或 Microsoft Edge；兩者都沒有時，請安裝 [Google Chrome](https://www.google.com/chrome/)。 |
| Windows 找不到 `winget` | 從 Microsoft Store 安裝 **App Installer**，或手動安裝 [FFmpeg](https://www.gyan.dev/ffmpeg/builds/) 和 [Node.js](https://nodejs.org/)。裝完請重開 PowerShell。 |
| 雲端硬碟授權時 Google 說「目前無法登入帳戶」 | 工具會自動改在你平常用的瀏覽器打開授權頁，在那裡登入並按「允許」。沒有自動打開時，重新執行同一個指令。 |
| 雲端硬碟功能顯示「尚未安裝」 | Windows 執行 `python -m pip install --upgrade "get-class-material[drive]"`，macOS 改用 `python3`。 |
| macOS 出現 `CERTIFICATE_VERIFY_FAILED` | 若使用 python.org 的 Python，在「應用程式 → Python 3.x」執行 `Install Certificates.command`。 |

<details>
<summary>YouTube 影片下載失敗</summary>

公開與不公開（unlisted）影片會先嘗試直接下載。若工具詢問是否使用已登入的瀏覽器帳號重試，請先確認該帳號能播放影片。

- **Chrome／Edge**：輸入 `y` 前，先完全結束瀏覽器與背景程序，讓工具能讀取登入 cookie。
- **Safari**：可在「系統設定 → 隱私權與安全性 → 完整磁碟取用權限」授權使用的終端機。
- **缺少影音工具**：先跑 `doctor --fix`。macOS 若已安裝 Homebrew，也可執行 `brew install ffmpeg node`。
- 受 DRM 保護的影片無法透過本工具下載。

</details>

<details>
<summary>給開發者（原始碼安裝與測試）</summary>

```powershell
git clone https://github.com/jabir95tsai/get_class_material.git
cd get_class_material
python -m pip install -e .
python -m playwright install chromium
python -m unittest discover -s tests
```

macOS 請用 `python3`。開發筆記見 [CLAUDE.md](CLAUDE.md)。

</details>

## 授權、隱私與使用規範

> **注意：下載的教材僅限個人學習使用，請勿公開散布。** 詳細條款如下。

1. **軟體開源授權（MIT License）**
   - 本專案原始碼依 [MIT License](LICENSE) 授權釋出（Copyright (c) 2026 jabir）。
   - 任何人均得免費使用、複製、修改、合併、發布或散佈本軟體，惟須於軟體複本中保留原著作權聲明與授權條文；本軟體依「現況（AS IS）」提供，不附帶任何明示或默示擔保，開發者不對使用本工具所生之任何直接或間接損害負擔保或賠償責任。
2. **第三方套件與外部元件授權**
   - 本工具相依或使用之第三方軟體包括 `requests`、`playwright`、`yt-dlp`（選用功能另含 `notebooklm-py`、`markitdown`），以及使用者端安裝之 Chromium、FFmpeg 與 Node.js；各元件均依其原專案授權條款規範。
3. **課程教材著作權與使用範圍**
   - 本工具僅以使用者本人登入之合法權限存取課程資料，不繞過任何身分驗證、權限控管或 DRM 保護。
   - 下載所得之講義、投影片、頁面文字與影音內容，其著作權仍歸原授課教師、學校或原權利人所有。**僅限修課學生個人學習與複習使用**，禁止公開轉載、上傳網路、商業利用或散布予未經授權之第三方。
   - 若啟用選用之 Gemini Notebook 匯入功能（透過非官方個人版介面運作），請確認僅上傳你有權傳輸至第三方服務之教材，並自行遵守學校規定與 Google 服務條款。
4. **帳號安全與本機憑證隱私**
   - Windows 使用者可執行 `ntu-cool-session --remember-login` 設定或更新自己的臺大帳密。工具會建立個人資料夾 `~/.ntu-cool-gcm/credentials/`，以 Windows 使用者層級 DPAPI 加密保存。需要重新登入時，工具會在臺大官方 ADFS 頁面嘗試送出一次。執行 `ntu-cool-session --forget-login` 可刪除儲存的帳密；既有登入工作階段仍有效。未啟用者照常手動登入。
   - 登入後之工作階段憑證與 cookie 僅存於本機 `~/.ntu-cool-gcm/.secrets/`（若目前目錄已有 `.secrets/` 則沿用），不會傳送至開發者或任何第三方伺服器。該資料夾等同於你的登入狀態，**切勿上傳至 GitHub、雲端硬碟或分享給他人**。
