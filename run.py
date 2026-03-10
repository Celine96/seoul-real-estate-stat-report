"""
서울시 동별 실거래가 통계 레포트 자동화
======================================
1. 국토부 API로 최근 12개월 상업용 부동산 실거래가 조회
2. 건축물대장 표제부 매칭 (마스킹 지번 복원)
3. 동별 평단가 분석 → 누적 1년 + 직전달 리포트 (Excel + HTML)

사용법:
    python run.py
"""
import logging
import sys
from datetime import datetime
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
)
logger = logging.getLogger("run")


def main():
    try:
        from tools.data_pipeline import data_pipeline
        from tools.dong_price_analysis import run_analysis
    except ImportError as e:
        logger.error(f"필수 모듈 임포트 실패: {e}")
        logger.error("pip install -r requirements.txt 실행 필요")
        return []

    # Step 1: API 12개월 조회 + 표제부 매칭
    logger.info("=" * 50)
    logger.info("Step 1: API 12개월 실거래가 조회 + 표제부 매칭")
    logger.info("=" * 50)
    data_pipeline.initialize()

    try:
        df_trades = data_pipeline.fetch_from_api_multi_month(months=12)
        if not df_trades.empty:
            logger.info(f"API 조회 완료: {len(df_trades)}건, 표제부 매칭 시작...")
            df_normalized = data_pipeline._normalize_columns(df_trades, source="api")
            df_matched = data_pipeline._bulk_match(df_normalized)
            ym = datetime.now().strftime("%Y%m")
            csv_path = data_pipeline._save_cache(df_matched, ym)
            data_pipeline._cleanup_cache(keep_n=3)
            logger.info(f"매칭 완료: {len(df_matched)}건 -> {csv_path.name}")
        else:
            logger.warning("API 데이터 없음, 기존 캐시 사용")
            csv_path = data_pipeline.get_cached_csv_path()
    except Exception as e:
        logger.error(f"API 파이프라인 실패: {e}")
        logger.info("기존 캐시로 폴백")
        csv_path = data_pipeline.get_cached_csv_path()

    if csv_path is None:
        logger.error("사용 가능한 데이터가 없습니다.")
        return []

    # Step 2: 동별 평단가 분석 (누적1년 + 직전달)
    logger.info("=" * 50)
    logger.info("Step 2: 동별 평단가 분석 (누적1년 + 직전달)")
    logger.info("=" * 50)
    output_dir = Path("output/reports")
    results = run_analysis(csv_path=csv_path, output_dir=output_dir)

    # Step 3: 결과 열기
    import webbrowser
    for s in results:
        html_path = Path(s["html_path"])
        if html_path.exists():
            webbrowser.open(str(html_path.resolve()))
    logger.info("HTML 대시보드를 브라우저에서 열었습니다.")

    return results


if __name__ == "__main__":
    main()
