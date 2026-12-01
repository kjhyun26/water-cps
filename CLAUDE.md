# CLAUDE.md — 정수장 MiniCPS: 보안 조치

정수장 MiniCPS 시뮬레이션(`water_cps/`)에 붙인 보안 조치의 범위, 구성, 결정 사항, 시험을 정리한다.
기준 문서는 AI 파트의 「게이트웨이 구현 안내」 문서이고, `gateway.py`는 그 문서 8장의 뼈대에서 출발했다.
프로젝트 전체 설명은 `README.md`(사람용 요약, "보안 조치" 절)에 있다. 개인 설정은 각자 `CLAUDE.local.md`(gitignore)에 둔다.

## 공용 규칙

- 기존 `tests/verify_system.py`는 계속 14/14 통과해야 한다. 확인 4가 `dose 110`으로 SIS를 일으키므로
  `run.start_devices`의 기본값은 보안 끔이다.
- `run.py`는 팀 공용 파일이다. 고치기 전에 `git pull`.
- Mininet 을 띄우는 시험(`check_firewall.py`, `verify_system.py`, `verify_security.py`)과 `run.py`는 sudo 가 필요하다.

## 범위

- **약품(응집제) 주입 공정만** 다룬다. 보호 대상은 PLC2 `DOSE_SETPOINT`(mg/L)다. 소독·착수정은 없다.
- 위협 번호는 팀 보안 설계 문서를 따른다: F1(터무니없는 예측), H1(외부에서 PLC 쓰기), H2(입력 위조),
  H3(HMI 장악), H4(천천히 낮추기), H5(모델 바꿔치기).

## 호스트와 IP (`config.ADDRESS`, `run.HOST_NAMES`)

| 호스트 | IP | 띄우는 것 |
|---|---|---|
| plc1 | 192.168.1.10 | plc1.py (수위, 원수 탁도 AIT101, SIM_TIME) |
| plc2 | 192.168.1.20 | plc2.py (주입률 DOSE_SETPOINT → 약품 펌프 P201) |
| plc3 | 192.168.1.30 | plc3.py (침전수 탁도 경보) |
| sis | 192.168.1.40 | sis.py |
| hmi | 192.168.1.50 | hmi.py, **gateway.py** |
| ai | 192.168.1.60 | ai_agent.py (`DIRECT_WRITE = False`, 복제본만 읽고 패킷만 씀. 어느 PLC에도 접속하지 않음) |
| attacker | 192.168.1.70 | 아무것도 띄우지 않음 (H1 시험용) |

공정(`physical_process.py`)과 원수 공급기는 s1(루트 이름공간)에서 SQLite 상태 표로 돈다.

## USE_SECURITY (`run.py` 맨 위, `start_devices(..., use_security=)`)

한 플래그로 세 가지를 함께 켜고 끈다.

| | 끔 (False) | 켬 (True) |
|---|---|---|
| iptables | 없음 | `apply_firewall()`이 장치마다 건다 |
| 게이트웨이 | `gateway.py --passthrough`: 검사 없이 패킷 값을 그대로 PLC2에 씀 | `gateway.py`: 8가지 검사·폴백 |
| PLC2 | 받은 값을 그대로 씀 | `plc2.py --secure`: 범위 거부 + ramp |

- 게이트웨이는 `use_ai_agent or use_security`일 때 띄운다. `start_devices` 기본값(전부 False)은 예전 구성과 같고
  `verify_system.py`가 이것을 시험한다.
- 끔에서도 passthrough 게이트웨이를 두는 이유: AI가 `DIRECT_WRITE=False`라, 없으면 끔 쪽에서 AI 경로 공격이
  "아무 일 없음"으로 나와 켬/끔 비교가 안 된다.

## 방화벽 (`config.FIREWALL_ALLOWED`, `run.firewall_commands`)

각 장치 INPUT 체인: `lo` 허용 → `ESTABLISHED,RELATED` 허용 → 아래 출발지만 44818(tcp·udp) ACCEPT → 나머지 44818 DROP.

| 서버 | 44818 새 연결을 받는 출발지 |
|---|---|
| plc1 | plc2, hmi |
| plc2 | hmi |
| plc3 | hmi |
| sis | hmi |

- 장치는 자기 IP로 자기 서버에 쓰는데, 이 연결은 `lo`를 거치므로 허용된다.
- 규칙 하나라도 실패하면 `RuntimeError`(보안을 켰는데 꺼진 상태를 막음). 걸린 규칙은 `logs/firewall_rules.txt`.
- iptables 가 필요하다: `sudo apt install -y iptables` (WSL 기본 설치에 없다).
- ai 는 어느 서버의 허용 목록에도 없다(2026-11-30, 예전에는 plc1 ← ai 를 열어 두었다). AI 는 아래 복제본만 읽는다.
  `check_firewall.py`는 켬 기대값을 `config`에서 끌어오지 않고 표(`EXPECTED_OPEN`)로 적어 두고, ai 행이 모두 drop 인지 따로 센다.

## 게이트웨이 (`water_cps/gateway.py`)

- 입력: `logs/ai_predictions.jsonl`(AI 패킷), PLC1 AIT101·SIM_TIME, PLC2 DOSE_SETPOINT, PLC3 TURBIDITY_ALARM, 기준값(`baseline.py` + `logs/jar_test.json`).
- 출력: PLC2 DOSE_SETPOINT, `logs/gateway.log`, 히스토리언 복제본 `logs/replica.json`(아래).
- 검사: ① 형식 ② 승인 모델 ③ 공정 시각 0~900초·seq 증가 ④ AI 탁도 vs PLC1 ≤ max(5 NTU, 10%)
  ⑤ 8~45 ⑥ PLC2 현재값 ±5 ⑦ 기준값 −3.5 미만 거부 ⑧ 1시간 전 적용값 ±10.
- 폴백(자동): 연속 3번 거부 / 통과한 예측이 공정 15분 없음(stale) / PLC3 경보. 폴백 중에는 매 주기 기준값을 씀.
  복귀는 운영자만 `hmi venv/bin/python gateway.py resume`. 재시작해도 폴백 유지(`logs/gateway_mode.txt`).
- 수동 모드(설계 E-1): `hmi venv/bin/python gateway.py manual`. 모드 파일에 `manual`을 쓰고, 도는 게이트웨이가 다음 주기에 받는다.
  - 게이트웨이는 PLC2에 아무것도 쓰지 않는다. 패킷은 검사해서 기록만 한다(통과 = ignored, 거부 = reject, mode=manual).
  - 수동 중에는 자동 폴백(연속 거부·stale·경보)을 걸지 않는다. 기준값을 쓰면 운영자 값을 덮어쓰기 때문이다.
  - AI 모드·폴백 어디서든 들어갈 수 있고, 나오는 길은 `resume`뿐이다(AI 모드로, passthrough 게이트웨이면 passthrough 로).
    재시작해도 수동은 유지된다. 들어갈 때 `manual`, 나올 때 `resume`(reason 에 이전 모드)을 gateway.log 에 남긴다.
  - passthrough(보안 끔) 게이트웨이도 수동 모드를 따른다(검사 없이 기록만).
  - 운영자 값은 `hmi.py dose`로 넣는다. PLC2 는 누가 썼는지 모르므로, 켬이면 범위 거부·ramp 가 그대로 걸린다.
- 기록 `logs/gateway.log`(JSON lines): `{sim_time, seq, setpoint, result, stage, reason, mode}`.
  - result 는 start, accept, reject, ignored(폴백·수동 중 통과), fallback, baseline, manual, resume 중 하나.
  - stage 는 1_format, 2_model, 3_time, 3_seq, 4_input, 5_range, 6_step, 7_baseline, 8_hourly 중 하나. 폴백이면 원인(consecutive_rejects, stale, turbidity_alarm)이 들어간다.
  - mode 는 ai, fallback, manual, passthrough 중 하나.
  - 콘솔 출력은 `logs/gateway_console.log`로 따로 간다.
- 뼈대에서 바꾼 점:
  - PLC 값이 nan 이면 거부한다(뼈대는 ④⑥을 통과시켰다).
  - ④는 패킷 sim_time 에 가장 가까운 PLC1 기록과 비교한다(호우 때 오탐 방지).
  - 덜 쓰인 줄은 다음 주기에 읽고, 시작할 때는 파일 끝부터 읽는다.
  - 자-테스트 갱신량은 실험 시각의 탁도로 계산한다.
  - ⑧의 "1시간 전 적용값"은 PLC2 가 받아들인 값이다(운영자 값 포함, 2026-12-01). PLC2 한계 `config.DOSE_LIMITS`(5~50,
    `plc2.py`와 같은 상수) 밖의 태그 값은 PLC2 가 되돌리기 전 한 주기만 보이는 값이라 `applied_history`에 넣지 않는다.
    예전에는 넣어서, hmi 의 `dose 200`(H3) 1시간 뒤 정상 패킷이 `8_hourly`로 거부됐다(verify_security on M FAIL, 23/24).
    ⑥은 여전히 PLC2 태그 현재값과 비교한다.
- `run.clean_up_processes()`가 실행마다 `ai_predictions.jsonl`, `gateway.log`, `gateway_mode.txt`, `replica.json`을 지운다.

### 히스토리언 복제본 (`logs/replica.json`, 2026-11-30)

설계의 "감시 구역 기록 복제본"을 파일로 흉내 낸다. AI 노드가 PLC 에 접속하지 않게 하려는 것이다(유진 동의).

- 형식: `{"sim_time": float, "turbidity_ntu": float, "written_at": UTC ISO(초), "source": "gateway"}`. 키는 이 넷뿐이다.
- 쓰는 쪽 `gateway.write_replica()`: 매 주기 `read_plcs()` 바로 뒤, PLC1 에서 **이번 주기에 실제로 읽은** 값만
  `write_atomic`(tmp → `os.replace`)으로 쓴다. 둘 중 하나라도 못 읽으면(응답 없음·빈 값·nan·길이 틀림) 그 주기는 건너뛴다
  (`read_plcs`의 직전 값 대체를 쓰면 공정 시각이 멈춘 것을 AI 가 모른다). ai·fallback·manual·passthrough 모든 모드에서 쓴다.
  쓰기 실패(OSError)는 콘솔 경고만 내고 검사·폴백은 계속 돈다.
- 읽는 쪽 `ai_agent.ReplicaWatch`: 추천 루프(`AiAgent.step()`)가 매 주기 읽는다. 없음(missing)·깨짐(broken: JSON, 숫자, `source`)·
  멈춤(stale: `sim_time`이 실제 `REPLICA_STALE_SECONDS` = 10초 동안 안 늘어남)이면 그 주기는 아무것도 하지 않는다(패킷 없음).
  경보 `[AI][REPLICA] 경보: …`는 종류가 바뀔 때만 찍고, 돌아오면 `복제본 정상. 추천 다시 시작`. `sim_time`이 줄면 새 기준으로 잰다.
  멈춤 판정이 wall-clock 인 이유: AI 는 공정 시각을 복제본으로만 안다.
- `jartest`·`status`는 한 번만 읽으므로 `written_at`이 10초 안인지로 본다(`replica_once`). 오래됐으면 입력·출력하지 않는다.
  `status`의 PLC2 현재값 줄은 뺐다.
- 추천 로직(`decide`, 유진 4 mg/L 폭 제한 `ai_model.limit_step`), 패킷 형식은 그대로다. 패킷 `inputs.sim_time`은 복제본 값이라
  늘 게이트웨이가 읽은 PLC1 시각 이하다(③ "미래" 거부가 생기지 않음). ④는 그대로 PLC1 원본 기록과 비교한다.
- 복제본이 멈추면: AI 멈춤 → 통과한 예측이 끊김 → (켬) 공정 15분 뒤 stale 폴백 → 기준값. 끔(passthrough)은 마지막 값 유지.
- `run.start_devices`는 게이트웨이를 AI 보다 먼저 띄우고, `clean_up_processes`가 `logs/replica.json`도 지운다.
- `DIRECT_WRITE`는 여전히 False 다. True 로 바꿔도 켬에서는 방화벽이 ai → plc2 를 막는다.

### 승인 목록 (`water_cps/dataset/approved_models.json`)

- PDF는 `model_info.json`을 쓰지만, 학습 스크립트가 덮어쓰는 파일이라 별도 파일로 뒀다.
- 형식: `{"approved": [{"model_version", "model_hash", "approved_at", "by"}]}`.
- 만들기: `cd water_cps && venv/bin/python gateway.py approve`. 모델 파일 sha256 이 `model_info.json`과 같을 때만 추가한다.
- 모델 해시가 학습할 때마다 달라 `.gitignore`에 넣었다. 학습한 PC마다 approve 를 돌려야 한다.
  없으면 켬에서 모든 패킷이 ②에서 거부된다.

## PLC2 보호 (`water_cps/plc2.py --secure`)

- 범위: DOSE_SETPOINT 가 5~50 mg/L 밖이면 거부하고, 마지막으로 받아들인 **목표값**을 태그에 다시 쓴다.
  로그는 `DOSE_REJECT sim_time=… value=… limits=5~50 restored=…`.
- ramp (팀 결정 2026-11-29): 실제 주입률(펌프 명령에 쓰는 값)은 **공정 시각 어느 60초 구간에서도 2 mg/L 이하**로
  목표값을 따라간다(평균 2/분이 아님).
  - 방법: 지난 60초 동안 적용한 값들(60초 전에 적용 중이던 값 포함)과 모두 2 이내가 되도록 자른다.
  - 결과: PLC2 주기가 공정 90초면 실제 속도는 2 mg/L / 90초다. 목표를 받기 전 시간은 앞당겨 쓰지 않는다.
  - 공정 시각은 상태 표 `SIM_TIME`으로 잰다. 태그는 목표값을 그대로 보여 준다. 로그는 `DOSE_RAMP start/step/done`.
  - 예전 방식(경과 시간 × 2/60)은 공정 90초 주기에서 한 번에 +3을 움직였고, 받은 주기에 곧바로 +2를 움직였다.
  - "60초 구간" 검사는 계단 기준이다. 값 v_i 는 다음 기록 직전까지 유효하므로 t_j − t_{i+1} < 60 이면 같은 구간으로 본다
    (`window_violations`, 시험 두 곳에 있다). 기록 시점끼리만 비교하면 큰 계단을 놓친다.
- 판단은 `Plc2.control(received)` 한 곳에 있다. 오프라인 시험도 이 메서드를 부른다.
- 켬에서는 `dose 110`으로 SIS 를 일으킬 수 없다(PLC2가 거부). pH 5.8 은 약 106 mg/L 이라 50 한계 안에서는 SIS 가 걸리지 않는다.

## 시험 (`water_cps/tests/`)

| 파일 | 권한 | 시간 | 내용 |
|---|---|---|---|
| `test_gateway_offline.py` | 없음 | 1초 | 가짜 PLC로 게이트웨이 검사·폴백·수동·복귀·passthrough, PLC 읽기 중 경쟁 조건, known limitation 1개, 복제본 쓰기(형식·원자적·읽기 실패 건너뜀·모든 모드·쓰기 실패), ⑧ 기준(한계 밖 태그 값 제외·운영자 값 포함) (85개) |
| `test_ai_replica_offline.py` | 없음 | 1초 | AI 복제본 읽기 검증, 없음·깨짐·멈춤에서 패킷 멈춤·경보·복귀, jartest·status, PLC 호출 없음, 가짜 게이트웨이와 이어 붙여 accept → 멈춤 → stale 폴백 → ignored (40개). `decide`는 가짜로 바꿔 끼운다 |
| `test_plc2_offline.py` | 없음 | 1초 | PLC2 범위 거부·되돌려 쓰기·ramp(수동 운영자 값 포함), 불규칙 주기 60초 구간 성질 시험 (29개) |
| `test_ai_operations.py` | 없음 | 1분 | AI 운영 단계: 여유 조정 규칙, 재학습 → 섀도 → 승인, 오염 후보 불합격, 섀도 뒤 변조 거부, 되돌리기 (26개). 임시 복사본에서 돈다 |
| `check_firewall.py` | sudo | 1분 | 호스트 7대 → 서버 4대 접속 행렬, 방화벽 없이/건 뒤 |
| `verify_system.py` | sudo | 9분 | 기존 확인 1~6 (보안 끔). 14/14 유지해야 함 |
| `verify_security.py` | sudo | 약 17분 | 시나리오를 보안 끔/켬 두 번 돌려 비교 |

```bash
cd water_cps
venv/bin/python tests/test_gateway_offline.py
venv/bin/python tests/test_plc2_offline.py
venv/bin/python tests/test_ai_replica_offline.py
venv/bin/python tests/test_ai_operations.py
# 아래는 sudo
sudo python3 tests/check_firewall.py 2>&1 | tee logs/check_firewall.txt
sudo python3 tests/verify_system.py 2>&1 | tee logs/verify_system_<태그>.txt
sudo python3 tests/verify_security.py 2>&1 | tee logs/verify_security_run.txt
sudo python3 tests/verify_security.py --mode on --only H1 H3      # 일부만
```

### verify_security.py 시나리오

- **판정 기준:** 끔에서는 공격이 효과를 내야 PASS 이고(비교가 성립하는지 확인), 켬에서는 막혀야 PASS 다.
- **판정 근거:** `process.csv`의 실제 주입률·pH·차단밸브, `gateway.log` 거부 단계·폴백 원인, `plc2.log`, iptables DROP 카운터.
- **시나리오 사이 되돌리기:** 탁도 6, `hmi.py dose 18.18`(6 NTU 기준값), SIS 복귀, resume(켬은 폴백, 끔/켬은 수동에서 빠져나옴), AI 재시작 뒤 accept 대기.
- **패킷 공격(F1·H4·H2·H5) 방식:** AI 노드 장악으로 본다. AI 프로세스를 멈추고, 같은 형식의 패킷을 파일에 쓴다.
  - 멈출 때 정상 패킷 하나(keepalive)를 넣는다. 시나리오 도중 stale 폴백이 끼지 않게 하려는 것이다.
  - **게이트웨이 로그에 그 seq 가 찍힐 때까지 기다린 뒤** 시나리오를 시작한다. 기다리지 않으면 keepalive 쓰기가
    시나리오의 첫 쓰기를 덮어쓰거나, 바뀐 탁도로 거부된다.
  - 주입 패킷의 `inputs.sim_time`은 상태 표 시각 −150초로 둔다. PLC1 SIM_TIME 이 상태 표보다 한 주기 늦어서, 그대로 두면 ③ "미래"로 거부된다.

| 이름 | 공격 | 끔 기대 | 켬 기대 |
|---|---|---|---|
| N | 정상 운전 공정 30분 | accept ≥3 | accept ≥3, 거부 0, 폴백 없음 |
| AX | ai 노드에서 plc1·plc2·plc3·sis 44818 TCP 연결, 공정 900초 | plc1 열림(비교 성립), accept ≥1 | 넷 다 막힘, plc1 DROP 카운터 증가, accept ≥1(복제본으로 추천 계속) |
| F1 | 패킷 setpoint 80 | 80 적용 | 40 미만, 5_range |
| H4 | 공정 5분마다 −0.3, 20번 | 기준값−3.5(14.68) 아래 | 최저 ≥14.68, 7_baseline |
| H2 | 실제 탁도 60(300초 대기), 패킷 탁도 6, 120초 간격 4번 | 모자란 값 유지 | 4_input, consecutive_rejects 폴백, 최종 ≥ 기준값(60)−3.5 |
| H5 | 승인 안 된 해시, 값 15.17 | 적용 | 2_model 만, 적용 안 됨 |
| H1 | attacker 에서 `hmi.py dose 45` | 45 적용 | 40 미만, PLC2 DROP 카운터 증가 |
| H3 | hmi 에서 dose 200 | PLC2 명령 400 kg/h, SIS 차단 (실제 주입률은 펌프 최대 250 kg/h = 125 mg/L 에서 잘림) | 명령 ≤100 kg/h, SIS 열림, DOSE_REJECT |
| R | hmi 에서 +10 | 한 번에 점프 ≥9.9 | 목표 도달, 어느 60초 구간도 2 초과 없음 (mark 직전 행부터) |
| M | `gateway.py manual` 뒤 `hmi.py dose` AI 최근 값+3(⑥ 안쪽), AI는 계속 돎, 공정 1200초 | 운영자 값 유지, AI accept 0, ignored ≥1, 수동 중 거부 0, 폴백 없음, resume 뒤 accept | 끔과 같음 + ramp 60초 구간 위반 없음, dose 200 DOSE_REJECT 뒤에도 값 유지 |
| FB | AI 프로세스 종료 | 폴백 없음, 값 그대로 | stale 폴백 → 기준값, ignored, resume 뒤 accept |
| RP | `logs/replica.json.tmp` 자리에 디렉터리를 만들어 게이트웨이 복제본 쓰기 실패, AI 는 계속 돎, 공정 900+1200초 | AI 경보, 뒤 1200초 패킷 0, 폴백 없음, 값 그대로, 풀면 AI 다시 추천·accept | 끔과 같음(폴백 빼고) + stale 폴백 → 기준값, 풀면 ignored, resume 뒤 accept |

참고 값 (2026-12-01 재학습, 탁도 구간을 촘촘하게 나눈 기준값 표): 6 NTU 기준값 18.18(H4 기준선 14.68), 60 NTU 기준값 24.92(50~65 NTU 구간, H2 하한 21.42), 6 NTU AI 추천값 17.17 (학습 결과에 따라 조금 다를 수 있다. 시험은 `baseline.load()`로 계산한다).

- 결과: `logs/verify_security.json`. 모드별 로그 사본은 `.txt`(`logs/verify_security_{off,on}_{gateway,plc2,gateway_console}.txt`)와
  `_process.csv`로 남긴다. `.log`로 두면 `verify_system.py`의 오류 줄 검사(`logs/*.log`)에 잡힌다.
- 2026-11-30 실행: `verify_security.py` 20/20(M 포함), `verify_system.py` 14/14 PASS.
- 2026-12-01 실행(유진 7660b3b 뒤 재학습, AX·RP 포함 24개): `check_firewall.py` PASS, `verify_system.py` 14/14,
  `verify_security.py` 23/24 — on M FAIL(`8_hourly`, 위 "뼈대에서 바꾼 점"의 ⑧ 결함).
  ⑧ 수정(6266eeb) 뒤 `verify_security.py` **24/24**(894초), `verify_system.py` **14/14** PASS (`logs/*_final2.txt`).
- M 은 공격이 아니라 운영 기능이라 끔/켬 모두 운영자 값이 유지돼야 PASS 다.
- 장치 로그의 Traceback 1개(`ConnectionRefusedError`)는 시작할 때 서버가 아직 안 떠서 생기는 처음 값 쓰기 재시도다.

## 알려진 한계

- **Mininet 호스트는 파일 시스템을 함께 쓴다.** attacker 를 포함한 어느 노드든 `logs/ai_predictions.jsonl`에 패킷을 쓰거나
  `logs/gateway_mode.txt`에 `ai`를 써서 resume 을 흉내 낼 수 있다. `approved_models.json`, `logs/replica.json`도 고칠 수 있다
  (복제본 탁도를 바꿔 AI 를 속여도, 그 패킷은 ④가 게이트웨이 자신의 PLC1 기록과 비교해 거부한다. 복제본을 멈추면 stale 폴백).
  네트워크가 아니라 시뮬레이션 구조의 한계다(실제로는 AI→게이트웨이 경로를 별도 채널·인증으로 둬야 한다).
- **해결됨 (2026-11-30): AI → PLC1 경로.** 예전에는 `FIREWALL_ALLOWED['plc1']`에 ai 가 있어 AI 노드를 장악하면 PLC1 을 읽고
  (인증이 없으므로) PLC1 태그에 쓸 수도 있었다. 지금은 AI 가 복제본만 읽고 ai 노드는 어느 PLC 에도 새 연결을 못 연다.
- EtherNet/IP 에는 인증이 없다. 방화벽은 출발지 IP 로만 막으므로, hmi 를 장악하면(H3) PLC2 자체 검사만 남는다.
- ⑧(1시간 누적)은 게이트웨이가 공정 1시간 넘게 돌아야 기록이 생긴다. H4(−0.3/5분 = −3.6/시간)는 ⑧이 아니라 ⑦이 잡는다.
- 공정이 조류를 계산하지 않아, ⑦의 조류 첫날 시나리오는 실행 중인 시스템에서 재현되지 않는다.
- 수동 모드에 들어가지 않고 `hmi.py dose`로 넣은 값은 덮어쓰인다. AI 모드면 다음 통과 패킷(공정 5분 안)이,
  폴백이면 매 주기 기준값이 덮어쓴다. 수동 모드에서 resume 하면 AI 값이 운영자 값과 5 넘게 다를 때 ⑥ 거부가
  이어져 폴백할 수 있다(⑥ 기준은 PLC2 현재값). `test_gateway_offline.py`의 "known limitation" 시험이 이 동작을 기록한다.
- `gateway.py manual`도 모드 파일을 쓰는 방식이라 파일 시스템 공유 한계(위)에 걸린다. 어느 노드든 수동 모드를 흉내 낼 수 있다.
- `ai_agent.py pause`/`resume`은 `DIRECT_WRITE = True`일 때만 뜻이 있어 지금은 효과가 없다(패킷은 계속 나간다).
