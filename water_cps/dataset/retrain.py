"""14일 재학습 + 여유 조정 (설계: 중간발표 11~12쪽, 29쪽, 도메인 문서 4-5절).

한 운전 기간(14일)이 끝나면 분석 구역에서 돈다. 지금 쓰는 모델(dataset/models)은 건드리지 않고
후보 모델을 dataset/models_candidate/ 에 만든다. 후보는 섀도 운전(shadow_run.py)과
운영자 승인(promote.py, gateway.py approve)을 거쳐야 쓰인다.

하는 일:
  1. 기간 운전: 지금 모델 → 게이트웨이 → 공정으로 14일을 돌려 운전 기록을 남긴다
     (dataset/operations/period_NN.csv. 넣은 양과 5시간 뒤 침전수 탁도가 한 행).
     기간 중간에 승인된 모델이 있으면(promote.py) 그날부터 새 모델로 바꿔 운전한다.
  2. 여유 조정: 평상시(AI가 normal 로 보고 경고가 없던 때) 지금 여유로 넣은 물의 5시간 뒤 침전수가
     1.0 NTU를 한 번도 넘지 않았고 게이트웨이가 그 추천을 거부한 적도 없으면 여유를 0.5 mg/L 더 줄인다
     (최대 1.5). 한 번이라도 넘었거나 거부됐으면 0.5 물러나고 멈춘다
     (그 뒤로는 더 줄이지 않는다. 다시 줄이려면 --unlock).
     평상시 기록이 3일치가 안 되면 판단하지 않고 그대로 둔다.
  3. 재학습: 처음 학습 기록(train.csv) + 지금까지의 운전 기록으로 후보 모델을 학습한다.
     목표는 처음과 같이 자-테스트 값. 기준값 조견표는 다시 만들지 않는다 (폴백 값은 그대로).

실행 (water_cps 폴더에서):
    venv/bin/python dataset/retrain.py 1         31~44일차 운전 → 후보
    venv/bin/python dataset/retrain.py 2         (1의 후보가 승인된 뒤) 45~58일차 → 다음 후보
    venv/bin/python dataset/retrain.py 3 --unlock   여유 조정 멈춤을 풀고 판단
"""

import argparse
import csv
import json
import os
import shutil
import sys

DATASET_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, DATASET_DIR)

import operations  # noqa: E402
from operations import ai_model  # noqa: E402

CALM_MIN_HOURS = 72          # 평상시 기록이 이만큼은 있어야 여유를 판단한다
COMBINED_CSV = os.path.join(operations.OPERATIONS_DIR, 'train_with_operations.csv')


def live_schedule(period):
    """이 기간에 어떤 모델이 언제부터 운전했는지. 기간 중간에 승인된 모델이면 그 전은 이전 모델."""
    info = ai_model.load_model_info()
    promoted = info.get('promoted') or {}
    if promoted.get('period') == period and promoted.get('parent_dir'):
        parent = os.path.join(operations.DATASET_DIR, promoted['parent_dir'])
        return [(0, parent), (promoted['day'], ai_model.MODEL_DIR)]
    return [(0, ai_model.MODEL_DIR)]


def decide_margin(records, current, locked, unlock=False):
    """여유 조정 판단. (새 값, 판단, 근거 dict)"""
    step_hours = operations.PROCESS_STEP_SECONDS / 3600
    calm = [r for r in records
            if r['settled_after_5h_ntu'] != '' and r['gateway_mode'] == 'ai' and str(r['ai_calm']) == '1'
            and abs(float(r['margin_applied']) - current) < 1e-6]
    exceed = [r for r in calm if float(r['settled_after_5h_ntu']) > operations.TURBIDITY_LIMIT]
    rejected = [r for r in calm if r['gateway_reject']]
    evidence = {'calm_hours': round(len(calm) * step_hours, 1),
                'calm_exceed_hours': round(len(exceed) * step_hours, 1),
                'calm_rejects': len(rejected),
                'calm_max_settled': round(max((float(r['settled_after_5h_ntu']) for r in calm), default=0.0), 3),
                'margin_before': current}
    if unlock:
        locked = False
    if exceed or rejected:
        return max(current - ai_model.MARGIN_STEP, 0.0), 'back_off', evidence, True
    if len(calm) * step_hours < CALM_MIN_HOURS:
        return current, 'hold_not_enough_calm', evidence, locked
    if locked:
        return current, 'hold_locked', evidence, locked
    if current >= ai_model.MAX_MARGIN_REDUCTION:
        return current, 'hold_max', evidence, locked
    return min(current + ai_model.MARGIN_STEP, ai_model.MAX_MARGIN_REDUCTION), 'step', evidence, locked


def combine_training_data(period, out_path=COMBINED_CSV):
    """train.csv + period_01..NN.csv 의 학습용 열만 한 파일로."""
    import train_model
    from build_dataset import COLUMNS
    rows = 0
    with open(out_path, 'w', newline='') as out:
        writer = csv.DictWriter(out, fieldnames=COLUMNS, extrasaction='ignore')
        writer.writeheader()
        sources = [train_model.TRAIN_CSV] + [operations.period_path(p) for p in range(1, period + 1)
                                             if os.path.exists(operations.period_path(p))]
        for path in sources:
            with open(path) as f:
                for row in csv.DictReader(f):
                    writer.writerow(row)
                    rows += 1
    return out_path, sources, rows


def main():
    parser = argparse.ArgumentParser(description='14일 재학습 + 여유 조정 → 후보 모델')
    parser.add_argument('period', type=int, help='끝난 운전 기간 번호 (1 = 31~44일차)')
    parser.add_argument('--unlock', action='store_true', help='여유 조정 멈춤을 푼다 (운영자 판단)')
    args = parser.parse_args()
    period = args.period

    live_info = ai_model.load_model_info()
    schedule = live_schedule(period)
    start_day = 30 + operations.PERIOD_DAYS * (period - 1)
    print('[1/3] 기간 %d 운전 (%d~%d일차): %s' % (
        period, start_day + 1, start_day + operations.PERIOD_DAYS,
        ', '.join('%g일부터 %s' % (day, ai_model.load_model_info(path).get('model_version')) for day, path in schedule)))
    result = operations.operate(period, schedule)
    operations.write_records(result['records'], operations.period_path(period))
    live = result['live']
    print('      기록 %s (%d행)' % (operations.period_path(period), len(result['records'])))
    print('      게이트웨이 거부 %d/%d, 폴백 %d %s, 1 NTU 초과 %.1f시간, 약품 %.2f t'
          % (live['rejects'], live['packets'], live['fallbacks'], live['fallback_causes'] or '',
             live['over_hours'], live['chemical_t']))

    ai_model.load_guard()                     # guard.json 의 여유 조정 값 (0~1.5 로 자른 값)
    current = ai_model.MARGIN_REDUCTION
    locked = bool(live_info.get('margin_locked', False))
    margin, decision, evidence, locked = decide_margin(result['records'], current, locked, args.unlock)
    label = {'step': '0.5 더 줄임', 'back_off': '0.5 물러나고 멈춤', 'hold_locked': '그대로 (멈춤 상태)',
             'hold_max': '그대로 (상한 1.5)', 'hold_not_enough_calm': '그대로 (평상시 기록 부족)'}[decision]
    print('[2/3] 여유 조정 %.1f → %.1f mg/L: %s' % (current, margin, label))
    print('      평상시 %.1f시간 중 5시간 뒤 1 NTU 초과 %.1f시간 (최대 %.3f NTU), 게이트웨이 거부 %d번'
          % (evidence['calm_hours'], evidence['calm_exceed_hours'], evidence['calm_max_settled'],
             evidence['calm_rejects']))

    csv_path, sources, rows = combine_training_data(period)
    print('[3/3] 재학습: %d행 (%s)' % (rows, ', '.join(os.path.basename(s) for s in sources)))
    import train_model
    if os.path.exists(operations.CANDIDATE_DIR):
        shutil.rmtree(operations.CANDIDATE_DIR)
    history = list(live_info.get('margin_history', []))
    history.append({'period': period, 'decision': decision, 'margin_after': margin, **evidence})
    train_model.train(csv_path, model_dir=operations.CANDIDATE_DIR, build_baseline=False, margin_reduction=margin,
                      extra_info={'parent_version': live_info.get('model_version'),
                                  'parent_hash': live_info.get('model_hash'),
                                  'trained_after_period': period,
                                  'training_sources': [os.path.basename(s) for s in sources],
                                  'margin_locked': locked, 'margin_history': history})
    candidate = ai_model.load_model_info(operations.CANDIDATE_DIR)
    print()
    print('후보 모델: %s (여유 조정 %.1f) sha256 %s…' % (candidate['model_version'], margin,
                                                   candidate['model_hash'][:12]))
    print('지금 모델은 그대로입니다. 다음: venv/bin/python dataset/shadow_run.py %d' % (period + 1))
    with open(os.path.join(operations.OPERATIONS_DIR, 'period_%02d_summary.json' % period), 'w') as f:
        json.dump({'period': period, 'live': live, 'margin': {'decision': decision, 'after': margin, **evidence},
                   'candidate': candidate}, f, ensure_ascii=False, indent=2)


if __name__ == '__main__':
    main()
