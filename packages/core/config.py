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
    qq_protocol_backend: Literal["napcat", "neronet"] = "napcat"
    napcat_http_url: str = "http://napcat:5700"
    # Independent credentials for opt-in group text tasks. Never inherit the main API key.
    hybrid_enabled: bool = False
    local_llm_base_url: str = ""
    local_llm_api_key: SecretStr = Field(default=SecretStr(""), repr=False, exclude=True)
    local_llm_model: str = ""
    local_llm_max_concurrency: int = Field(default=1, ge=1, le=8)
    local_llm_connect_timeout: float = Field(default=3, gt=0, le=10)
    llm_base_url: str = ""
    llm_api_key: SecretStr = SecretStr("")
    llm_model: str = ""
    llm_summary_model: str = ""
    llm_timeout_seconds: float = Field(default=60, gt=0)
    llm_token_parameter: str = "max_tokens"
    llm_temperature_enabled: bool = True
    llm_max_tokens: int = Field(default=2048, ge=128, le=16384)
    chat_enabled: bool = True
    gptlang_enabled: bool = True
    autoreply_enabled: bool = True
    group_profiles_enabled: bool = True
    group_profile_learning_enabled: bool = True
    tibo_enabled: bool = True
    tibo_poll_seconds: float = Field(default=300, ge=60, le=3600)
    refine_enabled: bool = True
    refine_timeout_seconds: float = Field(default=8, gt=0, le=8)
    sticker_enabled: bool = True
    imagesearch_enabled: bool = True
    brave_image_api_key: SecretStr = SecretStr("")
    imagesearch_timeout_seconds: float = Field(default=12, gt=0, le=20)
    linkreader_enabled: bool = True
    url_auto_summary_enabled: bool = True
    chat_keep_turns: int = Field(default=20, ge=1, le=100)
    chat_system_prompt: str = "你是用户的QQ助手，使用中文清晰简洁地回答。你只能使用本轮已授权的工具，不能访问未授权的邮件、其他会话或执行系统命令。"
    private_chat_persona: Literal["default", "kurisu"] = "default"
    private_chat_system_prompt: str = ""
    private_chat_role_reminder: bool = True
    group_chat_persona: Literal["default", "kurisu"] = "default"
    group_chat_role_reminder: bool = True
    group_review_mode: Literal["correct", "rewrite"] = "rewrite"
    group_context_enabled: bool = True
    group_context_messages: int = Field(default=40, ge=1, le=100)
    group_context_max_chars: int = Field(default=12000, ge=1000, le=30000)
    group_context_archive_enabled: bool = True
    group_context_short_ttl_hours: int = Field(default=24, ge=1, le=168)
    group_context_short_max_chars: int = Field(default=700, ge=200, le=2000)
    group_long_term_memory_enabled: bool = True
    group_long_term_memory_max_items: int = Field(default=500, ge=50, le=2000)
    multimodal_enabled: bool = True
    vision_enabled: bool = True
    vision_model: str = ""
    media_max_images: int = Field(default=4, ge=1, le=4)
    media_max_image_bytes: int = Field(default=8 * 1024 * 1024, ge=1024, le=8 * 1024 * 1024)
    media_max_audio_bytes: int = Field(default=10 * 1024 * 1024, ge=1024, le=10 * 1024 * 1024)
    media_timeout_seconds: float = Field(default=15, gt=0, le=60)
    image_history_ttl_seconds: int = Field(default=7 * 86400, ge=60, le=30 * 86400)
    image_history_max_bytes: int = Field(default=256 * 1024 * 1024, ge=8 * 1024 * 1024)
    image_history_max_images: int = Field(default=80, ge=4, le=400)
    network_fake_ip_ranges: str = Field(default="", max_length=256)
    speech_enabled: bool = True
    speech_url: str = "http://speech:8091"
    speech_access_token: SecretStr = SecretStr("")
    speech_timeout_seconds: float = Field(default=60, gt=0, le=120)
    speech_max_audio_bytes: int = Field(default=10 * 1024 * 1024, ge=1024, le=10 * 1024 * 1024)
    speech_model_dir: Path = Path("data/speech-model")
    speech_threads: int = Field(default=2, ge=1, le=4)
    websearch_enabled: bool = True
    websearch_auto: bool = True
    websearch_show_sources: bool = False
    group_research_seconds: float = Field(default=75, gt=0, le=180)
    private_research_seconds: float = Field(default=180, gt=0, le=180)
    chatgpt_search_enabled: bool = False
    chatgpt_search_dir: Path = Path("secrets/kurisu-search")
    chat_backend: Literal["deepseek", "gpt"] = "deepseek"
    chatgpt_chat_enabled: bool = True
    chatgpt_chat_model: str = ""
    private_gpt_proxy: SecretStr = SecretStr("")
    chatgpt_chat_reasoning_effort: Literal["provider_default", "low", "medium", "high", "xhigh", "max"] = "high"
    group_discovery_seconds: float = Field(default=40, gt=0, le=90)
    group_verification_seconds: float = Field(default=18, gt=0, le=60)
    search_turn_seconds: float = Field(default=12, gt=0, le=120)
    search_complex_turn_seconds: float = Field(default=20, gt=0, le=180)
    websearch_api_url: str = "https://api.deepseek.com/v1/tools/search"
    websearch_api_key: SecretStr = SecretStr("")
    websearch_timeout_seconds: float = Field(default=20, gt=0, le=60)
    websearch_max_results: int = Field(default=5, ge=1, le=5)
    private_chat_temperature: float = Field(default=0.7, ge=0, le=2)
    private_chat_thinking: Literal["provider_default", "enabled", "disabled"] = "provider_default"
    group_chat_temperature: float = Field(default=0.7, ge=0, le=2)
    group_chat_thinking: Literal["provider_default", "enabled", "disabled"] = "provider_default"
    gmail_enabled: bool = True
    gmail_query: str = "in:inbox -category:promotions -category:social -in:spam -in:trash"
    gmail_poll_seconds: float = Field(default=60, ge=1)
    gmail_summary_threshold: int = Field(default=1200, ge=100)
    gmail_client_file: Path = Path("secrets/gmail/gmail-client.json")
    gmail_token_file: Path = Path("secrets/gmail/gmail-token.json")
    hustrun_enabled: bool = True
    hustrun_public_url: str = "https://localhost:16100"
    ddl_enabled: bool = True
    ddl_poll_seconds: float = Field(default=15, ge=1)
    steam_enabled: bool = True
    aidaily_enabled: bool = False
    aidaily_research_enabled: bool = True
    cs_enabled: bool = False
    flaresolverr_url: str = ""
    flaresolverr_idle_seconds: int = Field(default=0, ge=0, le=600)
    hltv_mcp_url: str = ""
    hltv_tool_mode: Literal["local", "remote", "off"] = "remote"
    itad_api_key: SecretStr = SecretStr("")
    steam_country: str = "CN"
    steam_currency: str = "CNY"
    steam_popular_limit: int = Field(default=500, ge=1, le=500)
    steam_min_discount: int = Field(default=30, ge=0, le=100)
    # Scheduled bulletins stay off by default: Steam only answers #steam queries
    # unless the owner opts back in to the daily digest and new-low alerts.
    steam_auto_push: bool = False
    steam_digest_hour: int = Field(default=19, ge=0, le=23)
    steam_digest_limit: int = Field(default=10, ge=1, le=30)
    steam_poll_seconds: float = Field(default=3600, ge=60)
    steam_query_timeout: float = Field(default=30, gt=0, le=120)
    steam_query_candidate_limit: int = Field(default=200, ge=10, le=200)
    steam_query_page_size: int = Field(default=10, ge=1, le=10)
    steam_price_cache_ttl: int = Field(default=300, ge=1)
    steam_catalog_cache_ttl: int = Field(default=3600, ge=1)
    steam_metadata_cache_ttl: int = Field(default=86400, ge=1)
    steam_recommend_min_positive: float = Field(default=80, ge=0, le=100)
    steam_recommend_min_reviews: int = Field(default=100, ge=1)
    steam_new_days: int = Field(default=30, ge=1, le=90)
    steam_new_min_positive: float = Field(default=75, ge=0, le=100)
    steam_new_min_reviews: int = Field(default=20, ge=1)
    steam_quality_weight: float = Field(default=0.5, ge=0)
    steam_popularity_weight: float = Field(default=0.3, ge=0)
    steam_value_weight: float = Field(default=0.2, ge=0)
    notification_interval: float = Field(default=2, ge=0.5)
    bili_enabled: bool = True
    bili_max_height: int = Field(default=720, ge=144, le=720)
    bili_max_file_bytes: int = Field(default=300 * 1024 * 1024, ge=1024 * 1024)
    bili_video_max_bytes: int = Field(default=100 * 1024 * 1024, ge=1024 * 1024)
    bili_download_concurrency: int = Field(default=2, ge=1, le=4)
    bili_max_pending: int = Field(default=20, ge=1, le=100)
    bili_user_max_pending: int = Field(default=2, ge=1, le=10)
    bili_download_timeout: float = Field(default=1200, ge=30, le=3600)
    bili_media_timeout: float = Field(default=600, ge=10, le=1800)
    bili_job_ttl: int = Field(default=6 * 3600, ge=600)
    bili_cache_ttl: int = Field(default=86400, ge=3600)
    bili_cache_max_bytes: int = Field(default=5 * 1024 ** 3, ge=1024 * 1024)
    bili_internal_url: str = "http://bilibili:8092"
    pixiv_enabled: bool = True
    pixiv_cookie_file: Path = Path("secrets/pixiv/cookies.txt")
    pixiv_service_token: SecretStr = SecretStr("")
    pixiv_internal_url: str = "http://pixiv:8093"
    pixiv_max_pages: int = Field(default=20, ge=1, le=20)
    pixiv_max_image_bytes: int = Field(default=20 * 1024 * 1024, ge=1024)
    pixiv_max_job_bytes: int = Field(default=200 * 1024 * 1024, ge=1024)
    pixiv_download_concurrency: int = Field(default=2, ge=1, le=4)
    pixiv_max_pending: int = Field(default=20, ge=1, le=100)
    pixiv_user_max_pending: int = Field(default=2, ge=1, le=10)
    pixiv_download_timeout: float = Field(default=300, ge=10, le=1200)
    pixiv_media_timeout: float = Field(default=600, ge=10, le=600)
    pixiv_job_ttl: int = Field(default=6 * 3600, ge=600)
    pixiv_cache_ttl: int = Field(default=86400, ge=60)
    pixiv_cache_max_bytes: int = Field(default=1024 ** 3, ge=1024)
    pixiv_ugoira_max_frames: int = Field(default=240, ge=1, le=1000)
    pixiv_ugoira_max_side: int = Field(default=800, ge=64, le=2000)
    pixiv_ugoira_max_bytes: int = Field(default=64 * 1024 * 1024, ge=1024)
    pixiv_novel_max_chars: int = Field(default=500_000, ge=1000, le=2_000_000)
    pixiv_novel_max_bytes: int = Field(default=8 * 1024 * 1024, ge=1024)
    pixiv_r18_review_enabled: bool = False
    pixiv_review_model: str = ""
    pixiv_review_delivery: Literal["file", "image"] = "file"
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
