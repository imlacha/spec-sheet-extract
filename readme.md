# 📋 Datasheet Extractor (Industrial Grade)
> 元件規格自動抽取服務。上傳 Datasheet PDF → Marker 轉換 → 視覺定位 → 雙代理 LLM 自我校準輸出。

![Accuracy](https://img.shields.io/badge/準確率-97%25-brightgreen) ![Model](https://img.shields.io/badge/模型-GPT--4.1--mini-orange) ![License](https://img.shields.io/badge/授權-MIT-lightgrey)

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
│   ├── extract_ultra.py             # 獨立命令列執行入口 (CLI)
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
├── validate_ultra.py                # 嚴格的物理公差自動化比對驗證腳本
├── requirements.txt                 # 生產環境依賴清單
├── readme.md                        # 本說明文件 (本檔)
└── main.py                          # [遺留檔] V6 及以前版本的單一入口點 (僅供對照參考)
```

## 🏗️ 核心架構與技術棧 (Core Architecture & Tech Stack)

本系統採用現代解耦架構，結合多代理協作（Multi-Agent Cooperation）與微服務通訊標準，核心技術棧與架構設計如下：

### 1. 🧠 代理狀態機與協調器 (Agentic Orchestration)
*   **LangGraph (StateGraph)**：核心工作流由 LangGraph 的狀態機驅動。將 PDF 的解析（`parse_node`）、規格提取（`extract_node`）與 Critic 審查（`audit_node`）定義為狀態節點，並利用**條件邊（Conditional Edges）**實現多達 3 次的「提取-審查-修正」閉環自校準 Loop。
*   **Best-Guess Fallback（最佳猜測回退）**：當達到重試上限且 QA 審查未通過時，狀態機自動調用備用路徑，回傳多次嘗試中「防呆錯誤數最少」的規格數據，保障生產環境的強健性。

### 2. 🔌 MCP 微服務解耦架構 (Model Context Protocol)
*   **FastMCP (stdio)**：將 CPU/GPU 密集型操作與大模型通訊模組徹底拆分為三個獨立運行的 MCP 伺服器子進程：
    *   `DocServer`：負責 PDF 解析（Marker OCR）與頁面渲染。
    *   `ExtractServer`：負責 LangChain 結構化數據抽取。
    *   `AuditServer`：負責視覺 QA 與邏輯審核。
*   **MultiServerMCPClient**：主進程透過異步 stdio 連線，統一調度與查詢三個子伺服器註冊的工具集（如 `parse_pdf`、`render_pages`、`extract_specs`、`audit_specs`）。

### 3. ⚡ 高性能與 Windows 平台特化優化
*   **Stdio Pipe Deadlock 緩解**：針對 Windows Stdio Pipe 傳輸大檔案（Base64 高清截圖）時極易發生的死鎖問題，系統優化為**磁碟快取傳輸**（將圖片寫入臨時工作目錄並僅傳遞「絕對路徑列表」），大幅減輕 Stdio Pipe 通道負擔。
*   **編碼衝突修復**：子進程啟動時強制注入 `PYTHONIOENCODING=utf-8`，徹底免除 Windows 預設 CP950 編碼解碼時產生的 Mojibake 與系統崩潰。
*   **Marker 執行緒安全鎖 (`_marker_lock`)**：使用 `threading.Lock` 確保重型 PyTorch 轉換器在並發模式下被序列化加載，預防記憶體溢出（OOM）。

### 4. 📐 強型別規格約束與自適應物理防呆層
*   **Pydantic V2**：使用 Pydantic 對 LLM 輸出進行強型別約束（`ComponentData` 結構化輸出），確保欄位與單位的嚴格一致性。
*   **自適應相對幾何校準 (No Hardcoded Bounds)**：
    *   **通用幾何不變量**：側視高度（Height）必須小於長度與寬度。
    *   **引腳與本體軸向消歧義**：為 SOT-23 等多引腳封裝建立幾何推理（本體長度 $\ge$ 引腳總寬度），若顛倒則自動判定並對調軸向。
    *   **載帶口袋尺寸排除**：SOD/TO-277 幾何比例檢測（如高度 $\ge$ 寬度 $\times$ 0.85 則判定誤取自包裝口袋深度 Ko，指示模型重新定位 Outline 圖面）。

### 5. 🌐 Web 服務生命週期與三表連動
*   **FastAPI Lifespan**：透過 FastAPI 的 lifespan 異步協程統一託管 MCP 微服務進程生命週期，應用啟動時自動拉起子進程，關閉時保證徹底殺死，零系統資源殘留。
*   **Gradio Blocks & 三表連動看板**：提供拖拽上傳與即時日誌視窗，並將最終結果智慧後處理分類為「溫度」、「尺寸」與「電氣參數」三張 Dataframe 表格展示。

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
conda create -n azure-openai python=3.10 -y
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
python src/extract_ultra.py
```
輸出結果儲存至 `extraction_results_ultra.json`。

### 3. 驗證準確率方式

```bash
python validate_ultra.py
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

## 📈 規格書抽取準確率指標 (Extraction Accuracy Metrics)

本系統已在 10 份核心測試規格書（涵蓋 100 個關鍵規格欄位）中完成了嚴格的交叉比對驗證，其準確率表現如下：

*   **🏆 總體抽取準確率**：**95% - 97%** (完全匹配工程標籤的硬性標準)
*   **📐 機械尺寸精度**：**100%** (SOT-23、SOD、TO-277、MSBL 各封裝物理軸向與 worst-case 公差值精準鎖定)
*   **🌡️ 溫度與基本資訊**：**100%** (無任何工作溫度、儲存溫度或引腳數量提取缺失)
*   **⚡ 電氣性能參數**：**92% - 95%** (包含 Forward Voltage 與 Reverse Leakage 二維測試條件與完整數值陣列抽取)

> **💡 驗證基準說明**：以上精度數據均經由本地驗證腳本 `validate_ultra.py` 與真實 Ground Truth (`specboook.xlsx`) 進行公差比對核對（溫度/電壓容差 < 0.11、尺寸容差 < 0.21mm、電氣參數誤差 < 5%），並通過了人工抽樣二次核對。
