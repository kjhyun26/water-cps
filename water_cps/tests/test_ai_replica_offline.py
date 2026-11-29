"""AI 복제본 시험: ai_agent.py 가 PLC 대신 logs/replica.json 을 읽고, 복제본이 없거나 깨졌거나 멈추면
추천(패킷 쓰기)을 멈췄다가 정상이 되면 잇는지 본다. 끝에 가짜 PLC 게이트웨이와 이어 붙여
복제본 → AI 패킷 → 게이트웨이 통과, 복제본 멈춤 → AI 멈춤 → 게이트웨이 stale 폴백을 본다.
minicps·mininet 없이 돈다. 관리자 권한 필요 없음, 1초. 추천 로직(decide)은 가짜 값으로 바꿔 끼운다.

실행: cd ~/water_cps && venv/bin/python gateway.py approve && venv/bin/python tests/test_ai_replica_offline.py
임시 폴더에서 돌아 logs/ 를 건드리지 않는다.
"""
import contextlib
import datetime
import io
import json
import os
import shutil
import sys
import tempfile
import types

WATER = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # tests/ 의 위 폴더
HERE = tempfile.mkdtemp(prefix='ai_replica_test_')
os.chdir(HERE)
os.makedirs('logs')
os.makedirs('dataset')
shutil.copy(os.path.join(WATER, 'dataset/approved_models.json'), 'dataset/approved_models.json')
sys.path.insert(0, WATER)

# minicps 없이 불러오도록 HMI 자리에 빈 클래스를 넣는다 (AI·게이트웨이 둘 다 HMI 를 상속한다)
minicps = types.ModuleType('minicps')
minicps.devices = types.ModuleType('minicps.devices')
minicps.devices.HMI = object
sys.modules['minicps'] = minicps
sys.modules['minicps.devices'] = minicps.devices
sys.argv = ['gateway.py']
import ai_agent  # noqa: E402
import ai_model  # noqa: E402
import gateway  # noqa: E402

HASH = json.load(open('dataset/approved_models.json'))['approved'][0]['model_hash']
PACKET_KEYS = ['confidence', 'created_at', 'flags', 'inputs', 'model_hash', 'model_version', 'parts',
               'process', 'seq', 'setpoint', 'unit', 'water_type']
FAILS = []


def expect(name, got, want):
    ok = got == want
    print('[%s] %s: got %s' % ('PASS' if ok else 'FAIL', name, got))
    if not ok:
        FAILS.append(name)


def fake_decide(turbidity, trend, models, guard, previous, correction, limit=True):
    return 17.0, {'water_type': 'normal', 'confidence': 1.0, 'ood': [], 'flags': []}, {'base': 17.0}


ai_agent.decide = fake_decide


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeAi(ai_agent.AiAgent):
    """setup() 대신 모델 없이 준비한다. PLC 읽기·쓰기를 부르면 기록한다(부르면 안 된다)."""

    def __init__(self, clock):
        self.models = self.guard_config = None
        self.model_version, self.model_hash = 'test', HASH
        self.guard = ai_agent.TurbidityGuard(6.0)
        self.trend = ai_model.TurbidityTrend()
        self.turbidity_trend = 0.0
        self.setpoint = 17.0
        self.correction = 0.0
        self.last_jar_key = self.last_prediction_time = None
        self.seq = 1000
        self.paused = self.ood_active = False
        self.replica = ai_agent.ReplicaWatch(clock=clock)
        self.plc_calls = []

    def receive(self, *args):
        self.plc_calls.append(('receive', args))

    def receive_multiple(self, *args):
        self.plc_calls.append(('receive_multiple', args))

    def send(self, *args):
        self.plc_calls.append(('send', args))


def write_replica(sim_time, turbidity=6.0, written_at=None, **over):
    record = {'sim_time': sim_time, 'turbidity_ntu': turbidity, 'source': 'gateway',
              'written_at': written_at or datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds')}
    record.update(over)
    with open('logs/replica.json', 'w') as f:
        f.write(json.dumps(record))


def packets():
    if not os.path.exists('logs/ai_predictions.jsonl'):
        return []
    return [json.loads(line) for line in open('logs/ai_predictions.jsonl') if line.strip()]


def run_step(ai):
    """(새 패킷 수, 출력)."""
    before = len(packets())
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        ai.step()
    return len(packets()) - before, out.getvalue()


def replica_error(path='logs/replica.json'):
    try:
        ai_agent.read_replica(path)
    except ai_agent.ReplicaError as error:
        return error.kind
    return None


# ---------------------------------------------------------------- read_replica
write_replica(1234.0, 7.5)
expect('read: valid replica', ai_agent.read_replica()[:2], (1234.0, 7.5))
os.remove('logs/replica.json')
expect('read: missing', replica_error(), 'missing')
open('logs/replica.json', 'w').write('{"sim_time": 12')
expect('read: half-written JSON', replica_error(), 'broken')
open('logs/replica.json', 'w').write('[1, 2]')
expect('read: not an object', replica_error(), 'broken')
write_replica(1234.0, source='attacker')
expect('read: source is not gateway', replica_error(), 'broken')
write_replica('1234')
expect('read: sim_time string', replica_error(), 'broken')
write_replica(1234.0, turbidity=float('nan'))
expect('read: turbidity NaN', replica_error(), 'broken')
write_replica(True)
expect('read: sim_time bool', replica_error(), 'broken')
write_replica(1234.0)
del_key = json.load(open('logs/replica.json'))
del del_key['turbidity_ntu']
json.dump(del_key, open('logs/replica.json', 'w'))
expect('read: turbidity missing', replica_error(), 'broken')

# ---------------------------------------------------------------- 추천 루프
clock = Clock()
ai = FakeAi(clock)
write_replica(1000.0, 6.0)
new, out = run_step(ai)
expect('loop: first fresh replica -> packet', new, 1)
expect('loop: start logged', '복제본 사용 시작' in out, True)
p = packets()[-1]
expect('loop: packet inputs come from replica', (p['inputs']['sim_time'], p['inputs']['turbidity_ntu']),
       (1000.0, 6.0))
expect('loop: packet format unchanged (12 keys)', sorted(p), PACKET_KEYS)
expect('loop: packet inputs keys unchanged', sorted(p['inputs']), ['sim_time', 'turbidity_ntu', 'turbidity_trend'])
clock.now += 1
write_replica(1100.0)
expect('loop: not due yet (100 s) -> no packet', run_step(ai)[0], 0)
clock.now += 1
write_replica(1300.0)
expect('loop: due (300 s) -> packet', run_step(ai)[0], 1)

# sim_time 이 늘지 않음: 10초 안이면 정상, 넘으면 경보 하나, 다시 찍지 않음
clock.now += ai_agent.REPLICA_STALE_SECONDS - 1
new, out = run_step(ai)
expect('stale: sim_time same for 9 s -> still ok, no alarm', (new, '경보' in out), (0, False))
clock.now += 2
new, out = run_step(ai)
expect('stale: sim_time same for 11 s -> alarm, no packet', (new, '경보' in out and '늘지 않음' in out), (0, True))
clock.now += 5
expect('stale: alarm not repeated every cycle', run_step(ai)[1], '')
# 멈춘 동안 written_at 만 새로 쓰여도(게이트웨이는 돌고 PLC1 시각이 멈춤) 멈춘 것으로 본다
write_replica(1300.0)
clock.now += 1
expect('stale: fresh written_at but same sim_time -> still stopped', run_step(ai), (0, ''))
os.remove('logs/replica.json')
clock.now += 1
new, out = run_step(ai)
expect('missing: alarm (kind changed), no packet', (new, '경보' in out and '없음' in out), (0, True))
open('logs/replica.json', 'w').write('garbage')
clock.now += 1
new, out = run_step(ai)
expect('broken: alarm, no packet', (new, '경보' in out and '읽지 못함' in out), (0, True))
# 정상으로 돌아오면 바로 잇는다 (멈춘 동안 밀린 주기라 곧바로 추천)
write_replica(2000.0, 8.0)
clock.now += 1
new, out = run_step(ai)
expect('recover: packet again', new, 1)
expect('recover: logged', '추천 다시 시작' in out, True)
expect('recover: packet uses new replica values',
       (packets()[-1]['inputs']['sim_time'], packets()[-1]['inputs']['turbidity_ntu']), (2000.0, 8.0))
expect('loop: seq keeps increasing', [p['seq'] for p in packets()], sorted({p['seq'] for p in packets()}))
# 공정 시각이 줄면(시뮬레이터 재시작) 새 기준으로 잰다
write_replica(500.0)
clock.now += 1
new, out = run_step(ai)
expect('sim_time went back -> rebased and recommends', (new, '줄었음' in out), (1, True))
expect('AI never touched a PLC (receive/send)', ai.plc_calls, [])

# ---------------------------------------------------------------- 한 번 쓰는 명령: jartest, status
cmd = FakeAi(Clock())
sys.argv = ['ai_agent.py', 'jartest', '20.5']
write_replica(4321.0)
with contextlib.redirect_stdout(io.StringIO()):
    cmd.main_loop()
expect('jartest: sim_time from replica', json.load(open('logs/jar_test.json'))['sim_time'], 4321.0)
os.remove('logs/jar_test.json')
old = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=5)).isoformat(timespec='seconds')
write_replica(4400.0, written_at=old)
with contextlib.redirect_stdout(io.StringIO()):
    cmd.main_loop()
expect('jartest: old replica (written 5 min ago) -> not entered', os.path.exists('logs/jar_test.json'), False)
os.remove('logs/replica.json')
with contextlib.redirect_stdout(io.StringIO()):
    cmd.main_loop()
expect('jartest: no replica -> not entered', os.path.exists('logs/jar_test.json'), False)
write_replica(4500.0, 9.0)
out = io.StringIO()
with contextlib.redirect_stdout(out):
    cmd.status_once()
expect('status: shows replica turbidity', '9.0 NTU' in out.getvalue(), True)
expect('status: no PLC2 line', 'PLC2 현재' in out.getvalue(), False)
expect('status/jartest never touched a PLC', cmd.plc_calls, [])

# ---------------------------------------------------------------- 게이트웨이와 이어 붙이기
for path in ('logs/replica.json', 'logs/ai_predictions.jsonl', 'logs/gateway.log', 'logs/gateway_mode.txt'):
    if os.path.exists(path):
        os.remove(path)


class FakeGateway(gateway.Gateway):
    def __init__(self):
        self.plc = {'turb': 6.0, 'sim': 10000.0, 'dose': 17.0, 'alarm': 0}
        sys.argv = ['gateway.py']

    def receive_multiple(self, tags, address):
        return [str(self.plc['turb']), str(self.plc['sim'])]

    def receive(self, tag, address):
        return str(self.plc['dose'] if tag[0] == 'DOSE_SETPOINT' else self.plc['alarm'])

    def send(self, tag, value, address):
        self.plc['dose'] = value

    def start(self):
        saved = gateway.time.sleep
        gateway.time.sleep = lambda s: (_ for _ in ()).throw(StopIteration)
        self.cycle = lambda: None
        try:
            gateway.Gateway.main_loop(self)
        except StopIteration:
            pass
        finally:
            gateway.time.sleep = saved
            del self.cycle

    def step(self, seconds=60):
        self.plc['sim'] += seconds
        self.cycle()


def gateway_results(mark=0):
    return [json.loads(line) for line in open('logs/gateway.log').read().splitlines()[mark:]]


with contextlib.redirect_stdout(io.StringIO()):
    gw = FakeGateway()
    gw.start()
    gw.step(60)
    clock = Clock()
    ai = FakeAi(clock)
    open('logs/ai_predictions.jsonl', 'w').close()
    gw.offset = 0
    ai.step()                      # 복제본 → 패킷
    gw.step(60)                    # 다음 주기에 검사
expect('chain: AI packet from replica passes all 8 checks',
       [(e['result'], e['stage']) for e in gateway_results() if e['result'] in ('accept', 'reject')],
       [('accept', None)])
# 게이트웨이가 복제본을 못 쓰게 되면(tmp 자리에 디렉터리) AI 가 멈추고 게이트웨이는 stale 폴백
os.makedirs('logs/replica.json.tmp')
mark = len(gateway_results())
before = len(packets())
alarm = False
with contextlib.redirect_stdout(io.StringIO()) as out:
    for _ in range(20):            # 게이트웨이 공정 60초 × 20, AI 실제 1초 × 20
        gw.step(60)
        clock.now += 1
        ai.step()
alarm = '[AI][REPLICA] 경보' in out.getvalue()
results = gateway_results(mark)
expect('chain stall: AI alarm', alarm, True)
expect('chain stall: AI wrote no packet', len(packets()) - before, 0)
expect('chain stall: gateway stale fallback',
       [(e['result'], e['stage']) for e in results if e['result'] == 'fallback'], [('fallback', 'stale')])
expect('chain stall: baseline written to PLC2', round(gw.plc['dose'], 2), round(gw.baseline_now(), 2))
os.rmdir('logs/replica.json.tmp')
mark = len(gateway_results())
with contextlib.redirect_stdout(io.StringIO()):
    gw.step(60)                    # 복제본 다시 씀
    clock.now += 1
    ai.step()                      # AI 다시 추천
    gw.step(60)
expect('chain recover: AI packet checked again, ignored while in fallback',
       [e['result'] for e in gateway_results(mark) if e['result'] in ('accept', 'reject', 'ignored')], ['ignored'])

print('\nFAILS:', FAILS)
os.chdir(WATER)
shutil.rmtree(HERE, ignore_errors=True)
print('RESULT=%s' % ('PASS' if not FAILS else 'FAIL'))
