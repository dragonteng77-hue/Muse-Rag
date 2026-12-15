# AI 教學助手（Streamlit，RAG 版 · 多供應商）

上傳 PDF/Word/Excel/PPT/CSV/文字/程式碼/圖片，用 RAG 檢索文件內容回答；可說重點、整理教學大綱、出測驗題；有語音朗讀與引用來源。

供應商全部免費、免信用卡，客戶自帶 API Key（BYOK）：
- **Groq（預設）**：文字 openai/gpt-oss-20b，讀圖 qwen/qwen3.8-27b。Key 在 https://console.groq.com/keys 申請。
- **Gemini**：Google AI Studio 免費層，文字/讀圖皆為 gemini-3-flash（走 Gemini 原生 API，不是 OpenAI 相容端點）。Key 在 https://aistudio.google.com/app/apikey 申請；新版 Key 以 `AQ.` 開頭（約 53 字），舊版以 `AIza` 開頭（39 字），兩種都接受。免費層內容可能被用來改善 Google 產品，敏感文件請改用其他供應商。
- **OpenRouter**：免費 `:free` 模型，文字用 openrouter/free 路由，讀圖用 nvidia/nemotron-3.5-super-vl:free。Key 在 https://openrouter.ai/keys 申請，每天 50 次免費請求。

- 開發者的 API Key 不預填、不進瀏覽器、不需要設定 Secrets。
- 客戶的 Key 只存在本次 session 記憶體（可切換供應商，每家 Key 分開保存於 session），不寫入檔案、資料庫或 log；閒置 30 分鐘自動清除。
- 不含 OCR：掃描型 PDF 只能由視覺模型讀前幾頁。不含 Excel 匯總。Ollama 僅本機版可用，雲端版未提供。

## 本機執行
```
pip install -r requirements.txt
streamlit run app.py
```
打開後選供應商、貼上你自己的 Key，按「連線」。

## 部署到 Streamlit Community Cloud
1. 把本資料夾所有檔案放進 GitHub repo（`app.py`、`chat_core.py`、`requirements.txt`、`.streamlit/config.toml`）。
2. 到 share.streamlit.io → New app → 選這個 repo，Main file path 填 `app.py`。
3. **Secrets 不用填任何東西**。
4. Deploy。客戶打開網址後選供應商、填自己申請的 Key 即可使用。

## 使用
- 左側「資料」區上傳的檔案會保留在本次 session，可勾選啟用/停用、可刪除、可預覽；也可以直接在對話框附檔。
- 圖片會自動切換到該供應商的讀圖模型；檔案很長時只帶入最相關的部分，回答下方可展開「引用來源」。
- 主畫面有教學預設提問：說說重點、整理教學大綱、出 5 題測驗、白話逐段解說。
