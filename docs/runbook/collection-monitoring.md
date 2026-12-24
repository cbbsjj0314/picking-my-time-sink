# Collection monitoring runbook

`observability.collection_monitor`는 수집 실행 결과와 DB 적재 여부를 한 번 점검하고, 판정이 바뀌면 알림을 보내는 CLI다. 이 문서는 판정 의미, 실행 방법, 한계를 정의한다.

## 범위와 경계

- 대상은 `chzzk`, `steam-ccu`, `steam-price`, `steam-daily` 네 가지다. 점검기가 근거를 읽을 수 있는지는 별도 대상 `observation`으로 판정한다.
- 수집 결과 파일과 DB는 read-only로 읽는다. 수집 코드, job status의 의미, DB schema, 기존 Prometheus/Grafana 구성은 바꾸지 않는다.
- 작업을 자동으로 등록하거나 실행하지 않는다. 이 문서와 code의 merge는 운영 활성화 승인이 아니다. 운영 배포, 작업 등록, 비밀값 배치, 외부 서비스 연동은 별도 Human Gate 작업에서 다룬다.
- Recovery/backup 감시, 자동 복구, 재실행, backfill은 다루지 않는다.

## 실행

```bash
PYTHONPATH=src poetry run python -m observability.collection_monitor check \
  --steam-jobs-dir <steam-jobs-dir> \
  --chzzk-orchestration-dir <chzzk-orchestration-dir> \
  --chzzk-probe-dir <chzzk-probe-dir> \
  --authority-marker <authority-marker-file> \
  --daily-start 02:00 \
  --state-dir <private-state-dir>

PYTHONPATH=src poetry run python -m observability.collection_monitor status \
  --state-dir <private-state-dir>
```

- `check`는 한 번 점검하고 종료한다. 상주하지 않는다. **점검은 30분 간격을 권장한다.** 간격이 35분을 넘으면 점검 기록만으로는 활동이 이어지지 않아 `HOST_IDLE` 추정이 과해진다. 더 짧은 간격의 한계는 아래 `알려진 한계`를 따른다.
- `check --dry-run`은 읽기와 판정만 하고 결과를 출력한다. 상태를 저장하거나 외부로 보내지 않으며 lock도 잡지 않는다.
- `status`는 저장된 최신 결과만 읽는다. 다른 파일, DB, network는 쓰지 않는다. 저장된 결과가 없거나 읽을 수 없으면 1로 끝난다.
- `--daily-start HH:MM`은 `steam-daily` 수집의 시작 시각이다. KST 24시간제 두 자리 형식으로 쓰며 `check`와 `check --dry-run`에 필수다. `status`에는 쓰지 않는다. 위의 `02:00`은 임의의 예시다. 실제 값은 local/private 설정으로 관리하고 public repo, issue, PR에 남기지 않는다.
- `--daily-start`는 `03:45`까지 받는다. 실행 중 허용 60분을 더한 시각이 판정 시각 04:45를 넘지 않아야 하기 때문이며, 전날 밤 시각도 받지 않는다. 값이 없거나 잘못되면 exit 2로 끝나고 입력값을 출력하지 않는다.
- 경로에는 기본값이 없다. State directory에는 전용 directory를 지정한다. `check`가 이 directory의 권한을 0700으로 바꾼다.

환경 변수는 다음과 같다. 값은 source, log, issue, PR에 남기지 않는다.

| 이름 | 용도 | `check` | `check --dry-run` |
|---|---|---|---|
| `POSTGRES_HOST`, `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` | DB 대조 | 필수 | 필수 |
| `POSTGRES_PORT` | DB 대조. 기본값 `5432` | 선택 | 선택 |
| `PMTS_MONITOR_NTFY_TOPIC` | ntfy topic | 필수 | 불필요 |
| `PMTS_MONITOR_HEARTBEAT_URL` | 점검 완료 신호를 보낼 URL | 필수 | 불필요 |

ntfy 서버는 `https://ntfy.sh`가 기본값이며 `--ntfy-base-url`로 바꿀 수 있다.

| `check` exit code | 뜻 |
|---|---|
| 0 | 점검과 저장을 마쳤다. 수집 이상이나 전송 실패가 있어도 0이다 |
| 1 | 상태를 저장하지 못했거나 점검이 예기치 않게 중단됐다. Heartbeat를 보내지 않는다 |
| 2 | 설정 오류. Heartbeat를 보내지 않는다 |
| 75 | 다른 점검이 실행 중이다 |

## Run 분류

Run ID 형식의 directory만 run으로 본다. 기준값은 `collection_monitor.py`의 `TARGETS`에 있다.

| 분류 | 뜻 |
|---|---|
| `loaded` | `success` 또는 `partial_success`이고 실제 적재 건수가 있다 |
| `failed` | `hard_failure`이거나, 성공 계열 status인데 대상 또는 적재가 0이다 |
| `ignored` | `lock_busy` |
| `in_progress` | 실행 중 허용 시간 안이고 결과가 없거나 아직 온전하지 않다 |
| `missing` | 허용 시간이 지났는데 결과 파일이 없다. 확정된 실패로 세지 않는다 |
| `unreadable` | 허용 시간이 지났는데 결과가 깨졌거나 필요한 값이 없다 |

- 연속 실패는 마지막 `loaded` 이후 서로 다른 `failed` run의 수다. 같은 run을 여러 번 점검해도 한 번만 센다.
- 한 점검에서 대상마다 최신 run 50개까지만 연다. 그보다 오래된 run은 열지 않으므로, 첫 실행이 긴 장애 중이면 연속 실패를 `50회 이상`처럼 하한으로 표시한다.
- 가장 최근에 확정된 run이 `missing`이나 `unreadable`이면 다음 점검에서 다시 읽는다. 늦게 끝난 run은 이때 바로잡힌다.
- CHZZK는 한 주기에 no-write 수집 run과 guarded-write run을 차례로 남길 수 있다. 성공한 no-write run에는 적재 건수가 없으므로 허용 시간이 지나면 `unreadable`로 분류된다. 뒤이은 guarded-write run이 확정되면 그 run이 판정 근거가 되므로 정상 주기의 판정에는 영향이 없다. 이력에서 CHZZK 추세를 집계할 때는 이 점을 감안한다.

## 판정

| 판정 | 뜻 | 대상 알림 |
|---|---|---|
| 정상 | 필요한 근거를 모두 읽었고 기한 안에 적재됐으며 DB와 일치한다 | 이상에서 돌아올 때 |
| 이상 | 확인된 문제가 있거나 기한 안에 적재되지 않았다 | 이상으로 바뀔 때 |
| 확인 불가 | 근거를 읽지 못해 판단할 수 없다 | 없음 |
| 판단 보류 | 활동 공백으로 추정되거나 아직 실행 중이라 판단을 미룬다 | 없음 |

`chzzk`(70분), `steam-ccu`(70분), `steam-price`(120분)는 마지막 적재의 시작 시각부터 잰 경과로 판정한다. 다음은 확인된 이상이며 `HOST_IDLE` 추정이나 읽지 못한 근거보다 먼저 적용한다.

- 기한을 넘겼고 연속 실패가 2회 이상이다.
- 최신 적재 2회의 적재율이 모두 기준 미만이다. 기준은 `steam-ccu` 90%, `steam-price` 80%이고 `chzzk`에는 없다.
- 최신 적재의 DB 대조가 불일치다.

`steam-daily`는 KST 날짜별로 판정한다. 04:45 전에는 당일 적재가 있을 때만 당일을 보고, 없으면 전날을 본다. 적재율 기준은 reviews 90%이며 한 번의 run으로 판정한다. 실패한 run은 활동 공백과 겹쳐도 이상이다. 해당 날짜의 run이 없으면 `HOST_IDLE`이 그 날짜의 `--daily-start` 시각을 포함할 때만 판단 보류이고, 아니면 이상이다.

한번 이상으로 확정되면 정상 근거가 생길 때까지 이상을 유지한다. 근거를 읽지 못했다는 이유로 해소하지 않는다.

### DB 대조

- 대상마다 최신 `loaded` run 하나만 대조한다. Run이 기록한 실제 bucket 또는 날짜마다 행이 있는지 확인하며 run 시각으로 추정하지 않는다.
- 일치하면 같은 run을 다시 조회하지 않는다. 불일치이거나 대조를 마치지 못했으면 점검마다 다시 확인한다.
- **일치는 적재 결과와 DB의 정합성만 뜻한다.** 모든 대상이 빠짐없이 적재됐다는 증명이 아니다.

### `HOST_IDLE` 추정

네 대상의 run 시작 시각과 점검 시각을 활동으로 보고, 이어진 두 활동의 간격이 35분을 넘으면 그 구간을 `HOST_IDLE`로 기록한다. 이는 **추정**이다. PC 종료, 절전, 로그인 전 상태, WSL2 장애를 구분하지 못하며, PC가 꺼졌다는 증거로 쓰지 않는다.

이 추정은 확인되지 않은 미적재를 판단 보류로 미루는 데만 쓴다. 기한 판정에서는 공백을 뺀 활동 경과를 함께 보지만, 화면과 이력에는 항상 실제 경과를 표시한다.

### `observation`

어느 대상이든 필요한 근거를 2회 연속 점검에서 읽지 못하면 이상이다. 근거는 결과 directory, 확정된 최신 run의 결과 파일, 기록된 bucket 또는 날짜, DB 대조다. 이 횟수는 수집의 연속 실패와 별개이며, 모든 대상의 근거를 다시 읽으면 정상으로 돌아온다. `missing`은 파일이 없다는 사실을 확인한 것이므로 읽기 실패로 세지 않는다.

끝나지 않은 run에는 실행 중 허용 시간을 적용한다. Run이 `loaded`로 분류된 뒤에는 bucket 또는 날짜를 읽지 못하거나 DB 대조에 실패하면 허용 시간을 기다리지 않고 바로 센다.

### 알려진 한계

- 30분보다 짧은 간격으로 점검하면 CHZZK fetch/write가 중간에 끊긴 경우 다음 주기 전에 `observation` 알림이 갈 수 있다.
- CHZZK fetch와 guarded write 사이에서 오래 멈추면 특정 수집 실패나 write 실패가 아니라 `observation` 문제로 보고될 수 있다.
- 이때 알림은 문제가 있다는 사실을 알리지만, 이유가 중단된 단계를 정확히 가리키지 않을 수 있다. 해당 주기의 no-write run과 guarded-write run 결과를 함께 확인한다.

## 이유

| 이유 | 표현 | 먼저 볼 것 |
|---|---|---|
| `MARKER_MISSING` | 실행 허용 표시 없음 | Authority marker 파일 |
| `AUTH` | 인증 실패 | CHZZK credential |
| `RUN_FAILED` | 수집 실패 | 최신 run의 결과와 log |
| `NO_TARGETS` | 수집 대상 없음 | 대상 목록 |
| `ZERO_LOADED` | 적재 0건 | 최신 run의 단계별 건수 |
| `RESULT_MISSING` | 결과 없음 | 중단됐거나 오래 걸리는 run |
| `NO_RECENT_RUN` | 실행 기록 없음 | 작업 스케줄러 |
| `LOW_RATIO` | 적재율 낮음 | 수집 실패와 제외 건수 |
| `DB_MISMATCH` | DB 불일치 | 접속한 DB와 적재 결과 |
| `FILE_UNREADABLE` | 결과 파일 읽기 실패 | Directory 권한과 결과 파일 |
| `BUCKET_UNAVAILABLE` | 적재 시간대 확인 불가 | 최신 적재 run의 상세 결과 파일 |
| `DB_UNAVAILABLE` | DB 연결 실패 | DB 상태, 접속 설정, 조회 권한 |

`steam-price`에서 적재되지 않은 건수는 가격이 없는 앱 수가 아니다. 정규화 제외와 중복 제거가 섞일 수 있다.

## 알림과 heartbeat

- 한 점검의 변화는 메시지 하나로 묶는다. 이상이 이어지는 동안 이유가 바뀌어도 다시 보내지 않고 `transitions.jsonl`에만 남긴다.
- 전송이 확인된 뒤에만 보낸 것으로 기록한다. 실패하면 다음 점검에서 현재 상태를 기준으로 다시 보낸다. 보내지 못한 이상이 복구되면 이력에만 남긴다.
- 전송 직후 저장 전에 중단되면 같은 알림이 한 번 더 갈 수 있다.
- 첫 실행의 정상은 알리지 않고 이상은 알린다. 상태 파일이 없거나 깨졌을 때도 첫 실행처럼 다시 시작하고 `transitions.jsonl`에 `state_reset`을 남긴다.
- Heartbeat는 판정과 저장을 마쳤다는 신호다. 수집 이상이나 ntfy 실패가 있어도 보낸다. **점검기 자체가 멈춘 것은 heartbeat가 끊긴 것으로만 알 수 있다.**

## 저장 파일

| 파일 | 내용 | 보관 |
|---|---|---|
| `state.json` | 판정, 알림 상태, 처리 위치 | 덮어쓰기 |
| `latest.json` | `status`가 보여 줄 최신 결과 | 덮어쓰기 |
| `history-YYYYMMDD.jsonl` | 점검별 판정(`check`)과 새로 확정된 run(`run`). 날짜는 KST | 30일 |
| `transitions.jsonl` | 판정 또는 이유의 변화 | 최근 1,000줄 |

Directory는 0700, 파일은 0600이다. `run` 줄은 중단이나 재분류 때문에 중복될 수 있으므로, 추세를 집계할 때 대상과 run ID마다 마지막 줄 하나만 쓴다. 이 파일들은 private 운영 근거이므로 public repo, issue, PR에 넣지 않는다.

`status`는 관측 후 45분이 넘은 결과를 `오래된 결과`로 표시하고 정상으로 보여 주지 않는다.

## 검증

```bash
poetry run pytest tests/observability/test_collection_monitor.py
```

테스트는 합성 파일과 fake DB/HTTP를 쓰며 외부 network에 연결하지 않는다.
