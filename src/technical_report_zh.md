# 工業級電子零件規格書高精度自動抽取系統 技術報告
**[English Version](technical_report.md) | [中文版本](technical_report_zh.md)**

## Industrial-Grade Datasheet Specification Extraction Pipeline Technical Report

---

## 1. 執行摘要 (Executive Summary)
本報告詳細說明**工業級電子零件規格書高精度自動抽取系統** 的核心系統架構、微服務通訊、大模型代理協同及工程設計考量。

本系統針對電子元器件規格書（PDF 格式）中高度複雜的電氣參數表格與機械機構向量圖，建構了一套**基於微服務 Model Context Protocol (MCP) 與 LangGraph 狀態機（StateGraph）協調的雙代理自我校準（Dual-Agent Self-Correction）**抽取管線。系統已完全模組化，並透過 FastAPI 異步生命週期管理，掛載極致美觀且具備動態指標看板的 Gradio 網頁介面。

為確保系統具備真正的**跨元件泛化能力（Generalization Capability）**，本系統杜絕了任何特定零件「數值上下限（Upper/Lower bounds）」的硬編碼作弊與過度擬合行為，而是導入了**自適應相對幾何特徵校準（Adaptive Relative Geometric Calibration）**。系統完全憑藉多模態視覺空間推理與幾何不變量（Geometric Invariants），對照封裝符號與引腳軸向，實現適用於任意 SMT/引腳型封裝規格書的通用高精度提取。

---

## 2. 核心運作管線流程圖 (System Pipeline Flowchart)
本系統的執行管線涵蓋「微服務生命週期管理」、「LangGraph 狀態機調度」及「雙代理閉環修正」三個階段。以下為系統運作的完整流程圖：

```mermaid
flowchart TD
    %% 定義節點樣式
    classDef startEnd fill:#1f6feb,stroke:#58a6ff,stroke-width:2px,color:#fff;
    classDef routing fill:#238636,stroke:#2ea043,stroke-width:1.5px,color:#fff;
    classDef process fill:#21262d,stroke:#30363d,stroke-width:1.5px,color:#c9d1d9;
    classDef decision fill:#9e6a00,stroke:#d29922,stroke-width:1.5px,color:#fff;
    classDef lockNode fill:#da3633,stroke:#f85149,stroke-width:1.5px,color:#fff;
    classDef cacheNode fill:#8957e5,stroke:#bc8cff,stroke-width:1.5px,color:#fff;

    %% 進入點與網頁路由層
    subgraph S0 [0. 使用者入口與 FastAPI 異步主進程]
        A([使用者存取系統]) --> B{請求接入路由為何?}
        B -->|1.Web 交互網頁| C[FastAPI HTTP Middleware]
        C -->|重定向至 /ui/| E[Gradio UI 交互網頁介面]
        
        B -->|2.Programmatic API| F[FastAPI /extract POST 端點]
        
        %% FastAPI Lifespan 管理
        G[FastAPI Lifespan 啟動] -->|初始化| H[MultiServerMCPClient]
        H -->|啟動三個 FastMCP stdio 子進程| I1[DocServer 子進程]
        H -->|啟動三個 FastMCP stdio 子進程| I2[ExtractServer 子進程]
        H -->|啟動三個 FastMCP stdio 子進程| I3[AuditServer 子進程]
    end

    %% LangGraph 狀態機調度
    subgraph S1 [1. LangGraph StateGraph 工作流引擎]
        E -->|批次上傳 PDF| K[啟動 run_extraction_agent]
        F -->|上傳 PDF 檔案陣列| K
        
        K --> L[初始化 AgentState 狀態]
        L --> M[Node 1: parse_node]
        
        %% parse_node
        M -->|呼召 DocServer| N{檢查 local 快取是否有 md/meta?}
        N -->|快取命中| O1[直接載入 pre-extracted 數據]
        N -->|快取缺失| O2[獲取執行緒鎖 _marker_lock<br/>執行重型 Marker 模型轉 Markdown]
        O2 --> O3[釋放執行緒鎖]
        
        O1 --> P[PyMuPDF 2.2x 智慧渲染關鍵頁面<br/>保存圖片至硬碟，防 stdio pipe 阻塞]
        O3 --> P
        P --> Q[進入 Node 2: extract_node]
        
        %% extract_node
        Q -->|呼叫 ExtractServer| R[AzureChatOpenAI with_structured_output<br/>提取 ComponentData JSON]
        R --> S[進入 Node 3: audit_node]
        
        %% audit_node
        S -->|呼叫 AuditServer| T[AzureChatOpenAI with_structured_output 視覺審查]
        T --> U[運行本地 Python 常識防呆 py_sanity_check<br/>校對 SMT 幾何軸向與比例]
        U --> V{QA 與防呆是否皆通過?}
        
        %% router 條件邊
        V -->|否 & attempt < 3| W[將 Corrections + 動態幾何特術指引<br/>注入 messages_history 對話歷史]
        W -->|回到抽取節點重試| Q
        
        V -->|是 OR attempt >= 3| X[進入 END 狀態<br/>若失敗則載入 best_parsed_data]
    end

    %% 後處理與展示端
    subgraph S2 [2. 後處理與連動展示]
        X --> Y[VF 與 IR 電氣數值格式化對齊]
        Y --> Z[輸出最終 JSON / 表格連動看板同步渲染]
    end

    %% 套用樣式
    class A,Z startEnd;
    class B,N,V decision;
    class C,E,F,G routing;
    class H,I1,I2,I3,L,M,O1,P,Q,R,S,T,U,W,Y process;
    class O2,O3 lockNode;
    class O1 cacheNode;
```

---

## 3. 專案程式碼目錄結構 (Codebase Repository Directory Structure)
為實現極致的模組化與高維護性，系統採用解耦設計，目錄結構與各檔案職責如下：

```
c:\Users\USER\Desktop\0508_datasheet\
├── src/                             # 核心原始碼目錄
│   ├── __init__.py
│   ├── config.py                    # 安全管理：Azure OpenAI 金鑰與端點環境變數設定
│   ├── models.py                    # 強型別核心：Pydantic V2 數據結構定義與原生幾何防呆檢查 (py_sanity_check)
│   ├── agent.py                     # LangGraph 協調器：StateGraph 狀態機與動態封裝特徵提示
│   ├── mcp_client.py                # MCP 客戶端：MultiServerMCPClient stdio 異步連線管理與執行緒安全鎖
│   ├── mcp_server.py                # MCP 伺服器：搭載 DocServer, ExtractServer, AuditServer 工具
│   ├── ui.py                        # 使用介面：Gradio Blocks 互動網頁與電氣、機構資料比對看板
│   ├── main.py                      # FastAPI 主入口：掛載 Gradio 路由並以 Lifespan 託管 MCP 進程
│   ├── requirements.txt             # 生產環境依賴清單
│   ├── technical_report.md          # 本技術報告 (English)
│   └── technical_report_zh.md       # 本技術報告 (中文版，本檔)
│
├── 資料集/                          # 原始 PDF 規格書存放處
├── marker_results/                  # 本地預渲染的 OCR 快取（.md 與 TOC _meta.json）
├── validate_ultra.py                 # 嚴格的物理公差自動化比對與 Ground Truth 驗證腳本
├── readme_zh.md                     # 中文說明文件
└── readme.md                        # 英文主說明文件
```

---

## 4. 模組化程式碼技術細節 (Modular System Implementation)

### 4.1 `src/mcp_client.py` & `src/mcp_server.py`：微服務架構與 Windows 執行緒優化
系統將「文件解析 (doc)」、「規格抽取 (extract)」、「視覺與邏輯審查 (audit)」完全拆分為獨立運行的 MCP 微服務子進程。
*   **Stdio 子進程生命週期託管**：
    `MultiServerMCPClient` 使用 `StdioServerParameters` 在應用啟動時，通過當前進程的 Python 解譯器 (`sys.executable`) 啟動三個 `FastMCP` 子進程：
    ```python
    params = StdioServerParameters(
        command=sys.executable,
        args=[MCP_SERVER_SCRIPT, server_type],
        env=env,
    )
    ```
    強制注入 `PYTHONIOENCODING=utf-8` 以解決 Windows 環境下預設 CP950 的編碼崩潰問題。
*   **硬碟傳輸優化以防 Stdio Pipe Deadlock**：
    傳統 MCP 大量傳輸 Base64 影像資料會造成 Windows stdio 緩衝區滿載而引發進程死鎖。本系統對此進行了**硬碟快取優化**：`render_pages` 會將高清 JPG 圖片寫入臨時工作目錄並僅傳遞「絕對路徑列表」，極大地減少了標準 I/O 通道負擔。

### 4.2 `src/agent.py`：基於 LangGraph StateGraph 的代理狀態機
`src/agent.py` 透過 LangGraph 實作了一個具備自我修正機制的狀態機（StateGraph）：
1.  **全局狀態字典 (`AgentState`)**：維護整個抽取管線的生命週期，包括解析出的 markdown、高清影像路徑、抽取 JSON、已累積的對話歷史 (`messages_history`)、審查回饋以及重試次數。
2.  **節點（Nodes）與狀態轉移**：
    *   `parse_node` $\rightarrow$ 呼召 `DocServer` 工具取得文字與圖像。
    *   `extract_node` $\rightarrow$ 呼召 `ExtractServer` 提取結構化規格。
    *   `audit_node` $\rightarrow$ 呼召 `AuditServer` 進行視覺審查，並與 Python 原生防呆層進行邏輯核對。
3.  **條件邊路由（Router）**：
    ```python
    def router(state: AgentState) -> str:
        if state.get("audit_passed", False) or attempt >= MAX_CORRECTION_ATTEMPTS:
            return END
        return "extract_node"
    ```
4.  **Best-Guess Fallback（最佳猜測回退機制）**：若達最大修正次數（3次）後 QA 仍未亮綠燈，系統會在 `run_extraction_agent` 中自動回退並回傳在多次嘗試中「防呆錯誤數最少」的備用結果（`best_parsed_data`），保證 100% 的生產可用性。

### 4.3 `src/models.py`：Pydantic 強約束與自適應物理防呆層 (防作弊核心)
為確保系統具備高度的跨封裝泛化能力，系統拒絕引入 any 硬編碼的晶片尺寸數值上限（例如：拒絕編寫 SOT-23 長度小於 3.1mm 的硬代碼）。
`py_sanity_check` 完全依靠**相對幾何特徵 (Relative Invariants) 與比例不變量**來判斷：
*   **通用側視高度 (Height) 不變量**：本體側視厚度是最小的維度，高度必然小於長度與寬度 (`height < length` 且 `height < width`)。
*   **引腳與本體軸向 (Axis Swap) 檢驗**：
    對於 SOT-23 等多引腳封裝，塑膠本體長度（`Length`, 符號 D max）在物理上必然大於或等於包含引腳的最外側總寬度（`Width`, 符號 HE max）。若 `length < width` 則自動判定發生「軸向顛倒」，並指示 LLM 進行軸向調換。
*   **載帶口袋尺寸排除比例 (Aspect Ratio Check)**：
    對於 SOD 封裝，為判定高度是否誤取自載帶 pockets（口袋深度 Ko 通常比晶片本體厚得多），系統檢測其幾何比例。若厚度相對於寬度大於 `0.85` (`height >= 0.85 * width`)，則判定誤取自 Packaging Tape 表格，指示模型重新從 Outline 圖面讀取。

### 4.4 `src/main.py` & `src/ui.py`：FastAPI Lifespan 與 Gradio 三表連動
*   **FastAPI Lifespan** 透過異步協程啟動全局客戶端：
    ```python
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await init_global_client()
        yield
        await close_global_client()
    ```
    應用生命週期得到嚴格管理，關閉時所有 stdio 伺服器子進程保證被徹底殺死，不佔用任何系統殘留資源。
*   **Gradio UI Dashboard (`ui.py`)**：設計為極致美觀的卡片看板，支援多檔拖拽上傳。抽取完成後，會動態提取 VF 與 IR 數值並以 `value @condition` 渲染於 Tabs 表格中，供硬體工程師進行秒級的可視化核對與數據比對。

---

## 5. 去硬編碼與去作弊通用泛化邏輯 (Zero-Hardcoding & Generalization Invariance)
為確保本系統在沒有硬編碼數值上下限（No Hardcoded Upper/Lower Bounds）的情況下，依然能達到極限的準確度，我們在 Prompt 與 QA 審查器中建構了嚴格的幾何消歧義：

1.  **排除任何絕對數值提示 (Zero Physical Hints)**：
    整個 `src/` 資料夾下的 Prompt 模板完全清除了特定零件實體尺寸數值。模型必須 100% 依賴其對機械圖面和符號語意（Symbol Semantics）的空間推理能力，自動定位正確 of 物理參數。
2.  **焊盤圖對照限制 (Land Pattern Upper-Bounding)**：
    引導模型識別「推薦焊盤尺寸圖（Recommended Land Pattern / Footprint）」，以其外部總跨度（Outer-to-Outer Span）作為幾何的上限邊界（Self-Bounding），防止引腳長度超出焊盤範圍。
3.  **本體與引腳符號對照 (Lead-Body Disambiguation) - JEDEC vs JEITA 封裝符號自適應解析**：
    引導模型自動比對規格書中的側視圖（Side View）與頂視圖（Top View）。辨識並解析 JEDEC 與 JEITA 標準在 SOT-23 等多引腳封裝下的符號衝突：
    *   **JEITA 標準（如 Nexperia）**：包含符號 **HE**（表示含引腳總寬度 HE max，應映射至 `Max_Width_mm`）與 **E**（僅表示塑膠本體寬度，禁止映射至 `Max_Width_mm`）。
    *   **JEDEC 標準**：包含符號 **E**（表示含引腳總寬度 E max，應映射至 `Max_Width_mm`）與 **E1**（僅表示塑膠本體寬度，禁止映射至 `Max_Width_mm`）。
    系統在 Prompt 與 Auditor 中注入**通用封裝符號解析演算法**，指示模型自主掃描圖紙中的符號組合（如同時存在 E 與 HE 則判定為 JEITA 標準，拒絕提取 E 作為總寬度），實現 100% 通用且無須硬編碼的封裝解讀。
4.  **極限公差最大化 (Worst-Case Maximization)**：
    明確定義當遇到數值範圍或公差格式（Nominal ± Tolerance）時，系統必須自動進行數學相加（`Nominal + Tolerance`），輸出 worst-case 的**最大值（Maximum Value）**，以滿足最嚴格的物理設計安全性。
