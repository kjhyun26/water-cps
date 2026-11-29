"""운전 기간 시뮬레이션: AI → 게이트웨이(팀원2 gateway.py 의 검사·폴백 그대로) → PLC2 → 공정.

재학습(retrain.py)과 섀도 운전(shadow_run.py)이 같이 쓴다. MiniCPS 없이 공정 수식으로 빠르게 돈다
(build_dataset.py 와 같은 식). 게이트웨이는 PLC 읽기·쓰기만 흉내 내고 검사·폴백·기준값은 gateway.py 코드를
그대로 부른다. 파일(패킷·게이트웨이 기록·자-테스트·모드)은 임시 폴더에 쓰므로 돌고 있는 시스템의
logs/ 와 dataset/approved_models.json 은 건드리지 않는다.

운전 기록은 설계(도메인 문서 4-5절)대로 "넣은 양과 5시간 뒤 침전수 탁도를 한 행으로" 남긴다.
"""

import collections
import contextlib
import csv
import json
import os
import random
import shutil
import sys
import tempfile

WATER_CPS_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATASET_DIR = os.path.join(WATER_CPS_DIR, 'dataset')
sys.path.insert(0, WATER_CPS_DIR)
sys.path.insert(0, DATASET_DIR)

import ai_model  # noqa: E402
import baseline  # noqa: E402
from build_dataset import (  # noqa: E402
    COLUMNS, JAR_TEST_NOISE_MG_PER_L, _dosed_ph, _required_dose, _settled_turbidity, measure,
)
from config import (  # noqa: E402
    CHEMICAL_PUMP_MAX, INITIAL_DOSE_SETPOINT, INITIAL_RAW_TURBIDITY, PROCESS_STEP_SECONDS,
    PRODUCTION_FLOW, SETTLING_DELAY_SECONDS, TURBIDITY_ALARM_MINUTES, TURBIDITY_LIMIT,
)
from scenarios import period_scenario, period_start_seconds, raw_conditions  # noqa: E402

OPERATIONS_DIR = os.path.join(DATASET_DIR, 'operations')
CANDIDATE_DIR = os.path.join(DATASET_DIR, 'models_candidate')
ARCHIVE_DIR = os.path.join(DATASET_DIR, 'models_archive')
PERIOD_DAYS = 14
SHADOW_DAYS = 7               # 다음 기간 앞 7일은 섀도 운전 (후보는 예측만), 승인되면 나머지 7일은 후보가 운전
PREDICTION_SECONDS = 300      # AI 추천 주기 (ai_agent.py 와 같다)
JAR_TEST_HOUR = 9
QUEUE_LENGTH = SETTLING_DELAY_SECONDS // PROCESS_STEP_SECONDS
RESUME_AFTER_CALM_SECONDS = 3600   # 폴백 뒤 운영자가 경보 없는 1시간을 보고 복귀 승인한다고 가정

RECORD_COLUMNS = COLUMNS + ['settled_after_5h_ntu', 'ai_setpoint_mg_per_l', 'ai_water_type', 'ai_calm',
                            'margin_applied', 'gateway_mode', 'gateway_reject', 'model_version']


def period_path(period):
    return os.path.join(OPERATIONS_DIR, 'period_%02d.csv' % period)


# ---------------------------------------------------------------------------
# 원수·센서·자-테스트 (기간마다 같은 난수 → 다시 돌려도 같은 기록)
# ---------------------------------------------------------------------------
def period_inputs(period, days=PERIOD_DAYS):
    scenario = period_scenario(period)
    start = period_start_seconds(period)
    steps = days * 86400 // PROCESS_STEP_SECONDS
    rng = random.Random(1000 + period)
    times = [start + i * PROCESS_STEP_SECONDS for i in range(steps)]
    conditions = [raw_conditions(t, scenario) for t in times]
    measured = [measure(ntu, rng) for ntu, _, _ in conditions]
    trend = ai_model.TurbidityTrend()
    trends = [trend.update(t, m) for t, m in zip(times, measured)]
    jar_any = [_required_dose(ntu) + algae + rng.gauss(0.0, JAR_TEST_NOISE_MG_PER_L)
               for ntu, algae, _ in conditions]
    return times, conditions, measured, trends, jar_any


# ---------------------------------------------------------------------------
# AI (ai_agent.decide 와 같은 순서: assess → recommend → AI1 → 폭 제한 → F1)
# ---------------------------------------------------------------------------
class ModelRunner:
    def __init__(self, model_dir):
        self.model_dir = model_dir
        self.models = ai_model.load_models(model_dir)
        self.guard = ai_model.load_guard(model_dir)
        self.margin = ai_model.MARGIN_REDUCTION    # load_guard 가 guard.json 값을 0~1.5 로 잘라 둔 값
        self.hash = ai_model.model_hash(model_dir)
        self.version = ai_model.load_model_info(model_dir).get('model_version', 'unknown')
        self.assessed = {}

    def assess_all(self, indexes, measured, trends):
        rows = [ai_model.features(measured[i], trends[i]) for i in indexes]
        for i, r in zip(indexes, ai_model.assess_batch(rows, *self.models, self.guard)):
            self.assessed[i] = r

    def decide(self, result, correction, previous):
        value, parts = ai_model.recommend(result, correction, self.margin)
        if value is None:
            return previous, parts
        if result['ood']:
            value = max(value, previous)
        value, _ = ai_model.limit_step(value, previous)
        return round(min(max(value, 5.0), 50.0), 4), parts


# ---------------------------------------------------------------------------
# 게이트웨이 (팀원2 gateway.Gateway 의 검사·폴백을 그대로, PLC 입출력만 흉내)
# ---------------------------------------------------------------------------
@contextlib.contextmanager
def gateway_sandbox():
    """gateway 모듈의 파일 경로를 임시 폴더로 돌린다. 진짜 logs/ 와 승인 목록은 건드리지 않는다."""
    import gateway
    folder = tempfile.mkdtemp(prefix='gw_')
    names = ('PACKETS', 'JAR_TEST', 'APPROVED', 'MODE_FILE', 'GATEWAY_LOG', 'REPLICA')
    saved = {name: getattr(gateway, name) for name in names if hasattr(gateway, name)}
    for name in saved:
        setattr(gateway, name, os.path.join(folder, os.path.basename(saved[name])))
    old_print = gateway.__dict__.get('print')
    gateway.print = lambda *a, **k: None     # 게이트웨이 화면 출력은 끈다 (기록 파일에는 남는다)
    try:
        yield gateway, folder
    finally:
        for name, value in saved.items():
            setattr(gateway, name, value)
        if old_print is None:
            del gateway.print
        else:
            gateway.print = old_print
        shutil.rmtree(folder, ignore_errors=True)


def make_gateway(gateway, approved, table):
    class SimGateway(gateway.Gateway):
        def __init__(self):
            self.plc = {'turbidity': INITIAL_RAW_TURBIDITY, 'sim_time': 0.0,
                        'dose': INITIAL_DOSE_SETPOINT, 'alarm': 0}

        def receive_multiple(self, tags, address):
            return [str(self.plc['turbidity']), str(self.plc['sim_time'])]

        def receive(self, tag, address):
            return str(self.plc['dose'] if tag[0] == 'DOSE_SETPOINT' else self.plc['alarm'])

        def send(self, tag, value, address):
            self.plc['dose'] = value

    gw = SimGateway()
    saved_argv, saved_sleep, saved_load = sys.argv, gateway.time.sleep, gateway.baseline.load
    sys.argv = ['gateway.py']
    gateway.baseline.load = lambda *a, **k: table

    def stop(_):
        raise StopIteration
    gateway.time.sleep = stop
    gw.cycle = lambda: None                   # main_loop 의 준비만 하고 첫 주기 전에 멈춘다
    try:
        gateway.Gateway.main_loop(gw)
    except StopIteration:
        pass
    finally:
        sys.argv, gateway.time.sleep, gateway.baseline.load = saved_argv, saved_sleep, saved_load
        del gw.cycle
    gw.approved = set(approved)
    return gw


# ---------------------------------------------------------------------------
# 한 기간 운전
# ---------------------------------------------------------------------------
def operate(period, schedule, days=PERIOD_DAYS, shadow=None, approved=None):
    """period 기간을 운전한다.
    schedule: [(시작 일, 모델 폴더), ...]. 그 날부터 그 모델이 PLC2에 적용된다 (섀도 승인 뒤 교체 재현).
    shadow:   모델 폴더. 주면 같은 입력으로 예측만 하고(적용 안 함) 가정 운전 결과를 따로 계산한다.
    approved: 게이트웨이 승인 해시. 기본은 schedule 의 모델 전부 (운영자가 승인해 둔 상태).
    돌려주는 것: {'records': 운전 기록 행, 'live': 요약, 'shadow': 요약 또는 None}"""
    times, conditions, measured, trends, jar_any = period_inputs(period, days)
    steps = len(times)
    per_prediction = PREDICTION_SECONDS // PROCESS_STEP_SECONDS
    predict_at = [i for i in range(steps) if i % per_prediction == 0]
    jar_at = {i for i, t in enumerate(times) if t % 86400 == JAR_TEST_HOUR * 3600}
    table = baseline.load()

    runners = [(int(day * 86400 // PROCESS_STEP_SECONDS), ModelRunner(path)) for day, path in schedule]
    for _, runner in runners:
        runner.assess_all(sorted(set(predict_at) | jar_at), measured, trends)
    if approved is None:
        approved = {runner.hash for _, runner in runners}

    lanes = [Lane('live', runners, approved, table)]
    if shadow:
        candidate = ModelRunner(shadow)
        candidate.assess_all(sorted(set(predict_at) | jar_at), measured, trends)
        # 섀도는 아직 승인 전이라 ②(승인 목록)는 건너뛰고 나머지 검사로 판정한다
        lanes.append(Lane('shadow', [(0, candidate)], {candidate.hash}, table))

    with gateway_sandbox() as (gateway, folder):
        for lane in lanes:
            lane.start(gateway, folder)
        for i in range(steps):
            ntu, algae, label = conditions[i]
            for lane in lanes:
                lane.step(i, times[i], ntu, algae, label, measured[i], trends[i],
                          jar_any[i] if i in jar_at else None, i in predict_at)
        for lane in lanes:
            lane.finish()

    live = lanes[0]
    records = []
    for i in range(steps):
        ntu, algae, label = conditions[i]
        needed = _required_dose(ntu) + algae
        actual = live.actual[i]
        ai = live.ai_rows[i]
        records.append({
            'sim_time_seconds': times[i], 'raw_turbidity_ntu': round(ntu, 4),
            'measured_turbidity_ntu': round(measured[i], 4), 'turbidity_trend': round(trends[i], 5),
            'algae_extra_mg_per_l': round(algae, 4), 'water_type': label,
            'dose_setpoint_mg_per_l': round(live.applied[i], 4), 'actual_dose_mg_per_l': round(actual, 4),
            'required_dose_mg_per_l': round(needed, 4), 'jar_test_dose_mg_per_l': round(jar_any[i], 4),
            'settled_turbidity_ntu': round(live.settled_now[i], 4), 'dosed_ph': round(_dosed_ph(actual), 4),
            'level_m': '',
            'settled_after_5h_ntu': '' if live.settled_after[i] is None else round(live.settled_after[i], 4),
            'ai_setpoint_mg_per_l': ai['setpoint'], 'ai_water_type': ai['water_type'],
            'ai_calm': int(ai['calm']), 'margin_applied': ai['margin'],
            'gateway_mode': live.modes[i], 'gateway_reject': live.rejected.get(times[i], ''),
            'model_version': ai['version'],
        })
    return {'records': records, 'live': live.summary(),
            'shadow': lanes[1].summary() if shadow else None}


class Lane:
    """AI 하나 + 게이트웨이 하나 + 공정 하나. 섀도 후보는 자기 공정(가정)에 적용한 것으로 따로 돈다."""

    def __init__(self, name, runners, approved, table):
        self.name, self.runners, self.approved, self.table = name, runners, approved, table

    def start(self, gateway, folder):
        self.gateway = gateway
        self.packets = os.path.join(folder, '%s_packets.jsonl' % self.name)
        self.log_path = os.path.join(folder, '%s_gateway.log' % self.name)
        self.jar_path = os.path.join(folder, '%s_jar_test.json' % self.name)
        self.mode_path = os.path.join(folder, '%s_mode.txt' % self.name)
        self.replica_path = os.path.join(folder, '%s_replica.json' % self.name)
        open(self.packets, 'w').close()
        with self.paths():
            self.gw = make_gateway(gateway, self.approved, self.table)
        self.queue = collections.deque(
            [INITIAL_DOSE_SETPOINT - _required_dose(INITIAL_RAW_TURBIDITY)] * QUEUE_LENGTH)
        self.ai_value, self.correction, self.seq, self.over_run, self.calm_time = INITIAL_DOSE_SETPOINT, 0.0, 0, 0, 0
        self.applied, self.actual, self.settled_now, self.modes, self.ai_rows = [], [], [], [], []
        self.chemical_kg = 0.0
        self.last = {'setpoint': INITIAL_DOSE_SETPOINT, 'water_type': '', 'calm': False, 'margin': 0.0, 'version': ''}
        self.below_baseline = self.predictions = 0
        self.squared_gap = 0.0

    @contextlib.contextmanager
    def paths(self):
        g = self.gateway
        saved = (g.PACKETS, g.GATEWAY_LOG, g.JAR_TEST, g.MODE_FILE, getattr(g, 'REPLICA', None))
        g.PACKETS, g.GATEWAY_LOG, g.JAR_TEST, g.MODE_FILE = self.packets, self.log_path, self.jar_path, self.mode_path
        g.REPLICA = self.replica_path      # 게이트웨이가 매 주기 쓰는 복제본도 임시 폴더로
        try:
            yield
        finally:
            g.PACKETS, g.GATEWAY_LOG, g.JAR_TEST, g.MODE_FILE, g.REPLICA = saved

    def runner_at(self, i):
        current = self.runners[0][1]
        for start, runner in self.runners:
            if i >= start:
                current = runner
        return current

    def step(self, i, t, ntu, algae, label, measured, trend, jar, predict):
        runner = self.runner_at(i)
        plc = self.gw.plc
        plc['turbidity'], plc['sim_time'] = measured, t   # PLC1 은 탁도계 값을 가진다 (AI도 같은 값을 읽는다)
        if jar is not None:                               # 매일 9시 자-테스트 (운영자 입력)
            with open(self.jar_path, 'w') as f:
                json.dump({'sim_time': t, 'dose_mg_per_l': jar, 'by': 'sim'}, f)
            result = runner.assessed[i]
            if result['required'] is not None:
                self.correction = ai_model.jar_correction(jar, result['required'])
        if predict:
            result = runner.assessed[i]
            self.ai_value, parts = runner.decide(result, self.correction, self.ai_value)
            self.seq += 1
            packet = {'process': 'chemical', 'setpoint': self.ai_value, 'unit': 'mg/L', 'created_at': 'sim',
                      'seq': self.seq, 'model_version': runner.version, 'model_hash': runner.hash,
                      'inputs': {'turbidity_ntu': measured, 'turbidity_trend': trend, 'sim_time': t},
                      'water_type': result['water_type'], 'confidence': result['confidence'],
                      'parts': parts, 'flags': result['flags']}
            with open(self.packets, 'a') as f:
                f.write(json.dumps(packet) + '\n')
            calm = result['water_type'] == 'normal' and not result['flags']
            self.last = {'setpoint': self.ai_value, 'water_type': result['water_type'], 'calm': calm,
                         'margin': parts.get('margin_reduction', 0.0), 'version': runner.version}
            base = baseline.baseline_dose(measured, self.table, self.gw.correction)
            self.predictions += 1
            self.below_baseline += self.ai_value < base - self.gateway.BELOW_BASELINE
            self.squared_gap += (self.ai_value - base) ** 2

        # 공정: PLC2 설정값 → 펌프 → 5시간 뒤 침전수
        command = min(max(PRODUCTION_FLOW * plc['dose'] / 1000, 0.0), CHEMICAL_PUMP_MAX)
        actual = command * 1000 / PRODUCTION_FLOW
        self.chemical_kg += command * PROCESS_STEP_SECONDS / 3600
        self.queue.append(actual - (_required_dose(ntu) + algae))
        settled = _settled_turbidity(self.queue.popleft())
        self.over_run = self.over_run + 1 if settled > TURBIDITY_LIMIT else 0
        plc['alarm'] = 1 if self.over_run * PROCESS_STEP_SECONDS > TURBIDITY_ALARM_MINUTES * 60 else 0

        with self.paths():
            self.gw.cycle()
            if self.gw.mode == 'fallback':         # 운영자: 경보 없는 1시간을 보면 복귀 승인
                self.calm_time = self.calm_time + PROCESS_STEP_SECONDS if plc['alarm'] == 0 else 0
                if self.calm_time >= RESUME_AFTER_CALM_SECONDS:
                    self.gateway.write_atomic(self.mode_path, 'ai')
                    self.calm_time = 0
        self.applied.append(plc['dose'])
        self.actual.append(actual)
        self.settled_now.append(settled)
        self.modes.append(self.gw.mode)
        self.ai_rows.append(dict(self.last))

    def finish(self):
        n = len(self.settled_now)
        # 넣은 시각 기준으로 5시간 뒤 침전수를 붙인다 (기간 끝 5시간은 아직 모른다)
        self.settled_after = [self.settled_now[i + QUEUE_LENGTH] if i + QUEUE_LENGTH < n else None
                              for i in range(n)]
        with open(self.log_path) as f:
            self.events = [json.loads(line) for line in f if line.strip()]
        self.rejected = {e['sim_time']: e['stage'] for e in self.events if e['result'] == 'reject'}

    def summary(self):
        counts = collections.Counter(e['result'] for e in self.events)
        stages = collections.Counter(e['stage'] for e in self.events if e['result'] == 'reject')
        fallbacks = [e['stage'] for e in self.events if e['result'] == 'fallback']
        step_hours = PROCESS_STEP_SECONDS / 3600
        # 처음 5시간의 침전수는 시작 전 물이라 뺀다
        over = sum(1 for s in self.settled_now[QUEUE_LENGTH:] if s > TURBIDITY_LIMIT) * step_hours
        packets = counts['accept'] + counts['reject'] + counts['ignored']
        return {
            'packets': packets,
            'rejects': counts['reject'],
            'reject_rate': counts['reject'] / packets if packets else 0.0,
            'reject_stages': dict(stages),
            'fallbacks': len(fallbacks),
            'fallback_causes': dict(collections.Counter(fallbacks)),
            'below_baseline_rate': self.below_baseline / self.predictions if self.predictions else 0.0,
            'baseline_rmse': (self.squared_gap / self.predictions) ** 0.5 if self.predictions else 0.0,
            'over_hours': over,
            'max_settled': max(self.settled_now[QUEUE_LENGTH:], default=0.0),
            'chemical_t': self.chemical_kg / 1000,
            'model_hash': self.runners[-1][1].hash,
            'model_version': self.runners[-1][1].version,
            'margin_reduction': self.runners[-1][1].margin,
        }


def write_records(records, path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=RECORD_COLUMNS)
        writer.writeheader()
        writer.writerows(records)


def read_records(path):
    with open(path) as f:
        return list(csv.DictReader(f))
