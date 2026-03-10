"""
동단위 평단가 분석 도구
========================
실거래가+표제부 매칭 데이터 기반 동별 대지/연면적 평단가 통계

출력:
  1. Excel: 동별 통계 + 원본 데이터 + 구별 요약
  2. HTML: 인터랙티브 대시보드 (plotly)
"""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

logger = logging.getLogger("rexa.tools.dong_price_analysis")

# 평 환산 계수
SQM_PER_PYEONG = 3.3058


# ---------------------------------------------------------------------------
# [C3] 안전한 CSV 로드 헬퍼
# ---------------------------------------------------------------------------
def _safe_read_csv(csv_path: Path) -> pd.DataFrame:
    """여러 인코딩을 시도하여 CSV를 로드합니다. 모두 실패하면 명확한 에러를 발생시킵니다."""
    encodings = ("utf-8-sig", "utf-8", "euc-kr", "cp949")
    last_err: Exception | None = None
    for enc in encodings:
        try:
            return pd.read_csv(csv_path, encoding=enc)
        except (UnicodeDecodeError, UnicodeError) as e:
            last_err = e
            continue
    raise ValueError(
        f"CSV 인코딩 감지 실패: {csv_path.name} "
        f"(시도: {', '.join(encodings)}). 마지막 오류: {last_err}"
    )


def load_matched_data(csv_path: Optional[Path] = None) -> pd.DataFrame:
    """매칭 CSV 로드 → 일반(통건물)만 필터링"""
    if csv_path is None:
        cache_dir = Path("data/cache")
        csvs = sorted(cache_dir.glob("matched_*.csv"))
        if not csvs:
            raise FileNotFoundError("매칭 CSV 없음. data_pipeline.ensure_fresh_data() 먼저 실행하세요.")
        csv_path = csvs[-1]
        logger.info(f"캐시 CSV 사용: {csv_path.name}")

    logger.info(f"데이터 로드: {csv_path}")
    df = _safe_read_csv(csv_path)  # [C3] 인코딩 실패 시 명확한 에러
    logger.info(f"전체 로드: {len(df)}건")

    # 일반(통건물)만
    if "유형" in df.columns:
        before_type = len(df)
        df = df[df["유형"] == "일반"].copy()
        logger.info(f"일반(통건물) {len(df)}건 (집합 {before_type - len(df)}건 제외)")
    else:
        logger.warning("'유형' 컬럼 없음 - 전체 데이터 사용")

    # 해제거래 제외 (캐시: "None"/빈칸, 레거시: "-")
    if "해제사유발생일" in df.columns:
        before_cancel = len(df)
        df = df[
            df["해제사유발생일"].isin(["None", "", "-"])
            | df["해제사유발생일"].isna()
        ].copy()
        cancelled = before_cancel - len(df)
        if cancelled > 0:
            logger.info(f"해제거래 {cancelled}건 제외 -> {len(df)}건")

    # [C2] 숫자 컬럼 사전 변환 (건축년도 포함)
    numeric_cols_to_convert = ["대지면적(㎡)", "전용/연면적(㎡)", "건축년도"]
    for col in numeric_cols_to_convert:
        if col in df.columns:
            before_na = df[col].notna().sum()
            df[col] = pd.to_numeric(df[col], errors="coerce")
            after_na = df[col].notna().sum()
            failed = before_na - after_na
            if failed > 0:
                logger.warning(f"[{col}] 숫자 변환 실패 {failed}건 -> NaN 처리")

    # 대지면적 유효값만 (평단가 계산에 필수)
    before = len(df)
    df = df[df["대지면적(㎡)"].notna() & (df["대지면적(㎡)"] > 0)].copy()
    if len(df) < before:
        logger.info(f"대지면적 없는 건 제외: {before} -> {len(df)}건")

    # [H4] 빈 데이터 조기 차단
    if len(df) == 0:
        raise ValueError(
            "유효한 통건물 거래 데이터가 0건입니다. "
            "CSV 파일과 필터 조건을 확인하세요."
        )

    return df


def calc_price_per_pyeong(df: pd.DataFrame) -> pd.DataFrame:
    """평단가 계산 (대지 기준 + 연면적 기준)"""

    # [C1] 거래금액 안전 파싱: "720,000" → 72000 (만원)
    df["거래금액_만원"] = pd.to_numeric(
        df["거래금액(만원)"].astype(str).str.replace(",", "", regex=False),
        errors="coerce",
    )
    # 변환 실패 로깅
    price_na = df["거래금액_만원"].isna().sum()
    if price_na > 0:
        logger.warning(f"거래금액 파싱 실패 {price_na}건 -> NaN 처리")

    # 만원 → 원
    df["거래금액_원"] = df["거래금액_만원"] * 10_000

    # ㎡ → 평 (이미 load_matched_data에서 numeric 변환 완료)
    df["대지면적_평"] = df["대지면적(㎡)"] / SQM_PER_PYEONG
    df["연면적_평"] = pd.to_numeric(df["전용/연면적(㎡)"], errors="coerce") / SQM_PER_PYEONG

    # 평단가 (만원/평)
    df["대지_평단가_만원"] = np.where(
        df["대지면적_평"] > 0,
        df["거래금액_만원"] / df["대지면적_평"],
        np.nan,
    )
    df["연면적_평단가_만원"] = np.where(
        df["연면적_평"] > 0,
        df["거래금액_만원"] / df["연면적_평"],
        np.nan,
    )

    # [H2] 구/동 파싱 + 실패 검증
    df["구"] = df["시군구"].str.extract(r"(\S+구)")
    df["동"] = df["시군구"].str.extract(r"\S+구\s+(\S+)")

    gu_na = df["구"].isna().sum()
    dong_na = df["동"].isna().sum()
    if gu_na > 0 or dong_na > 0:
        logger.warning(f"주소 파싱 실패: 구 {gu_na}건, 동 {dong_na}건 -> 해당 행 제외")
        df = df.dropna(subset=["구", "동"]).copy()

    return df


def aggregate_by_dong(df: pd.DataFrame) -> pd.DataFrame:
    """동단위 평단가 통계 집계"""
    agg = (
        df.groupby(["구", "동"])
        .agg(
            거래건수=("거래금액_만원", "size"),
            평균_거래금액_만원=("거래금액_만원", "mean"),
            중위_거래금액_만원=("거래금액_만원", "median"),
            최고_거래금액_만원=("거래금액_만원", "max"),
            최저_거래금액_만원=("거래금액_만원", "min"),
            # 대지 평단가
            대지_평단가_평균=("대지_평단가_만원", "mean"),
            대지_평단가_중위=("대지_평단가_만원", "median"),
            대지_평단가_최고=("대지_평단가_만원", "max"),
            대지_평단가_최저=("대지_평단가_만원", "min"),
            # 연면적 평단가
            연면적_평단가_평균=("연면적_평단가_만원", "mean"),
            연면적_평단가_중위=("연면적_평단가_만원", "median"),
            연면적_평단가_최고=("연면적_평단가_만원", "max"),
            연면적_평단가_최저=("연면적_평단가_만원", "min"),
            # 면적 통계
            평균_대지면적_평=("대지면적_평", "mean"),
            평균_연면적_평=("연면적_평", "mean"),
            평균_건축년도=("건축년도", "mean"),
        )
        .reset_index()
    )

    agg["구_동"] = agg["구"] + " " + agg["동"]

    # [H3] 정렬 먼저, round 나중에 (순위 왜곡 방지)
    agg = agg.sort_values(["구", "대지_평단가_평균"], ascending=[True, False])
    numeric_cols = agg.select_dtypes(include=[np.number]).columns
    agg[numeric_cols] = agg[numeric_cols].round(0)

    return agg


def aggregate_by_gu(df: pd.DataFrame) -> pd.DataFrame:
    """구단위 평단가 통계 (요약용)"""
    agg = (
        df.groupby("구")
        .agg(
            거래건수=("거래금액_만원", "size"),
            평균_거래금액_만원=("거래금액_만원", "mean"),
            중위_거래금액_만원=("거래금액_만원", "median"),
            대지_평단가_평균=("대지_평단가_만원", "mean"),
            대지_평단가_중위=("대지_평단가_만원", "median"),
            연면적_평단가_평균=("연면적_평단가_만원", "mean"),
            연면적_평단가_중위=("연면적_평단가_만원", "median"),
        )
        .reset_index()
    )
    # [H3] 정렬 먼저, round 나중에
    agg = agg.sort_values("대지_평단가_평균", ascending=False)
    numeric_cols = agg.select_dtypes(include=[np.number]).columns
    agg[numeric_cols] = agg[numeric_cols].round(0)
    return agg


def _fmt_manwon(val: float) -> str:
    """만원 → 억 표시"""
    if pd.isna(val):
        return "-"
    if val >= 10000:
        return f"{val / 10000:.1f}억"
    return f"{val:,.0f}만"


# [H1] NaN-safe 포맷 for 차트 레이블
def _fmt_label(val: float) -> str:
    """차트 레이블용 포맷. NaN이면 빈 문자열 반환."""
    if pd.isna(val):
        return ""
    if val >= 10000:
        return f"{val / 10000:.1f}억"
    return f"{val:,.0f}만"


def export_excel(
    df_detail: pd.DataFrame,
    df_dong: pd.DataFrame,
    df_gu: pd.DataFrame,
    output_path: Path,
) -> Path:
    """Excel 파일 생성 (3개 시트)"""
    try:
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter
    except ImportError:
        logger.error("openpyxl 미설치. pip install openpyxl 실행 필요")
        raise

    # [H5] 파일 쓰기 에러 처리
    try:
        with pd.ExcelWriter(output_path, engine="openpyxl") as writer:
            # Sheet 1: 동별 통계
            df_dong.to_excel(writer, sheet_name="동별_평단가", index=False)
            # Sheet 2: 구별 요약
            df_gu.to_excel(writer, sheet_name="구별_요약", index=False)
            # Sheet 3: 원본 데이터
            cols_out = [
                "구", "동", "지번", "거래금액(만원)", "거래금액_만원",
                "대지면적(㎡)", "대지면적_평", "대지_평단가_만원",
                "전용/연면적(㎡)", "연면적_평", "연면적_평단가_만원",
                "건축년도", "용도지역", "건축물주용도", "계약년월", "계약일",
                "매도", "매수", "거래유형",
                "대지위치_표제부", "매칭단계",
            ]
            existing = [c for c in cols_out if c in df_detail.columns]
            missing = [c for c in cols_out if c not in df_detail.columns]
            if missing:
                logger.debug(f"Excel 원본데이터 시트 누락 컬럼: {missing}")
            df_detail[existing].to_excel(writer, sheet_name="원본데이터", index=False)

            # 서식 적용
            wb = writer.book
            header_fill = PatternFill(start_color="1F4E79", end_color="1F4E79", fill_type="solid")
            header_font = Font(color="FFFFFF", bold=True, size=11)

            for ws_name in wb.sheetnames:
                ws = wb[ws_name]
                for col_idx in range(1, ws.max_column + 1):
                    cell = ws.cell(row=1, column=col_idx)
                    cell.fill = header_fill
                    cell.font = header_font
                    cell.alignment = Alignment(horizontal="center", wrap_text=True)
                for col_idx in range(1, ws.max_column + 1):
                    max_len = max(
                        len(str(ws.cell(row=r, column=col_idx).value or ""))
                        for r in range(1, min(ws.max_row + 1, 50))
                    )
                    ws.column_dimensions[get_column_letter(col_idx)].width = min(max_len + 4, 30)
                for row in ws.iter_rows(min_row=2, max_row=ws.max_row):
                    for cell in row:
                        if isinstance(cell.value, (int, float)):
                            cell.number_format = "#,##0"
                            cell.alignment = Alignment(horizontal="right")
                ws.auto_filter.ref = ws.dimensions

    except PermissionError:
        logger.error(f"Excel 파일 쓰기 권한 없음: {output_path} (파일이 열려있는지 확인)")
        raise
    except OSError as e:
        logger.error(f"Excel 파일 저장 실패: {output_path} - {e}")
        raise

    logger.info(f"Excel 저장: {output_path}")
    return output_path


def export_html_dashboard(
    df_detail: pd.DataFrame,
    df_dong: pd.DataFrame,
    df_gu: pd.DataFrame,
    output_path: Path,
    year_month: str = "",
) -> Path:
    """인터랙티브 HTML 대시보드 생성"""
    try:
        import plotly.express as px
        import plotly.graph_objects as go
    except ImportError:
        logger.error("plotly 미설치. pip install plotly 실행 필요")
        raise

    if not year_month:
        if "계약년월" in df_detail.columns and len(df_detail) > 0:
            yms = sorted(df_detail["계약년월"].astype(str).unique())
            year_month = f"{yms[0]}-{yms[-1]}" if len(yms) > 1 else (yms[0] if yms else "")
        else:
            year_month = datetime.now().strftime("%Y%m")

    # 기간 표시 포맷
    if "-" in year_month:
        parts = year_month.split("-")
        ym_display = f"{parts[0][:4]}.{parts[0][4:]} ~ {parts[1][:4]}.{parts[1][4:]}"
    elif len(year_month) >= 6:
        ym_display = f"{year_month[:4]}년 {year_month[4:]}월"
    else:
        ym_display = year_month

    # --- Chart 1: 동별 대지 평단가 바차트 (거래 2건 이상) ---
    df_2plus = df_dong[df_dong["거래건수"] >= 2].copy()

    if len(df_2plus) > 0:
        # [H1] NaN-safe 레이블
        df_2plus["평단가_억"] = df_2plus["대지_평단가_평균"].apply(_fmt_label)
        df_2plus["label"] = df_2plus.apply(
            lambda r: f"{r['평단가_억']}/평 ({int(r['거래건수'])}건)" if r["평단가_억"] else f"({int(r['거래건수'])}건)",
            axis=1,
        )
        df_2plus_sorted = df_2plus.sort_values("대지_평단가_평균", ascending=False)

        fig1 = px.bar(
            df_2plus_sorted,
            x="대지_평단가_평균",
            y="구_동",
            color="구",
            orientation="h",
            labels={"대지_평단가_평균": "대지 평단가 (만원/평)", "구_동": ""},
            text="label",
            height=max(400, len(df_2plus) * 40),
        )
        fig1.update_traces(textposition="outside", textfont_size=11)
        fig1.update_layout(
            yaxis=dict(dtick=1, autorange="reversed"),
            margin=dict(l=180, r=120),
            xaxis_tickformat=",",
            showlegend=True,
        )
    else:
        # [H4] 빈 차트 대응
        fig1 = go.Figure()
        fig1.update_layout(
            title="거래 2건 이상인 동이 없습니다",
            height=200,
        )

    # --- Chart 2: 구별 평균 평단가 비교 (높은순 DESC) ---
    df_gu_sorted = df_gu.sort_values("대지_평단가_평균", ascending=True).copy()
    # [H1] NaN-safe 레이블
    df_gu_sorted["평단가_억"] = df_gu_sorted["대지_평단가_평균"].apply(_fmt_label)
    df_gu_sorted["label"] = df_gu_sorted.apply(
        lambda r: f"{r['평단가_억']}/평 ({int(r['거래건수'])}건)" if r["평단가_억"] else f"({int(r['거래건수'])}건)",
        axis=1,
    )

    fig2 = px.bar(
        df_gu_sorted,
        x="대지_평단가_평균",
        y="구",
        orientation="h",
        labels={"대지_평단가_평균": "대지 평단가 (만원/평)", "구": ""},
        text="label",
        color="대지_평단가_평균",
        color_continuous_scale="YlOrRd",
        height=max(400, len(df_gu) * 40),
    )
    fig2.update_traces(textposition="outside", textfont_size=11)
    fig2.update_layout(
        yaxis=dict(categoryorder="array", categoryarray=df_gu_sorted["구"].tolist()),
        margin=dict(r=140),
        xaxis_tickformat=",",
        coloraxis_colorbar_title="만원/평",
    )

    # --- Chart 3: 산점도 - 대지면적 vs 거래금액 ---
    # NaN 행 제거 (scatter에서 에러 방지)
    df_scatter = df_detail.dropna(subset=["대지면적_평", "거래금액_만원", "대지_평단가_만원"]).copy()

    if len(df_scatter) > 0:
        df_scatter["hover_label"] = df_scatter.apply(
            lambda r: (
                f"{r['구']} {r['동']}<br>"
                f"거래금액: {_fmt_manwon(r['거래금액_만원'])}<br>"
                f"대지: {r['대지면적_평']:.0f}평<br>"
                f"평단가: {_fmt_manwon(r['대지_평단가_만원'])}/평<br>"
                f"준공: {int(r['건축년도']) if pd.notna(r.get('건축년도')) else '-'}년"
            ),
            axis=1,
        )

        fig3 = px.scatter(
            df_scatter,
            x="대지면적_평",
            y="거래금액_만원",
            color="구",
            size="대지_평단가_만원",
            custom_data=["hover_label"],
            labels={
                "대지면적_평": "대지면적 (평)",
                "거래금액_만원": "거래금액 (만원)",
                "대지_평단가_만원": "평단가",
            },
            height=550,
        )
        fig3.update_traces(
            hovertemplate="%{customdata[0]}<extra></extra>",
            marker=dict(sizemin=8),
        )
        fig3.update_traces(textposition="top center", textfont_size=9)
        fig3.update_layout(
            xaxis_tickformat=",",
            yaxis_tickformat=",",
            yaxis_title="거래금액 (만원)",
            xaxis_title="대지면적 (평)",
        )
        # 주요 거래 annotation (상위 5건)
        top5 = df_scatter.nlargest(5, "거래금액_만원")
        for _, row in top5.iterrows():
            fig3.add_annotation(
                x=row["대지면적_평"],
                y=row["거래금액_만원"],
                text=f"{row['구']} {row['동']}<br>{_fmt_manwon(row['거래금액_만원'])}",
                showarrow=True,
                arrowhead=2,
                font=dict(size=10),
                bgcolor="rgba(255,255,255,0.8)",
                bordercolor="#ccc",
            )
    else:
        fig3 = go.Figure()
        fig3.update_layout(title="산점도 데이터 없음", height=200)

    # --- Chart 4: 동별 평단가 분포 (boxplot, 3건 이상 동만) ---
    dong_3plus = df_detail.dropna(subset=["대지_평단가_만원"]).copy()
    dong_3plus = dong_3plus.groupby("동").filter(lambda x: len(x) >= 3)
    if len(dong_3plus) > 0:
        fig4 = px.box(
            dong_3plus,
            x="동",
            y="대지_평단가_만원",
            color="구",
            labels={"대지_평단가_만원": "대지 평단가 (만원/평)", "동": ""},
            height=450,
            points="all",
        )
        fig4.update_layout(yaxis_tickformat=",")
    else:
        fig4 = go.Figure()
        fig4.update_layout(title="동별 평단가 분포 (3건 이상 동 없음)", height=200)

    # --- 테이블: 전체 동별 통계 ---
    table_cols = [
        "구", "동", "거래건수",
        "대지_평단가_평균", "대지_평단가_중위", "대지_평단가_최고", "대지_평단가_최저",
        "평균_거래금액_만원", "평균_대지면적_평",
    ]
    existing_cols = [c for c in table_cols if c in df_dong.columns]
    df_table = df_dong[existing_cols].sort_values("대지_평단가_평균", ascending=False).copy()

    table_html = df_table.to_html(
        index=False,
        classes="styled-table",
        float_format=lambda x: f"{x:,.0f}",
        na_rep="-",
    )

    # --- 조합: HTML 대시보드 ---
    today = datetime.now().strftime("%Y-%m-%d")
    html = f"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>서울 상업용 부동산 동별 평단가 - {ym_display}</title>
<script src="https://cdn.plot.ly/plotly-latest.min.js"></script>
<style>
  * {{ margin: 0; padding: 0; box-sizing: border-box; }}
  body {{ font-family: 'Pretendard', 'Noto Sans KR', -apple-system, sans-serif;
         background: #f8fafc; color: #1e293b; }}
  .container {{ max-width: 1200px; margin: 0 auto; padding: 24px; }}
  h1 {{ font-size: 1.8rem; margin-bottom: 8px; color: #0f172a; }}
  .subtitle {{ color: #64748b; margin-bottom: 32px; font-size: 0.95rem; }}
  .card {{ background: white; border-radius: 12px; padding: 24px;
           margin-bottom: 24px; box-shadow: 0 1px 3px rgba(0,0,0,0.1); }}
  .card h2 {{ font-size: 1.1rem; color: #334155; margin-bottom: 16px; }}
  .stats-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
                 gap: 16px; margin-bottom: 32px; }}
  .stat-box {{ background: #0f172a; color: white; border-radius: 10px;
               padding: 20px; text-align: center; }}
  .stat-box .label {{ font-size: 0.8rem; color: #94a3b8; margin-bottom: 4px; }}
  .stat-box .value {{ font-size: 1.6rem; font-weight: 700; color: #f97316; }}
  .stat-box .unit {{ font-size: 0.75rem; color: #94a3b8; }}
  .desc {{ color: #64748b; font-size: 0.85rem; margin-bottom: 16px; line-height: 1.5; }}
  .note {{ background: #fffbeb; border-left: 4px solid #f59e0b;
           padding: 12px 16px; margin: 16px 0; border-radius: 4px;
           font-size: 0.85rem; color: #92400e; }}
  .styled-table {{ width: 100%; border-collapse: collapse; font-size: 0.85rem; }}
  .styled-table th {{ background: #1e293b; color: white; padding: 10px 12px;
                      text-align: right; position: sticky; top: 0; }}
  .styled-table th:nth-child(1), .styled-table th:nth-child(2) {{ text-align: left; }}
  .styled-table td {{ padding: 8px 12px; border-bottom: 1px solid #e2e8f0; text-align: right; }}
  .styled-table td:nth-child(1), .styled-table td:nth-child(2) {{ text-align: left; font-weight: 500; }}
  .styled-table tr:hover {{ background: #f1f5f9; }}
  .footer {{ text-align: center; color: #94a3b8; font-size: 0.75rem;
             margin-top: 40px; padding: 20px; }}
</style>
</head>
<body>
<div class="container">
  <h1>서울 상업용 부동산 동별 평단가 분석</h1>
  <p class="subtitle">{ym_display} 실거래 기준 · 통건물(일반) · 생성일 {today}</p>

  <div class="stats-grid">
    <div class="stat-box">
      <div class="label">분석 대상 (서울 25구 통건물)</div>
      <div class="value">{len(df_detail)}<span class="unit">건</span></div>
    </div>
    <div class="stat-box">
      <div class="label">분석 동 수</div>
      <div class="value">{len(df_dong)}<span class="unit">개 동</span></div>
    </div>
    <div class="stat-box">
      <div class="label">서울 전체 대지 평단가 평균</div>
      <div class="value">{_fmt_manwon(df_detail['대지_평단가_만원'].mean())}<span class="unit">/평</span></div>
    </div>
    <div class="stat-box">
      <div class="label">서울 전체 대지 평단가 중위</div>
      <div class="value">{_fmt_manwon(df_detail['대지_평단가_만원'].median())}<span class="unit">/평</span></div>
    </div>
  </div>

  <!-- 1. 구별 평단가 비교 -->
  <div class="card">
    <h2>1. 구별 대지 평단가 비교</h2>
    <p class="desc">서울 각 구의 상업용 통건물 대지 평단가(만원/평) 평균을 비교합니다. 막대 끝에 평단가와 거래 건수가 표시됩니다.</p>
    <div id="chart2"></div>
  </div>

  <!-- 2. 동별 평단가 전체 테이블 -->
  <div class="card">
    <h2>2. 동별 평단가 전체 테이블</h2>
    <p class="desc">서울 전체 동별 대지 평단가 통계입니다. 평균/중위/최고/최저 평단가(만원/평)와 평균 거래금액, 평균 대지면적을 확인할 수 있습니다.</p>
    <div style="overflow-x: auto; max-height: 700px; overflow-y: auto;">
      {table_html}
    </div>
  </div>

  <!-- 3. 동별 평단가 차트 (2건 이상) -->
  <div class="card">
    <h2>3. 동별 대지 평단가 (2건 이상)</h2>
    <p class="desc">거래 2건 이상인 동의 평균 대지 평단가를 비교합니다. 1건만 있는 동은 통계 신뢰도가 낮아 차트에서 분리했으며, 위 테이블에서 전체 확인 가능합니다.</p>
    <div id="chart1"></div>
  </div>

  <!-- 4. 대지면적 vs 거래금액 -->
  <div class="card">
    <h2>4. 대지면적 vs 거래금액 산점도</h2>
    <p class="desc">각 거래의 대지면적(평)과 거래금액(만원)의 관계를 보여줍니다. 점의 크기는 평단가를 나타내며, 클수록 평단가가 높습니다. 상위 5건 거래에 주소와 금액이 표시됩니다. 점 위에 마우스를 올리면 상세 정보를 확인할 수 있습니다.</p>
    <div id="chart3"></div>
  </div>

  <!-- 5. 동별 평단가 분포 -->
  <div class="card">
    <h2>5. 동별 평단가 분포 (3건 이상)</h2>
    <p class="desc">거래 3건 이상인 동의 평단가 분포를 박스플롯으로 표시합니다. 상자의 중간선이 중위값, 상하 끝이 1/3분위수이며, 점은 개별 거래입니다. 동 내 평단가 편차를 파악하는 데 유용합니다.</p>
    <div id="chart4"></div>
  </div>

  <div class="footer">
    REXA 부동산 AI · 데이터 출처: 국토교통부 실거래가 + 건축물대장 표제부<br>
    본 자료는 참고용이며, 투자 판단의 근거로 사용할 수 없습니다.
  </div>
</div>

<script>
var chart1Data = {fig1.to_json()};
var chart2Data = {fig2.to_json()};
var chart3Data = {fig3.to_json()};
var chart4Data = {fig4.to_json()};

Plotly.newPlot('chart1', chart1Data.data, chart1Data.layout, {{responsive: true}});
Plotly.newPlot('chart2', chart2Data.data, chart2Data.layout, {{responsive: true}});
Plotly.newPlot('chart3', chart3Data.data, chart3Data.layout, {{responsive: true}});
Plotly.newPlot('chart4', chart4Data.data, chart4Data.layout, {{responsive: true}});
</script>

</body>
</html>"""

    output_path.write_text(html, encoding="utf-8")
    logger.info(f"HTML 대시보드 저장: {output_path}")
    return output_path


def run_analysis(
    csv_path: Optional[Path] = None,
    output_dir: Optional[Path] = None,
) -> list[dict]:
    """리포트 2종 생성: 누적 1년 + 직전달.

    Returns:
        [누적1년 summary, 직전달 summary]
    """
    if output_dir is None:
        output_dir = Path("output/reports")
    output_dir.mkdir(parents=True, exist_ok=True)

    # 1. 전체 데이터 로드 + 전처리
    df_all = load_matched_data(csv_path)
    df_all = calc_price_per_pyeong(df_all)
    df_all["계약년월_str"] = df_all["계약년월"].astype(str).str[:6]

    all_months = sorted(df_all["계약년월_str"].unique())

    # [H4] 데이터 없으면 조기 종료
    if not all_months:
        logger.error("유효한 계약년월 데이터가 없습니다.")
        return []

    # 직전달: 건수 10건 이상인 가장 최근 월
    latest_month = None
    for m in reversed(all_months):
        if len(df_all[df_all["계약년월_str"] == m]) >= 10:
            latest_month = m
            break

    today = datetime.now().strftime("%Y%m%d")
    results = []

    # --- 리포트 1: 누적 1년 ---
    df_year = df_all.copy()
    ym_range = f"{all_months[0]}-{all_months[-1]}"
    ym_label_year = f"{all_months[0][:4]}.{all_months[0][4:]}~{all_months[-1][:4]}.{all_months[-1][4:]}"

    df_dong_y = aggregate_by_dong(df_year)
    df_gu_y = aggregate_by_gu(df_year)

    excel_y = output_dir / f"동별_평단가_누적1년_{ym_range}_{today}.xlsx"
    html_y = output_dir / f"동별_평단가_누적1년_{ym_range}_{today}.html"

    export_excel(df_year, df_dong_y, df_gu_y, excel_y)
    export_html_dashboard(df_year, df_dong_y, df_gu_y, html_y, year_month=ym_range)

    summary_y = {
        "type": "누적1년",
        "total_trades": len(df_year),
        "total_dongs": len(df_dong_y),
        "total_gus": len(df_gu_y),
        "avg_land_price_per_pyeong": round(df_year["대지_평단가_만원"].mean()),
        "median_land_price_per_pyeong": round(df_year["대지_평단가_만원"].median()),
        "excel_path": str(excel_y),
        "html_path": str(html_y),
        "period": ym_label_year,
    }
    results.append(summary_y)

    print(f"\n{'='*60}")
    print(f"  [누적 1년] {ym_label_year}")
    print(f"  {summary_y['total_trades']}건 | {summary_y['total_dongs']}개 동 | {summary_y['total_gus']}개 구")
    print(f"  서울 전체 평단가 평균: {_fmt_manwon(summary_y['avg_land_price_per_pyeong'])}/평")
    print(f"  서울 전체 평단가 중위: {_fmt_manwon(summary_y['median_land_price_per_pyeong'])}/평")
    print(f"  Excel: {excel_y}")
    print(f"  HTML:  {html_y}")

    # --- 리포트 2: 직전달 ---
    if latest_month:
        df_month = df_all[df_all["계약년월_str"] == latest_month].copy()
        ym_label_m = f"{latest_month[:4]}.{latest_month[4:]}"

        df_dong_m = aggregate_by_dong(df_month)
        df_gu_m = aggregate_by_gu(df_month)

        excel_m = output_dir / f"동별_평단가_월간_{latest_month}_{today}.xlsx"
        html_m = output_dir / f"동별_평단가_월간_{latest_month}_{today}.html"

        export_excel(df_month, df_dong_m, df_gu_m, excel_m)
        export_html_dashboard(df_month, df_dong_m, df_gu_m, html_m, year_month=latest_month)

        summary_m = {
            "type": "월간",
            "total_trades": len(df_month),
            "total_dongs": len(df_dong_m),
            "total_gus": len(df_gu_m),
            "avg_land_price_per_pyeong": round(df_month["대지_평단가_만원"].mean()),
            "median_land_price_per_pyeong": round(df_month["대지_평단가_만원"].median()),
            "excel_path": str(excel_m),
            "html_path": str(html_m),
            "period": ym_label_m,
        }
        results.append(summary_m)

        print(f"\n  [직전달] {ym_label_m}")
        print(f"  {summary_m['total_trades']}건 | {summary_m['total_dongs']}개 동 | {summary_m['total_gus']}개 구")
        print(f"  서울 전체 평단가 평균: {_fmt_manwon(summary_m['avg_land_price_per_pyeong'])}/평")
        print(f"  서울 전체 평단가 중위: {_fmt_manwon(summary_m['median_land_price_per_pyeong'])}/평")
        print(f"  Excel: {excel_m}")
        print(f"  HTML:  {html_m}")
    else:
        print("\n  [직전달] 10건 이상 월이 없어 생략")

    print(f"\n{'='*60}\n")
    return results


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    run_analysis()
