from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    data_dir: Path = Path("data")
    owner_qq: int = Field(default=0, ge=0)
    bot_qq: int = Field(default=0, ge=0)
    bot_bind_host: str = "0.0.0.0"
    bot_port: int = Field(default=8080, ge=1, le=65535)
    allowed_groups: str = ""
    timezone: str = "Asia/Hong_Kong"
    onebot_access_token: SecretStr = SecretStr("")
    napcat_http_url: str = "http://napcat:5700"
    llm_base_url: str = ""
    llm_api_key: SecretStr = SecretStr("")
    llm_model: str = ""
    llm_summary_model: str = ""
    llm_timeout_seconds: float = Field(default=60, gt=0)
    llm_token_parameter: str = "max_tokens"
    llm_temperature_enabled: bool = True
    llm_max_tokens: int = Field(default=2048, ge=128, le=16384)
    chat_enabled: bool = True
    chat_keep_turns: int = Field(default=20, ge=1, le=100)
    chat_system_prompt: str = "你是用户的QQ助手，使用中文清晰简洁地回答。你只能聊天，不能访问邮件、提醒、其他会话或执行命令。"
    private_chat_persona: Literal["default", "kurisu"] = "default"
    private_chat_system_prompt: str = ""
    private_chat_role_reminder: bool = True
    group_chat_persona: Literal["default", "kurisu"] = "default"
    group_chat_role_reminder: bool = True
    private_chat_temperature: float = Field(default=0.7, ge=0, le=2)
    private_chat_thinking: Literal["provider_default", "enabled", "disabled"] = "provider_default"
    gmail_enabled: bool = True
    gmail_query: str = "in:inbox -category:promotions -category:social -in:spam -in:trash"
    gmail_poll_seconds: float = Field(default=60, ge=1)
    gmail_summary_threshold: int = Field(default=1200, ge=100)
    gmail_client_file: Path = Path("secrets/gmail/gmail-client.json")
    gmail_token_file: Path = Path("secrets/gmail/gmail-token.json")
    ddl_enabled: bool = True
    ddl_poll_seconds: float = Field(default=15, ge=1)
    steam_enabled: bool = True
    itad_api_key: SecretStr = SecretStr("")
    steam_country: str = "CN"
    steam_currency: str = "CNY"
    steam_popular_limit: int = Field(default=500, ge=1, le=500)
    steam_min_discount: int = Field(default=30, ge=0, le=100)
    steam_digest_hour: int = Field(default=19, ge=0, le=23)
    steam_digest_limit: int = Field(default=10, ge=1, le=30)
    steam_poll_seconds: float = Field(default=3600, ge=60)
    notification_interval: float = Field(default=2, ge=0.5)
    chatgpt_web_enabled: bool = False
    chatgpt_web_url: str = "http://chatgpt-web:8090"
    chatgpt_web_token: SecretStr = SecretStr("")
    chatgpt_web_profile_dir: Path = Path("data/chatgpt-web/profile")
    chatgpt_web_timeout_seconds: float = Field(default=180, ge=10, le=600)
    chatgpt_web_headless: bool = False
    chatgpt_web_base_url: str = "https://chatgpt.com"
    chatgpt_web_vnc_password: SecretStr = SecretStr("")

    @property
    def database_path(self) -> Path:
        return self.data_dir / "bot.sqlite3"

    @property
    def group_ids(self) -> list[int]:
        return sorted({int(x.strip()) for x in self.allowed_groups.split(",") if x.strip()})
