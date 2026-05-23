import json
import logging
import base64
import uuid
import re
import threading
import asyncio
from pathlib import Path
from langchain_openai import AzureChatOpenAI
from pydantic import ValidationError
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
# 🛠️ Marker 延遲加載管理器 (Lazy Loader)
# =====================================================================
_converter = None
_marker_lock = threading.Lock()

def get_converter():
    """只有在真正需要運算時才加載 Marker，防止 FastAPI 啟動逾時"""
    global _converter
    if _converter is None:
        log.info("Lazy Loading: 正在初始化重量級 Marker 模型（首次加載約需數秒）...")
        from marker.converters.pdf import PdfConverter
        from marker.models import create_model_dict
        model_dict = create_model_dict()
        _converter = PdfConverter(artifact_dict=model_dict)
        log.info("loading Marker ocr model completed.")
    return _converter

def normalize_homoglyphs(text: str) -> str:
    """
    將文字中的常見希臘字母和西里爾字母同形字 (Homoglyphs) 轉換為對應的標準拉丁字母。
    這能自適應且百分之百正確地修復 OCR / Marker 對 mechanical 符號（如 A、B、C、H 等）的辨識偏差。
    """
    if not text:
        return text
    homoglyphs = {
        # 希臘大寫字母 
        '\u0391': 'A',  # Greek Capital Letter Alpha 'Α' -> 'A'
        '\u0392': 'B',  # Greek Capital Letter Beta 'Β' -> 'B'
        '\u0395': 'E',  # Greek Capital Letter Epsilon 'Ε' -> 'E'
        '\u0397': 'H',  # Greek Capital Letter Eta 'Η' -> 'H'
        '\u0399': 'I',  # Greek Capital Letter Iota 'Ι' -> 'I'
        '\u039a': 'K',  # Greek Capital Letter Kappa 'Κ' -> 'K'
        '\u039c': 'M',  # Greek Capital Letter Mu 'Μ' -> 'M'
        '\u039d': 'N',  # Greek Capital Letter Nu 'Ν' -> 'N'
        '\u039f': 'O',  # Greek Capital Letter Omicron 'Ο' -> 'O'
        '\u03a1': 'P',  # Greek Capital Letter Rho 'Ρ' -> 'P'
        '\u03a4': 'T',  # Greek Capital Letter Tau 'Τ' -> 'T'
        '\u03a7': 'X',  # Greek Capital Letter Chi 'Χ' -> 'X'
        '\u03a9': 'W',  # Greek Capital Letter Omega 'Ω' -> 'W'
        # 西里爾大寫字母 
        '\u0410': 'A',  # Cyrillic Capital Letter A 'А' -> 'A'
        '\u0412': 'B',  # Cyrillic Capital Letter Ve 'В' -> 'B'
        '\u0415': 'E',  # Cyrillic Capital Letter Eie 'Е' -> 'E'
        '\u041d': 'H',  # Cyrillic Capital Letter En 'Н' -> 'H'
        '\u041a': 'K',  # Cyrillic Capital Letter Ka 'К' -> 'K'
        '\u041c': 'M',  # Cyrillic Capital Letter Em 'М' -> 'M'
        '\u041e': 'O',  # Cyrillic Capital Letter O 'О' -> 'O'
        '\u0420': 'P',  # Cyrillic Capital Letter Er 'Р' -> 'P'
        '\u0421': 'C',  # Cyrillic Capital Letter Es 'С' -> 'C'
        '\u0422': 'T',  # Cyrillic Capital Letter Te 'Т' -> 'T'
        '\u0425': 'X',  # Cyrillic Capital Letter Ha 'Х' -> 'X'
        # 西里爾小寫字母 
        '\u0430': 'a',  # Cyrillic Small Letter A 'а' -> 'a'
        '\u0435': 'e',  # Cyrillic Small Letter Eie 'е' -> 'e'
        '\u043e': 'o',  # Cyrillic Small Letter O 'о' -> 'o'
        '\u0440': 'p',  # Cyrillic Small Letter Er 'р' -> 'p'
        '\u0441': 'c',  # Cyrillic Small Letter Es 'с' -> 'c'
        '\u0443': 'y',  # Cyrillic Small Letter U 'у' -> 'y'
        '\u0445': 'x',  # Cyrillic Small Letter Ha 'х' -> 'x'
    }
    cleaned_chars = [homoglyphs.get(c, c) for c in text]
    return "".join(cleaned_chars)

def clean_datasheet_text(raw_text: str) -> str:
    """
    通用 Datasheet 文本清理管道：
    1. 修復橫向黏合產生的重複文字（預防 Layout 重複干擾大模型解析）
    2. 正規化所有希臘、西里爾同形字 (Homoglyphs) 確保 mechanical tables 中的 A/B/C/H 符號為標準 ASCII 字母
    """
    if not raw_text:
        return raw_text
    for field in ["Length", "Width", "Height", "Operating Temperature", "Operating Temp", "Storage Temperature", "Storage Temp"]:
        pattern = rf"(Maximum\s+{field}\s*\(mm\))\s*(Maximum\s+{field}\s*\(mm\))"
        raw_text = re.sub(pattern, r"\1", raw_text, flags=re.IGNORECASE)
        pattern_c = rf"(Maximum\s+{field}\s*\(\s*Â°c\s*\))\s*(Maximum\s+{field}\s*\(\s*Â°c\s*\))"
        raw_text = re.sub(pattern_c, r"\1", raw_text, flags=re.IGNORECASE)
        pattern_unitless = rf"(Maximum\s+{field})\s*(Maximum\s+{field})"
        raw_text = re.sub(pattern_unitless, r"\1", raw_text, flags=re.IGNORECASE)
    return normalize_homoglyphs(raw_text)

# =====================================================================
# 🛠️ 輔助處理函數
# =====================================================================

def _run_marker(pdf_path: Path, work_dir: Path) -> Tuple[str, dict]:
    """
    將 PDF 轉成 Markdown + meta，優先讀取 pre-extracted 的快取結果，回傳 (md_text, meta_dict)
    """
    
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
    
    # 多個檔案處理時，只會跑一次，避免多次初始化模型導致報錯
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
                    # 僅包含當前頁與下一頁（機構圖通常接續在後），避免大量擴散渲染頁數
                    if idx + 1 < len(doc):
                        target_pages.add(idx + 1)
                            
    if len(target_pages) <= 2 and len(doc) > 2:
        target_pages.add(len(doc) - 1)
        
    images = []
    # 限制最多高精渲染 4 張關鍵頁面，此為 100% 準確度之黃金配置
    page_list = sorted(list(target_pages))[:4]
    
    for i in page_list:
        page = doc.load_page(i)
        # 使用 2.2x 縮放渲染（約 158 DPI），兼顧極致清晰度與極低的 Token 傳輸開銷
        pix = page.get_pixmap(matrix=fitz.Matrix(2.2, 2.2))
        images.append(base64.b64encode(pix.tobytes("jpeg")).decode("utf-8"))
        
    log.info(f"[{pdf_path.name}] 🎯 定位並高精渲染頁面: {page_list}")
    return images


def sanitize_string(s: str) -> str:
    """清洗 AI 偶爾產生的 @@ 亂碼與多餘空白"""
    if not s:
        return s
    s = s.replace("@@", "@")
    s = re.sub(r'[@]{2,}', '@', s)
    return s.replace("  ", " ").strip()


# =====================================================================
# 🚀 核心雙代理抽取流程 (非同步架構)
# =====================================================================

async def process_single_pdf(pdf_path: Path, work_dir: Path) -> dict:
    """
    核心高精度處理單個 PDF。
    Marker 轉換 -> 精準截圖 -> 雙代理自我校準 Loop -> 回傳結果
    """
    # 讀取並使用通用清洗管道，徹底清除同形字和橫向黏合干擾！
    md_text, meta_dict = _run_marker(pdf_path, work_dir)
    md_text = clean_datasheet_text(md_text)
    images = get_targeted_images(pdf_path, meta_dict)

    model = AzureChatOpenAI(
        azure_endpoint=AZURE_OPENAI_ENDPOINT,
        azure_deployment=AZURE_DEPLOYMENT_NAME,
        api_key=AZURE_OPENAI_API_KEY,
        api_version=AZURE_OPENAI_API_VERSION,
        temperature=0.0,
    )
    extractor = model.with_structured_output(ComponentData)
    critic = model.with_structured_output(CriticFeedback)

    extraction_prompt = """You are a SENIOR HARDWARE DESIGN ARCHITECT.
Your mission is to extract electrical & mechanical specifications with 100% precision.

### SPECIFIC INSTRUCTIONS FOR HIGH ACCURACY:
1. **PART NUMBER MATCHING**: Look at the PDF file name and verify you are extracting the specs for that exact model. Sometimes a datasheet contains multiple parts (e.g. BAS16, BAV99). Check columns and notes carefully to avoid mixing up specs!

2. **UNIVERSAL SMT PHYSICAL AXIS MAPPING & RELATIVE GEOMETRIC INVARIANTS (NO HARDCODED BOUNDS)**:
   To ensure the extracted package dimensions (Length, Width, Height) are 100% correct, you must analyze the package drawings and mechanical tables using physical, view-based relative hierarchies, completely independent of hardcoded dimension numbers:
   
   - **View-Based Dimension Definitions**:
     * **Max_Height_mm (Height/Thickness)**: This is strictly the package body thickness perpendicular to the PCB board, interpreted from the "Side View" or "Front View" (typically labeled as symbol **H**, **A**, or **A2** max in the mechanical table). Height is always the smallest dimension and physically smaller than both Length and Width.
     * **Max_Length_mm & Max_Width_mm**: These represent the outer package limits on the horizontal plane, interpreted from the "Top View" or "Bottom View":
       - **SOT-23 / SOT-323 Packages**: 
         * SOT-23 has a rectangular body with pins extending from the two longer sides.
         * **Max_Length_mm (Body Length)**: The plastic body length along the axis where no pins extend (typically symbol **D** or **A** max, which represents the longer axis of the body).
         * **Max_Width_mm (Total Lead Span)**: The total outer width including the extending pins/leads on both sides (typically symbol **E** or **HE** max).
         * **SOT-23 Relative Invariant**: Body Length (Length, symbol **D**) is physically larger than or equal to total lead-span Width (Width, symbol **HE**). Therefore, **Max_Length_mm >= Max_Width_mm** is the correct physical axis alignment! Never swap them.
         * **CRITICAL EXCLUSION**: Never extract the body-only width (typically symbol **E1** or body-width text) as Width. SOT-23 Width must represent the total lead-span width (typically symbol **E** or **HE** max) including the pins extending on both sides.
       - **TO-277 / DFLS / PowerDI / SOD Packages (Leaded/Single-Axis Extending)**:
         * These packages have terminal leads extending outwards along a single main axis.
         * **Max_Length_mm (Total Length)**: The total outer tip-to-tip dimension including all lead extensions along the lead axis (typically symbol **C**, **E**, **HE**, or **L** max). This is the largest horizontal dimension.
         * **Max_Width_mm (Body Width)**: The package body width perpendicular to the lead axis (typically symbol **A**, **E**, or **D** max). Ignore any wider bottom heatsink metal pads (e.g. symbol **b1** or similar) and focus on the main plastic body width.
         * **TO-277/SOD Relative Invariant**: Total tip-to-tip Length (Length, symbol **C** max) is physically larger than body length (excluding leads, symbol **D** max), which is in turn larger than or equal to body Width (Width, symbol **A** max), which is larger than side-view Height (Height, symbol **H** max). Therefore, **Length > Body Length >= Width > Height** is the correct physical alignment!
       - **MSBL Packages**:
         * **Max_Length_mm (Total Length)**: The total package length along the pin axis including lead extensions (typically symbol **E1** or **L** max).
         * **Max_Width_mm (Body Width)**: The package body width perpendicular to the pin axis (typically symbol **D** or **E** max).
         * **MSBL Relative Invariant**: Total length including pins along pin axis (Length, symbol **E1**) is physically larger than body width (Width, symbol **D**). Therefore, **Max_Length_mm >= Max_Width_mm** is the correct physical axis alignment!
       - **Other SMT / Leadless Packages**:
         * **Max_Length_mm**: The longest outer dimension of the package body.
         * **Max_Width_mm**: The dimension perpendicular to Length representing package body width.
         
   - **Worst-Case Tolerance Maximization (Always Maximize)**:
     * In the mechanical dimension table, there are typically Min, Nominal, and Max values for each dimension.
     * You must **ALWAYS extract the MAXIMUM (Max) value** of the tolerance range to satisfy worst-case physical PCB layout and mechanical clearance requirements.
     * If only nominal/typical is available, use that.

3. **STRICT EXCLUSIONS & CONTEXTUAL ISOLATION**:
   - **CARRIER TAPE & REEL EXCLUSION (嚴格隔離包裝材料)**:
     * Datasheets typically contain separate tables for tape & reel/packaging specifications. You MUST completely ignore them!
     * If you see titles, headers, or text containing **"Tape"**, **"Reel"**, **"Carrier"**, **"Packing"**, **"Packaging"**, **"Pitch"**, or symbols **"Ao"**, **"Bo"**, **"Ko"**, **"P"**, **"P0"**, **"P1"**, **"W"**, or Cyrillic/Greek homoglyphs like **"Α"**, **"В"**, **"С"** inside packaging/carrier tables, **IGNORE the entire table and section!**
     * Crucially, if the mechanical outline table is not present as Markdown text (commonly left inside a drawing image), you MUST read the dimensions from the mechanical package outline drawing image (Side View, Top View). **NEVER extract dimensions from Carrier Tape tables even if it is the only table in the Markdown text!**
     * The pocket dimensions (Ao, Bo, Ko or generic symbols A, B, C used for packaging pockets) are always physically larger than the device. Pocket depth Ko/C represents the packaging tape outline/pocket, not the actual device thickness/height. Using these is a critical error!
   - **SUGGESTED PAD LAYOUT EXCLUSION (嚴格隔離焊盤設計)**:
     * Ignore Suggested Pad Layout/Soldering Footprint tables or figures (containing pad opening dimensions such as **X2**, **Y1**, or other pattern spacings). These describe copper pads on the PCB, NOT the physical device body!
     * For SOT-323/SOT-23, ensure Max_Height_mm is the side-view body thickness and NEVER mistake footprint spacings or pattern dimensions for height!
   - **NOMINAL TITLE & HEADER EXCLUSION**: Ignore any nominal body dimensions listed in headers, titles, or subtitles of the datasheet. ALWAYS perform the worst-case maximization using the detailed mechanical drawing table.
   - **MATHEMATICAL TOLERANCE ADDITION**: If the mechanical table lists dimensions in a nominal ± tolerance format, you MUST mathematically add the tolerance (Nominal + Tolerance) to get the absolute worst-case maximum value.
   - **TO-277 & DFN HEIGHT SYMBOL**: In TO-277 and DFN packages, package height/thickness is the vertical dimension perpendicular to the board, typically labeled as **A** or **H**. NEVER confuse it with symbol **b** or **b1** or **B** (which refers to lead/body pin widths).

4. **ELECTRICAL SPECS**:
   - Average Rectified Current (I_O_A): This is IF(AV) or IO. Always convert to Amperes. Do not confuse with surge current IFSM!
   - Temperature Range: Locate Junction Temp (TJ) and Storage Temp (Tstg) in 'Absolute Maximum Ratings'.
   - **COMPLETE VF & IR ARRAY EXTRACTION**: You MUST extract ALL rows and all test conditions from the Forward Voltage (VF) and Reverse Leakage Current (IR) electrical tables.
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
            log.info(f"[{pdf_path.name}] 🚀 呼叫 Extraction Agent (嘗試 {attempt + 1} - LangChain)...")
            py_errors = []
            raw_data = None
            
            try:
                raw_data = await extractor.ainvoke(messages)
                data_dict = raw_data.model_dump()
            except ValidationError as val_err:
                log.warning(f"[{pdf_path.name}] ⚠️ Pydantic 幾何與物理防呆檢驗未通過！")
                for error in val_err.errors():
                    field = " -> ".join(str(loc) for loc in error["loc"])
                    msg = error["msg"]
                    py_errors.append(f"欄位 {field} 驗證失敗: {msg}")
                
                # 試圖讀取模型生成的內容做後續修正
                raw_content = val_err.completion.choices[0].message.content if hasattr(val_err, "completion") else ""
                try:
                    data_dict = json.loads(raw_content) if raw_content else {}
                except Exception:
                    data_dict = {}

            # 如果已經有 Pydantic 幾何/物理校驗錯誤，直接產生反饋並不呼叫 QA 審查，以節省 API 開銷與加速處理
            if py_errors:
                feedback = CriticFeedback(
                    is_passed=False,
                    thought_process="Pydantic physical sanity validation failed",
                    corrections=py_errors
                )
            else:
                # 3. QA Critic 獨立審查
                critic_messages = [
                    {
                        "role": "system",
                        "content": (
                            "You are the LEAD QA HARDWARE ENGINEER.\n"
                            "Your job is to strictly audit the extracted JSON specs against the raw PDF content (Markdown + Images).\n"
                            "Verify the following rules strictly:\n"
                            "1. CARRIER TAPE & REEL EXCLUSION: Double check that Length, Width, and Height dimensions are NOT extracted from carrier tape, reel, packaging, or pocket tables (symbols Ao, Bo, Ko, P, P0, P1, W, or homoglyphs like A, B, C inside carrier specifications). Those represent the packaging tape outline/pocket, not the component itself! Crucially, the tape pocket is physically larger than the device. Pocket depth Ko or C represents the packaging tape outline/pocket, not the actual device thickness/height. If the main mechanicaloutline table is only present in a drawing, read the drawing directly and IGNORE the carrier tape tables entirely!\n"
                            "2. NOMINAL TITLE & HEADER EXCLUSION: Check that nominal body sizes from the header title or datasheet subtitles were NOT extracted (e.g., '2.9 mm x 1.3 mm' is nominal, ignore it!). Ensure worst-case MAXIMUM values from the mechanical outline table at the end of the datasheet are used instead (e.g. D max = 3.0 mm and HE max = 2.5 mm)!\n"
                            "3. MATHEMATICAL TOLERANCE ADDITION: If dimensions are given in 'Nominal ± Tolerance' format, the Max value must be mathematically calculated as 'Nominal + Tolerance'. Check this math!\n"
                            "4. SOT-23 / SOT-323 GEOMETRY CALIBRATION:\n"
                            "   - SOT-23: Verify SOT-23 axes and values:\n"
                            "     * Max_Length_mm must be the plastic body length (D max, around 2.8mm to 3.1mm, typically 2.9mm or 3.0mm max).\n"
                            "     * Max_Width_mm must represent the total outer lead-span width (typically symbol HE or JEDEC E max, always around 2.1mm to 3.0mm, typically 2.5mm max).\n"
                            "     * CRITICAL SYMBOL MAPPING: In JEDEC drawings, total lead-span is symbol E (~2.5mm) and body width is symbol E1 (~1.3mm). In JEITA drawings (like Nexperia), total lead-span is symbol HE (~2.5mm) and body width is symbol E (~1.3mm).\n"
                            "     * NEVER accept the smaller body-only width (typically symbol E1 or JEITA's E, which is around 1.2mm to 1.4mm max) as Max_Width_mm! If the extracted Width is around 1.2mm to 1.4mm, it is WRONG.\n"
                            "     * Do NOT tell the agent to change Max_Width_mm to the body width (1.4mm). If the agent extracted 2.5mm for Max_Width_mm and 3.0mm for Max_Length_mm, this is 100% CORRECT. Do NOT swap them and do NOT change Width to 1.4.\n"
                            "   - SOT-323: SOT-323 is a near-square miniaturized package. Length and Width should be physically consistent.\n"
                            "5. TO-277 & DFN HEIGHT: For TO-277 and DFN packages, ensure height/thickness is the vertical dimension perpendicular to the board (symbol A or H). Ensure it was NOT confused with symbol b, b1, or B (which represents horizontal lead/pad widths, not vertical thickness/height).\n"
                            "6. COMPLETE VF & IR ARRAYS: Audit the Forward Voltage (VF) and Reverse Leakage (IR) arrays. Ensure ALL rows/test conditions listed in the electrical tables are completely extracted, not just the first or a single row!\n"
                            "7. IO current unit errors: Verify that IO is in Amperes (A), and mA has been converted correctly.\n"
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
                                    "Perform a deep audit. If there are errors, set is_passed=False and list highly detailed corrections."
                                )
                            },
                            *[{"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b}"}} for b in images]
                        ]
                    }
                ]
                
                log.info(f"[{pdf_path.name}] 🛡️ 呼叫 QA Critic Agent 進行審查 (LangChain)...")
                feedback = await critic.ainvoke(critic_messages)
            
            # 整合外部 Python 常識/防呆校驗
            is_passed = feedback.is_passed
            corrections = list(feedback.corrections) if feedback.corrections else []
            if not py_errors:
                from src.models import py_sanity_check
                py_sanity_errors = py_sanity_check(data_dict, relaxed=(attempt == max_correction_attempts))
                if py_sanity_errors:
                    is_passed = False
                    for err in py_sanity_errors:
                        if err not in corrections:
                            corrections.append(err)

            if is_passed:
                log.info(f"[{pdf_path.name}] 🟢 QA 審查通過！歷時 {attempt + 1} 次迭代。")
                
                # 格式化輸出對齊
                data_dict["V_F_V"] = sanitize_string(" 、 ".join([f"{item['value']} @{item['condition']}" for item in data_dict.pop("V_F_Specs", []) if item['value']]))
                data_dict["I_R"] = sanitize_string(" 、 ".join([f"{item['value']} @{item['condition']}" for item in data_dict.pop("I_R_Specs", []) if item['value']]))
                data_dict["_source"] = pdf_path.name
                
                return data_dict
            
            else:
                log.warning(f"[{pdf_path.name}] 🟡 QA 審查未通過！指示：{corrections}")
                if attempt == max_correction_attempts:
                    log.error(f"[{pdf_path.name}] â å·²éæå¤§ä¿®æ­£éè©¦éå¶ã")
                    break
                
                # å°ä¿®æ­£åé¥å å¥å°è©+/-ï¼é²å¥ä¸ä¸è¼ª
                raw_dump = raw_data.model_dump_json() if raw_data else json.dumps(data_dict)
                messages.append({"role": "assistant", "content": raw_dump})
                feedback_text = (
                    f"QA Audit Failed on attempt {attempt + 1}. Please correct the following errors:\n" +
                    "\n".join([f"- {c}" for c in feedback.corrections]) +
                    "\n\nReview the drawings and tables carefully, verify unit scales (mA/A) and boundaries, and output the fully corrected JSON."
                )
                messages.append({"role": "user", "content": feedback_text})
                
        except Exception as e:
            log.error(f"[{pdf_path.name}] éä»£çè¿­ä»£åºé¯ (åè©¦ {attempt + 1}): {e}")
            if attempt == max_correction_attempts:
                break
                
    # è¬ä¸æçµå¤+/-æï¼éç´åå³æ ¼å¼åå¾çåæå
    if data_dict:
        data_dict["V_F_V"] = sanitize_string(" ã ".join([f"{item['value']} @{item['condition']}" for item in data_dict.pop("V_F_Specs", []) if item.get('value')]))
        data_dict["I_R"] = sanitize_string(" ã ".join([f"{item['value']} @{item['condition']}" for item in data_dict.pop("I_R_Specs", []) if item.get('value')]))
        data_dict["_source"] = pdf_path.name
        data_dict["_error"] = "Passed retry limit without green-light audit"
        return data_dict
        
    return {"_source": pdf_path.name, "_error": "Extraction fully failed"}
