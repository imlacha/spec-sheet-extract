# 📋 Datasheet Extractor (Industrial Grade)
> 元件規格自動抽取服務。上傳 Datasheet PDF → Marker 轉換 → 視覺定位 → 雙代理 LLM 自我校準輸出。

![Version](https://img.shields.io/badge/版本-V7_Ultra-blue) ![Accuracy](https://img.shields.io/badge/準確率-97%25-brightgreen) ![Model](https://img.shields.io/badge/模型-GPT--4.1--mini-orange) ![License](https://img.shields.io/badge/授權-MIT-lightgrey)

## 專案結構

本專案在該版本已完全實現模組化與高內聚解耦重構，目錄結構如下：
```
0508_datasheet/
├── 📂 src/                          # 模組化程式碼目錄
│   ├── __init__.py
│   ├── config.py                    # 環境變數與金鑰安全載入管理
│   ├── models.py                    # 基於 Pydantic V2 的強型別規格數據與審查模型
│   ├── core.py                      # 核心 Pipeline：包含 Marker 線程鎖、多模態截圖、雙代理校準
│   ├── ui.py                        # Gradio Blocks 多功能比對數據看板介面配置
│   ├── main.py                      # FastAPI + Uvicorn 伺服器掛載 Gradio 入口點
│   ├── extract_v7_ultra.py          # 獨立命令列執行入口 (CLI)
│   ├── technical_report.md          # 工業級電子零件規格書高精度自動抽取系統技術報告
│   └── .env                         # Azure OpenAI 金鑰與部署參數配置檔（不進 git）
│
├── 📂 資料集/                       # 原始測試資料夾
│   ├── *.pdf                        # 10 份核心測試規格書
│   └── specboook.xlsx               # 工程標籤 (Ground Truth) Excel
│
├── 📂 marker_results/               # 本地預渲染的 OCR 快取目錄 (加速並發與 CLI 執行)
│   └── */                           # 各 PDF 對應的 Markdown 與 TOC 結構
│
├── validate_v7_ultra.py             # 嚴格的物理公差自動化比對驗證腳本
├── requirements.txt                 # 生產環境依賴清單
├── readme.md                        # 本說明文件 (本檔)
└── main.py                          # [遺留檔] V6 及以前版本的單一入口點 (僅供對照參考)
```


## 🚀 核心亮點

> **📊 驗證結果：目前於 10 份核心測試規格書（共 100 個欄位）達到 97% 的高精度提取準確率。**

- **雙代理自我校正管線 (Dual-Agent Self-Correction)**：Extraction Agent 負責初始提取，QA Critic Agent 進行交叉審查並輸出結構化 `corrections`，最多 3 次迭代閉環，大幅消除 LLM 的隨機性錯誤。
- **泛化幾何推理**：徹底摒棄硬編碼封裝字典。系統自動在 PDF 中定位 Land Pattern 與 Package Outline，透過 Lead Axis / Body Axis 物理推理宣告零件邊界，適用於任意封裝類型。
- **⚡ OCR 快取引擎**：優先命中 `marker_results/` 本地預渲染快取，完全跳過重型 PyTorch 模型載入，啟動 RAM 佔用 < 100MB，徹底解決 OOM 斷線問題。
- **ThreadPoolExecutor 安全並發**：批次處理上限 4 個 Worker 並行，Marker 重型模型以 `_marker_lock` 執行緒鎖序列化，Azure OpenAI 呼叫完全並行化，兼顧速度與穩定性。
- **三表連動後處理**：將 LLM 輸出的巢狀 JSON 自動映射到「基礎溫度」、「機械外型尺寸」、「電氣參數」三張 Dataframe 動態看板，支援工程師秒級視覺核對。

## 🛠️ 環境配置
建議使用 Anaconda 建立環境以確保相容性與隔離性：

```bash
# 建立並進入環境
conda create -n azure-openai python=3.10
conda activate azure-openai

# 安裝核心依賴
pip install fastapi uvicorn gradio httpx python-dotenv \
            openai pydantic pymupdf marker-pdf
```

### 環境變數設定 (.env)
在專案根目錄建立 `.env` 檔案並填入以下內容：
```ini
AZURE_OPENAI_API_KEY="您的 API 金鑰"
AZURE_OPENAI_ENDPOINT="您的 Endpoint URL"
AZURE_OPENAI_API_VERSION="2025-01-01-preview"
AZURE_DEPLOYMENT_NAME="gpt-4.1-mini"
```

## 🚥 快速啟動

### 1. 啟動 Web 服務（FastAPI + Gradio）
```bash
conda activate azure-openai
python src/main.py
```
- **Web UI 入口**：[http://127.0.0.1:8000/ui/](http://127.0.0.1:8000/ui/)（會自動重定向，請務必使用完整 IP，避免 `localhost` 的 IPv6 解析問題）
- **API 文件**：[http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs)

### 2. 批次 CLI 提取（免啟動伺服器）
```bash
conda activate azure-openai
python src/extract_v7_ultra.py
```
輸出結果儲存至 `extraction_results_ultra_v7.json`。

### 3. 驗證準確率方式

```bash
python validate_v7_ultra.py
```
除此之外還有人工double check

## 📊 輸出報表說明
系統處理完畢後會呈現三種維度的數據看板，您可以透過分頁 (Tabs) 切換：
1. **🌡️ 基礎與溫度資訊**：包含 Part Number、Min/Max 工作溫度 (°C)。
2. **📏 機械外型尺寸**：包含封裝的 L/W/H 最大值 (mm) 與 PIN 腳數量。
3. **⚡ 電氣性能參數**：包含額定電流 (I_O)、順向壓降 (V_F)、反向耐壓 (V_RRM) 等關鍵電氣指標。

## 🧩 系統處理流程
系統採用 **多模態混合路由 (Hybrid Routing)** 策略：
1. **PDF 解析**：透過 `Marker-PDF` 提取 Markdown 文字與 TOC (目錄) 中繼資料。
2. **視覺定位**：根據 TOC 關鍵字動態路由至 Mechanical 或 Footprint 頁面，抓取高解析度封裝截圖。
3. **LLM 推演**：使用 `gpt-4.1-mini` 執行 **「幾何宣告 → 符號錨定 → 數值提取」** 的三步邏輯流程。
4. **後處理校準**：本地 Python 常識層 (`py_sanity_check`) 自動進行高度/尺寸比例驗證、電流縮放比對 (mA→A)，並將錯誤注入 QA Critic 進行修正。

## ⚠️ 注意事項
- **通訊編碼**：Windows 終端機建議設定為 UTF-8，以避免特殊符號（如 µ、≤）顯示異常。
- **埠口占用**：若啟動失敗提示埠口 8000 被占用，請在 CMD 執行以下指令強制釋放：
  ```cmd
  for /f "tokens=5" %a in ('netstat -aon ^| findstr :8000') do taskkill /f /pid %a
  ```
- **瀏覽器開啟**：請使用明確 IPv4 網址 `http://127.0.0.1:8000/ui/`，避免瀏覽器搜尋引擎誤判或 IPv6 `localhost` 解析失敗。
- **Conda 環境**：所有指令皆需在 `azure-openai` conda 環境下執行，避免依賴衝突。

## 📈 準確率驗證記錄

| 版本 | 模型 | 準確率 | 備註 |
|------|------|--------|------|
|v1 | GPT-4.1-mini | **97%** | 雙代理自我校正 + OCR 快取引擎 |
