"""AI 운영 단계(여유 조정·14일 재학습·섀도 운전·승인) 오프라인 검사. MiniCPS·VM 없이 돈다.

water_cps 폴더 전체를 임시 폴더에 복사해서 그 안에서만 돈다 (지금 모델·운전 기록·승인 목록은 그대로).
dataset/train.csv 와 dataset/models/ 가 있어야 한다 (build_dataset.py, train_model.py 를 먼저).
minicps 가 없는 PC에서는 tests 의 스텁처럼 PYTHONPATH 에 가짜 minicps 를 두고 돌린다.

검사:
  1. 여유 조정 판단 규칙 (줄임 / 초과·거부 때 물러나고 멈춤 / 멈춤 / 상한 / 기록 부족)
  2. 여유 조정과 음수 자-테스트 보정은 겹쳐 빼지 않는다 (내리는 폭 최대 2)
  3. guard.json 의 여유 조정 값은 0~1.5 로 잘리고, 바꾸면 모델 해시가 바뀐다 (H5)
  4. 정상 흐름: 재학습 → 섀도 합격 → 승인 교체 → 다음 기간이 승인 날짜부터 새 모델로 운전
  5. 오염된 운전 기록(자-테스트 값을 6 mg/L 낮게)으로 만든 후보는 섀도에서 불합격, 승인 거부
  6. 섀도 합격 뒤 후보 파일을 바꾸면 승인 거부
  7. 되돌리기 (promote.py --rollback)

실행:
    cd ~/water_cps
    venv/bin/python tests/test_ai_operations.py
"""

import contextlib
import csv
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile

SOURCE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
results = []


def expect(name, ok, detail=''):
    results.append(ok)
    print('[%s] %s %s' % ('PASS' if ok else 'FAIL', name, detail))


def run(root, *args):
    process = subprocess.run([sys.executable, *args], cwd=root, capture_output=True, text=True)
    return process.returncode, process.stdout + process.stderr


def main():
    for needed in ('dataset/train.csv', 'dataset/models/model_info.json', 'dataset/baseline_table.json'):
        if not os.path.exists(os.path.join(SOURCE, needed)):
            print('%s 가 없습니다. build_dataset.py, train_model.py 를 먼저 돌리세요' % needed)
            return 1
    root = os.path.join(tempfile.mkdtemp(prefix='ai_ops_'), 'water_cps')
    shutil.copytree(SOURCE, root, ignore=shutil.ignore_patterns(
        'venv', 'logs', '__pycache__', 'operations', 'models_candidate', 'models_archive', '*.sqlite'))
    print('임시 복사본: %s' % root)
    sys.path[:0] = [root, os.path.join(root, 'dataset')]
    os.chdir(root)
    import ai_model
    import operations
    import retrain

    # 1. 여유 조정 판단 ------------------------------------------------------------
    def rows(hours, settled=0.5, margin=0.0, reject=''):
        return [{'settled_after_5h_ntu': settled, 'gateway_mode': 'ai', 'ai_calm': 1, 'margin_applied': margin,
                 'gateway_reject': reject}] * int(hours * 3600 / operations.PROCESS_STEP_SECONDS)
    d = retrain.decide_margin
    expect('margin: 평상시 초과 없음 → 0.5 줄임', d(rows(100), 0.0, False)[:2] == (0.5, 'step'))
    over = d(rows(100, margin=1.0) + rows(1, 1.5, margin=1.0), 1.0, False)
    expect('margin: 초과 → 물러나고 멈춤', over[:2] == (0.5, 'back_off') and over[3] is True)
    expect('margin: 게이트웨이 거부 → 물러남',
           d(rows(100, margin=1.0) + rows(0.1, margin=1.0, reject='7_baseline'), 1.0, False)[1] == 'back_off')
    expect('margin: 멈춤 상태면 그대로', d(rows(100, margin=1.0), 1.0, True)[:2] == (1.0, 'hold_locked'))
    expect('margin: --unlock 이면 다시 줄임', d(rows(100, margin=1.0), 1.0, True, unlock=True)[:2] == (1.5, 'step'))
    expect('margin: 상한 1.5', d(rows(100, margin=1.5), 1.5, False)[:2] == (1.5, 'hold_max'))
    expect('margin: 평상시 72시간 미만이면 판단 안 함', d(rows(50), 0.5, False)[1] == 'hold_not_enough_calm')
    expect('margin: 다른 여유로 넣은 행은 안 셈', d(rows(100, margin=0.5), 1.0, False)[1] == 'hold_not_enough_calm')

    # 2. 겹쳐 빼지 않음 --------------------------------------------------------------
    calm = {'required': 15.0, 'water_type': 'normal', 'flags': []}
    value = lambda c, m: ai_model.recommend(calm, c, m)[0]  # noqa: E731
    expect('recommend: 여유 1.5 + 보정 −0.9 → 1.5만 뺌', abs(value(-0.9, 1.5) - 15.5) < 1e-9, '%.2f' % value(-0.9, 1.5))
    expect('recommend: 여유 1.5 + 보정 −2 → 2만 뺌', abs(value(-2.0, 1.5) - 15.0) < 1e-9)
    expect('recommend: 여유 1.0 + 보정 +3 → 둘 다', abs(value(3.0, 1.0) - 19.0) < 1e-9)
    storm = dict(calm, water_type='storm')
    expect('recommend: 평상시 아니면 여유 조정 없음', abs(ai_model.recommend(storm, 0.0, 1.5)[0] - 17.0) < 1e-9)

    # 3. guard 값 자르기·해시 ---------------------------------------------------------
    sandbox = os.path.join(root, 'dataset', 'guard_test')
    shutil.copytree(ai_model.MODEL_DIR, sandbox)
    before = ai_model.model_hash(sandbox)
    with open(os.path.join(sandbox, 'guard.json')) as f:
        guard = json.load(f)
    guard['margin_reduction'] = 9.0
    with open(os.path.join(sandbox, 'guard.json'), 'w') as f:
        json.dump(guard, f)
    ai_model.load_guard(sandbox)
    expect('guard: 여유 9 → 1.5 로 자름', ai_model.MARGIN_REDUCTION == 1.5)
    expect('guard: 여유 값을 바꾸면 모델 해시가 바뀜 (승인 목록 ②에서 걸림)', ai_model.model_hash(sandbox) != before)
    shutil.rmtree(sandbox)

    # 4. 정상 흐름 --------------------------------------------------------------------
    code, out = run(root, 'dataset/retrain.py', '1')
    expect('retrain 1: 후보 생성', code == 0 and os.path.exists(os.path.join(operations.CANDIDATE_DIR, 'model_info.json')),
           out.strip().splitlines()[-1] if out.strip() else '')
    info = ai_model.load_model_info(operations.CANDIDATE_DIR)
    expect('retrain 1: 여유 0 → 0.5, 지금 모델은 그대로',
           info.get('margin_reduction') == 0.5 and ai_model.model_hash() == info.get('parent_hash'))
    expect('retrain 1: 기준값 조견표는 다시 만들지 않음',
           open(os.path.join(root, 'dataset', 'baseline_table.json')).read()
           == open(os.path.join(SOURCE, 'dataset', 'baseline_table.json')).read())
    code, out = run(root, 'dataset/promote.py', '--yes')
    expect('promote: 섀도 전에는 거부', code != 0 and '섀도 보고서가 없습니다' in out)
    code, out = run(root, 'dataset/shadow_run.py', '2')
    expect('shadow 2: 합격', code == 0, out.strip().splitlines()[-2] if out.strip() else '')
    old_hash = ai_model.model_hash()
    code, out = run(root, 'dataset/promote.py', '--yes')
    new_info = ai_model.load_model_info()
    expect('promote: 교체, 이전 모델 보관', code == 0 and new_info.get('model_hash') == info['model_hash']
           and os.path.exists(os.path.join(root, 'dataset', new_info['promoted']['parent_dir'])))
    schedule = retrain.live_schedule(2)
    expect('다음 기간: 7일째부터 새 모델로 운전', [day for day, _ in schedule] == [0, 7]
           and ai_model.model_hash(schedule[0][1]) == old_hash)

    # 5. 오염된 운전 기록 → 섀도 불합격 ------------------------------------------------
    period1 = operations.period_path(1)
    with open(period1) as f:
        records = list(csv.DictReader(f))
    for r in records:
        r['jar_test_dose_mg_per_l'] = str(float(r['jar_test_dose_mg_per_l']) - 6.0)
    poisoned = os.path.join(root, 'dataset', 'operations', 'poisoned.csv')
    operations.write_records(records, poisoned)
    combined = os.path.join(root, 'dataset', 'operations', 'poisoned_train.csv')
    with open(combined, 'w', newline='') as out_file:
        from build_dataset import COLUMNS
        writer = csv.DictWriter(out_file, fieldnames=COLUMNS, extrasaction='ignore')
        writer.writeheader()
        for path in (os.path.join(root, 'dataset', 'train.csv'), poisoned, poisoned, poisoned):
            with open(path) as f:
                writer.writerows(csv.DictReader(f))
    import train_model
    if os.path.exists(operations.CANDIDATE_DIR):
        shutil.rmtree(operations.CANDIDATE_DIR)
    with contextlib.redirect_stdout(io.StringIO()):
        train_model.train(combined, model_dir=operations.CANDIDATE_DIR, build_baseline=False, margin_reduction=0.5)
    code, out = run(root, 'dataset/shadow_run.py', '2')
    expect('오염 후보: 섀도 불합격', code == 2, ' / '.join(l.strip() for l in out.splitlines() if '불합격' in l))
    code, out = run(root, 'dataset/promote.py', '--yes')
    expect('오염 후보: 승인 거부', code != 0 and '불합격' in out)

    # 6. 섀도 합격 뒤 파일 바꿈 → 승인 거부 ---------------------------------------------
    shutil.rmtree(operations.CANDIDATE_DIR)
    code, out = run(root, 'dataset/retrain.py', '2')
    code, out = run(root, 'dataset/shadow_run.py', '3')
    expect('retrain 2 → shadow 3: 합격', code == 0)
    with open(os.path.join(operations.CANDIDATE_DIR, 'guard.json')) as f:
        guard = json.load(f)
    guard['margin_reduction'] = 1.5
    with open(os.path.join(operations.CANDIDATE_DIR, 'guard.json'), 'w') as f:
        json.dump(guard, f)
    code, out = run(root, 'dataset/promote.py', '--yes')
    expect('섀도 뒤 후보 변조: 승인 거부', code != 0 and '섀도 뒤에 바뀜' in out)

    # 7. 되돌리기 --------------------------------------------------------------------
    current = ai_model.model_hash()
    code, out = run(root, 'dataset/promote.py', '--rollback', '--yes')
    expect('rollback: 직전 모델로', code == 0 and ai_model.model_hash() == old_hash and ai_model.model_hash() != current)

    print()
    print('%d/%d 통과' % (sum(results), len(results)))
    shutil.rmtree(os.path.dirname(root), ignore_errors=True)
    return 0 if all(results) else 1


if __name__ == '__main__':
    sys.exit(main())
