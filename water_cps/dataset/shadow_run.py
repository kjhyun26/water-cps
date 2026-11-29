"""섀도 운전: 후보 모델을 지금 모델 옆에서 예측만 하게 돌리고 판정한다 (설계: 중간발표 29쪽).

다음 운전 기간의 앞 7일 동안 지금 모델이 그대로 운전하고(PLC2에 적용), 후보 모델은 같은 입력으로
예측값만 낸다. 후보 예측값은 적용하지 않고, "후보를 적용했다면"의 게이트웨이 검사와 공정을 따로 계산한다.
게이트웨이 검사는 팀원2 gateway.py 의 Gateway.check 를 그대로 쓴다 (② 승인 목록만 건너뜀. 승인 전이라서).

판정 기준 (설계: "거부율 · 기준값 차이"):
  거부율        후보 거부율 ≤ 지금 모델 거부율 + 1%p, 그리고 2% 이하
  폴백          연속 거부·예측 끊김 폴백이 지금 모델보다 많지 않다
  기준값 차이    기준값보다 3.5 mg/L 넘게 낮은 예측 비율 ≤ 1%, 기준값과의 RMSE ≤ 지금 모델 + 1.0 mg/L
  안전 (덧붙임)  후보를 적용했다면의 1 NTU 초과 시간 ≤ 지금 모델 + 0.5시간
모두 통과해야 합격. 결과와 후보 해시를 dataset/models_candidate/shadow_report.json 에 남긴다.
promote.py 는 이 보고서가 합격이고 후보 파일 해시가 보고서와 같을 때만 교체한다.

실행 (water_cps 폴더에서):
    venv/bin/python dataset/shadow_run.py 2       retrain.py 1 로 만든 후보를 기간 2 앞 7일에 섀도 운전
"""

import argparse
import datetime
import json
import os
import sys

DATASET_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, DATASET_DIR)

import operations  # noqa: E402
from operations import ai_model  # noqa: E402

REPORT_FILE = 'shadow_report.json'
MAX_REJECT_RATE = 0.02
MAX_REJECT_RATE_INCREASE = 0.01
MAX_BELOW_BASELINE_RATE = 0.01
MAX_RMSE_INCREASE = 1.0
MAX_OVER_HOURS_INCREASE = 0.5


def judge(live, shadow):
    checks = []

    def add(name, ok, detail):
        checks.append({'check': name, 'pass': bool(ok), 'detail': detail})

    add('거부율', shadow['reject_rate'] <= min(live['reject_rate'] + MAX_REJECT_RATE_INCREASE, MAX_REJECT_RATE),
        '후보 %.2f%% (지금 %.2f%%) %s' % (shadow['reject_rate'] * 100, live['reject_rate'] * 100,
                                        shadow['reject_stages'] or ''))
    causes = ('consecutive_rejects', 'stale')
    shadow_fb = sum(shadow['fallback_causes'].get(c, 0) for c in causes)
    live_fb = sum(live['fallback_causes'].get(c, 0) for c in causes)
    add('폴백', shadow_fb <= live_fb, '연속 거부·예측 끊김 폴백 후보 %d번 (지금 %d번)' % (shadow_fb, live_fb))
    add('기준값 아래', shadow['below_baseline_rate'] <= MAX_BELOW_BASELINE_RATE,
        '기준값보다 3.5 넘게 낮은 예측 %.2f%%' % (shadow['below_baseline_rate'] * 100))
    add('기준값 차이', shadow['baseline_rmse'] <= live['baseline_rmse'] + MAX_RMSE_INCREASE,
        'RMSE 후보 %.2f (지금 %.2f) mg/L' % (shadow['baseline_rmse'], live['baseline_rmse']))
    add('침전수 (가정)', shadow['over_hours'] <= live['over_hours'] + MAX_OVER_HOURS_INCREASE,
        '1 NTU 초과 후보 %.1f시간 (지금 %.1f시간), 약품 후보 %.2f t (지금 %.2f t)'
        % (shadow['over_hours'], live['over_hours'], shadow['chemical_t'], live['chemical_t']))
    return all(c['pass'] for c in checks), checks


def run(period, candidate_dir=operations.CANDIDATE_DIR, days=operations.SHADOW_DAYS):
    if not os.path.exists(os.path.join(candidate_dir, 'model_info.json')):
        print('후보 모델이 없습니다 (%s). 먼저 dataset/retrain.py 를 돌리세요' % candidate_dir)
        return None
    candidate_hash = ai_model.model_hash(candidate_dir)
    info = ai_model.load_model_info(candidate_dir)
    if info.get('model_hash') != candidate_hash:
        print('섀도 거부: 후보 파일 해시 %s… 가 학습 기록 %s… 와 다릅니다 (학습 뒤 바뀜)'
              % (candidate_hash[:12], str(info.get('model_hash'))[:12]))
        return None
    result = operations.operate(period, [(0, ai_model.MODEL_DIR)], days=days, shadow=candidate_dir)
    live, shadow = result['live'], result['shadow']
    passed, checks = judge(live, shadow)
    report = {
        'period': period, 'days': days, 'passed': passed,
        'candidate_version': info.get('model_version'), 'candidate_hash': candidate_hash,
        'live_version': live['model_version'], 'live_hash': live['model_hash'],
        'margin_reduction': {'live': live['margin_reduction'], 'candidate': shadow['margin_reduction']},
        'checks': checks, 'live': live, 'shadow': shadow,
        'judged_at': datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds'),
    }
    with open(os.path.join(candidate_dir, REPORT_FILE), 'w') as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    return report


def main():
    parser = argparse.ArgumentParser(description='후보 모델 섀도 운전 (예측만, 적용 안 함)')
    parser.add_argument('period', type=int, help='섀도 운전할 기간 번호 (후보를 만든 기간 + 1)')
    parser.add_argument('--days', type=int, default=operations.SHADOW_DAYS, help='섀도 일수 (기본 7)')
    args = parser.parse_args()
    report = run(args.period, days=args.days)
    if report is None:
        sys.exit(1)
    print('섀도 운전 기간 %d 앞 %d일: 지금 %s (여유 %.1f) 옆에서 후보 %s (여유 %.1f) 예측만'
          % (args.period, args.days, report['live_version'], report['margin_reduction']['live'],
             report['candidate_version'], report['margin_reduction']['candidate']))
    for c in report['checks']:
        print('  [%s] %-8s %s' % ('통과' if c['pass'] else '불합격', c['check'], c['detail']))
    print('판정: %s → %s' % ('합격' if report['passed'] else '불합격',
                            os.path.join(operations.CANDIDATE_DIR, REPORT_FILE)))
    if report['passed']:
        print('다음 (운영자): venv/bin/python dataset/promote.py  그리고  venv/bin/python gateway.py approve')
    sys.exit(0 if report['passed'] else 2)


if __name__ == '__main__':
    main()
