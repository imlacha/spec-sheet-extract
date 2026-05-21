import os
from pathlib import Path
from dotenv import load_dotenv

# 載入 .env 檔案
load_dotenv()

# 工作目錄配置
ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_WORK_DIR = ROOT_DIR / "temp_workspace"
DEFAULT_WORK_DIR.mkdir(parents=True, exist_ok=True)

# Azure OpenAI 配置
AZURE_OPENAI_API_KEY = os.getenv("AZURE_OPENAI_API_KEY")
AZURE_OPENAI_ENDPOINT = os.getenv("AZURE_OPENAI_ENDPOINT")
AZURE_OPENAI_API_VERSION = os.getenv("AZURE_OPENAI_API_VERSION", "2024-08-01-preview")
AZURE_DEPLOYMENT_NAME = os.getenv("AZURE_DEPLOYMENT_NAME", "gpt-4.1-mini")

# 驗證必要環境變數
if not AZURE_OPENAI_API_KEY or not AZURE_OPENAI_ENDPOINT:
    raise ValueError("環境變數錯誤：請確認 .env 中已設定 AZURE_OPENAI_API_KEY 與 AZURE_OPENAI_ENDPOINT")
