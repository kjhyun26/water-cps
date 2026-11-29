"""운영자 승인: 섀도 운전에 합격한 후보 모델로 교체한다 (설계: 중간발표 29쪽, 위협 H5).

확인하는 것:
  - 섀도 보고서(models_candidate/shadow_report.json)가 합격
  - 후보 파일의 지금 해시 = 섀도 보고서의 해시 = 학습 기록(model_info.json)의 해시
    (섀도 판정 뒤에 후보 파일이 바뀌었으면 거부)
  - 섀도에서 비교한 지금 모델이 실제 지금 모델과 같다

하는 일:
  1. 지금 모델을 dataset/models_archive/<버전>/ 으로 옮겨 둔다 (되돌릴 때 씀)
  2. 후보를 dataset/models/ 로 옮긴다
  3. 승인 해시 등록은 팀원2의 게이트웨이 명령으로: venv/bin/python gateway.py approve
     (승인 목록 파일은 게이트웨이 쪽 것이라 여기서 직접 쓰지 않는다)

되돌리기: venv/bin/python dataset/promote.py --rollback  (보관해 둔 직전 모델로. 해시는 이미 승인 목록에 있다)

실행 (water_cps 폴더에서, 운영자):
    venv/bin/python dataset/promote.py
"""

import argparse
import datetime
import json
import os
import shutil
import sys

DATASET_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, DATASET_DIR)

import operations  # noqa: E402
from operations import ai_model  # noqa: E402
from shadow_run import REPORT_FILE  # noqa: E402


def refuse(message):
    print('승인 거부: ' + message)
    return 1


def promote(assume_yes=False):
    candidate = operations.CANDIDATE_DIR
    try:
        with open(os.path.join(candidate, REPORT_FILE)) as f:
            report = json.load(f)
    except FileNotFoundError:
        return refuse('섀도 보고서가 없습니다. 먼저 dataset/shadow_run.py')
    if not report.get('passed'):
        return refuse('섀도 판정이 불합격입니다 (%s)' % ', '.join(
            c['check'] for c in report.get('checks', []) if not c['pass']))
    actual = ai_model.model_hash(candidate)
    info = ai_model.load_model_info(candidate)
    if not actual == report.get('candidate_hash') == info.get('model_hash'):
        return refuse('후보 파일 해시 %s… 가 섀도 보고서 %s… / 학습 기록 %s… 와 다릅니다 (섀도 뒤에 바뀜)'
                      % (actual[:12], str(report.get('candidate_hash'))[:12], str(info.get('model_hash'))[:12]))
    live_hash = ai_model.model_hash()
    if live_hash != report.get('live_hash'):
        return refuse('섀도에서 비교한 지금 모델(%s…)이 실제 지금 모델(%s…)과 다릅니다. 섀도를 다시 돌리세요'
                      % (str(report.get('live_hash'))[:12], live_hash[:12]))

    live_info = ai_model.load_model_info()
    print('교체: %s (여유 %.1f) → %s (여유 %.1f)' % (
        live_info.get('model_version'), report['margin_reduction']['live'],
        info.get('model_version'), report['margin_reduction']['candidate']))
    for c in report['checks']:
        print('  [통과] %s: %s' % (c['check'], c['detail']))
    if not assume_yes and input('승인합니까? (yes 입력) ').strip() != 'yes':
        return refuse('운영자가 승인하지 않음')

    os.makedirs(operations.ARCHIVE_DIR, exist_ok=True)
    archived = os.path.join(operations.ARCHIVE_DIR, live_info.get('model_version', 'unknown'))
    if os.path.exists(archived):
        shutil.rmtree(archived)
    shutil.move(ai_model.MODEL_DIR, archived)
    shutil.move(candidate, ai_model.MODEL_DIR)
    # model_info.json 은 해시 계산에 들어가지 않는다. 언제 누가 교체했는지 남긴다
    info['promoted'] = {'period': report['period'], 'day': report['days'],
                        'parent_dir': os.path.relpath(archived, DATASET_DIR),
                        'shadow_passed_at': report['judged_at'],
                        'at': datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds')}
    with open(os.path.join(ai_model.MODEL_DIR, 'model_info.json'), 'w') as f:
        json.dump(info, f, ensure_ascii=False, indent=2)
    print('교체 완료. 이전 모델은 %s 에 보관' % archived)
    print('다음 (운영자): venv/bin/python gateway.py approve   ← 새 해시를 승인 목록에 등록')
    print('그리고 AI 노드를 다시 띄우면 새 모델로 예측합니다 (돌고 있는 ai_agent.py 는 시작할 때 모델을 읽는다)')
    return 0


def rollback(assume_yes=False):
    info = ai_model.load_model_info()
    parent = (info.get('promoted') or {}).get('parent_dir')
    if not parent or not os.path.exists(os.path.join(DATASET_DIR, parent)):
        return refuse('되돌릴 이전 모델 기록이 없습니다')
    parent_dir = os.path.join(DATASET_DIR, parent)
    parent_info = ai_model.load_model_info(parent_dir)
    if ai_model.model_hash(parent_dir) != parent_info.get('model_hash'):
        return refuse('보관된 이전 모델 파일이 학습 기록과 다릅니다')
    print('되돌리기: %s → %s' % (info.get('model_version'), parent_info.get('model_version')))
    if not assume_yes and input('되돌립니까? (yes 입력) ').strip() != 'yes':
        return refuse('운영자가 승인하지 않음')
    rejected = os.path.join(operations.ARCHIVE_DIR, 'rolled_back_' + info.get('model_version', 'unknown'))
    if os.path.exists(rejected):
        shutil.rmtree(rejected)
    shutil.move(ai_model.MODEL_DIR, rejected)
    shutil.move(parent_dir, ai_model.MODEL_DIR)
    print('되돌림 완료. AI 노드를 다시 띄우세요 (이전 모델 해시는 이미 승인 목록에 있음)')
    return 0


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='섀도 합격 후보로 교체 (운영자)')
    parser.add_argument('--rollback', action='store_true', help='직전 모델로 되돌린다')
    parser.add_argument('--yes', action='store_true', help='확인 질문 없이 진행')
    args = parser.parse_args()
    sys.exit(rollback(args.yes) if args.rollback else promote(args.yes))
