"""
서울시 동별 실거래가 통계 - 설정
================================
환경 변수(.env)에서 API 키와 경로를 로드합니다.
"""

from __future__ import annotations

from pathlib import Path

from dotenv import load_dotenv
from pydantic import Field
from pydantic_settings import BaseSettings

# .env 파일 로드
_BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(_BASE_DIR / ".env")


class PublicDataSettings(BaseSettings):
    """공공데이터포털 (data.go.kr) API 설정"""
    api_key: str = Field(default="", alias="DATA_GO_KR_API_KEY")
    daily_limit: int = 1000


class DataPipelineSettings(BaseSettings):
    """실거래가 데이터 파이프라인 설정"""
    pyoje_dir: str = Field(default="", alias="PYOJE_CSV_DIR")
    cache_dir: str = Field(
        default=str(_BASE_DIR / "data" / "cache"),
        alias="DATA_CACHE_DIR",
    )
    manual_dir: str = Field(
        default=str(_BASE_DIR / "data" / "manual"),
        alias="DATA_MANUAL_DIR",
    )
    staleness_days: int = Field(default=7, alias="DATA_STALENESS_DAYS")
    auto_fetch: bool = Field(default=True, alias="DATA_AUTO_FETCH")
    match_tolerance: float = Field(default=0.10, alias="DATA_MATCH_TOLERANCE")


class Settings:
    """전체 설정 통합"""

    def __init__(self) -> None:
        self.public_data = PublicDataSettings()
        self.data_pipeline = DataPipelineSettings()
        self.base_dir = _BASE_DIR


# 싱글턴 인스턴스
settings = Settings()
