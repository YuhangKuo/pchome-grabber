# PChome 搶購程式

半自動 PChome 搶購程式（Python + Playwright），支援 Windows 與 Mac。開賣時間自動開啟商品頁、點擊購買、進入結帳並送出訂單；遇到驗證碼或付款確認時響提示音暫停，等人工處理。程式不保存帳號、密碼或卡號，登入由使用者自己在瀏覽器完成。

目前設定：Pokémon Store 精靈球造型鑰匙收納架（DGCQ39-A900KS4LJ），2026-12-25 16:00 開賣，買 1 件，付款優先悠遊付（送出後手機掃 QR Code 才扣款），監控補貨至 16:30。

## 下載與使用

1. 下載 zip：[pchome-grabber-main.zip](https://github.com/YuhangKuo/pchome-grabber/archive/refs/heads/main.zip)，解壓縮（不要在 zip 預覽裡點檔案）。
2. 先安裝 Python 3.10 以上（Windows 安裝時勾選「Add python.exe to PATH」）。
3. Windows 雙擊 `START.bat`；Mac 雙擊 `START.command`（第一次會自動安裝套件；若被 Gatekeeper 擋下，右鍵選「打開」）。
4. 中文選單輸入數字操作：`7` 登入檢查 → `2` 定時演練（不下單）→ `3` 商品檢查 → 開賣當天 `9` 正式搶購。

完整說明見 [SOP.md](SOP.md)，Mac 細節見 [README-MAC.md](README-MAC.md)，網頁版說明：https://yuhangkuo.github.io/pchome-grabber/

## 注意

- 訂單送出後不要重跑程式，避免重複下單；先查訂單狀態。
- 待命期間不要讓電腦休眠，瀏覽器與終端機視窗保持開啟，人坐在電腦前處理 QR Code 與驗證碼。
- 本程式僅供個人使用，請遵守 PChome 服務條款。
