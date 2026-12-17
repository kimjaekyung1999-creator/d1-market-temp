# d1-market-temp
일봉 자동매매 엔진 개발

## D1-시장체온 가상 매매

실제 주문·API 키·계정 없이 공개 시세로 D1-시장체온 전략을 가상으로 돌려요.

- `python3 d1_paper.py --daily`: 매일 00:05 UTC(09:05 KST). 전날 일봉 마감으로 국면 판단, 오늘 시가 진입·청산, 일일 보고
- `python3 d1_paper.py --hourly`: 매시 5분. 1시간봉으로 스톱·트레일 확인, 짧은 현황 보고
- `python3 d1_paper.py --backtest 2024-01-01`: 같은 코드로 검증 백테스트(상태 파일 건드리지 않음)
- `python3 d1_paper.py --reset`: 상태와 기록 삭제

`ALERT:`로 시작하는 줄이 주요 이슈예요. 종료 코드 2는 시세 받기 실패(상태 변경 없음).
기록 파일: state.json, daily_log.csv, hourly_log.csv, dashboard.json(대시보드용).
같은 시간에 두 번 돌려도 상태는 바뀌지 않아요. 시작 가상 자금 10,000 USDT, 코인당 1.5배·합계 5배 상한.
저장소에 올릴 때 상태·기록 파일은 .gitignore로 빠져요. 설정값은 d1_paper.py 맨 위 상수에 있어요.

## 깃허브 자동 실행
`.github/workflows/paper.yml`이 매일 00:05 UTC(09:05 KST)에 `--daily`, 그 밖의 매시 5분에 `--hourly`를 돌리고,
상태 파일(state.json, CSV, dashboard.json, last_report.txt)을 저장소에 다시 커밋해요.
깃허브 서버(미국)에서는 바이비트가 막혀 있어서 `DATA_SOURCE=okx`로 OKX USDT 무기한 선물 시세를 써요.
펀딩은 최근 약 3개월은 OKX, 그 이전은 바이낸스 공개 월별 자료(data.binance.vision)로 채워요.
수동 실행: Actions > d1-paper > Run workflow (mode: daily, hourly, backtest, probe).
