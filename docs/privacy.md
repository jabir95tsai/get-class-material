---
title: 隱私權政策 / Privacy policy
---

# 隱私權政策 / Privacy policy

get-class-material 是在你自己電腦上執行的開源工具，沒有開發者的伺服器。
get-class-material is an open-source tool that runs on your own computer. The developer runs no server.

## Google 雲端硬碟 / Google Drive

- 工具只要求 `drive.file` 權限：只能讀寫工具自己在你的雲端硬碟建立的檔案（「我的雲端硬碟/gcm_material」），看不到你其他的檔案。
  The tool asks only for the `drive.file` scope: it can read and write only the files it created in your Drive (My Drive/gcm_material), never your other files.
- 用途只有一個：把你下載的課程教材和下載紀錄存到你自己的雲端硬碟，並在你匯入 Gemini Notebook 時使用這些檔案。
  It is used for one purpose: keeping the course materials you download, and their download records, in your own Drive, and using those files when you import them into Gemini Notebook.
- 檔案只在你的電腦和你的 Google 帳號之間傳送，不會傳給開發者或其他第三方。
  Files move only between your computer and your Google account; nothing is sent to the developer or any other third party.
- 授權憑證只存在你電腦的 `~/.ntu-cool-gcm/.secrets/`。你可以在 <https://myaccount.google.com/permissions> 隨時撤銷授權，並刪除該資料夾。
  The sign-in token is stored only on your computer in `~/.ntu-cool-gcm/.secrets/`. You can revoke access at any time at <https://myaccount.google.com/permissions> and delete that folder.

The use of information received from Google APIs adheres to the [Google API Services User Data Policy](https://developers.google.com/terms/api-services-user-data-policy), including the Limited Use requirements.

## NTU COOL 與 Gemini Notebook / NTU COOL and Gemini Notebook

登入工作階段與 cookie 只存在你的電腦，不會傳給開發者。匯入 Gemini Notebook 時，教材會上傳到你自己的 Google 帳號。
Sign-in sessions and cookies stay on your computer and are never sent to the developer. Gemini Notebook imports upload materials to your own Google account.

選用的 MCP 功能會把課程名稱、課程 ID 和下載紀錄（含存放路徑與失敗的檔名）交給你自己接上的 AI 程式，不會提供密碼或 cookie。
The optional MCP feature gives the AI client you connect your course names, course IDs and download log (including the folder path and failed file names), never your password or cookies.

## 聯絡 / Contact

問題請到 <https://github.com/jabir95tsai/get-class-material/issues> 回報。
Report questions at <https://github.com/jabir95tsai/get-class-material/issues>.
