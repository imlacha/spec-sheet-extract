"""
src/ui.py
─────────────────────────────────────────────────────────────────────────────
Gradio UI 介面

兩個主要工作區：
  1. ⚡ 高精度批次規格抽取：上傳 PDF 執行 LangGraph Agent 抽取，即時顯示節點轉移日誌
  2. 🔌 MCP Server Dashboard：監控三個 FastMCP 子進程伺服器的連線狀態與工具清單
─────────────────────────────────────────────────────────────────────────────
"""

import json
import logging
import shutil
import tempfile
import asyncio
from pathlib import Path
from typing import Optional

import gradio as gr

log = logging.getLogger("UltraExtractor.UI")


# ─────────────────────────────────────────────────────────────────────────────
# 🔌 輔助：取得 MCP 客戶端（安全地）
# ─────────────────────────────────────────────────────────────────────────────

def _try_get_client():
    """安全地取得全局 MCP 客戶端（若尚未初始化則回傳 None）"""
    try:
        from src.mcp_client import get_client
        return get_client()
    except Exception:
        return None


# ─────────────────────────────────────────────────────────────────────────────
# ⚡ 批次抽取回呼
# ─────────────────────────────────────────────────────────────────────────────

async def gradio_extract_specs(files) -> tuple:
    """
    Gradio 回呼：使用 LangGraph + MultiServerMCPClient 進行高精度批次抽取。
    即時顯示 LangGraph 節點轉移日誌。
    """
    if not files:
        return "請先上傳 PDF 檔案", "", [], [], []

    file_paths = files if isinstance(files, list) else [files]
    log.info(f"💡 UI 收到批次任務，共 {len(file_paths)} 個 PDF 檔案。")

    client = _try_get_client()
    if client is None:
        return (
            "❌ MCP 服務尚未就緒，請稍後再試或重啟服務器。",
            "", [], [], []
        )

    with tempfile.TemporaryDirectory() as tmp_dir:
        work_dir = Path(tmp_dir)

        # 複製檔案至臨時工作區
        local_pdfs = []
        for p in file_paths:
            file_name = Path(p.name).name if hasattr(p, "name") else Path(p).name
            file_path = p.name if hasattr(p, "name") else p
            dest = work_dir / file_name
            shutil.copy(file_path, dest)
            local_pdfs.append(dest)

        log.info(f"🚀 啟動 LangGraph 非同步並行處理 {len(local_pdfs)} 個 PDF...")

        from src.agent import run_extraction_agent

        tasks = [
            run_extraction_agent(str(pdf), str(work_dir), client)
            for pdf in local_pdfs
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

    # 處理 Exception 物件
    processed = []
    all_logs = []
    for i, result in enumerate(results):
        if isinstance(result, Exception):
            pdf_name = local_pdfs[i].name if i < len(local_pdfs) else "unknown"
            processed.append({"_source": pdf_name, "_error": str(result)})
        else:
            # 收集每個 PDF 的 LangGraph 節點日誌
            if isinstance(result, dict):
                logs = result.pop("_log", [])
                all_logs.extend(logs)
            processed.append(result)

    results = processed

    # 1. 整理 JSON 結果（過濾掉 _log 欄位）
    display_results = [{k: v for k, v in r.items() if k != "_log"} for r in results]
    json_str = json.dumps(display_results, indent=2, ensure_ascii=False)

    # 2. 建立摘要 + LangGraph 節點日誌
    success = [r for r in results if "_error" not in r]
    failed  = [r for r in results if "_error" in r]
    summary_lines = [f"✅ 成功 {len(success)} 件，❌ 失敗 {len(failed)} 件\n"]
    for r in success:
        summary_lines.append(
            f"• {r.get('_source', '?')} → {r.get('Part_Number', '?')} [{r.get('Package_Type', '?')}]"
        )
    for r in failed:
        summary_lines.append(f"• {r.get('_source', '?')} → 錯誤：{r.get('_error', '未知')}")

    # 加入 LangGraph 日誌
    if all_logs:
        summary_lines.append("\n─── LangGraph 節點轉移日誌 ───")
        summary_lines.extend(all_logs)

    # 3. 拆解數據渲染進三張表格
    table1_data = []  # 溫度
    table2_data = []  # 機械尺寸
    table3_data = []  # 電氣參數

    for r in success:
        table1_data.append([
            r.get("Part_Number"),
            r.get("Min_Operating_Temp_C"),
            r.get("Max_Operating_Temp_C")
        ])
        table2_data.append([
            r.get("Max_Length_mm"),
            r.get("Max_Width_mm"),
            r.get("Max_Height_mm"),
            r.get("PIN_Number")
        ])
        table3_data.append([
            r.get("I_O_A"),
            r.get("V_F_V"),
            r.get("V_RRM_V"),
            r.get("I_R")
        ])

    return "\n".join(summary_lines), json_str, table1_data, table2_data, table3_data


# ─────────────────────────────────────────────────────────────────────────────
# 🔌 MCP Dashboard 回呼
# ─────────────────────────────────────────────────────────────────────────────

async def refresh_mcp_dashboard() -> tuple:
    """刷新 MCP Server Dashboard，透過活體心跳檢測取得所有伺服器的最新連線狀態與工具清單"""
    client = _try_get_client()
    if client is None:
        status_text = "❌ MultiServerMCPClient 尚未初始化，請確認服務器已啟動。"
        return status_text, []

    # 1. 執行活體心跳檢測以更新連線狀態
    for server_type in client.SERVER_CONFIGS:
        await client.ping_server(server_type)

    server_status_list = client.get_server_status()

    # 建立狀態文字
    lines = ["## 🔌 MCP 伺服器連線狀態 (動態活體心跳探測中)\n"]
    table_rows = []

    for info in server_status_list:
        icon = "🟢" if info["is_connected"] else "🔴"
        name = info["name"]
        tools = info["tools"]
        error = info.get("error", "")

        lines.append(f"### {icon} {name} (`{info['server_type']}`)")
        if info["is_connected"]:
            lines.append(f"**狀態**: 已連線 ✅")
            lines.append(f"**已註冊工具數**: {len(tools)}")
            for t in tools:
                lines.append(f"  - `{t['name']}`: {t.get('description', '')[:80]}")
        else:
            lines.append(f"**狀態**: 未連線 ❌")
            if error:
                formatted_error = error.replace("\n", "\n> ")
                lines.append(f"**錯誤與子進程日誌**:\n> {formatted_error}")
        lines.append("")

        # 表格資料
        tool_names = ", ".join(t["name"] for t in tools) if tools else "—"
        status_str = "🟢 已連線" if info["is_connected"] else "🔴 斷線/異常"
        table_rows.append([name, info["server_type"], status_str, tool_names])

    return "\n".join(lines), table_rows


# ═════════════════════════════════════════════════════════════════════════════
# 🎨 UI 佈局宣告 (Blocks)
# ═════════════════════════════════════════════════════════════════════════════

def build_ui() -> gr.Blocks:
    """建立並配置 Gradio 介面（含 MCP Dashboard）"""

    with gr.Blocks(
        title="Datasheet Extractor — LangGraph + MCP",
        theme=gr.themes.Soft(),
        css="""
        /* ─ 全局字體 ─ */
        @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap');
        * { font-family: 'Inter', sans-serif !important; }

        /* ─ 頁首漸層標題 ─ */
        #main-header {
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            border-radius: 16px;
            padding: 28px 32px;
            margin-bottom: 24px;
            color: white;
            box-shadow: 0 8px 32px rgba(102, 126, 234, 0.35);
        }
        #main-header h1 { color: white !important; font-size: 1.8rem; font-weight: 700; margin: 0; }
        #main-header p { color: rgba(255,255,255,0.85) !important; margin: 8px 0 0; }

        /* ─ 主要執行按鈕 ─ */
        #run-btn { 
            background: linear-gradient(135deg, #667eea, #764ba2) !important;
            border: none !important;
            color: white !important;
            font-weight: 600 !important;
            border-radius: 10px !important;
            transition: all 0.2s ease !important;
            box-shadow: 0 4px 12px rgba(102, 126, 234, 0.4) !important;
        }
        #run-btn:hover {
            transform: translateY(-2px) !important;
            box-shadow: 0 6px 20px rgba(102, 126, 234, 0.55) !important;
        }

        /* ─ 刷新按鈕 ─ */
        #refresh-btn {
            background: linear-gradient(135deg, #11998e, #38ef7d) !important;
            border: none !important;
            color: white !important;
            font-weight: 600 !important;
            border-radius: 8px !important;
        }

        /* ─ Tab 樣式 ─ */
        .tab-nav button {
            font-weight: 600 !important;
            border-radius: 8px 8px 0 0 !important;
        }

        /* ─ 狀態卡片 ─ */
        .status-card {
            border-radius: 12px;
            padding: 16px;
            background: linear-gradient(145deg, #f8f9ff, #eef2ff);
            border: 1px solid #e2e8f0;
        }

        /* ─ 表格美化 ─ */
        .gr-dataframe table { border-radius: 8px; overflow: hidden; }
        .gr-dataframe th { 
            background: linear-gradient(90deg, #667eea, #764ba2) !important;
            color: white !important;
            font-weight: 600 !important;
        }
        """
    ) as gradio_app:

        # ─── 頁首 ─────────────────────────────────────────────────────────
        with gr.Column(elem_id="main-header"):
            gr.HTML("""
                <h1>🔬 Datasheet Extractor</h1>
                <p>
                    工業級零件規格高精度自動抽取系統 — 
                    <strong>LangGraph 多代理自我修正</strong> + 
                    <strong>MultiServerMCP 解耦架構</strong>
                </p>
            """)

        # ─── 主要 Tabs ────────────────────────────────────────────────────
        with gr.Tabs(elem_id="main-tabs"):

            # ═══════════════════════════════════════════════════════════════
            # Tab 1：⚡ 高精度批次規格抽取
            # ═══════════════════════════════════════════════════════════════
            with gr.Tab("⚡ 高精度批次規格抽取", id="batch_tab"):

                with gr.Row():
                    with gr.Column(scale=1, min_width=280):
                        file_input = gr.File(
                            label="📁 上傳 Datasheet PDF（支援多選）",
                            file_types=[".pdf"],
                            file_count="multiple",
                            elem_id="file-input",
                        )
                        run_btn = gr.Button(
                            "🚀 開始 LangGraph 高精度抽取",
                            variant="primary",
                            size="lg",
                            elem_id="run-btn",
                        )
                        summary_box = gr.Textbox(
                            label="📋 執行摘要 & LangGraph 節點日誌",
                            lines=10,
                            interactive=False,
                            placeholder="執行後，此處將顯示 LangGraph 各節點的轉移日誌與抽取摘要...",
                            elem_id="summary-box",
                        )

                    with gr.Column(scale=2):
                        gr.Markdown("### 📊 規格比對報表 (連動數據看板)")

                        with gr.Tabs(elem_id="report-tabs"):
                            with gr.Tab("🌡️ 溫度資訊", id="temp-tab"):
                                table1 = gr.Dataframe(
                                    headers=["Part Number", "Min Temp (°C)", "Max Temp (°C)"],
                                    datatype=["str", "number", "number"],
                                    label="Table 1: Operating Temperature Range",
                                    interactive=False,
                                )

                            with gr.Tab("📏 機械外型尺寸", id="mech-tab"):
                                table2 = gr.Dataframe(
                                    headers=["Max Length (mm)", "Max Width (mm)", "Max Height (mm)", "PIN Number"],
                                    datatype=["number", "number", "number", "number"],
                                    label="Table 2: Physical Dimensions",
                                    interactive=False,
                                )

                            with gr.Tab("⚡ 電氣性能參數", id="elec-tab"):
                                table3 = gr.Dataframe(
                                    headers=["I_O / I_F (A)", "V_F (V)", "V_RRM (V)", "I_R"],
                                    datatype=["number", "str", "number", "str"],
                                    label="Table 3: Electrical Specifications",
                                    interactive=False,
                                )

                            with gr.Tab("🔍 原始 JSON", id="raw-json-tab"):
                                json_box = gr.Code(
                                    label="JSON Raw Output",
                                    language="json",
                                    lines=20,
                                )

                run_btn.click(
                    fn=gradio_extract_specs,
                    inputs=[file_input],
                    outputs=[summary_box, json_box, table1, table2, table3],
                )

            # ═══════════════════════════════════════════════════════════════
            # Tab 2：🔌 MCP Server Dashboard
            # ═══════════════════════════════════════════════════════════════
            with gr.Tab("🔌 MCP Server Dashboard", id="mcp-tab"):

                gr.Markdown("""
### 🔌 MCP 多伺服器監控看板

即時監控三個 FastMCP stdio 子進程伺服器的連線狀態、已註冊工具與參數描述。

| 伺服器 | 功能 | 工具 |
|--------|------|------|
| `DocServer` | PDF 解析 + 高清渲染 | `parse_pdf`, `render_pages` |
| `ExtractServer` | LangChain 結構化規格抽取 | `extract_specs` |
| `AuditServer` | 視覺 QA 審查 | `audit_specs` |
                """)

                with gr.Row():
                    refresh_btn = gr.Button(
                        "🔄 刷新伺服器狀態",
                        variant="secondary",
                        elem_id="refresh-btn",
                    )

                with gr.Row():
                    with gr.Column(scale=1):
                        status_text = gr.Markdown(
                            value="*點擊「刷新伺服器狀態」以查看最新連線資訊...*",
                            label="伺服器詳細狀態",
                            elem_id="status-text",
                        )

                    with gr.Column(scale=1):
                        status_table = gr.Dataframe(
                            headers=["伺服器名稱", "類型", "連線狀態", "已註冊工具"],
                            datatype=["str", "str", "str", "str"],
                            label="📊 伺服器狀態總覽",
                            interactive=False,
                            elem_id="status-table",
                        )

                refresh_btn.click(
                    fn=refresh_mcp_dashboard,
                    inputs=[],
                    outputs=[status_text, status_table],
                )

    return gradio_app
