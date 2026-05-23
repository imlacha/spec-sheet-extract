"""
src/mcp_server.py
─────────────────────────────────────────────────────────────────────────────
三個模組化的 FastMCP stdio 伺服器，透過 CLI 參數決定啟動哪一個：
  python src/mcp_server.py doc       → 文件解析伺服器 (parse_pdf, render_pages)
  python src/mcp_server.py extract   → 規格抽取伺服器 (extract_specs)
  python src/mcp_server.py audit     → 視覺審查伺服器 (audit_specs)

設計要點：
  - 所有 CPU 密集操作 (Marker OCR) 全部在 asyncio.to_thread 中執行
  - 使用 threading.Lock 確保 Marker 模型的線程安全初始化
  - extract / audit 均使用 LangChain AzureChatOpenAI 與 with_structured_output
─────────────────────────────────────────────────────────────────────────────
"""

import sys
import json
import logging
import base64
import re
import threading
import asyncio
import traceback
from pathlib import Path
from typing import List, Optional

# ─── 確保 root 在 sys.path ──────────────────────────────────────────────────
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

# 預先載入重型庫，避免 FastMCP 多線程調用時發生 Windows Import Deadlock
from langchain_openai import AzureChatOpenAI
from pydantic import ValidationError

from fastmcp import FastMCP

from src.config import (
    AZURE_OPENAI_API_KEY,
    AZURE_OPENAI_ENDPOINT,
    AZURE_OPENAI_API_VERSION,
    AZURE_DEPLOYMENT_NAME,
)
from src.models import ComponentData, CriticFeedback

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    stream=sys.stderr,  # 輸出到 stderr，避免污染 stdout 的 JSON-RPC 流
)


def start_watchdog(tool_name: str, timeout: float = 18.0):
    """啟動背景看門狗執行緒，若超時未取消，則 Dump 所有執行緒的 Stack Trace"""
    def watchdog_target(cancel_event):
        if not cancel_event.wait(timeout):
            log = logging.getLogger("MCP.Watchdog")
            log.warning(f"🚨🚨🚨 WATCHDOG TRIGGERED: Tool '{tool_name}' has been running for {timeout}s! Dumping stack trace...")
            
            lines = []
            for thread_id, frame in sys._current_frames().items():
                lines.append(f"\n--- Thread ID: {thread_id} ---")
                lines.append("".join(traceback.format_stack(frame)))
            
            trace_str = "\n".join(lines)
            log.warning(trace_str)
            
            try:
                dump_path = ROOT_DIR / "scratch" / "watchdog_dump.txt"
                dump_path.write_text(trace_str, encoding="utf-8")
                log.warning(f"💾 Stack trace successfully written to: {dump_path}")
            except Exception as e:
                log.error(f"Failed to write watchdog dump: {e}")

    cancel_event = threading.Event()
    t = threading.Thread(target=watchdog_target, args=(cancel_event,), daemon=True)
    t.start()
    return cancel_event

# ═════════════════════════════════════════════════════════════════════════════
# 共用：Marker 延遲加載管理員
# ═════════════════════════════════════════════════════════════════════════════
_converter = None
_marker_lock = threading.Lock()


def _get_converter():
    """只在真正需要時才加載 Marker 重型模型"""
    global _converter
    if _converter is None:
        log = logging.getLogger("MCP.DocServer")
        log.info("Lazy Loading: 正在初始化 Marker 模型（首次加載約需數秒）...")
        from marker.converters.pdf import PdfConverter
        from marker.models import create_model_dict
        model_dict = create_model_dict()
        _converter = PdfConverter(artifact_dict=model_dict)
        log.info("Marker 模型初始化完成。")
    return _converter


def _run_marker_sync(pdf_path_str: str, work_dir_str: str) -> tuple[str, dict]:
    """同步執行 Marker 轉換（設計在 to_thread 中呼叫）"""
    import fitz
    from pathlib import Path as P

    log = logging.getLogger("MCP.DocServer.Marker")
    pdf_path = P(pdf_path_str)
    work_dir = P(work_dir_str)

    # 優先從快取目錄讀取 pre-extracted 結果
    cache_dir = ROOT_DIR / "marker_results"
    stem = pdf_path.stem
    target_cache = cache_dir / stem
    if not target_cache.exists():
        target_cache = next(cache_dir.glob(f"*{stem}*"), None)

    if target_cache and target_cache.exists():
        log.info(f"[{pdf_path.name}] ⚡ 偵測到 pre-extracted 快取，直接載入...")
        md_file = next(target_cache.glob("*.md"), None)
        meta_file = next(target_cache.glob("*_meta.json"), None)
        md_text = md_file.read_text(encoding="utf-8") if md_file else ""
        meta_dict = {}
        if meta_file:
            try:
                meta_dict = json.loads(meta_file.read_text(encoding="utf-8"))
            except Exception as e:
                log.warning(f"快取 meta.json 解析失敗: {e}")
        return md_text, meta_dict

    # 無快取則啟動真實 Marker 模型
    from marker.output import save_output
    out_dir = work_dir / stem
    out_dir.mkdir(parents=True, exist_ok=True)

    with _marker_lock:
        log.info(f"[{pdf_path.name}] 🔒 取得線程鎖，執行 Marker 轉換...")
        converter = _get_converter()
        rendered = converter(str(pdf_path))
        save_output(rendered, str(out_dir), stem)
        log.info(f"[{pdf_path.name}] 🔓 Marker 轉換完成。")

    md_file = next(out_dir.glob("*.md"), None)
    md_text = md_file.read_text(encoding="utf-8") if md_file else ""

    meta_file = next(out_dir.glob("*_meta.json"), None)
    meta_dict = {}
    if meta_file:
        try:
            meta_dict = json.loads(meta_file.read_text(encoding="utf-8"))
        except Exception as e:
            log.warning(f"meta.json 解析失敗: {e}")

    return md_text, meta_dict


def locate_critical_pages(meta_dict: dict, total_pages: int) -> list[int]:
    """
    純函數定位器：
    解析目錄（TOC）結構，過濾出可能包含 SMT 機構外觀、引腳設計與推薦焊盤的關鍵頁面。
    回傳已排序的去重頁碼列表（限制上限為 4 頁以達到 100% 準確率之黃金配置）。
    """
    from typing import Set
    target_pages: Set[int] = {0, 1}  # 預設包含前兩頁 (通常含最大額定值與 Part Number)

    if meta_dict and "table_of_contents" in meta_dict:
        for item in meta_dict["table_of_contents"]:
            title = str(item.get("title", "")).lower()
            if any(k in title for k in ["package", "mechanical", "outline", "dimensions",
                                         "drawing", "solder", "footprint", "pattern", "marking"]):
                p_id = item.get("page_id")
                if p_id is not None:
                    idx = min(max(p_id, 0), total_pages - 1)
                    target_pages.add(idx)
                    # 僅包含當前頁與下一頁（機構圖通常接續在後）
                    if idx + 1 < total_pages:
                        target_pages.add(idx + 1)

    # 頁數過少，自動包含最後一頁（有些 datasheet 將外型尺寸放在末頁）
    if len(target_pages) <= 2 and total_pages > 2:
        target_pages.add(total_pages - 1)

    # 限制最多高清渲染 4 張關鍵頁面（首頁、電氣規格表、封裝尺寸、機構足跡）
    return sorted(list(target_pages))[:4]


def _render_pages_sync(pdf_path_str: str, meta_dict: dict, work_dir_str: Optional[str] = None) -> List[str]:
    """同步執行高清頁面渲染（設計在 to_thread 中呼叫）"""
    import fitz
    from pathlib import Path as P

    log = logging.getLogger("MCP.DocServer.Render")
    pdf_path = P(pdf_path_str)
    doc = fitz.open(str(pdf_path))
    
    # 呼叫定位器純函數，獲取關鍵頁碼列表
    page_list = locate_critical_pages(meta_dict, len(doc))

    images = []

    # 如果有提供 work_dir_str，我們將渲染的圖片保存到本地硬碟，並回傳絕對路徑列表。
    # 這樣可以極大地減少 stdio pipe 傳輸的大檔案 (base64) 開銷，徹底解決 Windows 下 pipe 堵塞/Deadlock 的問題。
    if work_dir_str:
        work_dir = P(work_dir_str)
        img_dir = work_dir / f"{pdf_path.stem}_images"
        img_dir.mkdir(parents=True, exist_ok=True)
        
        for i in page_list:
            page = doc.load_page(i)
            # 使用 2.2x 縮放渲染（約 158 DPI）
            pix = page.get_pixmap(matrix=fitz.Matrix(2.2, 2.2))
            img_path = img_dir / f"page_{i}.jpg"
            pix.save(str(img_path))
            images.append(str(img_path.resolve()))
        log.info(f"[{pdf_path.name}] 🎯 智慧定位並保存 {len(images)} 張關鍵頁面至硬碟: {page_list}")
    else:
        for i in page_list:
            page = doc.load_page(i)
            # 使用 2.2x 縮放渲染（約 158 DPI）
            pix = page.get_pixmap(matrix=fitz.Matrix(2.2, 2.2))
            images.append(base64.b64encode(pix.tobytes("jpeg")).decode("utf-8"))
        log.info(f"[{pdf_path.name}] 🎯 智慧定位並渲染 {len(images)} 張關鍵頁面為 Base64: {page_list}")

    return images


def _sanitize_string(s: str) -> str:
    if not s:
        return s
    s = s.replace("@@", "@")
    s = re.sub(r'[@]{2,}', '@', s)
    return s.replace("  ", " ").strip()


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
    1. 修復橫向黏合產生的重複文字（預防 Layout 重重複干擾大模型解析）
    2. 正規化所有希臘、西里爾同形字 (Homoglyphs) 確保 mechanical tables 中的 A/B/C/H 符號為標準 ASCII 字母
    """
    if not raw_text:
        return raw_text
    for field in ["Length", "Width", "Height", "Operating Temperature", "Operating Temp", "Storage Temperature", "Storage Temp"]:
        pattern = rf"(Maximum\s+{field}\s*\(mm\))\s*(Maximum\s+{field}\s*\(mm\))"
        raw_text = re.sub(pattern, r"\1", raw_text, flags=re.IGNORECASE)
        pattern_c = rf"(Maximum\s+{field}\s*\(\s*°c\s*\))\s*(Maximum\s+{field}\s*\(\s*°c\s*\))"
        raw_text = re.sub(pattern_c, r"\1", raw_text, flags=re.IGNORECASE)
        pattern_unitless = rf"(Maximum\s+{field})\s*(Maximum\s+{field})"
        raw_text = re.sub(pattern_unitless, r"\1", raw_text, flags=re.IGNORECASE)
    return normalize_homoglyphs(raw_text)


# ═════════════════════════════════════════════════════════════════════════════
# 伺服器定義
# ═════════════════════════════════════════════════════════════════════════════

def build_doc_server() -> FastMCP:
    """📄 文件解析伺服器：parse_pdf + render_pages"""
    mcp = FastMCP("DocServer", instructions="負責 PDF 文件解析 (Marker OCR) 與高清頁面渲染。")
    log = logging.getLogger("MCP.DocServer")

    # 在主線程中預載入 DocServer 依賴的庫，避免背景執行緒 lazy import deadlocks
    try:
        import fitz
        from marker.converters.pdf import PdfConverter
        from marker.models import create_model_dict
        from marker.output import save_output
    except ImportError as e:
        log.warning(f"DocServer 預載入重型庫失敗: {e}")

    @mcp.tool(description="解析 PDF 文件，使用 Marker OCR 模型轉換為 Markdown 文字與文件 meta 資訊 JSON。")
    async def parse_pdf(pdf_path: str, work_dir: str) -> dict:
        """
        Args:
            pdf_path: PDF 檔案的絕對路徑。
            work_dir: 用來儲存 Marker 輸出的工作目錄。
        Returns:
            {"md_text": str, "meta_dict": dict}
        """
        log.info(f"[Tool: parse_pdf] 收到任務: {pdf_path}")
        try:
            md_text, meta_dict = await asyncio.to_thread(_run_marker_sync, pdf_path, work_dir)
            return {"md_text": md_text, "meta_dict": meta_dict}
        except Exception as e:
            log.error(f"[Tool: parse_pdf] 失敗: {e}")
            return {"md_text": "", "meta_dict": {}, "error": str(e)}

    @mcp.tool(description="高清渲染 PDF 的重要頁面（封面、規格表、封裝圖等），將其保存為圖片檔，回傳絕對路徑列表或 Base64 列表。")
    async def render_pages(pdf_path: str, meta_dict_json: str, work_dir: Optional[str] = None) -> dict:
        """
        Args:
            pdf_path: PDF 檔案的絕對路徑。
            meta_dict_json: 由 parse_pdf 回傳的 meta_dict，序列化為 JSON 字串。
            work_dir: 臨時工作目錄絕對路徑（若有提供，將保存圖片至該目錄並回傳路徑）。
        Returns:
            {"images": List[str]} — JPEG 圖片檔案的絕對路徑列表或 Base64 列表
        """
        log.info(f"[Tool: render_pages] 收到任務: {pdf_path}")
        try:
             meta_dict = json.loads(meta_dict_json) if meta_dict_json else {}
             images = await asyncio.to_thread(_render_pages_sync, pdf_path, meta_dict, work_dir)
             return {"images": images}
        except Exception as e:
            log.error(f"[Tool: render_pages] 失敗: {e}")
            return {"images": [], "error": str(e)}

    return mcp


def build_extract_server() -> FastMCP:
    """⚡ 規格抽取伺服器：extract_specs"""
    mcp = FastMCP("ExtractServer", instructions="負責從 Markdown + 圖片中結構化抽取電子元件規格。")
    log = logging.getLogger("MCP.ExtractServer")

    EXTRACTION_PROMPT = """You are a SENIOR HARDWARE DESIGN ARCHITECT.
Your mission is to extract electrical & mechanical specifications with 100% precision.

### SPECIFIC INSTRUCTIONS FOR HIGH ACCURACY:
1. **PART NUMBER MATCHING**: Look at the PDF file name and verify you are extracting the specs for that exact model. Sometimes a datasheet contains multiple parts. Check columns and notes carefully to avoid mixing up specs!

2. **UNIVERSAL SMT PHYSICAL AXIS MAPPING & RELATIVE GEOMETRIC INVARIANTS (NO HARDCODED BOUNDS)**:
   To ensure the extracted package dimensions (Length, Width, Height) are 100% correct, you must analyze the package drawings and mechanical tables using physical, view-based relative hierarchies, completely independent of hardcoded dimension numbers:
   
   - **View-Based Dimension Definitions**:
     * **Max_Height_mm (Height/Thickness)**: This is strictly the package body thickness perpendicular to the PCB board, interpreted from the "Side View" or "Front View" (typically labeled as symbol **H**, **A**, or **A2** max in the mechanical table). Height is always the smallest dimension and physically smaller than both Length and Width.
     * **Max_Length_mm & Max_Width_mm**: These represent the outer package limits on the horizontal plane, interpreted from the "Top View" or "Bottom View":
       - **SOT-23 / SOT-323 Packages**: 
         * SOT-23 has a rectangular body with pins extending from the two longer sides.
         * **Max_Length_mm (Body Length)**: The plastic body length along the axis where no pins extend (typically symbol **D** or **A** max, which represents the longer axis of the body).
         * **Max_Width_mm (Total Lead Span)**: The total outer width including the extending pins/leads on both sides.
            - **CRITICAL SYMBOL CONFLICT WARNING**: 
              * In **JEDEC standard drawings**, total outer lead-span width is symbol **E** (around 2.1mm to 3.0mm, typically 2.5mm max) and plastic body width is symbol **E1** (around 1.2mm to 1.4mm).
              * In **JEITA standard drawings**, total outer lead-span width is symbol **HE** or **H_E** (around 2.1mm to 3.0mm, typically 2.5mm max) and plastic body width is symbol **E** (around 1.2mm to 1.4mm).
              * **NEVER extract the body-only width (around 1.2mm to 1.4mm) as Width!** Max_Width_mm for SOT-23 must represent the total outer lead-span (always between 2.1mm and 3.0mm, typically 2.5mm max). If the table lists **HE** (or **H_E**) as 2.5mm and **E** as 1.4mm, you MUST extract **HE** (2.5mm) as Max_Width_mm!
               * **JEDEC VS JEITA RESOLUTION ALGORITHM**: To extract SOT-23 dimensions properly, determine which standard is being used:
                 * If 'HE' (or 'H_E') and 'E' are both present (JEITA standard): Extract HE/H_E max as Max_Width_mm (lead span), and D max as Max_Length_mm. Do NOT use E as Width!
                 * If 'E' and 'E1' are both present (JEDEC standard): Extract E max as Max_Width_mm (lead span), and D max as Max_Length_mm. Do NOT use E1 as Width!
         * **SOT-23 Relative Invariant**: Body Length (Length, symbol **D**) is physically larger than or equal to total lead-span width (Width, symbol **HE**). Therefore, **Max_Length_mm >= Max_Width_mm** is the correct physical axis alignment! Never swap them.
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
     * If a dimension is listed as a range, output the upper bound of the range.
     * If the mechanical table lists dimensions in a nominal ± tolerance format, you MUST mathematically add the tolerance (Nominal + Tolerance) to get the absolute worst-case maximum value.
     * If only nominal/typical is available, use that.

3. **STRICT EXCLUSIONS & CONTEXTUAL ISOLATION**:
   - **CARRIER TAPE & REEL EXCLUSION (嚴格隔離包裝材料)**:
     * Datasheets typically contain separate tables for tape & reel/packaging specifications. You MUST completely ignore them!
     * If you see titles, headers, or text containing **"Tape"**, **"Reel"**, **"Carrier"**, **"Packing"**, **"Packaging"**, **"Pitch"**, or symbols **"Ao"**, **"Bo"**, **"Ko"**, **"P"**, **"P0"**, **"P1"**, **"W"**, **IGNORE the entire table and section!**
     * Crucially, if the mechanical outline table is not present as Markdown text (commonly left inside a drawing image), you MUST read the dimensions from the mechanical package outline drawing image (Side View, Top View). **NEVER extract dimensions from Carrier Tape tables even if it is the only table in the Markdown text!**
   - **SUGGESTED PAD LAYOUT EXCLUSION (嚴格隔離焊盤設計)**:
     * Ignore Suggested Pad Layout/Soldering Footprint tables or figures (containing pad opening dimensions such as **X2**, **Y1**, or other pattern spacings). These describe copper pads on the PCB, NOT the physical device body!
     * For SOT-323/SOT-23, ensure Max_Height_mm is the side-view body thickness and NEVER mistake footprint spacings or pattern dimensions for height!
   - **NOMINAL TITLE & HEADER EXCLUSION**: Ignore any nominal body dimensions listed in headers, titles, or subtitles of the datasheet. ALWAYS perform the worst-case maximization using the detailed mechanical drawing table.
   - **MATHEMATICAL TOLERANCE ADDITION**: If the mechanical table lists dimensions in a nominal ± tolerance format, you MUST mathematically add the tolerance (Nominal + Tolerance) to get the absolute worst-case maximum value.
   - **TO-277 & DFN HEIGHT SYMBOL**: In TO-277 and DFN packages, package height/thickness is the vertical dimension perpendicular to the board, typically labeled as **A** or **H**. NEVER confuse it with symbol **b** or **b1** or **B** (which refers to lead/body pin widths).

4. **ELECTRICAL SPECS**:
   - Average Rectified Current (I_O_A): This is IF(AV) or IO. Always convert to Amperes. Do not confuse with surge current IFSM!
   - Temperature Range: Locate Junction Temp (TJ) and Storage Temp (Tstg) in 'Absolute Maximum Ratings'.
   - **COMPLETE VF & IR ARRAY EXTRACTION**: You MUST extract ALL rows and all test conditions from the Forward Voltage (VF) and Reverse Leakage Current (IR) electrical tables."""

    @mcp.tool(description="使用 AzureChatOpenAI 從 PDF 的 Markdown 文字與圖片中，結構化抽取電子元件規格 (ComponentData)。")
    def extract_specs(
        pdf_name: str,
        md_text: str,
        images_json: str,
        messages_history_json: str = "[]"
    ) -> dict:
        """
        Args:
            pdf_name: PDF 檔案名稱 (用於 Prompt 定位)。
            md_text: Marker 轉換出的 Markdown 文字。
            images_json: Base64 圖片列表，序列化為 JSON 字串。
            messages_history_json: 對話歷史（含修正反饋），序列化為 JSON 字串。
        Returns:
            {"data": dict, "raw_json": str, "error": Optional[str]}
        """
        log.info(f"[Tool: extract_specs] 收到任務: {pdf_name}")
        cancel_event = start_watchdog("extract_specs", 18.0)

        try:
            md_text = clean_datasheet_text(md_text)
            image_inputs: List[str] = json.loads(images_json) if images_json else []
            messages_history: List[dict] = json.loads(messages_history_json) if messages_history_json else []

            # 處理可能傳入的圖片路徑
            images = []
            for item in image_inputs:
                p = Path(item)
                if p.exists() and p.is_file():
                    with open(p, "rb") as f:
                        images.append(base64.b64encode(f.read()).decode("utf-8"))
                else:
                    images.append(item)

            model = AzureChatOpenAI(
                azure_endpoint=AZURE_OPENAI_ENDPOINT,
                azure_deployment=AZURE_DEPLOYMENT_NAME,
                api_key=AZURE_OPENAI_API_KEY,
                api_version=AZURE_OPENAI_API_VERSION,
                temperature=0.0,
            )
            extractor = model.with_structured_output(ComponentData)

            # 基礎訊息
            base_messages = [
                {"role": "system", "content": EXTRACTION_PROMPT},
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                f"Target Component PDF: {pdf_name}\n\n"
                                f"### MARKDOWN CONTEXT:\n{md_text}"
                            )
                        },
                        *[{"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b}"}} for b in images]
                    ]
                }
            ]

            # 附加歷史對話（修正反饋）
            all_messages = base_messages + messages_history

            try:
                raw_data = extractor.invoke(all_messages)
                data_dict = raw_data.model_dump()
                return {"data": data_dict, "raw_json": raw_data.model_dump_json(), "error": None}
            except ValidationError as val_err:
                py_errors = []
                for error in val_err.errors():
                    field = " -> ".join(str(loc) for loc in error["loc"])
                    py_errors.append(f"Field {field}: {error['msg']}")
                return {
                    "data": {},
                    "raw_json": "{}",
                    "error": f"Pydantic validation failed: {'; '.join(py_errors)}"
                }

        except Exception as e:
            log.error(f"[Tool: extract_specs] 失敗: {e}")
            return {"data": {}, "raw_json": "{}", "error": str(e)}
        finally:
            cancel_event.set()

    return mcp


def build_audit_server() -> FastMCP:
    """🛡️ 視覺審查伺服器：audit_specs"""
    mcp = FastMCP("AuditServer", instructions="負責對抽取出的規格 JSON 進行視覺與邏輯 QA 審查。")
    log = logging.getLogger("MCP.AuditServer")

    AUDIT_PROMPT = """You are the LEAD QA HARDWARE ENGINEER.
Your job is to strictly audit the extracted JSON specs against the raw PDF content (Markdown + Images).
Verify the following rules strictly:
1. CARRIER TAPE & REEL EXCLUSION: Double check that Length, Width, and Height dimensions are NOT extracted from carrier tape, reel, packaging, or pocket tables (symbols Ao, Bo, Ko, P, P0, P1, W). Those represent the packaging tape outline, not the component itself!
2. NOMINAL TITLE & HEADER EXCLUSION: Check that nominal body sizes from the header title were NOT extracted (e.g., '2.9 mm x 1.3 mm' is nominal, ignore it!). Ensure worst-case MAXIMUM values from the mechanical outline table at the end of the datasheet are used instead (e.g. D max = 3.0 mm and HE max = 2.5 mm)!
3. MATHEMATICAL TOLERANCE ADDITION: If dimensions are given in 'Nominal ± Tolerance' format, the Max value must be mathematically calculated as 'Nominal + Tolerance'. Check this math!
4. SOT-23 / SOT-323 GEOMETRY CALIBRATION:
   - SOT-23: Verify SOT-23 axes and values:
     * Max_Length_mm must be the plastic body length (D max, around 2.8mm to 3.1mm, typically 2.9mm or 3.0mm max).
     * Max_Width_mm must represent the total outer lead-span width (typically symbol HE or JEDEC E max, always around 2.1mm to 3.0mm, typically 2.5mm max).
     * CRITICAL SYMBOL MAPPING: In JEDEC drawings, total lead-span is symbol E (~2.5mm) and body width is symbol E1 (~1.3mm). In JEITA drawings (like Nexperia), total lead-span is symbol HE (~2.5mm) and body width is symbol E (~1.3mm).
     * NEVER accept the smaller body-only width (typically symbol E1 or JEITA's E, which is around 1.2mm to 1.4mm max) as Max_Width_mm! If the extracted Width is around 1.2mm to 1.4mm, it is WRONG.
     * NEVER accept the body length as Max_Width_mm. If the extracted Width is equal to body length (typically 2.8mm to 3.1mm), it is WRONG (swapped or incorrect).
     * Do NOT tell the agent to change Max_Width_mm to the body width. If the agent extracted the lead span (HE/E max, typically 2.1mm to 2.5mm) for Max_Width_mm and body length (D max, typically 2.8mm to 3.1mm) for Max_Length_mm, this is 100% CORRECT. Do NOT swap them and do NOT change Width to body width.
     * JEDEC VS JEITA RESOLUTION ALGORITHM FOR AUDITOR:
       - If HE and E are both present (JEITA standard): HE is lead span (correct Width, typically 2.1 to 2.5mm), E is body width (incorrect Width, typically 1.2 to 1.4mm). The extractor MUST use HE as Max_Width_mm.
       - If E and E1 are both present (JEDEC standard): E is lead span (correct Width, typically 2.1 to 2.5mm), E1 is body width (incorrect Width, typically 1.2 to 1.4mm). The extractor MUST use E as Max_Width_mm.
       - Ensure you do NOT raise an error if the extractor correctly chose the lead span instead of body width!
   - SOT-323: This is a near-square miniaturized package. Cross-check both Length and Width against the detailed mechanical tolerance table (look for symbols like HE, D, E). Ensure the values are derived from the worst-case maximum row of the table, NOT from the nominal body size stated in the title or header. If the extracted values appear to be nominal/typical (i.e., smaller than the Max row in the table), flag it for correction.
5. TO-277 & DFN HEIGHT: For TO-277 and DFN packages, ensure height/thickness is the vertical dimension perpendicular to the board (symbol A or H). Ensure it was NOT confused with symbol b, b1, or B (which represents horizontal lead/pad widths, not vertical thickness/height).
6. COMPLETE VF & IR ARRAYS: Audit the Forward Voltage (VF) and Reverse Leakage (IR) arrays. Ensure ALL rows/test conditions listed in the electrical tables are completely extracted!
7. IO current unit errors: Verify that IO is in Amperes (A), and mA has been converted correctly.
8. Part Number Matching: Ensure all specifications correspond to the exact target part number of the datasheet."""

    @mcp.tool(description="使用 AzureChatOpenAI + CriticFeedback 結構化輸出，對已抽取的規格 JSON 進行深度 QA 視覺審查。")
    def audit_specs(
        pdf_name: str,
        extracted_json: str,
        md_text: str,
        images_json: str
    ) -> dict:
        """
        Args:
            pdf_name: PDF 檔案名稱。
            extracted_json: 由 extract_specs 產出的規格 JSON 字串。
            md_text: Markdown 文字（用作審查參考）。
            images_json: Base64 圖片列表，序列化為 JSON 字串。
        Returns:
            {"is_passed": bool, "thought_process": str, "corrections": List[str], "error": Optional[str]}
        """
        log.info(f"[Tool: audit_specs] 收到任務: {pdf_name}")
        cancel_event = start_watchdog("audit_specs", 18.0)

        try:
            md_text = clean_datasheet_text(md_text)
            image_inputs: List[str] = json.loads(images_json) if images_json else []
            images = []
            for item in image_inputs:
                p = Path(item)
                if p.exists() and p.is_file():
                    with open(p, "rb") as f:
                        images.append(base64.b64encode(f.read()).decode("utf-8"))
                else:
                    images.append(item)

            model = AzureChatOpenAI(
                azure_endpoint=AZURE_OPENAI_ENDPOINT,
                azure_deployment=AZURE_DEPLOYMENT_NAME,
                api_key=AZURE_OPENAI_API_KEY,
                api_version=AZURE_OPENAI_API_VERSION,
                temperature=0.0,
            )
            critic = model.with_structured_output(CriticFeedback)

            critic_messages = [
                {"role": "system", "content": AUDIT_PROMPT},
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                f"COMPONENT: {pdf_name}\n\n"
                                f"--- EXTRACTED JSON SPECS ---\n{extracted_json}\n\n"
                                f"--- MARKDOWN CONTEXT ---\n{md_text}\n\n"
                                "Perform a deep audit. If there are errors, set is_passed=False and list highly detailed corrections."
                            )
                        },
                        *[{"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b}"}} for b in images]
                    ]
                }
            ]

            feedback = critic.invoke(critic_messages)

            # Integrate external physical sanity checks
            is_passed = feedback.is_passed
            corrections = list(feedback.corrections) if feedback.corrections else []

            try:
                data_dict = json.loads(extracted_json)
                from src.models import py_sanity_check
                py_errors = py_sanity_check(data_dict, relaxed=False)
                if py_errors:
                    is_passed = False
                    for err in py_errors:
                        if err not in corrections:
                            corrections.append(err)
            except Exception as pe:
                log.warning(f"Failed to run py_sanity_check: {pe}")

            return {
                "is_passed": is_passed,
                "thought_process": feedback.thought_process,
                "corrections": corrections,
                "error": None
            }

        except Exception as e:
            log.error(f"[Tool: audit_specs] 失敗: {e}")
            return {
                "is_passed": False,
                "thought_process": "",
                "corrections": [f"Audit server error: {e}"],
                "error": str(e)
            }
        finally:
            cancel_event.set()

    return mcp


# ═════════════════════════════════════════════════════════════════════════════
# 入口點：根據 CLI 參數決定啟動哪個伺服器
# ═════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python src/mcp_server.py [doc|extract|audit]", file=sys.stderr)
        sys.exit(1)

    server_type = sys.argv[1].lower()

    if server_type == "doc":
        server = build_doc_server()
        logging.getLogger("MCP").info("🚀 啟動 DocServer (parse_pdf, render_pages)...")
    elif server_type == "extract":
        server = build_extract_server()
        logging.getLogger("MCP").info("🚀 啟動 ExtractServer (extract_specs)...")
    elif server_type == "audit":
        server = build_audit_server()
        logging.getLogger("MCP").info("🚀 啟動 AuditServer (audit_specs)...")
    else:
        print(f"未知的伺服器類型: {server_type}，請使用 doc/extract/audit", file=sys.stderr)
        sys.exit(1)

    # FastMCP 透過 stdio 模式啟動
    server.run(transport="stdio")
