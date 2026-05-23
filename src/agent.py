"""
src/agent.py
─────────────────────────────────────────────────────────────────────────────
LangGraph 多代理協調器：透過 MultiServerMCPClient 調用各個 FastMCP 伺服器工具，
以 StateGraph 狀態機實現高精度雙代理自我修正抽取工作流。

節點轉移圖：
  parse_node → extract_node → audit_node → router
                    ↑                         │ (is_passed=False & attempt < MAX)
                    └─────────────────────────┘
                                              │ (is_passed=True OR attempt >= MAX)
                                              ↓
                                           END

設計要點：
  - 所有節點均為 async def，兼容 Gradio + FastAPI 的異步環境。
  - state["log_messages"] 累積每個步驟的中文日誌，供 UI 即時顯示。
  - 最大修正次數 MAX_CORRECTION_ATTEMPTS = 3（可配置）。
─────────────────────────────────────────────────────────────────────────────
"""

import json
import logging
import re
from pathlib import Path
from typing import Any, TypedDict, List, Optional, Annotated
import operator

from langgraph.graph import StateGraph, END

from src.mcp_client import MultiServerMCPClient

log = logging.getLogger("UltraExtractor.Agent")

MAX_CORRECTION_ATTEMPTS = 3


# ═════════════════════════════════════════════════════════════════════════════
# 狀態定義
# ═════════════════════════════════════════════════════════════════════════════

class AgentState(TypedDict):
    """LangGraph 全局狀態字典"""
    # 輸入
    pdf_path: str                       # PDF 絕對路徑
    work_dir: str                       # 工作目錄

    # 文件解析結果 (parse_node 填入)
    md_text: str
    meta_dict: dict
    images: List[str]                   # Base64 JPEG 列表

    # 抽取對話歷史 (extract_node 累積)
    messages_history: List[dict]        # 修正反饋對話歷史

    # 抽取結果 (extract_node 填入)
    extracted_data: dict                # ComponentData.model_dump()
    extracted_raw_json: str             # JSON 字串形式
    best_parsed_data: dict              # 備用的 Best-Guess 抽取結果 (Best-Guess Fallback)

    # 審查結果 (audit_node 填入)
    audit_passed: bool
    audit_corrections: List[str]

    # 控制
    attempt: int                        # 目前嘗試次數
    error: Optional[str]                # 嚴重錯誤訊息

    # 日誌流（UI 顯示用）
    log_messages: Annotated[List[str], operator.add]


# ═════════════════════════════════════════════════════════════════════════════
# 節點實作
# ═════════════════════════════════════════════════════════════════════════════

def _sanitize_string(s: str) -> str:
    """清洗 AI 偶爾產生的亂碼"""
    if not s:
        return s
    s = s.replace("@@", "@")
    s = re.sub(r'[@]{2,}', '@', s)
    return s.replace("  ", " ").strip()


def get_tactical_hints(pkg_type: str, pdf_name: str) -> str:
    """
    為常見封裝提供動態幾何特徵戰術指引，引導 LLM 自我校正 (純語義，無任何數值邊界)
    """
    pkg = (pkg_type or "").upper() + " " + (pdf_name or "").upper()
    hints = []
    
    if "SOD" in pkg:
        hints.append(
            "💡 TACTICAL HINT FOR SOD PACKAGES (e.g. SOD-123/323/523):\n"
            "- Length must represent the total outer span including the lead bands extending outwards (symbol HE or I max).\n"
            "- Width must represent the plastic body width perpendicular to the leads (symbol E max), which is physically smaller than Length.\n"
            "- Aspect ratio (Length / Width) must represent an elongated body profile along the lead axis. Length >= Width is physically expected.\n"
            "- CRITICAL EXCLUSION: Never extract dimensions (especially Height) from 'Carrier Tape Specification' or packaging tables! Those represent the tape pocket (pocket depth, e.g. symbol C or Ko), which is physically larger than the device height. You must read the actual package side-view thickness from the mechanical outline drawing."
        )
    elif "SOT23" in pkg or "SOT-23" in pkg:
        hints.append(
            "💡 TACTICAL HINT FOR SOT-23 PACKAGES:\n"
            "- Length must represent the plastic body length excluding pins (symbol D or A max).\n"
            "- Width must represent the total outer lead span width including the extending pins on both sides (symbol E or HE max).\n"
            "- IMPORTANT: For SOT-23, the plastic body length (Length) is physically LARGER than or equal to the total lead-span width (Width). Length >= Width is CORRECT and expected physically!\n"
            "- Ensure that Max_Length_mm maps to the body dimension (D max) and Max_Width_mm maps to the lead span (HE/E max).\n"
            "- JEDEC VS JEITA SYMBOL RESOLUTION ALGORITHM:\n"
            "  * Look closely at the mechanical outline drawing and table column/row headers:\n"
            "  * If both symbol 'HE' (or 'H_E') and 'E' are present in the table (JEITA standard): 'HE' (or 'H_E') is the total lead-span width (extract HE max as Width, typically 2.1 to 2.5mm), and 'E' is only the body width (typically 1.2 to 1.4mm, do NOT extract E as Width!).\n"
            "  * If both symbol 'E' and 'E1' (or 'e1') are present in the table (JEDEC standard): 'E' is the total lead-span width (extract E max as Width, typically 2.1 to 2.5mm), and 'E1' is only the body width (typically 1.2 to 1.4mm, do NOT extract E1 as Width!).\n"
            "- CRITICAL EXCLUSION: Never extract body-only nominal width (typically symbol E1 or body width) as Width. SOT-23 Width must be the total outer span including extending leads (symbol E or HE)."
        )
    elif "SOT323" in pkg or "SOT-323" in pkg:
        hints.append(
            "💡 TACTICAL HINT FOR SOT-323 PACKAGES:\n"
            "- Length must represent the plastic body length (symbol D max).\n"
            "- Width must represent the total outer lead span width including the pins (symbol HE max).\n"
            "- SOT-323 is a near-square miniaturized package. Length and Width should be physically consistent."
        )
    elif "TO-277" in pkg or "TO277" in pkg or "DFLS" in pkg or "POWERDI" in pkg:
        hints.append(
            "💡 TACTICAL HINT FOR TO-277 / PowerDI PACKAGES:\n"
            "- Length must represent the total package length including the extending leads on both ends from tip to tip (symbol C or E max).\n"
            "- Width must represent the plastic body width perpendicular to the leads (symbol A or D max). Do NOT extract the wider bottom metal heatsink pad (symbol b1 or heatsink pad width).\n"
            "- Aspect ratio (Length / Width) must represent an elongated physical profile along the lead axis."
        )
    elif "MSB" in pkg or "MSBL" in pkg:
        hints.append(
            "💡 TACTICAL HINT FOR MSBL PACKAGES:\n"
            "- Length must represent the total outer package length including the pins along the pin axis (symbol E1 or L max).\n"
            "- Width must represent the plastic body width perpendicular to the pins (symbol D or E max).\n"
            "- Aspect ratio (Length / Width) must represent an elongated body profile along the pin axis."
        )
        
    if hints:
        return "\n\n" + "\n\n".join(hints)
    return ""


def build_graph(client: MultiServerMCPClient) -> Any:
    """
    建立並編譯 LangGraph StateGraph。

    Args:
        client: 已初始化的 MultiServerMCPClient 實例。

    Returns:
        編譯後的 CompiledGraph，可直接呼叫 .ainvoke(state) 執行。
    """

    # ─── 節點 1: 文件解析 ──────────────────────────────────────────────────

    async def parse_node(state: AgentState) -> dict:
        """呼叫 DocServer: parse_pdf + render_pages"""
        pdf_path = state["pdf_path"]
        work_dir = state["work_dir"]
        pdf_name = Path(pdf_path).name
        logs = [f"📄 [parse_node] 開始解析: {pdf_name}"]

        try:
            # 1. Marker 文字解析
            parse_result = await client.call_tool("doc", "parse_pdf", {
                "pdf_path": pdf_path,
                "work_dir": work_dir,
            })

            if parse_result.get("error"):
                logs.append(f"  ⚠️ parse_pdf 警告: {parse_result['error']}")

            md_text = parse_result.get("md_text", "")
            meta_dict = parse_result.get("meta_dict", {})
            logs.append(f"  ✓ Markdown 文字長度: {len(md_text)} 字元")

            # 2. 高清頁面渲染
            render_result = await client.call_tool("doc", "render_pages", {
                "pdf_path": pdf_path,
                "meta_dict_json": json.dumps(meta_dict, ensure_ascii=False),
                "work_dir": work_dir,
            })

            if render_result.get("error"):
                logs.append(f"  ⚠️ render_pages 警告: {render_result['error']}")

            images = render_result.get("images", [])
            logs.append(f"  ✓ 高清渲染頁面數: {len(images)} 張")
            logs.append(f"📄 [parse_node] 解析完成 ✅")

            return {
                "md_text": md_text,
                "meta_dict": meta_dict,
                "images": images,
                "log_messages": logs,
            }

        except Exception as e:
            error_msg = f"[parse_node] 嚴重錯誤: {e}"
            log.error(error_msg)
            logs.append(f"  ❌ {error_msg}")
            return {
                "md_text": "",
                "meta_dict": {},
                "images": [],
                "error": error_msg,
                "log_messages": logs,
            }

    # ─── 節點 2: 規格抽取 ──────────────────────────────────────────────────

    async def extract_node(state: AgentState) -> dict:
        """呼叫 ExtractServer: extract_specs"""
        pdf_name = Path(state["pdf_path"]).name
        attempt = state.get("attempt", 0) + 1
        logs = [f"⚡ [extract_node] 抽取嘗試 #{attempt}: {pdf_name}"]

        try:
            extract_result = await client.call_tool("extract", "extract_specs", {
                "pdf_name": pdf_name,
                "md_text": state.get("md_text", ""),
                "images_json": json.dumps(state.get("images", []), ensure_ascii=False),
                "messages_history_json": json.dumps(state.get("messages_history", []), ensure_ascii=False),
            })

            if extract_result.get("error"):
                # Pydantic 或模型錯誤 → 加入修正提示繼續迭代
                error_msg = extract_result["error"]
                logs.append(f"  ⚠️ 抽取驗證失敗: {error_msg}")
                logs.append(f"⚡ [extract_node] 嘗試 #{attempt} 失敗，等待 audit 反饋修正...")

                # 將 Pydantic 驗證錯誤當作自我修正的觸發點
                feedback_msg = {
                    "role": "user",
                    "content": f"Extraction failed with validation error on attempt {attempt}:\n{error_msg}\n\nPlease fix the issues and re-extract."
                }
                new_history = state.get("messages_history", []) + [feedback_msg]

                return {
                    "extracted_data": {},
                    "extracted_raw_json": "{}",
                    "audit_passed": False,
                    "audit_corrections": [error_msg],
                    "attempt": attempt,
                    "messages_history": new_history,
                    "log_messages": logs,
                }

            data = extract_result.get("data", {})
            raw_json = extract_result.get("raw_json", "{}")
            logs.append(f"  ✓ 成功取得規格: Part={data.get('Part_Number', '?')}, Pkg={data.get('Package_Type', '?')}")
            logs.append(f"⚡ [extract_node] 嘗試 #{attempt} 抽取完成 ✅")

            return {
                "extracted_data": data,
                "extracted_raw_json": raw_json,
                "best_parsed_data": data, # 保存作為 Best-Guess Fallback
                "attempt": attempt,
                "log_messages": logs,
            }

        except Exception as e:
            error_msg = f"[extract_node] 嚴重錯誤: {e}"
            log.error(error_msg)
            logs.append(f"  ❌ {error_msg}")
            return {
                "extracted_data": {},
                "extracted_raw_json": "{}",
                "audit_passed": False,
                "audit_corrections": [str(e)],
                "attempt": attempt,
                "error": error_msg,
                "log_messages": logs,
            }

    # ─── 節點 3: QA 審查 ───────────────────────────────────────────────────

    async def audit_node(state: AgentState) -> dict:
        """呼叫 AuditServer: audit_specs"""
        pdf_name = Path(state["pdf_path"]).name
        attempt = state.get("attempt", 1)
        logs = [f"🛡️ [audit_node] 啟動 QA 審查 (嘗試 #{attempt}): {pdf_name}"]

        # 如果 extract 已失敗（無資料），跳過 audit 直接標記失敗
        if not state.get("extracted_data") and state.get("audit_corrections"):
            logs.append("  ⏩ 抽取階段已失敗，跳過 audit 直接進入修正迭代...")
            return {"log_messages": logs}

        try:
            audit_result = await client.call_tool("audit", "audit_specs", {
                "pdf_name": pdf_name,
                "extracted_json": json.dumps(state.get("extracted_data", {}), indent=2, ensure_ascii=False),
                "md_text": state.get("md_text", ""),
                "images_json": json.dumps(state.get("images", []), ensure_ascii=False),
            })

            is_passed = audit_result.get("is_passed", False)
            corrections = audit_result.get("corrections", [])

            if is_passed:
                logs.append(f"  🟢 QA 審查通過！歷時 {attempt} 次迭代。")
            else:
                logs.append(f"  🟠 QA 審查未通過！需修正項目：")
                for c in corrections:
                    logs.append(f"    - {c}")

            new_history = list(state.get("messages_history", []))

            if not is_passed and corrections:
                # 將當前抽取結果加入對話歷史
                new_history.append({
                    "role": "assistant",
                    "content": state.get("extracted_raw_json", "{}")
                })
                # 獲取動態戰術提示
                pkg_type = state.get("extracted_data", {}).get("Package_Type", "")
                tactical_hints = get_tactical_hints(pkg_type, pdf_name)
                
                # 將 QA 修正反饋加入對話歷史
                feedback_text = (
                    f"QA Audit Failed on attempt {attempt}. Please correct the following errors:\n" +
                    "\n".join([f"- {c}" for c in corrections]) +
                    tactical_hints +
                    "\n\nReview the drawings and tables carefully, verify unit scales (mA/A) and boundaries, "
                    "and output the fully corrected JSON."
                )
                new_history.append({
                    "role": "user",
                    "content": feedback_text
                })

            logs.append(f"🛡️ [audit_node] 審查完成 {'✅' if is_passed else '🔄'}")

            return {
                "audit_passed": is_passed,
                "audit_corrections": corrections,
                "messages_history": new_history,
                "log_messages": logs,
            }

        except Exception as e:
            error_msg = f"[audit_node] 嚴重錯誤: {e}"
            log.error(error_msg)
            logs.append(f"  ❌ {error_msg}")
            return {
                "audit_passed": False,
                "audit_corrections": [str(e)],
                "log_messages": logs,
            }

    # ─── 路由器：決定繼續修正還是結束 ─────────────────────────────────────

    def router(state: AgentState) -> str:
        """
        條件邊路由器：
          - 若 audit 通過 → END
          - 若有嚴重錯誤 → END
          - 若未通過但嘗試次數 < MAX → 回到 extract_node 重試
          - 若達到最大次數 → END
        """
        if state.get("error"):
            log.warning(f"[Router] 偵測到嚴重錯誤，強制結束。")
            return END

        if state.get("audit_passed", False):
            log.info(f"[Router] QA 通過 → 結束。")
            return END

        attempt = state.get("attempt", 1)
        if attempt >= MAX_CORRECTION_ATTEMPTS:
            log.warning(f"[Router] 已達最大修正次數 ({MAX_CORRECTION_ATTEMPTS})，強制結束。")
            return END

        log.info(f"[Router] QA 未通過，嘗試 #{attempt}，回到抽取節點重試...")
        return "extract_node"

    # ─── 建構 StateGraph ───────────────────────────────────────────────────

    builder = StateGraph(AgentState)

    builder.add_node("parse_node", parse_node)
    builder.add_node("extract_node", extract_node)
    builder.add_node("audit_node", audit_node)

    builder.set_entry_point("parse_node")
    builder.add_edge("parse_node", "extract_node")
    builder.add_edge("extract_node", "audit_node")
    builder.add_conditional_edges("audit_node", router, {
        "extract_node": "extract_node",
        END: END,
    })

    return builder.compile()


# ═════════════════════════════════════════════════════════════════════════════
# 對外主入口：run_extraction_agent
# ═════════════════════════════════════════════════════════════════════════════

async def run_extraction_agent(
    pdf_path: str,
    work_dir: str,
    client: MultiServerMCPClient
) -> dict:
    """
    執行完整的 LangGraph 抽取工作流，並回傳結構化抽取結果 dict。

    Args:
        pdf_path: PDF 絕對路徑字串。
        work_dir: 臨時工作目錄絕對路徑字串。
        client: 已初始化的 MultiServerMCPClient。

    Returns:
        最終抽取結果 dict，包含：
          - 各規格欄位 (Part_Number, Package_Type, ...)
          - "_source": pdf 檔名
          - "_log": 節點轉移日誌列表
          - "_error": 錯誤訊息 (若失敗)
    """
    pdf_name = Path(pdf_path).name
    log.info(f"═══ LangGraph Agent 開始處理: {pdf_name} ═══")

    graph = build_graph(client)

    initial_state: AgentState = {
        "pdf_path": pdf_path,
        "work_dir": work_dir,
        "md_text": "",
        "meta_dict": {},
        "images": [],
        "messages_history": [],
        "extracted_data": {},
        "extracted_raw_json": "{}",
        "best_parsed_data": {},
        "audit_passed": False,
        "audit_corrections": [],
        "attempt": 0,
        "error": None,
        "log_messages": [f"🚀 LangGraph Agent 啟動: {pdf_name}"],
    }

    try:
        final_state = await graph.ainvoke(initial_state)
    except Exception as e:
        log.error(f"[{pdf_name}] LangGraph 執行失敗: {e}")
        return {
            "_source": pdf_name,
            "_error": f"LangGraph execution failed: {e}",
            "_log": [f"❌ {e}"],
        }

    # ─── 格式化最終輸出 ───────────────────────────────────────────────────
    data = dict(final_state.get("extracted_data", {}))
    # Best-Guess Fallback: 若最後嘗試產出空，改用曾成功解析出的最佳結果
    if not data:
        data = dict(final_state.get("best_parsed_data", {}))
        
    all_logs = final_state.get("log_messages", [])

    if not data:
        return {
            "_source": pdf_name,
            "_error": final_state.get("error") or "Extraction yielded no data",
            "_log": all_logs,
        }

    # 格式化 VF / IR 陣列
    vf_specs = data.pop("V_F_Specs", []) or []
    ir_specs = data.pop("I_R_Specs", []) or []

    def fmt_specs(specs):
        return " 、 ".join(
            f"{item['value']} @{item['condition']}"
            for item in specs if item.get("value")
        )

    data["V_F_V"] = _sanitize_string(fmt_specs(vf_specs))
    data["I_R"] = _sanitize_string(fmt_specs(ir_specs))
    data["_source"] = pdf_name
    data["_log"] = all_logs

    if not final_state.get("audit_passed", False):
        data["_error"] = "Passed retry limit without green-light audit"

    log.info(f"═══ LangGraph Agent 完成: {pdf_name} (通過={final_state.get('audit_passed', False)}) ═══")
    return data
