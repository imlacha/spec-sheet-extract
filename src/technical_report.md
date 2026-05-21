# 工業級電子零件規格書高精度自動抽取系統  技術報告
## Industrial-Grade Datasheet Specification Extraction Pipeline (V7) Technical Report

---

## 1. 執行摘要 (Executive Summary)
本報告旨在詳細說明**工業級電子零件規格書高精度自動抽取系統 ** 的系統架構、核心技術實現及工程設計考量。

本系統針對電子元器件規格書（PDF 格式）中高度複雜的電氣參數表格與機械機構向量圖，建構了一套**基於 Local OCR 預處理與雙大模型代理自我校準（Dual-Agent Self-Correction）**的工業級自動化抽取管線。系統已完全實現模組化，並透過 FastAPI 掛載極致美觀且具備動態指標看板的 Gradio 網頁介面。

為確保系統具備高度的**跨元件泛化能力（Generalization Capability）**，該版本避免了針對單一測試零件的硬編碼過度擬合（Over-fitting），而是導入了**泛化幾何邊界消歧義演算法（Generalized Geometric Disambiguation）**，透過自動對照焊盤圖（Recommended Land Pattern）與本體封裝符號，實現了適用於任意規格書的通用高精度提取。

---

## 2.核心運作管線流程圖 (System Pipeline Flowchart)
本系統的執行管線涵蓋「本地安全並發」、「多模態高清定位」及「雙代理閉環修正」三個階段。以下為該系統運作的完整流程圖：

```mermaid
flowchart TD
    %% 定義節點樣式 (GitHub 暗黑/明亮通用現代風格)
    classDef startEnd fill:#1f6feb,stroke:#58a6ff,stroke-width:2px,color:#fff;
    classDef routing fill:#238636,stroke:#2ea043,stroke-width:1.5px,color:#fff;
    classDef process fill:#21262d,stroke:#30363d,stroke-width:1.5px,color:#c9d1d9;
    classDef decision fill:#9e6a00,stroke:#d29922,stroke-width:1.5px,color:#fff;
    classDef lockNode fill:#da3633,stroke:#f85149,stroke-width:1.5px,color:#fff;
    classDef cacheNode fill:#8957e5,stroke:#bc8cff,stroke-width:1.5px,color:#fff;

    %% 進入點與網頁路由層
    subgraph S0 [0. 使用者入口與路由層]
        A([使用者存取系統]) --> B{請求路由與接入方式為何?}
        B -->|1. 造訪 / 或 /ui| C[FastAPI HTTP Middleware]
        C -->|自動補全尾隨斜線| D[Redirect 307 重定向至 /ui/]
        D --> E[Gradio UI 交互網頁介面]
        
        B -->|2. Programmatic API| F[FastAPI /extract POST 端點]
        B -->|3. 終端機 CLI 模式| G[extract_v7_ultra.py 腳本]
    end

    %% 輸入與本機預處理段
    subgraph S1 [1. 輸入與本機 OCR 緩存引擎]
        E -->|批次上傳多個 PDF| H[建立臨時工作區目錄]
        F -->|上傳 PDF 檔案陣列| H
        G -->|讀取資料集/*.pdf| H
        
        H --> I[執行 ThreadPoolExecutor 併發調度<br/>限流並行 Workers = 4]
        I --> J{檢查 marker_results/<br/>本地快取目錄是否存在?}
        
        J -->|是 / 快取命中| K[⚡ 直接載入 pre-extracted .md 與 meta.json]
        
        J -->|否 / 快取缺失| L[🔒 獲取執行緒鎖 _marker_lock]
        L --> M[Lazy-Load 初始化重型 Marker 模型]
        M --> N[執行 PDF 轉 Markdown 與 TOC 結構]
        N --> O[🔓 釋放執行緒鎖]
    end

    %% 高清頁面定位與渲染段
    subgraph S2 [2. 高清影像定位與多模態渲染]
        K --> P[讀取 TOC 結構數據]
        O --> P
        P --> Q[TOC 關鍵字過濾定位<br/>package, mechanical, outline, dimensions, solder, footprint]
        Q --> R[定位關鍵頁碼及其鄰近頁面<br/>上限 8 頁]
        R --> S[使用 PyMuPDF 進行 3.5x 高清光柵化渲染]
        S --> T[輸出 Base64 高清影像陣列]
    end

    %% 雙代理自我校正與防呆段
    subgraph S3 [3. 雙代理自我校正與物理常識防護網]
        T --> U[整合 Markdown 文本與高清影像送入 Azure OpenAI]
        U --> V[Extraction Agent 依照 Pydantic 結構化輸出 ComponentData JSON]
        V --> W[運行本地 Python 常識防呆驗證<br/>Max_Height / I_O_A 縮放比對]
        W --> X[呼叫 QA Critic Agent 交叉審查]
        X --> Y{審查是否通過<br/>is_passed == True 且無防呆錯誤?}
        
        Y -->|否 / 審查失敗| Z[將錯誤日誌 Corrections List 注入反饋 Prompt]
        Z -->|重試上限 3 次| U
        
        Y -->|是 / 審查通過| AA[輸出安全規格數據 JSON]
    end

    %% 後處理與展示端
    subgraph S4 [4. 後處理與連動展示端]
        AA --> AB[順向電壓 VF 與逆向電流 IR 字段陣列格式化對齊]
        AB --> AC[清除 @@ 亂碼並儲存數據至 extraction_results_ultra_v7.json]
        AC --> AD[Gradio 三表連動數據看板同步 Tab 表格渲染展示]
        AC --> AE[FastAPI /extract API 端點 Programmatic 回傳 JSON]
    end

    %% 套用樣式
    class A,AD,AE startEnd;
    class B,J,Y decision;
    class C,D,E,F,G routing;
    class H,I,P,Q,R,S,T,U,V,W,Z,AB,AC process;
    class L,M,N,O,X lockNode;
    class K cacheNode;
```

---

## 3. 專案程式碼目錄結構 (Codebase Repository Directory Structure)
為實現生產環境的解耦與高維護性，系統對代碼進行了模組化重構，目錄結構如下：

```
c:\Users\USER\Desktop\0508_datasheet\
├── 📂 src/                          # 代碼目錄
│   ├── __init__.py
│   ├── config.py                    # 環境變數與 Azure OpenAI 金鑰安全管理
│   ├── models.py                    # 基於 Pydantic V2 的強型別規格數據模型與審查模型
│   ├── core.py                      # 核心 Pipeline：包含 Marker 線程鎖、多模態截圖、雙代理校準
│   ├── ui.py                        # Gradio Blocks 多功能比對數據看板介面
│   └── main.py                      # FastAPI + Uvicorn 伺服器入口點 (掛載 Gradio 路由)
│   └── requirements.txt             # 依賴清單
│
├── 📂 資料集/                       # 原始測試資料夾
│   ├── *.pdf                        # 10 份核心測試規格書
│   └── specboook.xlsx               # 工程標籤 (Ground Truth) Excel
│
├── 📂 marker_results/               # 本地預渲染的 OCR 快取目錄 (加速 CLI 執行)
│   └── */                           # 各 PDF 對應的 Markdown 與 TOC 結構
│
├── extract_v7_ultra.py              # 獨立命令列執行入口 (CLI)
├── validate_v7_ultra.py             # 嚴格的物理公差自動化比對驗證腳本
└── technical_report.md              # 本技術報告
```

---

## 4. 模組化程式碼技術細節 (Modular System Implementation)

### 4.1 🔒 `src/core.py`：併發安全與核心 Pipeline
`core.py` 承載了系統最核心的運算邏輯，其中最關鍵的工程創新是**混合並行控制鎖**：
*   **本地重型 OCR 鎖定**：
    由於底層的 Marker 工具在多執行緒下會引發 PyTorch 的 CUDA 記憶體競爭死鎖，我們宣告了一個全域線程鎖 `_marker_lock = threading.Lock()`：
    ```python
    with _marker_lock:
        converter = get_converter()
        rendered = converter(str(pdf_path))
    ```
    這強迫所有本地 ML 運算以**佇列（Queue）方式序列化執行**，徹底消除了多用戶上傳 PDF 時導致的伺服器崩潰問題。
*   **非同步 API 並行呼叫**：
    當本地 OCR 與截圖生成完畢後，線程鎖會立即釋放。隨後呼叫 Azure OpenAI 進行規格抽取與 QA 審查時，依然保持 ThreadPoolExecutor 的**高度並行化處理**，最大化利用了網路 I/O 頻寬。

### 4.2 `src/models.py`：基於 Pydantic V2 的數據結構強約束
為了防範 LLM 輸出 JSON 的隨機性，系統採用 Pydantic 對提取結構與審查回饋進行了極其嚴苛的型別約束：
*   `ElectricalPoint`：封裝規格書中高維度的參數與條件，例如順向電壓 `value` 及其測量條件 `condition`。
*   `ComponentData`：定義最終輸出的標準化 JSON Schema，包含作業溫度區間、幾何長寬高（`Max_Length_mm` 等）、最大額定電壓與電流。
*   `CriticFeedback`：定義 QA 審查模型的輸出，強迫其返回 `is_passed: bool`。若為 `False`，則必須提供非空的 `corrections: List[str]`（錯誤修正日誌），作為下一輪修正的依據。

### 4.3 `src/main.py` 與 `src/ui.py`：FastAPI + Gradio 現代網頁架構
*   **FastAPI 入口 (`main.py`)**：
    利用 `gr.mount_gradio_app` 技術將 Gradio 介面直接掛載在 FastAPI 的 `/ui` 路由下。不僅如此，主伺服器同時暴露了 `/extract` API POST 端點，便於企業下游的自動化腳本進行 programmatic 呼叫。
*   **數據比對看板 (`ui.py`)**：
    打破了傳統純文字 JSON 顯示，設計了三個多維度的 Tabs 看板（溫度區間、機械外型尺寸、電氣參數），自動將大模型輸出的嵌套結構拆解為 Dataframe 動態表格，供硬體工程師進行視覺化秒級核對。

---

## 5. 泛化幾何消歧義邏輯 (Generalized Geometric Disambiguation)
為確保系統具備高度的跨元件泛化能力，這個版本捨棄了針對特定型號的過度擬合規則，改為實施**通用幾何推理邏輯**：

1.  **焊盤圖對照機制（Land Pattern Reference）**：
    指引大模型優先定位「推薦焊盤尺寸圖（Recommended Land Pattern / Footprint）」，獲取焊盤的外部總跨度（Outer-to-Outer Span）。作為物理幾何的**邊界上限（Self-Bounding）**，零件實體含引腳的總長度通常應佔此焊盤總跨度的 **80% 到 95%**。
2.  **本體與引腳符號對照（Lead-Body Disambiguation）**：
    引導模型自動比對規格書中的側視圖（Side View）與頂視圖（Top View）。比對機械尺寸表中的符號定義（例如分辨表示本體寬度的 $E$ 與表示含引腳總寬度 $H_E$ 的語意含義），並依據封裝命名慣例動態映射。
3.  **極限公差判定規則**：
    規定在任何尺寸範圍（Min-Max Range）中，系統必須無條件提取**最大值（Maximum Value）**，以滿足最嚴格的物理容差設計要求。

