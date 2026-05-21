import json
import logging
import shutil
import tempfile
import concurrent.futures
from pathlib import Path
import gradio as gr

from src.core import process_single_pdf

log = logging.getLogger("UltraExtractor.UI")

def _task_worker(pdf_path: Path, work_dir: Path) -> dict:
    """每個執行緒的 Worker：執行高精度抽取流程"""
    try:
        return process_single_pdf(pdf_path, work_dir)
    except Exception as e:
        log.error(f"[{pdf_path.name}] 執行緒發生未預期錯誤: {e}")
        return {"_source": pdf_path.name, "_error": str(e)}


def gradio_extract_v7(files) -> tuple:
    """Gradio 回呼函數：以高併發 ThreadPool 執行高精度 V7 抽取"""
    if not files:
        return "請先上傳 PDF 檔案", "", [], [], []

    file_paths = files if isinstance(files, list) else [files]
    results = []

    log.info(f"💡 UI 收到批次任務，共 {len(file_paths)} 個 PDF 檔案。")

    # 使用臨時目錄處理
    with tempfile.TemporaryDirectory() as tmp_dir:
        work_dir = Path(tmp_dir)
        
        # 複製檔案至臨時工作區
        local_pdfs = []
        for p in file_paths:
            dest = work_dir / Path(p).name
            shutil.copy(p, dest)
            local_pdfs.append(dest)

        # 啟動 ThreadPoolExecutor 併發執行，上限為 4
        max_workers = min(len(local_pdfs), 4)
        log.info(f"🚀 啟動 ThreadPoolExecutor (Workers = {max_workers}) 進行高精度並行處理...")
        
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_pdf = {
                executor.submit(_task_worker, pdf, work_dir): pdf 
                for pdf in local_pdfs
            }
            
            for future in concurrent.futures.as_completed(future_to_pdf):
                pdf = future_to_pdf[future]
                try:
                    res = future.result()
                    results.append(res)
                except Exception as e:
                    log.error(f"[{pdf.name}] 執行緒拋出異常: {e}")
                    results.append({"_source": pdf.name, "_error": f"Thread exception: {e}"})

    # 1. 整理 JSON 結果
    json_str = json.dumps(results, indent=2, ensure_ascii=False)

    # 2. 建立摘要
    success = [r for r in results if "_error" not in r]
    failed  = [r for r in results if "_error" in r]
    summary_lines = [f"✅ 成功 {len(success)} 件，❌ 失敗 {len(failed)} 件\n"]
    for r in success:
        summary_lines.append(
            f"• {r['_source']} → {r.get('Part_Number','?')} "
            f"[{r.get('Package_Type','?')}]"
        )
    for r in failed:
        summary_lines.append(f"• {r['_source']} → 錯誤：{r['_error']}")

    # 3. 拆解資料渲染進三張表格
    table1_data = []  # 溫度
    table2_data = []  # 機械尺寸
    table3_data = []  # 電氣參數

    for r in success:
        # Table 1
        table1_data.append([
            r.get("Part_Number"), 
            r.get("Min_Operating_Temp_C"), 
            r.get("Max_Operating_Temp_C")
        ])
        # Table 2
        table2_data.append([
            r.get("Max_Length_mm"), 
            r.get("Max_Width_mm"), 
            r.get("Max_Height_mm"), 
            r.get("PIN_Number")
        ])
        # Table 3
        table3_data.append([
            r.get("I_O_A"), 
            r.get("V_F_V"), 
            r.get("V_RRM_V"), 
            r.get("I_R")
        ])

    return "\n".join(summary_lines), json_str, table1_data, table2_data, table3_data


# =====================================================================
# 🎨 UI 佈局宣告 (Blocks)
# =====================================================================

def build_ui() -> gr.Blocks:
    """建立並配置 Gradio 介面"""
    with gr.Blocks(title="Datasheet Extractor V7", theme=gr.themes.Soft()) as gradio_app:
        gr.Markdown("# 📋 工業級零件規格高精度自動抽取系統 (V7)")
        gr.Markdown("> **極限準確度架構**：整合 Marker-PDF 解析流，底層採用 **Extraction + QA Critic 雙代理自我校準** 機制。")

        with gr.Row():
            with gr.Column(scale=1):
                file_input = gr.File(
                    label="上傳 Datasheet PDF（支援多選）",
                    file_types=[".pdf"],
                    file_count="multiple",
                )
                run_btn = gr.Button("🚀 開始執行高精度抽取與自我修正", variant="primary", size="lg")
                summary_box = gr.Textbox(label="執行摘要與校正日誌", lines=5, interactive=False)

        gr.Markdown("## 📊 規格比對報表 (連動數據看板)")
        
        with gr.Tabs():
            with gr.Tab("🌡️ 基礎與溫度資訊"):
                table1 = gr.Dataframe(
                    headers=["Part Number", "Minimum Operating Temperature(°C)", "Maximum Operating Temperature (°C)"],
                    datatype=["str", "number", "number"],
                    label="Table 1: Operating Temperature Range",
                    interactive=False
                )
            
            with gr.Tab("📏 機械外型尺寸"):
                table2 = gr.Dataframe(
                    headers=["Maximum Length (mm)", "Maximum Width (mm)", "Maximum Height (mm)", "PIN Number"],
                    datatype=["number", "number", "number", "number"],
                    label="Table 2: Physical Dimensions",
                    interactive=False
                )
            
            with gr.Tab("⚡ 電氣性能參數"):
                table3 = gr.Dataframe(
                    headers=["I_O 、 I_F (A)", "V_F(Forward Voltage) (V)", "V_RRM (V)", "I_R(Reverse Current)"],
                    datatype=["number", "str", "number", "str"],
                    label="Table 3: Electrical Specifications",
                    interactive=False
                )
                
            with gr.Tab("🔍 原始 JSON 數據"):
                json_box = gr.Code(label="JSON Raw Output", language="json", lines=20)

        run_btn.click(
            fn=gradio_extract_v7,
            inputs=[file_input],
            outputs=[summary_box, json_box, table1, table2, table3],
        )

    return gradio_app
