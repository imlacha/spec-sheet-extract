from pathlib import Path
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# 工作目錄配置
ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_WORK_DIR = ROOT_DIR / "temp_workspace"
DEFAULT_WORK_DIR.mkdir(parents=True, exist_ok=True)

class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=Path(__file__).resolve().parent / ".env",
        env_file_encoding="utf-8",
        extra="ignore"
    )

    AZURE_OPENAI_API_KEY: str = Field(..., description="Azure OpenAI API key")
    AZURE_OPENAI_ENDPOINT: str = Field(..., description="Azure OpenAI endpoint")
    AZURE_OPENAI_API_VERSION: str = Field("2024-08-01-preview", description="Azure OpenAI API version")
    AZURE_DEPLOYMENT_NAME: str = Field("gpt-4.1-mini", description="Azure OpenAI model deployment name")

# 實例化 Settings 物件，這會自動載入 .env 檔案並驗證環境變數
settings = Settings()

# 導出配置變數，確保與現有核心程式碼 (如 core.py) 完全相容
AZURE_OPENAI_API_KEY = settings.AZURE_OPENAI_API_KEY
AZURE_OPENAI_ENDPOINT = settings.AZURE_OPENAI_ENDPOINT
AZURE_OPENAI_API_VERSION = settings.AZURE_OPENAI_API_VERSION
AZURE_DEPLOYMENT_NAME = settings.AZURE_DEPLOYMENT_NAME
