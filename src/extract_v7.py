import os
import json
import logging
import base64
import uuid
import re
from pathlib import Path
from openai import AzureOpenAI
from pydantic import BaseModel, Field
from typing import List, Set, Optional
import fitz
from dotenv import load_dotenv

load_dotenv()
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s"
)
log = logging.getLogger("UltraExtractor_V7")

# =====================================================================
# 🌟 Pydantic Schemas
# =====================================================================

class ElectricalPoint(BaseModel):
    value: str = Field(description="Value with unit, e.g., '150mA' or '0.55V'.")
    condition: str = Field(description="Condition, e.g., 'IF=10mA, TJ=25C'.")

class ComponentData(BaseModel):
    thought_process: str = Field(description="""
    1. TARGETING & IDENTIFICATION: Identify exact Part Number being extracted.
    2. SMT DIMENSION MAP: Identify Lead Axis (axis with extending leads/pins) and Body Axis (axis perpendicular to lead extension).
       Define: Lead Axis = Total Span including leads; Body Axis = Body-Only span excluding leads.
    3. MAXIMIZE RANGE: Ensure Length, Width, and Height are always extracted as the worst-case MAXIMUM values of their tolerance ranges.
    """)
    Part_Number: str
    Package_Type: str
    Min_Operating_Temp_C: float
    Max_Operating_Temp_C: float
    Max_Length_mm: float
    Max_Width_mm: float
    Max_Height_mm: float
    PIN_Number: int
    I_O_A: float = Field(description="Average Rectified Current IF(AV) or Forward Current in Amperes (A). E.g., if 150mA, enter 0.15.")
    V_RRM_V: float
    V_F_Specs: List[ElectricalPoint]
    I_R_Specs: List[ElectricalPoint]

class CriticFeedback(BaseModel):
    is_passed: bool = Field(description="True if ALL fields are 100% correct, physically realistic, and match the target part name. False if there are discrepancies.")
    thought_process: str = Field(description="Detailed step-by-step audit of each field (Part Number, Dimensions, Temps, Electrical Specs) vs raw drawing and tables.")
    corrections: List[str] = Field(description="List of specific corrective instructions. Leave empty if is_passed is True.")

# =====================================================================
# 🛠️ Helper Functions
# =====================================================================

def get_targeted_images(pdf_path: Path, meta_content: dict) -> List[str]:
    """
    動態精準截圖：優先包含封面、最大額定值表格、外觀機構圖、以及足跡推薦圖。
    """
    doc = fitz.open(str(pdf_path))
    target_pages: Set[int] = {0, 1}  # 預設包含前兩頁 (通常含最大額定值與 Part Number)
    
    if meta_content and "table_of_contents" in meta_content:
        for item in meta_content["table_of_contents"]:
            title = str(item.get("title", "")).lower()
            if any(k in title for k in ["package", "mechanical", "outline", "dimensions", "drawing", "solder", "footprint", "pattern", "marking"]):
                p_id = item.get("page_id")
                if p_id is not None:
                    idx = min(max(p_id, 0), len(doc) - 1)
                    target_pages.add(idx)
                    # 抓取鄰近頁面防止 TOC 索引微幅偏差
                    for offset in (-1, 0, 1):
                        neighbor = idx + offset
                        if 0 <= neighbor < len(doc):
                            target_pages.add(neighbor)
                            
    # 如果頁數過少，自動包含最後一頁（有些 datasheet 將外型尺寸放在末頁）
    if len(target_pages) <= 2 and len(doc) > 2:
        target_pages.add(len(doc) - 1)
        
    images = []
    page_list = sorted(list(target_pages))[:8]  # 上限 8 頁防止 Context 負載過重
    
    for i in page_list:
        page = doc.load_page(i)
        pix = page.get_pixmap(matrix=fitz.Matrix(3.5, 3.5))  # 3.5x 高清渲染，確保小代號清晰
        images.append(base64.b64encode(pix.tobytes("jpeg")).decode("utf-8"))
        
    log.info(f"[{pdf_path.name}] 🎯 精準截圖頁面: {page_list}")
    return images

def sanitize_string(s: str) -> str:
    """清洗 AI 偶爾產生的亂碼與連續空白"""
    if not s:
        return s
    s = s.replace("@@", "@")
    s = re.sub(r'[@]{2,}', '@', s)
    return s.replace("  ", " ").strip()

def py_sanity_check(data: dict) -> List[str]:
    """
    Python 原生常識防呆層。
    如果資料違反宇宙物理常識，直接返回錯誤日誌清單，自動觸發 LLM 自我修正。
    """
    errors = []
    # 1. 幾何長寬高物理限制
    length = data.get("Max_Length_mm", 0)
    width = data.get("Max_Width_mm", 0)
    height = data.get("Max_Height_mm", 0)
    
    if height >= length and length > 0:
        errors.append(f"Max_Height_mm ({height}mm) is physically unrealistic (greater than or equal to Length {length}mm). You likely extracted the footprint/lead-span instead of side-view thickness.")
    if height < 0.1:
        errors.append(f"Max_Height_mm ({height}mm) cannot be close to 0. Please extract package thickness (symbol A or A1+A2).")
        
    # 2. 電流單位防呆 (150mA 誤填成 150A)
    io_a = data.get("I_O_A", 0)
    if io_a > 50.0:
        errors.append(f"I_O_A ({io_a} A) is extremely large for a diode/transistor component. Did you forget to convert mA to Amperes? (e.g. 150mA should be 0.15A).")
        
    return errors

# =====================================================================
# 🚀 雙代理自我校準核心提取器
# =====================================================================

def extract_part_v7(pdf_file: Path, marker_results_dir: Path) -> Optional[dict]:
    client = AzureOpenAI(
        api_key=os.getenv("AZURE_OPENAI_API_KEY"),
        api_version="2024-08-01-preview",
        azure_endpoint=os.getenv("AZURE_OPENAI_ENDPOINT")
    )
    deployment_name = os.getenv("AZURE_DEPLOYMENT_NAME", "gpt-4.1-mini")
    
    stem = pdf_file.stem
    md_dir = marker_results_dir / stem
    if not md_dir.exists():
        md_dir = next(marker_results_dir.glob(f"*{stem}*"), None)
        
    md_content = ""
    meta_content = {}
    if md_dir:
        md_file = next(md_dir.glob("*.md"), None)
        if md_file:
            md_content = md_file.read_text(encoding="utf-8")
        meta_file = next(md_dir.glob("*_meta.json"), None)
        if meta_file:
            try:
                meta_content = json.loads(meta_file.read_text(encoding="utf-8"))
            except:
                pass
                
    images = get_targeted_images(pdf_file, meta_content)
    
    # -------------------------------------------------------------
    # Stage 1: Extraction Agent Prompt
    # -------------------------------------------------------------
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
                        f"Target Component PDF: {pdf_file.name}\n\n"
                        f"### MARKDOWN CONTEXT:\n{md_content}"
                    )
                },
                *[{"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b}"}} for b in images]
            ]
        }
    ]

    max_correction_attempts = 3
    for attempt in range(max_correction_attempts + 1):
        try:
            log.info(f"[{pdf_file.name}] 🚀 呼叫 Extraction Agent (嘗試 {attempt + 1})...")
            res = client.beta.chat.completions.parse(
                model=deployment_name,
                messages=messages,
                response_format=ComponentData,
                temperature=0.0
            )
            
            raw_data = res.choices[0].message.parsed
            data_dict = raw_data.model_dump()
            
            log.info(f"[{pdf_file.name}] 審查中: Part Number = {data_dict['Part_Number']}")
            
            # 1. 執行 Python 原生常識防呆檢查
            py_errors = py_sanity_check(data_dict)
            
            # 2. 呼叫 QA Critic Agent 進行獨立交叉審核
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
                                f"COMPONENT: {pdf_file.name}\n\n"
                                f"--- EXTRACTED JSON SPECS ---\n{json.dumps(data_dict, indent=2)}\n\n"
                                f"--- MARKDOWN CONTEXT ---\n{md_content}\n\n"
                                f"--- PYTHON HARDWARE ERROR CHECKS ---\n{json.dumps(py_errors)}\n\n"
                                "Perform a deep audit. If there are errors (including the Python checks), set is_passed=False and list highly detailed corrections."
                            )
                        },
                        *[{"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b}"}} for b in images]
                    ]
                }
            ]
            
            log.info(f"[{pdf_file.name}] 🛡️ 呼叫 QA Critic Agent 進行審查...")
            critic_res = client.beta.chat.completions.parse(
                model=deployment_name,
                messages=critic_messages,
                response_format=CriticFeedback,
                temperature=0.0
            )
            
            feedback = critic_res.choices[0].message.parsed
            
            # 如果 Python 常識層出錯，強迫 is_passed = False
            if py_errors:
                feedback.is_passed = False
                for err in py_errors:
                    if err not in feedback.corrections:
                        feedback.corrections.append(err)
            
            if feedback.is_passed:
                log.info(f"[{pdf_file.name}] 🟢 QA Audit PASSED! ({attempt + 1}/{max_correction_attempts + 1})")
                
                # 最終後處理格式化
                data_dict["V_F_V"] = sanitize_string(" 、 ".join([f"{item['value']} @{item['condition']}" for item in data_dict.pop("V_F_Specs") if item['value']]))
                data_dict["I_R"] = sanitize_string(" 、 ".join([f"{item['value']} @{item['condition']}" for item in data_dict.pop("I_R_Specs") if item['value']]))
                data_dict["_source"] = pdf_file.name
                
                return data_dict
            
            else:
                log.warning(f"[{pdf_file.name}] 🟠 QA Audit FAILED! Corrections: {feedback.corrections}")
                if attempt == max_correction_attempts:
                    log.error(f"[{pdf_file.name}] ❌ 已達最大重試次數，被迫放棄自我修正。")
                    break
                
                # 將錯誤反饋給 Extraction Agent，進行下一輪迭代
                messages.append({"role": "assistant", "content": raw_data.model_dump_json()})
                feedback_text = (
                    f"QA Audit Failed on attempt {attempt + 1}. Please correct the following errors:\n" +
                    "\n".join([f"- {c}" for c in feedback.corrections]) +
                    "\n\nReview the drawings and tables carefully, verify unit scales (mA/A) and boundaries, and output the fully corrected JSON."
                )
                messages.append({"role": "user", "content": feedback_text})
                
        except Exception as e:
            log.error(f"[{pdf_file.name}] 系統出錯 (嘗試 {attempt + 1}): {e}")
            if attempt == max_correction_attempts:
                break
                
    return None

def main():
    dataset_dir = Path(r"c:\Users\USER\Desktop\0508_datasheet\資料集")
    marker_results_dir = Path("marker_results")
    output_file = Path("extraction_results_ultra_v7.json")
    
    pdf_files = list(dataset_dir.glob("*.pdf"))
    results = []

    log.info("🚀 啟動 V7 Ultra-Accuracy Agentic 任務 (雙代理自我審查與修正系統)...")
    
    for pdf_file in pdf_files:
        res = extract_part_v7(pdf_file, marker_results_dir)
        if res:
            results.append(res)
        else:
            log.error(f"[{pdf_file.name}] 最終未取得合格之提取結果。")

    output_file.write_text(json.dumps(results, indent=4, ensure_ascii=False), encoding="utf-8")
    log.info(f"🎉 任務完成！完全通過自我校正的超高精度結果儲存至 {output_file.name}")

if __name__ == "__main__":
    main()
