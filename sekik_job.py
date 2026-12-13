"""박세익 기준 숫자 점수 — screen.py 가 남긴 시세로 계산 (GitHub Actions 의 별도 단계).
DART 실적과 KRX PER·PBR 이력은 캐시에 쌓아 두고 새로 나온 것만 받는다."""
import os
import pickle
import sys

import sekik_score

path = os.getenv("SEKIK_BARS", "/tmp/sekik_bars.pkl")
if not os.path.exists(path):
    sys.exit("시세 파일이 없습니다: 스크리너 단계가 실패했습니다")
with open(path, "rb") as f:
    bars, source = pickle.load(f)
sekik_score.log(f"시세 {len(bars)}종목 ({source})")
sekik_score.run(bars, source)
