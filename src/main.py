import sys
import logging
import tempfile
import shutil
import concurrent.futures
from pathlib import Path
from typing import List

# 動態添加根目錄至 sys.path 防止 ModuleNotFoundError: No module named 'src'
root_dir = Path(__file__).resolve().parent.parent
if str(root_dir) not in sys.path:
    sys.path.insert(0, str(root_dir))

from fastapi import FastAPI, UploadFile, File, HTTPException
import gradio as gr
import uvicorn

from src.core import process_single_pdf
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
# FastAPI 初始化
# ─────────────────────────────────────────────
app = FastAPI(title="Datasheet Extractor V7 (Ultra-Accuracy)")

@app.post("/extract")
async def extract_api(files: List[UploadFile] = File(...)):
    """
    高精度 API 端點：
    支援多檔上傳，並在背景執行緒中並發執行雙代理自我修正抽取。
    """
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
            
        # 2. 併發處理
        max_workers = min(len(local_pdfs), 4)
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_to_name = {
                executor.submit(process_single_pdf, pdf, work_dir): pdf.name 
                for pdf in local_pdfs
            }
            
            for future in concurrent.futures.as_completed(future_to_name):
                name = future_to_name[future]
                try:
                    res = future.result()
                    results.append(res)
                except Exception as e:
                    log.error(f"[{name}] API 處理失敗: {e}")
                    results.append({"_source": name, "_error": str(e)})
                    
    return results

# ─────────────────────────────────────────────
# 掛載 Gradio UI & 首頁重定向 (利用 Middleware 強效攔截 /ui 確保重定向至 /ui/)
# ─────────────────────────────────────────────
from fastapi import Request
from fastapi.responses import RedirectResponse

@app.middleware("http")
async def redirect_middleware(request: Request, call_next):
    # 💡 在路由匹配前攔截，將 /ui 強制重定向至 /ui/，避免 Gradio 靜態資源加載 404
    if request.url.path == "/ui":
        return RedirectResponse(url="/ui/")
    return await call_next(request)

@app.get("/")
async def redirect_to_ui():
    """造訪首頁時自動重定向至帶有斜線的 Gradio 路由，確保相對路徑靜態資源正確載入"""
    return RedirectResponse(url="/ui/")


log.info("正在載入並配置 Gradio 介面...")
gradio_app = build_ui()
# 💡 保持標準 "/ui" 掛載，確保 Gradio 內部二級路由與靜態資源路徑完全正常
app = gr.mount_gradio_app(app, gradio_app, path="/ui")



# ─────────────────────────────────────────────
# 服務啟動
# ─────────────────────────────────────────────
if __name__ == "__main__":
    log.info("🚀 正在啟動 FastAPI + Gradio 伺服器...")
    # 直接傳遞 app 物件，避免 uvicorn 在子行程載入時因 sys.path 丟失找不到 'src'
    uvicorn.run(app, host="0.0.0.0", port=8000, log_level="info")
