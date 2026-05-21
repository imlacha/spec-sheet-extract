import json
import logging
import base64
import uuid
import re
import threading
from pathlib import Path
from openai import AzureOpenAI
from typing import List, Set, Optional, Tuple

import fitz

from src.config import (
    AZURE_OPENAI_API_KEY,
    AZURE_OPENAI_ENDPOINT,
    AZURE_OPENAI_API_VERSION,
    AZURE_DEPLOYMENT_NAME
)
from src.models import ComponentData, CriticFeedback

log = logging.getLogger("UltraExtractor.Core")

# =====================================================================
# 🛠️ Marker 延遲加載管理員 (Lazy Loader)
# =====================================================================
_converter = None
_marker_lock = threading.Lock()

def get_converter():
    """只有在真正需要運算時才加載 Marker，防止 FastAPI 啟動逾時"""
    global _converter
    if _converter is None:
        log.info("Lazy Loading: 正在初始化重型 Marker 模型（首次加載約需數秒）...")
        from marker.converters.pdf import PdfConverter
        from marker.models import create_model_dict
        model_dict = create_model_dict()
        _converter = PdfConverter(artifact_dict=model_dict)
        log.info("Marker 模型載入完成。")
    return _converter

# =====================================================================
# 🛠️ 輔助處理函式
# =====================================================================

def _run_marker(pdf_path: Path, work_dir: Path) -> Tuple[str, dict]:
    """將 PDF 轉成 Markdown + meta，優先讀取 pre-extracted 的快取結果，回傳 (md_text, meta_dict)"""
    # 優先從工作區的 marker_results 快取目錄尋找，避免載入重型 PyTorch/Marker 模型引發記憶體溢出 (OOM) 或 C++ 崩潰
    cache_dir = Path(__file__).resolve().parent.parent / "marker_results"
    stem = pdf_path.stem
    target_cache = cache_dir / stem
    if not target_cache.exists():
        # 模糊匹配
        target_cache = next(cache_dir.glob(f"*{stem}*"), None)

    if target_cache and target_cache.exists():
        log.info(f"[{pdf_path.name}] ⚡ 偵測到 pre-extracted 快取結果，直接載入快取以節省 RAM 並加速處理...")
        md_file = next(target_cache.glob("*.md"), None)
        meta_file = next(target_cache.glob("*_meta.json"), None)
        md_text = md_file.read_text(encoding="utf-8") if md_file else ""
        meta_dict = {}
        if meta_file:
            try:
                meta_dict = json.loads(meta_file.read_text(encoding="utf-8"))
            except Exception as e:
                log.warning(f"[{pdf_path.name}] 快取 meta.json 解析失敗: {e}")
        return md_text, meta_dict

    # 若無快取，才進入線程鎖載入真實模型轉換
    from marker.output import save_output
    out_dir = work_dir / pdf_path.stem
    out_dir.mkdir(parents=True, exist_ok=True)
    
    with _marker_lock:
        log.info(f"[{pdf_path.name}] 🔒 取得線程鎖，正在執行 Marker 轉換...")
        converter = get_converter()
        rendered = converter(str(pdf_path))
        save_output(rendered, str(out_dir), pdf_path.stem)
        log.info(f"[{pdf_path.name}] 🔓 釋放線程鎖，Marker 轉換完成。")

    md_text = ""
    meta_dict = {}

    md_file = next(out_dir.glob("*.md"), None)
    if md_file:
        md_text = md_file.read_text(encoding="utf-8")

    meta_file = next(out_dir.glob("*_meta.json"), None)
    if meta_file:
        try:
            meta_dict = json.loads(meta_file.read_text(encoding="utf-8"))
        except Exception as e:
            log.warning(f"[{pdf_path.name}] meta.json 解析失敗: {e}")

    return md_text, meta_dict



def get_targeted_images(pdf_path: Path, meta_content: dict) -> List[str]:
    """
    動態精準截圖：優先包含封面、最大額定值表格、外觀機構圖、以及足跡推薦圖。
    """
    doc = fitz.open(str(pdf_path))
    target_pages: Set[int] = {0, 1}
    
    if meta_content and "table_of_contents" in meta_content:
        for item in meta_content["table_of_contents"]:
            title = str(item.get("title", "")).lower()
            if any(k in title for k in ["package", "mechanical", "outline", "dimensions", "drawing", "solder", "footprint", "pattern", "marking"]):
                p_id = item.get("page_id")
                if p_id is not None:
                    idx = min(max(p_id, 0), len(doc) - 1)
                    target_pages.add(idx)
                    for offset in (-1, 0, 1):
                        neighbor = idx + offset
                        if 0 <= neighbor < len(doc):
                            target_pages.add(neighbor)
                            
    if len(target_pages) <= 2 and len(doc) > 2:
        target_pages.add(len(doc) - 1)
        
    images = []
    page_list = sorted(list(target_pages))[:8]
    
    for i in page_list:
        page = doc.load_page(i)
        pix = page.get_pixmap(matrix=fitz.Matrix(3.5, 3.5))
        images.append(base64.b64encode(pix.tobytes("jpeg")).decode("utf-8"))
        
    log.info(f"[{pdf_path.name}] 🎯 定位並高清渲染頁面: {page_list}")
    return images


def sanitize_string(s: str) -> str:
    """清洗 AI 偶爾產生的 @@ 亂碼與多餘空白"""
    if not s:
        return s
    s = s.replace("@@", "@")
    s = re.sub(r'[@]{2,}', '@', s)
    return s.replace("  ", " ").strip()


def py_sanity_check(data: dict) -> List[str]:
    """Python 原生常識防呆層"""
    errors = []
    length = data.get("Max_Length_mm", 0)
    width = data.get("Max_Width_mm", 0)
    height = data.get("Max_Height_mm", 0)
    
    if height >= length and length > 0:
        errors.append(f"Max_Height_mm ({height}mm) 幾何比例不合理（大於或等於長度 {length}mm）。您可能抓到了 Footprint 或引腳外擴，而非側視圖本體厚度。")
    if height < 0.1:
        errors.append(f"Max_Height_mm ({height}mm) 趨近於 0，顯然錯誤。請選取本體厚度 (A 或 A1+A2)。")
        
    io_a = data.get("I_O_A", 0)
    if io_a > 50.0:
        errors.append(f"I_O_A ({io_a} A) 電流對於常規二極體元件過大。您是否忘記將 mA 轉換為 A？（例如 150mA 應寫為 0.15A）。")
        
    return errors


# =====================================================================
# 🚀 核心雙代理抽取流程
# =====================================================================

def process_single_pdf(pdf_path: Path, work_dir: Path) -> dict:
    """
    V7 核心高精度處理單個 PDF。
    Marker 轉換 -> 精準截圖 -> 雙代理自我校準 Loop -> 回傳結果
    """
    log.info(f"═══ 開始處理: {pdf_path.name} ═══")
    
    # Step 1: Marker 轉換
    try:
        md_text, meta_dict = _run_marker(pdf_path, work_dir)
    except Exception as e:
        log.error(f"[{pdf_path.name}] Marker 轉換失敗: {e}")
        return {"_source": pdf_path.name, "_error": f"Marker failed: {e}"}

    # Step 2: 定位精準截圖
    try:
        images = get_targeted_images(pdf_path, meta_dict)
    except Exception as e:
        log.error(f"[{pdf_path.name}] 截圖失敗: {e}")
        return {"_source": pdf_path.name, "_error": f"Screenshot failed: {e}"}

    # Step 3: 呼叫 Azure OpenAI
    client = AzureOpenAI(
        api_key=AZURE_OPENAI_API_KEY,
        api_version=AZURE_OPENAI_API_VERSION,
        azure_endpoint=AZURE_OPENAI_ENDPOINT
    )
    
    extraction_prompt = """You are a SENIOR HARDWARE DESIGN ARCHITECT.
Your mission is to extract electrical & mechanical specifications with 100% precision.

### SPECIFIC INSTRUCTIONS FOR HIGH ACCURACY:
1. **PART NUMBER MATCHING**: Look at the PDF file name and verify you are extracting the specs for that exact model. Sometimes a datasheet contains multiple parts (e.g. BAS16, BAV99). Check columns and notes carefully to avoid mixing up specs!

2. **UNIVERSAL SMT DIMENSIONING RULES (NO PACKAGE HARDCODING)**:
   To ensure the extracted package dimensions (Length, Width, Height) are 100% correct, you must use physical, generalized geometric reasoning:
   
   - **Step A: Identify Lead Axis vs. Body Axis**:
     * Inspect the mechanical drawing and pin configuration.
     * **Lead Axis**: The axis along which the metal pins/leads extend outwards from the component body (e.g., in SOT-23, pins extend out along the width direction; in SOD-123/SOD-323/TO-277/MSBL, lead bands/pins extend out along the length direction).
     * **Body Axis**: The axis perpendicular to lead extension where no leads extend past the package body boundary (e.g., in SOT-23, body length direction; in SOD-123/SOD-323/TO-277/MSBL, body width direction).
     * **Leadless Packages (DFN, passive chip, etc.)**: For leadless packages, both axes represent the physical boundaries of the package body.
     
   - **Step B: Apply SMT Dimension Mapping**:
     * **For Lead Axis**: The dimension must **ALWAYS include the leads (Total Span including leads)** (typically symbol E, HE, L, etc. in drawing tables).
     * **For Body Axis**: The dimension must **ALWAYS be the body-only span, excluding lead extension** (typically symbol D, E, W, etc. in drawing tables).
     * **For Height**: Always extract the **side-view total thickness/height** of the package above the board (typically symbol A or H).
     
   - **Step C: Worst-Case Tolerance Maximization (Always Maximize)**:
     * In the mechanical dimension table, there are typically Min, Nominal, and Max values for each dimension.
     * You must **ALWAYS extract the MAXIMUM (Max) value** of the tolerance range to satisfy worst-case physical PCB layout and mechanical clearance requirements.
     * E.g., if body width is given as '1.40 - 1.80 mm', output '1.80'. If height is '0.80 - 1.00 mm', output '1.00'.
     * If a drawing lists only nominal or typical, use that value.

3. **STRICT EXCLUSIONS & PRECISION CALIBRATIONS**:
   - **CARRIER TAPE & REEL EXCLUSION**: NEVER extract component dimensions from tables describing carrier tape, packaging, pocket specifications, or tape/reel outlines. If a table contains symbols like Ao, Bo, Ko, P, P0, P1, W, or values like 3.99, 1.85, 1.62 (pocket dimension for SOD-123), IGNORE IT! Component dimensions must ONLY come from the Component Mechanical/Package Outline drawing and its associated tolerance table.
   - **NOMINAL TITLE & HEADER EXCLUSION**: Ignore any nominal body dimensions listed in headers, titles, or subtitles of the datasheet (e.g., `SOD-323 1.70x1.25x0.85` or `SOD-123 3.55x1.60x1.15`). ALWAYS perform the worst-case maximization using the detailed mechanical drawing table (e.g., Length HE=2.7 max, Width E=1.35 max, Height A=1.0 max for SOD-323).
   - **MATHEMATICAL TOLERANCE ADDITION**: If the mechanical table lists dimensions in a nominal ± tolerance format (e.g. `1.55 ± 0.1` mm, `0.80 ± 0.1` mm, `0.65 ± 0.1` mm), you MUST mathematically add the tolerance (`Nominal + Tolerance`) to get the absolute worst-case maximum value (e.g., Length = 1.65, Width = 0.90, Height = 0.75). Do NOT directly output the nominal value!
   - **SOT-23 / SOT-323 STANDARDS**:
     * **SOT-23**: Length (body length, no pins) is typically 2.8 to 3.0 mm (Max = 3.0 mm). Width (total span including lead pins) is typically 2.1 to 2.5 mm (Max = 2.5 mm). Height is typically 1.0 to 1.15 mm (Max = 1.1 or 1.15 mm). Thus SOT-23 Length Max (3.0) > Width Max (2.5). Do not confuse them or swap them!
     * **SOT-323**: A smaller, near-square package. Length (body length, no pins) is typically 1.8 to 2.2 mm (Max = 2.2 mm). Width (total span including lead pins) is typically 2.0 to 2.2 mm (Max = 2.2 mm). Height is typically 0.8 to 1.0 mm (Max = 1.0 mm). Both Length Max and Width Max are 2.2 mm! Do not output nominal body width (1.25 mm) or height (0.9 mm) for SOT-323.
   - **TO-277 & DFN HEIGHT SYMBOL**: In TO-277 and DFN packages, package height/thickness is the vertical dimension perpendicular to the board, typically labeled as **A** or **H** (typically 1.1 to 1.2 mm max, e.g. 1.2 mm). NEVER confuse it with symbol **b** or **b1** or **B** (which refers to lead/body pin widths, e.g. 1.70 to 1.90 mm max, or 1.9 mm). Confusing B with height is a critical error!

4. **ELECTRICAL SPECS**:
   - Average Rectified Current (I_O_A): This is IF(AV) or IO. Always convert to Amperes (e.g. 150mA -> 0.15, 200mA -> 0.2). Do not confuse with surge current IFSM!
   - Temperature Range: Locate Junction Temp (TJ) and Storage Temp (Tstg) in 'Absolute Maximum Ratings'. Standard is usually -55 to +150C or +175C.
   - **COMPLETE VF & IR ARRAY EXTRACTION**: You MUST extract ALL rows and all test conditions from the Forward Voltage (VF) and Reverse Leakage Current (IR) electrical tables (e.g., VF at all forward currents like 1mA, 10mA, 50mA, 100mA, 150mA, etc.). Missing rows or conditions will fail validation. Extract every single row/condition listed in the datasheet tables and add them into the `V_F_Specs` and `I_R_Specs` arrays!
"""

    messages = [
        {"role": "system", "content": extraction_prompt},
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": (
                        f"Target Component PDF: {pdf_path.name}\n\n"
                        f"### MARKDOWN CONTEXT:\n{md_text}"
                    )
                },
                *[{"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b}"}} for b in images]
            ]
        }
    ]

    max_correction_attempts = 3
    data_dict = {}
    
    for attempt in range(max_correction_attempts + 1):
        try:
            log.info(f"[{pdf_path.name}] 🚀 呼叫 Extraction Agent (嘗試 {attempt + 1})...")
            res = client.beta.chat.completions.parse(
                model=AZURE_DEPLOYMENT_NAME,
                messages=messages,
                response_format=ComponentData,
                temperature=0.0
            )
            
            raw_data = res.choices[0].message.parsed
            data_dict = raw_data.model_dump()
            
            # 1. Python 原生防呆
            py_errors = py_sanity_check(data_dict)
            
            # 2. QA Critic 獨立審查
            critic_messages = [
                {
                    "role": "system",
                    "content": (
                        "You are the LEAD QA HARDWARE ENGINEER.\n"
                        "Your job is to strictly audit the extracted JSON specs against the raw PDF content (Markdown + Images).\n"
                        "Verify the following rules strictly:\n"
                        "1. CARRIER TAPE & REEL EXCLUSION: Double check that Length, Width, and Height dimensions are NOT extracted from carrier tape, reel, packaging, or pocket tables (symbols Ao, Bo, Ko, P, P0, P1, W or values like 3.99, 1.85, 1.62). Those represent the packaging tape, not the component itself!\n"
                        "2. NOMINAL TITLE & HEADER EXCLUSION: Check that nominal body sizes from the header title (e.g. SOD-323 1.70x1.25x0.85, or SOD-123 3.55x1.60x1.15) were NOT extracted. Ensure worst-case MAXIMUM values from the mechanical outline table are used instead!\n"
                        "3. MATHEMATICAL TOLERANCE ADDITION: If dimensions are given in 'Nominal ± Tolerance' format (e.g., '1.55±0.1', '0.80±0.1', '0.65±0.1'), the Max value must be mathematically calculated as 'Nominal + Tolerance' (e.g., Length = 1.65, Width = 0.90, Height = 0.75). Check this math!\n"
                        "4. SOT-23 / SOT-323 GEOMETRY CALIBRATION:\n"
                        "   - SOT-23: Length Max = 3.0 mm (body axis), Width Max = 2.5 mm (lead axis). Ensure Length > Width.\n"
                        "   - SOT-323: Length Max = 2.2 mm, Width Max = 2.2 mm, Height Max = 1.0 mm. Ensure both Length and Width are exactly 2.2 mm and not smaller body/nominal values.\n"
                        "5. TO-277 & DFN HEIGHT: For TO-277 and DFN packages, ensure height/thickness is the vertical dimension perpendicular to the board (symbol A or H, typically 1.1 to 1.2 mm max). Ensure it was NOT confused with symbol b, b1, or B (which represents lead widths, e.g. 1.70 to 1.90 mm).\n"
                        "6. COMPLETE VF & IR ARRAYS: Audit the Forward Voltage (VF) and Reverse Leakage (IR) arrays. Ensure ALL rows/test conditions listed in the electrical tables are completely extracted, not just the first or a single row!\n"
                        "7. IO current unit errors: Verify that IO is in Amperes (A), and mA has been converted correctly (e.g., 150mA -> 0.15A).\n"
                        "8. Part Number Matching: Ensure all specifications correspond to the exact target part number of the datasheet.\n"
                    )
                },
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                f"COMPONENT: {pdf_path.name}\n\n"
                                f"--- EXTRACTED JSON SPECS ---\n{json.dumps(data_dict, indent=2)}\n\n"
                                f"--- MARKDOWN CONTEXT ---\n{md_text}\n\n"
                                f"--- PYTHON HARDWARE ERROR CHECKS ---\n{json.dumps(py_errors)}\n\n"
                                "Perform a deep audit. If there are errors (including the Python checks), set is_passed=False and list highly detailed corrections."
                            )
                        },
                        *[{"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b}"}} for b in images]
                    ]
                }
            ]
            
            log.info(f"[{pdf_path.name}] 🛡️ 呼叫 QA Critic Agent 進行審查...")
            critic_res = client.beta.chat.completions.parse(
                model=AZURE_DEPLOYMENT_NAME,
                messages=critic_messages,
                response_format=CriticFeedback,
                temperature=0.0
            )
            
            feedback = critic_res.choices[0].message.parsed
            
            # 灌入 Python 防呆層錯誤
            if py_errors:
                feedback.is_passed = False
                for err in py_errors:
                    if err not in feedback.corrections:
                        feedback.corrections.append(err)
            
            if feedback.is_passed:
                log.info(f"[{pdf_path.name}] 🟢 QA 審查通過！歷時 {attempt + 1} 次迭代。")
                
                # 格式化輸出對齊
                data_dict["V_F_V"] = sanitize_string(" 、 ".join([f"{item['value']} @{item['condition']}" for item in data_dict.pop("V_F_Specs", []) if item['value']]))
                data_dict["I_R"] = sanitize_string(" 、 ".join([f"{item['value']} @{item['condition']}" for item in data_dict.pop("I_R_Specs", []) if item['value']]))
                data_dict["_source"] = pdf_path.name
                
                return data_dict
            
            else:
                log.warning(f"[{pdf_path.name}] 🟠 QA 審查未通過！指示：{feedback.corrections}")
                if attempt == max_correction_attempts:
                    log.error(f"[{pdf_path.name}] ❌ 已達最大修正重試限制。")
                    break
                
                # 將修正反饋加入對話，進入下一輪
                messages.append({"role": "assistant", "content": raw_data.model_dump_json()})
                feedback_text = (
                    f"QA Audit Failed on attempt {attempt + 1}. Please correct the following errors:\n" +
                    "\n".join([f"- {c}" for c in feedback.corrections]) +
                    "\n\nReview the drawings and tables carefully, verify unit scales (mA/A) and boundaries, and output the fully corrected JSON."
                )
                messages.append({"role": "user", "content": feedback_text})
                
        except Exception as e:
            log.error(f"[{pdf_path.name}] 雙代理迭代出錯 (嘗試 {attempt + 1}): {e}")
            if attempt == max_correction_attempts:
                break
                
    # 萬一最終失敗，降級回傳格式化後的半成品
    if data_dict:
        data_dict["V_F_V"] = sanitize_string(" 、 ".join([f"{item['value']} @{item['condition']}" for item in data_dict.pop("V_F_Specs", []) if item.get('value')]))
        data_dict["I_R"] = sanitize_string(" 、 ".join([f"{item['value']} @{item['condition']}" for item in data_dict.pop("I_R_Specs", []) if item.get('value')]))
        data_dict["_source"] = pdf_path.name
        data_dict["_error"] = "Passed retry limit without green-light audit"
        return data_dict
        
    return {"_source": pdf_path.name, "_error": "Extraction fully failed"}
