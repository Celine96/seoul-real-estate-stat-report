"""
서울시 실거래가 데이터 파이프라인
================================
실거래가 API → 표제부 매칭 → 캐시 CSV 자동 파이프라인

데이터 흐름:
  1순위: API (PublicDataReader → 25개 구 실거래가 + 표제부 매칭)
  2순위: 수동 CSV (data/manual/ 에 배치)
  3순위: 기존 캐시
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

from config.settings import settings

logger = logging.getLogger("rexa.tools.data_pipeline")

# API 컬럼 → 매칭 CSV 컬럼 매핑
_API_TO_CSV_COLUMNS = {
    "건물유형": "유형",
    "건물주용도": "건축물주용도",
    "용도지역": "용도지역",
    "건물면적": "전용/연면적(㎡)",
    "대지면적": "대지면적(㎡)",
    "건축년도": "건축년도",
    "층": "층",
    "매도자": "매도",
    "매수자": "매수",
    "계약일": "계약일",
    "거래유형": "거래유형",
    "중개사소재지": "중개사소재지",
    "해제사유발생일": "해제사유발생일",
}


class RealEstateDataPipeline:
    """실거래가 → 표제부 매칭 → 캐시 CSV 자동 파이프라인"""

    def __init__(self) -> None:
        self._cache_dir: Path = Path()
        self._manual_dir: Path = Path()
        self._pyoje_dir: Path = Path()
        self._staleness_days: int = 7
        self._auto_fetch: bool = True
        self._match_tolerance: float = 0.10
        self._initialized = False
        # 표제부 데이터 메모리 캐시 (구_동 키, 최대 100 엔트리)
        self._pyoje_cache: dict[str, pd.DataFrame] = {}
        self._pyoje_cache_max: int = 100
        # 법정동코드 매핑 캐시
        self._bdong_codes: Optional[pd.DataFrame] = None

    def initialize(self) -> None:
        """파이프라인 초기화: 디렉토리 생성"""
        cfg = settings.data_pipeline
        self._cache_dir = Path(cfg.cache_dir)
        self._manual_dir = Path(cfg.manual_dir)
        self._pyoje_dir = Path(cfg.pyoje_dir)
        self._staleness_days = cfg.staleness_days
        self._auto_fetch = cfg.auto_fetch
        self._match_tolerance = cfg.match_tolerance

        self._cache_dir.mkdir(parents=True, exist_ok=True)
        self._manual_dir.mkdir(parents=True, exist_ok=True)

        self._initialized = True
        logger.info(
            f"데이터 파이프라인 초기화 완료 "
            f"(캐시: {self._cache_dir}, 유효기간: {self._staleness_days}일)"
        )

    # ─── Public API ───

    def ensure_fresh_data(self) -> Path:
        """메인 진입점. 신선한 매칭 CSV 경로를 반환합니다.

        캐시 확인 → API/수동 → 매칭 → 저장 순서로 진행.
        """
        if not self._initialized:
            self.initialize()

        # 1. 캐시가 신선하면 그대로 사용
        cached = self.get_cached_csv_path()
        if cached and not self.is_cache_stale():
            logger.info(f"캐시 CSV 사용 (신선): {cached.name}")
            return cached

        # 2. API 자동 조회
        if self._auto_fetch:
            try:
                df_trades = self.fetch_from_api()
                if not df_trades.empty:
                    df_normalized = self._normalize_columns(df_trades, source="api")
                    df_matched = self._bulk_match(df_normalized)
                    now = datetime.now()
                    ym = now.strftime("%Y%m")
                    result_path = self._save_cache(df_matched, ym)
                    self._cleanup_cache(keep_n=3)
                    logger.info(
                        f"API 파이프라인 완료: {len(df_matched)}건 → {result_path.name}"
                    )
                    return result_path
            except Exception as e:
                logger.warning(f"API 파이프라인 실패: {e}")

        # 3. 수동 CSV
        df_manual = self.load_manual_csv()
        if df_manual is not None and not df_manual.empty:
            try:
                df_normalized = self._normalize_columns(df_manual, source="manual")
                df_matched = self._bulk_match(df_normalized)
                now = datetime.now()
                ym = now.strftime("%Y%m")
                result_path = self._save_cache(df_matched, ym)
                self._cleanup_cache(keep_n=3)
                logger.info(
                    f"수동 CSV 파이프라인 완료: {len(df_matched)}건 → {result_path.name}"
                )
                return result_path
            except Exception as e:
                logger.warning(f"수동 CSV 파이프라인 실패: {e}")

        # 4. 기존 캐시 (오래되었어도 사용)
        if cached and cached.exists():
            logger.info(f"오래된 캐시 CSV 사용 (폴백): {cached.name}")
            return cached

        raise FileNotFoundError("사용 가능한 실거래가 데이터가 없습니다")

    def get_cached_csv_path(self) -> Optional[Path]:
        """data/cache/ 에서 가장 최신 매칭 CSV를 반환합니다."""
        if not self._cache_dir.exists():
            return None
        csvs = sorted(
            self._cache_dir.glob("matched_*.csv"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        return csvs[0] if csvs else None

    def is_cache_stale(self) -> bool:
        """캐시 CSV가 staleness_days를 초과했는지 확인합니다."""
        cached = self.get_cached_csv_path()
        if not cached:
            return True
        mtime = datetime.fromtimestamp(cached.stat().st_mtime)
        age = datetime.now() - mtime
        return age > timedelta(days=self._staleness_days)

    # ─── Step 1: 실거래가 취득 ───

    def fetch_from_api(self, year_month: str = "") -> pd.DataFrame:
        """PublicDataReader → 서울 25개 구 상업업무용 매매 조회.

        이번 달 데이터가 없으면 전달로 폴백합니다.
        """
        from tools.gu_codes import SEOUL_GU_CODES

        api_key = settings.public_data.api_key
        if not api_key or api_key == "여기에_디코딩키를_붙여넣으세요":
            logger.warning("DATA_GO_KR_API_KEY 미설정 - API 조회 불가")
            return pd.DataFrame()

        try:
            from PublicDataReader import TransactionPrice
            tp = TransactionPrice(api_key)
        except Exception as e:
            logger.error(f"TransactionPrice 초기화 실패: {e}")
            return pd.DataFrame()

        now = datetime.now()
        if not year_month:
            year_month = now.strftime("%Y%m")

        # 전달 계산
        prev_month = now.month - 1 if now.month > 1 else 12
        prev_year = now.year if now.month > 1 else now.year - 1
        ym_prev = f"{prev_year}{prev_month:02d}"

        all_dfs: list[pd.DataFrame] = []
        api_calls = 0

        for gu_name, gu_code in SEOUL_GU_CODES.items():
            max_retries = 2
            for attempt in range(max_retries):
                try:
                    df = tp.get_data(
                        property_type="상업업무용",
                        trade_type="매매",
                        sigungu_code=gu_code,
                        year_month=year_month,
                    )
                    api_calls += 1

                    if df is None or df.empty:
                        # 이번 달 데이터 없으면 전달 시도
                        df = tp.get_data(
                            property_type="상업업무용",
                            trade_type="매매",
                            sigungu_code=gu_code,
                            year_month=ym_prev,
                        )
                        api_calls += 1

                    if df is not None and not df.empty:
                        # 구 이름 보존 (API는 시군구에 구 이름만 반환)
                        df["_gu_name"] = gu_name
                        all_dfs.append(df)
                        logger.debug(f"API 조회: {gu_name} - {len(df)}건")
                    break  # 성공 시 재시도 루프 탈출

                except Exception as e:
                    if attempt < max_retries - 1:
                        import time
                        time.sleep(1)
                        logger.info(f"API 재시도 ({gu_name}): {attempt + 2}/{max_retries}")
                    else:
                        logger.warning(f"API 조회 실패 ({gu_name}): {e} ({max_retries}회 시도)")
                    continue

        logger.info(f"API 조회 완료: {len(all_dfs)}개 구, API 호출 {api_calls}회")

        if not all_dfs:
            return pd.DataFrame()

        return pd.concat(all_dfs, ignore_index=True)

    def fetch_from_api_multi_month(self, months: int = 12) -> pd.DataFrame:
        """최근 N개월 실거래가를 API로 조회합니다.

        Args:
            months: 조회 개월 수 (기본 12개월)

        Returns:
            전체 기간 합산 DataFrame
        """
        now = datetime.now()
        all_dfs: list[pd.DataFrame] = []
        success_count = 0
        fail_count = 0

        for i in range(months):
            # i개월 전 계산 (dateutil 사용)
            try:
                from dateutil.relativedelta import relativedelta
                target_date = now - relativedelta(months=i + 1)
            except ImportError:
                # dateutil 없으면 기존 modulo 방식 폴백
                target_val = now.month - 1 - i
                y = now.year + (target_val // 12)
                m = target_val % 12 + 1
                target_date = datetime(y, m, 1)
            ym = target_date.strftime("%Y%m")

            logger.info(f"API 조회: {ym} ({i+1}/{months})")
            try:
                df = self.fetch_from_api(year_month=ym)
                if not df.empty:
                    all_dfs.append(df)
                    success_count += 1
                    logger.info(f"  -> {len(df)}건")
                else:
                    success_count += 1  # 0건도 정상 응답
                    logger.info(f"  -> 0건")
            except Exception as e:
                fail_count += 1
                logger.warning(f"  -> 실패: {e}")
                continue

        # 실패율 체크
        success_rate = success_count / months if months > 0 else 0
        if fail_count > 0:
            logger.warning(
                f"API 조회 결과: {success_count}/{months}개월 성공, "
                f"{fail_count}개월 실패 (성공률 {success_rate:.0%})"
            )
        if success_rate < 0.8:
            logger.error(
                f"API 성공률 {success_rate:.0%} < 80%: "
                f"데이터 신뢰도가 낮을 수 있습니다. "
                f"네트워크/API 상태를 확인하세요."
            )

        if not all_dfs:
            return pd.DataFrame()

        result = pd.concat(all_dfs, ignore_index=True)
        logger.info(f"전체 {months}개월 API 조회 완료: {len(result)}건 (성공 {success_count}/{months})")
        return result

    def load_manual_csv(self) -> Optional[pd.DataFrame]:
        """data/manual/ 에서 수동 다운로드 CSV를 로드합니다.

        파일 패턴: *실거래가*.csv 또는 *상업*.csv
        """
        if not self._manual_dir.exists():
            return None

        csv_files = list(self._manual_dir.glob("*.csv"))
        if not csv_files:
            return None

        # 가장 최근 파일 사용
        csv_files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        csv_path = csv_files[0]

        for encoding in ["utf-8-sig", "euc-kr", "cp949"]:
            try:
                df = pd.read_csv(csv_path, encoding=encoding)
                logger.info(f"수동 CSV 로드: {csv_path.name} ({len(df)}건, {encoding})")
                return df
            except (UnicodeDecodeError, UnicodeError):
                continue

        logger.warning(f"수동 CSV 인코딩 실패: {csv_path.name}")
        return None

    # ─── Step 2: 컬럼 정규화 ───

    def _normalize_columns(self, df: pd.DataFrame, source: str = "api") -> pd.DataFrame:
        """API/수동 CSV → 통일 포맷 (매칭 CSV 기준)으로 변환합니다."""
        result = pd.DataFrame()

        if source == "api":
            # 시군구: "강남구" → "서울특별시 강남구 논현동"
            if "시군구" in df.columns and "법정동" in df.columns:
                result["시군구"] = "서울특별시 " + df["시군구"].astype(str) + " " + df["법정동"].astype(str)
            elif "시군구" in df.columns:
                result["시군구"] = "서울특별시 " + df["시군구"].astype(str)

            # 지번: "서울특별시 구 동 번지" 형태로
            if "시군구" in df.columns and "법정동" in df.columns and "지번" in df.columns:
                result["지번"] = (
                    "서울특별시 "
                    + df["시군구"].astype(str) + " "
                    + df["법정동"].astype(str) + " "
                    + df["지번"].astype(str)
                )
            elif "지번" in df.columns:
                result["지번"] = df["지번"].astype(str)

            # 도로명 (API에는 없음 → 빈값)
            result["도로명"] = ""

            # 거래금액: 숫자 → 쉼표 포맷
            if "거래금액" in df.columns:
                result["거래금액(만원)"] = df["거래금액"].apply(
                    lambda x: f"{int(x):,}" if pd.notna(x) else ""
                )

            # 계약년월: 계약년도 + 계약월 → YYYYMM
            if "계약년도" in df.columns and "계약월" in df.columns:
                result["계약년월"] = (
                    df["계약년도"].astype(str)
                    + df["계약월"].apply(lambda x: f"{int(x):02d}" if pd.notna(x) else "00")
                )

            # 직접 매핑 컬럼
            for api_col, csv_col in _API_TO_CSV_COLUMNS.items():
                if api_col in df.columns:
                    result[csv_col] = df[api_col]

            # NO 컬럼 (순번)
            result["NO"] = range(1, len(df) + 1)

            # 도로조건, 지분구분 (API에 없음)
            result["도로조건"] = ""
            result["지분구분"] = ""

        elif source == "manual":
            # 수동 CSV는 이미 기존 포맷일 가능성이 높음
            # 필요 컬럼 존재 여부 확인
            required = ["시군구", "지번", "거래금액(만원)"]
            if all(col in df.columns for col in required):
                result = df.copy()
            else:
                # 컬럼명 매핑 시도 (data.go.kr 다운로드 CSV)
                rename_map = {}
                if "거래금액" in df.columns and "거래금액(만원)" not in df.columns:
                    rename_map["거래금액"] = "거래금액(만원)"
                if rename_map:
                    result = df.rename(columns=rename_map)
                else:
                    result = df.copy()

        # 표제부 매칭 결과 컬럼 초기화
        for col in ["대지위치_표제부", "도로명대지위치_표제부", "매칭단계"]:
            if col not in result.columns:
                result[col] = ""

        return result

    # ─── Step 3: 3단계 표제부 매칭 ───

    def _bulk_match(self, df_trades: pd.DataFrame) -> pd.DataFrame:
        """전체 거래 데이터에 표제부 매칭을 수행합니다.

        마스킹 지번(**) 복원:
          Stage 1: 정확매칭 (연면적+대지면적+건축년도)
          Stage 2: 건축년도+연면적
          Stage 3: ±tolerance 오차범위
        """
        df = df_trades.copy()

        # 매칭 키 숫자 변환
        df["_연면적"] = pd.to_numeric(df.get("전용/연면적(㎡)"), errors="coerce")
        df["_대지면적"] = pd.to_numeric(df.get("대지면적(㎡)"), errors="coerce")
        df["_건축년도"] = pd.to_numeric(df.get("건축년도"), errors="coerce")

        # 변환 실패 건수 로그
        for col, orig in [("_연면적", "전용/연면적(㎡)"), ("_대지면적", "대지면적(㎡)"), ("_건축년도", "건축년도")]:
            na_count = df[col].isna().sum() - (df.get(orig).isna().sum() if orig in df.columns else 0)
            if na_count > 0:
                logger.warning(f"{orig}: 숫자 변환 실패 {na_count}건")

        # 구별로 표제부 로드 & 매칭 (1차: API, 2차: CSV 폴백)
        matched_count = 0
        total_masked = 0
        unmatched_indices: list[tuple[int, str, str]] = []  # (idx, gu, dong)

        total_rows = len(df)
        log_interval = max(total_rows // 10, 1)  # 10% 단위 로그

        for i, (idx, row) in enumerate(df.iterrows()):
            if i > 0 and i % log_interval == 0:
                logger.info(f"표제부 매칭 진행: {i}/{total_rows} ({i/total_rows:.0%})")

            jibun = str(row.get("지번", ""))
            if "*" not in jibun:
                continue

            total_masked += 1

            # 시군구에서 구/동 추출
            sigungu = str(row.get("시군구", ""))
            gu_match = re.search(r"(\S+구)\s*(\S+[동가])?", sigungu)
            if not gu_match:
                continue
            gu_name = gu_match.group(1)
            dong_name = gu_match.group(2) or ""

            building_area = row.get("_연면적")
            land_area = row.get("_대지면적")
            build_year = row.get("_건축년도")

            if pd.isna(building_area) or pd.isna(build_year):
                continue

            # 1차: API 우선 표제부 조회
            df_pyoje = self._load_pyoje_data(gu_name, dong_name)
            if df_pyoje.empty:
                unmatched_indices.append((idx, gu_name, dong_name))
                continue

            match_result = self._match_single(
                df_pyoje, building_area, land_area, build_year
            )
            if match_result:
                df.at[idx, "대지위치_표제부"] = match_result["address"]
                df.at[idx, "도로명대지위치_표제부"] = match_result["road_address"]
                df.at[idx, "매칭단계"] = match_result["match_stage"]
                matched_count += 1
            else:
                unmatched_indices.append((idx, gu_name, dong_name))

        # 2차: 미매칭 건에 대해 CSV 폴백 (API 데이터가 불완전할 수 있으므로)
        if unmatched_indices:
            csv_retry_count = 0
            for idx, gu_name, dong_name in unmatched_indices:
                row = df.loc[idx]
                building_area = row.get("_연면적")
                land_area = row.get("_대지면적")
                build_year = row.get("_건축년도")
                if pd.isna(building_area) or pd.isna(build_year):
                    continue

                # CSV는 구 단위 전체 데이터 (API보다 완전)
                df_pyoje_csv = self._load_pyoje_csv(gu_name)
                if df_pyoje_csv.empty:
                    continue

                match_result = self._match_single(
                    df_pyoje_csv, building_area, land_area, build_year
                )
                if match_result:
                    df.at[idx, "대지위치_표제부"] = match_result["address"]
                    df.at[idx, "도로명대지위치_표제부"] = match_result["road_address"]
                    df.at[idx, "매칭단계"] = match_result["match_stage"] + " (CSV폴백)"
                    matched_count += 1
                    csv_retry_count += 1

            if csv_retry_count > 0:
                logger.info(f"CSV 폴백 매칭: {csv_retry_count}건 추가 복원")

        # 임시 컬럼 제거
        df = df.drop(columns=["_연면적", "_대지면적", "_건축년도"], errors="ignore")

        logger.info(
            f"표제부 매칭 완료: 마스킹 {total_masked}건 중 {matched_count}건 복원 "
            f"({matched_count / total_masked * 100:.0f}%)" if total_masked > 0
            else "표제부 매칭: 마스킹 지번 없음"
        )

        return df

    def _match_single(
        self,
        df_pyoje: pd.DataFrame,
        building_area: float,
        land_area: float,
        build_year: float,
    ) -> Optional[dict[str, str]]:
        """단일 거래 건에 대해 3단계 표제부 매칭을 수행합니다."""
        tol = self._match_tolerance

        # Stage 1: 정확매칭 (연면적 + 대지면적 + 건축년도)
        if not pd.isna(land_area):
            exact = df_pyoje[
                (df_pyoje["건축년도_매칭"] == build_year)
                & (df_pyoje["연면적_float"] == building_area)
                & (df_pyoje["대지면적_float"] == land_area)
            ]
            if len(exact) > 0:
                return self._extract_match(exact.iloc[0], "1단계: 정확매칭")

        # Stage 2: 건축년도 + 연면적
        step2 = df_pyoje[
            (df_pyoje["건축년도_매칭"] == build_year)
            & (df_pyoje["연면적_float"] == building_area)
        ]
        if len(step2) > 0:
            return self._extract_match(step2.iloc[0], "2단계: 건축년도+연면적")

        # Stage 3: 오차범위 ±tolerance
        if not pd.isna(land_area):
            step3 = df_pyoje[
                (df_pyoje["건축년도_매칭"] == build_year)
                & (df_pyoje["연면적_float"] >= building_area * (1 - tol))
                & (df_pyoje["연면적_float"] <= building_area * (1 + tol))
                & (df_pyoje["대지면적_float"] >= land_area * (1 - tol))
                & (df_pyoje["대지면적_float"] <= land_area * (1 + tol))
            ]
            if len(step3) > 0:
                step3 = step3.copy()
                step3["_diff"] = (
                    abs(step3["연면적_float"] - building_area) / building_area
                    + abs(step3["대지면적_float"] - land_area) / land_area
                )
                best = step3.sort_values("_diff").iloc[0]
                return self._extract_match(best, f"3단계: 오차범위±{tol*100:.0f}%")

        return None

    @staticmethod
    def _extract_match(row: pd.Series, stage: str) -> dict[str, str]:
        """표제부 매칭 결과에서 주소를 추출합니다."""
        daeji = str(row.get("대지위치", "") or "")
        road = str(row.get("도로명대지위치", "") or "")

        address = re.sub(r"번지$", "", daeji).strip()
        road_clean = road.strip()

        return {
            "address": address,
            "road_address": road_clean,
            "match_stage": stage,
        }

    def _evict_pyoje_cache(self) -> None:
        """캐시가 최대 크기를 초과하면 가장 오래된 엔트리를 제거합니다."""
        while len(self._pyoje_cache) >= self._pyoje_cache_max:
            oldest_key = next(iter(self._pyoje_cache))
            del self._pyoje_cache[oldest_key]

    def _load_pyoje_data(self, gu_name: str, dong_name: str = "") -> pd.DataFrame:
        """표제부 데이터를 로드합니다 (API 우선 → CSV 폴백).

        Args:
            gu_name: 구 이름 (예: "강남구")
            dong_name: 동 이름 (예: "논현동") - API 조회 시 사용
        """
        cache_key = f"{gu_name}_{dong_name}" if dong_name else gu_name
        if cache_key in self._pyoje_cache:
            return self._pyoje_cache[cache_key]

        # 1순위: BuildingLedger API
        if dong_name:
            df_api = self._fetch_pyoje_api(gu_name, dong_name)
            if not df_api.empty:
                self._evict_pyoje_cache()
                self._pyoje_cache[cache_key] = df_api
                return df_api

        # 2순위: 로컬 CSV (구 단위 전체)
        # 구 단위 캐시가 있으면 사용
        if gu_name in self._pyoje_cache:
            return self._pyoje_cache[gu_name]

        df_csv = self._load_pyoje_csv(gu_name)
        if not df_csv.empty:
            return df_csv

        return pd.DataFrame()

    def _fetch_pyoje_api(self, gu_name: str, dong_name: str) -> pd.DataFrame:
        """BuildingLedger API로 표제부를 조회합니다."""
        from tools.gu_codes import SEOUL_GU_CODES

        api_key = settings.public_data.api_key
        if not api_key:
            return pd.DataFrame()

        sigungu_code = SEOUL_GU_CODES.get(gu_name, "")
        if not sigungu_code:
            return pd.DataFrame()

        # 법정동코드 조회
        bdong_code = self._get_bdong_code(gu_name, dong_name)
        if not bdong_code:
            logger.debug(f"법정동코드 없음: {gu_name} {dong_name}")
            return pd.DataFrame()

        try:
            import requests
            import xmltodict
            from urllib.parse import unquote

            decoded_key = unquote(api_key)
            url = "http://apis.data.go.kr/1613000/BldRgstHubService/getBrTitleInfo"

            all_items: list[dict] = []
            page = 1
            max_pages = 20  # 최대 20페이지 (2000건)

            while page <= max_pages:
                params = {
                    "serviceKey": decoded_key,
                    "sigunguCd": sigungu_code,
                    "bjdongCd": bdong_code,
                    "numOfRows": "100",
                    "pageNo": str(page),
                }
                resp = requests.get(url, params=params, timeout=10)

                if resp.status_code != 200:
                    logger.warning(
                        f"표제부 API HTTP {resp.status_code}: {gu_name} {dong_name}"
                    )
                    break

                try:
                    data = xmltodict.parse(resp.text)
                except Exception:
                    logger.warning(f"표제부 API XML 파싱 실패: {gu_name} {dong_name}")
                    break

                header = data.get("response", {}).get("header", {})
                if header.get("resultCode") != "00":
                    logger.warning(
                        f"표제부 API 에러: {header.get('resultMsg')}"
                    )
                    break

                body = data.get("response", {}).get("body", {})
                items = body.get("items", {}).get("item", [])
                if not items:
                    break
                if isinstance(items, dict):
                    items = [items]

                all_items.extend(items)

                total_count = int(body.get("totalCount", 0))
                if page * 100 >= total_count:
                    break
                page += 1

            if not all_items:
                return pd.DataFrame()

            # API 응답 → 매칭용 DataFrame 변환
            df = pd.DataFrame(all_items)
            result = pd.DataFrame()
            result["대지위치"] = df.get("platPlc", "")
            result["도로명대지위치"] = df.get("newPlatPlc", "")
            result["연면적(㎡)"] = pd.to_numeric(df.get("totArea"), errors="coerce")
            result["대지면적(㎡)"] = pd.to_numeric(df.get("platArea"), errors="coerce")
            result["사용승인일"] = df.get("useAprDay", "")

            # 매칭용 파생 컬럼
            result["건축년도_매칭"] = pd.to_numeric(
                result["사용승인일"].astype(str).str[:4], errors="coerce"
            )
            result["연면적_float"] = result["연면적(㎡)"]
            result["대지면적_float"] = result["대지면적(㎡)"]
            result = result.dropna(subset=["건축년도_매칭", "연면적_float"])

            logger.info(
                f"표제부 API 조회: {gu_name} {dong_name} - {len(result)}건 "
                f"(페이지 {page})"
            )
            return result

        except Exception as e:
            logger.warning(f"표제부 API 조회 실패 ({gu_name} {dong_name}): {e}")
            return pd.DataFrame()

    def _get_bdong_code(self, gu_name: str, dong_name: str) -> str:
        """법정동 코드를 조회합니다 (PublicDataReader code_bdong 활용)."""
        try:
            if self._bdong_codes is None:
                import PublicDataReader as pdr
                self._bdong_codes = pdr.code_bdong()

            df = self._bdong_codes
            # 서울 + 해당 구 + 말소되지 않은 것
            mask = (
                (df["시도명"] == "서울특별시")
                & (df["시군구명"] == gu_name)
                & (df["읍면동명"] == dong_name)
                & (df["말소일자"].isna() | (df["말소일자"] == ""))
            )
            matches = df[mask]
            if matches.empty:
                return ""

            # 법정동코드에서 시군구(5자리) 이후 5자리 추출
            full_code = str(matches.iloc[0]["법정동코드"])
            # 전체 10자리 중 앞 5자리=시군구, 뒤 5자리=법정동
            bdong_code = full_code[5:10] if len(full_code) >= 10 else ""
            return bdong_code

        except Exception as e:
            logger.debug(f"법정동코드 조회 실패 ({gu_name} {dong_name}): {e}")
            return ""

    def _load_pyoje_csv(self, gu_name: str) -> pd.DataFrame:
        """구별 건축물대장 표제부 CSV를 로드합니다 (캐시 사용)."""
        if gu_name in self._pyoje_cache:
            return self._pyoje_cache[gu_name]

        if not self._pyoje_dir.exists():
            return pd.DataFrame()

        matches = list(self._pyoje_dir.glob(f"*{gu_name}*"))
        if not matches:
            return pd.DataFrame()

        csv_path = matches[0]
        try:
            df = pd.read_csv(csv_path, encoding="utf-8-sig", low_memory=False)

            cols_needed = ["대지위치", "도로명대지위치", "연면적(㎡)", "대지면적(㎡)", "사용승인일"]
            for c in cols_needed:
                if c not in df.columns:
                    return pd.DataFrame()

            df = df[cols_needed].copy()
            df["건축년도_매칭"] = pd.to_numeric(
                df["사용승인일"].astype(str).str[:4], errors="coerce"
            )
            df["연면적_float"] = pd.to_numeric(df["연면적(㎡)"], errors="coerce")
            df["대지면적_float"] = pd.to_numeric(df["대지면적(㎡)"], errors="coerce")
            df = df.dropna(subset=["건축년도_매칭", "연면적_float"])

            self._evict_pyoje_cache()
            self._pyoje_cache[gu_name] = df
            logger.debug(f"표제부 CSV 로드: {gu_name} - {len(df)}건")
            return df

        except Exception as e:
            logger.error(f"표제부 CSV 로드 실패 ({gu_name}): {e}")
            return pd.DataFrame()

    # ─── Step 4: 캐시 관리 ───

    def _save_cache(self, df: pd.DataFrame, year_month: str) -> Path:
        """매칭 완료 CSV를 캐시 디렉토리에 저장합니다."""
        timestamp = datetime.now().strftime("%Y%m%d")
        filename = f"matched_{year_month}_{timestamp}.csv"
        path = self._cache_dir / filename
        df.to_csv(path, index=False, encoding="utf-8-sig")
        logger.info(f"캐시 저장: {filename} ({len(df)}건)")
        return path

    def _cleanup_cache(self, keep_n: int = 3) -> None:
        """오래된 캐시를 삭제합니다 (최근 keep_n개만 유지)."""
        csvs = sorted(
            self._cache_dir.glob("matched_*.csv"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for old_csv in csvs[keep_n:]:
            old_csv.unlink()
            logger.info(f"오래된 캐시 삭제: {old_csv.name}")


# 전역 싱글턴
data_pipeline = RealEstateDataPipeline()
