# 서울시 동별 실거래가 통계 레포트 자동화

서울시 25개 구의 상업용 부동산(통건물) 실거래가를 동 단위로 분석하여 **대지 평단가 통계 레포트**를 자동 생성합니다.

## 주요 기능

- **국토부 실거래가 API** 자동 조회 (최근 12개월)
- **건축물대장 표제부 매칭** - 마스킹 지번(`1**`) 자동 복원 (3단계 매칭)
- **리포트 2종 생성**: 누적 1년 + 직전달
- **출력 형태**: Excel (3시트) + 인터랙티브 HTML 대시보드 (Plotly)

## 리포트 구성

### HTML 대시보드
1. **구별 대지 평단가 비교** - 25개 구 평균 평단가 (만원/평)
2. **동별 평단가 전체 테이블** - 평균/중위/최고/최저 + 거래건수
3. **동별 대지 평단가 차트** (2건 이상) - 통계 신뢰도 있는 동만
4. **대지면적 vs 거래금액 산점도** - 상위 5건 라벨 + hover 상세
5. **동별 평단가 분포 박스플롯** (3건 이상) - 동 내 편차 파악

### Excel (3시트)
- 동별_평단가 / 구별_요약 / 원본데이터

## 빠른 시작

```bash
# 1. 클론
git clone https://github.com/Celine96/seoul-real-estate-stat-report.git
cd seoul-real-estate-stat-report

# 2. 의존성 설치
pip install -r requirements.txt

# 3. API 키 설정
cp .env.example .env
# .env 파일에 DATA_GO_KR_API_KEY 입력

# 4. 실행
python run.py
```

## API 키 발급

[공공데이터포털](https://www.data.go.kr)에서 아래 2개 API 활용신청이 필요합니다:

1. **국토교통부 실거래가 정보** - 상업업무용 매매
2. **건축물대장 표제부 정보** - 마스킹 지번 복원용

발급받은 **디코딩 키**를 `.env` 파일의 `DATA_GO_KR_API_KEY`에 입력합니다.

## 프로젝트 구조

```
seoul-real-estate-stat-report/
├── run.py                      # 실행 진입점
├── config/
│   └── settings.py             # 환경변수 설정
├── tools/
│   ├── data_pipeline.py        # 실거래가 API → 표제부 매칭 → 캐시
│   ├── dong_price_analysis.py  # 동별 평단가 분석 + Excel/HTML 생성
│   └── gu_codes.py             # 서울 25구 법정동코드
├── data/
│   ├── cache/                  # 매칭 완료 CSV 캐시 (자동 생성)
│   └── manual/                 # 수동 CSV 배치 폴더
├── output/
│   └── reports/                # 생성된 리포트 (Excel + HTML)
├── .env.example                # 환경변수 템플릿
└── requirements.txt
```

## 핵심 지표

```
대지 평단가(만원/평) = 거래금액(만원) ÷ (대지면적(㎡) ÷ 3.3058)
```

- **통건물(일반)만** 분석 대상 (집합건물 제외)
- 해제거래 자동 제외
- 데이터 출처: 국토교통부 실거래가 + 건축물대장 표제부

## 데이터 캐시

- API 조회 결과는 `data/cache/`에 CSV로 캐시 (7일 유효)
- 최근 3개 캐시만 유지, 이전 것은 자동 삭제
- API 실패 시 기존 캐시로 자동 폴백

## 라이선스

MIT
