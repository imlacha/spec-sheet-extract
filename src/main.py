"""
src/main.py
─────────────────────────────────────────────────────────────────────────────
FastAPI + Gradio 應用入口點

架構：
  - FastAPI lifespan 啟動/關閉鉤子自動管理 MultiServerMCPClient 生命週期
  - /extract API 端點使用 LangGraph Agent 進行並行批次抽取
  - Gradio UI 掛載於 /ui 路徑
─────────────────────────────────────────────────────────────────────────────
"""

import sys
import logging
import tempfile
import shutil
import asyncio
import json
from pathlib import Path
from typing import List
from contextlib import asynccontextmanager

# 動態添加根目錄至 sys.path
root_dir = Path(__file__).resolve().parent.parent
if str(root_dir) not in sys.path:
    sys.path.insert(0, str(root_dir))

from fastapi import FastAPI, UploadFile, File, HTTPException, Request
from fastapi.responses import RedirectResponse
import gradio as gr
import uvicorn

from src.mcp_client import init_global_client, close_global_client, get_client
from src.agent import run_extraction_agent
from src.ui import build_ui

# ─────────────────────────────────────────────
# 日誌配置
# ─────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
)
log = logging.getLogger("UltraExtractor.Entrypoint")


# ─────────────────────────────────────────────
# FastAPI Lifespan：管理 MultiServerMCPClient 生命週期
# ─────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    應用啟動時初始化 MultiServerMCPClient（啟動三個 FastMCP stdio 子進程）。
    應用關閉時清理所有伺服器進程。
    """
    log.info("🔌 應用啟動：正在初始化 MultiServerMCPClient 與三個 MCP stdio 伺服器...")
    try:
        await init_global_client()
        log.info("✅ MultiServerMCPClient 初始化完成，所有 MCP 伺服器已就緒。")
    except Exception as e:
        log.error(f"❌ MultiServerMCPClient 初始化失敗: {e}")
        log.warning("⚠️ 系統將以降級模式運行（無 MCP 功能）。")

    yield  # 應用正常運行

    log.info("🔌 應用關閉：正在關閉 MultiServerMCPClient...")
    await close_global_client()
    log.info("✅ 所有 MCP 伺服器進程已清理完畢。")


# ─────────────────────────────────────────────
# FastAPI 初始化
# ─────────────────────────────────────────────
app = FastAPI(
    title="Datasheet Extractor (LangGraph + MultiServerMCP)",
    lifespan=lifespan,
)


@app.post("/extract")
async def extract_api(files: List[UploadFile] = File(...)):
    """
    高精度 API 端點 (LangGraph + MultiServerMCPClient 驅動)：
    支援多檔上傳，並以非同步協程並發執行 LangGraph 代理抽取。
    """
    try:
        client = get_client()
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=f"MCP 服務尚未就緒: {e}")

    results = []

    with tempfile.TemporaryDirectory() as tmp_dir:
        work_dir = Path(tmp_dir)
        local_pdfs = []

        # 1. 儲存上傳的檔案
        for upload_file in files:
            temp_pdf = work_dir / upload_file.filename
            with open(temp_pdf, "wb") as f:
                shutil.copyfileobj(upload_file.file, f)
            local_pdfs.append(temp_pdf)

        # 2. 並行執行 LangGraph Agent
        log.info(f"🚀 API 啟動 LangGraph 並行抽取，共 {len(local_pdfs)} 個 PDF...")
        tasks = [
            run_extraction_agent(str(tp), str(work_dir), client)
            for tp in local_pdfs
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        # 處理 gather 可能回傳的 Exception 物件
        processed = []
        for i, result in enumerate(results):
            if isinstance(result, Exception):
                pdf_name = local_pdfs[i].name if i < len(local_pdfs) else "unknown"
                processed.append({"_source": pdf_name, "_error": str(result)})
            else:
                processed.append(result)
        results = processed

    return results


# ─────────────────────────────────────────────
# 掛載 Gradio UI & 首頁重定向
# ─────────────────────────────────────────────

@app.middleware("http")
async def redirect_middleware(request: Request, call_next):
    if request.url.path == "/ui":
        return RedirectResponse(url="/ui/")
    return await call_next(request)


@app.get("/")
async def redirect_to_ui():
    return RedirectResponse(url="/ui/")


log.info("正在載入並配置 Gradio 介面...")
gradio_app = build_ui()
app = gr.mount_gradio_app(app, gradio_app, path="/ui")


# ─────────────────────────────────────────────
# 服務啟動
# ─────────────────────────────────────────────
if __name__ == "__main__":
    log.info("🚀 正在啟動 FastAPI + Gradio + LangGraph MCP 伺服器...")
    uvicorn.run(app, host="0.0.0.0", port=8000, log_level="info")
